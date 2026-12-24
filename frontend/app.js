let currentSessionId = null;
let currentMode = "chat"; // "chat" | "voice"
let currentTopView = "console"; // "console" | "store"
let lastGeneratedOtp = null;
let currentVerifiedPhone = null;
let storeProducts = [];
let selectedSkus = new Set(["SKU-101"]);

// Real Audio Voice Pipeline State
let callActive = false;
let isRecording = false;
let mediaStream = null;
let audioCtx = null;
let scriptProcessor = null;
let recordedChunks = [];
let inputSampleRate = 44100;
let activeAudioPlayer = null;
let speechDetectedInTurn = false;
let silenceStartTs = null;
let recordingStartTs = 0;

const SILENCE_THRESHOLD = 0.016; // RMS voice detection threshold
const SILENCE_AUTO_SEND_MS = 1450; // Auto-send 1.45s after user stops speaking
const MAX_RECORD_MS = 18000;

const SCENARIO_LABELS = {
  "ORD-1001": "Scenario 1: Payment Captured vs Order Stuck Pending",
  "ORD-1002": "Scenario 2: Pre-Dispatch Address Edit Allowed",
  "ORD-1003": "Scenario 3: In-Transit Address Edit Locked",
  "ORD-1004": "Scenario 4: $28 Damaged Item (< $50 Auto-Refund)",
  "ORD-1005": "Scenario 5: $240 Monitor (> $50 Guardrail Escalation)",
  "ORD-1006": "Scenario 6: Delivered 20d Ago (7-Day Window Expired)",
};

document.addEventListener("DOMContentLoaded", async () => {
  setupEventListeners();
  await startNewSession();
  await loadStoreCatalog();
  await refreshAdminDashboard();
  await refreshStoreCustomerOrders();
});

function setupEventListeners() {
  // Top view switcher (Support Console vs NovaMart Storefront)
  document.querySelectorAll(".nav-tab").forEach((btn) => {
    btn.addEventListener("click", () => switchTopView(btn.dataset.view));
  });

  // Storefront listeners
  document.getElementById("storeCheckoutForm").addEventListener("submit", handleStoreCheckout);
  document.getElementById("btnRefreshStoreOrders").addEventListener("click", refreshStoreCustomerOrders);
  document.getElementById("stPhone").addEventListener("change", refreshStoreCustomerOrders);
  document.getElementById("btnPresetNewUser").addEventListener("click", () => {
    const rand = Math.floor(1000 + Math.random() * 9000);
    document.getElementById("stName").value = "Rohan Verma";
    document.getElementById("stPhone").value = `998877${rand}`;
    document.getElementById("stEmail").value = `rohan.${rand}@example.com`;
    document.getElementById("stAddress").value = "14 Banjara Hills Road No 12, Hyderabad 500034";
    refreshStoreCustomerOrders();
  });

  // Mode tabs (Chat vs Voice)
  document.querySelectorAll(".mode-tab").forEach((btn) => {
    btn.addEventListener("click", () => switchMode(btn.dataset.mode));
  });

  // Admin sub-tabs
  document.querySelectorAll(".admin-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".admin-tab").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-pane").forEach((p) => p.classList.add("hidden"));
      btn.classList.add("active");
      document.getElementById(`pane-${btn.dataset.tab}`).classList.remove("hidden");
    });
  });

  // Chat submit
  document.getElementById("chatForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = document.getElementById("chatInput");
    const text = input.value.trim();
    if (!text) return;
    input.value = "";
    await sendCustomerMessage(text);
  });

  // Quick demo scenario chips
  document.querySelectorAll(".chip").forEach((chip) => {
    chip.addEventListener("click", async () => {
      await sendCustomerMessage(chip.dataset.prompt);
    });
  });

  // One-click paste/verify simulated SMS OTP
  document.getElementById("btnPasteOtp").addEventListener("click", async () => {
    if (!lastGeneratedOtp) return;
    document.getElementById("smsToast").classList.add("hidden");
    await sendCustomerMessage(`My OTP is ${lastGeneratedOtp}`);
  });

  // New Session
  document.getElementById("btnNewSession").addEventListener("click", startNewSession);

  // Reset Demo Data
  document.getElementById("btnResetDemo").addEventListener("click", async () => {
    const btn = document.getElementById("btnResetDemo");
    btn.textContent = "Resetting...";
    endVoiceCall();
    await fetch("/api/admin/reset", { method: "POST" });
    document.getElementById("latestReceiptCard").classList.add("hidden");
    await startNewSession();
    await refreshAdminDashboard();
    await refreshStoreCustomerOrders();
    btn.textContent = "↺ Reset Demo Data";
  });

  // Voice Call Controls
  document.getElementById("btnMicToggle").addEventListener("click", handleMicButtonClick);
  document.getElementById("btnFinishUtterance").addEventListener("click", () => {
    if (isRecording) finishAndUploadRecording();
  });
  document.getElementById("btnEndCall").addEventListener("click", endVoiceCall);

  // Settings modal
  const modal = document.getElementById("settingsModal");
  document.getElementById("btnOpenSettings").addEventListener("click", () => modal.classList.remove("hidden"));
  document.getElementById("btnCloseSettings").addEventListener("click", () => modal.classList.add("hidden"));
  document.getElementById("btnCancelSettings").addEventListener("click", () => modal.classList.add("hidden"));
  document.getElementById("providerSelect").addEventListener("change", (e) => {
    document.getElementById("apiKeyGroup").classList.toggle("hidden", e.target.value === "local");
  });
  document.getElementById("btnSaveSettings").addEventListener("click", async () => {
    const provider = document.getElementById("providerSelect").value;
    const api_key = document.getElementById("apiKeyInput").value.trim();
    const res = await fetch("/api/settings/key", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ provider, api_key }),
    });
    const data = await res.json();
    document.getElementById("engineText").textContent = data.engine;
    modal.classList.add("hidden");
  });
}

