import asyncio
import base64
import io
import math
import re
import struct
import wave
from collections import Counter, OrderedDict
from typing import Any, Dict, List, Optional, Tuple

import edge_tts
import httpx
import speech_recognition as sr

from backend.mira_agent import RUNTIME_CONFIG, reload_env_config
from backend.tools import normalize_digits

VOICE_EN = "en-US-AriaNeural"
VOICE_HI = "hi-IN-SwaraNeural"

DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
HINGLISH_WORDS_RE = re.compile(
    r"\b(namaste|mera|meri|apka|aapka|dhanyawad|shukriya|kripya|hogaya|ho gaya|kar diya|kardiya|chahiye|nahi|hai|hain|paisa|paise|aayega)\b",
    re.IGNORECASE,
)

_VOICE_HTTP_CLIENT = httpx.AsyncClient(timeout=18.0)
_TTS_CACHE: "OrderedDict[str, str]" = OrderedDict()
_TTS_CACHE_MAX = 128

HALLUCINATION_SUBSTRINGS = (
    "thank you for watching",
    "thanks for watching",
    "subtitles by",
    "captions by",
    "amara.org",
    "like and subscribe",
    "please subscribe",
    "don't forget to subscribe",
    "transcribed by",
    "translated by",
    "[music]",
    "(music)",
    "[applause]",
    "[laughter]",
    "[noise]",
    "[inaudible]",
    "[silence]",
    "[blank_audio]",
    "blank_audio",
)

NOISE_EXACT_TOKENS = {
    "uh", "um", "umm", "uhh", "hmm", "hm", "hmmm", "ah", "ahh", "eh", "oh",
    "mm", "mmm", "huh", "er", "erm", "ugh", "pff", "pfft", "shh", "psst",
    "tsk", "mhm", "uh-huh", "you", "the", "a", "an", "and", "or", "but",
    "if", "of", "to", "in", "on", "at", "for", "with", "is", "it", "be",
    "as", "by", "so", "mbc", "sbs", "kbs",
    "हम्म", "अं", "आह", "ओह", "उम्म", "का", "की", "के", "में", "पर", "से", "को", "और", "या", "तो", "ही", "भी",
}

VALID_SHORT_UTTERANCES = {
    "hi", "hey", "hello", "mira", "yes", "yeah", "yep", "yup", "no", "nope", "nah",
    "ok", "okay", "sure", "fine", "thanks", "thank you", "please", "help", "human",
    "agent", "supervisor", "order", "orders", "refund", "cancel", "status", "track",
    "otp", "code", "email", "phone", "address", "payment", "policy", "return",
    "bye", "goodbye", "stop", "wait", "repeat",
    "namaste", "namaskar", "haan", "han", "ha", "nahi", "na", "ji", "haanji",
    "theek", "thik", "acha", "accha", "shukriya", "dhanyawad", "dhanyavad",
    "madad", "wapas", "paisa", "paise",
    "नमस्ते", "नमस्कार", "हाँ", "हां", "नहीं", "जी", "ठीक", "अच्छा", "धन्यवाद",
    "शुक्रिया", "मदद", "ऑर्डर", "रिफंड", "कैंसल", "पेमेंट", "वापस",
}

ALLOWED_ACRONYMS = {"ORD", "TKT", "OTP", "SMS", "UPI", "CRM", "USB", "LED", "LCD", "FAQ", "ETA", "OMS"}


