let catalog = [];
let selectedSkus = new Set();
const STORE_CUSTOMER_KEY = "mira_store_customer_profile";
const AUTH_TOKEN_KEY = "mira_access_token";

document.addEventListener("DOMContentLoaded", async () => {
  localStorage.removeItem(AUTH_TOKEN_KEY);
  restoreStoreCustomer();
  await loadLoggedInCustomer();
  document.getElementById("tabShop").addEventListener("click", () => switchStorePane("shop"));
  document.getElementById("tabMyOrders").addEventListener("click", () => {
    document.getElementById("lookupPhone").value = document.getElementById("stPhone").value.trim() || "9876543210";
    switchStorePane("orders");
    loadCustomerOrders();
  });

  document.getElementById("btnLookupOrders").addEventListener("click", loadCustomerOrders);
  document.getElementById("checkoutForm").addEventListener("submit", submitCheckout);
  document.getElementById("btnRandomCustomer").addEventListener("click", () => {
    const r = Math.floor(1000 + Math.random() * 9000);
    document.getElementById("stName").value = "Rohan Verma";
    document.getElementById("stPhone").value = `998877${r}`;
    document.getElementById("stEmail").value = `rohan.${r}@example.com`;
    document.getElementById("stAddress").value = "14 Banjara Hills Road No 12, Hyderabad 500034";
    document.getElementById("lookupPhone").value = `998877${r}`;
  });

  await fetchCatalog();
});

async function loadLoggedInCustomer() {
  const token = sessionStorage.getItem(AUTH_TOKEN_KEY);
  if (!token) return;
  try {
    const r = await fetch("/api/auth/me", { headers: { Authorization: `Bearer ${token}` } });
    if (!r.ok) throw new Error("expired");
    const d = await r.json();
    const c = d.customer;
    document.getElementById("stName").value = c.name || "";
    document.getElementById("stPhone").value = c.phone || "";
    document.getElementById("stEmail").value = c.email || "";
    document.getElementById("lookupPhone").value = c.phone || "";
    ["stName", "stPhone", "stEmail"].forEach((id) => { document.getElementById(id).readOnly = true; });
  } catch (_) {
    sessionStorage.removeItem(AUTH_TOKEN_KEY);
  }
}

function restoreStoreCustomer() {
  try {
    const saved = JSON.parse(localStorage.getItem(STORE_CUSTOMER_KEY) || "null");
    if (!saved) return;
    document.getElementById("stName").value = saved.name || "";
    document.getElementById("stPhone").value = saved.phone || "";
    document.getElementById("stEmail").value = saved.email || "";
    document.getElementById("stAddress").value = saved.address || "";
    document.getElementById("lookupPhone").value = saved.phone || "";
  } catch (_) {
    localStorage.removeItem(STORE_CUSTOMER_KEY);
  }
}

function switchStorePane(pane) {
  document.getElementById("tabShop").classList.toggle("active", pane === "shop");
  document.getElementById("tabMyOrders").classList.toggle("active", pane === "orders");
  document.getElementById("paneShop").classList.toggle("hidden", pane !== "shop");
  document.getElementById("paneOrders").classList.toggle("hidden", pane !== "orders");
}

async function fetchCatalog() {
  const r = await fetch("/api/store/catalog");
  const d = await r.json();
  catalog = d.products || [];
  renderCatalog();
}

function renderCatalog() {
  const grid = document.getElementById("catalogGrid");
  grid.innerHTML = catalog
    .map((p) => {
      const sel = selectedSkus.has(p.sku);
      const under50 = p.price <= 50;
      return `
      <div class="prod-card ${sel ? "selected" : ""}" onclick="toggleProduct('${p.sku}')">
        <div>
          <div class="prod-head">
            <span class="prod-emoji-tile">${p.icon}</span>
            <span class="prod-price">$${p.price.toFixed(2)}</span>
          </div>
          <div class="prod-title">${escapeHtml(p.name)}</div>
          <div class="prod-copy">${escapeHtml(p.desc)}</div>
        </div>
        <div class="prod-foot">
          <span class="pill ${under50 ? "pill-green" : "pill-amber"}">
            ${under50 ? "≤ $50 Auto-Refund" : "> $50 Supervisor Cap"}
          </span>
          <span class="prod-select-state ${sel ? "on" : "off"}">
            ${sel ? "✓ In Cart" : "+ Select"}
          </span>
        </div>
      </div>`;
    })
    .join("");

  let total = 0;
  catalog.forEach((p) => {
    if (selectedSkus.has(p.sku)) total += p.price;
  });
  document.getElementById("cartTotalText").textContent = `$${total.toFixed(2)}`;
  const badge = document.getElementById("cartCapBadge");
  if (total <= 50) {
    badge.className = "pill pill-green";
    badge.textContent = "≤ $50 Auto-Refund";
  } else {
    badge.className = "pill pill-amber";
    badge.textContent = "> $50 Supervisor Cap";
  }
}

window.toggleProduct = function (sku) {
  if (selectedSkus.has(sku)) selectedSkus.delete(sku);
  else selectedSkus.add(sku);
  renderCatalog();
};

