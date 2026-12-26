"use strict";
const $ = s => document.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const inr = n => "₹" + Number(n || 0).toLocaleString("en-IN", {maximumFractionDigits: 2});
let S = JSON.parse(localStorage.getItem("sv_session") || "null"); // {token, staff, restaurant, code}
let OWNER = JSON.parse(localStorage.getItem("sv_owner") || "null");
let pollTimer = null;

function toast(msg) {
  const t = $("#toast"); t.textContent = msg; t.classList.add("show");
  clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove("show"), 2800);
}
/* Server-warm flag: once any API response arrives in this tab session the
   server is awake, so "Waking up" must never show again on navigation or
   refresh within the session. sessionStorage survives refresh, not tab close. */
let _serverWarm = false;
try { _serverWarm = sessionStorage.getItem("sv_server_warm") === "1"; } catch {}
function markServerWarm() {
  if (_serverWarm) return; _serverWarm = true;
  try { sessionStorage.setItem("sv_server_warm", "1"); } catch {}
}
/* Reconnect banner: ONLY after a sustained outage — at least 3 failed
   attempts spanning more than 8 seconds with no success in between.
   A single slow/failed request (common on free hosting) must never flash
   the banner. Any successful response resets the streak and hides it. */
let _connFailCount = 0, _connFailSince = 0;
function reconnectBanner(show) {
  let el = document.getElementById("reconnect-bar");
  if (show && !el) {
    el = document.createElement("div");
    el.id = "reconnect-bar";
    el.style.cssText = "position:fixed;top:0;left:0;right:0;z-index:9999;background:#7a1f1f;" +
      "color:#fff;text-align:center;padding:.55rem 1rem;font-size:.92rem";
    el.textContent = "Reconnecting… please wait, your work is safe on this device.";
    document.body.appendChild(el);
  } else if (!show && el) el.remove();
}
function connFailed() {
  const now = Date.now();
  if (!_connFailCount) _connFailSince = now;
  _connFailCount++;
  if (_connFailCount >= 3 && now - _connFailSince >= 8000) reconnectBanner(true);
}
function connOk() {
  _connFailCount = 0; _connFailSince = 0;
  reconnectBanner(false);
}
function rememberDevice(code, restaurant, staff) {
  try { localStorage.setItem("sv_device", JSON.stringify({
    code, restaurantName: restaurant && restaurant.name,
    staff: staff && {id: staff.id, name: staff.name, role: staff.role, shift: staff.shift}})); } catch {}
}
function deviceMemory() {
  try { return JSON.parse(localStorage.getItem("sv_device") || "null"); } catch { return null; }
}
let _sessionGone = false;
function sessionGone() {
  // Token truly invalid (PIN reset / deactivated): keep cart draft + device
  // memory, go straight to PIN pad — one PIN entry, no full sign-in.
  if (_sessionGone) return; _sessionGone = true;
  const dev = deviceMemory();
  S = null; localStorage.removeItem("sv_session");
  _dataCache.clear(); _visitedScreens.clear(); _prefetchedFor = "";
  setTimeout(() => { _sessionGone = false; }, 3000);
  if (dev && dev.code && dev.staff) {
    toast("Enter your PIN to continue");
    pinPad(dev.code, {name: dev.restaurantName || ""}, dev.staff, true);
  } else landing(dev ? dev.code : "");
}
const _inflightGets = new Map();
/* ---- screen data cache: stale-while-revalidate ----
   Home already painted instantly from cache; every other screen waited on
   the network each visit ("reload" feel). Now a revisited screen paints
   its last data immediately, refreshes in the background, and re-renders
   quietly only if something changed. Common screens are prefetched after
   login so even the first visit is instant. Data stays fresh: cached
   entries revalidate after 3s, and any write marks everything stale. */
const _dataCache = new Map();  // key -> {data, at}
const _CACHE_SKIP = ["/api/dashboard", "/api/notifications", "/api/public/", "/api/display/", "/api/owner/", "/api/qr", "/api/health"];
function _cacheKey(path, token) {
  if (!S || !S.token || (token && token !== S.token)) return null;
  if (_CACHE_SKIP.some(x => path.startsWith(x))) return null;
  return S.code + "|" + S.staff.name + "|" + path;
}
function _cacheStore(key, data) { if (key) _dataCache.set(key, {data, at: Date.now()}); }
function _cacheMarkStale() { _dataCache.forEach(v => { v.at = 0; }); }
let _bgRefreshTimer = null;
function _scheduleScreenRefresh() {
  // Background data changed: quietly re-render the open screen, unless the
  // user is typing / in a form screen / a modal is open (never disturb work).
  if (["neworder", "settings", "payments"].includes(currentScreen)) return;
  const ae = document.activeElement;
  if (ae && ["INPUT", "SELECT", "TEXTAREA"].includes(ae.tagName)) return;
  const mr = document.getElementById("modal-root");
  if (mr && mr.innerHTML) return;
  clearTimeout(_bgRefreshTimer);
  _bgRefreshTimer = setTimeout(() => {
    const el = document.querySelector("#screen");
    const fn = SCREEN_FNS[currentScreen];
    if (el && fn && S && S.token) fn(el).catch(() => {});
  }, 60);
}
function api(path, opts = {}, token) {
  const method = (opts.method || "GET").toUpperCase();
  if (method === "GET") {  // dedupe identical concurrent reads (polling + screen)
    const key = path + "|" + (token || (S && S.token) || "");
    const ck = _cacheKey(path, token);
    if (opts.fresh) {  // correctness-critical (table Occupied/Free): never paint stale
      if (ck) _dataCache.delete(ck);
      const p = apiInner(path, opts, token).then(d => { _cacheStore(ck, d); return d; })
        .finally(() => { if (_inflightGets.get(key) === p) _inflightGets.delete(key); });
      _inflightGets.set(key, p);
      return p;
    }
    const hit = ck ? _dataCache.get(ck) : null;
    if (hit) {
      if (Date.now() - hit.at > 3000 && !_inflightGets.has(key)) {
        const before = JSON.stringify(hit.data);
        const bg = apiInner(path, opts, token).then(d => {
          _cacheStore(ck, d);
          if (JSON.stringify(d) !== before) _scheduleScreenRefresh();
          return d;
        }).catch(() => hit.data).finally(() => _inflightGets.delete(key));
        _inflightGets.set(key, bg);
      }
      return Promise.resolve(hit.data);  // instant paint, refresh behind
    }
    if (_inflightGets.has(key)) return _inflightGets.get(key);
    const p = apiInner(path, opts, token).then(d => { _cacheStore(ck, d); return d; })
      .finally(() => _inflightGets.delete(key));
    _inflightGets.set(key, p);
    return p;
  }
  return apiInner(path, opts, token).then(d => {
    _cacheMarkStale();
    // Table Occupied/Free and order lists must be right immediately after a
    // write — drop those entries so the next read is fresh, not stale-painted.
    [..._dataCache.keys()].forEach(k => {
      if (k.includes("|/api/tables") || k.includes("|/api/orders")) _dataCache.delete(k);
    });
    return d;
  });
}
async function apiInner(path, opts = {}, token) {
  const headers = {"Content-Type": "application/json"};
  const tok = token || (S && S.token);
  if (tok) headers.Authorization = "Bearer " + tok;
  const method = (opts.method || "GET").toUpperCase();
  // Auto-retry through cold starts / network blips instead of erroring out.
  // 502/503/504 = gateway, app never saw the request, safe to retry any method.
  // Network failure: retry reads; writes get one careful retry after reconnect.
  const delays = [1500, 3000, 5000, 8000, 12000, 15000, 15000];
  let lastErr = null;
  for (let attempt = 0; attempt <= delays.length; attempt++) {
    let r;
    try {
      const ctl = new AbortController();
      const killer = setTimeout(() => ctl.abort(), 20000);  // generous: free-host latency
      try {
        r = await fetch(path, {...opts, headers, signal: ctl.signal,
          body: opts.body ? JSON.stringify(opts.body) : undefined});
      } finally { clearTimeout(killer); }
    } catch (e) {
      lastErr = e;
      if (attempt < delays.length && (method === "GET" || attempt < 2)) {
        connFailed();
        await new Promise(res => setTimeout(res, delays[attempt]));
        continue;
      }
      connFailed();
      throw new Error("Connection problem. Check internet and try again — your cart is saved on this device.");
    }
    if ([502, 503, 504].includes(r.status) && attempt < delays.length) {
      connFailed();
      await new Promise(res => setTimeout(res, delays[attempt]));
      continue;
    }
    connOk();
    markServerWarm();  // server answered: awake for the rest of this session
    // Sliding refresh: server may hand back a fresh token.
    const fresh = r.headers.get("X-New-Token");
    if (fresh) {
      if (S && tok === S.token) { S.token = fresh; localStorage.setItem("sv_session", JSON.stringify(S)); }
      else if (OWNER && tok === OWNER.token) { OWNER.token = fresh; localStorage.setItem("sv_owner", JSON.stringify(OWNER)); }
    }
    let data = null; try { data = await r.json(); } catch {}
    if (!r.ok) {
      const msg = (data && data.detail) || "Something went wrong. Try again.";
      if (r.status === 401 && S && tok === S.token &&
          !path.includes("/login") && !path.includes("/api/open")) {
        sessionGone();
        throw new Error("Enter your PIN to continue");
      }
      throw new Error(msg);
    }
    return data;
  }
  connFailed();
  throw lastErr || new Error("Connection problem. Try again.");
}
const GET = p => api(p);
const GET_FRESH = p => api(p, {fresh: true});
const POST = (p, body) => api(p, {method: "POST", body});
const PUT = (p, body) => api(p, {method: "PUT", body});
const DEL = p => api(p, {method: "DELETE"});
function errBox(e) { return `<div class="error-box">${esc(e.message || e)}</div>`; }
/* Indian mobile validation (mirrors backend): 10 digits, starts 6-9, no fake patterns.
   Returns normalized number, or null after toasting the reason. Empty allowed if !required. */
function validPhone(raw, required = true) {
  let d = String(raw || "").replace(/\D/g, "");
  if (!d) { if (required) toast("Enter a valid 10-digit mobile number"); return required ? null : ""; }
  if (d.length === 12 && d.startsWith("91")) d = d.slice(2);
  else if (d.length === 11 && d.startsWith("0")) d = d.slice(1);
  if (d.length !== 10) { toast("Phone number must be exactly 10 digits"); return null; }
  if (!"6789".includes(d[0])) { toast("Enter a valid Indian mobile number (starts with 6, 7, 8 or 9)"); return null; }
  if (new Set(d).size <= 2 || ["1234567890","9876543210","0123456789"].includes(d)) {
    toast("That phone number looks fake. Enter your real mobile number so we can call to confirm."); return null;
  }
  return d;
}
/* ---- back navigation: in-app stack + browser history ---- */
let navStack = []; // [{kind:'screen',screen}|{kind:'order',id}|{kind:'landing'}|{kind:'staff'}|{kind:'pin',staffId}]
let navSuppress = false;
function navPush(entry) {
  if (navSuppress) return;
  const top = navStack[navStack.length - 1];
  if (top && JSON.stringify(top) === JSON.stringify(entry)) return;
  navStack.push(entry);
  try { history.pushState({sv: entry}, "", location.pathname + location.search); } catch {}
}
function renderNav(entry) {
  navSuppress = true;
  try {
    if (!entry) { if (S && S.token) appShell("dashboard"); else landing(); return; }
    if (entry.kind === "screen") appShell(entry.screen);
    else if (entry.kind === "order") { if (!$("#screen")) appShell("orders"); orderDetail(entry.id); }
    else if (entry.kind === "staff" && window._lastStaff)
      staffSelect(window._lastStaff.code, window._lastStaff.restaurant, window._lastStaff.staff);
    else if (entry.kind === "pin" && window._lastStaff) pinPadById(entry.staffId);
    else landing(window._lastStaff ? window._lastStaff.code : "");
  } finally { navSuppress = false; }
}
function goBack() {
  if (navStack.length > 1) {
    navStack.pop();
    renderNav(navStack[navStack.length - 1]);
    try { history.pushState({sv: navStack[navStack.length - 1]}, "", location.pathname + location.search); } catch {}
  } else if (S && S.token) { navStack = [{kind: "screen", screen: "dashboard"}]; renderNav(navStack[0]); }
  else landing();
}
function backBtn(label = "Back") {
  return `<button class="btn ghost small back-btn" onclick="goBack()">← ${label}</button>`;
}
let _loadSeq = 0;
function loading(el) {
  // Never flash "Waking up" on in-session navigation/refresh, and not at
  // all when the API answers fast (<1.5s). Only a true cold start that is
  // still waiting after 1.5s earns the waking message.
  const id = "sv-load-" + (++_loadSeq);
  el.innerHTML = `<div class="skeleton" id="${id}">Loading…</div>`;
  if (_serverWarm) return;
  setTimeout(() => {
    const box = document.getElementById(id);
    if (!box || _serverWarm) return;  // already loaded / server awake
    box.innerHTML = `Waking up…<div class="wake-bar"><span></span></div><div class="small">First open can take a few seconds — please wait</div>`;
  }, 1500);
}
function modal(html) {
  $("#modal-root").innerHTML = `<div class="modal-back" onclick="if(event.target===this)closeModal()">
    <div class="modal"><button class="modal-x" title="Close" onclick="closeModal()">✕</button>${html}</div></div>`;
}
function closeModal() { $("#modal-root").innerHTML = ""; }
function statusBadge(st) {
  const map = {new:"warn",preparing:"warn",ready:"ok",served:"ok",billed:"warn",paid:"ok",
    cancelled:"bad",pending:"warn",done:"grey",booked:"ok",seated:"ok","no-show":"bad",free:"ok",occupied:"warn",
    pending_confirmation:"warn",rejected:"bad",no_show:"bad"};
  const label = {pending_confirmation:"Pending confirmation",no_show:"No-show"}[st] || st;
  return `<span class="badge ${map[st] || "grey"}">${esc(label)}</span>`;
}

function typeLabel(o) {
  const t = typeof o === "string" ? o : (o && o.type) || "";
  const map = {dinein: "Dine-in", takeaway: "Takeaway", "online-pickup": "Online · Pickup",
    "online-delivery": "Online · Delivery", zomato: "🟥 ZOMATO", swiggy: "🟧 SWIGGY"};
  let label = map[t] || t;
  if (o && typeof o === "object" && o.partner_order_id)
    label += " #" + o.partner_order_id;
  return label;
}

/* ---------- inline SVG icons (stroke style) ---------- */
const ICON_PATHS = {
  home:'<path d="M3 10.5 12 3l9 7.5"/><path d="M5 9.5V21h14V9.5"/><path d="M9.5 21v-6h5v6"/>',
  orders:'<path d="M6 3h12v18l-2-1.4L14 21l-2-1.4L10 21l-2-1.4L6 21z"/><path d="M9 8h6M9 12h6"/>',
  plus:'<path d="M12 5v14M5 12h14"/>',
  kitchen:'<path d="M6 13.5A4.5 4.5 0 1 1 8 5.2a5 5 0 0 1 8 0A4.5 4.5 0 1 1 18 13.5V17H6z"/><path d="M6 20h12"/>',
  tables:'<rect x="4" y="4" width="16" height="16" rx="3"/><path d="M4 10h16M10 10v10"/>',
  menu:'<path d="M5 3v8M3 3v4a2 2 0 0 0 4 0V3M5 11v10"/><path d="M19 3c-2 0-3 3-3 6 0 2 1 3 3 3v9"/>',
  calendar:'<rect x="3" y="5" width="18" height="16" rx="2"/><path d="M3 10h18M8 3v4M16 3v4"/>',
  staff:'<circle cx="9" cy="8" r="3.5"/><path d="M3 20c0-3.3 2.7-5.5 6-5.5s6 2.2 6 5.5"/><path d="M16 5.2a3.5 3.5 0 0 1 0 6.3M18.5 14.9c1.7.8 2.8 2.5 2.8 5.1"/>',
  clock:'<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3.5 2"/>',
  chart:'<path d="M4 20V10M10 20V4M16 20v-8M22 20H2"/>',
  card:'<rect x="2.5" y="5" width="19" height="14" rx="2.5"/><path d="M2.5 10h19M6 15h4"/>',
  settings:'<circle cx="12" cy="12" r="3.2"/><path d="M19 12a7 7 0 0 0-.1-1.2l2-1.6-2-3.4-2.4 1a7 7 0 0 0-2-1.2L14 3h-4l-.5 2.6a7 7 0 0 0-2 1.2l-2.4-1-2 3.4 2 1.6A7 7 0 0 0 5 12c0 .4 0 .8.1 1.2l-2 1.6 2 3.4 2.4-1a7 7 0 0 0 2 1.2L10 21h4l.5-2.6a7 7 0 0 0 2-1.2l2.4 1 2-3.4-2-1.6c.1-.4.1-.8.1-1.2z"/>',
  bell:'<path d="M6 16v-5a6 6 0 1 1 12 0v5l1.5 3h-15z"/><path d="M10 21a2.2 2.2 0 0 0 4 0"/>',
  lock:'<rect x="5" y="11" width="14" height="9" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/>',
  key:'<circle cx="8" cy="15" r="4.5"/><path d="M11.2 11.8 20 3M16.5 6.5l3 3M13.8 9.2l2.2 2.2"/>',
  wallet:'<path d="M3 7a2 2 0 0 1 2-2h13a1 1 0 0 1 1 1v2"/><path d="M3 7v11a2 2 0 0 0 2 2h15a1 1 0 0 0 1-1v-8a1 1 0 0 0-1-1H5a2 2 0 0 1-2-3z"/><circle cx="16.5" cy="15" r="1.2"/>',
  flame:'<path d="M12 3c1 3-2.5 4.5-2.5 7a2.6 2.6 0 0 0 5.2 0c0-1-.5-1.8-1-2.6 2.3 1.2 3.8 3.4 3.8 6A5.5 5.5 0 0 1 6.5 13C6.5 8.5 11 6.5 12 3z"/>',
  check:'<path d="m4.5 12.5 5 5L19.5 7"/>',
  qr:'<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><path d="M14 14h3v3h-3zM21 14v.01M14 21v.01M18 18h3v3h-3z"/>',
  printer:'<path d="M7 8V3h10v5"/><rect x="3" y="8" width="18" height="8" rx="2"/><path d="M7 13h10v8H7z"/>',
  download:'<path d="M12 3v12M6.5 10 12 15.5 17.5 10M4 21h16"/>',
  refresh:'<path d="M20 12a8 8 0 1 1-2.3-5.6M20 3v4h-4"/>',
  pin:'<path d="M12 21s-7-5.6-7-11a7 7 0 1 1 14 0c0 5.4-7 11-7 11z"/><circle cx="12" cy="10" r="2.6"/>',
  phone:'<path d="M5 4h4l1.5 4.5L8 10a12 12 0 0 0 6 6l1.5-2.5L20 15v4a2 2 0 0 1-2.2 2A17 17 0 0 1 3 6.2 2 2 0 0 1 5 4z"/>',
  moon:'<path d="M20 14.5A8.5 8.5 0 1 1 9.5 4a7 7 0 0 0 10.5 10.5z"/>',
  crown:'<path d="m3 18 1.5-9L10 13l2-7 2 7 5.5-4L21 18z"/><path d="M4 21h16"/>',
  store:'<path d="M4 10v10h16V10M3 6l1.2-3h15.6L21 6c0 2-1.6 3.5-3.5 3.5S14 8 12 8s-3.5 1.5-5.5 1.5S3 8 3 6z"/><path d="M9.5 20v-5h5v5"/>',
  box:'<path d="m12 3 8.5 4.5v9L12 21l-8.5-4.5v-9z"/><path d="M3.5 7.5 12 12l8.5-4.5M12 12v9"/>',
  cash:'<rect x="2.5" y="6" width="19" height="12" rx="2"/><circle cx="12" cy="12" r="3"/><path d="M6 9.5h.01M18 14.5h.01"/>',
  alert:'<path d="M12 3 22 20H2z"/><path d="M12 10v4.5M12 17.5h.01"/>',
  shield:'<path d="M12 3l7.5 3v6c0 4.6-3.2 7.6-7.5 9-4.3-1.4-7.5-4.4-7.5-9V6z"/><path d="m9 12 2.2 2.2L15.5 10"/>',
  display:'<rect x="3" y="4" width="18" height="12" rx="2"/><path d="M9 20h6M12 16v4"/>',
  scooter:'<circle cx="5.5" cy="17.5" r="3"/><circle cx="18.5" cy="17.5" r="3"/><path d="M5.5 17.5 9 10h5l2 4.5h2.5M14 10l1.8-4H19"/>'
};
function icon(name, cls) {
  return `<svg class="${cls || ""}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICON_PATHS[name] || ""}</svg>`;
}

