/* modem-manager UI — Design A "Ops Light", vanilla JS API client only (D14).
   The browser never talks to a modem; every action goes through the REST API. */
"use strict";

const $ = (id) => document.getElementById(id);
const esc = (text) => String(text ?? "").replace(/[&<>"']/g, (c) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
}[c]));

let instances = [];
let activeUssdRun = null;
let ussdTimer = null;
let stkTimer = null;

/* Conversations + thread state (grouped by modem + number, paged, latest first). */
const CONV_PAGE = 10;
const THREAD_PAGE = 50;
let convOffset = 0;
let convTotal = 0;
let convQuery = "";
let convFilterInstance = "";
let convLoaded = false;
let convLoading = false;
let threadLoading = false;
const drafts = {}; // unsent compose text, keyed by conversation (or __new__)
let activeThread = null; // {instance, phone} | null (null = composing new)
let threadMsgs = [];     // ascending for display
let threadOffset = 0;
let threadTotal = 0;
let msgById = new Map();
let selectedMsg = null;

function toast(msg) {
  const t = $("toast");
  t.textContent = msg; t.hidden = false;
  clearTimeout(t._h); t._h = setTimeout(() => { t.hidden = true; }, 3200);
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  let body = null;
  try { body = await res.json(); } catch (_) { /* empty body */ }
  if (!res.ok) {
    const message = (body && body.error && body.error.message) || `HTTP ${res.status}`;
    const err = new Error(message);
    err.status = res.status;
    throw err;
  }
  return body;
}

async function apiText(path) {
  const res = await fetch(path, { credentials: "same-origin" });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.text();
}

function fmtTime(epoch) {
  if (!epoch) return "—";
  return new Date(epoch * 1000).toLocaleString();
}
function fmtClock(epoch) {
  if (!epoch) return "—";
  return new Date(epoch * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}
function fmtConvDate(conv) {
  const raw = conv.last_modem_at;
  if (typeof raw === "string" && raw) {
    if (/^\d{4}-\d{2}-\d{2}/.test(raw)) return raw.slice(0, 16);
    const m = raw.match(/^(\d{2})\/(\d{2})\/(\d{2}),(\d{2}):(\d{2})/);
    if (m) return `20${m[1]}-${m[2]}-${m[3]} ${m[4]}:${m[5]}`;
  }
  if (conv.last_at) {
    const d = new Date(conv.last_at * 1000);
    const p = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  }
  return "";
}
function netLabel(v) {
  if (v == null || v === "") return "—";
  const s = String(v);
  // Firmware RAT/network codes are numeric; 7 = LTE (verified live:
  // device/signal mode=7 + current_plmn Rat=7 while on LTE).
  return s === "7" ? "LTE" : s;
}
function fmtAgo(ts) {
  if (!ts) return "—";
  const diff = Math.max(0, Math.floor(Date.now() / 1000) - ts);
  if (diff < 60) return "just now";
  if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
  return `${Math.floor(diff / 86400)}d ago`;
}
function fmtDuration(sec) {
  if (sec == null) return "—";
  const d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600), m = Math.floor((sec % 3600) / 60);
  return d > 0 ? `${d}d ${h}h` : h > 0 ? `${h}h ${m}m` : `${m}m`;
}
function fmtBytes(n) {
  if (n == null) return "—";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let v = Number(n), i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return `${v.toFixed(v >= 100 || i === 0 ? 0 : 1)} ${units[i]}`;
}

/* Prometheus text scrape is open between LAN peers; dashboard numbers come
   from it (unread / month bytes / archived) without extra API surface. */
function parseMetrics(text) {
  const out = new Map(); // key: name|sorted-labels -> value
  for (const line of text.split("\n")) {
    const m = line.match(/^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{([^}]*)\})?\s+(-?[\d.eE+-]+)$/);
    if (!m) continue;
    const labels = {};
    if (m[2]) for (const kv of m[2].matchAll(/(\w+)="((?:[^"\\]|\\.)*)"/g)) labels[kv[1]] = kv[2];
    out.set(`${m[1]}|${Object.entries(labels).sort().map(([k, v]) => `${k}=${v}`).join(",")}`, Number(m[3]));
  }
  return (name, want = {}) => {
    for (const [key, value] of out) {
      const [n, labelStr] = key.split("|");
      if (n !== name) continue;
      const labels = {};
      if (labelStr) for (const pair of labelStr.split(",")) { const [k, v] = pair.split("="); labels[k] = v; }
      if (Object.entries(want).every(([k, v]) => labels[k] === v)) return value;
    }
    return null;
  };
}

function modemLabel(inst) {
  const bits = [inst.id];
  if (inst.model) bits.push(inst.model);
  return bits.join(" · ");
}
// Reply-field label: modem id + model only (our number is not shown there).
function modemLabelShort(inst) {
  const bits = [inst.id];
  if (inst.model) bits.push(inst.model);
  return bits.join(" · ");
}
function instanceById(id) { return instances.find((i) => i.id === id) || null; }

function showApp() { $("login-view").hidden = true; $("app-view").hidden = false; }
function showLogin(message) {
  $("login-view").hidden = false; $("app-view").hidden = true;
  if (message) $("login-error").textContent = message;
}