def analyze_wav_signal(wav_bytes: bytes) -> Dict[str, Any]:
    """
    Fast PCM envelope analysis (<0.5ms) to reject sub-speech clicks, silent buffers,
    or flat stationary background hum/fan noise before calling STT.
    """
    if not wav_bytes or len(wav_bytes) < 1000:
        return {"valid_speech_like": False, "reason": "empty_audio", "duration_sec": 0.0}

    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            sr_rate = wf.getframerate() or 16000
            n_channels = wf.getnchannels() or 1
            sampwidth = wf.getsampwidth()
            n_frames = wf.getnframes()
            duration_sec = n_frames / float(sr_rate)
            if duration_sec < 0.28 or sampwidth != 2:
                return {"valid_speech_like": duration_sec >= 0.28, "reason": "clip_too_short", "duration_sec": duration_sec}
            raw_pcm = wf.readframes(n_frames)

        total_samples = len(raw_pcm) // 2
        if total_samples < 400:
            return {"valid_speech_like": False, "reason": "too_few_samples", "duration_sec": duration_sec}

        samples = struct.unpack(f"<{total_samples}h", raw_pcm[: total_samples * 2])
        if n_channels > 1:
            samples = samples[::n_channels]

        win = max(160, int(sr_rate * 0.02))  # 20ms frame
        frame_rms: List[float] = []
        peak_abs = 0
        for idx in range(0, len(samples) - win + 1, win):
            chunk = samples[idx : idx + win]
            sq = 0.0
            for s in chunk:
                a = abs(s)
                if a > peak_abs:
                    peak_abs = a
                sq += s * s
            frame_rms.append(math.sqrt(sq / win) / 32768.0)

        if not frame_rms or peak_abs < 420:  # < ~0.013 normalized peak
            return {"valid_speech_like": False, "reason": "signal_too_quiet", "duration_sec": duration_sec}

        sorted_rms = sorted(frame_rms)
        n_w = len(sorted_rms)
        p20 = sorted_rms[min(n_w - 1, int(n_w * 0.20))]
        p95 = sorted_rms[min(n_w - 1, int(n_w * 0.95))]
        modulation_ratio = p95 / max(p20, 1e-5)

        # Pure stationary background fan/AC/white-noise drone has flat RMS across all 20ms windows (<1.24)
        if n_w >= 18 and modulation_ratio < 1.24:
            return {
                "valid_speech_like": False,
                "reason": "stationary_background_drone",
                "duration_sec": duration_sec,
                "modulation_ratio": round(modulation_ratio, 2),
            }

        voiced_windows = sum(1 for r in frame_rms if r >= max(0.018, p95 * 0.24))
        voiced_sec = voiced_windows * 0.02
        if voiced_sec < 0.12:
            return {
                "valid_speech_like": False,
                "reason": "transient_impulse_noise",
                "duration_sec": duration_sec,
                "voiced_sec": round(voiced_sec, 2),
            }

        return {
            "valid_speech_like": True,
            "reason": "ok",
            "duration_sec": round(duration_sec, 2),
            "voiced_sec": round(voiced_sec, 2),
            "modulation_ratio": round(modulation_ratio, 2),
        }
    except Exception:
        return {"valid_speech_like": True, "reason": "parse_skip", "duration_sec": 1.0}