function initials(name) { return name.split(" ").map(w => w[0]).slice(0, 2).join("").toUpperCase(); }


/* ---- live clock + greeting (Asia/Kolkata) ----
   No-glitch rules: formatters created once, hour zero-padded, the tick
   mutates only the existing text node (never re-renders the shell or
   replaces nodes), identical text is never rewritten, and ticks are
   aligned to the wall-clock second so no second is shown twice/skipped.
   CSS gives .live-clock tabular numbers + nowrap so digit changes can
   never change the width and shove neighbouring buttons around. */
let clockTimer = null;
const _istFmt = new Intl.DateTimeFormat("en-IN", {timeZone: "Asia/Kolkata",
  weekday: "long", day: "2-digit", month: "long", year: "numeric",
  hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: true});
const _istHourFmt = new Intl.DateTimeFormat("en-GB", {timeZone: "Asia/Kolkata",
  hour: "2-digit", hour12: false});
function istParts(now) {
  const d = now || new Date();
  const parts = {}; _istFmt.formatToParts(d).forEach(x => parts[x.type] = x.value);
  const h24 = Number(_istHourFmt.format(d)) % 24;
  return {...parts, h24};
}
function greeting() {
  const h = istParts().h24;
  return h < 12 ? "Good morning" : h < 17 ? "Good afternoon" : "Good evening";
}
function clockText() {
  const p = istParts();
  return `${p.weekday}, ${p.day} ${p.month} ${p.year} · ${p.hour}:${p.minute}:${p.second} ${String(p.dayPeriod || "").toUpperCase()} IST`;
}
/* Stored timestamps are UTC; always display Asia/Kolkata. */
function fmtIST(iso, withDate = false) {
  if (!iso) return "";
  const d = new Date(String(iso).replace(" ", "T") + (String(iso).endsWith("Z") ? "" : "Z"));
  if (isNaN(d)) return String(iso).replace("T", " ").slice(0, 16);
  return new Intl.DateTimeFormat("en-IN", {timeZone: "Asia/Kolkata",
    ...(withDate ? {day: "numeric", month: "short", year: "numeric"} : {}),
    hour: "numeric", minute: "2-digit", hour12: true}).format(d);
}
function fmtISTDate(iso) {
  if (!iso) return "";
  const d = new Date(String(iso).replace(" ", "T") + (String(iso).endsWith("Z") ? "" : "Z"));
  if (isNaN(d)) return String(iso).slice(0, 10);
  return new Intl.DateTimeFormat("en-IN", {timeZone: "Asia/Kolkata",
    day: "numeric", month: "short", year: "numeric"}).format(d);
}
function _setTextNode(el, txt) {
  // Mutate the single existing text node in place; skip identical text.
  const n = el.firstChild;
  if (n && n.nodeType === 3 && el.childNodes.length === 1) {
    if (n.nodeValue !== txt) n.nodeValue = txt;
  } else if (el.textContent !== txt) el.textContent = txt;
}
function tickClock() {
  const txt = clockText();
  document.querySelectorAll(".live-clock").forEach(el => _setTextNode(el, txt));
  const g = document.getElementById("dash-greeting");
  if (g && S) _setTextNode(g, `${greeting()}, ${S.staff.name}`);
}
function startClock() {
  clearTimeout(clockTimer);
  tickClock();
  const step = () => {
    tickClock();
    // Align to the next wall-clock second (+20ms) instead of a drifting
    // 1000ms interval, which visibly repeats/skips a second (glitch).
    clockTimer = setTimeout(step, 1020 - (Date.now() % 1000));
  };
  clockTimer = setTimeout(step, 1020 - (Date.now() % 1000));
}

/* ================= routing ================= */
function route() {
  clearInterval(pollTimer);
  const p = location.pathname;
  let m;
  if (m = p.match(/^\/order\/([\w-]+)/)) return publicOrder(m[1].toUpperCase());
  if (m = p.match(/^\/book\/([\w-]+)/)) return publicBook(m[1].toUpperCase());
  if (m = p.match(/^\/display\/([\w-]+)/)) return displayScreen(m[1].toUpperCase());
  if (p === "/owner") return ownerScreen();
  if (S && S.token) { const a = sidebarState().active; return appShell(NAV.some(n => n[0] === a && n[3].includes(S.staff.role)) ? a : "dashboard"); }
  const dev = deviceMemory();
  if (dev && dev.code && dev.staff)
    return pinPad(dev.code, {name: dev.restaurantName || ""}, dev.staff, true);
  landing(dev ? dev.code : "");
}
window.addEventListener("popstate", e => {
  const entry = e.state && e.state.sv;
  if (entry) {
    const i = navStack.map(x => JSON.stringify(x)).lastIndexOf(JSON.stringify(entry));
    if (i >= 0) navStack = navStack.slice(0, i + 1); else navStack.push(entry);
    renderNav(entry);
  } else route();
});

/* ================= landing / staff login ================= */
function landing(prefillCode = "") {
  if (!prefillCode) { const d = deviceMemory(); if (d && d.code) prefillCode = d.code; }
  navPush({kind: "landing"});
  $("#app").innerHTML = `
  <div class="auth-wrap"><div class="auth-card">
    <div class="logo-badge" style="margin:0 auto .9rem">SV</div>
    <h1>Spice Villa's Kitchen</h1>
    <hr class="brand-rule"><p class="tagline">Smart Restaurant OS</p>
    <div class="food-art" aria-hidden="true">${icon("flame")}${icon("kitchen","mid")}${icon("flame")}</div>
    <div style="height:.7rem"></div>
    <div id="land-err"></div>
    <label style="text-align:left;display:block">Restaurant code</label>
    <input id="rest-code" placeholder="e.g. SPICE" value="${esc(prefillCode)}" autocapitalize="characters">
    <label style="text-align:left;display:block">Restaurant passcode</label>
    <input id="rest-pass" type="password" placeholder="Passcode">
    <button class="btn block" id="open-btn" onclick="openRestaurant()">Open Restaurant</button>
    <button class="btn secondary block" id="install-btn" style="display:none;margin-top:.7rem"
      onclick="installApp()">Install App</button>
    <p class="small muted" style="margin-top:1.1rem">
      Customer? Use your restaurant's order link.<br>
      <a href="/owner" onclick="event.preventDefault();history.pushState({},'', '/owner');route()">Owner sign in</a>
    </p>
  </div></div>`;
  $("#rest-pass").addEventListener("keydown", e => { if (e.key === "Enter") openRestaurant(); });
}
async function installApp() {
  if (window.deferredInstall) { deferredInstall.prompt(); }
  else toast("Use browser menu → Add to Home screen");
}
async function openRestaurant() {
  const code = $("#rest-code").value.trim().toUpperCase(), pass = $("#rest-pass").value;
  const btn = $("#open-btn"); btn.disabled = true; btn.innerHTML = '<span class="spinner"></span> Opening…';
  try {
    const d = await POST("/api/open", {code, passcode: pass});
    const dev = deviceMemory();
    rememberDevice(code, d.restaurant, dev && dev.code === code ? dev.staff : null);
    staffSelect(code, d.restaurant, d.staff);
  } catch (e) {
    $("#land-err").innerHTML = errBox(e);
    btn.disabled = false; btn.textContent = "Open Restaurant";
  }
}
const ROLE_ORDER = ["Admin", "Manager", "Cashier", "Waiter", "Kitchen"];
function staffByRole(list) {
  return ROLE_ORDER.map(role => [role, list.filter(s => s.role === role)])
    .filter(([, members]) => members.length)
    .concat([["Team", list.filter(s => !ROLE_ORDER.includes(s.role))]]
      .filter(([, members]) => members.length));
}
function staffSelect(code, restaurant, staff) {
  $("#app").innerHTML = `
  <div class="auth-wrap"><div class="auth-card staff-auth">
    <div class="logo-badge small" style="margin:0 auto .7rem">SV</div>
    <h1>${esc(restaurant.name)}</h1><hr class="brand-rule">
    <p class="muted" style="margin:.2rem 0 0">Who's working?</p>
    <p class="small muted" style="margin:.25rem 0 0">${esc(restaurant.location || "Select your profile to sign in")}</p>
    <div class="staff-groups">
      ${staffByRole(staff).map(([role, members]) => `
      <section class="staff-group">
        <div class="staff-group-head"><span>${esc(role)}</span><span class="staff-count">${members.length}</span></div>
        ${members.map(s => `<button type="button" class="staff-row" onclick="pinPadById(${s.id})"
            aria-label="Sign in as ${esc(s.name)}, ${esc(s.role)}">
          <span class="avatar staff-avatar">${initials(s.name)}</span>
          <span class="staff-row-main"><b>${esc(s.name)}</b>
            <span class="small muted">${esc(s.role)} · ${esc(s.shift)} shift</span></span>
          <span class="staff-status" title="Active"></span>
          <span class="staff-chevron" aria-hidden="true">›</span>
        </button>`).join("")}
      </section>`).join("")}
    </div>
    <div class="row" style="justify-content:center">
      <button class="btn ghost" onclick="goBack()">← Back</button>
      <button class="btn ghost" onclick="landing('${esc(code)}')">Different restaurant</button></div>
  </div></div>`;
}
let pinBuf = "";
function pinPadById(id) {
  const ctx = window._lastStaff; if (!ctx) return;
  const staff = ctx.staff.find(x => x.id === id); if (!staff) return;
  pinPad(ctx.code, ctx.restaurant, staff);
}
function pinPad(code, restaurant, staff, remembered = false) {
  pinBuf = "";
  navPush({kind: "pin", staffId: staff.id});
  $("#app").innerHTML = `
  <div class="auth-wrap"><div class="auth-card">
    <div style="text-align:left">${remembered
      ? `<button class="btn ghost small back-btn" onclick="landing('${esc(code)}')">← Different staff / restaurant</button>`
      : backBtn("Back to profiles")}</div>
    <div style="text-align:center">
      <div class="avatar lg">${initials(staff.name)}</div><b>${esc(staff.name)}</b>
      <div class="small muted">${esc(staff.role)} · ${esc(staff.shift)} shift</div></div>
    <div id="pin-err"></div>
    <div class="pin-dots" id="pin-dots">${"<span></span>".repeat(4)}</div>
    <div class="pin-pad">
      ${[1,2,3,4,5,6,7,8,9].map(n => `<button onclick="pinKey('${n}')">${n}</button>`).join("")}
      <button class="util" onclick="${remembered ? `landing('${esc(code)}')` : `openRestaurantBack('${esc(code)}')`}">←</button>
      <button onclick="pinKey('0')">0</button>
      <button class="util" onclick="pinKey('back')">⌫</button>
    </div>
    <p class="small muted" style="margin-top:1.1rem">Enter your 4-digit PIN<br>5 wrong tries locks for 15 minutes</p>
  </div></div>`;
  window._pinCtx = {code, restaurant, staff};
}
async function openRestaurantBack(code) {
  // re-open staff list without passcode: keep last list in memory
  if (window._lastStaff && window._lastStaff.code === code)
    staffSelect(code, window._lastStaff.restaurant, window._lastStaff.staff);
  else landing(code);
}
const _origStaffSelect = staffSelect;
staffSelect = function(code, restaurant, staff) {
  window._lastStaff = {code, restaurant, staff};
  navPush({kind: "staff"});
  _origStaffSelect(code, restaurant, staff);
};
async function pinKey(k) {
  if (k === "back") pinBuf = pinBuf.slice(0, -1);
  else if (pinBuf.length < 4) pinBuf += k;
  [...$("#pin-dots").children].forEach((d, i) => d.classList.toggle("filled", i < pinBuf.length));
  if (pinBuf.length === 4) {
    const {code, restaurant, staff} = window._pinCtx;
    try {
      const d = await POST("/api/staff/login", {code, staff_id: staff.id, pin: pinBuf});
      S = {token: d.token, staff: d.staff, restaurant: d.restaurant, code};
      localStorage.setItem("sv_session", JSON.stringify(S));
      rememberDevice(code, d.restaurant, d.staff);
      toast(`Welcome, ${d.staff.name}`);
      appShell("dashboard");
      if (d.must_change) setTimeout(() => changePinModal(true), 400);
    } catch (e) {
      $("#pin-err").innerHTML = errBox(e); pinBuf = "";
      [...$("#pin-dots").children].forEach(d => d.classList.remove("filled"));
    }
  }
}
function changePinModal(forced = false) {
  modal(`<h2>${forced ? "Set your own PIN" : "Change PIN"}</h2>
    ${forced ? '<p class="muted">You are using a temporary PIN. Please set your own 4-digit PIN now.</p>' : ""}
    <div id="cp-err"></div>
    <label>Current PIN</label><input id="cp-cur" inputmode="numeric" maxlength="4" type="password">
    <label>New PIN (4 digits)</label><input id="cp-new" inputmode="numeric" maxlength="4" type="password">
    <div class="row"><button class="btn" onclick="doChangePin()">Save PIN</button>
    <button class="btn ghost" onclick="closeModal()">${forced ? "Later" : "Cancel"}</button></div>`);
}
async function doChangePin() {
  try {
    const d = await POST("/api/staff/pin", {current: $("#cp-cur").value, new: $("#cp-new").value});
    if (d.token && S) { S.token = d.token; localStorage.setItem("sv_session", JSON.stringify(S)); }
    closeModal(); toast("PIN changed ✓");
  } catch (e) { $("#cp-err").innerHTML = errBox(e); }
}
async function logout() {
  try { await POST("/api/logout", {}); } catch {}
  S = null; localStorage.removeItem("sv_session");
  _dataCache.clear(); _visitedScreens.clear(); _prefetchedFor = ""; clearCartDraft(); navStack = [];
  const dev = deviceMemory();
  if (dev && dev.code && dev.staff) pinPad(dev.code, {name: dev.restaurantName || ""}, dev.staff, true);
  else landing();
}