function fillInstanceSelects() {
  for (const id of ["compose-instance", "ussd-instance", "stk-instance"]) {
    const select = $(id);
    const current = select.value;
    select.innerHTML = "";
    for (const inst of instances) {
      const opt = document.createElement("option");
      opt.value = inst.id;
      opt.textContent = id === "compose-instance" ? modemLabelShort(inst) : modemLabel(inst);
      select.appendChild(opt);
    }
    if (current) select.value = current;
  }
  $("side-modems").innerHTML = instances.map((inst) =>
    `<div class="side-modem" title="${esc(modemLabel(inst))}"><span class="ok-dot ${inst.up ? "" : "down"}"></span><b>${esc(inst.id)}</b><span class="num">${esc(inst.model || "")}</span></div>`).join("");
  const instFilter = $("conv-filter-instance");
  instFilter.innerHTML = `<option value="">All modems</option>` + instances.map((inst) =>
    `<option value="${esc(inst.id)}">${esc(modemLabel(inst))}</option>`).join("");
  instFilter.value = convFilterInstance;
}

/* ---------------- Dashboard ---------------- */
function drawSpark(canvas, samples) {
  if (!canvas) return;
  const pts = samples.map((s) => s.rsrp_dbm).filter((v) => v != null);
  const ctx = canvas.getContext("2d");
  const W = canvas.width, H = canvas.height, pad = 8;
  ctx.clearRect(0, 0, W, H);
  if (pts.length < 2) return;
  const min = Math.min(-105, ...pts) - 2, max = Math.max(-60, ...pts) + 2;
  const x = (i) => pad + i * (W - 2 * pad) / (pts.length - 1);
  const y = (v) => H - pad - ((v - min) / (max - min)) * (H - 2 * pad);
  const accent = getComputedStyle(document.documentElement).getPropertyValue("--accent").trim() || "#2563eb";
  ctx.beginPath();
  pts.forEach((v, i) => i ? ctx.lineTo(x(i), y(v)) : ctx.moveTo(x(i), y(v)));
  ctx.strokeStyle = accent; ctx.lineWidth = 2.5; ctx.stroke();
  ctx.lineTo(x(pts.length - 1), H - pad); ctx.lineTo(x(0), H - pad); ctx.closePath();
  ctx.globalAlpha = 0.15; ctx.fillStyle = accent; ctx.fill(); ctx.globalAlpha = 1;
}

async function loadDashboard() {
  const grid = $("dash-grid");
  grid.innerHTML = `<p class="muted">Loading…</p>`;
  let metric = () => null;
  try { metric = parseMetrics(await apiText("/metrics")); } catch (_) { /* numbers fall back to — */ }
  const cards = [];
  let unreadTotal = 0;
  for (const inst of instances) {
    let samples = [];
    try {
      const since = Math.floor(Date.now() / 1000) - 86400;
      const data = await api(`/modems/${encodeURIComponent(inst.id)}/signal?since=${since}&limit=500`);
      samples = data.samples || [];
    } catch (_) { /* card still renders */ }
    const last = samples[samples.length - 1] || {};
    const bars = Math.max(0, Math.min(5, last.signal_bars ?? 0));
    const gauge = Array.from({ length: 5 }, (_, i) =>
      `<div class="seg ${i < bars ? "on" : ""}" style="height:${8 + (i + 1) * 6}px"></div>`).join("");
    const up = metric("modem_month_bytes", { instance: inst.id, direction: "up" });
    const down = metric("modem_month_bytes", { instance: inst.id, direction: "down" });
    const rateUp = metric("modem_traffic_rate_bytes_per_second", { instance: inst.id, direction: "up" });
    const rateDown = metric("modem_traffic_rate_bytes_per_second", { instance: inst.id, direction: "down" });
    const connectSec = metric("modem_traffic_connect_seconds", { instance: inst.id, kind: "session" });
    const unread = metric("modem_sms_unread", { instance: inst.id });
    const arch = (box) => metric("modem_sms_archived", { instance: inst.id, box });
    const maxBar = Math.max(up || 0, down || 0, 1);
    const tbar = (lbl, val, cls) =>
      `<div class="tbar ${cls}"><div class="lbl"><span>${lbl}</span><b>${fmtBytes(val)}</b></div><div class="track"><div class="fill" style="width:${val == null ? 0 : Math.round((val / maxBar) * 100)}%"></div></div></div>`;
    cards.push(`
      <div class="card span2">
        <div class="cardhead"><h2>Signal · ${esc(inst.id)}</h2><span class="pill">${inst.up ? '<span class="ok-dot"></span> up' : '<span class="ok-dot down"></span> down'}</span>${inst.device_state?.sms_storage_full === 1 ? '<span class="pill bad">SMS storage full</span>' : ""}${inst.device_state?.simlock_enable === 1 && inst.device_state?.simlock_remain_times === 0 ? '<span class="pill bad">SIM locked</span>' : ""}</div>
        <div class="signal-row">
          <div class="gauge-wrap"><div class="gauge">${gauge}</div><div class="carrier-under">${esc(inst.device_state?.carrier_full || inst.device_state?.carrier_short || "—")}</div></div>
          <div class="kv">
            <div><span>Network</span><b>${esc(netLabel(inst.device_state?.rat || last.network_type))}${last.band ? " · " + esc(last.band) : ""}</b></div>
            ${inst.device_state?.dataswitch_enabled != null ? `<div><span>Data</span><b>${inst.device_state.dataswitch_enabled ? "On" : "Off"}</b></div>` : ""}
            <div><span>SINR</span><b>${last.sinr_db ?? "—"} dB</b></div>
            <div><span>Poll</span><b>${fmtAgo(inst.last_poll_at)}</b></div>
          </div>
        </div>
        <canvas class="spark" data-spark="${esc(inst.id)}" width="720" height="110"></canvas>
        <p class="muted tiny" style="margin:4px 0 0">RSRP last 24h (poll samples)</p>
      </div>
      <div class="card">
        <div class="cardhead"><h2>This month · ${esc(inst.id)}</h2></div>
        ${tbar("Download", down, "")}${tbar("Upload", up, "up")}
        <div class="kv">
          <div><span>Rate</span><b>${rateUp != null || rateDown != null ? `${fmtBytes(rateUp || 0)}/s up · ${fmtBytes(rateDown || 0)}/s down` : "—"}</b></div>
          <div><span>Session</span><b>${fmtDuration(connectSec)}</b></div>
        </div>
        <p class="muted tiny">Modem month counters (mock-free: live /metrics).</p>
      </div>
      <div class="card">
        <div class="cardhead"><h2>Inbox · ${esc(inst.id)}</h2></div>
        <div class="bignum"><span>${unread ?? "—"}</span><small>unread</small></div>
        <p class="muted">${arch("inbox") ?? "—"} archived inbox · ${arch("sent") ?? "—"} sent · ${arch("draft") ?? "—"} draft</p>
        <button class="btn ghost" data-goto-messages>Open messages →</button>
      </div>`);
  }
  grid.innerHTML = cards.join("") || `<p class="muted">No modems configured.</p>`;
  grid.querySelectorAll("[data-goto-messages]").forEach((b) => { b.onclick = () => switchTab("messages"); });
  await refreshUnreadBadge();
  for (const canvas of grid.querySelectorAll("canvas.spark")) {
    const instId = canvas.dataset.spark;
    try {
      const since = Math.floor(Date.now() / 1000) - 86400;
      const data = await api(`/modems/${encodeURIComponent(instId)}/signal?since=${since}&limit=500`);
      drawSpark(canvas, data.samples || []);
    } catch (_) { /* leave blank */ }
  }
}

