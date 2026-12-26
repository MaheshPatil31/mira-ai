const STORAGE_SESSION_KEY = "mira_active_session_id";
const AUTH_TOKEN_KEY = "mira_access_token";

let currentSessionId = null;
let currentMode = "chat";
let currentVerifiedPhone = null;
let lastGeneratedOtp = null;
let serverMsgCount = 0;
let isSendingTurn = false;

// ============================================================================
// CLEAN FULL-DUPLEX VOICE ENGINE (11:21 Proven Pipeline + Mira Executive Avatar)
// - Single 16kHz AudioContext (no competing second AudioContext or dual-STT loop!)
// - Auto voice barge-in ONLY while Mira is actively speaking (never self-aborts thinking!)
// - First-sentence instant neural TTS + parallel background sentence prefetching
// ============================================================================
let callActive = false;
let voicePhase = "idle"; // "idle" | "listening" | "hearing" | "interrupted" | "thinking" | "speaking"
let mediaStream = null;
let audioCtx = null;
let scriptProcessor = null;
let audioFilterNodes = [];
let inputSampleRate = 16000;

let activeAudioPlayer = null;
let isMiraSpeaking = false;
let miraSpeakingStartedTs = 0;
let inFlightController = null;
let voiceTurnGen = 0;
let lipSyncRaf = null;
let interruptedHoldUntil = 0;
let captionsVisible = false;

// Track last clear user message & Mira's reply so background-noise interruptions can seamlessly fall back
let lastClearUserMessage = "";
let lastClearMessageAnswered = true;
let lastClearAssistantReply = "";
let lastClearReplyFullySpoken = true;
let utteranceInterruptedMira = false;
let interruptedReplySnapshot = "";

const PRE_ROLL_MAX_CHUNKS = 5;
const PAUSE_TO_REPLY_MS = 840; // Natural end-of-sentence pause
const MAX_UTTERANCE_MS = 22000;

// Balanced "Middle Ground" VAD & Barge-In Thresholds:
// Effortless normal speaking voice registers cleanly, while small background noises & clicks are ignored
const LISTEN_VOICE_MIN_RMS = 0.016;
const BARGE_IN_MIN_RMS = 0.042;
const SPEAKER_ECHO_GUARD_MS = 400;
const LISTEN_REQUIRED_FRAMES = 2;   // ~256ms normal clear voice when listening
const BARGE_IN_REQUIRED_FRAMES = 4; // ~512ms intentional voice to interrupt Mira while speaking

let preRollChunks = [];
let utteranceChunks = [];
let isCapturingUtterance = false;
let utteranceStartTs = 0;
let silenceStartTs = null;
let consecutiveVoiceFrames = 0;
let utteranceVoicedFrames = 0;
let noiseFloor = 0.007;
let peakUtteranceRms = 0.0;
let calibrationCount = 0;
let calibrationAccum = 0.0;

document.addEventListener("DOMContentLoaded", async () => {
  localStorage.removeItem(AUTH_TOKEN_KEY);
  bindSupportEvents();
  await initOrRestoreSession();
  await handleIncomingUrlParams();
  setInterval(pollSessionForSupervisorUpdates, 2500);
});

function getSelectedLang() {
  return document.getElementById("langSelect")?.value || "auto";
}

function bindSupportEvents() {
  document.getElementById("btnModeChat").addEventListener("click", () => setSupportMode("chat"));
  document.getElementById("btnModeVoice").addEventListener("click", () => setSupportMode("voice"));
  document.getElementById("btnNewChat").addEventListener("click", () => createFreshSession(true));
  document.getElementById("btnContinueNewSession").addEventListener("click", async () => {
    document.getElementById("sessionEndedModal").classList.add("hidden");
    await createFreshSession(true);
  });

  document.getElementById("btnToggleDemos").addEventListener("click", () => {
    document.getElementById("demoDrawer").classList.toggle("hidden");
  });

  document.querySelectorAll(".demo-chip").forEach((chip) => {
    chip.addEventListener("click", async () => {
      document.getElementById("demoDrawer").classList.add("hidden");
      await sendSupportMessage(chip.dataset.prompt);
    });
  });

  document.getElementById("btnQuickVerifyOtp").addEventListener("click", async () => {
    if (!lastGeneratedOtp) return;
    document.getElementById("smsBanner").classList.add("hidden");
    await sendSupportMessage(`My OTP is ${lastGeneratedOtp}`);
  });

  document.getElementById("supportForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = document.getElementById("supportInput");
    const txt = input.value.trim();
    if (!txt) return;
    input.value = "";
    await sendSupportMessage(txt);
  });

  document.getElementById("btnCallToggle").addEventListener("click", handleMainCallButton);
  document.getElementById("btnSendSpeechNow").addEventListener("click", () => {
    interruptMiraImmediately(true);
  });
  document.getElementById("btnToggleCaptions")?.addEventListener("click", () => {
    captionsVisible = !captionsVisible;
    const tr = document.getElementById("voiceTranscript");
    const ccBtn = document.getElementById("btnToggleCaptions");
    tr.classList.toggle("hidden", !captionsVisible || !tr.textContent.trim());
    ccBtn.style.borderColor = captionsVisible ? "var(--accent)" : "";
    ccBtn.style.color = captionsVisible ? "#fff" : "";
  });
  document.getElementById("btnHangup").addEventListener("click", endVoiceCall);

  document.getElementById("btnOpenInbox").addEventListener("click", () => openCustomerInbox());
  document.getElementById("btnViewToastEmail").addEventListener("click", () => {
    document.getElementById("emailToast").classList.add("hidden");
    openCustomerInbox();
  });
  document.getElementById("btnCloseInbox").addEventListener("click", () => {
    document.getElementById("inboxModal").classList.add("hidden");
  });
}

function setSupportMode(mode) {
  currentMode = mode;
  document.getElementById("btnModeChat").classList.toggle("active", mode === "chat");
  document.getElementById("btnModeVoice").classList.toggle("active", mode === "voice");
  document.getElementById("chatArea").classList.toggle("hidden", mode !== "chat");
  document.getElementById("voiceArea").classList.toggle("hidden", mode !== "voice");
  if (mode !== "voice") endVoiceCall();
}

