/* modem-manager UI: vanilla JS API client only (docs/04, D14).
   The browser never talks to a modem; every action goes through the REST API. */
"use strict";

const $ = (id) => document.getElementById(id);
let instances = [];
let activeUssdRun = null;
let pollTimer = null;
let messageOffset = 0;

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

function esc(text) {
  return String(text ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function fmtTime(epoch) {
  if (!epoch) return "—";
  return new Date(epoch * 1000).toLocaleString();
}

function showApp() {
  $("login-view").hidden = true;
  $("app-view").hidden = false;
  $("main-nav").hidden = false;
}

function showLogin(message) {
  $("login-view").hidden = false;
  $("app-view").hidden = true;
  $("main-nav").hidden = true;
  if (message) $("login-error").textContent = message;
}

function fillInstanceSelects() {
  for (const id of ["ms-instance", "send-instance", "ussd-instance", "stk-instance"]) {
    const select = $(id);
    const current = select.value;
    select.innerHTML = id === "ms-instance" ? '<option value="">all instances</option>' : "";
    for (const inst of instances) {
      const opt = document.createElement("option");
      opt.value = inst.id;
      opt.textContent = `${inst.id} (${inst.brand}${inst.model ? " " + inst.model : ""})`;
      select.appendChild(opt);
    }
    if (current) select.value = current;
  }
}

async function loadDashboard() {
  const cards = $("dashboard-cards");
  cards.innerHTML = "";
  for (const inst of instances) {
    const card = document.createElement("div");
    card.className = "card";
    card.innerHTML = `<h3>${esc(inst.id)}</h3><p>model: ${esc(inst.model || "—")}<br>
      firmware: ${esc(inst.firmware || "—")}<br>up: ${inst.up ? "yes" : "no"}<br>
      last poll: ${fmtTime(inst.last_poll_at)}</p><p class="signal">loading signal…</p>`;
    cards.appendChild(card);
    try {
      const since = Math.floor(Date.now() / 1000) - 3600;
      const data = await api(`/modems/${encodeURIComponent(inst.id)}/signal?since=${since}&limit=5`);
      const last = data.samples[data.samples.length - 1];
      const el = card.querySelector(".signal");
      el.textContent = last
        ? `RSRP ${last.rsrp_dbm ?? "—"} dBm · RSRQ ${last.rsrq_db ?? "—"} dB · SINR ${last.sinr_db ?? "—"} dB · bars ${last.signal_bars ?? "—"} · ${last.network_type ?? ""}`
        : "no signal sample yet";
    } catch (_) { /* keep card readable */ }
  }
}

async function runMessageSearch(ev, append = false) {
  if (ev) ev.preventDefault();
  if (!append) messageOffset = 0;
  const params = new URLSearchParams();
  const set = (k, v) => { if (v) params.set(k, v); };
  set("instance", $("ms-instance").value);
  set("phone", $("ms-phone").value.trim());
  set("box", $("ms-box").value);
  set("q", $("ms-q").value.trim());
  params.set("limit", "100");
  params.set("offset", String(messageOffset));
  const data = await api(`/messages?${params}`);
  const list = $("message-list");
  if (!append) list.innerHTML = `<p>${data.total} message(s)</p>`;
  messageOffset += data.messages.length;
  $("ms-more").hidden = messageOffset >= data.total;
  for (const msg of data.messages) {
    const row = document.createElement("button");
    row.className = "message-row";
    row.textContent = `${msg.read ? "✓" : "●"} ${msg.modem_date} ${msg.phone} — ${msg.content.slice(0, 80)}`;
    row.onclick = () => showMessageDetail(msg.id);
    list.appendChild(row);
  }
}

async function showMessageDetail(id) {
  const msg = await api(`/messages/${id}`);
  const detail = $("message-detail");
  detail.innerHTML = `<h3>Message ${esc(msg.modem_index)} (${esc(msg.box)})</h3>
    <p>from/to: ${esc(msg.phone)}<br>modem date: ${esc(msg.modem_date)}<br>
    read: ${msg.read} · on modem: ${msg.present_on_modem}</p>
    <pre>${esc(msg.content)}</pre>
    <button id="raw-btn">Show raw capture</button><pre id="raw-out"></pre>
    <button id="delete-btn">Delete modem copy</button>`;
  $("raw-btn").onclick = async () => {
    const raw = await api(`/messages/${id}?raw=true`);
    $("raw-out").textContent = JSON.stringify(
      { raw_element: raw.raw_element, raw_capture: raw.raw_capture }, null, 2);
  };
  $("delete-btn").onclick = async () => {
    const res = await api(`/messages/${id}/delete-modem-copy`, { method: "POST", body: "{}" });
    detail.insertAdjacentHTML("beforeend", `<p>delete queued as command ${res.command_id}</p>`);
  };
}

async function pollCommand(commandId, statusEl) {
  for (let i = 0; i < 60; i++) {
    const cmd = await api(`/commands/${commandId}`);
    statusEl.textContent = `command ${cmd.id}: ${cmd.status}`;
    if (["success", "error", "unsupported"].includes(cmd.status)) return cmd;
    await new Promise((r) => setTimeout(r, 2000));
  }
  statusEl.textContent = "command still pending…";
  return null;
}

async function pollUssdRun(runId) {
  clearTimeout(pollTimer);
  const tick = async () => {
    try {
      const run = await api(`/ussd/${runId}`);
      const transcript = $("ussd-transcript");
      transcript.innerHTML = `<p>run ${run.id} · ${esc(run.status)}</p>` +
        run.steps.map((s) => `<div><b>${esc(s.type)}</b>: <pre>${esc(s.text)}</pre></div>`).join("") +
        (run.final_text ? `<pre>${esc(run.final_text)}</pre>` : "");
      $("ussd-reply-form").hidden = run.status !== "running";
      if (run.status === "running") pollTimer = setTimeout(tick, 3000);
    } catch (_) { /* transient */ }
  };
  tick();
}

async function pollStkRun(runId) {
  clearTimeout(pollTimer);
  const tick = async () => {
    try {
      const run = await api(`/stk/${runId}`);
      const stepsHtml = run.steps.map((s) => {
        const items = (s.items || []).map((item, i) =>
          ` <button class="stk-item" data-value="${esc(item)}">${i + 1}. ${esc(item)}</button>`).join("");
        return `<tr><td>${s.seq}</td><td>${esc(s.cmd_type_name)} (${s.cmd_type ?? "—"})</td>
          <td>${esc(s.text)}${items}</td><td>${esc(JSON.stringify(s.response_sent))}</td></tr>`;
      }).join("");
      $("stk-result").innerHTML = `<p>run ${run.id} · ${esc(run.status)} ${esc(run.error_detail || "")}</p>
        <table><tr><th>#</th><th>command</th><th>text / items</th><th>response sent</th></tr>${stepsHtml}</table>`;
      document.querySelectorAll(".stk-item").forEach((btn) => {
        btn.onclick = () => appendStkSelect(btn.dataset.value);
      });
      if (run.status === "pending" || run.status === "running") {
        pollTimer = setTimeout(tick, 3000);
      }
    } catch (_) { /* transient */ }
  };
  tick();
}

function appendStkSelect(value) {
  let script = [];
  try { script = JSON.parse($("stk-script").value || "[]"); } catch (_) { script = []; }
  script.push({ action: "select", value });
  $("stk-script").value = JSON.stringify(script, null, 2);
}

async function loadStatus() {
  const health = await api("/health");
  $("status-body").innerHTML = health.modems.map((m) =>
    `<div class="card"><h3>${esc(m.id)}</h3><p>up: ${m.up}<br>last poll: ${fmtTime(m.last_poll_at)}<br>last error: ${esc(m.last_error || "—")}</p></div>`
  ).join("");
}

async function refreshInstances() {
  const data = await api("/modems");
  instances = data.modems;
  fillInstanceSelects();
}

function wireEvents() {
  document.querySelectorAll("#main-nav [data-tab]").forEach((btn) => {
    btn.onclick = async () => {
      document.querySelectorAll("#main-nav [data-tab]").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      document.querySelectorAll(".tab").forEach((s) => { s.hidden = true; });
      $(`tab-${btn.dataset.tab}`).hidden = false;
      if (btn.dataset.tab === "dashboard") await loadDashboard();
      if (btn.dataset.tab === "status") await loadStatus();
    };
  });
  $("logout-btn").onclick = async () => {
    await api("/auth/logout", { method: "POST", body: "{}" }).catch(() => {});
    showLogin();
  };
  $("login-form").onsubmit = async (ev) => {
    ev.preventDefault();
    try {
      await api("/auth/login", {
        method: "POST",
        body: JSON.stringify({ token: $("login-token").value }),
      });
      $("login-token").value = "";
      $("login-error").textContent = "";
      showApp();
      await refreshInstances();
      await loadDashboard();
    } catch (err) {
      $("login-error").textContent = err.message;
    }
  };
  $("message-search").onsubmit = runMessageSearch;
  $("ms-more").onclick = () => runMessageSearch(null, true);
  $("send-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const to = $("send-to").value.split(",").map((s) => s.trim()).filter(Boolean);
    const res = await api("/sms/send", {
      method: "POST",
      body: JSON.stringify({
        instance: $("send-instance").value,
        to: to.length === 1 ? to[0] : to,
        message: $("send-message").value,
      }),
    });
    await pollCommand(res.command_id, $("send-status"));
  };
  $("ussd-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const res = await api("/ussd", {
      method: "POST",
      body: JSON.stringify({
        instance: $("ussd-instance").value,
        code: $("ussd-code").value,
      }),
    });
    activeUssdRun = res.run_id;
    $("ussd-reply-form").hidden = false;
    pollUssdRun(activeUssdRun);
  };
  $("ussd-reply-form").onsubmit = async (ev) => {
    ev.preventDefault();
    if (!activeUssdRun) return;
    await api(`/ussd/${activeUssdRun}/reply`, {
      method: "POST",
      body: JSON.stringify({ text: $("ussd-reply-text").value }),
    });
    pollUssdRun(activeUssdRun);
  };
  $("ussd-release-btn").onclick = async () => {
    if (!activeUssdRun) return;
    await api(`/ussd/${activeUssdRun}/release`, { method: "POST", body: "{}" });
    pollUssdRun(activeUssdRun);
  };
  $("stk-form").onsubmit = async (ev) => {
    ev.preventDefault();
    let script;
    try { script = JSON.parse($("stk-script").value || "[]"); }
    catch (_) { $("stk-result").textContent = "script is not valid JSON"; return; }
    const res = await api("/stk/run", {
      method: "POST",
      body: JSON.stringify({ instance: $("stk-instance").value, script }),
    });
    pollStkRun(res.run_id);
  };
}

(async function boot() {
  wireEvents();
  try {
    await refreshInstances();
    showApp();
    await loadDashboard();
  } catch (_) {
    showLogin();
  }
})();