def is_gibberish_or_unclear_transcript(text: str) -> Tuple[bool, str]:
    """
    Detect whether an STT transcript is empty, background-noise hallucination,
    garbled gibberish, or too fragmentary to reliably act on.
    Returns (is_unclear, reason).
    """
    raw = (text or "").strip()
    if not raw:
        return True, "empty_transcript"

    if any(ch in raw for ch in ("♪", "♫")):
        return True, "music_symbol_noise"

    # Reject Whisper foreign-script hallucinations on noisy audio (only Latin & Devanagari are supported)
    for ch in raw:
        if ch.isalpha():
            cp = ord(ch)
            is_latin = 0x0041 <= cp <= 0x024F
            is_devanagari = (0x0900 <= cp <= 0x097F) or (0xA8E0 <= cp <= 0xA8FF)
            if not (is_latin or is_devanagari):
                return True, "unsupported_script_hallucination"

    low_raw = raw.lower()
    for sub in HALLUCINATION_SUBSTRINGS:
        if sub in low_raw:
            return True, "stt_noise_hallucination"

    # Normalize spoken digits / Devanagari digits so OTPs, phones & Order IDs always pass cleanly
    norm = normalize_digits(raw)
    if re.search(r"\b(?:ord|tkt)[- ]?\d{3,}\b", norm, re.IGNORECASE) or re.search(r"\d{3,}", norm):
        return False, "ok_identifier_or_digits"

    # Extract meaningful word tokens (preserving Devanagari vowel matras!)
    words = re.findall(r"[A-Za-z0-9\u0900-\u097F]+(?:'[A-Za-z]+)?", raw)
    if not words:
        return True, "punctuation_only"

    joined_clean = " ".join(w.lower() for w in words)
    if joined_clean in VALID_SHORT_UTTERANCES:
        return False, "ok_short_utterance"
    if joined_clean in NOISE_EXACT_TOKENS:
        return True, "filler_or_stopword_noise"

    # Stretch artifacts like 'ssssss' or 'aaaaaa'
    if re.search(r"(.)\1{4,}", joined_clean):
        return True, "stretched_noise"

    if len(words) == 1:
        w = words[0]
        wl = w.lower()
        if wl in NOISE_EXACT_TOKENS:
            return True, "single_noise_token"
        if wl in VALID_SHORT_UTTERANCES or any(c.isdigit() for c in w):
            return False, "ok_single_word"
        if len(w) <= 2:
            return True, "too_short_fragment"
        if w.isascii() and w.isalpha() and w.upper() not in ALLOWED_ACRONYMS:
            if not re.search(r"[aeiouyAEIOUY]", w) or re.search(r"[^aeiouyAEIOUY]{5,}", w):
                return True, "consonant_gibberish"
        return False, "ok_single_word"

    # Multi-word checks:
    # 1. All words are just filler grunts ('uh um hmm')
    if all(w.lower() in NOISE_EXACT_TOKENS for w in words if len(w) <= 4) and len(words) <= 3:
        if all(w.lower() in {"uh", "um", "umm", "uhh", "hmm", "hm", "ah", "eh", "oh", "mm", "huh", "er", "हम्म", "अं"} for w in words):
            return True, "all_filler_grunts"

    # 2. High single-character letter fragmentation (e.g. 't k p s a')
    if len(words) >= 3:
        one_char_letters = sum(1 for w in words if len(w) == 1 and not w.isdigit() and w.lower() not in {"i", "a"})
        if one_char_letters / len(words) >= 0.55:
            return True, "fragmented_letters"

    # 3. Repetitive stutter hallucination (e.g. 'no no no no', 'ha ha ha ha')
    if len(words) >= 4:
        counts = Counter(w.lower() for w in words)
        most_common_cnt = counts.most_common(1)[0][1]
        if most_common_cnt / len(words) >= 0.72:
            return True, "repetitive_hallucination"

    # 4. Consonant-mash gibberish across ASCII words
    ascii_long_words = [w for w in words if w.isascii() and w.isalpha() and len(w) >= 4 and w.upper() not in ALLOWED_ACRONYMS]
    if ascii_long_words:
        bad_ascii = sum(
            1
            for w in ascii_long_words
            if not re.search(r"[aeiouyAEIOUY]", w) or re.search(r"[^aeiouyAEIOUY]{6,}", w)
        )
        if bad_ascii / len(ascii_long_words) > 0.5:
            return True, "consonant_mash_gibberish"

    return False, "ok"


def build_unclear_repeat_prompt(lang: str = "en") -> str:
    norm = (lang or "en").lower().strip()
    if norm == "hi":
        return "माफ़ कीजिए, बैकग्राउंड शोर की वजह से आपकी बात साफ़ समझ नहीं आई। क्या आप कृपया इसे दोबारा बोल सकते हैं?"
    if norm == "hinglish":
        return "Sorry, aapne jo kaha woh mujhe clear samajh nahi aaya. Kya aap please ek baar dobara repeat kar sakte hain?"
    return "I'm sorry, I couldn't quite understand what you said. Could you please repeat that clearly?"


