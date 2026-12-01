/* Owner-only page for NiuPay's keys (platform.html).

   Uses the dashboard's own sign-in: the same session token in this origin's
   localStorage. The API decides who the owner is and answers 404 to everyone
   else, so this page only shows what it is told. It never receives a key
   back, only "set, ending in …WXYZ", and it empties the fields after saving
   so a pasted key does not stay in the page. */
(function () {
  "use strict";

  const API_BASE = String(window.API_BASE_URL || "").trim().replace(/\/+$/, "") ||
    `${window.location.protocol}//${window.location.hostname}:8000`;
  const AUTH_STORAGE_KEY = "signage_auth_token";   // same key as app.js
  const FIELDS = ["api_key", "notify_secret", "mode"];

  const $ = (id) => document.getElementById(id);
  let current = null;

  function token() {
    try { return localStorage.getItem(AUTH_STORAGE_KEY) || ""; } catch (_) { return ""; }
  }

  async function call(method, path, body) {
    const headers = { Authorization: `Bearer ${token()}` };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const res = await fetch(`${API_BASE}${path}`, {
      method, headers, body: body === undefined ? undefined : JSON.stringify(body),
    });
    let data = null;
    try { data = await res.json(); } catch (_) { /* empty or not JSON */ }
    return { status: res.status, data };
  }

  function errorText(data, fallback) {
    const d = data && data.detail;
    if (d && typeof d === "object" && d.message) return d.message;
    if (typeof d === "string") return d;
    return fallback;
  }

  function show(state) {
    $("signed-out").hidden = state !== "signed-out";
    $("not-owner").hidden  = state !== "not-owner";
    $("panel").hidden      = state !== "panel";
  }

  function setMessage(el, text, kind) {
    el.textContent = text;
    el.className = `message${kind ? ` ${kind}` : ""}`;
  }

  function when(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    return Number.isNaN(d.getTime()) ? "" : d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
  }

  function describeSecret(s) {
    if (!s.set) return { text: "Not set", kind: "bad" };
    const tail = s.ends_with ? `, ending in …${s.ends_with}` : "";
    if (s.source === "dashboard") {
      const at = when(s.updated_at);
      return { text: `Saved here${tail}${at ? ` (${at})` : ""}`, kind: "ok" };
    }
    return { text: `From .env${tail}`, kind: "ok" };
  }

  function render(view) {
    current = view;
    for (const field of ["api_key", "notify_secret"]) {
      const d = describeSecret(view[field]);
      const el = $(`${field}-state`);
      el.textContent = d.text;
      el.className = `state ${d.kind}`;
      $(`${field}-clear`).hidden = view[field].source !== "dashboard";
    }
    const live = view.mode.value === "live";
    const modeEl = $("mode-state");
    const from = { dashboard: "saved here", env: "from .env", default: "default" }[view.mode.source] || "";
    modeEl.textContent = `${live ? "Live, real money" : "Test"}${from ? ` (${from})` : ""}`;
    modeEl.className = `state ${live ? "warn" : "ok"}`;
    $("mode-clear").hidden = view.mode.source !== "dashboard";
    for (const radio of document.querySelectorAll('input[name="mode"]')) {
      radio.checked = radio.value === view.mode.value;
    }
    $("unreadable-notice").hidden = !(view.api_key.unreadable || view.notify_secret.unreadable);
  }

  function handleAuthFailure(status) {
    if (status === 401) { show("signed-out"); setMessage($("status-line"), ""); return true; }
    if (status === 404) { show("not-owner"); setMessage($("status-line"), ""); return true; }
    return false;
  }

  async function load() {
    if (!token()) { show("signed-out"); setMessage($("status-line"), ""); return; }
    let r;
    try { r = await call("GET", "/platform/niupay"); } catch (_) {
      setMessage($("status-line"), "Couldn't reach the server. Reload to try again.", "bad");
      return;
    }
    if (handleAuthFailure(r.status)) return;
    if (r.status !== 200) {
      setMessage($("status-line"), errorText(r.data, `Couldn't load (HTTP ${r.status}).`), "bad");
      return;
    }
    setMessage($("status-line"), "");
    show("panel");
    render(r.data);
  }

  function setBusy(busy) {
    for (const id of ["save", "test"]) $(id).disabled = busy;
  }

  async function save(event) {
    event.preventDefault();
    const msg = $("form-message");
    const body = {};
    const apiKey = $("api_key").value.trim();
    const notifySecret = $("notify_secret").value.trim();
    if (apiKey) body.api_key = apiKey;
    if (notifySecret) body.notify_secret = notifySecret;
    const picked = document.querySelector('input[name="mode"]:checked');
    if (picked && current && picked.value !== current.mode.value) {
      if (picked.value === "live" &&
          !window.confirm("Switch to Live? From now on customers pay real money.")) {
        render(current);
        return;
      }
      body.mode = picked.value;
    }
    if (!Object.keys(body).length) {
      setMessage(msg, "Nothing to save: paste a key or pick a different mode.", "bad");
      return;
    }
    setBusy(true);
    setMessage(msg, "Saving…");
    try {
      const r = await call("PUT", "/platform/niupay", body);
      if (handleAuthFailure(r.status)) return;
      if (r.status !== 200) {
        setMessage(msg, errorText(r.data, `Not saved (HTTP ${r.status}).`), "bad");
        return;
      }
      $("api_key").value = "";
      $("notify_secret").value = "";
      render(r.data);
      setMessage(msg, "Saved.", "ok");
    } catch (_) {
      setMessage(msg, "Couldn't reach the server. Nothing was saved.", "bad");
    } finally {
      setBusy(false);
    }
  }

  async function clearField(field) {
    const label = { api_key: "API key", notify_secret: "notification secret", mode: "mode" }[field];
    if (!window.confirm(`Forget the ${label} saved here and use the one in .env?`)) return;
    const msg = $("form-message");
    try {
      const r = await call("DELETE", `/platform/niupay/${field}`);
      if (handleAuthFailure(r.status)) return;
      if (r.status !== 200) {
        setMessage(msg, errorText(r.data, `Not changed (HTTP ${r.status}).`), "bad");
        return;
      }
      render(r.data);
      setMessage(msg, `Using the ${label} from .env.`, "ok");
    } catch (_) {
      setMessage(msg, "Couldn't reach the server. Nothing was changed.", "bad");
    }
  }

  async function testConnection() {
    const msg = $("form-message");
    setBusy(true);
    setMessage(msg, "Asking NiuPay…");
    try {
      const r = await call("POST", "/platform/niupay/test");
      if (handleAuthFailure(r.status)) return;
      if (r.status !== 200 || !r.data) {
        setMessage(msg, errorText(r.data, `Test failed (HTTP ${r.status}).`), "bad");
        return;
      }
      setMessage(msg, r.data.message, r.data.ok ? "ok" : "bad");
    } catch (_) {
      setMessage(msg, "Couldn't reach the server.", "bad");
    } finally {
      setBusy(false);
    }
  }

  $("keys-form").addEventListener("submit", save);
  $("test").addEventListener("click", testConnection);
  for (const field of FIELDS) {
    $(`${field}-clear`).addEventListener("click", () => clearField(field));
  }
  load();
})();