async function submitCheckout(e) {
  e.preventDefault();
  const btn = document.getElementById("btnPlaceOrder");
  btn.disabled = true;
  btn.textContent = "Processing...";

  const payload = {
    customer_name: document.getElementById("stName").value.trim(),
    customer_phone: document.getElementById("stPhone").value.trim(),
    customer_email: document.getElementById("stEmail").value.trim(),
    shipping_address: document.getElementById("stAddress").value.trim(),
    payment_method: document.getElementById("stPayMethod").value,
    scenario_mode: document.getElementById("stScenario").value,
    items: Array.from(selectedSkus).map((sku) => ({ sku, qty: 1 })),
  };

  try {
    const headers = { "Content-Type": "application/json" };
    const token = sessionStorage.getItem(AUTH_TOKEN_KEY);
    if (token) headers.Authorization = `Bearer ${token}`;
    const r = await fetch("/api/store/checkout", {
      method: "POST",
      headers,
      body: JSON.stringify(payload),
    });
    const d = await r.json();
    if (!r.ok) {
      alert(d.detail || "Checkout failed");
      return;
    }

    localStorage.setItem(
      STORE_CUSTOMER_KEY,
      JSON.stringify({
        name: payload.customer_name,
        phone: d.customer.phone,
        email: payload.customer_email,
        address: payload.shipping_address,
      })
    );

    const orderList = d.orders || [{ order_id: d.order_id, total_amount: d.total_amount, suggested_prompt: d.suggested_prompt }];
    const allOrderIds = orderList.map((o) => o.order_id).join(", ");

    const banner = document.getElementById("receiptBanner");
    banner.classList.remove("hidden");
    banner.innerHTML = `
      <div>
        <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:4px;">
          <div style="font-size:17px; font-weight:800; color:#6ee7b7;">
            ${orderList.length} Separate Order${orderList.length === 1 ? "" : "s"} Placed
          </div>
          <span class="pill pill-green">Live</span>
        </div>
        <div style="font-size:13px; color:var(--text-soft); margin-bottom:10px;">Each selected product has its own order, payment, shipment, and issue state.</div>
        <div>
          ${orderList.map((o) => {
            const chatUrl = `/support?mode=chat&phone=${encodeURIComponent(d.customer.phone)}&prompt=${encodeURIComponent(o.suggested_prompt)}`;
            const voiceUrl = `/support?mode=voice&phone=${encodeURIComponent(d.customer.phone)}&prompt=${encodeURIComponent(o.suggested_prompt)}`;
            return `<div class="receipt-order-row"><span class="mono" style="font-weight:700; color:var(--accent-light);">${o.order_id}</span><div style="display:flex; gap:8px; flex-wrap:wrap;"><a href="${chatUrl}" class="btn btn-xs btn-primary">Ask Mira</a><a href="${voiceUrl}" class="btn btn-xs btn-ghost">Voice Call</a></div></div>`;
          }).join("")}
        </div>
      </div>
    `;
    window.scrollTo({ top: 0, behavior: "smooth" });
  } finally {
    btn.disabled = false;
    btn.textContent = "💳 Pay & Place Live Order";
  }
}

async function loadCustomerOrders() {
  const phone = document.getElementById("lookupPhone").value.trim() || "9876543210";
  const r = await fetch(`/api/store/orders?phone=${encodeURIComponent(phone)}`);
  const d = await r.json();
  const grid = document.getElementById("myOrdersGrid");

  if (!d.orders || d.orders.length === 0) {
    grid.innerHTML = `<div class="card" style="color:var(--muted);">No orders found for <strong>${escapeHtml(phone)}</strong>.</div>`;
    return;
  }

  grid.innerHTML = d.orders
    .map((o) => {
      const items = (o.items || []).map((i) => `${i.qty}x ${i.name}`).join(", ");
      const prompt = `Can you check order ${o.id} and help me with it?`;
      const supportUrl = `/support?mode=chat&phone=${encodeURIComponent(phone)}&prompt=${encodeURIComponent(prompt)}`;
      return `
      <div class="card">
        <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap;">
          <span class="mono" style="font-weight:700; font-size:14.5px; color:var(--accent-light);">${o.id}</span>
          <span class="pill ${statusPillClass(o.status)}">OMS: ${o.status}</span>
        </div>
        <div style="font-weight:700; font-size:15px; margin-top:8px;">${escapeHtml(items)} <span style="color:var(--muted); font-weight:600;">· $${o.total_amount.toFixed(2)}</span></div>
        <div class="order-meta-grid">
          <div><strong>Payment:</strong> <span class="pill ${statusPillClass(o.payment_status)}">${o.payment_status}</span></div>
          <div><strong>Shipment:</strong> ${o.shipment_status}</div>
          <div><strong>Courier:</strong> ${o.carrier} <span class="mono" style="color:var(--muted);">(${o.tracking_id})</span></div>
          <div><strong>Refund Ref:</strong> <span class="mono">${o.refund_ref || "—"}</span></div>
        </div>
        <div style="font-size:12.5px; color:var(--muted); margin-bottom:14px;">${escapeHtml(o.shipping_address)}</div>
        <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap; padding-top:12px; border-top:1px solid var(--border);">
          <a href="${supportUrl}" class="btn btn-xs btn-primary">Ask Mira →</a>
          <div style="display:flex; gap:6px; flex-wrap:wrap;">
            <button class="btn btn-xs btn-ghost" onclick="triggerGlitch('${o.id}', 'payment_glitch')">Break Sync</button>
            <button class="btn btn-xs btn-ghost" onclick="triggerGlitch('${o.id}', 'dispatch_now')">Dispatch</button>
            <button class="btn btn-xs btn-ghost" onclick="triggerGlitch('${o.id}', 'deliver_today')">Deliver</button>
          </div>
        </div>
      </div>`;
    })
    .join("");
}

window.triggerGlitch = async function (orderId, glitchType) {
  await fetch(`/api/store/orders/${orderId}/glitch`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ glitch_type: glitchType }),
  });
  await loadCustomerOrders();
};
