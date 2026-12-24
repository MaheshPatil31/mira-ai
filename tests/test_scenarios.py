import asyncio
import os

os.environ["MIRA_TEST_FORCE_LOCAL"] = "1"

import httpx

from backend.main import app


async def run_all_verifications() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 0. Verify all multi-page HTML routes render cleanly
        for route in ["/", "/store", "/support", "/crm"]:
            page = await client.get(route)
            assert page.status_code == 200, f"Route {route} failed with {page.status_code}"

        # Verify Gemini tool declarations contain zero empty properties:{} schemas
        from backend.mira_agent import _build_gemini_fn_declarations
        g_decls = _build_gemini_fn_declarations()
        assert len(g_decls) >= 10
        for d in g_decls:
            if "parameters" in d:
                assert bool(d["parameters"].get("properties")), f"Empty properties in {d['name']}"

        # Verify GET /api/settings/key endpoint works
        ks = await client.get("/api/settings/key")
        assert ks.status_code == 200 and "provider" in ks.json()

        # Reset database cleanly
        r = await client.post("/api/admin/reset")
        assert r.status_code == 200 and r.json()["ok"] is True

        # Create session & verify GET /api/session/{sid}
        s = await client.post("/api/session/new", json={"channel": "chat"})
        sid = s.json()["session_id"]
        s_state = await client.get(f"/api/session/{sid}")
        assert s_state.status_code == 200 and s_state.json()["session_id"] == sid

        # Phase 3 Knowledge Base Test (Public troubleshooting & policy WITHOUT OTP!)
        t_kb = await client.post(
            "/api/chat",
            json={"session_id": sid, "message": "My Nova AirBuds left earbud is not pairing on Bluetooth, how do I reset it?"},
        )
        d_kb = t_kb.json()
        assert d_kb["verified_customer"] is None
        assert any(tc["tool"] == "search_knowledge_base" and tc["result"]["ok"] is True for tc in d_kb["tool_calls"])
        assert "Factory Reset" in d_kb["reply"] or "10 seconds" in d_kb["reply"]

        # Test creating a brand-new KB article from CRM and searching it
        kb_create = await client.post(
            "/api/kb",
            json={
                "category": "Policy",
                "title": "Smart Fitness Band Water Resistance Policy",
                "keywords": "fitness band swim water resistance ip68",
                "content": "Rated IP68 up to 1.5m freshwater for 30 minutes; saltwater swimming is not covered.",
            },
        )
        assert kb_create.status_code == 200 and kb_create.json()["ok"] is True

        # Guardrail Test A: Unverified user asks for order details -> BLOCKED
        t0 = await client.post("/api/chat", json={"session_id": sid, "message": "Check ORD-1001 status"})
        d0 = t0.json()
        assert d0["verified_customer"] is None
        assert any(tc["result"].get("error_code") == "UNVERIFIED_SESSION" for tc in d0["tool_calls"])

        # Step B: Send phone number -> Receive simulated OTP
        t1 = await client.post("/api/chat", json={"session_id": sid, "message": "My phone number is 9876543210"})
        d1 = t1.json()
        otp_event = next(e for e in d1["demo_events"] if e["type"] == "sms_otp")
        real_otp = otp_event["otp"]

        # Guardrail Test C: Wrong OTP -> BLOCKED
        bad_otp = "000000" if real_otp != "000000" else "999999"
        t_bad = await client.post("/api/chat", json={"session_id": sid, "message": f"My OTP is {bad_otp}"})
        assert t_bad.json()["verified_customer"] is None

        # Step D: Correct OTP -> Verified (and solves prior ORD-1001 intent automatically!)
        t_ok = await client.post("/api/chat", json={"session_id": sid, "message": f"My OTP is {real_otp}"})
        d_ok = t_ok.json()
        assert d_ok["verified_customer"]["id"] == "CUST-101"

        # Scenario 1: ORD-1001 Payment Sync (Idempotent / Confirmed)
        s1 = await client.post(
            "/api/chat",
            json={"session_id": sid, "message": "Money was deducted for ORD-1001 via UPI, is it confirmed?"},
        )
        assert "ORD-1001" in s1.json()["reply"]

        # Scenario 2: ORD-1002 Address Change Before Dispatch -> SUCCESS
        s2 = await client.post(
            "/api/chat",
            json={
                "session_id": sid,
                "message": "Please update delivery address for ORD-1002 to 88 Koramangala 4th Block, Bengaluru 560034",
            },
        )
        assert any(tc["tool"] == "update_delivery_address" and tc["result"]["ok"] is True for tc in s2.json()["tool_calls"])

        # Scenario 3: ORD-1003 Address Change After Dispatch (IN_TRANSIT) -> BLOCKED + Courier Request
        s3 = await client.post(
            "/api/chat",
            json={
                "session_id": sid,
                "message": "Change delivery address for ORD-1003 to 19 Whitefield Main Road, Bengaluru 560066",
            },
        )
        assert any(
            tc["tool"] == "update_delivery_address"
            and tc["result"].get("error_code") == "ALREADY_DISPATCHED_COURIER_REQUEST_LOGGED"
            for tc in s3.json()["tool_calls"]
        )

        # Scenario 4: ORD-1004 Damaged Item ($28 < $50 limit) -> Instant Auto-Refund + Rich Refund Receipt Card + Email!
        s4 = await client.post(
            "/api/chat",
            json={"session_id": sid, "message": "ORD-1004 arrived damaged, please refund it"},
        )
        d4 = s4.json()
        assert any(tc["tool"] == "process_refund" and tc["result"]["ok"] is True for tc in d4["tool_calls"])
        assert any(c["card_type"] == "refund_receipt" and c["order_id"] == "ORD-1004" for c in d4["ui_cards"])
        assert len(d4["emails_sent"]) >= 1

        # Verify GET /api/emails returns sent transactional confirmation emails
        em_resp = await client.get(f"/api/emails?session_id={sid}")
        assert em_resp.status_code == 200 and len(em_resp.json()["emails"]) >= 2

        # Scenario 5: ORD-1005 High-Value Monitor ($240 > $50 limit) -> Guardrail Blocks & Escalates to Human
        s5 = await client.post(
            "/api/chat",
            json={"session_id": sid, "message": "The monitor in ORD-1005 arrived damaged, I need a refund", "channel": "voice"},
        )
        d5 = s5.json()
        assert any(
            tc["tool"] == "process_refund"
            and tc["result"].get("error_code") == "EXCEEDS_TIER1_REFUND_LIMIT_ESCALATED"
            for tc in d5["tool_calls"]
        )
        esc_ticket_id = d5["ticket"]["id"]
        assert d5["ticket"]["status"] == "ESCALATED_TO_HUMAN"

        # Phase 3 Live Human-Supervisor Takeover Test:
        # 1. Supervisor takes over the live chat
        to_start = await client.post(
            f"/api/admin/tickets/{esc_ticket_id}/takeover",
            json={"active": True, "supervisor_name": "Rahul (Tier-2 Supervisor)"},
        )
        assert to_start.status_code == 200 and to_start.json()["human_takeover"] is True

        # 2. Customer sends a message while supervisor takeover is active -> Mira stays paused!
        c_during_to = await client.post(
            "/api/chat",
            json={"session_id": sid, "message": "Hi Rahul, the box was crushed on arrival."},
        )
        assert c_during_to.json()["human_takeover"] is True
        assert c_during_to.json()["reply"] == ""

        # 3. Supervisor sends a live reply -> stored in session messages for customer polling
        sup_msg = await client.post(
            f"/api/admin/tickets/{esc_ticket_id}/reply",
            json={"message": "Thanks Aarav, I am approving your $240 exception refund right now!"},
        )
        assert sup_msg.status_code == 200
        conv = (await client.get(f"/api/admin/tickets/{esc_ticket_id}/conversation")).json()
        assert any(m["role"] == "supervisor" and "$240 exception" in m["content"] for m in conv["messages"])

        # 4. Tier-2 Supervisor approves the escalated $240 refund (which also releases takeover back to Mira!)
        sup = await client.post(
            f"/api/admin/tickets/{esc_ticket_id}/action",
            json={"action": "approve_refund", "note": "Approved damaged monitor claim"},
        )
        assert sup.status_code == 200 and sup.json()["ok"] is True

        # Scenario 6: ORD-1006 Delivered 20 Days Ago (> 7-Day Window) -> Guardrail Blocks
        s6 = await client.post(
            "/api/chat",
            json={"session_id": sid, "message": "I want a refund for ORD-1006"},
        )
        assert any(
            tc["tool"] == "process_refund" and tc["result"].get("error_code") == "RETURN_WINDOW_EXPIRED"
            for tc in s6.json()["tool_calls"]
        )

        # Cross-tenant Ownership Guardrail Test: Try reading ORD-2001 (owned by another customer) -> BLOCKED
        s_cross = await client.post(
            "/api/chat",
            json={"session_id": sid, "message": "Check status of ORD-2001"},
        )
        assert any(
            tc["result"].get("error_code") == "ACCESS_DENIED_NOT_OWNER" for tc in s_cross.json()["tool_calls"]
        )

        # Phase 2 Storefront Tests:
        # 1. Place a live storefront order with payment_glitch for a brand-new customer
        cat = await client.get("/api/store/catalog")
        assert cat.status_code == 200 and len(cat.json()["products"]) >= 6

        co1 = await client.post(
            "/api/store/checkout",
            json={
                "customer_name": "Rohan Verma",
                "customer_phone": "9988776655",
                "customer_email": "rohan@example.com",
                "shipping_address": "14 Banjara Hills, Hyderabad 500034",
                "payment_method": "UPI",
                "scenario_mode": "payment_glitch",
                "items": [{"sku": "SKU-101", "qty": 1}],
            },
        )
        assert co1.status_code == 200
        new_ord_id = co1.json()["order_id"]
        assert new_ord_id == "ORD-3001"
        assert co1.json()["order_status"] == "PAYMENT_PENDING"

        # New customer calls Mira -> verifies OTP -> Mira automatically syncs ORD-3001!
        s_rohan = (await client.post("/api/session/new", json={"channel": "chat"})).json()["session_id"]
        r_otp_req = await client.post(
            "/api/chat",
            json={
                "session_id": s_rohan,
                "message": f"Hi Mira, my phone number is 9988776655. Money was deducted for {new_ord_id}, why is it pending?",
            },
        )
        rohan_otp = next(e["otp"] for e in r_otp_req.json()["demo_events"] if e["type"] == "sms_otp")
        r_otp_ver = await client.post(
            "/api/chat",
            json={"session_id": s_rohan, "message": f"My OTP is {rohan_otp}"},
        )
        assert r_otp_ver.json()["verified_customer"]["phone"] == "9988776655"
        assert any(tc["tool"] == "sync_captured_payment" and tc["result"]["ok"] is True for tc in r_otp_ver.json()["tool_calls"])

        # 2. Place a second normal order ($24 < $50) and test pre-dispatch cancellation + refund!
        co2 = await client.post(
            "/api/store/checkout",
            json={
                "customer_name": "Rohan Verma",
                "customer_phone": "9988776655",
                "customer_email": "rohan@example.com",
                "shipping_address": "14 Banjara Hills, Hyderabad 500034",
                "payment_method": "UPI",
                "scenario_mode": "normal",
                "items": [{"sku": "SKU-102", "qty": 1}],
            },
        )
        ord2_id = co2.json()["order_id"]
        r_cancel = await client.post(
            "/api/chat",
            json={"session_id": s_rohan, "message": f"Please cancel order {ord2_id}"},
        )
        assert any(tc["tool"] == "cancel_order" and tc["result"]["ok"] is True for tc in r_cancel.json()["tool_calls"])

        # 3. Test live Chaos Glitch mutation endpoint
        g_mut = await client.post(f"/api/store/orders/{new_ord_id}/glitch", json={"glitch_type": "dispatch_now"})
        assert g_mut.status_code == 200 and g_mut.json()["ok"] is True

        # Phase 4 Multilingual Tests (Hindi Devanagari digits + Hinglish + Hindi Neural TTS!)
        s_hi = (await client.post("/api/session/new", json={"channel": "voice"})).json()["session_id"]
        hi_t1 = await client.post(
            "/api/chat",
            json={"session_id": s_hi, "message": "नमस्ते मीरा, मेरा फोन नंबर ९८७६५४३२१० है"},
        )
        d_hi1 = hi_t1.json()
        assert d_hi1["language"] == "hi"
        assert "नमस्ते" in d_hi1["reply"] or "OTP" in d_hi1["reply"]
        hi_otp = next(e["otp"] for e in d_hi1["demo_events"] if e["type"] == "sms_otp")

        hi_t2 = await client.post(
            "/api/chat",
            json={"session_id": s_hi, "message": f"मेरा ओटीपी {hi_otp} है"},
        )
        assert hi_t2.json()["verified_customer"]["id"] == "CUST-101"

        # Test Hinglish auto-detection on verified session
        hing_t3 = await client.post(
            "/api/chat",
            json={"session_id": s_hi, "message": "Mera order ORD-1003 kahan hai batao"},
        )
        assert hing_t3.json()["language"] == "hinglish"
        assert "ORD-1003" in hing_t3.json()["reply"]

        # Verify Hindi Neural TTS (hi-IN-SwaraNeural) synthesizes clean MP3 bytes
        tts_hi = await client.post(
            "/api/voice/tts",
            json={"text": "नमस्ते आरव! आपका ऑर्डर ORD-1001 कन्फर्म हो गया है।", "lang": "hi"},
        )
        assert tts_hi.status_code == 200 and tts_hi.json()["ok"] is True
        assert len(tts_hi.json()["audio_base64"]) > 5000

        # Phase 5 Voice Noise Filtering, Gibberish Detection & Fallback Recovery Tests
        import io
        import math
        import struct
        import wave
        from backend.voice import analyze_wav_signal, is_gibberish_or_unclear_transcript

        for bad_txt in [
            "", "uh", "hmm", "You.", "Thank you for watching!", "MBC 뉴스",
            "xkcdptq", "t k p s", "ha ha ha ha ha", "the", "का",
        ]:
            assert is_gibberish_or_unclear_transcript(bad_txt)[0] is True, f"Should reject gibberish: {bad_txt}"

        for good_txt in [
            "yes", "no", "namaste", "हाँ", "9876543210", "482 910",
            "four eight two nine one zero", "ORD-1001", "मेरा ऑर्डर कहाँ है",
            "Mera refund kardo", "88 Koramangala 4th Block Bengaluru 560034",
        ]:
            assert is_gibberish_or_unclear_transcript(good_txt)[0] is False, f"Should accept clear speech: {good_txt}"

        def _make_test_wav(duration_s: float, mode: str = "drone") -> bytes:
            sr_hz = 16000
            n = int(sr_hz * duration_s)
            pcm = []
            for idx in range(n):
                if mode == "drone":
                    # Constant amplitude hum (flat modulation)
                    val = int(4500 * math.sin(2 * math.pi * 220 * idx / sr_hz))
                else:
                    # Speech-like envelope modulation (silence + bursts) but unintelligible tone
                    env = 1.0 if (0.2 < (idx / sr_hz) < 0.75) else 0.02
                    val = int(9000 * env * math.sin(2 * math.pi * 340 * idx / sr_hz))
                pcm.append(val)
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sr_hz)
                wf.writeframes(struct.pack(f"<{n}h", *pcm))
            return buf.getvalue()

        drone_wav = _make_test_wav(1.0, "drone")
        assert analyze_wav_signal(drone_wav)["valid_speech_like"] is False

        # 5A. Interrupted mid-speech by noise -> falls back to resuming previous reply with TTS audio
        v_res1 = await client.post(
            "/api/voice/talk",
            data={
                "session_id": s_hi,
                "lang": "hinglish",
                "interrupted_mira": "true",
                "interrupted_reply": "Order ORD-1003 abhi IN_TRANSIT hai.",
            },
            files={"audio": ("noise.wav", drone_wav, "audio/wav")},
        )
        vd1 = v_res1.json()
        assert vd1["ok"] is True and vd1["unclear_input"] is True
        assert vd1["fallback_mode"] == "resumed_interrupted_reply"
        assert "ORD-1003" in vd1["reply"]
        assert vd1.get("audio_base64") and len(vd1["audio_base64"]) > 2000

        # 5B. Unanswered previous clear message cut off by noise -> falls back and answers previous clear message
        v_res2 = await client.post(
            "/api/voice/talk",
            data={
                "session_id": s_hi,
                "lang": "en",
                "interrupted_mira": "false",
                "previous_clear_message": "What is NovaMart's return and refund policy?",
                "previous_message_unanswered": "true",
            },
            files={"audio": ("noise.wav", drone_wav, "audio/wav")},
        )
        vd2 = v_res2.json()
        assert vd2["ok"] is True and vd2["unclear_input"] is True
        assert vd2["fallback_mode"] == "replayed_previous_message"
        assert any(tc["tool"] == "search_knowledge_base" for tc in vd2.get("tool_calls", []))
        assert vd2.get("audio_base64") and len(vd2["audio_base64"]) > 2000

        # 5C. Fresh turn with unclear/unintelligible 1.0s audio -> speaks out loud asking user to repeat without polluting DB
        msgs_before = len((await client.get(f"/api/session/{s_hi}")).json()["messages"])
        garbled_wav = _make_test_wav(1.0, "modulated_tone")
        v_res3 = await client.post(
            "/api/voice/talk",
            data={
                "session_id": s_hi,
                "lang": "en",
                "interrupted_mira": "false",
            },
            files={"audio": ("garbled.wav", garbled_wav, "audio/wav")},
        )
        vd3 = v_res3.json()
        assert vd3["ok"] is True and vd3["unclear_input"] is True
        assert vd3["fallback_mode"] == "ask_repeat"
        assert "repeat" in vd3["reply"].lower()
        assert vd3.get("audio_base64") and len(vd3["audio_base64"]) > 2000
        msgs_after = len((await client.get(f"/api/session/{s_hi}")).json()["messages"])
        assert msgs_after == msgs_before, "Gibberish voice turn must not pollute session message history!"

        # Verify Admin Overview reflects everything accurately
        ov = (await client.get("/api/admin/overview")).json()
        hero_map = {o["id"]: o for o in ov["hero_orders"]}
        assert hero_map["ORD-1001"]["status"] == "CONFIRMED"
        assert "88 Koramangala" in hero_map["ORD-1002"]["shipping_address"]
        assert hero_map["ORD-1003"]["shipment_status"] == "ADDRESS_CHANGE_REQUESTED"
        assert hero_map["ORD-1004"]["status"] == "REFUNDED"
        assert hero_map["ORD-1005"]["status"] == "REFUNDED"  # Approved by Tier-2 Supervisor!
        assert hero_map["ORD-1006"]["status"] == "DELIVERED"  # Kept intact by 7-day policy guardrail!

        # Reset back to clean state for user showcase
        await client.post("/api/admin/reset")

        # Phase 6 Knowledge Base pgvector Semantic Search, Reindex & Fallback Tests
        from tests.test_kb_vector import run_kb_vector_tests
        run_kb_vector_tests()
        await client.post("/api/admin/reset")

        print("ALL 6 HERO SCENARIOS + SECURITY GUARDRAILS + SUPERVISOR OVERRIDE + KB VECTOR SEARCH VERIFIED SUCCESSFULLY!")


if __name__ == "__main__":
    asyncio.run(run_all_verifications())