/* ---------------- Messages: conversations (paged, grouped) ---------------- */
function conversationKey(c) { return `${c.instance_id}|${c.phone}`; }
function composeKey() {
  return activeThread ? `${activeThread.instance}|${activeThread.phone}` : "__new__";
}
function isActiveConv(c) {
  return activeThread && c.instance_id === activeThread.instance && c.phone === activeThread.phone;
}

async function loadConversations(reset) {
  if (convLoading) return;
  convLoading = true;
  let fetched = 0;
  try {
    if (reset) { convOffset = 0; }
    const params = new URLSearchParams({ limit: String(CONV_PAGE), offset: String(convOffset) });
    if (convQuery) params.set("q", convQuery);
    if (convFilterInstance) params.set("instance", convFilterInstance);
    const data = await api(`/conversations?${params}`);
    convTotal = data.total;
    fetched = data.conversations.length;
    const list = $("conv-list");
    if (reset) list.innerHTML = "";
    for (const conv of data.conversations) {
      const btn = document.createElement("button");
      btn.className = "conv" + (conv.unread ? " is-unread" : "") + (isActiveConv(conv) ? " active" : "");
      btn.dataset.key = conversationKey(conv);
      const digits = String(conv.phone).replace(/\D/g, "");
      btn.innerHTML = `<span class="avatar">${esc(digits.slice(-2) || "•")}</span>
        <span class="meta">
          <span class="top"><span class="phone" title="${esc(conv.phone)}">${esc(contactName(conv.instance_id, conv.phone) || conv.phone)}</span></span>
          <span class="prev" title="${esc(conv.last_preview)}">${esc(conv.last_preview)}</span>
          <span class="conv-sub"><span class="conv-date">${esc(fmtConvDate(conv))}</span><span class="inst">${esc(conv.instance_id)}</span></span>
        </span>
        ${conv.unread ? `<span class="unread">${conv.unread}</span>` : ""}`;
      btn.onclick = () => openThread(conv.instance_id, conv.phone);
      list.appendChild(btn);
    }
    convOffset += fetched;
    convLoaded = true;
    if (!list.children.length) list.innerHTML = `<p class="muted" style="padding:12px">${convQuery ? "No matches." : "No conversations."}</p>`;
  } finally {
    convLoading = false;
  }
  // Infinite scroll fill: keep paging until the list actually overflows.
  if (fetched && convOffset < convTotal) {
    const list = $("conv-list");
    if (list.scrollHeight <= list.clientHeight + 1) await loadConversations(false);
  }
}

/* ---------------- Messages: thread (paged, latest first from API) ---------------- */
function renderThread(scrollBottom) {
  const body = $("thread-body");
  const prevH = body.scrollHeight, prevTop = body.scrollTop;
  body.innerHTML = threadMsgs.map((m) => {
    const dir = m.box === "sent" ? "out" : "in";
    const when = fmtClock(m.modem_date_epoch ?? m.first_seen_at);
    return `<div class="msg-row ${dir}"><div class="bubble ${dir}${m.box === "draft" ? " draft" : ""}${selectedMsg === m.id ? " selected" : ""}" data-msg="${m.id}">${esc(m.content)}<span class="t">${esc(m.box)} · ${esc(m.modem_date || "")} · ${when}</span></div><button type="button" class="bubble-btn" data-msg="${m.id}" title="Message details" aria-label="Message details"><i data-lucide="info"></i></button></div>`;
  }).join("") || `<p class="muted">No messages in this thread yet.</p>`;
  if (window.lucide) lucide.createIcons({ attrs: { width: 14, height: 14, "stroke-width": 1.8 } });
  body.querySelectorAll(".bubble-btn").forEach((el) => {
    el.onclick = () => selectMessage(Number(el.dataset.msg));
  });
  if (scrollBottom) body.scrollTop = body.scrollHeight;
  else body.scrollTop = prevTop + (body.scrollHeight - prevH);
}