async function initOrRestoreSession() {
  const savedId = sessionStorage.getItem(STORAGE_SESSION_KEY);
  let loggedInCustomer = null;
  const authToken = sessionStorage.getItem(AUTH_TOKEN_KEY);
  if (authToken) {
    try {
      const authRes = await fetch("/api/auth/me", { headers: { Authorization: `Bearer ${authToken}` } });
      if (authRes.ok) loggedInCustomer = (await authRes.json()).customer;
      else sessionStorage.removeItem(AUTH_TOKEN_KEY);
    } catch (_) {}
  }
  if (savedId) {
    try {
      const r = await fetch(`/api/session/${encodeURIComponent(savedId)}`);
      if (r.ok) {
        const state = await r.json();
        // A session created before login must not be reused for the account user.
        if (
          (!authToken && state.verified_customer?.id?.startsWith("CUST-NEW-")) ||
          (loggedInCustomer && (!state.verified_customer || state.verified_customer.id !== loggedInCustomer.id))
        ) {
          sessionStorage.removeItem(STORAGE_SESSION_KEY);
        } else {
        currentSessionId = state.session_id;
        renderSessionHeader(state.verified_customer, state.ticket);
        updateTakeoverBanner(state.human_takeover, state.supervisor_name);
        updateInboxCountBadge(state.email_count || 0);
        const area = document.getElementById("chatArea");
        area.innerHTML = "";
        const msgs = state.messages || [];
        serverMsgCount = msgs.length;
        if (msgs.length > 0) {
          msgs.forEach((m) => {
            renderChatBubble(m.role, m.content, [], m.sender, m.ui_cards || []);
            if (m.role === "user" && m.content) lastClearUserMessage = m.content;
            if ((m.role === "assistant" || m.role === "supervisor") && m.content) {
              lastClearAssistantReply = m.content;
              lastClearMessageAnswered = true;
              lastClearReplyFullySpoken = true;
            }
          });
          return;
        }
        }
      }
      if (r.status === 410) {
        showSessionEndedPrompt();
        return;
      }
    } catch (_) {}
  }
  await createFreshSession(false);
}

function showSessionEndedPrompt() {
  document.getElementById("sessionEndedModal").classList.remove("hidden");
}

async function createFreshSession(clearStorage = true) {
  endVoiceCall();
  if (clearStorage) sessionStorage.removeItem(STORAGE_SESSION_KEY);
  const r = await fetch("/api/session/new", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ channel: currentMode, access_token: sessionStorage.getItem(AUTH_TOKEN_KEY) }),
  });
  const d = await r.json();
  currentSessionId = d.session_id;
  currentVerifiedPhone = null;
  lastGeneratedOtp = null;
  serverMsgCount = 0;
  lastClearUserMessage = "";
  lastClearMessageAnswered = true;
  lastClearAssistantReply = "";
  lastClearReplyFullySpoken = true;
  utteranceInterruptedMira = false;
  interruptedReplySnapshot = "";
  sessionStorage.setItem(STORAGE_SESSION_KEY, currentSessionId);

  document.getElementById("smsBanner").classList.add("hidden");
  document.getElementById("emailToast").classList.add("hidden");
  updateInboxCountBadge(0);
  updateTakeoverBanner(false, null);
  renderSessionHeader(null, null);

  const area = document.getElementById("chatArea");
  area.innerHTML = "";
  renderChatBubble(
    "assistant",
    "Hi! Namaste! I'm Mira, your NovaMart Customer Care Executive.\n\nYou can chat or start a live voice call in English, हिंदी (Hindi), or Hinglish!"
  );
}

async function handleIncomingUrlParams() {
  const params = new URLSearchParams(window.location.search);
  const mode = params.get("mode");
  const phone = params.get("phone");
  const prompt = params.get("prompt");

  if (mode === "voice" || mode === "chat") {
    setSupportMode(mode);
  }

  if (prompt) {
    window.history.replaceState({}, "", "/support");
    if (phone && currentVerifiedPhone && currentVerifiedPhone !== phone) {
      await createFreshSession(true);
    }
    if (phone && !currentVerifiedPhone) {
      await sendSupportMessage(`Hi Mira, my phone number is ${phone}. ${prompt}`);
    } else {
      await sendSupportMessage(prompt);
    }
  }
}

function renderSessionHeader(verifiedCustomer, ticket) {
  const pill = document.getElementById("authStatusPill");
  if (verifiedCustomer) {
    currentVerifiedPhone = verifiedCustomer.phone;
    pill.className = "pill pill-green";
    pill.textContent = `✅ ${verifiedCustomer.name} (${verifiedCustomer.tier})`;
  } else {
    pill.className = "pill pill-amber";
    pill.textContent = "🔒 Unverified";
  }

  const meta = document.getElementById("ticketMeta");
  if (ticket) {
    meta.textContent = `${ticket.id} • ${ticket.status}`;
  } else {
    meta.textContent = currentSessionId || "Ready";
  }
}

async function readNdjsonStream(response, onEvent) {
  if (!response.body) throw new Error("Streaming is not supported by this browser");
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  while (true) {
    const { value, done } = await reader.read();
    buffer += decoder.decode(value || new Uint8Array(), { stream: !done });
    const lines = buffer.split("\n");
    buffer = lines.pop() || "";
    for (const line of lines) {
      if (!line.trim()) continue;
      onEvent(JSON.parse(line));
    }
    if (done) break;
  }
  if (buffer.trim()) onEvent(JSON.parse(buffer));
}

function createStreamingBubble() {
  const area = document.getElementById("chatArea");
  const wrap = document.createElement("div");
  wrap.className = "msg assistant";
  const label = document.createElement("div");
  label.className = "msg-label";
  label.textContent = "Mira";
  const bubble = document.createElement("div");
  bubble.className = "msg-bubble";
  wrap.appendChild(label);
  wrap.appendChild(bubble);
  area.appendChild(wrap);
  area.scrollTop = area.scrollHeight;
  return { wrap, bubble };
}

async function sendSupportMessage(text) {
  interruptMiraImmediately(false);
  isSendingTurn = true;
  const myGen = ++voiceTurnGen;
  const ctrl = new AbortController();
  inFlightController = ctrl;

  lastClearUserMessage = text;
  lastClearMessageAnswered = false;
  lastClearReplyFullySpoken = false;

  renderChatBubble("user", text);
  if (currentMode === "voice") {
    setOrb("thinking", "Thinking");
    setVoiceCaption(`You: "${text}"`);
  }

  const btn = document.getElementById("btnSendMsg");
  btn.disabled = true;
  btn.textContent = "...";

  try {
    const r = await fetch("/api/chat/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        session_id: currentSessionId,
        message: text,
        channel: currentMode,
        lang: getSelectedLang(),
      }),
      signal: ctrl.signal,
    });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    let streamedBubble = null;
    let d = null;
    await readNdjsonStream(r, (event) => {
      if (event.type === "delta") {
        if (!streamedBubble) streamedBubble = createStreamingBubble();
        streamedBubble.bubble.textContent += event.text || "";
        const area = document.getElementById("chatArea");
        area.scrollTop = area.scrollHeight;
      } else if (event.type === "done") {
        d = event;
      }
    });
    if (!d) throw new Error("Streaming response ended without a completion event");
    if (streamedBubble) streamedBubble.wrap.remove();
    if (myGen !== voiceTurnGen) return;
    inFlightController = null;

    if (typeof d.message_count === "number") serverMsgCount = d.message_count;
    handleTurnMetadata(d);

    if (d.human_takeover && !d.reply) {
      lastClearMessageAnswered = true;
      lastClearReplyFullySpoken = true;
      if (currentMode === "voice") {
        setOrb("listening", "Supervisor Connected");
      }
    } else {
      lastClearMessageAnswered = true;
      lastClearAssistantReply = d.reply || "";
      renderChatBubble("assistant", d.reply, d.tool_calls || [], null, d.ui_cards || []);
      if (currentMode === "voice") {
        setVoiceCaption(d.reply);
        await playNeuralTts(d.reply, null, d.language || getSelectedLang(), myGen);
        if (myGen === voiceTurnGen) lastClearReplyFullySpoken = true;
      } else {
        lastClearReplyFullySpoken = true;
      }
    }
  } catch (err) {
    if (err.name === "AbortError") return;
    renderChatBubble("assistant", `Connection error: ${err.message}`);
  } finally {
    if (myGen === voiceTurnGen) {
      inFlightController = null;
      isSendingTurn = false;
    }
    btn.disabled = false;
    btn.textContent = "Send";
  }
}

