const AUTH_TOKEN_KEY = "mira_access_token";
let authMode = "login";

document.addEventListener("DOMContentLoaded", () => {
  // Account login is intentionally scoped to this browser session. Remove any
  // token created by the previous persistent-login implementation.
  localStorage.removeItem(AUTH_TOKEN_KEY);
  document.getElementById("tabLogin").addEventListener("click", () => setAuthMode("login"));
  document.getElementById("tabSignup").addEventListener("click", () => setAuthMode("signup"));
  document.getElementById("authForm").addEventListener("submit", submitAuth);
  setAuthMode("login");
});

function setAuthMode(mode) {
  authMode = mode;
  document.getElementById("tabLogin").classList.toggle("active", mode === "login");
  document.getElementById("tabSignup").classList.toggle("active", mode === "signup");
  document.getElementById("nameGroup").classList.toggle("hidden", mode !== "signup");
  document.getElementById("phoneGroup").classList.toggle("hidden", mode !== "signup");
  document.getElementById("authName").required = mode === "signup";
  document.getElementById("authPhone").required = mode === "signup";
  document.getElementById("authSubmit").textContent = mode === "signup" ? "Create account" : "Log in";
  document.getElementById("passwordHint").textContent = mode === "signup" ? "(8+ characters)" : "";
  document.getElementById("authMessage").textContent = "";
}

async function submitAuth(event) {
  event.preventDefault();
  const button = document.getElementById("authSubmit");
  const message = document.getElementById("authMessage");
  button.disabled = true;
  message.textContent = "";
  const payload = { email: document.getElementById("authEmail").value.trim(), password: document.getElementById("authPassword").value };
  if (authMode === "signup") {
    payload.name = document.getElementById("authName").value.trim();
    payload.phone = document.getElementById("authPhone").value.trim();
  }
  try {
    const response = await fetch(`/api/auth/${authMode}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || "Authentication failed.");
    sessionStorage.setItem(AUTH_TOKEN_KEY, data.access_token);
    localStorage.setItem("mira_store_customer_profile", JSON.stringify({ name: data.customer.name, phone: data.customer.phone, email: data.customer.email, address: "" }));
    message.style.color = "#6ee7b7";
    message.textContent = `Welcome, ${data.customer.name}. Opening the store...`;
    setTimeout(() => { window.location.href = "/store"; }, 350);
  } catch (error) {
    message.style.color = "#fca5a5";
    message.textContent = error.message;
  } finally {
    button.disabled = false;
  }
}