async function loadThreadPage(reset) {
  if (!activeThread || threadLoading) return;
  threadLoading = true;
  let fetched = 0;
  try {
    if (reset) { threadOffset = 0; threadMsgs = []; msgById = new Map(); selectedMsg = null; hideDetail(); }
    const params = new URLSearchParams({
      instance: activeThread.instance, phone: activeThread.phone,
      limit: String(THREAD_PAGE), offset: String(threadOffset),
    });
    const data = await api(`/messages?${params}`);
    threadTotal = data.total;
    fetched = data.messages.length;
    const pageAsc = [...data.messages].reverse(); // API is latest-first; display oldest→newest
    for (const m of pageAsc) msgById.set(m.id, m);
    threadMsgs = reset ? pageAsc : [...pageAsc, ...threadMsgs];
    threadOffset += fetched;
    renderThread(reset);
  } finally {
    threadLoading = false;
  }
  // Fill-from-bottom: keep prepending older pages until content overflows.
  if (fetched && threadOffset < threadTotal) {
    const body = $("thread-body");
    if (body.scrollHeight <= body.clientHeight + 1) await loadThreadPage(false);
  }
}

const contactsByKey = new Map();
function contactName(instance, phone) {
  return contactsByKey.get(`${instance}|${phone}`) || "";
}
async function loadContacts() {
  try {
    const data = await api("/contacts");
    contactsByKey.clear();
    for (const c of data.contacts || []) contactsByKey.set(`${c.instance_id}|${c.number}`, c.name || "");
  } catch (err) { /* contact labels are best-effort */ }
}

function convRow(instance, phone) {
  return [...document.querySelectorAll(".conv")].find((el) => el.dataset.key === `${instance}|${phone}`) || null;
}

function setConvRowUnread(btn, unread, count) {
  if (!btn) return;
  btn.classList.toggle("is-unread", unread);
  const old = btn.querySelector(".unread");
  if (old) old.remove();
  if (unread && count) {
    const s = document.createElement("span");
    s.className = "unread";
    s.textContent = count;
    btn.appendChild(s);
  }
}

function adjustBadge(delta) {
  const badge = $("unread-badge");
  const cur = Number(badge.textContent || 0);
  const next = Math.max(0, (Number.isFinite(cur) ? cur : 0) + delta);
  badge.textContent = next;
  badge.hidden = next === 0;
}

async function refreshUnreadBadge() {
  try {
    const data = await api("/conversations?limit=1");
    const total = data.unread_total ?? 0;
    const badge = $("unread-badge");
    badge.textContent = total;
    badge.hidden = total === 0;
  } catch (_) { /* keep the current badge */ }
}

let threadReadUpTo = null; // watermark: newest message id when the active thread was first opened
async function markThreadRead(instance, phone, upToMessageId) {
  const btn = convRow(instance, phone);
  const badgeEl = btn ? btn.querySelector(".unread") : null;
  const prevUnread = badgeEl ? Number(badgeEl.textContent || 0) : 0;
  // Optimistic local thin + badge decrease; the server response below is
  // the source of truth and restores bold if it still reports unread.
  if (btn && prevUnread) {
    setConvRowUnread(btn, false, 0);
    adjustBadge(-prevUnread);
  }
  try {
    const body = { instance, phone };
    if (upToMessageId != null) body.up_to_message_id = upToMessageId;
    await api("/conversations/read", { method: "POST", body: JSON.stringify(body) });
    const q = new URLSearchParams({ instance, phone, limit: "1" });
    const data = await api(`/conversations?${q}`);
    const server = (data.conversations || [])[0];
    const serverUnread = server ? Number(server.unread || 0) : 0;
    if (serverUnread > 0) setConvRowUnread(convRow(instance, phone), true, serverUnread);
    await refreshUnreadBadge();
  } catch (_) {
    if (btn && prevUnread) setConvRowUnread(btn, true, prevUnread);
    await refreshUnreadBadge();
  }
}

async function openThread(instance, phone) {
  drafts[composeKey()] = $("compose-text").value;
  const switching = !activeThread || activeThread.instance !== instance || activeThread.phone !== phone;
  activeThread = { instance, phone };
  document.querySelectorAll(".conv").forEach((el) => {
    el.classList.toggle("active", el.dataset.key === `${instance}|${phone}`);
  });
  $("thread-head-text").textContent = `${phone} · via ${instance}`;
  $("thread-head").classList.remove("muted");
  $("thread-close").hidden = false;
  const to = $("compose-to");
  to.value = phone;
  const sel = $("compose-instance");
  sel.value = instance;
  $("compose-form").classList.add("reply-mode");
  $("compose-text").value = drafts[composeKey()] || "";
  $("compose-text").style.height = "auto";
  $("compose-text").dispatchEvent(new Event("input"));
  try { await loadThreadPage(true); } catch (err) { toast(err.message); }
  if (switching) {
    // Read watermark: newest message loaded at first open. Arrivals after
    // this (even if a same-thread reload/re-click shows them) stay unread
    // until the user leaves and re-opens the conversation.
    threadReadUpTo = threadMsgs.length ? threadMsgs[threadMsgs.length - 1].id : null;
  }
  markThreadRead(instance, phone, threadReadUpTo);
}

function closeThread() {
  drafts[composeKey()] = $("compose-text").value;
  activeThread = null;
  threadReadUpTo = null;
  selectedMsg = null;
  threadMsgs = []; threadOffset = 0; threadTotal = 0;
  hideDetail();
  document.querySelectorAll(".conv").forEach((el) => el.classList.remove("active"));
  $("thread-head-text").textContent = "Nothing selected";
  $("thread-head").classList.add("muted");
  $("thread-close").hidden = true;
  $("thread-body").innerHTML = `<p class="muted">Nothing selected</p>`;
  $("compose-form").classList.remove("reply-mode");
  $("compose-to").value = "";
  $("compose-text").value = "";
  $("compose-text").style.height = "auto";
  $("compose-text").dispatchEvent(new Event("input"));
}

