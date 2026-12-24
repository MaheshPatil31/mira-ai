// Shared helper utilities & cloud API routing across Mira AI pages

const STORAGE_BACKEND_URL_KEY = "mira_backend_url";
const DEFAULT_RENDER_API_URL = "https://mira-ai-novamart-api.onrender.com";

function isLocalhostHost() {
  const h = (window.location.hostname || "").toLowerCase();
  return !h || h === "localhost" || h === "127.0.0.1" || h === "0.0.0.0";
}

// Allow ?backend=https://your-service.onrender.com to persist automatically
(function captureBackendUrlParam() {
  try {
    const params = new URLSearchParams(window.location.search);
    const override = (params.get("backend") || params.get("api") || "").trim();
    if (override) {
      if (override === "reset" || override === "default") {
        localStorage.removeItem(STORAGE_BACKEND_URL_KEY);
      } else if (/^https?:\/\//i.test(override)) {
        localStorage.setItem(STORAGE_BACKEND_URL_KEY, override.replace(/\/+$/, ""));
      }
    }
  } catch (_) {}
})();

function getMiraApiBase() {
  try {
    const saved = (localStorage.getItem(STORAGE_BACKEND_URL_KEY) || "").trim();
    if (saved) return saved.replace(/\/+$/, "");
  } catch (_) {}
  if (window.MIRA_BACKEND_URL) {
    return String(window.MIRA_BACKEND_URL).replace(/\/+$/, "");
  }
  if (isLocalhostHost()) {
    return "";
  }
  return DEFAULT_RENDER_API_URL;
}

// Route all relative '/api/...' calls directly to Render when hosted on Vercel (avoids proxy streaming timeouts!)
(function installApiFetchRouter() {
  if (typeof window === "undefined" || !window.fetch || window.__miraFetchInstalled) return;
  window.__miraFetchInstalled = true;
  const origFetch = window.fetch.bind(window);
  window.fetch = function (input, init) {
    if (typeof input === "string" && input.startsWith("/api/")) {
      const base = getMiraApiBase();
      if (base) input = `${base}${input}`;
    }
    return origFetch(input, init);
  };
})();

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function statusPillClass(status) {
  if (["CONFIRMED", "DELIVERED", "CAPTURED", "RESOLVED_BY_MIRA", "RESOLVED_BY_SUPERVISOR", "SUCCESS"].includes(status))
    return "pill-green";
  if (["PAYMENT_PENDING", "PROCESSING", "IN_TRANSIT", "OPEN", "ADDRESS_CHANGE_REQUESTED", "INFO"].includes(status))
    return "pill-amber";
  if (["BLOCKED", "ESCALATED_TO_HUMAN", "FAILED", "CANCELLED"].includes(status))
    return "pill-red";
  return "pill-blue";
}

async function syncEngineBadge() {
  const el = document.getElementById("navEngineText");
  if (!el) return;

  let woke = false;
  const wakingTimer = !isLocalhostHost()
    ? setTimeout(() => {
        if (!woke) el.textContent = "Waking Render API (~30s)...";
      }, 2400)
    : null;

  try {
    const r = await fetch("/api/settings/key");
    woke = true;
    if (wakingTimer) clearTimeout(wakingTimer);
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const d = await r.json();
    el.textContent = d.engine;
  } catch (_) {
    woke = true;
    if (wakingTimer) clearTimeout(wakingTimer);
    el.textContent = isLocalhostHost() ? "Offline" : "Connecting to Render API...";
    if (!isLocalhostHost()) {
      setTimeout(syncEngineBadge, 5000);
    }
  }
}