function switchMode(mode) {
  currentMode = mode;
  document.querySelectorAll(".mode-tab").forEach((b) => b.classList.toggle("active", b.dataset.mode === mode));
  document.getElementById("chatView").classList.toggle("hidden", mode !== "chat");
  document.getElementById("voiceView").classList.toggle("hidden", mode !== "voice");
  if (mode !== "voice") {
    endVoiceCall();
  }
}

async function startNewSession() {
  endVoiceCall();
  const res = await fetch("/api/session/new", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ channel: currentMode }),
  });
  const data = await res.json();
  currentSessionId = data.session_id;
  lastGeneratedOtp = null;
  currentVerifiedPhone = null;
  document.getElementById("engineText").textContent = data.engine;
  document.getElementById("smsToast").classList.add("hidden");

  const authBadge = document.getElementById("authBadge");
  authBadge.className = "auth-status unverified";
  authBadge.textContent = "🔒 Unverified Caller (OTP Required)";
  document.getElementById("ticketBadge").textContent = `Session: ${currentSessionId}`;

  const list = document.getElementById("messagesList");
  list.innerHTML = "";
  appendMessage(
    "assistant",
    "Hello! I'm Mira, NovaMart's autonomous Customer Care Executive.\n\nI can verify your account via OTP, reconcile stuck payments, update shipping addresses before dispatch, or process instant refunds under company guardrails. How can I help you today?"
  );
}

function applyTurnSideEffects(data) {
  document.getElementById("engineText").textContent = data.engine;

  if (data.verified_customer) {
    currentVerifiedPhone = data.verified_customer.phone;
    const authBadge = document.getElementById("authBadge");
    authBadge.className = "auth-status verified";
    authBadge.textContent = `✅ Verified: ${data.verified_customer.name} (${data.verified_customer.tier})`;
  }

  if (data.ticket) {
    document.getElementById("ticketBadge").textContent = `${data.ticket.id} • ${data.ticket.status}`;
  }

  if (data.demo_events && data.demo_events.length > 0) {
    const otpEvt = data.demo_events.find((e) => e.type === "sms_otp");
    if (otpEvt) {
      lastGeneratedOtp = otpEvt.otp;
      document.getElementById("smsPhone").textContent = `(${otpEvt.masked_phone})`;
      document.getElementById("smsOtpCode").textContent = otpEvt.otp;
      document.getElementById("smsToast").classList.remove("hidden");
    }
  }
}

async function sendCustomerMessage(text) {
  stopMiraAudio();
  appendMessage("user", text);
  if (currentMode === "voice") {
    setVoiceOrbState("thinking", "Mira is checking company systems...");
    document.getElementById("voiceTranscriptPreview").textContent = `You said: "${text}"`;
  }

  const btnSend = document.getElementById("btnSend");
  btnSend.disabled = true;
  btnSend.textContent = "Working...";

  try {
    const res = await fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        session_id: currentSessionId,
        message: text,
        channel: currentMode,
      }),
    });
    const data = await res.json();

    appendMessage("assistant", data.reply, data.tool_calls || []);
    applyTurnSideEffects(data);

    if (currentMode === "voice") {
      document.getElementById("voiceTranscriptPreview").textContent = data.reply;
      await playMiraNeuralSpeech(data.reply, null);
    }

    await refreshAdminDashboard();
    await refreshStoreCustomerOrders();
  } catch (err) {
    appendMessage("assistant", `Connection error: ${err.message}`);
  } finally {
    btnSend.disabled = false;
    btnSend.textContent = "Send →";
  }
}