function startNewMessage() {
  drafts[composeKey()] = $("compose-text").value;
  activeThread = null;
  threadReadUpTo = null;
  selectedMsg = null;
  threadMsgs = []; threadOffset = 0; threadTotal = 0;
  document.querySelectorAll(".conv").forEach((el) => el.classList.remove("active"));
  $("thread-head-text").textContent = "New message";
  $("thread-close").hidden = true;
  $("thread-body").innerHTML = `<p class="muted">Pick a modem and enter a number.</p>`;
  hideDetail();
  const to = $("compose-to");
  to.value = ""; to.readOnly = false;
  $("compose-instance").disabled = false;
  $("compose-form").classList.remove("reply-mode");
  $("compose-text").value = drafts[composeKey()] || "";
  $("compose-text").style.height = "auto";
  $("compose-text").dispatchEvent(new Event("input"));
  $("compose-text").focus();
}

function hideDetail() {
  $("msg-detail").hidden = true;
  selectedMsg = null;
  document.querySelectorAll(".bubble.selected").forEach((el) => el.classList.remove("selected"));
}

async function selectMessage(id) {
  selectedMsg = id;
  document.querySelectorAll(".bubble").forEach((el) => el.classList.toggle("selected", Number(el.dataset.msg) === id));
  try {
    const msg = await api(`/messages/${id}`);
    $("detail-meta").textContent =
      `${msg.instance_id} · ${msg.box} · modem idx ${msg.modem_index} · ${msg.modem_date || ""} · read:${msg.read} · on-modem:${msg.present_on_modem}`;
    $("detail-content").textContent = msg.content;
    const raw = $("msg-raw");
    raw.hidden = true; raw.textContent = "";
    $("msg-detail").hidden = false;
    $("detail-raw-btn").onclick = async () => {
      const full = await api(`/messages/${id}?raw=true`);
      raw.textContent = JSON.stringify({ raw_element: full.raw_element, raw_capture: full.raw_capture }, null, 2);
      raw.hidden = false;
    };
    $("detail-delete-btn").onclick = async () => {
      const res = await api(`/messages/${id}/delete-modem-copy`, { method: "POST", body: "{}" });
      toast(`Delete queued (#${res.command_id}).`);
      hideDetail();
      if (activeThread) await loadThreadPage(true);
    };
  } catch (err) { toast(err.message); }
}

async function pollCommand(commandId, label) {
  for (let i = 0; i < 60; i++) {
    const cmd = await api(`/commands/${commandId}`);
    if (["success", "error", "unsupported"].includes(cmd.status)) {
      toast(`${label} command ${cmd.id}: ${cmd.status}`);
      return cmd;
    }
    await new Promise((r) => setTimeout(r, 2000));
  }
  toast(`${label} #${commandId} still running.`);
  return null;
}

/* ---------------- USSD ---------------- */
function ussdLogLine(html, cls = "") {
  const log = $("ussd-log-lines");
  if (log.querySelector(".muted")) log.innerHTML = "";
  const p = document.createElement("p");
  if (cls) p.className = cls;
  p.innerHTML = html;
  log.appendChild(p);
  log.scrollTop = log.scrollHeight;
}

let ussdClosed = false;
let pendingEchoes = [];
let serverReplyCounted = 0;
let ussdEchoRunId = null;
let ussdSpinnerOn = false;
function setUssdSpinner(on) {
  ussdSpinnerOn = on;
  const el = $("ussd-spinner-line");
  if (el) el.hidden = !on;
}

async function pollUssdRun(runId) {
  clearTimeout(ussdTimer);
  if (ussdEchoRunId !== runId) {
    ussdEchoRunId = runId;
    pendingEchoes = [];
    serverReplyCounted = 0;
  }
  const startedAt = Date.now();
  let sawRunning = false;
  let baseSteps = null;
  const tick = async () => {
    try {
      const run = await api(`/ussd/${runId}`);
      // Drop optimistic echoes the server has now recorded, matched by
      // count (FIFO), not text: re-sending the same reply text ("1" again)
      // must not drop the new echo against an older identical reply step.
      const replyCount = (run.steps || []).filter((s) => s.type === "reply").length;
      const newReplies = replyCount - serverReplyCounted;
      if (newReplies > 0) {
        pendingEchoes.splice(0, Math.min(newReplies, pendingEchoes.length));
        serverReplyCounted = replyCount;
      }
      const steps = run.steps || [];
      if (baseSteps === null) baseSteps = steps.length;
      if (run.status === "running") sawRunning = true;
      const terminal = ["released", "error", "timeout"].includes(run.status);
      const resultArrived = run.status === "success" && (sawRunning || steps.length > baseSteps);
      if (resultArrived || terminal) setUssdSpinner(false);
      const log = $("ussd-log-lines");
      let lastFinalIdx = -1;
      steps.forEach((s, i) => {
        if (s.type === "result" && run.final_text && s.text === run.final_text) lastFinalIdx = i;
      });
      log.innerHTML = `<p class="sys">run ${run.id} · ${esc(run.instance_id)} · status ${esc(run.status)}</p>` +
        steps.map((s, i) => {
          if (i === lastFinalIdx) return `<p class="final">${esc(s.text)}</p>`;
          const cls = s.type === "final" ? "final" : s.type === "error" ? "err" : s.type === "send" ? "you" : "sys";
          return `<p class="${cls}">${esc(s.type)}: ${esc(s.text)}</p>`;
        }).join("") +
        pendingEchoes.map((t) => `<p class="sys">reply: ${esc(t)}</p>`).join("") +
        (["error", "timeout"].includes(run.status) && run.error_detail ? `<p class="err">error: ${esc(run.error_detail)}</p>` : "");
      $("ussd-log").scrollTop = $("ussd-log").scrollHeight;
      // Preemptive reply: visible from submit until release/terminal,
      // not gated on the polled status (queued/running/success all show).
      $("ussd-reply-form").hidden = ussdClosed || terminal;
      // After a reply/release submit the run still shows the old "success"
      // snapshot until the poller picks the command up (seconds). Keep
      // polling through that window or the display freezes one step behind.
      const pendingFlip = run.status === "success" && !sawRunning && Date.now() - startedAt < 30000;
      if (run.status === "queued" || run.status === "running" || pendingFlip) ussdTimer = setTimeout(tick, 1000);
    } catch (_) {
      if (Date.now() - startedAt < 30000) ussdTimer = setTimeout(tick, 1000);
    }
  };
  tick();
}