function setupGlobalModals() {
  const btnSettings = document.getElementById("btnOpenSettings");
  const modal = document.getElementById("settingsModal");
  if (!btnSettings || !modal) return;

  const sel = document.getElementById("providerSelect");
  if (sel && !sel.querySelector('option[value="groq"]')) {
    const opt = document.createElement("option");
    opt.value = "groq";
    opt.textContent = "Groq (llama-3.3-70b-versatile)";
    sel.insertBefore(opt, sel.querySelector('option[value="local"]'));
  }

  // On cloud deployments (Vercel), allow viewing/updating the Render Backend API URL right inside Settings
  let backendUrlInput = document.getElementById("renderBackendUrlInput");
  if (!isLocalhostHost() && !backendUrlInput && sel) {
    const grp = document.createElement("div");
    grp.className = "form-group";
    grp.innerHTML = `
      <label>Backend API URL (Render)</label>
      <input type="url" id="renderBackendUrlInput" class="input" placeholder="https://mira-ai-novamart-api.onrender.com" />
    `;
    sel.closest(".form-group")?.parentNode?.insertBefore(grp, sel.closest(".form-group"));
    backendUrlInput = grp.querySelector("#renderBackendUrlInput");
  }

  let statusBox = document.getElementById("llmKeyStatusMsg");
  if (!statusBox) {
    statusBox = document.createElement("div");
    statusBox.id = "llmKeyStatusMsg";
    statusBox.style.cssText = "font-size:12.5px; margin-top:8px; padding:8px 11px; border-radius:8px; display:none;";
    const keyGrp = document.getElementById("apiKeyGroup");
    if (keyGrp) keyGrp.parentNode.insertBefore(statusBox, keyGrp.nextSibling);
  }

  btnSettings.addEventListener("click", async () => {
    modal.classList.remove("hidden");
    if (backendUrlInput) {
      backendUrlInput.value = getMiraApiBase();
    }
    try {
      const r = await fetch("/api/settings/key");
      const d = await r.json();
      if (sel && d.provider) {
        sel.value = d.provider;
        document.getElementById("apiKeyGroup")?.classList.toggle("hidden", d.provider === "local");
      }
      if (d.has_key) {
        statusBox.style.display = "block";
        statusBox.style.background = "rgba(16,185,129,0.14)";
        statusBox.style.color = "#6ee7b7";
        statusBox.textContent = `✅ Active (${d.provider.toUpperCase()}: ${d.masked_key})` + (d.last_error ? ` — Last warning: ${d.last_error}` : "");
        document.getElementById("apiKeyInput").placeholder = `Saved (${d.masked_key}) — paste new key only to replace`;
      } else {
        statusBox.style.display = "block";
        statusBox.style.background = "rgba(245,158,11,0.14)";
        statusBox.style.color = "#fcd34d";
        statusBox.textContent = "No API key configured yet — paste your Gemini, OpenAI, or Groq key below.";
      }
    } catch (_) {
      statusBox.style.display = "block";
      statusBox.style.background = "rgba(239,68,68,0.16)";
      statusBox.style.color = "#fca5a5";
      statusBox.textContent = `Cannot reach backend at ${getMiraApiBase() || "localhost"} yet. Check Render service status or URL above.`;
    }
  });

  document.getElementById("btnCloseSettings")?.addEventListener("click", () => modal.classList.add("hidden"));
  sel?.addEventListener("change", (e) => {
    document.getElementById("apiKeyGroup")?.classList.toggle("hidden", e.target.value === "local");
  });

  document.getElementById("btnSaveSettings")?.addEventListener("click", async () => {
    const saveBtn = document.getElementById("btnSaveSettings");
    const provider = sel.value;
    const api_key = document.getElementById("apiKeyInput").value.trim();

    if (backendUrlInput && backendUrlInput.value.trim()) {
      localStorage.setItem(STORAGE_BACKEND_URL_KEY, backendUrlInput.value.trim().replace(/\/+$/, ""));
    }

    // If user only updated the Render URL without pasting a new key (and isn't switching to local), just reconnect!
    if (!isLocalhostHost() && backendUrlInput && !api_key && provider !== "local") {
      await syncEngineBadge();
      modal.classList.add("hidden");
      window.location.reload();
      return;
    }

    saveBtn.disabled = true;
    saveBtn.textContent = "Verifying & Saving...";

    try {
      const res = await fetch("/api/settings/key", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ provider, api_key }),
      });
      const data = await res.json();
      if (!data.ok) {
        statusBox.style.display = "block";
        statusBox.style.background = "rgba(239,68,68,0.16)";
        statusBox.style.color = "#fca5a5";
        statusBox.textContent = `❌ ${data.error}`;
        return;
      }
      const el = document.getElementById("navEngineText");
      if (el) el.textContent = data.engine;
      document.getElementById("apiKeyInput").value = "";
      modal.classList.add("hidden");
    } finally {
      saveBtn.disabled = false;
      saveBtn.textContent = "Save Engine";
    }
  });
}

document.addEventListener("DOMContentLoaded", () => {
  syncEngineBadge();
  setupGlobalModals();
});