def build_interrupted_resume_reply(previous_reply: str, lang: str = "en") -> str:
    norm = (lang or "en").lower().strip()
    clean_prev = (previous_reply or "").strip()
    if norm == "hi":
        return f"माफ़ कीजिए, बीच में थोड़ा शोर आ गया था। आपके पिछले सवाल के जवाब में: {clean_prev}"
    if norm == "hinglish":
        return f"Sorry, beech mein background noise aa gaya tha. Aapke pichle message ke liye: {clean_prev}"
    return f"Sorry, some background noise cut in. Going back to your previous message: {clean_prev}"


def pick_neural_voice(text: str, lang: str = "auto") -> str:
    """Choose Hindi neural voice (hi-IN-SwaraNeural) for Hindi/Hinglish and AriaNeural for English."""
    lang = (lang or "auto").lower().strip()
    if lang in ("hi", "hinglish"):
        return VOICE_HI
    if lang == "en":
        return VOICE_EN
    if DEVANAGARI_RE.search(text) or HINGLISH_WORDS_RE.search(text):
        return VOICE_HI
    return VOICE_EN


def split_into_tts_chunks(text: str) -> List[str]:
    """
    Split Mira's reply into natural spoken sentence chunks so Sentence #1 synthesizes
    quickly and plays immediately while remaining sentences prefetch in parallel.
    """
    clean = (
        text.replace("*", "")
        .replace("`", "")
        .replace("#", "")
        .replace("•", ",")
        .strip()
    )
    if not clean:
        return []

    raw_parts = re.split(r"(?<=[.!?।])\s+|\n+", clean)
    chunks: List[str] = []
    buf = ""
    for part in raw_parts:
        p = part.strip()
        if not p:
            continue
        if not buf:
            buf = p
        elif len(buf) < 32:
            buf = f"{buf} {p}"
        else:
            chunks.append(buf)
            buf = p
    if buf:
        chunks.append(buf)
    return chunks


async def transcribe_wav_bytes(wav_bytes: bytes, lang: str = "auto") -> str:
    """
    Lightweight, cloud-deployable Speech-to-Text pipeline (the exact fast 11:21 pipeline):
    1. Groq Whisper Large v3 Turbo (~0.25s) if GROQ_API_KEY is present
    2. Dedicated Google Speech Recognition endpoint (~0.55s — avoids double-LLM penalty)
    3. OpenAI Whisper if OPENAI_API_KEY is present
    4. Gemini 3 Flash Audio (MINIMAL thinking) fallback
    """
    if not wav_bytes or len(wav_bytes) < 1000:
        return ""

    sig = analyze_wav_signal(wav_bytes)
    if not sig.get("valid_speech_like", True):
        return ""

    reload_env_config()
    norm_lang = (lang or "auto").lower().strip()

    # 1. Groq Whisper Large v3 Turbo
    if RUNTIME_CONFIG.get("groq_api_key"):
        try:
            headers = {"Authorization": f"Bearer {RUNTIME_CONFIG['groq_api_key']}"}
            files = {"file": ("speech.wav", wav_bytes, "audio/wav")}
            data = {"model": "whisper-large-v3-turbo"}
            if norm_lang == "en":
                data["language"] = "en"
            elif norm_lang == "hi":
                data["language"] = "hi"
            r = await _VOICE_HTTP_CLIENT.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                headers=headers,
                data=data,
                files=files,
            )
            if r.status_code == 200:
                txt = (r.json().get("text") or "").strip()
                if txt:
                    return txt
        except Exception:
            pass

    # 2. Fast Dedicated Google Speech Recognizer (~0.55s)
    sr_txt = await asyncio.to_thread(_recognize_with_sr, wav_bytes, norm_lang)
    if sr_txt:
        return sr_txt

    # 3. OpenAI Whisper fallback
    if RUNTIME_CONFIG.get("openai_api_key"):
        try:
            headers = {"Authorization": f"Bearer {RUNTIME_CONFIG['openai_api_key']}"}
            files = {"file": ("speech.wav", wav_bytes, "audio/wav")}
            data = {"model": "whisper-1"}
            if norm_lang == "en":
                data["language"] = "en"
            elif norm_lang == "hi":
                data["language"] = "hi"
            r = await _VOICE_HTTP_CLIENT.post(
                "https://api.openai.com/v1/audio/transcriptions",
                headers=headers,
                data=data,
                files=files,
            )
            if r.status_code == 200:
                txt = (r.json().get("text") or "").strip()
                if txt:
                    return txt
        except Exception:
            pass

    # 4. Gemini Multimodal Audio fallback (MINIMAL thinking)
    if RUNTIME_CONFIG.get("gemini_api_key"):
        try:
            api_key = RUNTIME_CONFIG["gemini_api_key"]
            model = RUNTIME_CONFIG.get("gemini_model") or "gemini-3-flash-preview"
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
            b64_audio = base64.b64encode(wav_bytes).decode("ascii")
            gen_cfg = {"temperature": 0.0}
            if "gemini-3" in model:
                gen_cfg["thinkingConfig"] = {"thinkingLevel": "MINIMAL"}
            else:
                gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
            payload = {
                "contents": [
                    {
                        "role": "user",
                        "parts": [
                            {"text": "Transcribe verbatim (English/Hindi/Hinglish; keep digits & Order IDs in ASCII). Output ONLY transcript or empty string."},
                            {"inline_data": {"mime_type": "audio/wav", "data": b64_audio}},
                        ],
                    }
                ],
                "generationConfig": gen_cfg,
            }
            r = await _VOICE_HTTP_CLIENT.post(url, json=payload)
            if r.status_code == 200:
                parts = r.json()["candidates"][0]["content"].get("parts", [])
                txt = " ".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
                if txt:
                    return txt
        except Exception:
            pass

    return ""