/* ---------------- STK ---------------- */
let stkSessionId = null;
let stkSessionTimer = null;
let stkBusy = false;
let stkBusyUpdatedAt = null;
let stkLastUpdatedAt = null;
let stkSessionResumed = false;

function setStkSpinner(on) { const el = $("stk-spinner-line"); if (el) el.hidden = !on; }
function stkMarkBusy() { stkBusy = true; stkBusyUpdatedAt = stkLastUpdatedAt; setStkSpinner(true); }

async function stkSessionAction(action, extra = {}) {
  if (!stkSessionId) return;
  stkMarkBusy();
  try {
    await api(`/stk/session/${stkSessionId}/action`, { method: "POST", body: JSON.stringify({ action, ...extra }) });
  } catch (err) { stkBusy = false; setStkSpinner(false); toast(err.message); }
}

function renderStkSession(session) {
  if (stkBusy && session.updated_at !== stkBusyUpdatedAt) stkBusy = false;
  stkLastUpdatedAt = session.updated_at;
  setStkSpinner(stkBusy || session.kind === "starting");
  $("stk-steps").hidden = false;
  $("stk-session-console").hidden = false;
  $("stk-session-title").textContent = session.title || "Menu";
  const pill = $("stk-session-pill");
  pill.hidden = false;
  pill.textContent = session.status + (session.status === "error" && session.error_detail ? " · " + session.error_detail : "");
  const itemsEl = $("stk-session-items");
  itemsEl.innerHTML = session.kind === "menu" && session.status === "active"
    ? (session.items || []).map((name, i) => `<button type="button" class="stk-menu-btn" data-idx="${i + 1}">${i + 1}. ${esc(name)}</button>`).join("") || `<p class="muted">Empty menu.</p>`
    : "";
  itemsEl.querySelectorAll(".stk-menu-btn").forEach((btn) => {
    btn.onclick = () => stkSessionAction("select", { index: Number(btn.dataset.idx) });
  });
  const prompt = $("stk-session-prompt");
  prompt.textContent = session.prompt_text || (session.status === "error" && session.error_detail ? "Error: " + session.error_detail : "");
  prompt.hidden = !prompt.textContent;
  $("stk-session-input-row").hidden = session.kind !== "input" || session.status !== "active";
  $("stk-session-display-row").hidden = session.kind !== "display" || session.status !== "active";
  $("stk-session-back").hidden = !session.can_back || session.status !== "active";
  $("stk-session-end").hidden = session.status !== "active";
  const steps = session.transcript || [];
  $("stk-steps-lines").innerHTML = `<div class="cardhead"><h2>Session ${session.id}</h2><span class="pill">${esc(session.status)}</span></div>` +
    (steps.map((s) => {
      const items = (s.items || []).map((item, i) => `<span class="stk-item-text">${i + 1}. ${esc(item)}</span>`).join("");
      return `<div class="stk-step"><b>#${esc(s.seq)} ${esc(s.cmd_type_name || s.cmd_type || "")}</b> — ${esc(s.text || "")}${items ? `<div class="stk-items">${items}</div>` : ""}</div>`;
    }).join("") || `<p class="muted">No steps yet.</p>`) +
    `<p class="muted tiny">Blocked commands end the session.</p>`;
}

async function pollStkSessionTick() {
  if (!stkSessionId) return;
  try {
    const session = await api(`/stk/session/${stkSessionId}`);
    renderStkSession(session);
    if (session.status === "active") stkSessionTimer = setTimeout(pollStkSessionTick, 2000);
  } catch (_) {
    stkSessionTimer = setTimeout(pollStkSessionTick, 3000);
  }
}

function startStkSessionPolling() {
  clearTimeout(stkSessionTimer);
  pollStkSessionTick();
}

async function startStkSession() {
  stkMarkBusy();
  const res = await api("/stk/session/start", { method: "POST", body: JSON.stringify({ instance: $("stk-instance").value }) });
  stkSessionId = res.session_id;
  $("stk-steps").hidden = false;
  startStkSessionPolling();
}

async function resumeStkSession() {
  try {
    const session = await api(`/stk/session/latest?instance=${encodeURIComponent($("stk-instance").value)}`);
    stkSessionId = session.id;
    stkLastUpdatedAt = session.updated_at;
    renderStkSession(session);
    if (session.status === "active") startStkSessionPolling();
    else setStkSpinner(false);
  } catch (_) { /* no session yet for this modem */ }
}

/* ---------------- Status ---------------- */
function dsRow(label, v) {
  return v ? `<div><span>${esc(label)}</span><b>${esc(v)}</b></div>` : "";
}