function appendMessage(role, content, toolCalls = []) {
  const list = document.getElementById("messagesList");
  const row = document.createElement("div");
  row.className = `msg-row ${role}`;

  const sender = document.createElement("div");
  sender.className = "msg-sender";
  sender.textContent = role === "user" ? "Customer" : "Mira AI • Tier-1 Support";
  row.appendChild(sender);

  const bubble = document.createElement("div");
  bubble.className = "msg-bubble";
  bubble.textContent = content;
  row.appendChild(bubble);

  if (toolCalls.length > 0) {
    const pillsWrap = document.createElement("div");
    pillsWrap.className = "tool-pills";
    const detailBox = document.createElement("div");
    detailBox.className = "tool-detail hidden";

    toolCalls.forEach((tc) => {
      const ok = tc.result && tc.result.ok !== false;
      const pill = document.createElement("span");
      pill.className = `tool-pill ${ok ? "" : "blocked"}`;
      pill.textContent = `${ok ? "⚡" : "🛡️"} ${tc.tool}()`;
      pill.title = "Click to inspect backend API payload & response";
      pill.addEventListener("click", () => {
        const formatted = JSON.stringify({ tool: tc.tool, args: tc.args, response: tc.result }, null, 2);
        if (!detailBox.classList.contains("hidden") && detailBox.textContent === formatted) {
          detailBox.classList.add("hidden");
        } else {
          detailBox.textContent = formatted;
          detailBox.classList.remove("hidden");
        }
      });
      pillsWrap.appendChild(pill);
    });

    row.appendChild(pillsWrap);
    row.appendChild(detailBox);
  }

  list.appendChild(row);
  const container = document.getElementById("chatView");
  container.scrollTop = container.scrollHeight;
}

// ============================================================================
// REAL MICROPHONE PCM WAV RECORDING + BACKEND STT + NEURAL TTS CALL ENGINE
// ============================================================================
async function handleMicButtonClick() {
  stopMiraAudio();
  if (!callActive) {
    callActive = true;
    document.getElementById("btnEndCall").classList.remove("hidden");
    await startMicRecording();
  } else if (isRecording) {
    await finishAndUploadRecording();
  } else {
    await startMicRecording();
  }
}

async function startMicRecording() {
  if (isRecording) return;

  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    callActive = false;
    setVoiceOrbState("idle", "Browser blocked microphone API");
    document.getElementById("voiceTranscriptPreview").textContent =
      "Open http://127.0.0.1:8000 directly in Chrome or Edge (outside the embedded editor preview) to allow microphone access.";
    return;
  }

  try {
    if (!mediaStream) {
      mediaStream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });
    }

    audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    inputSampleRate = audioCtx.sampleRate;
    const source = audioCtx.createMediaStreamSource(mediaStream);
    scriptProcessor = audioCtx.createScriptProcessor(4096, 1, 1);

    recordedChunks = [];
    speechDetectedInTurn = false;
    silenceStartTs = null;
    recordingStartTs = Date.now();
    isRecording = true;

    setVoiceOrbState("listening", "Listening... Speak naturally to Mira");
    document.getElementById("micBtnLabel").textContent = "Listening...";
    document.getElementById("btnMicToggle").classList.add("active");
    document.getElementById("btnFinishUtterance").classList.remove("hidden");

    scriptProcessor.onaudioprocess = (e) => {
      if (!isRecording) return;
      const input = e.inputBuffer.getChannelData(0);
      recordedChunks.push(new Float32Array(input));

      // Compute live RMS volume for meter & automatic end-of-speech detection
      let sumSq = 0;
      for (let i = 0; i < input.length; i++) sumSq += input[i] * input[i];
      const rms = Math.sqrt(sumSq / input.length);
      const pct = Math.min(100, Math.round(rms * 420));
      document.getElementById("micMeterFill").style.width = `${pct}%`;

      const now = Date.now();
      if (rms > SILENCE_THRESHOLD) {
        speechDetectedInTurn = true;
        silenceStartTs = null;
        document.getElementById("voiceStateLabel").textContent = "Hearing you... (pause when finished)";
      } else if (speechDetectedInTurn) {
        if (!silenceStartTs) {
          silenceStartTs = now;
        } else if (now - silenceStartTs >= SILENCE_AUTO_SEND_MS) {
          finishAndUploadRecording();
          return;
        }
      }

      if (now - recordingStartTs >= MAX_RECORD_MS) {
        finishAndUploadRecording();
      }
    };

    source.connect(scriptProcessor);
    scriptProcessor.connect(audioCtx.destination);
  } catch (err) {
    callActive = false;
    isRecording = false;
    document.getElementById("btnEndCall").classList.add("hidden");
    document.getElementById("btnMicToggle").classList.remove("active");
    document.getElementById("micBtnLabel").textContent = "Start Voice Call";

    if (err.name === "NotAllowedError" || err.name === "PermissionDeniedError") {
      setVoiceOrbState("idle", "Microphone Permission Blocked");
      document.getElementById("voiceTranscriptPreview").textContent =
        "This tab blocked mic access. Open http://127.0.0.1:8000 in Google Chrome or Edge and click 'Allow' on the microphone prompt!";
    } else if (err.name === "NotFoundError") {
      setVoiceOrbState("idle", "No Microphone Found");
      document.getElementById("voiceTranscriptPreview").textContent =
        "Windows did not detect an active microphone input device. Plug in a headset/mic and try again.";
    } else {
      setVoiceOrbState("idle", `Mic Error: ${err.name}`);
      document.getElementById("voiceTranscriptPreview").textContent = err.message;
    }
  }
}

