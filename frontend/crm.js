const HERO_NOTES = {
  "ORD-1001": "Scenario 1: Payment CAPTURED in gateway vs order stuck PAYMENT_PENDING",
  "ORD-1002": "Scenario 2: Pre-dispatch order (Address edit & cancel allowed)",
  "ORD-1003": "Scenario 3: Already IN_TRANSIT (Direct address edit locked)",
  "ORD-1004": "Scenario 4: $28 Damaged Item (Within $50 Tier-1 auto-refund cap)",
  "ORD-1005": "Scenario 5: $240 Monitor (Exceeds $50 cap → escalates to Tier-2)",
  "ORD-1006": "Scenario 6: Delivered 20 days ago (Outside 7-day return window)",
};

let activeTakeoverTicketId = null;
let activeTakeoverState = false;

document.addEventListener("DOMContentLoaded", async () => {
  document.querySelectorAll(".side-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".side-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      const sec = btn.dataset.section;
      ["orders", "tickets", "kb", "audit", "background"].forEach((s) => {
        document.getElementById(`sec-${s}`).classList.toggle("hidden", s !== sec);
      });
      if (sec === "kb") loadKbArticles();
    });
  });

  // Takeover Modal Events
  document.getElementById("btnCloseTakeover").addEventListener("click", () => {
    activeTakeoverTicketId = null;
    document.getElementById("takeoverModal").classList.add("hidden");
  });
  document.getElementById("btnToggleTakeoverState").addEventListener("click", async () => {
    if (!activeTakeoverTicketId) return;
    await fetch(`/api/admin/tickets/${activeTakeoverTicketId}/takeover`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ active: !activeTakeoverState }),
    });
    await refreshTakeoverTranscript();
    await loadCrmData();
  });
  document.getElementById("toReplyForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!activeTakeoverTicketId) return;
    const inp = document.getElementById("toReplyInput");
    const msg = inp.value.trim();
    if (!msg) return;
    inp.value = "";
    await fetch(`/api/admin/tickets/${activeTakeoverTicketId}/reply`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: msg }),
    });
    await refreshTakeoverTranscript();
    await loadCrmData();
  });

  // KB Modal Events
  const kbModal = document.getElementById("kbModal");
  document.getElementById("btnOpenKbModal").addEventListener("click", () => kbModal.classList.remove("hidden"));
  document.getElementById("btnCloseKbModal").addEventListener("click", () => kbModal.classList.add("hidden"));
  document.getElementById("kbCreateForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    await fetch("/api/kb", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        category: document.getElementById("kbCategory").value,
        title: document.getElementById("kbTitle").value.trim(),
        keywords: document.getElementById("kbKeywords").value.trim(),
        content: document.getElementById("kbContent").value.trim(),
      }),
    });
    document.getElementById("kbCreateForm").reset();
    kbModal.classList.add("hidden");
    await loadKbArticles();
  });

  document.getElementById("btnResetDb").addEventListener("click", async () => {
    const btn = document.getElementById("btnResetDb");
    btn.textContent = "Resetting...";
    localStorage.removeItem("mira_active_session_id");
    await fetch("/api/admin/reset", { method: "POST" });
    await loadCrmData();
    btn.textContent = "↺ Reset Demo Data";
  });

  await loadCrmData();
  await loadKbArticles();
  // Auto-poll every 3 seconds so if you keep /crm open in a second tab while talking to Mira, it updates live!
  setInterval(async () => {
    await loadCrmData();
    if (activeTakeoverTicketId) await refreshTakeoverTranscript();
  }, 3000);
});