async function loadStatus() {
  const health = await api("/health");
  const byId = new Map((health.modems || []).map((m) => [m.id, m]));
  let backupTs = null;
  try { backupTs = parseMetrics(await apiText("/metrics"))("modem_backup_last_success_timestamp_seconds", {}); } catch (_) { /* optional */ }
  const samplesById = new Map();
  await Promise.all(instances.map(async (inst) => {
    try {
      const since = Math.floor(Date.now() / 1000) - 3600;
      const data = await api(`/modems/${encodeURIComponent(inst.id)}/signal?since=${since}&limit=50`);
      const arr = data.samples || [];
      if (arr.length) samplesById.set(inst.id, arr[arr.length - 1]);
    } catch (_) { /* cell rows omitted */ }
  }));
  $("status-bodies").innerHTML = (backupTs ? `<p class="muted backup-line">Last backup ${fmtTime(backupTs)}</p>` : "") + instances.map((inst) => {
    const h = byId.get(inst.id) || {};
    const sample = samplesById.get(inst.id) || null;
    const cidNum = sample?.cell_id != null ? Number(sample.cell_id) : NaN;
    return `<div class="card">
      <div class="cardhead"><h2>${esc(inst.id)}</h2><span class="pill">${inst.up ? '<span class="ok-dot"></span> up' : '<span class="ok-dot down"></span> down'}</span></div>
      <div class="kv">
        <div><span>Brand / model</span><b>${esc(inst.brand)}${inst.model ? " · " + esc(inst.model) : ""}</b></div>
        <div><span>Firmware</span><b>${esc(inst.firmware || "—")}</b></div>
        ${inst.device_state?.carrier_full || inst.device_state?.carrier_short ? `<div><span>Carrier</span><b>${esc(inst.device_state.carrier_full || inst.device_state.carrier_short)}</b></div>` : ""}
        ${dsRow("Serial", inst.device_state?.serial_number)}
        ${dsRow("IMEI", inst.device_state?.imei)}
        ${dsRow("IMSI", inst.device_state?.imsi)}
        ${dsRow("ICCID", inst.device_state?.iccid)}
        ${sample?.cell_id ? `<div><span>Cell ID</span><b>${esc(sample.cell_id)}${Number.isFinite(cidNum) ? ` (0x${cidNum.toString(16).toUpperCase()})` : ""}</b></div>` : ""}
        ${Number.isFinite(cidNum) ? `<div><span>eNB / Cell</span><b>${Math.floor(cidNum / 256)} / ${cidNum % 256}</b></div>` : ""}
        ${dsRow("PCI", sample?.pci)}
        ${dsRow("Band", sample?.band)}
        ${dsRow("Hardware", inst.device_state?.hardware_version)}
        ${dsRow("WAN IP", inst.device_state?.wan_ip)}
        ${dsRow("WAN IPv6", inst.device_state?.wan_ipv6)}
        ${inst.device_state?.dataswitch_enabled != null ? `<div><span>Mobile data</span><b>${inst.device_state.dataswitch_enabled ? "On" : "Off"}</b></div>` : ""}
        ${inst.device_state?.sms_storage_full === 1 ? `<div><span>SMS storage</span><b>Full</b></div>` : ""}
        <div><span>Last poll</span><b>${fmtTime(inst.last_poll_at ?? h.last_poll_at)}</b></div>
        <div><span>Last error</span><b>${esc(h.last_error || "—")}</b></div>
      </div></div>`;
  }).join("") || `<p class="muted">No modems configured.</p>`;
}