async function stopActiveRecorderOnly() {
  isRecording = false;
  document.getElementById("micMeterFill").style.width = "0%";
  document.getElementById("btnFinishUtterance").classList.add("hidden");
  document.getElementById("btnMicToggle").classList.remove("active");
  if (scriptProcessor) {
    try { scriptProcessor.disconnect(); } catch (_) {}
    scriptProcessor = null;
  }
  if (audioCtx) {
    try { await audioCtx.close(); } catch (_) {}
    audioCtx = null;
  }
}

async function finishAndUploadRecording() {
  if (!isRecording) return;
  const chunks = recordedChunks.slice();
  const sr = inputSampleRate;
  await stopActiveRecorderOnly();

  if (!speechDetectedInTurn || chunks.length === 0) {
    if (callActive) {
      document.getElementById("voiceTranscriptPreview").textContent = "Didn't catch any speech — still listening...";
      await startMicRecording();
    } else {
      setVoiceOrbState("idle", "Ready for Voice Call");
    }
    return;
  }

  setVoiceOrbState("thinking", "Transcribing & checking company systems...");
  document.getElementById("micBtnLabel").textContent = "Processing...";

  const wavBlob = encodeMonoWav16k(chunks, sr);
  const formData = new FormData();
  formData.append("session_id", currentSessionId);
  formData.append("audio", wavBlob, "caller.wav");

  try {
    const res = await fetch("/api/voice/talk", {
      method: "POST",
      body: formData,
    });
    const data = await res.json();

    if (!data.transcript) {
      document.getElementById("voiceTranscriptPreview").textContent =
        "Couldn't make out those words clearly — please speak again.";
      if (callActive) await startMicRecording();
      return;
    }

    appendMessage("user", `🎙️ ${data.transcript}`);
    appendMessage("assistant", data.reply, data.tool_calls || []);
    applyTurnSideEffects(data);

    document.getElementById("voiceTranscriptPreview").textContent = `You: "${data.transcript}"\nMira: "${data.reply}"`;
    await refreshAdminDashboard();
    await refreshStoreCustomerOrders();

    await playMiraNeuralSpeech(data.reply, data.audio_base64);

    // Automatically re-arm microphone for natural back-and-forth call!
    if (callActive && currentMode === "voice") {
      await startMicRecording();
    }
  } catch (err) {
    setVoiceOrbState("idle", "Voice Processing Error");
    document.getElementById("voiceTranscriptPreview").textContent = err.message;
    document.getElementById("micBtnLabel").textContent = "Resume Voice Call";
  }
}

function endVoiceCall() {
  callActive = false;
  stopMiraAudio();
  stopActiveRecorderOnly();
  if (mediaStream) {
    mediaStream.getTracks().forEach((t) => t.stop());
    mediaStream = null;
  }
  document.getElementById("btnEndCall").classList.add("hidden");
  document.getElementById("micBtnLabel").textContent = "Start Voice Call";
  setVoiceOrbState("idle", "Ready for Voice Call");
}

function stopMiraAudio() {
  if (activeAudioPlayer) {
    activeAudioPlayer.pause();
    activeAudioPlayer = null;
  }
  if ("speechSynthesis" in window) {
    window.speechSynthesis.cancel();
  }
}