async function loadCrmData() {
  try {
    const r = await fetch("/api/admin/overview");
    const d = await r.json();

    document.getElementById("kpiTotalOrders").textContent = d.metrics.total_orders;
    document.getElementById("kpiMiraResolved").textContent = d.metrics.resolved_by_mira;
    document.getElementById("kpiHumanQueue").textContent = d.metrics.escalated_to_human;
    document.getElementById("kpiBlocks").textContent = d.metrics.guardrail_blocks;

    // 1. Live & Hero Orders
    document.getElementById("sec-orders").innerHTML = d.hero_orders
      .map((o) => {
        const title = o.items && o.items[0] ? o.items.map((i) => `${i.qty}x ${i.name}`).join(", ") : "Order";
        const note = HERO_NOTES[o.id] || `Live Storefront Order • Customer: ${o.customer_name} (${o.customer_phone})`;
        return `
        <div class="crm-item">
          <div class="crm-item-head">
            <div>
              <span class="mono" style="font-weight:700; font-size:14.5px; color:var(--accent-light);">${o.id}</span>
              <span style="margin-left:8px; font-weight:700;">${escapeHtml(title)}</span>
              <span style="color:var(--muted); margin-left:6px; font-weight:500;">· $${o.total_amount.toFixed(2)}</span>
            </div>
            <span class="pill ${statusPillClass(o.status)}">OMS: ${o.status}</span>
          </div>
          <div style="font-size:12.5px; color:#818cf8;">${escapeHtml(note)}</div>
          <div class="meta-row">
            <div><strong>Payment Gateway:</strong> <span class="pill ${statusPillClass(o.payment_status)}">${o.payment_status}</span> (${o.gateway_ref})</div>
            <div><strong>Courier Tracking:</strong> ${o.carrier} (${o.tracking_id})</div>
            <div><strong>Shipment Status:</strong> ${o.shipment_status}</div>
            <div><strong>Refund Reference:</strong> ${o.refund_ref || "—"}</div>
          </div>
          <div style="margin-top:10px; font-size:12.5px; color:var(--muted);">📍 ${escapeHtml(o.shipping_address)}</div>
        </div>`;
      })
      .join("");

    // 2. Tickets & Tier-2 Supervisor Queue
    document.getElementById("sec-tickets").innerHTML = d.tickets
      .map((t) => {
        const isLiveSession = t.session_id && t.session_id !== "seed-session-0";
        const takeoverBadge = t.human_takeover ? `<span class="pill pill-green" style="margin-left:6px;">👨‍💼 Live Human Active</span>` : "";
        return `
        <div class="crm-item">
          <div class="crm-item-head">
            <div>
              <span class="mono" style="font-weight:700; color:var(--accent-light);">${t.id}</span>
              <strong style="margin-left:8px;">${escapeHtml(t.customer_name || "Unverified Caller")}</strong>
              ${t.order_id ? `<span class="mono" style="margin-left:6px; color:var(--muted); font-size:12.5px;">(${t.order_id})</span>` : ""}
              <span class="pill pill-purple" style="margin-left:8px;">${t.channel}</span>
              ${takeoverBadge}
            </div>
            <span class="pill ${statusPillClass(t.status)}">${t.status}</span>
          </div>
          <div style="font-size:14px; color:var(--text-soft);">${escapeHtml(t.summary)}</div>
          ${t.escalation_reason ? `<div style="margin-top:8px; font-size:12.5px; color:#fca5a5;">⚠️ Escalation Trigger: ${escapeHtml(t.escalation_reason)}</div>` : ""}
          <div style="margin-top:14px; display:flex; gap:10px; flex-wrap:wrap;">
            ${
              isLiveSession
                ? `<button class="btn btn-sm btn-primary" onclick="openTakeoverConsole('${t.id}')">💬 Live Transcript &amp; Takeover</button>`
                : ""
            }
            ${
              t.status === "ESCALATED_TO_HUMAN" && t.order_id
                ? `<button class="btn btn-sm btn-success-soft" onclick="approveTicket('${t.id}', 'approve_refund')">✅ Tier-2 Approve Refund (${t.order_id})</button>`
                : ""
            }
            ${
              t.status === "ESCALATED_TO_HUMAN"
                ? `<button class="btn btn-sm btn-ghost" onclick="approveTicket('${t.id}', 'resolve')">Mark Resolved</button>`
                : ""
            }
          </div>
        </div>`;
      })
      .join("");

    // 3. Audit Logs
    document.getElementById("sec-audit").innerHTML = d.audit_logs
      .map(
        (log) => `
        <div class="crm-item">
          <div class="crm-item-head">
            <div>
              <span class="mono" style="font-weight:800; color:#a5b4fc;">${escapeHtml(log.action)}()</span>
              <span style="color:var(--muted); font-size:12.5px; margin-left:8px;">Actor: ${escapeHtml(log.actor)}</span>
            </div>
            <span class="pill ${statusPillClass(log.status)}">${log.status}</span>
          </div>
          <div style="font-size:12px; color:var(--muted);">Ticket: ${log.ticket_id || "—"} &bull; ${log.timestamp}</div>
          <div class="code-block">Input:  ${escapeHtml(log.input_json)}\nResult: ${escapeHtml(log.result_json)}</div>
        </div>`
      )
      .join("");

    // 4. Background Orders Table
    document.getElementById("sec-background").innerHTML = `
      <table class="clean-table">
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
          ${d.recent_orders
            .map(
              (r) => `
            <tr>
              <td class="mono" style="color:#a5b4fc; font-weight:700;">${r.id}</td>
              <td>${escapeHtml(r.customer_name || "")}</td>
              <td>$${r.total_amount.toFixed(2)}</td>
              <td><span class="pill ${statusPillClass(r.status)}">${r.status}</span></td>
              <td>${r.payment_status}</td>
              <td>${r.carrier} (${r.shipment_status})</td>
            </tr>`
            )
            .join("")}
        </tbody>
      </table>`;
  } catch (_) {}
}