/* ---------------- Navigation / wiring ---------------- */
async function switchTab(name) {
  document.querySelectorAll(".nav-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  document.querySelectorAll(".tab").forEach((s) => { s.hidden = s.id !== `tab-${name}`; });
  if (name === "dashboard") await loadDashboard();
  if (name === "status") await loadStatus();
  if (name === "messages") {
    await loadContacts();
    await loadConversations(true);
    if (activeThread) await loadThreadPage(true);
  }
  if (name === "stk" && !stkSessionResumed) {
    stkSessionResumed = true;
    resumeStkSession();
  }
}

async function refreshInstances() {
  const data = await api("/modems");
  instances = data.modems;
  fillInstanceSelects();
}

async function loadAll() {
  await refreshInstances();
  await loadDashboard();
  await loadConversations(true);
}

function wireEvents() {
  document.querySelectorAll(".nav-btn").forEach((btn) => { btn.onclick = () => switchTab(btn.dataset.tab); });
  $("logout-btn").onclick = async () => {
    await api("/auth/logout", { method: "POST", body: "{}" }).catch(() => {});
    showLogin();
  };
  $("login-form").onsubmit = async (ev) => {
    ev.preventDefault();
    try {
      await api("/auth/login", { method: "POST", body: JSON.stringify({ token: $("login-token").value }) });
      $("login-token").value = "";
      $("login-error").textContent = "";
      showApp();
      await loadAll();
    } catch (err) { $("login-error").textContent = err.message; }
  };
  let searchTimer = null;
  $("msg-search").addEventListener("input", (e) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(async () => {
      convQuery = e.target.value.trim();
      try { await loadConversations(true); } catch (err) { toast(err.message); }
    }, 300);
  });
  $("conv-list").addEventListener("scroll", () => {
    const el = $("conv-list");
    if (el.scrollTop + el.clientHeight >= el.scrollHeight - 40) {
      loadConversations(false).catch((err) => toast(err.message));
    }
  });
  $("thread-body").addEventListener("scroll", () => {
    const el = $("thread-body");
    if (el.scrollTop <= 40 && threadOffset < threadTotal) {
      loadThreadPage(false).catch((err) => toast(err.message));
    }
  });
  $("conv-new").onclick = startNewMessage;
  $("detail-close").onclick = () => hideDetail();
  $("thread-close").onclick = () => closeThread();
  $("msg-refresh").onclick = async () => {
    const btn = $("msg-refresh");
    btn.disabled = true;
    btn.classList.add("spinning");
    try {
      const res = await api("/modems/poll-now", { method: "POST", body: "{}" });
      for (const c of res.commands || []) await pollCommand(c.command_id, "Poll");
    } catch (err) { toast(err.message); }
    try {
      await loadContacts();
      await loadConversations(true);
      if (activeThread) await loadThreadPage(true);
    } catch (err) { toast(err.message); }
    btn.disabled = false;
    btn.classList.remove("spinning");
  };
  $("conv-filter-instance").onchange = async (e) => {
    convFilterInstance = e.target.value;
    try { await loadConversations(true); } catch (err) { toast(err.message); }
  };
  const composeText = $("compose-text");
  composeText.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      $("compose-form").requestSubmit();
    }
  });
  composeText.addEventListener("input", () => {
    composeText.style.height = "auto";
    // scrollHeight excludes borders; height is border-box, so add them back
    // or the content area ends up shorter than the content (false overflow).
    const borders = composeText.offsetHeight - composeText.clientHeight;
    composeText.style.height = `${composeText.scrollHeight + borders}px`;
    composeText.classList.toggle(
      "scrollable", composeText.scrollHeight > composeText.clientHeight + 2
    );
  });
  $("compose-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const message = $("compose-text").value.trim();
    const draftKey = composeKey();
    if (!message) return;
    const instance = activeThread ? activeThread.instance : $("compose-instance").value;
    const to = activeThread ? activeThread.phone : $("compose-to").value.trim();
    if (!instance || !to) { toast("Pick a modem and a number first."); return; }
    try {
      const res = await api("/sms/send", {
        method: "POST",
        body: JSON.stringify({
          instance, to, message,
          idempotency_key: `ui-${Date.now()}-${Math.floor(Math.random() * 1e6)}`,
        }),
      });
      $("compose-text").value = "";
      $("compose-text").style.height = "auto";
      $("compose-text").classList.remove("scrollable");
      delete drafts[draftKey];
      toast(`Queued (#${res.command_id}).`);
      await pollCommand(res.command_id, "Send");
      await loadConversations(true);
      if (activeThread) await loadThreadPage(true);
      await loadDashboard();
    } catch (err) { toast(err.message); }
  };
  $("ussd-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const code = $("ussd-code").value.trim();
    if (!code) return;
    try {
      const res = await api("/ussd", {
        method: "POST",
        body: JSON.stringify({ instance: $("ussd-instance").value, code }),
      });
      activeUssdRun = res.run_id;
      $("ussd-log-lines").innerHTML = "";
      ussdLogLine(`→ USSD <span class="you">${esc(code)}</span> via ${esc($("ussd-instance").value)}`, "you");
      ussdClosed = false;
      pendingEchoes = [];
      $("ussd-reply-form").hidden = false;
      setUssdSpinner(true);
      await pollUssdRun(activeUssdRun);
    } catch (err) { toast(err.message); }
  };
  $("ussd-reply-form").onsubmit = async (ev) => {
    ev.preventDefault();
    if (!activeUssdRun) return;
    const text = $("ussd-reply-text").value;
    $("ussd-reply-text").value = "";
    pendingEchoes.push(text);
    ussdLogLine(`reply: ${esc(text)}`, "sys");
    setUssdSpinner(true);
    try {
      setUssdSpinner(true);
      await api(`/ussd/${activeUssdRun}/reply`, { method: "POST", body: JSON.stringify({ text }) });
      await pollUssdRun(activeUssdRun);
    } catch (err) { toast(err.message); }
  };
  $("ussd-release").onclick = async () => {
    if (!activeUssdRun) return;
    ussdClosed = true;
    pendingEchoes = [];
    $("ussd-reply-form").hidden = true;
    setUssdSpinner(false);
    try {
      await api(`/ussd/${activeUssdRun}/release`, { method: "POST", body: "{}" });
      await pollUssdRun(activeUssdRun);
    } catch (err) { toast(err.message); }
  };
  $("stk-session-start").onclick = async () => {
    try { await startStkSession(); } catch (err) { stkBusy = false; setStkSpinner(false); toast(err.message); }
  };
  $("stk-session-end").onclick = async () => {
    if (!stkSessionId) return;
    stkMarkBusy();
    try {
      await api(`/stk/session/${stkSessionId}/end`, { method: "POST", body: JSON.stringify({}) });
    } catch (err) { stkBusy = false; setStkSpinner(false); toast(err.message); }
  };
  $("stk-session-ok").onclick = () => stkSessionAction("ok");
  $("stk-session-cancel").onclick = () => stkSessionAction("cancel");
  $("stk-session-back").onclick = () => stkSessionAction("back");
  $("stk-session-input-send").onclick = async () => {
    const v = $("stk-session-input").value;
    $("stk-session-input").value = "";
    await stkSessionAction("input", { text: v });
  };
  $("stk-session-input").addEventListener("keydown", (e) => { if (e.key === "Enter") $("stk-session-input-send").click(); });
  $("stk-instance").onchange = async () => {
    stkSessionId = null;
    stkBusy = false;
    setStkSpinner(false);
    clearTimeout(stkSessionTimer);
    $("stk-session-console").hidden = true;
    $("stk-session-end").hidden = true;
    $("stk-session-pill").hidden = true;
    $("stk-steps").hidden = true;
    stkSessionResumed = false;
    if (!$("tab-stk").hidden) await resumeStkSession();
  };
}

(async function boot() {
  if (window.lucide) lucide.createIcons({ attrs: { width: 16, height: 16, "stroke-width": 1.8 } });
  wireEvents();
  try {
    await loadAll();
    showApp();
  } catch (_) {
    showLogin();
  }
})();