/* ================= app shell ================= */
const NAV = [
  ["dashboard", "home", "Home", ["Admin","Manager","Cashier","Waiter","Kitchen"]],
  ["orders", "orders", "Orders", ["Admin","Manager","Cashier","Waiter"]],
  ["onlineorders", "bell", "Online Orders", ["Admin","Manager","Cashier"]],
  ["neworder", "plus", "New Order", ["Admin","Manager","Cashier","Waiter"]],
  ["kitchen", "kitchen", "Kitchen", ["Admin","Manager","Kitchen"]],
  ["tables", "tables", "Tables", ["Admin","Manager","Cashier","Waiter"]],
  ["menu", "menu", "Menu", ["Admin","Manager","Cashier","Waiter","Kitchen"]],
  ["reservations", "calendar", "Bookings", ["Admin","Manager","Cashier"]],
  ["staff", "staff", "Staff", ["Admin","Manager"]],
  ["attendance", "clock", "Attendance", ["Admin","Manager","Cashier","Waiter","Kitchen"]],
  ["reports", "chart", "Reports", ["Admin","Cashier"]],
  ["payments", "card", "Payments", ["Admin","Cashier"]],
  ["settings", "settings", "Settings", ["Admin"]],
];
let currentScreen = "dashboard";
let _shellKey = "";
function sidebarState() {
  try { return JSON.parse(localStorage.getItem("sv_sidebar") || "{}"); } catch { return {}; }
}
function saveSidebarState(patch) {
  try { localStorage.setItem("sv_sidebar", JSON.stringify({...sidebarState(), ...patch})); } catch {}
}
function toggleSidebar() {
  const shell = document.querySelector(".shell");
  if (!shell) return;
  const collapsed = shell.classList.toggle("sidebar-collapsed");
  saveSidebarState({collapsed});
}
function appShell(screen) {
  currentScreen = screen;
  navPush({kind: "screen", screen});
  saveSidebarState({active: screen});
  const role = S.staff.role;
  const nav = NAV.filter(n => n[3].includes(role));
  const key = S.code + "|" + S.staff.name + "|" + role;
  const existing = document.querySelector(".shell .sidebar");
  if (existing && _shellKey === key && document.querySelector("#screen")) {
    // Stable shell: never rebuild the sidebar on navigation/polling.
    // Only active highlight + screen content change, scroll is untouched.
    document.querySelectorAll(".nav-item[data-screen]").forEach(b =>
      b.classList.toggle("active", b.dataset.screen === screen));
    document.querySelectorAll(".bottom-nav button[data-screen]").forEach(b =>
      b.classList.toggle("active", b.dataset.screen === screen));
    const backSlot = document.querySelector("#back-slot");
    if (backSlot) backSlot.innerHTML = screen !== "dashboard" ? backBtn() : "";
    updateOnlineBadge();
  } else {
    _shellKey = key;
    const st = sidebarState();
    $("#app").innerHTML = `<div class="shell ${st.collapsed ? "sidebar-collapsed" : ""}">
    <aside class="sidebar" id="sidebar">
      <div class="brand"><div class="logo-badge small">SV</div>
        <div><b>${esc(S.restaurant.name)}</b><span class="small">${esc(S.staff.name)} · ${esc(role)}</span></div></div>
      <div class="nav-label">Restaurant</div>
      ${nav.map(n => `<button class="nav-item ${n[0] === screen ? "active" : ""}" data-screen="${n[0]}" onclick="appShell('${n[0]}')">${icon(n[1])} ${n[2]}${n[0]==="onlineorders" ? ' <span class="nav-badge" id="online-badge" style="display:none"></span>' : ""}</button>`).join("")}
      <div class="nav-label">Account</div>
      <button class="nav-item" onclick="changePinModal()">${icon("key")} Change PIN</button>
      <button class="nav-item" onclick="logout()">${icon("lock")} Lock / Sign out</button>
    </aside>
    <main class="main">
      <div class="topbar"><div class="row">
        <button class="icon-btn sidebar-toggle" title="Menu" onclick="toggleSidebar()">☰</button>
        <span id="back-slot">${screen !== "dashboard" ? backBtn() : ""}</span>
        <div class="who"><div class="avatar">${initials(S.staff.name)}</div>
        <div><b>${esc(S.staff.name)}</b><div class="muted small">${esc(role)} · ${esc(S.restaurant.name)}</div></div></div>
        </div><div class="row">
          <div class="small muted live-clock" style="text-align:right">${clockText()}</div>
          <button class="icon-btn" title="Notifications" onclick="showNotifications()">${icon("bell")}</button>
          <button class="btn ghost small" onclick="logout()">${icon("lock")} Lock</button>
        </div></div>
      <div id="screen"></div>
    </main>
    <nav class="bottom-nav">
      ${nav.map(n => `<button class="${n[0] === screen ? "active" : ""}" data-screen="${n[0]}" onclick="appShell('${n[0]}')">
        <span class="ic">${icon(n[1])}</span>${n[2]}</button>`).join("")}
    </nav>
  </div>`;
    const sb = document.querySelector("#sidebar");
    if (sb) {
      if (st.scroll) sb.scrollTop = st.scroll;
      sb.addEventListener("scroll", () => saveSidebarState({scroll: sb.scrollTop}), {passive: true});
    }
    startClock(); updateOnlineBadge();
  }
  const el = $("#screen");
  // Revisit: keep current content on screen (no loading spinner / reload
  // feel) — cached data paints instantly, fresh data swaps in behind.
  if (!_visitedScreens.has(screen)) loading(el);
  (SCREEN_FNS[screen] || scrDashboard)(el)
    .then(() => { _visitedScreens.add(screen); prefetchScreens(); })
    .catch(e => { if (!_visitedScreens.has(screen)) el.innerHTML = errBox(e); });
}
const SCREEN_FNS = {dashboard: scrDashboard, orders: scrOrders, neworder: scrNewOrder,
  kitchen: scrKitchen, onlineorders: scrOnlineOrders, tables: scrTables, menu: scrMenu,
  reservations: scrReservations, staff: scrStaff, attendance: scrAttendance,
  reports: scrReports, payments: scrPayments, settings: scrSettings};
const _visitedScreens = new Set();
let _prefetchedFor = "";
function prefetchScreens() {
  // Warm the cache for common screens (role-allowed only), staggered so the
  // free host is never hit with a burst. First visit then paints instantly.
  if (!S || !S.token) return;
  const key = S.code + "|" + S.staff.name;
  if (_prefetchedFor === key) return;
  _prefetchedFor = key;
  const role = S.staff.role, has = (...r) => r.includes(role);
  const day = new Date().toISOString().slice(0, 10);
  const [pf, pt] = payPresetRange("days60");
  const paths = [
    ...(has("Admin","Manager","Cashier","Waiter") ? ["/api/orders",
      "/api/orders?status=pending_confirmation", "/api/orders?status=preparing",
      "/api/orders?status=ready"] : []),
    ...(has("Admin","Manager","Kitchen") ? ["/api/kitchen"] : []),
    "/api/tables", "/api/menu",
    ...(has("Admin","Manager","Cashier") ? ["/api/reservations", "/api/waiters"] : []),
    ...(has("Admin","Manager") ? ["/api/staff"] : []),
    "/api/attendance",
    ...(has("Admin","Cashier") ? [`/api/reports?day=${day}`,
      `/api/payments?${new URLSearchParams({date_from: pf, date_to: pt})}`] : []),
    ...(has("Admin") ? ["/api/settings", "/api/audit", "/api/customers/flagged"] : []),
  ];
  paths.forEach((path, i) => setTimeout(() => {
    if (S && S.token && _prefetchedFor === key) GET(path).catch(() => {});
  }, 300 + i * 150));
}
async function showNotifications() {
  modal(`<h2> Notifications</h2><div id="notif-list"><div class="skeleton">Loading…</div></div>
    <button class="btn ghost" onclick="closeModal()">Close</button>`);
  try {
    const list = await GET("/api/notifications");
    $("#notif-list").innerHTML = list.length
      ? list.map(n => `<div class="menu-item"><span>${esc(n.message)}</span>
          <span class="small muted">${esc(fmtIST(n.created))}</span></div>`).join("")
      : `<div class="empty"><span class="big">${icon("flame")}</span>No notifications yet</div>`;
  } catch (e) { $("#notif-list").innerHTML = errBox(e); }
}

/* ================= screens ================= */
let _dashCache = null, _dashAt = 0, _dashPromise = null;
function getDashboard(force) {
  if (!force && _dashCache && Date.now() - _dashAt < 8000) return Promise.resolve(_dashCache);
  if (_dashPromise) return _dashPromise;
  _dashPromise = GET("/api/dashboard").then(d => {
    _dashCache = d; _dashAt = Date.now(); _dashPromise = null;
    try { localStorage.setItem("sv_dash", JSON.stringify(d)); } catch {}
    return d;
  }).catch(e => { _dashPromise = null; throw e; });
  return _dashPromise;
}
async function scrDashboard(el) {
  // Instant paint from last-known dashboard, then refresh quietly.
  let cached = _dashCache;
  if (!cached) { try { cached = JSON.parse(localStorage.getItem("sv_dash") || "null"); } catch {} }
  if (cached && cached.name === S.staff.name) { renderDashboard(el, cached); getDashboard(true).then(d => { if (currentScreen === "dashboard") renderDashboard(el, d); }).catch(() => {}); return; }
  renderDashboard(el, await getDashboard()); }
function renderDashboard(el, d) {
  const role = S.staff.role;
  const canKitchen = ["Admin", "Manager", "Kitchen"].includes(role);
  const canBookings = ["Admin", "Manager", "Cashier"].includes(role);
  // [icon, label, value, sub, onclick, viewLabel]
  const cards = [];
  if (d.today_amount !== undefined)
    cards.push(["wallet", "Today's amount", inr(d.today_amount), `${d.today_orders} orders today`,
      "appShell('payments')", "View payments"]);
  if (d.pending_confirmation)
    cards.push(["bell", "Pending confirmation", d.pending_confirmation, "online orders to confirm",
      "orderFilter='pending_confirmation';appShell('orders')", "Confirm orders"]);
  cards.push(["orders", "Active orders", d.active_orders, "not yet paid",
    role === "Kitchen" ? "appShell('kitchen')" : "orderFilter='';appShell('orders')",
    role === "Kitchen" ? "View kitchen" : "View orders"]);
  cards.push(["kitchen", "Kitchen pending", d.kitchen_pending, "tickets",
    canKitchen ? "appShell('kitchen')" : "orderFilter='preparing';appShell('orders')",
    canKitchen ? "View kitchen" : "View preparing"]);
  cards.push(["tables", "Tables free", d.tables_free, "ready for guests",
    "appShell('tables')", "View tables"]);
  cards.push(["calendar", "Bookings today", d.today_reservations, "reservations",
    canBookings ? "appShell('reservations')" : "appShell('tables')",
    canBookings ? "View bookings" : "View tables"]);
  if (d.my_orders !== undefined)
    cards.push(["staff", "My orders", d.my_orders, `${d.unread} new notifications`,
      "orderFilter='';appShell('orders')", "View my orders"]);
  el.innerHTML = `<div class="hero"><p class="tagline" style="margin:0 0 .3rem">${esc(S.restaurant.name)}</p>
    <h1 id="dash-greeting">${greeting()}, ${esc(d.name)}</h1>
    <div class="sub">${esc(S.staff.role)} · <span class="live-clock">${clockText()}</span></div></div>
    <div class="card spread"><div><b>Online orders ${d.online_on ? "🟢 ON" : "🔴 OFF"}</b>
      <div class="small muted">${d.online_on ? "Customers can order online (pickup only) — orders come to Online Orders" : "Online ordering is closed — turn ON to accept orders"}${S.restaurant.access_hours_label ? " · Customer access: " + esc(S.restaurant.access_hours_label) : ""}</div></div>
      ${S.staff.role === "Admin"
        ? `<label class="switch"><input type="checkbox" ${d.online_on ? "checked" : ""}
             onchange="toggleOnline(this.checked)"><span class="track"></span></label>`
        : statusBadge(d.online_on ? "ready" : "cancelled").replace(/ready|cancelled/, d.online_on ? "ON" : "OFF")}
    </div>
    <div class="grid c2">${cards.map(c => `<div class="card stat clickable" role="button" tabindex="0"
      aria-label="${c[1]}: ${c[2]}. ${c[5]}" onclick="${c[4]}"
      onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();${c[4]}}">
      <div class="stat-top"><div class="stat-ic">${icon(c[0])}</div>
        <span class="stat-arrow" aria-hidden="true">›</span></div>
      <div class="lbl">${c[1]}</div><div class="num">${c[2]}</div><div class="small muted">${c[3]}</div>
      <div class="stat-view">${c[5]} <span aria-hidden="true">→</span></div></div>`).join("")}</div>
    <div class="row">
      ${["Admin","Manager","Cashier","Waiter"].includes(S.staff.role)
        ? `<button class="btn" onclick="appShell('neworder')">${icon("plus")} New Order</button>
           <button class="btn secondary" onclick="appShell('orders')">${icon("orders")} View Orders</button>` : ""}
      ${["Admin","Manager","Kitchen"].includes(S.staff.role)
        ? `<button class="btn secondary" onclick="appShell('kitchen')">${icon("kitchen")} Kitchen</button>` : ""}
    </div>
    <p class="dash-footer"><a href="/book/${S.code}" target="_blank">Book a table</a><span>·</span><a href="/display/${S.code}" target="_blank">QR display</a></p>`;
}
async function toggleOnline(on) {
  try { await POST(`/api/settings/online/${on ? 1 : 0}`, {});
    toast(on ? "Online orders ON ✓" : "Online orders OFF"); appShell("dashboard");
  } catch (e) { toast(e.message); }
}

let orderFilter = "";
async function updateOnlineBadge() {
  try { const d = await getDashboard(); const b = $("#online-badge");
    if (b && d.pending_confirmation) { b.textContent = d.pending_confirmation; b.style.display = ""; }
  } catch {}
}
function orderLinkCard(compact) {
  const url = location.origin + "/order/" + S.code;
  if (compact) return `<div class="card online-link-compact">
    <img class="online-qr-sm" src="/api/qr?data=${encodeURIComponent(url)}" alt="Scan to order online">
    <div class="online-link-meta"><b>Online order link</b>
      <a href="/order/${S.code}" target="_blank">${url.replace(/^https?:\/\//, "")}</a></div>
    <div class="online-link-actions">
      <button class="btn secondary small" onclick="copyOrderLink()">Copy</button>
      <button class="btn small" onclick="shareOrderLink()">Share</button></div></div>`;
  return `<div class="card online-link-card"><h2>📱 Customer online order link</h2>
    <p class="small muted">Share this link / QR with customers. Their orders arrive in <b>Online Orders</b> for confirmation.</p>
    <div class="row"><input readonly value="${url}" onclick="this.select()" style="flex:1;min-width:200px;margin:0">
    <button class="btn secondary" onclick="copyOrderLink()">Copy link</button>
    <button class="btn" onclick="shareOrderLink()">Share</button></div>
    <div class="center" style="margin-top:.8rem"><img src="/api/qr?data=${encodeURIComponent(url)}" width="170" alt="Online order QR">
    <div class="small muted">Scan to order online</div></div></div>`;
}
async function copyOrderLink() {
  const url = location.origin + "/order/" + S.code;
  try { await navigator.clipboard.writeText(url); toast("Order link copied ✓"); }
  catch { toast(url); }
}
async function shareOrderLink() {
  const url = location.origin + "/order/" + S.code;
  if (navigator.share) { try { await navigator.share({title: S.restaurant.name, text: "Order online from " + S.restaurant.name, url}); } catch {} }
  else copyOrderLink();
}
async function scrOnlineOrders(el) {
  const orders = (await GET("/api/orders")).filter(o => String(o.type).startsWith("online"));
  const pending = orders.filter(o => o.status === "pending_confirmation");
  el.innerHTML = `<h1>Online Orders ${pending.length ? `<span class="badge warn">${pending.length} to confirm</span>` : ""}</h1>
    <p class="muted">Orders customers placed online (pickup only). Confirm by call/WhatsApp first — kitchen starts only after you confirm.</p>
    <div class="card"><b>Zomato / Swiggy order?</b>
      <p class="small muted">Auto orders need Zomato/Swiggy partner registration & approval. Until then, enter the partner order manually — kitchen and billing will see it marked ZOMATO/SWIGGY.</p>
      <button class="btn secondary" onclick="appShell('neworder');setTimeout(()=>{const t=document.getElementById('no-type');if(t){t.value='zomato';t.dispatchEvent(new Event('change'));}},60)">＋ Add Zomato/Swiggy order</button></div>
    ${orderLinkCard()}
    ${orders.length ? orders.map(o => `
      <div class="card clickable" onclick="orderDetail(${o.id})">
        <div class="spread"><span class="order-code">${esc(o.code)}</span>${statusBadge(o.status)}</div>
        <div class="small muted">Token ${o.token} · ${esc(typeLabel(o))}${o.customer_name ? " · " + esc(o.customer_name) : ""}${o.phone ? " · " + esc(o.phone) : ""} · ${esc(fmtIST(o.created))}</div>
        <div class="small">${o.items.map(i => `${i.qty}× ${esc(i.name)}`).join(", ")}</div>
        ${o.status === "pending_confirmation" ? `<div class="small" style="color:var(--warn);margin-top:.35rem"><b>Tap to call/WhatsApp and confirm →</b></div>` : ""}
        ${o.total !== undefined ? `<div class="spread" style="margin-top:.4rem"><span>Total <b>${inr(o.total)}</b></span><span>Balance <b>${inr(o.balance)}</b></span></div>` : ""}
      </div>`).join("")
    : `<div class="empty"><span class="big">${icon("bell")}</span>No online orders yet.<br><span class="small">Share the order link above with customers.</span></div>`}`;
}
async function scrOrders(el) {
  const orders = await GET("/api/orders" + (orderFilter ? `?status=${orderFilter}` : ""));
  const filters = ["", "pending_confirmation", "new", "preparing", "ready", "served", "billed", "paid"];
  el.innerHTML = `<div class="spread"><h1>${S.staff.role === "Waiter" ? "My Orders" : "Orders"}</h1>
    <button class="btn small" onclick="appShell('neworder')">${icon("plus")} New</button></div>
    <div class="chips">${filters.map(f =>
      `<button class="chip ${orderFilter === f ? "active" : ""}"
        onclick="orderFilter='${f}';appShell('orders')">${f === "pending_confirmation" ? "Pending confirmation" : f || "All"}</button>`).join("")}</div>
    ${orders.length ? orders.map(o => `
      <div class="card clickable" onclick="orderDetail(${o.id})">
        <div class="spread"><span class="order-code">${esc(o.code)}</span>${statusBadge(o.status)}</div>
        <div class="small muted">Token ${o.token} · ${esc(typeLabel(o))}${o.table_name ? " · Table " + esc(o.table_name) : ""}
          ${o.customer_name ? " · " + esc(o.customer_name) : ""}${o.waiter_name ? " · " + esc(o.waiter_name) : ""}
          · ${esc(fmtIST(o.created))}</div>
        <div class="small">${o.items.map(i => `${i.qty}× ${esc(i.name)}`).join(", ")}</div>
        ${o.status === "pending_confirmation" ? `<div class="small" style="color:var(--warn);margin-top:.35rem">
          Online order — call/WhatsApp customer to confirm before kitchen starts. Tap to open.</div>` : ""}
        ${o.customer_history && (o.customer_history.no_shows || o.customer_history.blocked)
          ? `<div class="small" style="color:var(--bad);margin-top:.35rem">⚠ Customer history:
             ${o.customer_history.no_shows} no-show(s)${o.customer_history.blocked ? " · blocked from online ordering" : ""}</div>` : ""}
        ${o.total !== undefined ? `<div class="spread" style="margin-top:.4rem">
          <span>Total <b>${inr(o.total)}</b></span>
          <span class="${o.balance > 0 ? "" : "muted"}">Balance <b>${inr(o.balance)}</b></span></div>` : ""}
      </div>`).join("")
    : `<div class="empty"><span class="big">${icon("orders")}</span>No orders here yet.<br>
       <button class="btn" style="margin-top:1rem" onclick="appShell('neworder')">${icon("plus")} Create order</button></div>`}`;
}