async function playMiraNeuralSpeech(text, preloadedBase64) {
  stopMiraAudio();
  setVoiceOrbState("speaking", "Mira is speaking...");
  document.getElementById("micBtnLabel").textContent = "Tap to Interrupt Mira";

  let b64 = preloadedBase64;
  if (!b64) {
    try {
      const r = await fetch("/api/voice/tts", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text }),
      });
      if (r.ok) {
        const d = await r.json();
        b64 = d.audio_base64;
      }
    } catch (_) {}
  }

  if (b64) {
    return new Promise((resolve) => {
      const audio = new Audio(`data:audio/mp3;base64,${b64}`);
      activeAudioPlayer = audio;
      audio.onended = () => {
        activeAudioPlayer = null;
        if (!callActive) {
          setVoiceOrbState("idle", "Ready for Voice Call");
          document.getElementById("micBtnLabel").textContent = "Start Voice Call";
        }
        resolve();
      };
      audio.onerror = () => {
        activeAudioPlayer = null;
        resolve();
      };
      audio.play().catch(() => resolve());
    });
  }

  // Browser TTS fallback if offline
  if ("speechSynthesis" in window) {
    return new Promise((resolve) => {
      const utter = new SpeechSynthesisUtterance(text.replace(/[*#_`]/g, ""));
      utter.onend = () => resolve();
      utter.onerror = () => resolve();
      window.speechSynthesis.speak(utter);
    });
  }
}

function setVoiceOrbState(state, label) {
  const orb = document.getElementById("voiceOrb");
  orb.className = `orb-wrapper ${state}`;
  document.getElementById("voiceStateLabel").textContent = label;
}

// Downsample Float32 chunks to 16kHz 16-bit Mono PCM WAV Blob
function encodeMonoWav16k(chunks, sourceRate) {
  const targetRate = 16000;
  let totalLen = 0;
  for (const c of chunks) totalLen += c.length;
  const merged = new Float32Array(totalLen);
  let offset = 0;
  for (const c of chunks) {
    merged.set(c, offset);
    offset += c.length;
  }

  const ratio = sourceRate / targetRate;
  const newLen = Math.round(merged.length / ratio);
  const downsampled = new Int16Array(newLen);
  for (let i = 0; i < newLen; i++) {
    const idx = Math.min(merged.length - 1, Math.round(i * ratio));
    const s = Math.max(-1, Math.min(1, merged[idx]));
    downsampled[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
  }

  const buffer = new ArrayBuffer(44 + downsampled.length * 2);
  const view = new DataView(buffer);
  const writeStr = (pos, str) => {
    for (let i = 0; i < str.length; i++) view.setUint8(pos + i, str.charCodeAt(i));
  };

  writeStr(0, "RIFF");
  view.setUint32(4, 36 + downsampled.length * 2, true);
  writeStr(8, "WAVE");
  writeStr(12, "fmt ");
  view.setUint32(16, 16, true); // PCM chunk size
  view.setUint16(20, 1, true); // PCM format
  view.setUint16(22, 1, true); // Mono
  view.setUint32(24, targetRate, true);
  view.setUint32(28, targetRate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  writeStr(36, "data");
  view.setUint32(40, downsampled.length * 2, true);

  let byteOffset = 44;
  for (let i = 0; i < downsampled.length; i++, byteOffset += 2) {
    view.setInt16(byteOffset, downsampled[i], true);
  }
  return new Blob([buffer], { type: "audio/wav" });
}

// ============================================================================
// RIGHT PANEL: LIVE COMPANY CRM & GUARDRAIL DASHBOARD
// ============================================================================
function statusPillClass(status) {
  if (["CONFIRMED", "DELIVERED", "CAPTURED", "RESOLVED_BY_MIRA", "RESOLVED_BY_SUPERVISOR", "SUCCESS"].includes(status))
    return "st-green";
  if (["PAYMENT_PENDING", "PROCESSING", "IN_TRANSIT", "OPEN", "ADDRESS_CHANGE_REQUESTED", "INFO"].includes(status))
    return "st-amber";
  if (["BLOCKED", "ESCALATED_TO_HUMAN", "FAILED"].includes(status)) return "st-red";
  return "st-blue";
}

async function refreshAdminDashboard() {
  const res = await fetch("/api/admin/overview");
  const data = await res.json();

  document.getElementById("kpiOrders").textContent = data.metrics.total_orders;
  document.getElementById("kpiResolved").textContent = data.metrics.resolved_by_mira;
  document.getElementById("kpiEscalated").textContent = data.metrics.escalated_to_human;
  document.getElementById("kpiBlocked").textContent = data.metrics.guardrail_blocks;

  // 1. Render 6 Hero Orders live DB state
  const heroWrap = document.getElementById("heroOrdersList");
  heroWrap.innerHTML = data.hero_orders
    .map((o) => {
      const itemTitle = o.items && o.items[0] ? o.items[0].name : "Item";
      return `
      <div class="crm-card">
        <div class="crm-card-top">
          <div>
            <span class="mono-id">${o.id}</span> &bull; <strong>${escapeHtml(itemTitle)}</strong> ($${o.total_amount.toFixed(2)})
          </div>
          <span class="status-pill ${statusPillClass(o.status)}">OMS: ${o.status}</span>
        </div>
        <div style="font-size:11.5px; color:#a5b4fc; margin-bottom:4px;">${SCENARIO_LABELS[o.id] || ""}</div>
        <div class="crm-meta">
          <div><strong>Gateway:</strong> <span class="status-pill ${statusPillClass(o.payment_status)}">${o.payment_status}</span> (${o.gateway_ref})</div>
          <div><strong>Courier:</strong> ${o.carrier} (${o.tracking_id})</div>
          <div><strong>Shipment:</strong> ${o.shipment_status}</div>
          <div><strong>Refund Ref:</strong> ${o.refund_ref || "—"}</div>
        </div>
        <div class="crm-addr">📍 <strong>Address:</strong> ${escapeHtml(o.shipping_address)}</div>
      </div>`;
    })
    .join("");

  // 2. Render Audit Logs
  const auditWrap = document.getElementById("auditLogsList");
  auditWrap.innerHTML = data.audit_logs
    .map(
      (log) => `
      <div class="crm-card">
        <div class="crm-card-top">
          <div>
            <span class="mono-id">${escapeHtml(log.action)}()</span>
            <span style="color:#94a3b8; font-size:11.5px;"> by ${escapeHtml(log.actor)}</span>
          </div>
          <span class="status-pill ${statusPillClass(log.status)}">${log.status}</span>
        </div>
        <div style="font-size:11.5px; color:#cbd5e1; margin-top:4px;">
          <strong>Ticket:</strong> ${log.ticket_id || "—"} &bull; <strong>Time:</strong> ${log.timestamp}
        </div>
        <div class="tool-detail" style="margin-top:6px;">Input: ${escapeHtml(log.input_json)}\nResult: ${escapeHtml(log.result_json)}</div>
      </div>`
    )
    .join("");

  // 3. Render Tickets & Tier-2 Supervisor Action Queue
  const ticketsWrap = document.getElementById("ticketsList");
  ticketsWrap.innerHTML = data.tickets
    .map((t) => {
      const actionBtns =
        t.status === "ESCALATED_TO_HUMAN"
          ? `<div style="margin-top:10px; display:flex; gap:8px;">
              ${
                t.order_id
                  ? `<button class="btn btn-xs btn-success-soft" onclick="supervisorAct('${t.id}', 'approve_refund')">✅ Tier-2 Approve Refund (${t.order_id})</button>`
                  : ""
              }
              <button class="btn btn-xs btn-ghost" onclick="supervisorAct('${t.id}', 'resolve')">Mark Resolved</button>
            </div>`
          : "";
      return `
      <div class="crm-card">
        <div class="crm-card-top">
          <div>
            <span class="mono-id">${t.id}</span> &bull; <strong>${escapeHtml(t.customer_name || "Unverified Caller")}</strong>
            ${t.order_id ? `(${t.order_id})` : ""} &bull; <span style="text-transform:uppercase; font-size:11px; color:#94a3b8;">${t.channel}</span>
          </div>
          <span class="status-pill ${statusPillClass(t.status)}">${t.status}</span>
        </div>
        <div style="color:#e2e8f0; line-height:1.45;">${escapeHtml(t.summary)}</div>
        ${t.escalation_reason ? `<div style="margin-top:5px; color:#fca5a5; font-size:11.5px;">⚠️ Escalation Reason: ${escapeHtml(t.escalation_reason)}</div>` : ""}
        ${actionBtns}
      </div>`;
    })
    .join("");

  // 4. Render Background Faker Orders
  const tableWrap = document.getElementById("recentOrdersTable");
  tableWrap.innerHTML = `
    <table>
      <thead>
        <tr>
          <th>Order ID</th>
          <th>Customer</th>
          <th>Amount</th>
          <th>OMS Status</th>
          <th>Payment</th>
          <th>Courier</th>
        </tr>
      </thead>
      <tbody>
        ${data.recent_orders
          .map(
            (r) => `
          <tr>
            <td class="mono-id">${r.id}</td>
            <td>${escapeHtml(r.customer_name || "")}</td>
            <td>$${r.total_amount.toFixed(2)}</td>
            <td><span class="status-pill ${statusPillClass(r.status)}">${r.status}</span></td>
            <td>${r.payment_status}</td>
            <td>${r.carrier} (${r.shipment_status})</td>
          </tr>`
          )
          .join("")}
      </tbody>
    </table>`;
}

window.supervisorAct = async function (ticketId, action) {
  await fetch(`/api/admin/tickets/${ticketId}/action`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      action,
      note: "Reviewed and approved in Tier-2 Supervisor Console.",
    }),
  });
  await refreshAdminDashboard();
  await refreshStoreCustomerOrders();
};

// ============================================================================
// NOVAMART LIVE STOREFRONT & CHAOS INCIDENT SIMULATOR
// ============================================================================
function switchTopView(view) {
  currentTopView = view;
  document.querySelectorAll(".nav-tab").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  document.getElementById("consoleWorkspace").classList.toggle("hidden", view !== "console");
  document.getElementById("storeWorkspace").classList.toggle("hidden", view !== "store");
  if (view === "store") {
    refreshStoreCustomerOrders();
  } else {
    refreshAdminDashboard();
  }
}

async function loadStoreCatalog() {
  const res = await fetch("/api/store/catalog");
  const data = await res.json();
  storeProducts = data.products || [];
  renderStoreCatalog();
}

function renderStoreCatalog() {
  const grid = document.getElementById("storeCatalogGrid");
  grid.innerHTML = storeProducts
    .map((p) => {
      const isSel = selectedSkus.has(p.sku);
      const under50 = p.price <= 50;
      return `
      <div class="product-card ${isSel ? "selected" : ""}" onclick="toggleSku('${p.sku}')">
        <div>
          <div class="prod-top">
            <span class="prod-icon">${p.icon}</span>
            <span class="prod-price">$${p.price.toFixed(2)}</span>
          </div>
          <div class="prod-name">${escapeHtml(p.name)}</div>
          <div class="prod-desc">${escapeHtml(p.desc)}</div>
        </div>
        <span class="prod-policy-tag ${under50 ? "tag-under50" : "tag-over50"}">
          ${isSel ? "✓ Selected • " : ""}${under50 ? "≤ $50 Auto-Refund" : "> $50 Supervisor Cap"}
        </span>
      </div>`;
    })
    .join("");

  let total = 0;
  storeProducts.forEach((p) => {
    if (selectedSkus.has(p.sku)) total += p.price;
  });
  document.getElementById("stTotalAmount").textContent = `$${total.toFixed(2)}`;
  const hint = document.getElementById("stPolicyHint");
  if (total === 0) {
    hint.textContent = "(Select at least 1 product)";
  } else if (total <= 50) {
    hint.textContent = "(Within $50 Tier-1 Auto-Refund Cap)";
    hint.style.color = "#6ee7b7";
  } else {
    hint.textContent = "(Exceeds $50 Cap — Triggers Tier-2 Escalation)";
    hint.style.color = "#fcd34d";
  }
}

window.toggleSku = function (sku) {
  if (selectedSkus.has(sku) && selectedSkus.size > 1) {
    selectedSkus.delete(sku);
  } else {
    selectedSkus.add(sku);
  }
  renderStoreCatalog();
};

async function handleStoreCheckout(e) {
  e.preventDefault();
  if (selectedSkus.size === 0) return;

  const btn = document.getElementById("btnPlaceOrder");
  btn.disabled = true;
  btn.textContent = "Placing Order...";

  const payload = {
    customer_name: document.getElementById("stName").value.trim(),
    customer_phone: document.getElementById("stPhone").value.trim(),
    customer_email: document.getElementById("stEmail").value.trim(),
    shipping_address: document.getElementById("stAddress").value.trim(),
    payment_method: document.getElementById("stPayMethod").value,
    scenario_mode: document.getElementById("stScenarioMode").value,
    items: Array.from(selectedSkus).map((sku) => ({ sku, qty: 1 })),
  };

  try {
    const res = await fetch("/api/store/checkout", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) {
      alert(data.detail || "Checkout failed");
      return;
    }

    const receipt = document.getElementById("latestReceiptCard");
    receipt.classList.remove("hidden");
    const safePrompt = escapeHtml(data.suggested_prompt).replace(/'/g, "\\'");
    const safePhone = escapeHtml(data.customer.phone);
    receipt.innerHTML = `
      <div class="crm-card-top">
        <div>
          <span style="font-size:15px; font-weight:800; color:#6ee7b7;">🎉 Live Order Placed: ${data.order_id}</span>
          <span style="font-size:12px; color:#cbd5e1;"> &bull; $${data.total_amount.toFixed(2)} (${escapeHtml(data.customer.name)} / ${safePhone})</span>
        </div>
        <span class="status-pill ${statusPillClass(data.order_status)}">OMS: ${data.order_status}</span>
      </div>
      <div style="font-size:12.5px; color:#fcd34d; margin:6px 0;">
        <strong>Simulated State:</strong> ${escapeHtml(data.incident_note)}
      </div>
      <div style="font-size:12px; color:#cbd5e1; margin-bottom:10px;">
        Gateway Ref: <code>${data.gateway_ref}</code> (${data.payment_status}) &bull; Courier: ${data.carrier} (<code>${data.tracking_id}</code>)
      </div>
      <div style="display:flex; gap:8px; flex-wrap:wrap;">
        <button class="btn btn-sm btn-primary" onclick="jumpToMiraWithOrder('${safePhone}', '${safePrompt}', 'chat')">
          💬 Chat with Mira to Fix ${data.order_id} →
        </button>
        <button class="btn btn-sm btn-ghost" onclick="jumpToMiraWithOrder('${safePhone}', '${safePrompt}', 'voice')">
          🎙️ Voice Call Mira About ${data.order_id} →
        </button>
      </div>
    `;

    await refreshStoreCustomerOrders();
    await refreshAdminDashboard();
  } finally {
    btn.disabled = false;
    btn.textContent = "💳 Pay & Place Live Order →";
  }
}

async function refreshStoreCustomerOrders() {
  const phone = document.getElementById("stPhone").value.trim() || "9876543210";
  const res = await fetch(`/api/store/orders?phone=${encodeURIComponent(phone)}`);
  const data = await res.json();
  const wrap = document.getElementById("storeCustomerOrders");

  if (!data.orders || data.orders.length === 0) {
    wrap.innerHTML = `<div class="crm-card" style="color:#94a3b8;">No orders yet for phone <strong>${escapeHtml(phone)}</strong>. Place an order on the left to test!</div>`;
    return;
  }

  wrap.innerHTML = data.orders
    .map((o) => {
      const itemsStr = (o.items || []).map((i) => `${i.qty}x ${i.name}`).join(", ");
      const askPrompt = `Can you check ${o.id} and help me resolve any issue with it?`;
      return `
      <div class="crm-card">
        <div class="crm-card-top">
          <div>
            <span class="mono-id">${o.id}</span> &bull; <strong>${escapeHtml(itemsStr)}</strong> ($${o.total_amount.toFixed(2)})
          </div>
          <span class="status-pill ${statusPillClass(o.status)}">OMS: ${o.status}</span>
        </div>
        <div class="crm-meta">
          <div><strong>Payment:</strong> <span class="status-pill ${statusPillClass(o.payment_status)}">${o.payment_status}</span> (${o.gateway_ref})</div>
          <div><strong>Shipment:</strong> ${o.shipment_status} (${o.carrier})</div>
          <div><strong>Tracking:</strong> ${o.tracking_id}</div>
          <div><strong>Refund Ref:</strong> ${o.refund_ref || "—"}</div>
        </div>
        <div class="crm-addr">📍 ${escapeHtml(o.shipping_address)}</div>
        <div class="chaos-bar">
          <button class="btn btn-xs btn-primary" onclick="jumpToMiraWithOrder('${escapeHtml(phone)}', '${askPrompt}', 'chat')">🎧 Ask Mira</button>
          <button class="btn btn-xs btn-ghost" onclick="mutateOrderGlitch('${o.id}', 'payment_glitch')" title="Force CAPTURED payment + PAYMENT_PENDING order">⚡ Break Payment Sync</button>
          <button class="btn btn-xs btn-ghost" onclick="mutateOrderGlitch('${o.id}', 'dispatch_now')" title="Mark order IN_TRANSIT">🚚 Dispatch Courier</button>
          <button class="btn btn-xs btn-ghost" onclick="mutateOrderGlitch('${o.id}', 'deliver_today')" title="Mark DELIVERED today">📦 Deliver Today</button>
          <button class="btn btn-xs btn-ghost" onclick="mutateOrderGlitch('${o.id}', 'deliver_expired')" title="Mark DELIVERED 18 days ago">📅 Age 18 Days</button>
        </div>
      </div>`;
    })
    .join("");
}

window.mutateOrderGlitch = async function (orderId, glitchType) {
  await fetch(`/api/store/orders/${orderId}/glitch`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ glitch_type: glitchType }),
  });
  await refreshStoreCustomerOrders();
  await refreshAdminDashboard();
};

window.jumpToMiraWithOrder = async function (phone, promptText, mode) {
  switchTopView("console");
  switchMode(mode);
  if (currentVerifiedPhone && currentVerifiedPhone !== phone) {
    await startNewSession();
  }
  const authBadge = document.getElementById("authBadge");
  const alreadyVerified = authBadge.classList.contains("verified");
  if (!alreadyVerified) {
    await sendCustomerMessage(`Hi Mira, my phone number is ${phone}. ${promptText}`);
  } else {
    await sendCustomerMessage(promptText);
  }
};

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}