function handleTurnMetadata(data) {
  const eng = document.getElementById("navEngineText");
  if (eng && data.engine) eng.textContent = data.engine;
  renderSessionHeader(data.verified_customer, data.ticket);
  updateTakeoverBanner(data.human_takeover, data.supervisor_name);

  if (data.verified_customer) {
    document.getElementById("smsBanner").classList.add("hidden");
  }

  if (data.demo_events && data.demo_events.length > 0) {
    const otpEvt = data.demo_events.find((e) => e.type === "sms_otp");
    if (otpEvt) {
      lastGeneratedOtp = otpEvt.otp;
      document.getElementById("smsMaskedPhone").textContent = `(${otpEvt.masked_phone})`;
      document.getElementById("smsOtpText").textContent = otpEvt.otp;
      document.getElementById("smsBanner").classList.remove("hidden");
    }
  }

  if (data.emails_sent && data.emails_sent.length > 0) {
    const latest = data.emails_sent[data.emails_sent.length - 1];
    document.getElementById("emailToastText").textContent = `📧 Sent to ${latest.to_email}: "${latest.subject}"`;
    document.getElementById("emailToast").classList.remove("hidden");
    refreshInboxCount();
  }
}

function updateTakeoverBanner(active, supervisorName) {
  const banner = document.getElementById("takeoverBanner");
  if (active) {
    document.getElementById("takeoverBannerText").textContent = `👨‍💼 Connected to ${supervisorName || "Tier-2 Human Supervisor"} (Mira AI Paused)`;
    banner.classList.remove("hidden");
  } else {
    banner.classList.add("hidden");
  }
}

async function pollSessionForSupervisorUpdates() {
  if (!currentSessionId || isSendingTurn || isCapturingUtterance || inFlightController || isMiraSpeaking) {
    return;
  }
  try {
    const r = await fetch(`/api/session/${encodeURIComponent(currentSessionId)}`);
    if (!r.ok) return;
    const state = await r.json();
    renderSessionHeader(state.verified_customer, state.ticket);
    updateTakeoverBanner(state.human_takeover, state.supervisor_name);
    if (typeof state.email_count === "number") updateInboxCountBadge(state.email_count);

    const msgs = state.messages || [];
    if (msgs.length > serverMsgCount) {
      const newMsgs = msgs.slice(serverMsgCount);
      serverMsgCount = msgs.length;
      for (const m of newMsgs) {
        if (m.role === "supervisor" || (m.role === "assistant" && m.content.includes("handed the session back"))) {
          renderChatBubble(m.role, m.content, [], m.sender);
          if (currentMode === "voice" && m.role === "supervisor" && !isCapturingUtterance) {
            setVoiceCaption(`${m.sender || "Supervisor"}: "${m.content}"`);
            await playNeuralTts(m.content, null, getSelectedLang(), voiceTurnGen);
          }
        }
      }
    }
  } catch (_) {}
}