/* ---- new order / item picker ---- */
let cart = {}; let menuCache = [];
let cartDraftKey = "sv_cart_draft";
function saveCartDraft(extra) {
  try {
    const prev = JSON.parse(localStorage.getItem(cartDraftKey) || "{}");
    localStorage.setItem(cartDraftKey, JSON.stringify({...prev, cart, ...(extra || {}), saved: Date.now()}));
  } catch {}
}
function loadCartDraft() {
  try { return JSON.parse(localStorage.getItem(cartDraftKey) || "null"); } catch { return null; }
}
function clearCartDraft() { try { localStorage.removeItem(cartDraftKey); } catch {} }
function restoreCart() {
  const d = loadCartDraft();
  cart = (d && d.cart && typeof d.cart === "object") ? d.cart : {};
  return d;
}
function refreshCartTotal() {
  const tot = document.getElementById("cart-total");
  if (!tot) return;
  const sum = cartItems().reduce((a, i) => {
    const m = menuCache.find(x => x.id === i.menu_item_id);
    return a + (m && m.price ? m.price * i.qty : 0);
  }, 0);
  const n = cartItems().reduce((a, i) => a + i.qty, 0);
  const gstPct = (S && S.restaurant && S.restaurant.gst_percent) ?? 5;
  const grand = sum * (1 + gstPct / 100);
  // Big, clear count + total in the always-visible bottom cart bar.
  tot.innerHTML = n
    ? `<span class="cart-count">${n} item${n === 1 ? "" : "s"}</span>` +
      `<span class="cart-amount">${inr(grand)}</span>` +
      `<span class="cart-sub">${inr(sum)} + ${gstPct}% GST</span>`
    : `<span class="cart-count">Cart is empty</span><span class="cart-sub">Add items from the menu</span>`;
  const bar = tot.closest(".cart-bar");
  if (bar) bar.classList.toggle("has-items", n > 0);
}
function cartItems() {
  return Object.entries(cart).filter(([, q]) => q > 0)
    .map(([id, qty]) => ({menu_item_id: Number(id), qty}));
}
function menuPickerHTML(showPrices = true) {
  const cats = [...new Set(menuCache.map(m => m.category))];
  const chips = `<div class="chips">${cats.map(cat =>
    `<button class="chip" onclick="document.getElementById('cat-${esc(cat).replace(/[^a-z0-9]/gi,"")}')?.scrollIntoView({behavior:'smooth'})">${esc(cat)}</button>`).join("")}</div>`;
  return chips + cats.map(cat => `<div class="cat-title" id="cat-${esc(cat).replace(/[^a-z0-9]/gi,"")}">${esc(cat)}</div>` +
    menuCache.filter(m => m.category === cat).map(m => `
    <div class="menu-item"><div>
      <span class="veg-dot ${m.veg ? "" : "nonveg"}"></span><b>${esc(m.name)}</b>
      ${showPrices && m.price !== undefined ? `<div class="small price">${inr(m.price)}</div>` : ""}
      ${!m.available ? '<span class="badge bad">Unavailable</span>' : ""}
    </div>
    <div class="qty-ctl">
      <button onclick="cartQty(${m.id},-1)" ${!m.available ? "disabled" : ""}>−</button>
      <b id="qty-${m.id}">${cart[m.id] || 0}</b>
      <button onclick="cartQty(${m.id},1)" ${!m.available ? "disabled" : ""}>+</button>
    </div></div>`).join("")).join("");
}
function cartQty(id, delta) {
  cart[id] = Math.max(0, (cart[id] || 0) + delta);
  if (!cart[id]) delete cart[id];
  saveCartDraft();
  const el = document.getElementById("qty-" + id); if (el) el.textContent = cart[id];
  refreshCartTotal();
}
async function scrNewOrder(el) {
  cartDraftKey = "sv_cart_draft";
  const draft = restoreCart();
  const [menu, tables, waiters] = await Promise.all([
    GET("/api/menu"), GET_FRESH("/api/tables"),
    ["Admin","Manager","Cashier"].includes(S.staff.role) ? GET("/api/waiters") : Promise.resolve([])]);
  menuCache = menu;
  el.innerHTML = `<h1>New Order</h1><div class="card">
    <label>Order type</label>
    <select id="no-type" onchange="noTypeChange()">
      <option value="dinein">Dine-in</option><option value="takeaway">Takeaway</option>
      <option value="zomato">🟥 Zomato (manual entry)</option>
      <option value="swiggy">🟧 Swiggy (manual entry)</option></select>
    <div id="no-partner-wrap" style="display:none">
      <p class="small muted">Manual entry only — auto orders need Zomato/Swiggy partner registration & approval.
      Kitchen ticket and bill will be marked with the platform name.</p>
      <label>Partner order ID</label><input id="no-partner-id" placeholder="e.g. ZOM12345">
      <label>Amount paid on platform / to collect (₹, optional)</label>
      <input id="no-partner-amount" type="number" step="0.01" min="0" placeholder="0">
    </div>
    <div id="no-table-wrap"><label>Table</label>
      <select id="no-table"><option value="">— Select table —</option>
      ${tables.filter(t => t.active !== 0).map(t => `<option value="${t.id}">${esc(t.name)} (${t.seats} seats)${t.order ? ` · OCCUPIED (${esc(t.order.code)}) — items go to same bill` : " · free"}</option>`).join("")}
      </select>
      <p class="small muted">Ordering on an occupied table adds items to its existing bill — no separate bill.</p></div>
    ${waiters.length ? `<label>Assign waiter</label><select id="no-waiter">
      <option value="">— Unassigned —</option>
      ${waiters.map(w => `<option value="${w.id}">${esc(w.name)} (${esc(w.shift)})</option>`).join("")}</select>` : ""}
    <label>Customer name (optional)</label><input id="no-name" placeholder="Guest name">
    <label>Phone (optional)</label><input id="no-phone" inputmode="tel" maxlength="15" placeholder="10-digit mobile">
    </div>
    <div class="card"><h2>Menu</h2>${menuPickerHTML()}</div>
    <div class="card spread cart-bar">
      <b id="cart-total">Cart is empty</b>
      <button class="btn" id="no-submit" onclick="submitOrder()">Send to Kitchen ➜</button>
    </div>`;
  // Restore in-progress order draft (survives refresh / session re-entry)
  if (draft) {
    if (draft.type) { $("#no-type").value = draft.type; noTypeChange(); }
    if (draft.table_id && $("#no-table")) $("#no-table").value = draft.table_id;
    if (draft.waiter_id && $("#no-waiter")) $("#no-waiter").value = draft.waiter_id;
    if (draft.customer_name) $("#no-name").value = draft.customer_name;
    if (draft.phone) $("#no-phone").value = draft.phone;
    if (Object.keys(cart).length) toast("Restored your in-progress order");
  }
  refreshCartTotal();
  const saveForm = () => saveCartDraft({type: $("#no-type").value,
    table_id: $("#no-table") ? $("#no-table").value : "",
    waiter_id: $("#no-waiter") ? $("#no-waiter").value : "",
    customer_name: $("#no-name").value, phone: $("#no-phone").value});
  ["no-type","no-table","no-waiter","no-name","no-phone"].forEach(id => {
    const f = document.getElementById(id);
    if (f) { f.addEventListener("change", saveForm); f.addEventListener("input", saveForm); }
  });
}
function noTypeChange() {
  const t = $("#no-type").value;
  const tw = $("#no-table-wrap"); if (tw) tw.style.display = t === "dinein" ? "block" : "none";
  const pw = $("#no-partner-wrap"); if (pw) pw.style.display = ["zomato","swiggy"].includes(t) ? "block" : "none";
  const btn = $("#no-submit");
  if (btn) btn.textContent = ["zomato","swiggy"].includes(t) ? "Add partner order ➜" : "Send to Kitchen ➜";
}
async function submitOrder() {
  const items = cartItems();
  if (!items.length) return toast("Add at least one item");
  const type = $("#no-type").value;
  const tableId = type === "dinein" && $("#no-table").value ? Number($("#no-table").value) : null;
  if (type === "dinein" && !tableId) return toast("Select a table for dine-in");
  const phone = validPhone($("#no-phone").value, false);
  if (phone === null) return;
  const btn = $("#no-submit"); btn.disabled = true; btn.innerHTML = '<span class="spinner"></span> Sending…';
  try {
    const o = ["zomato", "swiggy"].includes(type)
      ? await POST("/api/orders/partner", {platform: type,
          partner_order_id: $("#no-partner-id").value.trim(),
          amount: Number($("#no-partner-amount").value || 0),
          customer_name: $("#no-name").value, phone, items})
      : await POST("/api/orders", {type, table_id: tableId,
          waiter_id: $("#no-waiter") && $("#no-waiter").value ? Number($("#no-waiter").value) : null,
          customer_name: $("#no-name").value, phone, items});
    clearCartDraft(); cart = {};
    toast(o.added_to_existing
      ? `Added to ${o.code} — same bill ✓`
      : `Order ${o.code} sent to kitchen ✓`);
    orderDetail(o.id);
  } catch (e) { toast(e.message); btn.disabled = false; noTypeChange(); }
}

/* ---- order detail / billing ---- */
async function orderDetail(oid) {
  navPush({kind: "order", id: oid});
  const el = $("#screen"); if (!el) return appShell("orders");
  if (!_dataCache.has(_cacheKey(`/api/orders/${oid}`) || "")) loading(el);
  try {
    const o = await GET(`/api/orders/${oid}`);
    const role = S.staff.role, canBill = ["Admin", "Cashier"].includes(role);
    el.innerHTML = `
    ${backBtn("Back")} <button class="btn ghost small" onclick="appShell('orders')">All orders</button>
    <div class="spread" style="margin-top:.6rem"><h1>${esc(o.code)}</h1>${statusBadge(o.status)}</div>
    <p class="muted">Token ${o.token} · ${esc(typeLabel(o))}${o.table_name ? " · Table " + esc(o.table_name) : ""}
      ${o.customer_name ? " · " + esc(o.customer_name) : ""}${o.phone ? " · " + esc(o.phone) : ""}
      ${o.waiter_name ? " · Waiter: " + esc(o.waiter_name) : ""}</p>
    <div class="card"><h2>Bill</h2>
      <div class="bill-step"><div class="bill-step-head"><span class="bill-num">1</span><b>Items</b></div>
      ${o.items.map(i => `<div class="menu-item"><span>${i.qty}× <b>${esc(i.name)}</b>
        ${i.note ? `<span class="small muted">(${esc(i.note)})</span>` : ""}</span>
        ${i.price !== undefined ? `<span>${inr(i.price * i.qty)}</span>` : ""}</div>`).join("")}
      ${o.total !== undefined ? `<div class="menu-item"><span class="muted">Subtotal</span><b>${inr(o.subtotal)}</b></div></div>
      <div class="bill-step"><div class="bill-step-head"><span class="bill-num">2</span><b>Discount</b></div>
      ${o.discount ? `<div class="bill-saved"><b>🎉 You saved ${inr(o.discount)} (${o.discount_percent}%)</b><b>−${inr(o.discount)}</b></div>`
        : `<div class="menu-item"><span class="muted">No discount</span><span>${inr(0)}</span></div>`}</div>
      <div class="bill-step"><div class="bill-step-head"><span class="bill-num">3</span><b>GST (${o.gst_percent}%)</b></div>
      <div class="menu-item"><span class="muted">Tax added</span><span>+${inr(o.gst)}</span></div></div>
      <div class="bill-step bill-total"><div class="bill-step-head"><span class="bill-num">4</span><b>Total payable</b></div>
      <div class="bill-total-amt">${inr(o.total)}</div></div>
      <div class="bill-step"><div class="bill-step-head"><span class="bill-num">5</span><b>Paid / Balance</b></div>
      <div class="menu-item"><span class="muted">Already paid</span><span>${inr(o.paid)}</span></div>
      <div class="menu-item"><b>Balance to pay</b><b style="font-size:1.25rem;color:${o.balance > 0 ? "var(--bad)" : "var(--ok)"}">${o.balance > 0 ? inr(o.balance) : "Paid ✓"}</b></div></div>` : "</div>"}
    </div>
    ${o.partner_platform ? `<div class="card"><b>${esc(typeLabel(o))}</b>
      <div class="small muted">Manual partner entry${o.partner_amount ? " · platform amount " + inr(o.partner_amount) : ""}.
      Auto orders need partner registration & approval.</div></div>` : ""}
    ${o.status === "pending_confirmation" ? `<div class="card" style="border-color:var(--warn)">
      <h2>Pending confirmation</h2>
      <p class="muted">Online order. Kitchen has <b>not</b> started. Call or WhatsApp the customer
        to confirm the order and number first — this stops fake orders and no-shows.</p>
      ${o.confirm_phone ? `<div class="row">
        <a class="btn secondary" href="tel:+91${o.confirm_phone}">Call ${o.confirm_phone}</a>
        <a class="btn secondary" target="_blank" rel="noopener"
           href="https://wa.me/91${o.confirm_phone}?text=${encodeURIComponent("Hello " + (o.customer_name || "") + ", this is " + S.restaurant.name + ". Confirming your order " + o.code + " (Token " + o.token + "). Please reply YES to confirm.")}">WhatsApp</a>
      </div>` : ""}
      ${["Admin","Manager","Cashier"].includes(role) ? `<div class="row" style="margin-top:.8rem">
        <button class="btn ok" onclick="confirmOrder(${o.id})">✓ Customer confirmed — send to kitchen</button>
        <button class="btn danger" onclick="if(confirm('Reject this order? Kitchen will not cook it.'))rejectOrder(${o.id})">Reject</button>
        <button class="btn ghost" onclick="if(confirm('Mark as no-show?'))noShowOrder(${o.id})">No-show</button>
      </div>` : ""}
    </div>` : ""}
    ${o.customer_history && ["Admin","Cashier"].includes(role) ? `<div class="card"><h2>Customer history</h2>
      <div class="small">${o.customer_history.total_orders} order(s) · ${o.customer_history.paid_orders} paid ·
        ${o.customer_history.no_shows} no-show(s) · ${o.customer_history.rejected} rejected
        ${o.customer_history.blocked ? ' · <b style="color:var(--bad)">blocked from online ordering</b>' : ""}</div>
      ${o.customer_history.no_shows ? `<p class="small" style="color:var(--warn)">⚠ This customer has not shown up before — confirm carefully.</p>` : ""}
    </div>` : ""}
    ${o.payments && o.payments.length ? `<div class="card"><h2>Payments received</h2>
      ${o.payments.map(p => `<div class="menu-item"><span><b>${inr(p.amount)}</b>
        · ${esc(p.method.toUpperCase())} · by ${esc(p.by_staff || "—")}</span>
        <span class="small muted">${esc(fmtIST(p.created, true))}</span></div>`).join("")}
    </div>` : ""}
    <div class="row">
      ${o.status !== "paid" && o.status !== "cancelled" && o.status !== "pending_confirmation"
          && o.status !== "rejected" && o.status !== "no_show" ? `
        <button class="btn secondary" onclick="addItemsModal(${o.id})">Add items</button>
        <button class="btn secondary" onclick="setOrderStatus(${o.id},'served')">Served</button>
        ${["Admin","Manager","Cashier"].includes(role)
          ? `<button class="btn secondary" onclick="assignModal(${o.id})">Assign waiter</button>` : ""}
        ${["Admin","Manager"].includes(role)
          ? `<button class="btn danger" onclick="if(confirm('Cancel this order?'))setOrderStatus(${o.id},'cancelled')">Cancel order</button>` : ""}
        ${String(o.type).startsWith("online") && ["Admin","Manager","Cashier"].includes(role)
          ? `<button class="btn ghost" onclick="if(confirm('Customer did not come? Mark no-show. Repeat no-shows get blocked from online ordering.'))noShowOrder(${o.id})">Mark no-show</button>` : ""}
      ` : ""}
    </div>
    ${canBill && o.balance > 0.01 && !["paid","cancelled","pending_confirmation","rejected","no_show"].includes(o.status) ? `
    <div class="card bill-panel" style="margin-top:1rem"><h2>Take payment</h2>
      <div class="bill-step"><div class="bill-step-head"><span class="bill-num">6</span><b>How is customer paying?</b></div>
      <div class="pay-methods">
        <button type="button" class="pay-method" data-m="cash" onclick="setPayMethod('cash',${o.balance})">💵<span>Cash</span></button>
        <button type="button" class="pay-method" data-m="upi" onclick="setPayMethod('upi',${o.balance})">📱<span>UPI QR</span></button>
        <button type="button" class="pay-method" data-m="card" onclick="setPayMethod('card',${o.balance})">💳<span>Card</span></button>
      </div>
      <input type="hidden" id="pay-method" value="cash">
      <div id="upi-actions" style="display:none">
        <div class="row">
          <button class="btn" onclick="sendToDisplay(${o.id})">Send QR to customer display</button>
          <button class="btn secondary" onclick="showQrModal(${o.id})">Show QR here</button>
        </div>
        <p class="small muted">Customer scans, exact amount shows on their phone. After money reaches your UPI, tap the green button below.</p>
      </div>
      <label>Amount to collect (₹)</label>
      <input id="pay-amount" type="number" step="0.01" value="${o.balance}" oninput="calcChange(${o.balance})">
      <div id="cash-box">
        <label>Cash received from customer (₹)</label>
        <input id="cash-received" type="number" step="0.01" placeholder="e.g. 500" oninput="calcChange(${o.balance})">
        <div class="bill-change" id="change-box">Change to return: <b>—</b></div>
      </div>
      <button class="btn ok block bill-pay-btn" onclick="recordPayment(${o.id})">✓ Payment received — ${inr(o.balance)}</button>
      <div id="bill-msg"></div>
      </div>
      <details class="bill-more"><summary>Discount / Print bill</summary>
        <div class="row" style="margin-top:.7rem">
          <div style="flex:1;min-width:150px"><label>Discount %</label>
            <input id="bill-discount" type="number" min="0" max="100" value="${o.discount_percent}"></div>
          <button class="btn secondary" style="margin-top:1.2rem" onclick="applyDiscount(${o.id})">Apply discount</button>
          <button class="btn ghost" style="margin-top:1.2rem" onclick="printBill(${o.id})">Print bill</button>
        </div>
      </details>
    </div>` : ""}
    <div id="print-area"></div>`;
    if (canBill && o.balance > 0) setPayMethod("cash", o.balance);
  } catch (e) { el.innerHTML = errBox(e); }
}
async function confirmOrder(oid) {
  try { await POST(`/api/orders/${oid}/confirm`, {});
    toast("Confirmed — sent to kitchen ✓"); orderDetail(oid);
  } catch (e) { toast(e.message); }
}
async function rejectOrder(oid) {
  try { await POST(`/api/orders/${oid}/reject`, {});
    toast("Order rejected"); appShell("orders");
  } catch (e) { toast(e.message); }
}
async function noShowOrder(oid) {
  try {
    const d = await POST(`/api/orders/${oid}/no-show`, {});
    toast(d.blocked ? `No-show marked. This number is now blocked from online ordering (${d.no_shows} no-shows)`
                    : "Marked as no-show");
    appShell("orders");
  } catch (e) { toast(e.message); }
}
async function setOrderStatus(oid, status) {
  try { await POST(`/api/orders/${oid}/status`, {status}); toast("Updated ✓"); orderDetail(oid); }
  catch (e) { toast(e.message); }
}
async function addItemsModal(oid) {
  cartDraftKey = "sv_cart_addon"; cart = {}; menuCache = await GET("/api/menu");
  modal(`<h2>Add items</h2><p class="muted small">Add-on items go to kitchen as a new ticket.
    Bill stays one consolidated bill.</p>
    <div style="max-height:46dvh;overflow:auto">${menuPickerHTML()}</div>
    <div class="spread" style="margin-top:1rem"><b id="cart-total">Cart is empty</b>
    <button class="btn" onclick="submitAddItems(${oid})">Send add-on to kitchen</button></div>
    <button class="btn ghost" style="margin-top:.6rem" onclick="closeModal()">Cancel</button>`);
}
async function submitAddItems(oid) {
  const items = cartItems();
  if (!items.length) return toast("Add at least one item");
  try {
    await POST(`/api/orders/${oid}/items`, items);
    clearCartDraft(); cart = {};
    saveCustomer(orderKey(code), {code: d.code, phone, token: d.token});
    closeModal(); toast("Add-on sent to kitchen ✓"); orderDetail(oid);
  } catch (e) { toast(e.message); }
}
async function assignModal(oid) {
  const waiters = await GET("/api/waiters");
  modal(`<h2>Assign waiter</h2>
    ${waiters.length ? waiters.map(w => `<button class="btn secondary block" style="margin-bottom:.6rem"
      onclick="doAssign(${oid},${w.id})">${esc(w.name)} (${esc(w.shift)} shift)</button>`).join("")
    : `<div class="empty">No waiters yet. Add staff first.</div>`}
    <button class="btn ghost" onclick="closeModal()">Cancel</button>`);
}
async function doAssign(oid, wid) {
  try { await POST(`/api/orders/${oid}/assign`, {waiter_id: wid});
    closeModal(); toast("Waiter assigned ✓"); orderDetail(oid);
  } catch (e) { toast(e.message); }
}
async function applyDiscount(oid) {
  try {
    await POST(`/api/orders/${oid}/discount`, {discount_percent: Number($("#bill-discount").value || 0)});
    toast("Discount applied ✓"); orderDetail(oid);
  } catch (e) { toast(e.message); }
}
async function sendToDisplay(oid) {
  try {
    const d = await POST(`/api/orders/${oid}/display`, {});
    $("#bill-msg").innerHTML = `<div class="ok-box">QR for ${inr(d.amount)} is now on the customer display
      (<a href="/display/${S.code}" target="_blank">/display/${S.code}</a>). It clears after payment.</div>`;
  } catch (e) { $("#bill-msg").innerHTML = errBox(e); }
}
async function showQrModal(oid) {
  try {
    const d = await POST(`/api/orders/${oid}/display`, {});
    modal(`<div class="center"><h2>Scan & Pay</h2>
      <div class="display-amount">${inr(d.amount)}</div>
      ${d.discount ? `<p style="color:var(--ok);font-weight:700;font-size:1.15rem">🎉 You saved ${inr(d.discount)} (${d.discount_percent}% discount)</p>
      <p class="small muted">Subtotal ${inr(d.subtotal)} · GST ${inr(d.gst)} · Total payable ${inr(d.total)}</p>` : ""}
      <img class="display-qr" src="/api/qr?data=${encodeURIComponent(d.qr_payload)}" alt="UPI QR">
      <p class="muted">Paying to <b>${esc(d.payee_name || S.restaurant.name)}</b> · ${esc(d.upi_id || "")}<br>Amount is prefilled in customer's UPI app</p>
      <button class="btn" onclick="closeModal()">Done</button></div>`);
  } catch (e) { toast(e.message); }
}
function setPayMethod(m, balance) {
  const f = $("#pay-method"); if (f) f.value = m;
  document.querySelectorAll(".pay-method").forEach(b => b.classList.toggle("sel", b.dataset.m === m));
  const upi = $("#upi-actions"); if (upi) upi.style.display = m === "upi" ? "" : "none";
  const cash = $("#cash-box"); if (cash) cash.style.display = m === "cash" ? "" : "none";
  calcChange(balance);
}
function calcChange(balance) {
  const box = $("#change-box"); if (!box) return;
  const recv = Number(($("#cash-received") || {}).value || 0);
  const amt = Number(($("#pay-amount") || {}).value || balance);
  if (!recv) { box.innerHTML = "Change to return: <b>—</b>"; return; }
  const ch = recv - amt;
  box.innerHTML = ch >= 0 ? `Change to return: <b>${inr(ch)}</b>`
    : `<span style="color:var(--bad)">Still short by <b>${inr(-ch)}</b></span>`;
}
async function recordPayment(oid) {
  try {
    const d = await POST(`/api/orders/${oid}/pay`,
      {amount: Number($("#pay-amount").value), method: $("#pay-method").value});
    toast(d.balance <= 0.01 ? "Paid in full ✓ Table freed" : `Payment recorded. Balance ${inr(d.balance)}`);
    orderDetail(oid);
  } catch (e) { toast(e.message); }
}
async function printBill(oid) {
  const o = await GET(`/api/orders/${oid}`);
  let qr = "";
  try {
    const d = await POST(`/api/orders/${oid}/display`, {});
    qr = `<div class="center"><img src="/api/qr?data=${encodeURIComponent(d.qr_payload)}" width="180">
      <div class="small">Scan & pay ${inr(d.amount)} to ${esc(d.payee_name || "")} · ${esc(d.upi_id || "")}</div></div>`;
  } catch { qr = `<div class="center small">UPI not set — pay at counter</div>`; }
  $("#print-area").innerHTML = `<div class="bill">
    <div class="center"><b style="font-size:1.2rem">${esc(S.restaurant.name)}</b>
    <div class="small muted">${esc(S.restaurant.location || "")}</div>
    <div class="small">${esc(o.code)} · Token ${o.token} · ${esc(fmtIST(o.created, true))}</div></div><hr>
    ${o.items.map(i => `<div class="line"><span>${i.qty}× ${esc(i.name)}</span><span>${inr(i.price * i.qty)}</span></div>`).join("")}<hr>
    <div class="line"><span>Subtotal</span><span>${inr(o.subtotal)}</span></div>
    <div class="line"><span>GST (${o.gst_percent}%)</span><span>${inr(o.gst)}</span></div>
    ${o.discount ? `<div class="line" style="border:2px dashed #2ea043;border-radius:8px;padding:.45rem .6rem;margin:.4rem 0">
      <b>🎉 You saved ${inr(o.discount)} (${o.discount_percent}% discount)</b><b>−${inr(o.discount)}</b></div>` : ""}
    <div class="line"><b>Total payable</b><b>${inr(o.total)}</b></div>
    <div class="line"><span>Paid</span><span>${inr(o.paid)}</span></div>
    <div class="line"><b>Balance</b><b>${inr(o.balance)}</b></div>
    ${qr}<p class="center small muted">Thank you! Visit again </p></div>`;
  setTimeout(() => window.print(), 350);
}