def _recognize_with_sr(wav_bytes: bytes, norm_lang: str) -> str:
    recognizer = sr.Recognizer()
    with sr.AudioFile(io.BytesIO(wav_bytes)) as source:
        audio_data = recognizer.record(source)

    sr_locale = "hi-IN" if norm_lang == "hi" else "en-IN"
    try:
        return recognizer.recognize_google(audio_data, language=sr_locale).strip()
    except sr.UnknownValueError:
        if norm_lang == "auto":
            try:
                return recognizer.recognize_google(audio_data, language="hi-IN").strip()
            except Exception:
                return ""
        return ""
    except sr.RequestError:
        return ""


async def synthesize_mira_tts_base64(text: str, lang: str = "auto") -> Optional[str]:
    """Synthesize a single sentence or full message with Microsoft Edge Neural TTS + LRU cache."""
    clean = (
        text.replace("*", "")
        .replace("`", "")
        .replace("#", "")
        .replace("•", ",")
        .strip()
    )
    if not clean:
        return None
    voice_name = pick_neural_voice(clean, lang)
    cache_key = f"{voice_name}::{clean}"
    if cache_key in _TTS_CACHE:
        _TTS_CACHE.move_to_end(cache_key)
        return _TTS_CACHE[cache_key]

    try:
        communicate = edge_tts.Communicate(text=clean, voice=voice_name, rate="+6%")
        mp3_buffer = io.BytesIO()
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                mp3_buffer.write(chunk["data"])
        raw = mp3_buffer.getvalue()
        if not raw:
            return None
        b64 = base64.b64encode(raw).decode("ascii")
        _TTS_CACHE[cache_key] = b64
        if len(_TTS_CACHE) > _TTS_CACHE_MAX:
            _TTS_CACHE.popitem(last=False)
        return b64
    except Exception:
        return None


async def synthesize_streaming_first_chunk(full_text: str, lang: str = "auto") -> Tuple[Optional[str], List[str]]:
    """
    Synthesize ONLY the first spoken sentence right away and return
    the remaining sentences so the browser prefetches them while Sentence #1 plays!
    """
    chunks = split_into_tts_chunks(full_text)
    if not chunks:
        return None, []
    first_b64 = await synthesize_mira_tts_base64(chunks[0], lang=lang)
    return first_b64, chunks[1:]