function formatChatMessageHtml(text) {
  return escapeHtml(text)
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/`([^`]+)`/g, '<code class="inline-code">$1</code>');
}

function renderChatBubble(role, content, toolCalls = [], customSender = null, uiCards = []) {
  const area = document.getElementById("chatArea");
  const wrap = document.createElement("div");
  wrap.className = `msg ${role}`;

  const lbl = document.createElement("div");
  lbl.className = "msg-label";
  lbl.textContent = role === "user" ? "You" : role === "supervisor" ? `👨‍💼 ${customSender || "Human Supervisor"}` : "Mira";
  wrap.appendChild(lbl);

  const bub = document.createElement("div");
  bub.className = "msg-bubble";
  if (role === "assistant" || role === "supervisor") {
    bub.innerHTML = formatChatMessageHtml(content);
  } else {
    bub.textContent = content;
  }
  wrap.appendChild(bub);

  if (uiCards && uiCards.length > 0) {
    const cardsEl = buildRichCardsDOM(uiCards);
    if (cardsEl) wrap.appendChild(cardsEl);
  }

  if (toolCalls && toolCalls.length > 0) {
    const row = document.createElement("div");
    row.className = "tool-row";
    const jsonBox = document.createElement("div");
    jsonBox.className = "tool-json hidden";

    toolCalls.forEach((tc) => {
      const ok = tc.result && tc.result.ok !== false;
      const chip = document.createElement("span");
      chip.className = `tool-chip ${ok ? "" : "blocked"}`;
      chip.textContent = `${ok ? "⚡" : "🛡️"} ${tc.tool}`;
      chip.title = "Inspect backend API call";
      chip.addEventListener("click", () => {
        const pretty = JSON.stringify({ tool: tc.tool, args: tc.args, response: tc.result }, null, 2);
        if (!jsonBox.classList.contains("hidden") && jsonBox.textContent === pretty) {
          jsonBox.classList.add("hidden");
        } else {
          jsonBox.textContent = pretty;
          jsonBox.classList.remove("hidden");
        }
      });
      row.appendChild(chip);
    });
    wrap.appendChild(row);
    wrap.appendChild(jsonBox);
  }

  area.appendChild(wrap);
  area.scrollTop = area.scrollHeight;
}

// ============================================================================
// CONTINUOUS FULL-DUPLEX MICROPHONE + BARGE-IN ENGINE (NO DUAL-CTX CONFLICTS)
// ============================================================================
async function handleMainCallButton() {
  if (!callActive) {
    await startContinuousCall();
    return;
  }
  if (isMiraSpeaking || inFlightController) {
    interruptMiraImmediately(true);
    return;
  }
  if (isCapturingUtterance && utteranceChunks.length > 2) {
    dispatchUtteranceToMira();
  }
}

function interruptMiraImmediately(showVisualReaction = false) {
  const wasBusy = isMiraSpeaking || inFlightController !== null;
  voiceTurnGen++;
  if (inFlightController) {
    try { inFlightController.abort(); } catch (_) {}
    inFlightController = null;
  }
  isSendingTurn = false;
  stopLipSyncAnimation();
  if (activeAudioPlayer) {
    try {
      activeAudioPlayer.onended = null;
      activeAudioPlayer.onerror = null;
      activeAudioPlayer.pause();
      activeAudioPlayer.src = "";
    } catch (_) {}
    activeAudioPlayer = null;
  }
  isMiraSpeaking = false;
  if ("speechSynthesis" in window) window.speechSynthesis.cancel();
  document.getElementById("btnSendSpeechNow").classList.add("hidden");

  if (callActive) {
    if (showVisualReaction && wasBusy) {
      interruptedHoldUntil = Date.now() + 850;
      setOrb("interrupted", "Interrupted");
      setMouthInterruptedReaction();
      document.getElementById("callBtnText").textContent = "Listening";
      setTimeout(() => {
        if (callActive && voicePhase === "interrupted" && !isMiraSpeaking && !inFlightController) {
          resetMouthToSmile();
          setOrb(isCapturingUtterance ? "hearing" : "listening", isCapturingUtterance ? "Hearing You" : "Listening");
        }
      }, 860);
    } else {
      resetMouthToSmile();
      setOrb("listening", "Listening");
      document.getElementById("callBtnText").textContent = "Listening";
    }
    document.getElementById("btnCallToggle").classList.add("active");
  } else {
    resetMouthToSmile();
  }
}

async function startContinuousCall() {
  if (callActive) return;

  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    setOrb("idle", "Mic Blocked");
    return;
  }

  try {
    mediaStream = await navigator.mediaDevices.getUserMedia({
      audio: {
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
        channelCount: 1,
      },
    });

    const AudioContextCls = window.AudioContext || window.webkitAudioContext;
    try {
      audioCtx = new AudioContextCls({ sampleRate: 16000 });
    } catch (_) {
      audioCtx = new AudioContextCls();
    }
    if (audioCtx.state === "suspended") {
      await audioCtx.resume();
    }

    inputSampleRate = audioCtx.sampleRate;
    const source = audioCtx.createMediaStreamSource(mediaStream);

    // Channel 0 (Recording): 105Hz High-Pass removes AC/fan rumble, desk bumps & plosives while keeping full crisp consonants
    const hpRecord = audioCtx.createBiquadFilter();
    hpRecord.type = "highpass";
    hpRecord.frequency.value = 105;
    hpRecord.Q.value = 0.707;

    // Channel 1 (VAD / Barge-In Meter): 130Hz-3500Hz Natural Human Voice Bandpass (captures full normal voice warmth while filtering rumble & clicks)
    const hpVad = audioCtx.createBiquadFilter();
    hpVad.type = "highpass";
    hpVad.frequency.value = 130;
    hpVad.Q.value = 0.707;

    const lpVad = audioCtx.createBiquadFilter();
    lpVad.type = "lowpass";
    lpVad.frequency.value = 3500;
    lpVad.Q.value = 0.707;

    const merger = audioCtx.createChannelMerger(2);
    source.connect(hpRecord);
    hpRecord.connect(merger, 0, 0);

    source.connect(hpVad);
    hpVad.connect(lpVad);
    lpVad.connect(merger, 0, 1);

    scriptProcessor = audioCtx.createScriptProcessor(2048, 2, 1);
    audioFilterNodes = [source, hpRecord, hpVad, lpVad, merger];

    const zeroGain = audioCtx.createGain();
    zeroGain.gain.value = 0;

    callActive = true;
    preRollChunks = [];
    utteranceChunks = [];
    isCapturingUtterance = false;
    consecutiveVoiceFrames = 0;
    utteranceVoicedFrames = 0;
    utteranceInterruptedMira = false;
    interruptedReplySnapshot = "";
    calibrationCount = 0;
    calibrationAccum = 0.0;
    noiseFloor = 0.007;

    document.getElementById("btnHangup").classList.remove("hidden");
    document.getElementById("btnCallToggle").classList.add("active");
    document.getElementById("callBtnText").textContent = "Listening";
    setOrb("listening", "Listening");
    setVoiceCaption("");

    scriptProcessor.onaudioprocess = onContinuousAudioFrame;
    merger.connect(scriptProcessor);
    scriptProcessor.connect(zeroGain);
    zeroGain.connect(audioCtx.destination);
  } catch (err) {
    callActive = false;
    setOrb("idle", err.name === "NotAllowedError" ? "Mic Denied" : "Mic Error");
  }
}

function onContinuousAudioFrame(e) {
  if (!callActive) return;
  const rawRecord = e.inputBuffer.getChannelData(0);
  const vadBand = e.inputBuffer.numberOfChannels > 1 ? e.inputBuffer.getChannelData(1) : rawRecord;
  const frameCopy = new Float32Array(rawRecord);

  // Measure vocal-band RMS, transient crest factor (peak/rms), and Zero-Crossing Rate (ZCR)
  let sumSq = 0;
  let peak = 0;
  let zeroCrossings = 0;
  let prevSample = vadBand[0] || 0;
  for (let i = 0; i < vadBand.length; i++) {
    const s = vadBand[i];
    const abs = s < 0 ? -s : s;
    if (abs > peak) peak = abs;
    sumSq += s * s;
    if ((s >= 0 && prevSample < 0) || (s < 0 && prevSample >= 0)) {
      zeroCrossings++;
    }
    prevSample = s;
  }
  const rms = Math.sqrt(sumSq / vadBand.length);
  const crestFactor = rms > 0.0001 ? peak / rms : 99;
  const zcr = zeroCrossings / vadBand.length;
  // Reject razor-sharp impulse clicks (crestFactor > 7.8) while allowing natural speech consonants ('p', 't', 'k')
  const isVocalShape = crestFactor < 7.8 && zcr >= 0.007 && zcr <= 0.42;

  // Do NOT listen/self-abort during the 'thinking' window while waiting for Mira's reply!
  if (inFlightController !== null && !isMiraSpeaking) {
    return;
  }

  if (!isMiraSpeaking) {
    const eqEnergy = rms > Math.max(0.011, noiseFloor * 1.6) ? Math.min(1, (rms - noiseFloor) * 10.0) : 0;
    updateEqualizerBars(eqEnergy);
  }

  const now = Date.now();

  if (!isCapturingUtterance && !isMiraSpeaking && calibrationCount < 5) {
    calibrationCount++;
    calibrationAccum += rms;
    noiseFloor = Math.min(0.024, Math.max(0.005, calibrationAccum / calibrationCount));
  }

  // Speaker-onset guard for first 400ms of TTS playback while WebRTC echo cancellation converges
  const inSpeakerEchoGuard = isMiraSpeaking && now - miraSpeakingStartedTs < SPEAKER_ECHO_GUARD_MS;
  const startThreshold = isMiraSpeaking
    ? Math.max(inSpeakerEchoGuard ? 0.078 : BARGE_IN_MIN_RMS, noiseFloor * 3.8)
    : Math.max(LISTEN_VOICE_MIN_RMS, noiseFloor * 2.75);

  if (!isCapturingUtterance) {
    preRollChunks.push(frameCopy);
    if (preRollChunks.length > PRE_ROLL_MAX_CHUNKS) preRollChunks.shift();

    if (rms > startThreshold && isVocalShape) {
      consecutiveVoiceFrames++;
      // Require 5 loud vocal frames (~640ms) during Mira speaking, 3 clear vocal frames (~384ms) when silent
      const requiredFrames = isMiraSpeaking ? BARGE_IN_REQUIRED_FRAMES : LISTEN_REQUIRED_FRAMES;
      if (consecutiveVoiceFrames >= requiredFrames) {
        const didInterruptSpeaking = isMiraSpeaking;
        if (didInterruptSpeaking) {
          utteranceInterruptedMira = true;
          interruptedReplySnapshot = !lastClearReplyFullySpoken ? lastClearAssistantReply : "";
          interruptMiraImmediately(true);
        } else {
          utteranceInterruptedMira = false;
          interruptedReplySnapshot = "";
        }
        isCapturingUtterance = true;
        utteranceChunks = preRollChunks.slice();
        preRollChunks = [];
        utteranceStartTs = now;
        silenceStartTs = null;
        peakUtteranceRms = rms;
        utteranceVoicedFrames = requiredFrames;
        consecutiveVoiceFrames = 0;
        if (Date.now() >= interruptedHoldUntil) {
          setOrb("hearing", "Hearing You");
        }
        document.getElementById("callBtnText").textContent = "Send Now";
      }
    } else {
      consecutiveVoiceFrames = 0;
      if (!isMiraSpeaking && rms < LISTEN_VOICE_MIN_RMS * 1.35) {
        noiseFloor = Math.min(0.024, Math.max(0.005, noiseFloor * 0.93 + rms * 0.07));
      }
    }
  } else {
    utteranceChunks.push(frameCopy);
    if (rms > peakUtteranceRms) peakUtteranceRms = rms;
    if (rms >= LISTEN_VOICE_MIN_RMS * 0.78 && isVocalShape) {
      utteranceVoicedFrames++;
    }

    // Balanced silence cutoff: keeps softer trailing syllables intact while ignoring faint room hum
    const silenceCutoff = Math.max(0.012, Math.min(0.042, Math.max(noiseFloor * 1.85, peakUtteranceRms * 0.24)));

    if (rms > silenceCutoff && isVocalShape) {
      silenceStartTs = null;
    } else {
      if (!silenceStartTs) {
        silenceStartTs = now;
      } else if (now - silenceStartTs >= PAUSE_TO_REPLY_MS) {
        dispatchUtteranceToMira();
        return;
      }
    }

    if (now - utteranceStartTs >= MAX_UTTERANCE_MS) {
      dispatchUtteranceToMira();
    }
  }
}

async function dispatchUtteranceToMira() {
  if (!isCapturingUtterance) return;
  const captured = utteranceChunks.slice();
  const sr = inputSampleRate;
  const wasInterrupting = utteranceInterruptedMira;
  const prevReplySnap = interruptedReplySnapshot;
  const voicedCount = utteranceVoicedFrames;
  const peakRms = peakUtteranceRms;

  isCapturingUtterance = false;
  utteranceChunks = [];
  silenceStartTs = null;
  utteranceVoicedFrames = 0;
  utteranceInterruptedMira = false;
  interruptedReplySnapshot = "";
  updateEqualizerBars(0);

  // Drop brief or weak background blips locally before hitting STT (unless recovering an interrupted turn)
  if (!wasInterrupting && (captured.length < 3 || voicedCount < 2 || peakRms < LISTEN_VOICE_MIN_RMS * 0.9)) {
    setOrb("listening", "Listening");
    document.getElementById("callBtnText").textContent = "Listening";
    return;
  }
  if (captured.length < 2) return;

  const myGen = ++voiceTurnGen;
  const ctrl = new AbortController();
  inFlightController = ctrl;
  isSendingTurn = true;

  setOrb("thinking", "Thinking");
  document.getElementById("callBtnText").textContent = "Thinking";
  document.getElementById("btnSendSpeechNow").classList.remove("hidden");

  const wavBlob = buildNormalizedWav16k(captured, sr);
  const fd = new FormData();
  fd.append("session_id", currentSessionId);
  fd.append("lang", getSelectedLang());
  fd.append("interrupted_mira", wasInterrupting ? "true" : "false");
  fd.append("previous_clear_message", lastClearUserMessage || "");
  fd.append("previous_message_unanswered", !lastClearMessageAnswered ? "true" : "false");
  fd.append("interrupted_reply", prevReplySnap || "");
  fd.append("audio", wavBlob, "voice.wav");

  try {
    const r = await fetch("/api/voice/talk", {
      method: "POST",
      body: fd,
      signal: ctrl.signal,
    });
    const d = await r.json();

    if (myGen !== voiceTurnGen || !callActive) return;
    inFlightController = null;
    isSendingTurn = false;

    // Quietly ignore micro-blips flagged as pure non-speech noise
    if (d.ignored_noise || (!d.ok && !d.reply)) {
      document.getElementById("btnSendSpeechNow").classList.add("hidden");
      setOrb("listening", "Listening");
      document.getElementById("callBtnText").textContent = "Listening";
      return;
    }

    // Handle gibberish / unclear voice captures seamlessly
    if (d.unclear_input) {
      if (d.fallback_mode === "replayed_previous_message") {
        // Answered the user's previous clear message that had been cut off!
        lastClearMessageAnswered = true;
        lastClearAssistantReply = d.reply || "";
        lastClearReplyFullySpoken = false;
        if (typeof d.message_count === "number") serverMsgCount = d.message_count;
        handleTurnMetadata(d);
        renderChatBubble("assistant", d.reply, d.tool_calls || [], null, d.ui_cards || []);
        setVoiceCaption(d.reply);
        await playStreamingSentenceQueue(
          d.audio_base64,
          d.remaining_sentences || [],
          d.language || getSelectedLang(),
          myGen,
          d.reply
        );
        if (myGen === voiceTurnGen && !isCapturingUtterance) {
          lastClearReplyFullySpoken = true;
        }
      } else if (d.fallback_mode === "resumed_interrupted_reply") {
        // Background noise interrupted Mira mid-sentence — speak the resumed previous answer out loud without duplicating chat bubbles!
        setVoiceCaption(d.reply);
        await playStreamingSentenceQueue(
          d.audio_base64,
          d.remaining_sentences || [],
          d.language || getSelectedLang(),
          myGen,
          d.reply
        );
        if (myGen === voiceTurnGen && !isCapturingUtterance) {
          lastClearReplyFullySpoken = true;
        }
      } else {
        // Ask the user out loud to repeat because the audio was gibberish / unclear
        setVoiceCaption(d.reply);
        await playStreamingSentenceQueue(
          d.audio_base64,
          d.remaining_sentences || [],
          d.language || getSelectedLang(),
          myGen,
          d.reply
        );
      }

      if (myGen === voiceTurnGen && callActive && !isCapturingUtterance) {
        resetMouthToSmile();
        setOrb("listening", "Listening");
        document.getElementById("callBtnText").textContent = "Listening";
        document.getElementById("btnCallToggle").classList.add("active");
      }
      return;
    }

    if (!d.transcript) {
      document.getElementById("btnSendSpeechNow").classList.add("hidden");
      setOrb("listening", "Listening");
      document.getElementById("callBtnText").textContent = "Listening";
      return;
    }

    // Valid, clear spoken turn! Save as our latest clear message anchor
    lastClearUserMessage = d.transcript;
    lastClearMessageAnswered = true;
    lastClearAssistantReply = d.reply || "";
    lastClearReplyFullySpoken = false;

    if (typeof d.message_count === "number") serverMsgCount = d.message_count;
    renderChatBubble("user", `🎙️ ${d.transcript}`);
    handleTurnMetadata(d);

    if (d.human_takeover && !d.reply) {
      lastClearReplyFullySpoken = true;
      document.getElementById("btnSendSpeechNow").classList.add("hidden");
      setVoiceCaption(`You: "${d.transcript}"`);
      setOrb("listening", "Supervisor Live");
      return;
    }

    renderChatBubble("assistant", d.reply, d.tool_calls || [], null, d.ui_cards || []);
    setVoiceCaption(d.reply);

    await playStreamingSentenceQueue(
      d.audio_base64,
      d.remaining_sentences || [],
      d.language || getSelectedLang(),
      myGen,
      d.reply
    );

    if (myGen === voiceTurnGen && !isCapturingUtterance) {
      lastClearReplyFullySpoken = true;
    }
    if (myGen === voiceTurnGen && callActive && !isCapturingUtterance) {
      resetMouthToSmile();
      setOrb("listening", "Listening");
      document.getElementById("callBtnText").textContent = "Listening";
      document.getElementById("btnCallToggle").classList.add("active");
    }
  } catch (err) {
    if (err.name === "AbortError") return;
    if (myGen === voiceTurnGen) {
      inFlightController = null;
      isSendingTurn = false;
      document.getElementById("btnSendSpeechNow").classList.add("hidden");
      setOrb("listening", "Listening");
    }
  }
}

function endVoiceCall() {
  callActive = false;
  isCapturingUtterance = false;
  utteranceChunks = [];
  preRollChunks = [];
  interruptMiraImmediately(false);

  if (scriptProcessor) {
    try { scriptProcessor.disconnect(); } catch (_) {}
    scriptProcessor = null;
  }
  if (audioFilterNodes && audioFilterNodes.length) {
    audioFilterNodes.forEach((n) => {
      try { n.disconnect(); } catch (_) {}
    });
    audioFilterNodes = [];
  }
  if (audioCtx) {
    try { audioCtx.close(); } catch (_) {}
    audioCtx = null;
  }
  if (mediaStream) {
    mediaStream.getTracks().forEach((t) => t.stop());
    mediaStream = null;
  }

  document.getElementById("btnHangup").classList.add("hidden");
  document.getElementById("btnSendSpeechNow").classList.add("hidden");
  document.getElementById("btnCallToggle").classList.remove("active");
  document.getElementById("callBtnText").textContent = "Start Call";
  updateEqualizerBars(0);
  resetMouthToSmile();
  setOrb("idle", "Ready");
}

async function fetchTtsChunkBase64(text, lang, gen) {
  if (gen !== voiceTurnGen) return null;
  try {
    const r = await fetch("/api/voice/tts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, lang }),
    });
    if (gen !== voiceTurnGen || !r.ok) return null;
    return (await r.json()).audio_base64 || null;
  } catch (_) {
    return null;
  }
}

function playSingleBase64Clip(b64, gen) {
  return new Promise((resolve) => {
    if (!b64 || gen !== voiceTurnGen) {
      resolve();
      return;
    }
    const audio = new Audio(`data:audio/mp3;base64,${b64}`);
    activeAudioPlayer = audio;
    // Use zero-AudioContext procedural lip-sync so WebRTC Echo Cancellation on the 16kHz mic stays 100% intact!
    startProceduralLipSync();
    const done = () => {
      if (activeAudioPlayer === audio) activeAudioPlayer = null;
      stopLipSyncAnimation();
      resolve();
    };
    audio.onended = done;
    audio.onerror = done;
    audio.play().catch(done);
  });
}

async function playStreamingSentenceQueue(firstB64, remainingSentences, lang = "auto", expectedGen = null, fallbackFullText = "") {
  const gen = expectedGen ?? voiceTurnGen;
  if (gen !== voiceTurnGen) return;

  if (!firstB64 && fallbackFullText) {
    await playNeuralTts(fallbackFullText, null, lang, gen);
    return;
  }
  if (!firstB64) return;

  const prefetchPromises = (remainingSentences || []).map((s) => fetchTtsChunkBase64(s, lang, gen));

  isMiraSpeaking = true;
  miraSpeakingStartedTs = Date.now();
  consecutiveVoiceFrames = 0;
  setOrb("speaking", "Speaking");
  document.getElementById("callBtnText").textContent = "Interrupt";
  document.getElementById("btnSendSpeechNow").classList.remove("hidden");

  await playSingleBase64Clip(firstB64, gen);

  for (const prom of prefetchPromises) {
    if (gen !== voiceTurnGen) break;
    let nextB64 = null;
    try { nextB64 = await prom; } catch (_) {}
    if (!nextB64 || gen !== voiceTurnGen) continue;
    await playSingleBase64Clip(nextB64, gen);
  }

  if (gen === voiceTurnGen) {
    isMiraSpeaking = false;
    resetMouthToSmile();
    updateEqualizerBars(0);
    document.getElementById("btnSendSpeechNow").classList.add("hidden");
  }
}

async function playNeuralTts(text, b64Audio, lang = "auto", expectedGen = null) {
  const gen = expectedGen ?? voiceTurnGen;
  if (gen !== voiceTurnGen) return;

  let b64 = b64Audio;
  if (!b64) {
    const ttsCtrl = new AbortController();
    inFlightController = ttsCtrl;
    try {
      const r = await fetch("/api/voice/tts", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text, lang }),
        signal: ttsCtrl.signal,
      });
      if (gen !== voiceTurnGen) return;
      if (r.ok) b64 = (await r.json()).audio_base64;
    } catch (e) {
      if (e.name === "AbortError") return;
    } finally {
      if (inFlightController === ttsCtrl) inFlightController = null;
    }
  }

  if (!b64 || gen !== voiceTurnGen) return;

  isMiraSpeaking = true;
  miraSpeakingStartedTs = Date.now();
  consecutiveVoiceFrames = 0;
  setOrb("speaking", "Speaking");
  document.getElementById("callBtnText").textContent = "Interrupt";
  document.getElementById("btnSendSpeechNow").classList.remove("hidden");

  await playSingleBase64Clip(b64, gen);

  if (gen === voiceTurnGen) {
    isMiraSpeaking = false;
    resetMouthToSmile();
    updateEqualizerBars(0);
    document.getElementById("btnSendSpeechNow").classList.add("hidden");
    if (!callActive) {
      setOrb("idle", "Ready");
      document.getElementById("callBtnText").textContent = "Start Call";
    }
  }
}

function setOrb(state, title) {
  voicePhase = state;
  document.getElementById("voiceOrb").className = `avatar-stage ${state}`;
  document.getElementById("voiceStateTitle").textContent = title;
}

function setVoiceCaption(text) {
  const tr = document.getElementById("voiceTranscript");
  if (!tr) return;
  tr.textContent = text || "";
  tr.classList.toggle("hidden", !captionsVisible || !text);
}

function updateEqualizerBars(normLevel) {
  const bars = document.querySelectorAll("#voiceEqBars .eq-bar");
  if (!bars.length) return;
  const weights = [0.55, 0.85, 1.0, 0.8, 0.5];
  bars.forEach((b, idx) => {
    const jitter = normLevel > 0.03 ? 0.85 + Math.random() * 0.3 : 1;
    const h = Math.max(4, Math.min(22, Math.round(4 + normLevel * 18 * weights[idx] * jitter)));
    b.style.height = `${h}px`;
  });
}

function startProceduralLipSync() {
  stopLipSyncAnimation();
  const smile = document.getElementById("mouthSmile");
  const open = document.getElementById("mouthOpen");
  const teeth = document.getElementById("mouthTeeth");
  if (!smile || !open) return;

  let t = 0;
  const step = () => {
    if (!isMiraSpeaking) {
      resetMouthToSmile();
      return;
    }
    t += 0.25;
    const energy = Math.max(0, 0.44 + 0.5 * Math.sin(t) * Math.cos(t * 0.61));
    updateEqualizerBars(energy);
    if (energy < 0.12) {
      smile.classList.remove("hidden");
      open.classList.add("hidden");
      teeth?.classList.add("hidden");
    } else {
      smile.classList.add("hidden");
      open.classList.remove("hidden");
      open.setAttribute("rx", (6.4 + energy * 3.2).toFixed(2));
      open.setAttribute("ry", (1.8 + energy * 4.8).toFixed(2));
      teeth?.classList.toggle("hidden", energy < 0.3);
    }
    lipSyncRaf = requestAnimationFrame(step);
  };
  lipSyncRaf = requestAnimationFrame(step);
}

function stopLipSyncAnimation() {
  if (lipSyncRaf) {
    cancelAnimationFrame(lipSyncRaf);
    lipSyncRaf = null;
  }
}

function setMouthInterruptedReaction() {
  const smile = document.getElementById("mouthSmile");
  const open = document.getElementById("mouthOpen");
  const teeth = document.getElementById("mouthTeeth");
  if (!smile || !open) return;
  smile.classList.add("hidden");
  teeth?.classList.add("hidden");
  open.classList.remove("hidden");
  open.setAttribute("rx", "4.4");
  open.setAttribute("ry", "3.2");
}

function resetMouthToSmile() {
  stopLipSyncAnimation();
  document.getElementById("mouthSmile")?.classList.remove("hidden");
  document.getElementById("mouthOpen")?.classList.add("hidden");
  document.getElementById("mouthTeeth")?.classList.add("hidden");
}

// ============================================================================
// RICH INTERACTIVE CHAT CARDS & TRANSACTIONAL EMAIL INBOX
// ============================================================================
function updateInboxCountBadge(count) {
  const badge = document.getElementById("emailCountBadge");
  if (!badge) return;
  badge.textContent = String(count);
  badge.classList.toggle("hidden", count <= 0);
}

async function refreshInboxCount() {
  if (!currentSessionId) return;
  try {
    const r = await fetch(`/api/emails?session_id=${encodeURIComponent(currentSessionId)}`);
    if (r.ok) {
      const d = await r.json();
      updateInboxCountBadge((d.emails || []).length);
    }
  } catch (_) {}
}

window.openCustomerInbox = async function () {
  const modal = document.getElementById("inboxModal");
  const list = document.getElementById("inboxEmailsList");
  modal.classList.remove("hidden");
  list.innerHTML = `<div style="color:var(--muted); font-size:13px;">Loading receipts...</div>`;

  try {
    const r = await fetch(`/api/emails?session_id=${encodeURIComponent(currentSessionId || "")}`);
    const d = await r.json();
    const emails = d.emails || [];
    updateInboxCountBadge(emails.length);

    if (emails.length === 0) {
      list.innerHTML = `<div class="email-card" style="color:var(--muted); font-size:13.5px;">No confirmation emails sent in this session yet. Once Mira reconciles a payment, updates an address, or processes a refund, your official receipt email will appear here!</div>`;
      return;
    }

    list.innerHTML = emails
      .map(
        (em) => `
      <div class="email-card">
        <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:6px;">
          <span class="pill pill-green">${escapeHtml(em.category)}</span>
          <span style="font-size:11.5px; color:var(--muted);">${escapeHtml(em.created_at)}</span>
        </div>
        <div style="font-weight:700; font-size:14.5px; margin-bottom:3px;">${escapeHtml(em.subject)}</div>
        <div style="font-size:12px; color:var(--muted); margin-bottom:10px;">To: <strong>${escapeHtml(em.to_email)}</strong> ${em.reference_id ? `• Ref: <span class="mono">${escapeHtml(em.reference_id)}</span>` : ""}</div>
        <div style="background:#080c14; border:1px solid var(--border); border-radius:9px; padding:11px 13px; font-size:12.5px; color:var(--text-soft); white-space:pre-wrap; line-height:1.5;">${escapeHtml(em.body_text)}</div>
      </div>`
      )
      .join("");
  } catch (err) {
    list.innerHTML = `<div style="color:#fca5a5;">Failed to load emails: ${escapeHtml(err.message)}</div>`;
  }
};

window.quickCardAction = function (actionType, orderId) {
  if (actionType === "sync") {
    sendSupportMessage(`Please sync my captured payment for ${orderId}`);
  } else if (actionType === "address") {
    const inp = document.getElementById("supportInput");
    setSupportMode("chat");
    inp.value = `Update delivery address for ${orderId} to `;
    inp.focus();
  } else if (actionType === "cancel") {
    sendSupportMessage(`Please cancel order ${orderId}`);
  } else if (actionType === "refund") {
    sendSupportMessage(`My item in ${orderId} arrived damaged, please process a refund`);
  } else if (actionType === "inspect") {
    sendSupportMessage(`Check order details for ${orderId}`);
  }
};

function buildRichCardsDOM(uiCards) {
  const stack = document.createElement("div");
  stack.className = "rich-cards-stack";

  uiCards.forEach((c) => {
    if (c.card_type === "order_tracking") {
      const card = document.createElement("div");
      card.className = "rich-card";
      const itemsSummary = (c.items || []).map((i) => `${i.qty}x ${i.name}`).join(", ") || "Order Item";
      const steps = ["Placed", "Paid", "In Transit", "Delivered"];
      const sIdx = typeof c.step_index === "number" ? c.step_index : -1;

      const stepperHtml =
        sIdx >= 0
          ? `<div class="stepper">
              ${steps
                .map((lbl, idx) => {
                  const cls = idx < sIdx ? "done" : idx === sIdx ? "current" : "";
                  const icon = idx < sIdx || (idx === 3 && sIdx === 3) ? "✓" : idx + 1;
                  return `<div class="step-node ${cls}">
                    <div class="step-dot">${icon}</div>
                    <div class="step-lbl">${lbl}</div>
                  </div>`;
                })
                .join("")}
            </div>`
          : "";

      let actionBtns = "";
      if (c.status === "PAYMENT_PENDING") {
        actionBtns += `<button class="btn btn-xs btn-primary" onclick="quickCardAction('sync', '${c.order_id}')">⚡ Sync Payment</button>`;
      } else if (c.status === "CONFIRMED" || c.status === "PROCESSING") {
        actionBtns += `<button class="btn btn-xs btn-ghost" onclick="quickCardAction('address', '${c.order_id}')">📍 Edit Address</button>`;
        actionBtns += `<button class="btn btn-xs btn-danger-soft" onclick="quickCardAction('cancel', '${c.order_id}')">✕ Cancel Order</button>`;
      } else if (c.status === "DELIVERED") {
        actionBtns += `<button class="btn btn-xs btn-ghost" onclick="quickCardAction('refund', '${c.order_id}')">💸 Request Refund</button>`;
      }
      if (c.email_id) {
        actionBtns += `<button class="btn btn-xs btn-success-soft" onclick="openCustomerInbox()">📧 View Email Receipt</button>`;
      }

      card.innerHTML = `
        <div class="rc-top">
          <span class="rc-id">${escapeHtml(c.order_id)}</span>
          <span class="pill ${statusPillClass(c.status)}">${escapeHtml(c.status)}</span>
        </div>
        ${c.highlight ? `<div class="rc-highlight">✨ ${escapeHtml(c.highlight)}</div>` : ""}
        <div class="rc-item-line">${escapeHtml(itemsSummary)} &bull; $${Number(c.amount || 0).toFixed(2)}</div>
        ${stepperHtml}
        <div class="rc-meta-box">
          <div>🚚 <strong>${escapeHtml(c.carrier)}</strong> (<span class="mono">${escapeHtml(c.tracking_id)}</span>) &bull; ${escapeHtml(c.current_hub)}</div>
          <div>📅 <strong>ETA:</strong> ${escapeHtml(c.eta)} &bull; <strong>Payment:</strong> ${escapeHtml(c.payment_status)} (${escapeHtml(c.gateway_ref)})</div>
          <div>📍 ${escapeHtml(c.shipping_address)}</div>
        </div>
        ${actionBtns ? `<div class="rc-actions">${actionBtns}</div>` : ""}
      `;
      stack.appendChild(card);
    } else if (c.card_type === "refund_receipt") {
      const card = document.createElement("div");
      card.className = "rich-card refund";
      card.innerHTML = `
        <div class="rc-top">
          <span style="font-weight:800; color:#6ee7b7; font-size:14px;">✅ ${escapeHtml(c.title)}</span>
          <span class="mono" style="font-weight:800; font-size:15.5px; color:#fff;">$${Number(c.amount || 0).toFixed(2)}</span>
        </div>
        <div class="rc-item-line">${escapeHtml(c.order_id)} &bull; ${escapeHtml(c.item_name)}</div>
        <div class="rc-meta-box" style="margin-top:10px;">
          <div><strong>Refund Reference:</strong> <span class="mono" style="color:#6ee7b7;">${escapeHtml(c.refund_ref)}</span></div>
          <div><strong>Destination:</strong> ${escapeHtml(c.payment_method)} &bull; <strong>Settlement:</strong> 2–4 Business Days</div>
          ${c.ticket_id ? `<div><strong>Ticket:</strong> <span class="mono">${escapeHtml(c.ticket_id)}</span></div>` : ""}
        </div>
        <div class="rc-actions">
          <button class="btn btn-xs btn-success-soft" onclick="openCustomerInbox()">📧 Open Official Receipt Email</button>
        </div>
      `;
      stack.appendChild(card);
    } else if (c.card_type === "escalation_card") {
      const card = document.createElement("div");
      card.className = "rich-card escalation";
      card.innerHTML = `
        <div class="rc-top">
          <span style="font-weight:800; color:#fcd34d; font-size:13.5px;">🛡️ Escalated to Tier-2 Supervisor</span>
          <span class="pill pill-red">${escapeHtml(c.priority || "HIGH")} PRIORITY</span>
        </div>
        <div class="rc-meta-box" style="margin-top:10px;">
          <div><strong>Ticket ID:</strong> <span class="mono">${escapeHtml(c.ticket_id || "Assigned")}</span> ${c.order_id ? `&bull; <strong>Order:</strong> <span class="mono">${escapeHtml(c.order_id)}</span>` : ""}</div>
          <div>${escapeHtml(c.reason)}</div>
        </div>
      `;
      stack.appendChild(card);
    } else if (c.card_type === "orders_list") {
      const card = document.createElement("div");
      card.className = "rich-card";
      const btns = (c.orders || [])
        .map(
          (o) => `
          <button class="mini-order-btn" onclick="quickCardAction('inspect', '${o.order_id}')">
            <div style="display:flex; justify-content:space-between; align-items:center;">
              <span class="mono" style="font-weight:800; color:#a5b4fc; font-size:12px;">${escapeHtml(o.order_id)}</span>
              <span class="pill ${statusPillClass(o.status)}" style="font-size:9.5px; padding:1px 6px;">${escapeHtml(o.status)}</span>
            </div>
            <div style="font-size:12px; font-weight:600; margin-top:4px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">${escapeHtml(o.item_name)}</div>
            <div style="font-size:11.5px; color:var(--muted);">$${Number(o.amount || 0).toFixed(2)}</div>
          </button>`
        )
        .join("");
      card.innerHTML = `
        <div class="rc-top">
          <span style="font-weight:700; font-size:13px;">📦 Your Recent Orders (Click any order to inspect)</span>
        </div>
        <div class="mini-orders-grid">${btns}</div>
      `;
      stack.appendChild(card);
    }
  });

  return stack.children.length > 0 ? stack : null;
}

// Anti-aliased downsample + Peak Volume Normalization to 16kHz 16-bit Mono PCM WAV
function buildNormalizedWav16k(chunks, sourceRate) {
  const targetRate = 16000;
  let total = 0;
  for (const c of chunks) total += c.length;
  const merged = new Float32Array(total);
  let off = 0;
  for (const c of chunks) {
    merged.set(c, off);
    off += c.length;
  }

  const ratio = sourceRate / targetRate;
  const newLen = Math.max(1, Math.round(merged.length / ratio));
  const resampled = new Float32Array(newLen);
  for (let i = 0; i < newLen; i++) {
    const start = Math.floor(i * ratio);
    const end = Math.min(merged.length, Math.max(start + 1, Math.floor((i + 1) * ratio)));
    let sum = 0;
    for (let j = start; j < end; j++) sum += merged[j];
    resampled[i] = sum / (end - start);
  }

  let peak = 0;
  const skipSamples = Math.min(resampled.length, 400);
  for (let i = skipSamples; i < resampled.length; i++) {
    const abs = Math.abs(resampled[i]);
    if (abs > peak) peak = abs;
  }
  // Balanced 5x max gain for normal comfortable voice volume without amplifying faint room hiss (< 0.014)
  const gain = peak >= 0.014 ? Math.min(5.0, 0.85 / peak) : 1.0;

  const pcm = new Int16Array(newLen);
  for (let i = 0; i < newLen; i++) {
    const s = Math.max(-1, Math.min(1, resampled[i] * gain));
    pcm[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
  }

  const buf = new ArrayBuffer(44 + pcm.length * 2);
  const v = new DataView(buf);
  const ws = (p, s) => { for (let i = 0; i < s.length; i++) v.setUint8(p + i, s.charCodeAt(i)); };
  ws(0, "RIFF");
  v.setUint32(4, 36 + pcm.length * 2, true);
  ws(8, "WAVE");
  ws(12, "fmt ");
  v.setUint32(16, 16, true);
  v.setUint16(20, 1, true);
  v.setUint16(22, 1, true);
  v.setUint32(24, targetRate, true);
  v.setUint32(28, targetRate * 2, true);
  v.setUint16(32, 2, true);
  v.setUint16(34, 16, true);
  ws(36, "data");
  v.setUint32(40, pcm.length * 2, true);
  for (let i = 0, b = 44; i < pcm.length; i++, b += 2) v.setInt16(b, pcm[i], true);
  return new Blob([buf], { type: "audio/wav" });
}