/* ---- kitchen ---- */
async function scrKitchen(el) {
  const tickets = await GET("/api/kitchen");
  el.innerHTML = `<div class="spread"><h1>Kitchen</h1>
    <button class="btn ghost small" onclick="appShell('kitchen')">${icon("refresh")} Refresh</button></div>
    ${tickets.length ? `<div class="grid c3">${tickets.map(t => `
      <div class="card ticket ${t.status}">
        <div class="spread"><span class="token">Token ${t.token}</span>${statusBadge(t.status)}</div>
        <div class="small muted">${esc(t.order_code)} · ${esc(typeLabel(t))}${t.table_name ? " · Table " + esc(t.table_name) : ""}
          · ${esc(fmtIST(t.created))}</div>
        <ul>${t.items.map(i => `<li><span class="q">${i.qty}×</span><span>${esc(i.name)}
          ${i.note ? ` <span class="muted">(${esc(i.note)})</span>` : ""}</span></li>`).join("")}</ul>
        <div class="row">
          ${t.status === "pending" ? `<button class="btn small" onclick="ticketStatus(${t.id},'preparing')">▶ Start</button>` : ""}
          ${t.status === "preparing" ? `<button class="btn small ok" onclick="ticketStatus(${t.id},'ready')">✓ Ready</button>` : ""}
          ${t.status === "ready" ? `<button class="btn small secondary" onclick="ticketStatus(${t.id},'done')">Served / Done</button>` : ""}
        </div></div>`).join("")}</div>`
    : `<div class="empty"><span class="big">${icon("kitchen")}</span>No kitchen tickets. All caught up!</div>`}`;
  clearInterval(pollTimer);
  let kitchenBusy = false;
  pollTimer = setInterval(async () => {
    if (currentScreen !== "kitchen" || kitchenBusy || document.hidden) return;
    kitchenBusy = true;
    try { await scrKitchen(el); } catch {} finally { kitchenBusy = false; }
  }, 15000);
}
async function ticketStatus(tid, status) {
  try { await POST(`/api/kitchen/${tid}/status`, {status});
    toast(status === "ready" ? "Ready — waiter notified ✓" : "Updated ✓"); appShell("kitchen");
  } catch (e) { toast(e.message); }
}

/* ---- tables ---- */
let tableEditCache = [];
async function scrTables(el) {
  const tables = await GET_FRESH("/api/tables");
  tableEditCache = tables;
  const canEdit = ["Admin", "Manager"].includes(S.staff.role);
  const active = tables.filter(t => t.active !== 0);
  const removed = tables.filter(t => t.active === 0);
  el.innerHTML = `<div class="spread"><h1>Tables</h1>
    ${canEdit ? `<button class="btn small" onclick="tableModal()">＋ Add table</button>` : ""}</div>
    ${canEdit ? `<p class="small muted">Tap a table to open its order. Use Edit / Remove to change the arrangement.</p>` : ""}
    <div class="grid c2">
    ${active.map(t => `<div class="card table-tile ${t.status}"
      onclick="${t.order ? `orderDetail(${t.order.id})` : `appShell('neworder')`}">
      <div class="tshape">${esc(t.name)}</div>
      <div class="tname">Table ${esc(t.name)}</div>
      <div class="small muted">${t.seats} seats</div>
      ${statusBadge(t.status)}
      ${t.order ? `<div class="small" style="margin-top:.4rem">${esc(t.order.code)} · ${esc(t.order.status)}</div>` : ""}
      ${canEdit ? `<div class="table-actions">
        <button class="table-action" onclick="event.stopPropagation();tableModalById(${t.id})">Edit</button>
        <button class="table-action danger" onclick="event.stopPropagation();removeTable(${t.id})">Remove</button>
      </div>` : ""}
    </div>`).join("")}</div>
    ${canEdit && removed.length ? `<div class="card"><h2>Removed tables</h2>
      ${removed.map(t => `<div class="menu-item"><span>Table <b>${esc(t.name)}</b>
        <span class="small muted">· ${t.seats} seats</span></span>
        <button class="btn ghost small" onclick="restoreTable(${t.id})">Restore</button></div>`).join("")}
    </div>` : ""}`;
}
function tableModalById(id) { tableModal(tableEditCache.find(x => x.id === id) || null); }
function tableModal(t = null) {
  modal(`<h2>${t ? "Edit" : "Add"} table</h2><div id="tb-err"></div>
    <label>Table name / number</label><input id="tb-name" value="${t ? esc(t.name) : ""}" placeholder="T13, Family-1…">
    <label>Capacity (seats)</label><input id="tb-seats" type="number" min="1" max="50" value="${t ? t.seats : 4}">
    <div class="row"><button class="btn" onclick="saveTable(${t ? t.id : "null"})">Save table</button>
    <button class="btn ghost" onclick="closeModal()">Cancel</button></div>`);
}
async function saveTable(id) {
  const body = {name: $("#tb-name").value, seats: Number($("#tb-seats").value)};
  if (!body.name.trim() || !(body.seats >= 1 && body.seats <= 50)) {
    $("#tb-err").innerHTML = errBox(new Error("Enter table name and capacity 1-50")); return;
  }
  try {
    if (id) await PUT(`/api/tables/${id}`, body); else await POST("/api/tables", body);
    closeModal(); toast("Table saved ✓"); appShell("tables");
  } catch (e) { $("#tb-err").innerHTML = errBox(e); }
}
async function removeTable(id) {
  const t = tableEditCache.find(x => x.id === id);
  if (!confirm(`Remove Table ${t ? t.name : ""}? You can restore it later.`)) return;
  try { await DEL(`/api/tables/${id}`); toast("Table removed"); appShell("tables"); }
  catch (e) { toast(e.message); }
}
async function restoreTable(id) {
  try { await POST(`/api/tables/${id}/restore`, {}); toast("Table restored ✓"); appShell("tables"); }
  catch (e) { toast(e.message); }
}

/* ---- menu management ---- */
async function scrMenu(el) {
  const menu = await GET("/api/menu");
  const canEdit = ["Admin", "Manager"].includes(S.staff.role);
  menuEditCache = menu;
  const cats = [...new Set(menu.map(m => m.category))];
  el.innerHTML = `<div class="spread"><h1>Menu</h1>
    ${canEdit ? `<button class="btn small" onclick="menuItemModal()">＋ Add food item</button>` : ""}</div>
    ${canEdit ? `<p class="small muted">Edit price/name, switch availability, or delete any item below.</p>` : ""}
    ${cats.map(cat => `<div class="card"><h2>${esc(cat)}</h2>
      ${menu.filter(m => m.category === cat).map(m => `
      <div class="menu-item"><div>
        <span class="veg-dot ${m.veg ? "" : "nonveg"}"></span><b>${esc(m.name)}</b>
        <div class="small muted">${m.price !== undefined ? inr(m.price) + " · " : ""}Stock ${m.stock}
          ${m.available ? "" : ' · <span class="badge bad">Unavailable</span>'}</div></div>
        ${canEdit ? `<div class="row">
          <button class="btn ghost small" onclick="toggleMenuAvail(${m.id},${m.available ? 0 : 1})">${m.available ? "Make unavailable" : "Make available"}</button>
          <button class="btn ghost small" onclick="menuItemModalById(${m.id})">Edit</button>
          <button class="btn ghost small" onclick="deleteMenuItem(${m.id})">Delete</button>
        </div>` : ""}
      </div>`).join("")}</div>`).join("")}`;
}
let menuEditCache = [];
function menuItemModalById(id) { menuItemModal(menuEditCache.find(x => x.id === id) || null); }
function menuItemModal(m = null) {
  modal(`<h2>${m ? "Edit" : "Add"} menu item</h2><div id="mi-err"></div>
    <label>Name</label><input id="mi-name" value="${m ? esc(m.name) : ""}">
    <label>Category</label><input id="mi-cat" value="${m ? esc(m.category) : ""}" placeholder="Biryani, Starters…">
    <label>Price (₹)</label><input id="mi-price" type="number" step="0.01" value="${m ? m.price : ""}">
    <label>Stock</label><input id="mi-stock" type="number" value="${m ? m.stock : 50}">
    <div class="row">
      <label style="flex:1">Type<select id="mi-veg">
        <option value="1" ${m && m.veg ? "selected" : ""}>Veg</option>
        <option value="0" ${m && !m.veg ? "selected" : ""}>Non-veg</option></select></label>
      <label style="flex:1">Available<select id="mi-avail">
        <option value="1" ${!m || m.available ? "selected" : ""}>Yes</option>
        <option value="0" ${m && !m.available ? "selected" : ""}>No</option></select></label>
    </div>
    <div class="row"><button class="btn" onclick="saveMenuItem(${m ? m.id : "null"})">Save</button>
    <button class="btn ghost" onclick="closeModal()">Cancel</button></div>`);
}
async function saveMenuItem(id) {
  const body = {name: $("#mi-name").value, category: $("#mi-cat").value,
    price: Number($("#mi-price").value), stock: Number($("#mi-stock").value),
    veg: Number($("#mi-veg").value), available: Number($("#mi-avail").value)};
  if (!body.name.trim() || !(body.price >= 0)) { $("#mi-err").innerHTML = errBox(new Error("Enter name and price")); return; }
  try {
    if (id) await PUT(`/api/menu/${id}`, body); else await POST("/api/menu", body);
    closeModal(); toast("Menu saved ✓"); appShell("menu");
  } catch (e) { $("#mi-err").innerHTML = errBox(e); }
}
async function toggleMenuAvail(id, available) {
  try { await POST(`/api/menu/${id}/availability`, {available});
    toast(available ? "Item available ✓" : "Item unavailable"); appShell("menu"); }
  catch (e) { toast(e.message); }
}
async function deleteMenuItem(id) {
  if (!confirm("Delete this menu item?")) return;
  try { await DEL(`/api/menu/${id}`); toast("Deleted"); appShell("menu"); }
  catch (e) { toast(e.message); }
}

/* ---- reservations (staff) ---- */
async function scrReservations(el) {
  const list = await GET("/api/reservations");
  el.innerHTML = `<h1>Table Bookings</h1>
    <p class="muted">Customers book at <a href="/book/${S.code}" target="_blank">/book/${S.code}</a></p>
    ${list.length ? list.map(r => `<div class="card">
      <div class="spread"><b>${esc(r.name)}</b>${statusBadge(r.status)}</div>
      <div class="small muted">${esc(r.code)} · ${esc(r.rdate)} ${esc(r.rtime)} · ${r.guests} guests
        · Table ${esc(r.table_name || "-")} · ${esc(r.phone)}</div>
      ${r.status === "booked" ? `<div class="row" style="margin-top:.6rem">
        <button class="btn small ok" onclick="resStatus(${r.id},'seated')">Seated</button>
        <button class="btn small ghost" onclick="resStatus(${r.id},'no-show')">No-show</button>
        <button class="btn small danger" onclick="resStatus(${r.id},'cancelled')">Cancel</button></div>` : ""}
    </div>`).join("")
    : `<div class="empty"><span class="big">${icon("calendar")}</span>No bookings yet</div>`}`;
}
async function resStatus(id, status) {
  try { await POST(`/api/reservations/${id}/status`, {status}); toast("Updated ✓"); appShell("reservations"); }
  catch (e) { toast(e.message); }
}