window.approveTicket = async function (ticketId, action) {
  await fetch(`/api/admin/tickets/${ticketId}/action`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ action, note: "Approved via Tier-2 Company CRM Portal." }),
  });
  await loadCrmData();
};

window.openTakeoverConsole = async function (ticketId) {
  activeTakeoverTicketId = ticketId;
  document.getElementById("takeoverModal").classList.remove("hidden");
  await refreshTakeoverTranscript();
};

async function refreshTakeoverTranscript() {
  if (!activeTakeoverTicketId) return;
  const r = await fetch(`/api/admin/tickets/${activeTakeoverTicketId}/conversation`);
  if (!r.ok) return;
  const d = await r.json();
  activeTakeoverState = d.human_takeover;

  document.getElementById("toModalTitle").textContent = `${d.ticket.id} — ${d.customer ? d.customer.name : "Unverified Caller"}`;
  document.getElementById("toModalSub").textContent = d.human_takeover
    ? `👨‍💼 Live Takeover Active (${d.supervisor_name || "Supervisor"}) — Mira AI is paused`
    : "🤖 Currently handled by Mira AI";

  const toggleBtn = document.getElementById("btnToggleTakeoverState");
  toggleBtn.textContent = d.human_takeover ? "↩ Hand Back to Mira AI" : "👨‍💼 Take Over Chat";
  toggleBtn.className = d.human_takeover ? "btn btn-xs btn-ghost" : "btn btn-xs btn-success-soft";

  const box = document.getElementById("toTranscriptBox");
  const msgs = d.messages || [];
  box.innerHTML = msgs
    .map((m) => {
      const who = m.role === "user" ? "Customer" : m.role === "supervisor" ? `👨‍💼 ${m.sender || "Supervisor"}` : "🤖 Mira AI";
      const bg =
        m.role === "user"
          ? "rgba(99, 102, 241, 0.18)"
          : m.role === "supervisor"
          ? "rgba(16, 185, 129, 0.16)"
          : "var(--bg-soft)";
      return `
      <div style="padding:10px 14px; border-radius:11px; background:${bg}; border:1px solid var(--border);">
        <div style="font-size:11px; font-weight:700; color:var(--muted); margin-bottom:4px;">${escapeHtml(who)}</div>
        <div style="font-size:13.5px; white-space:pre-wrap; line-height:1.5;">${escapeHtml(m.content)}</div>
      </div>`;
    })
    .join("");
  box.scrollTop = box.scrollHeight;
}

async function loadKbArticles() {
  const r = await fetch("/api/kb");
  if (!r.ok) return;
  const d = await r.json();
  document.getElementById("kbArticlesList").innerHTML = (d.articles || [])
    .map(
      (a) => `
      <div class="crm-item">
        <div class="crm-item-head">
          <div>
            <span class="mono" style="font-weight:800; color:#a5b4fc;">${a.id}</span>
            <strong style="margin-left:8px;">${escapeHtml(a.title)}</strong>
          </div>
          <span class="pill pill-blue">${escapeHtml(a.category)}</span>
        </div>
        <div style="font-size:13.5px; color:var(--text-soft); white-space:pre-wrap; margin-top:6px;">${escapeHtml(a.content)}</div>
      </div>`
    )
    .join("");
}