/* ---- staff ---- */
async function scrStaff(el) {
  const list = await GET("/api/staff");
  staffEditCache = list;
  const isAdmin = S.staff.role === "Admin";
  el.innerHTML = `<div class="spread"><h1>Staff</h1>
    ${isAdmin ? `<button class="btn small" onclick="staffModal()">Add staff</button>` : ""}</div>
    <p class="muted" style="margin:-.4rem 0 1.1rem">${list.filter(s => s.active).length} active members, grouped by role.</p>
    ${staffByRole(list).map(([role, members]) => `
    <section class="staff-group">
      <div class="staff-group-head"><span>${esc(role)}</span><span class="staff-count">${members.length}</span></div>
      <div class="card staff-card">
      ${members.map(s => `<div class="staff-row staff-row-static ${s.active ? "" : "is-inactive"}">
        <span class="avatar staff-avatar">${initials(s.name)}</span>
        <span class="staff-row-main"><b>${esc(s.name)}</b>
          <span class="small muted">${esc(s.role)} · ${esc(s.shift)} shift</span></span>
        <span class="badge ${s.active ? "ok" : "bad"}">${s.active ? "Active" : "Inactive"}</span>
        ${isAdmin && s.active ? `<span class="staff-actions">
          <button class="btn ghost small" onclick="staffModalById(${s.id})">Edit / Reset PIN</button>
          <button class="btn ghost small" onclick="removeStaff(${s.id})">Remove</button></span>` : ""}
      </div>`).join("")}
      </div>
    </section>`).join("")}`;
}
let staffEditCache = [];
function staffModalById(id) { staffModal(staffEditCache.find(x => x.id === id) || null); }
function staffModal(s = null) {
  modal(`<h2>${s ? "Edit staff" : "Add staff"}</h2><div id="st-err"></div>
    <label>Name</label><input id="st-name" value="${s ? esc(s.name) : ""}">
    <label>Role</label><select id="st-role">
      ${["Admin","Manager","Cashier","Waiter","Kitchen"].map(r =>
        `<option ${s && s.role === r ? "selected" : ""}>${r}</option>`).join("")}</select>
    <label>Shift</label><select id="st-shift">
      ${["Morning","Evening","Flexible"].map(r =>
        `<option ${s && s.shift === r ? "selected" : ""}>${r}</option>`).join("")}</select>
    <label>${s ? "New PIN (leave blank to keep)" : "Temporary PIN (4 digits)"}</label>
    <input id="st-pin" inputmode="numeric" maxlength="4" placeholder="${s ? "••••" : "1234"}">
    <div class="row"><button class="btn" onclick="saveStaff(${s ? s.id : "null"})">Save</button>
    <button class="btn ghost" onclick="closeModal()">Cancel</button></div>`);
}
async function saveStaff(id) {
  const pin = $("#st-pin").value.trim();
  const body = {name: $("#st-name").value, role: $("#st-role").value,
    shift: $("#st-shift").value, pin: id ? pin : (pin || "1234")};
  if (!body.name.trim()) { $("#st-err").innerHTML = errBox(new Error("Enter name")); return; }
  try {
    if (id) await PUT(`/api/staff/${id}`, body); else await POST("/api/staff", body);
    closeModal(); toast("Staff saved ✓"); appShell("staff");
  } catch (e) { $("#st-err").innerHTML = errBox(e); }
}
async function removeStaff(id) {
  if (!confirm("Remove this staff member? They will not be able to sign in.")) return;
  try { await DEL(`/api/staff/${id}`); toast("Removed"); appShell("staff"); }
  catch (e) { toast(e.message); }
}

/* ---- attendance ---- */
async function scrAttendance(el) {
  const list = await GET("/api/attendance");
  el.innerHTML = `<h1>Attendance</h1>
    <div class="card"><div class="row">
      <button class="btn ok" onclick="attend('in')">▶ Check in</button>
      <button class="btn secondary" onclick="attend('out')">Check out</button>
    </div></div>
    ${list.length ? `<div class="card"><table><tr><th>Name</th><th>Date</th><th>In</th><th>Out</th></tr>
      ${list.map(a => `<tr><td>${esc(a.name)} <span class="small muted">${esc(a.role)}</span></td>
        <td>${esc(a.adate)}</td><td>${a.checkin ? esc(fmtIST(a.checkin)) : "-"}</td>
        <td>${a.checkout ? esc(fmtIST(a.checkout)) : "-"}</td></tr>`).join("")}
      </table></div>`
    : `<div class="empty"><span class="big">${icon("clock")}</span>No attendance yet</div>`}`;
}
async function attend(action) {
  try { await POST(`/api/attendance/${action}`, {});
    toast(action === "in" ? "Checked in ✓" : "Checked out ✓"); appShell("attendance");
  } catch (e) { toast(e.message); }
}

/* ---- reports ---- */
async function scrReports(el) {
  const day = new URLSearchParams(location.search).get("day") || new Date().toISOString().slice(0, 10);
  const r = await GET(`/api/reports?day=${day}`);
  el.innerHTML = `<h1>Day-end Report</h1>
    <div class="card"><label>Date</label>
      <input type="date" value="${day}" onchange="history.replaceState({},'','?day='+this.value);appShell('reports')"></div>
    <div class="grid c2">
      <div class="card stat"><div class="muted small">Collected</div><div class="num">${inr(r.collected)}</div></div>
      <div class="card stat"><div class="muted small">Sales (paid orders)</div><div class="num">${inr(r.sales_total)}</div>
        <div class="small muted">${r.paid_orders} of ${r.orders_count} orders paid</div></div>
      <div class="card stat"><div class="muted small">GST collected</div><div class="num">${inr(r.gst_total)}</div></div>
      <div class="card stat"><div class="muted small">Orders by type</div>
        ${r.by_type.map(t => `<div>${esc(typeLabel(t))}: <b>${t.n}</b></div>`).join("") || '<div class="muted">None</div>'}</div>
    </div>
    <div class="card"><h2>Payments by method</h2>
      ${r.payments_by_method.length ? `<table><tr><th>Method</th><th>Count</th><th>Amount</th></tr>
        ${r.payments_by_method.map(p => `<tr><td>${esc(p.method.toUpperCase())}</td><td>${p.n}</td><td>${inr(p.total)}</td></tr>`).join("")}
        </table>` : `<div class="empty">No payments on this day</div>`}
    </div>`;
}

/* ---- payment history (Admin + Cashier only) ---- */
let payFilter = null; // {preset, from, to, method, q}
function payPresetRange(preset) {
  const d = new Date(), iso = x => x.toISOString().slice(0, 10);
  const todayS = iso(d);
  if (preset === "yesterday") { const y = new Date(d); y.setDate(y.getDate() - 1); return [iso(y), iso(y)]; }
  if (preset === "week") { const w = new Date(d); w.setDate(w.getDate() - 6); return [iso(w), todayS]; }
  if (preset === "month") { const w = new Date(d); w.setDate(w.getDate() - 29); return [iso(w), todayS]; }
  if (preset === "days60") { const w = new Date(d); w.setDate(w.getDate() - 59); return [iso(w), todayS]; }
  return [todayS, todayS];
}
async function scrPayments(el) {
  if (!payFilter) { const [f, t] = payPresetRange("days60");
    payFilter = {preset: "days60", from: f, to: t, method: "", q: ""}; }
  const f = payFilter;
  const qs = new URLSearchParams({date_from: f.from, date_to: f.to,
    ...(f.method ? {method: f.method} : {}), ...(f.q ? {q: f.q} : {})});
  const d = await GET(`/api/payments?${qs}`);
  const s = d.summary;
  const presetBtn = (key, label) =>
    `<button class="btn small ${f.preset === key ? "" : "secondary"}"
       onclick="paySetPreset('${key}')">${label}</button>`;
  el.innerHTML = `<h1>Payment History</h1>
    <div class="card">
      <div class="row">${presetBtn("today", "Today")}${presetBtn("yesterday", "Yesterday")}
        ${presetBtn("week", "Last 7 days")}${presetBtn("month", "Last 30 days")}${presetBtn("days60", "Last 60 days")}${presetBtn("custom", "Custom dates")}</div>
      ${f.preset === "custom" ? `<div class="row" style="margin-top:.7rem">
        <div style="flex:1;min-width:140px"><label>From</label>
          <input type="date" id="pay-from" value="${f.from}"></div>
        <div style="flex:1;min-width:140px"><label>To</label>
          <input type="date" id="pay-to" value="${f.to}"></div>
        <button class="btn secondary" style="margin-top:1.2rem" onclick="payApplyCustom()">Apply</button>
      </div>` : ""}
      <div class="row" style="margin-top:.7rem">
        <div style="flex:1;min-width:160px"><label>Search order / customer / phone / token</label>
          <input id="pay-q" value="${esc(f.q)}" placeholder="e.g. ORD- or name"
            onkeydown="if(event.key==='Enter')payApplySearch()"></div>
        <div style="flex:1;min-width:140px"><label>Method</label>
          <select id="pay-method" onchange="payApplySearch()">
            <option value="" ${!f.method ? "selected" : ""}>All methods</option>
            ${["cash", "upi", "card", "other"].map(m =>
              `<option value="${m}" ${f.method === m ? "selected" : ""}>${m.toUpperCase()}</option>`).join("")}
          </select></div>
        <button class="btn secondary" style="margin-top:1.2rem" onclick="payApplySearch()">Search</button>
        <button class="btn" style="margin-top:1.2rem" onclick="payExportCsv()">Export CSV</button>
      </div>
      <p class="small muted" style="margin:.6rem 0 0">Showing ${esc(d.from)} to ${esc(d.to)} ·
        tap a payment to see the full order & bill. Payment history is stored for 60 days and kept permanently — never auto-deleted. Older payments: use Custom dates. Customer numbers are masked for privacy.</p>
    </div>
    <div class="grid c2">
      <div class="card stat"><div class="muted small">Total collected</div>
        <div class="num">${inr(s.total)}</div><div class="small muted">${s.count} payment${s.count === 1 ? "" : "s"}</div></div>
      <div class="card stat"><div class="muted small">Cash</div><div class="num">${inr(s.cash)}</div></div>
      <div class="card stat"><div class="muted small">UPI</div><div class="num">${inr(s.upi)}</div></div>
      <div class="card stat"><div class="muted small">Card</div><div class="num">${inr(s.card)}</div>
        ${s.other ? `<div class="small muted">Other: ${inr(s.other)}</div>` : ""}</div>
    </div>
    ${d.payments.length ? `<div class="card" style="overflow-x:auto"><table>
      <tr><th>Date & time</th><th>Order</th><th>Customer</th><th>Amount</th><th>Method</th>
          <th>Received by</th><th>Bill / Balance</th><th>Status</th></tr>
      ${d.payments.map(p => `<tr style="cursor:pointer" onclick="orderDetail(${p.order_id})"
          title="Tap to see full order & bill">
        <td>${esc(fmtISTDate(p.created))}<br><span class="small muted">${esc(fmtIST(p.created))}</span></td>
        <td><b>${esc(p.order_code)}</b><br><span class="small muted">Token ${p.token} ·
          ${esc(p.type_label)}${p.table_name ? " · Table " + esc(p.table_name) : ""}</span></td>
        <td>${esc(p.customer_name || "—")}${p.phone ? `<br><span class="small muted">${esc(p.phone)}</span>` : ""}</td>
        <td><b>${inr(p.amount)}</b></td>
        <td>${esc(p.method.toUpperCase())}</td>
        <td>${esc(p.by_staff || "—")}</td>
        <td>${inr(p.bill_total)}<br><span class="small muted">balance after: ${inr(p.balance_after)}</span></td>
        <td><span class="badge ${p.status === "paid in full" ? "ok" : p.status === "partial" ? "warn" : "bad"}">${esc(p.status)}</span></td>
      </tr>`).join("")}
      </table>
      ${d.truncated ? `<p class="small muted">Showing latest 500 payments — narrow the dates or export CSV for the full list.</p>` : ""}
    </div>`
    : `<div class="empty"><span class="big">${icon("card")}</span>No payments in this period</div>`}`;
}
function paySetPreset(preset) {
  if (preset !== "custom") { const [f, t] = payPresetRange(preset);
    payFilter.from = f; payFilter.to = t; }
  payFilter.preset = preset; appShell("payments");
}
function payApplyCustom() {
  payFilter.from = $("#pay-from").value; payFilter.to = $("#pay-to").value;
  appShell("payments");
}
function payApplySearch() {
  payFilter.q = $("#pay-q").value.trim(); payFilter.method = $("#pay-method").value;
  appShell("payments");
}
async function payExportCsv() {
  const f = payFilter;
  const qs = new URLSearchParams({date_from: f.from, date_to: f.to,
    ...(f.method ? {method: f.method} : {}), ...(f.q ? {q: f.q} : {})});
  try {
    const r = await fetch(`/api/payments/export.csv?${qs}`,
      {headers: {Authorization: "Bearer " + S.token}});
    if (!r.ok) throw new Error("Export failed. Try again.");
    const a = document.createElement("a");
    a.href = URL.createObjectURL(await r.blob());
    a.download = `payment-history-${f.from}-to-${f.to}.csv`;
    a.click(); URL.revokeObjectURL(a.href);
    toast("CSV downloaded ✓");
  } catch (e) { toast(e.message); }
}

/* ---- settings ---- */
async function scrSettings(el) {
  const s = await GET("/api/settings");
  const audit = await GET("/api/audit").catch(() => []);
  const flagged = await GET("/api/customers/flagged").catch(() => []);
  el.innerHTML = `<h1>Settings</h1>
    <div class="card"><h2>Restaurant</h2><div id="set-err"></div>
      <label>Name</label><input id="set-name" value="${esc(s.name)}">
      <label>Location / address (shown to customers)</label>
      <input id="set-location" value="${esc(s.location)}" placeholder="Street, area, city">
      <label>Phone</label><input id="set-phone" inputmode="tel" maxlength="15" value="${esc(s.phone)}" placeholder="10-digit mobile">
      <label>Your UPI ID (scan & pay money goes directly to YOUR bank account)</label>
      <input id="set-upi" value="${esc(s.upi_id)}" placeholder="yourname@okhdfcbank">
      ${s.upi_id ? `<p class="small muted">✓ Customers pay to <b>${esc(s.name)}</b> · ${esc(s.upi_id)}. The app never holds your money.</p>`
                 : `<div class="error-box">UPI not set — QR payment will not work until you add your UPI ID here.</div>`}
      <label>GST %</label><input id="set-gst" type="number" step="0.01" value="${s.gst_percent}">
      <div class="spread"><div><b>Online orders ON/OFF</b>
        <div class="small muted">ON = customers can order online. OFF = stop accepting online orders.</div></div>
        <label class="switch"><input type="checkbox" id="set-online" ${s.online_on ? "checked" : ""}>
        <span class="track"></span></label></div>
      <label>Customer access time (online orders + table bookings, IST)</label>
      <div class="row">
        <div style="flex:1"><label>Open from</label>
          <input id="set-access-open" type="time" value="${esc(s.access_open || "10:15")}"></div>
        <div style="flex:1"><label>Close at</label>
          <input id="set-access-close" type="time" value="${esc(s.access_close || "22:00")}"></div>
      </div>
      <p class="small muted">Outside this time customer pages show closed with these timings.
      Same open & close time = open 24 hours. You can update this anytime.</p>
      <div class="spread"><div><b>Monthly auto-cleanup</b>
        <div class="small muted">ON = every month, finished orders, bookings and
        notifications older than 17 days are deleted automatically to keep the app
        light. <b>Payments and payment history are never deleted</b> — they stay
        permanently. Staff, menu, tables and settings are never touched.</div></div>
        <label class="switch"><input type="checkbox" id="set-auto-cleanup" ${s.auto_cleanup === 0 ? "" : "checked"}>
        <span class="track"></span></label></div>
      <button class="btn secondary" onclick="runCleanupNow()">🧹 Run cleanup now</button>
      <span id="cleanup-result" class="small muted"></span><br>
      <button class="btn" style="margin-top:1rem" onclick="saveSettings()">Save settings</button>
    </div>
    ${orderLinkCard()}
    <div class="card"><h2>Full backup &amp; restore</h2>
      <div class="error-box"><b>Important:</b> free hosting has no permanent disk, so an
      update/restart can reset all data (orders, payments, history). Download a full
      backup regularly — daily is best — and keep the file safe on your phone/Drive.
      The file has customer phone numbers, so do not share it publicly.</div>
      <p class="small muted">Backup includes menu, tables, staff (names/roles/shifts only —
      never PINs), orders, payments, bookings, attendance and settings.</p>
      <p class="small muted"><b>View old backup</b> = only see old days (payments / orders /
      bookings by date) — current data is not touched.<br>
      <b>Merge old backup</b> = add missing old records into current data, duplicates
      skipped, nothing deleted. Yesterday + today stay together.<br>
      <b>Restore backup</b> = replace current data with the backup (use after a reset).
      Staff who already exist keep their current PIN; new staff from a backup
      get temporary PIN 1234 and must change it.</p>
      <div id="backup-err"></div>
      <div class="row" style="gap:.6rem;flex-wrap:wrap">
        <button class="btn" onclick="downloadBackup()">⬇ Download full backup</button>
        <label class="btn secondary" style="cursor:pointer">👁 View old backup
          <input type="file" accept=".json,application/json"
                 style="display:none" onchange="viewBackup(this)"></label>
        <label class="btn secondary" style="cursor:pointer">➕ Merge old backup
          <input type="file" accept=".json,application/json"
                 style="display:none" onchange="mergeBackup(this)"></label>
        <label class="btn secondary" style="cursor:pointer">⬆ Restore backup
          <input type="file" id="backup-file" accept=".json,application/json"
                 style="display:none" onchange="restoreBackup(this)"></label>
      </div>
      <div id="backup-view"></div>
    </div>
    <div class="card"><h2>Customer links</h2>
      <p>Online order: <a href="/order/${S.code}" target="_blank">/order/${S.code}</a><br>
      Book a table: <a href="/book/${S.code}" target="_blank">/book/${S.code}</a><br>
      QR display (counter tablet): <a href="/display/${S.code}" target="_blank">/display/${S.code}</a></p>
      <button class="btn secondary" onclick="changePinModal()">Change my PIN</button>
    </div>
    <div class="card"><h2>Flagged customers (no-shows)</h2>
      <p class="small muted">After 2 no-shows a number is blocked from online ordering. Unblock if the customer explains.</p>
      ${flagged.length ? flagged.map(f => `<div class="menu-item">
        <span><b>${esc(f.phone)}</b> <span class="small muted">${f.no_shows} no-show(s)
        ${f.blocked ? '· <span class="badge bad">blocked</span>' : ""}</span></span>
        ${f.blocked ? `<button class="btn secondary small" onclick="unblockCustomer('${esc(f.phone)}')">Unblock</button>` : ""}
      </div>`).join("") : `<div class="empty">No flagged customers</div>`}
    </div>
    <div class="card"><h2>Recent activity</h2>
      ${audit.length ? audit.slice(0, 30).map(a => `<div class="menu-item">
        <span>${esc(a.action)}</span><span class="small muted">${esc(a.actor)} · ${esc(fmtIST(a.created, true))}</span>
        </div>`).join("") : `<div class="empty">No activity yet</div>`}
    </div>`;
}
async function downloadBackup() {
  try {
    const r = await fetch("/api/settings/backup",
      {headers: {Authorization: "Bearer " + S.token}});
    if (!r.ok) throw new Error("Backup download failed. Try again.");
    const a = document.createElement("a");
    a.href = URL.createObjectURL(await r.blob());
    const cd = r.headers.get("Content-Disposition") || "";
    a.download = (cd.match(/filename="([^"]+)"/) || [])[1] || "spice-villa-backup.json";
    a.click(); URL.revokeObjectURL(a.href);
    toast("Full backup downloaded ✓ Keep it safe");
  } catch (e) { toast(e.message); }
}
let _bkView = null;
async function readBackupFile(input) {
  const file = input.files && input.files[0]; input.value = "";
  if (!file) return null;
  if (file.size > 10_000_000) throw new Error("Backup file is too large (max 10 MB).");
  let backup;
  try { backup = JSON.parse(await file.text()); }
  catch { throw new Error("That file is not a valid backup JSON file."); }
  if (!backup || backup.format !== "spice-villa-backup" || !backup.data)
    throw new Error("That file is not a Spice Villa backup. Download one from Settings first.");
  return backup;
}
async function viewBackup(input) {
  try {
    const backup = await readBackupFile(input); if (!backup) return;
    _bkView = await POST("/api/settings/backup/view", {backup});
    renderBackupView("");
    toast("Old backup opened for viewing — current data not changed ✓");
  } catch (e) { $("#backup-err").innerHTML = errBox(e); toast(e.message); }
}
function renderBackupView(date) {
  const v = _bkView; if (!v) return;
  const f = rows => date ? rows.filter(r => r.date === date) : rows;
  const pays = f(v.payments), ords = f(v.orders), bks = f(v.bookings);
  const payTotal = pays.reduce((a, p) => a + p.amount, 0);
  $("#backup-view").innerHTML = `
    <div style="margin-top:1rem;border-top:1px solid var(--line,#e3ddc8);padding-top:1rem">
      <h3>👁 Old backup — view only</h3>
      <p class="small muted">Backup from ${esc(v.exported_at || "unknown date")} ·
      ${v.counts.orders} orders · ${v.counts.payments} payments (₹${v.payment_total}) ·
      ${v.counts.reservations} bookings. Current data is <b>not</b> changed.
      ${v.truncated ? "Showing the latest 1000 of each." : ""}</p>
      <label>See one day</label>
      <select onchange="renderBackupView(this.value)">
        <option value="">All days</option>
        ${v.by_date.map(d => `<option value="${esc(d.date)}" ${d.date === date ? "selected" : ""}>
          ${esc(d.date)} — ${d.orders} orders · ${d.payments} payments (₹${d.payment_total}) · ${d.bookings} bookings</option>`).join("")}
      </select>
      <h4>Payments (${pays.length}) · ₹${payTotal.toFixed(2)}</h4>
      ${pays.length ? pays.slice(0, 100).map(p => `<div class="menu-item">
        <span><b>₹${p.amount}</b> ${esc(p.method)} <span class="small muted">${esc(p.order_code)} · ${esc(p.by_staff)}</span></span>
        <span class="small muted">${esc(p.date)} ${esc(fmtIST(p.created, true))}</span></div>`).join("")
        : `<div class="empty">No payments${date ? " on this day" : ""}</div>`}
      <h4>Orders (${ords.length})</h4>
      ${ords.length ? ords.slice(0, 100).map(o => `<div class="menu-item">
        <span><b>${esc(o.code)}</b> ${esc(o.type)} · ${esc(o.status)}
        <span class="small muted">${esc(o.customer_name)} ${esc(o.phone)} ${esc(o.table)}</span><br>
        <span class="small muted">${esc(o.items)}</span></span>
        <span class="small muted">₹${o.subtotal} · paid ₹${o.paid}<br>${esc(o.date)}</span></div>`).join("")
        : `<div class="empty">No orders${date ? " on this day" : ""}</div>`}
      <h4>Bookings (${bks.length})</h4>
      ${bks.length ? bks.slice(0, 100).map(b => `<div class="menu-item">
        <span><b>${esc(b.code)}</b> ${esc(b.name)} <span class="small muted">${esc(b.phone)} ·
        ${b.guests} guests · ${esc(b.table)} · ${esc(b.status)}</span></span>
        <span class="small muted">${esc(b.rdate)} ${esc(b.rtime)}</span></div>`).join("")
        : `<div class="empty">No bookings${date ? " on this day" : ""}</div>`}
      <button class="btn secondary small" onclick="_bkView=null;document.querySelector('#backup-view').innerHTML=''">Close view</button>
    </div>`;
}
async function mergeBackup(input) {
  try {
    const backup = await readBackupFile(input); if (!backup) return;
    const c = backup.counts || {};
    if (!confirm(`Merge backup from ${backup.exported_at || "unknown date"} into current data?\n\n` +
      `${c.orders ?? "?"} orders · ${c.payments ?? "?"} payments · ${c.reservations ?? "?"} bookings\n\n` +
      `Only missing old records are added. Duplicates are skipped and current data is NOT deleted.`)) return;
    const res = await POST("/api/settings/backup/merge", {confirm: true, backup});
    const a = res.added || {}, sk = res.skipped || {};
    toast(`Merged ✓ +${a.orders} orders, +${a.payments} payments, +${a.reservations} bookings ` +
          `(skipped duplicates: ${sk.orders} orders, ${sk.payments} payments, ${sk.reservations} bookings)`);
    appShell("settings");
  } catch (e) { $("#backup-err").innerHTML = errBox(e); toast(e.message); }
}
async function restoreBackup(input) {
  const file = input.files && input.files[0]; input.value = "";
  if (!file) return;
  try {
    if (file.size > 10_000_000) throw new Error("Backup file is too large (max 10 MB).");
    let backup;
    try { backup = JSON.parse(await file.text()); }
    catch { throw new Error("That file is not a valid backup JSON file."); }
    if (!backup || backup.format !== "spice-villa-backup" || !backup.data)
      throw new Error("That file is not a Spice Villa backup. Download one from Settings first.");
    const c = backup.counts || {};
    const ok = confirm(
      `Restore backup from ${backup.exported_at || "unknown date"}?\n\n` +
      `${c.orders ?? "?"} orders · ${c.payments ?? "?"} payments · ` +
      `${c.reservations ?? "?"} bookings · ${c.menu_items ?? "?"} menu items\n\n` +
      `This REPLACES the current data of this restaurant. ` +
      `Download a fresh backup first if you may need the current data.`);
    if (!ok) return;
    if (!confirm("Are you fully sure? Current data will be replaced by this backup.")) return;
    const res = await POST("/api/settings/backup/restore", {confirm: true, backup});
    if (res.token) { S.token = res.token; localStorage.setItem("sv_session", JSON.stringify(S)); }
    const temp = (res.temporary_pin_staff || []).length
      ? ` New staff use temporary PIN 1234: ${res.temporary_pin_staff.join(", ")}.` : "";
    toast("Backup restored ✓" + temp);
    appShell("settings");
  } catch (e) { $("#backup-err").innerHTML = errBox(e); toast(e.message); }
}
async function unblockCustomer(phone) {
  if (!confirm(`Unblock ${phone} for online ordering?`)) return;
  try { await POST("/api/customers/unblock", {phone}); toast("Unblocked ✓"); appShell("settings"); }
  catch (e) { toast(e.message); }
}
async function runCleanupNow() {
  if (!confirm("Delete finished orders/bookings/notifications older than 17 days? Payments are never deleted.")) return;
  try {
    const r = await POST("/api/settings/cleanup/run", {});
    const d = r.deleted || {};
    $("#cleanup-result").textContent =
      ` Deleted ${d.orders || 0} orders, ${d.bookings || 0} bookings, ${d.notifications || 0} notifications. Payments kept ✓`;
    toast("Cleanup done ✓");
  } catch (e) { $("#set-err").innerHTML = errBox(e); }
}
async function saveSettings() {
  const phone = validPhone($("#set-phone").value, false);
  if (phone === null) return;
  try {
    await PUT("/api/settings", {name: $("#set-name").value, location: $("#set-location").value,
      phone, upi_id: $("#set-upi").value.trim(),
      gst_percent: Number($("#set-gst").value), online_on: $("#set-online").checked ? 1 : 0,
      access_open: $("#set-access-open").value, access_close: $("#set-access-close").value,
      auto_cleanup: $("#set-auto-cleanup").checked ? 1 : 0});
    S.restaurant.name = $("#set-name").value; S.restaurant.location = $("#set-location").value;
    localStorage.setItem("sv_session", JSON.stringify(S));
    toast("Settings saved ✓"); appShell("settings");
  } catch (e) { $("#set-err").innerHTML = errBox(e); }
}

/* ================= public customer pages ================= */
function publicShell(restaurant, inner) {
  return `<div class="main public-page" style="max-width:780px">
    <button class="btn ghost small back-btn" onclick="if(history.length>1)history.back();else location.href='/'">← Back</button>
    <div class="public-hero">
      <div class="logo-badge" style="margin:0 auto">SV</div>
      <h1>${esc(restaurant.name)}</h1>
      <hr class="brand-rule"><p class="tagline">Kitchen · Dining · Takeaway</p>
      <div class="food-art" aria-hidden="true">${icon("flame")}${icon("kitchen","mid")}${icon("flame")}</div>
      <p class="meta">${restaurant.location ? `<span>${esc(restaurant.location)}</span>` : ""}
      ${restaurant.phone ? `<span>${esc(restaurant.phone)}</span>` : ""}</p>
    </div>${inner}
    <p class="center small muted" style="margin-top:1.6rem">${esc(restaurant.name)} — thank you for visiting</p></div>`;
}

/* ---- customer booking/order persistence (survives refresh) ---- */
function saveCustomer(key, val) { try { localStorage.setItem(key, JSON.stringify(val)); } catch {} }
function loadCustomer(key) { try { return JSON.parse(localStorage.getItem(key) || "null"); } catch { return null; } }
function clearCustomer(key) { try { localStorage.removeItem(key); } catch {} }
const bookingKey = code => "sv_booking_" + code;
const orderKey = code => "sv_order_" + code;
let allowAnotherBooking = false;
function savedBookings(code) {
  const v = loadCustomer(bookingKey(code));
  if (!v) return [];
  return Array.isArray(v) ? v : [v];  // older single-booking format
}
function saveBooking(code, entry) {
  const list = savedBookings(code).filter(b => b.code !== entry.code);
  list.push(entry); saveCustomer(bookingKey(code), list);
}
function bookingStatusHTML(code, r) {
  return `<div class="card" style="border:2px solid var(--ok,#4a6b4a)">
    <div class="spread"><b>Your booking</b>${statusBadge(r.status)}</div>
    <div class="small" style="margin-top:.4rem">Table <b>${esc(r.table_name || r.table || "-")}</b> ·
    ${esc(r.rdate)} at ${esc(r.rtime)} · ${r.guests} guests<br>
    Booking code: <b>${esc(r.code)}</b></div>
    <p class="small muted">Saved on your phone — refresh or reopen this page anytime to see your status.</p>
    ${r.status === "booked" ? `<div class="row">
      <button class="btn secondary small" onclick="restoreBooking('${code}')">Refresh status</button>
      <button class="btn small" onclick="bookAnotherTable('${code}')">Book another table</button>
      <button class="btn danger small" onclick="cancelBooking('${code}','${esc(r.code)}')">Cancel booking</button></div>` : ""}
  </div>`;
}
function bookAnotherTable(code) {
  if (!confirm("Book one more table with the same phone number? Your existing booking stays as it is.")) return;
  allowAnotherBooking = true;
  const saved = savedBookings(code)[0];
  const ph = $("#pb-phone"); if (ph && saved) ph.value = saved.phone;
  toast("OK — fill the form below for the extra table");
  const form = $("#pb-name");
  if (form) { form.scrollIntoView({behavior: "smooth", block: "center"}); form.focus(); }
}
async function restoreBooking(code) {
  const list = savedBookings(code);
  const box = $("#pb-saved"); if (!list.length || !box) return;
  const cards = [], keep = [];
  for (const saved of list) {
    try {
      const r = await api(`/api/public/${code}/reservation/${saved.code}?phone=${encodeURIComponent(saved.phone)}`, {}, "");
      if (["cancelled", "no-show"].includes(r.status)) continue;
      keep.push(saved); cards.push(bookingStatusHTML(code, r));
    } catch { keep.push(saved); }  // keep saved; network may be waking up
  }
  if (keep.length) saveCustomer(bookingKey(code), keep); else clearCustomer(bookingKey(code));
  box.innerHTML = cards.join("");
  const last = keep[keep.length - 1];
  const c = $("#pb-code"), ph = $("#pb-lookup-phone");
  if (c && last) c.value = last.code; if (ph && last) ph.value = last.phone;
}
async function restoreOrder(code) {
  const saved = loadCustomer(orderKey(code));
  const box = $("#po-saved"); if (!saved || !box) return;
  try {
    const d = await api(`/api/public/${code}/order/${saved.code}?phone=${encodeURIComponent(saved.phone)}`, {}, "");
    if (["paid", "cancelled", "rejected", "no_show"].includes(d.status)) clearCustomer(orderKey(code));
    box.innerHTML = `<div class="card center" style="border:2px solid var(--ok,#4a6b4a)">
      <b>Your last order</b><div class="token-big">#${d.token}</div>
      <p class="muted">${esc(d.code)} · Total ${inr(d.total)}<br>Status: <b>${esc(String(d.status).replace(/_/g, " "))}</b></p>
      <button class="btn secondary small" onclick="restoreOrder('${code}')">Refresh status</button></div>`;
  } catch { /* keep saved */ }
}
async function publicOrder(code) {
  const el = $("#app"); loading(el);
  try {
    const d = await api(`/api/public/${code}`, {}, "");
    cartDraftKey = "sv_cart_public_" + code;
    const draft = restoreCart(); menuCache = d.menu;
    if (!d.restaurant.online_on || d.restaurant.access_open_now === false) {
      el.innerHTML = publicShell(d.restaurant, `
        <div class="card center"><div class="empty"><span class="big">${icon("flame")}</span>
        <b>Online orders are currently closed.</b><br>
        ${d.restaurant.access_hours_label ? "We accept online orders " + esc(d.restaurant.access_hours_label) + ".<br>" : ""}
        Please visit us or call ${esc(d.restaurant.phone || "the restaurant")}.</div>
        <a class="btn secondary" href="/book/${code}">Book a table instead</a></div>
        <div id="po-saved"></div>`);
      restoreOrder(code);
      return;
    }
    el.innerHTML = publicShell(d.restaurant, `
      <div id="po-saved"></div>
      <div class="card"><h2>Order online — pickup only</h2><div id="po-err"></div>
        <p class="ok-box">🥡 <b>Pickup only — collect at the counter.</b> We do not deliver.
        ${d.restaurant.access_hours_label ? "<br>Order time: " + esc(d.restaurant.access_hours_label) : ""}</p>
        <label>Your name</label><input id="po-name" placeholder="Name">
        <label>Phone (we call/WhatsApp to confirm)</label><input id="po-phone" inputmode="tel" maxlength="15" placeholder="10-digit mobile">
        <p class="small muted">We will call or WhatsApp you to confirm before cooking — please keep your phone reachable.
        Pay at the counter when you collect. Cash or UPI scan.</p>
      </div>
      <div class="card"><h2>Menu</h2>${menuPickerHTML()}</div>
      <div class="card spread cart-bar">
        <b id="cart-total">Cart is empty</b>
        <button class="btn" id="po-submit" onclick="submitPublicOrder('${code}')">Place order ➜</button>
      </div>
      <p class="center"><a href="/book/${code}">Book a table</a></p>`);
    if (draft) {
      if (draft.customer_name) $("#po-name").value = draft.customer_name;
      if (draft.phone) $("#po-phone").value = draft.phone;
      if (Object.keys(cart).length) toast("Restored your in-progress order");
    }
    refreshCartTotal(); restoreOrder(code);
    const saveForm = () => saveCartDraft({customer_name: $("#po-name").value,
      phone: $("#po-phone").value, type: "pickup"});
    ["po-name","po-phone"].forEach(id => {
      const f = document.getElementById(id);
      if (f) { f.addEventListener("change", saveForm); f.addEventListener("input", saveForm); }
    });
  } catch (e) {
    el.innerHTML = `<div class="auth-wrap"><div class="auth-card">
      <div class="logo-badge" style="margin:0 auto .8rem">SV</div>${errBox(e)}
      <a class="btn secondary" href="/">Go to app</a></div></div>`;
  }
}
async function submitPublicOrder(code) {
  const items = cartItems();
  if (!items.length) return toast("Add at least one item");
  if (!$("#po-name").value.trim()) return toast("Enter your name");
  const phone = validPhone($("#po-phone").value);
  if (phone === null) { $("#po-phone").focus(); return; }
  const btn = $("#po-submit"); btn.disabled = true; btn.innerHTML = '<span class="spinner"></span> Placing…';
  try {
    const d = await api(`/api/public/${code}/order`, {method: "POST", body: {
      customer_name: $("#po-name").value, phone, type: "pickup", items}}, "");
    clearCartDraft(); cart = {};
    saveCustomer(orderKey(code), {code: d.code, phone, token: d.token});
    $("#app").innerHTML = `<div class="auth-wrap"><div class="auth-card">
      <div class="center" style="color:var(--gold)">${icon("check")}</div><h1>Order received!</h1>
      <p>Your token number</p><div class="token-big">#${d.token}</div>
      <p class="muted">${esc(d.code)} · Total ${inr(d.total)}<br>${esc(d.message)}<br>
      Saved on your phone — reopen the order page anytime to check status.</p>
      <div class="row" style="justify-content:center">
        <a class="btn ghost" href="/book/${code}">← Book a table</a>
        <a class="btn" href="/order/${code}">Order more</a></div></div></div>`;
  } catch (e) {
    $("#po-err").innerHTML = errBox(e);
    btn.disabled = false; btn.textContent = "Place order ➜";
    window.scrollTo({top: 0, behavior: "smooth"});
  }
}
async function publicBook(code) {
  const el = $("#app"); loading(el);
  try {
    const d = await api(`/api/public/${code}`, {}, "");
    const todayStr = new Date().toISOString().slice(0, 10);
    const closedNow = d.restaurant.access_open_now === false;
    el.innerHTML = publicShell(d.restaurant, `
      <div id="pb-saved"></div>
      ${closedNow ? `<div class="card center"><div class="empty"><span class="big">${icon("clock")}</span>
        <b>Table bookings are closed right now.</b><br>
        We accept bookings ${esc(d.restaurant.access_hours_label || "")}. Please come back then.</div></div>` : ""}
      <div class="card" ${closedNow ? 'style="display:none"' : ""}><h2>Book a table</h2><div id="pb-err"></div><div id="pb-ok"></div>
        <label>Your name</label><input id="pb-name">
        <label>Phone</label><input id="pb-phone" inputmode="tel" maxlength="15" placeholder="10-digit mobile">
        <div class="row">
          <div style="flex:1"><label>Date</label><input id="pb-date" type="date" min="${todayStr}" value="${todayStr}"></div>
          <div style="flex:1"><label>Time</label><input id="pb-time" type="time" value="19:30"></div>
          <div style="flex:1"><label>Guests</label><input id="pb-guests" type="number" min="1" value="2"></div>
        </div>
        <label>Table (optional)</label>
        <select id="pb-table"><option value="">Any available table</option>
          ${d.tables.map(t => `<option value="${t.id}">${esc(t.name)} (${t.seats} seats)</option>`).join("")}
        </select>
        <button class="btn block" onclick="submitBooking('${code}')">Book table</button>
      </div>
      <div class="card"><h2>Find / cancel my booking</h2>
        <label>Booking code</label><input id="pb-code" placeholder="RSV-XXXXXX" autocapitalize="characters">
        <label>Your phone number (for your privacy, both must match)</label>
        <input id="pb-lookup-phone" inputmode="tel" maxlength="15" placeholder="10-digit mobile">
        <div class="row"><button class="btn secondary" onclick="lookupBooking('${code}')">Find booking</button></div>
        <div id="pb-lookup" style="margin-top:.8rem"></div>
      </div>
      <div class="row" style="justify-content:center;margin-top:1rem">
        <button class="btn ghost" onclick="if(history.length>1)history.back();else location.href='/order/${code}'">← Back</button>
        <a class="btn secondary" href="/order/${code}">Order online</a></div>`);
    restoreBooking(code);
  } catch (e) {
    el.innerHTML = `<div class="auth-wrap"><div class="auth-card">
      <div class="logo-badge" style="margin:0 auto .8rem">SV</div>${errBox(e)}</div></div>`;
  }
}
async function submitBooking(code) {
  if (!$("#pb-name").value.trim()) return toast("Enter your name");
  const phone = validPhone($("#pb-phone").value);
  if (phone === null) { $("#pb-phone").focus(); return; }
  try {
    const d = await api(`/api/public/${code}/reserve`, {method: "POST", body: {
      name: $("#pb-name").value, phone, rdate: $("#pb-date").value,
      rtime: $("#pb-time").value, guests: Number($("#pb-guests").value),
      allow_another: allowAnotherBooking,
      table_id: $("#pb-table").value ? Number($("#pb-table").value) : null}}, "");
    allowAnotherBooking = false;
    saveBooking(code, {code: d.code, phone});
    $("#pb-ok").innerHTML = `<div class="ok-box">${d.duplicate
      ? "⚠️ " + esc(d.message)
      : `✅ Booked! Table ${esc(d.table)} on ${esc(d.rdate)} at ${esc(d.rtime)} for ${d.guests} guests.`}
      <br>Your booking code: <b>${esc(d.code)}</b> — saved on your phone, refresh anytime to see status.
      <br><a href="/order/${code}">← Back to order page</a></div>`;
    $("#pb-err").innerHTML = "";
    restoreBooking(code);
  } catch (e) { $("#pb-err").innerHTML = errBox(e); }
}
async function lookupBooking(code) {
  const rcode = $("#pb-code").value.trim().toUpperCase();
  const box = $("#pb-lookup");
  if (!rcode) return toast("Enter booking code");
  try {
    const ph = $("#pb-lookup-phone").value.trim();
    const r = await api(`/api/public/${code}/reservation/${rcode}?phone=${encodeURIComponent(ph)}`, {}, "");
    if (r.status === "booked") saveBooking(code, {code: r.code, phone: ph});
    box.innerHTML = `<div class="card"><div class="spread"><b>${esc(r.name)}</b>${statusBadge(r.status)}</div>
      <div class="small muted">${esc(r.code)} · ${esc(r.rdate)} ${esc(r.rtime)} · ${r.guests} guests
      · Table ${esc(r.table_name || "-")}</div>
      ${r.status === "booked" ? `<button class="btn danger small" style="margin-top:.7rem"
        onclick="cancelBooking('${code}','${esc(r.code)}')">Cancel booking</button>` : ""}</div>`;
  } catch (e) { box.innerHTML = errBox(e); }
}
async function cancelBooking(code, rcode) {
  if (!confirm("Cancel this booking?")) return;
  const mine = savedBookings(code).find(b => b.code === rcode);
  const ph = ($("#pb-lookup-phone") && $("#pb-lookup-phone").value.trim()) || (mine && mine.phone) || "";
  try {
    await api(`/api/public/${code}/reservation/${rcode}/cancel`,
      {method: "POST", body: {phone: ph}}, "");
    const keep = savedBookings(code).filter(b => b.code !== rcode);
    if (keep.length) saveCustomer(bookingKey(code), keep); else clearCustomer(bookingKey(code));
    toast("Booking cancelled — you can book again");
    const ok = $("#pb-ok"), sv = $("#pb-saved"), lk = $("#pb-lookup");
    if (ok) ok.innerHTML = `<div class="ok-box">Booking ${esc(rcode)} cancelled. You can book a new table below.</div>`;
    if (lk) lk.innerHTML = ""; restoreBooking(code);
  } catch (e) { toast(e.message); }
}

/* ================= customer QR display ================= */
async function displayScreen(code) {
  const el = $("#app");
  async function draw() {
    try {
      const d = await api(`/api/display/${code}`, {}, "");
      el.innerHTML = `<div class="display-wrap">
        <div class="logo-badge" style="margin-bottom:.8rem">SV</div>
        <h1>${esc(d.restaurant)}</h1><hr class="brand-rule">
        ${d.amount
          ? `<p class="muted">Scan with any UPI app to pay</p>
             <div class="display-amount">${inr(d.amount)}</div>
             ${d.discount ? `<p style="color:var(--ok);font-weight:800;font-size:1.5rem;margin:.4rem 0">🎉 You saved ${inr(d.discount)} (${d.discount_percent}% discount)</p>
             <p class="muted">Subtotal ${inr(d.subtotal)} · GST ${inr(d.gst)} · Total payable ${inr(d.total)}</p>` : ""}
             <img class="display-qr" src="/api/qr?data=${encodeURIComponent(d.qr_payload)}" alt="UPI QR">
             <p class="muted">Paying to <b>${esc(d.payee_name || d.restaurant)}</b> · ${esc(d.upi_id || "")}<br>
             Amount is prefilled — just confirm in your app ✓</p>`
          : `<div class="empty"><span class="big">${icon("flame")}</span><b>Welcome!</b><br>
             Your payment QR will appear here at billing.</div>`}
      </div>`;
    } catch (e) {
      el.innerHTML = `<div class="display-wrap">${errBox(e)}</div>`;
    }
  }
  await draw();
  clearInterval(pollTimer);
  let displayBusy = false;
  pollTimer = setInterval(async () => {
    if (displayBusy || document.hidden) return;
    displayBusy = true;
    try { await draw(); } catch {} finally { displayBusy = false; }
  }, 5000);
}

/* ================= owner panel ================= */
function ownerScreen() {
  if (!OWNER || !OWNER.token) {
    $("#app").innerHTML = `<div class="auth-wrap"><div class="auth-card">
      <div class="logo-badge" style="margin:0 auto .8rem">SV</div>
      <h1>Owner Sign In</h1><p class="muted">Manage all your restaurants</p>
      <div id="ow-err"></div>
      <label style="text-align:left;display:block">Username</label><input id="ow-user" value="owner">
      <label style="text-align:left;display:block">Password</label><input id="ow-pass" type="password">
      <button class="btn block" onclick="ownerLogin()">Sign in</button>
      <p class="small" style="margin-top:1rem"><a href="#" onclick="ownerRecoverModal();return false">Forgot password? Use recovery code</a></p>
    <p class="small"><a href="/">← Restaurant app</a></p>
    </div></div>`;
    return;
  }
  ownerPanel();
}
async function ownerLogin() {
  try {
    const d = await api("/api/owner/login", {method: "POST",
      body: {username: $("#ow-user").value, password: $("#ow-pass").value}}, "");
    OWNER = {token: d.token}; localStorage.setItem("sv_owner", JSON.stringify(OWNER));
    ownerPanel();
    if (d.must_change) setTimeout(ownerPasswordModal, 400);
  } catch (e) { $("#ow-err").innerHTML = errBox(e); }
}
function ownerPasswordModal() {
  modal(`<h2>Set your owner password</h2>
    <p class="muted">You are using the temporary password. Please change it now.</p>
    <div id="op-err"></div>
    <label>Current password</label><input id="op-cur" type="password">
    <label>New password (min 6 characters)</label><input id="op-new" type="password">
    <div class="row"><button class="btn" onclick="doOwnerPassword()">Save</button>
    <button class="btn ghost" onclick="closeModal()">Later</button></div>`);
}
async function doOwnerPassword() {
  try {
    const d = await api("/api/owner/password", {method: "POST",
      body: {current: $("#op-cur").value, new: $("#op-new").value}}, OWNER.token);
    if (d.token) { OWNER.token = d.token; localStorage.setItem("sv_owner", JSON.stringify(OWNER)); }
    closeModal(); toast("Owner password changed ✓");
  } catch (e) { $("#op-err").innerHTML = errBox(e); }
}
async function ownerPanel() {
  const el = $("#app"); loading(el);
  try {
    const list = await api("/api/owner/restaurants", {}, OWNER.token);
    ownerRestCache = list;
    el.innerHTML = `<div class="main" style="max-width:900px">
      <div class="spread"><h1>Owner Panel</h1><div class="row">
        <button class="btn secondary small" onclick="ownerPasswordModal()">Password</button>
        <button class="btn secondary small" onclick="ownerRecoveryCode()">Recovery code</button>
        <button class="btn ghost small" onclick="ownerLogout()">Sign out</button></div></div>
      <button class="btn" onclick="restaurantModal()" style="margin-bottom:1rem">Create restaurant</button>
      ${list.length ? list.map(r => `<div class="card">
        <div class="spread"><b>${esc(r.name)}</b>
          <span>${r.active ? '<span class="badge ok">active</span>' : '<span class="badge bad">inactive</span>'}
          ${r.online_on ? '<span class="badge ok">online ON</span>' : '<span class="badge grey">online OFF</span>'}</span></div>
        <div class="small muted">Code <b>${esc(r.code)}</b> · ${esc(r.location || "No location set")}
          · ${r.staff_count} staff · ${r.today_orders} orders today</div>
        <div class="small" style="margin:.4rem 0">
          <a href="/order/${r.code}" target="_blank">Order page</a> ·
          <a href="/book/${r.code}" target="_blank">Booking page</a> ·
          <a href="/display/${r.code}" target="_blank">QR display</a></div>
        <button class="btn secondary small" onclick="restaurantModalById(${r.id})">Edit / passcode / activate</button>
        <button class="btn ghost small" onclick="ownerStaffPins(${r.id})">Staff PINs (forgot PIN?)</button>
      </div>`).join("")
      : `<div class="empty"><span class="big">${icon("flame")}</span>No restaurants yet</div>`}
      <p><a href="/">← Restaurant app</a></p></div>`;
  } catch (e) {
    OWNER = null; localStorage.removeItem("sv_owner"); ownerScreen();
    toast(e.message);
  }
}
async function ownerRecoveryCode() {
  if (!confirm("Generate a new one-time recovery code? Any old code stops working.")) return;
  try {
    const d = await api("/api/owner/recovery-code", {method: "POST", body: {}}, OWNER.token);
    modal(`<h2>Your recovery code</h2>
      <div class="display-amount" style="font-size:1.6rem">${esc(d.recovery_code)}</div>
      <p class="muted">${esc(d.note)} If you forget your owner password, use
      “Forgot password? Use recovery code” on the owner sign-in screen.</p>
      <button class="btn" onclick="closeModal()">I wrote it down ✓</button>`);
  } catch (e) { toast(e.message); }
}
function ownerRecoverModal() {
  modal(`<h2>Recover owner password</h2><div id="or-err"></div>
    <label>Username</label><input id="or-user" value="owner">
    <label>Recovery code</label><input id="or-code" placeholder="XXXX-XXXX-XXXX-XXXX" autocapitalize="characters">
    <label>New password (min 6 characters)</label><input id="or-new" type="password">
    <div class="row"><button class="btn" onclick="doOwnerRecover()">Reset password</button>
    <button class="btn ghost" onclick="closeModal()">Cancel</button></div>
    <p class="small muted">No recovery code? On the server/PC run <b>reset_owner.py</b> (see README).</p>`);
}
async function doOwnerRecover() {
  try {
    const d = await api("/api/owner/recover", {method: "POST", body: {
      username: $("#or-user").value, recovery_code: $("#or-code").value,
      new_password: $("#or-new").value}}, "");
    closeModal(); toast(d.note);
  } catch (e) { $("#or-err").innerHTML = errBox(e); }
}
async function ownerStaffPins(rid) {
  const rname = (ownerRestCache.find(x => x.id === rid) || {}).name || "";
  try {
    const list = await api(`/api/owner/restaurants/${rid}/staff`, {}, OWNER.token);
    window._ownerStaffList = list;
    modal(`<h2>Staff PINs — ${esc(rname)}</h2>
      <p class="muted small">Reset gives a temporary PIN; they must change it on next login.
      Use this if the Admin or any staff forgot their PIN.</p>
      ${list.filter(x => x.active).map(x => `<div class="menu-item">
        <span><b>${esc(x.name)}</b> <span class="small muted">${esc(x.role)} · ${esc(x.shift)}</span></span>
        <button class="btn secondary small" onclick="ownerResetPin(${rid},${x.id})">Reset PIN</button>
      </div>`).join("")}
      <button class="btn ghost" style="margin-top:.8rem" onclick="closeModal()">Close</button>`);
  } catch (e) { toast(e.message); }
}
async function ownerResetPin(rid, sid) {
  const name = ((window._ownerStaffList || []).find(x => x.id === sid) || {}).name || "staff";
  if (!confirm(`Reset PIN for ${name}? Their old PIN will stop working.`)) return;
  try {
    const d = await api(`/api/owner/restaurants/${rid}/staff/${sid}/reset-pin`,
      {method: "POST", body: {}}, OWNER.token);
    modal(`<div class="center"><h2>Temporary PIN for ${esc(d.staff)}</h2>
      <div class="display-amount">${esc(d.temporary_pin)}</div>
      <p class="muted">${esc(d.note)}</p>
      <button class="btn" onclick="closeModal()">Done</button></div>`);
  } catch (e) { toast(e.message); }
}
function ownerLogout() {
  OWNER = null; localStorage.removeItem("sv_owner"); ownerScreen();
}
let ownerRestCache = [];
function restaurantModalById(id) { restaurantModal(ownerRestCache.find(x => x.id === id) || null); }
function restaurantModal(r = null) {
  modal(`<h2>${r ? "Edit restaurant" : "Create restaurant"}</h2><div id="rm-err"></div>
    ${r ? "" : `<label>Restaurant code (customers/staff use this)</label>
      <input id="rm-code" placeholder="e.g. SPICE2" autocapitalize="characters">`}
    <label>Name</label><input id="rm-name" value="${r ? esc(r.name) : ""}">
    <label>Location / address</label><input id="rm-location" value="${r ? esc(r.location) : ""}">
    <label>Phone</label><input id="rm-phone" inputmode="tel" maxlength="15" value="${r ? esc(r.phone) : ""}" placeholder="10-digit mobile">
    <label>UPI ID</label><input id="rm-upi" value="${r ? esc(r.upi_id || "") : ""}" placeholder="name@okbank">
    ${r ? `<label>GST %</label><input id="rm-gst" type="number" step="0.01" value="${r.gst_percent}">
      <div class="row">
        <label style="flex:1">Online orders<select id="rm-online">
          <option value="1" ${r.online_on ? "selected" : ""}>ON</option>
          <option value="0" ${!r.online_on ? "selected" : ""}>OFF</option></select></label>
        <label style="flex:1">Status<select id="rm-active">
          <option value="1" ${r.active ? "selected" : ""}>Active</option>
          <option value="0" ${!r.active ? "selected" : ""}>Inactive</option></select></label>
      </div>` : ""}
    <label>${r ? "New passcode (leave blank to keep)" : "Restaurant passcode"}</label>
    <input id="rm-pass" type="text" placeholder="Staff enter this to open the restaurant">
    <div class="row"><button class="btn" onclick="saveRestaurant(${r ? r.id : "null"})">Save</button>
    <button class="btn ghost" onclick="closeModal()">Cancel</button></div>
    ${r ? "" : '<p class="small muted">New restaurant gets the standard menu, 12 tables, and an Admin staff (temporary PIN 1111).</p>'}`);
}
async function saveRestaurant(id) {
  const phone = validPhone($("#rm-phone").value, false);
  if (phone === null) return;
  try {
    if (id) {
      await api(`/api/owner/restaurants/${id}`, {method: "PUT", body: {
        name: $("#rm-name").value, location: $("#rm-location").value, phone,
        upi_id: $("#rm-upi").value.trim(), gst_percent: Number($("#rm-gst").value),
        online_on: Number($("#rm-online").value), active: Number($("#rm-active").value),
        passcode: $("#rm-pass").value}}, OWNER.token);
      toast("Restaurant saved ✓");
    } else {
      const d = await api("/api/owner/restaurants", {method: "POST", body: {
        code: $("#rm-code").value, name: $("#rm-name").value, passcode: $("#rm-pass").value,
        location: $("#rm-location").value, phone,
        upi_id: $("#rm-upi").value.trim()}}, OWNER.token);
      toast(`Created ${d.code} ✓ ${d.note}`);
    }
    closeModal(); ownerPanel();
  } catch (e) { $("#rm-err").innerHTML = errBox(e); }
}

route();
