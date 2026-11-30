"use strict";
/* lightnet web UI - plain JS, no external dependencies (the lighting network has no internet). */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const S = {
  status: null, devices: [], settings: null,
  events: [], lastEvent: 0,
  page: null, timer: null,
  sel: new Set(),
  filter: { q: "", tags: new Set(), lease: false },
  sort: { key: "ip", dir: 1 },
  logFilter: { source: "", q: "", debug: false },
  ping: {},  // device id -> {state: "busy"|status, text, title, ip, time}
  groups: [], groupColors: null,
  groupView: localStorage.getItem("ln.groupView") !== "0",
  collapsed: new Set((() => { try { return JSON.parse(localStorage.getItem("ln.collapsed") || "[]"); } catch (e) { return []; } })()),
};

/* ------------------------------------------------------------------ helpers */

async function api(method, path, data) {
  const opt = { method, headers: {} };
  if (method !== "GET") {
    opt.headers["Content-Type"] = "application/json";
    opt.body = JSON.stringify(data ?? {});
  }
  const r = await fetch(path, opt);
  if (r.status === 401 && path !== "/api/login") {
    showLogin();
    throw new Error("login required");
  }
  let j = null;
  try { j = await r.json(); } catch (e) { /* no body */ }
  if (!r.ok) throw new Error((j && j.error) || r.statusText);
  return j;
}

function toast(msg, kind = "info", ms = 4000) {
  const el = document.createElement("div");
  el.className = "toast " + kind;
  el.textContent = msg;
  $("#toasts").appendChild(el);
  setTimeout(() => el.remove(), kind === "error" ? ms * 2 : ms);
}

function showWarnings(res) {
  (res && res.warnings || []).forEach((w) => toast(w, "warn", 6000));
}

const ipNum = (ip) => (ip || "").split(".").reduce((a, b) => a * 256 + (+b || 0), 0);

function ago(ts) {
  if (!ts) return "—";
  let d = Math.round(Date.now() / 1000 - ts);
  const fut = d < 0; d = Math.abs(d);
  const s = d < 60 ? d + "s" : d < 3600 ? Math.floor(d / 60) + "m" : d < 86400 ? Math.floor(d / 3600) + "h" : Math.floor(d / 86400) + "d";
  return fut ? "in " + s : s + " ago";
}
const fmtTime = (ts) => ts ? new Date(ts * 1000).toLocaleString() : "—";

function fmtDuration(sec) {
  if (sec == null || sec === "") return "";
  sec = +sec;
  const parts = [];
  for (const [u, n] of [["d", 86400], ["h", 3600], ["m", 60], ["s", 1]]) {
    if (sec >= n) { parts.push(Math.floor(sec / n) + u); sec %= n; }
  }
  return parts.join("") || "0s";
}

function parseDuration(text) {
  text = String(text).trim().toLowerCase().replace(/\s+/g, "");
  if (!text) return null;
  if (/^\d+$/.test(text)) return +text;
  const re = /(\d+)([dhms])/g;
  let m, total = 0, used = "";
  while ((m = re.exec(text))) { total += +m[1] * { d: 86400, h: 3600, m: 60, s: 1 }[m[2]]; used += m[0]; }
  if (used !== text) throw new Error("invalid duration '" + text + "' (use e.g. 12h, 30m, 1d12h)");
  return total;
}

const devName = (d) => d.internal_name || d.hostname || d.own_name || d.mac;

/* ------------------------------------------------------------------ login */

function showLogin() {
  stopPolling();
  $("#app").hidden = true;
  $("#login").hidden = false;
  $("#pin").value = "";
  $("#pin").focus();
}

$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("#login-error").textContent = "";
  try {
    await api("POST", "/api/login", { pin: $("#pin").value });
    startApp();
  } catch (err) {
    $("#login-error").textContent = err.message;
    $("#pin").select();
  }
});

$("#logout").addEventListener("click", async () => {
  await api("POST", "/api/logout").catch(() => {});
  showLogin();
});

/* ------------------------------------------------------------------ shutdown / reboot */

$("#power").addEventListener("click", async () => {
  let pw;
  try { pw = await api("GET", "/api/system/power"); } catch (err) { toast(err.message, "error"); return; }
  const live = pw.live;
  openModal(`<div class="modal-head"><h2>Restart or shut down</h2></div>
    <div class="power-opts">
      ${pw.can_restart ? `<div><button class="btn" id="pw-restart">Restart lightnet</button></div>
        <div class="muted small">Restarts only the lightnet program (a few seconds). Use it if something seems stuck.
        DHCP, DNS and the gateway are briefly unavailable; nothing else changes.</div>` : ""}
      ${live ? `<div><button class="btn" id="pw-reboot">Restart Pi</button></div>
        <div class="muted small">Restarts the whole Raspberry Pi (about a minute). Data is saved first.</div>
        <div><button class="btn danger" id="pw-shutdown">Shut down Pi</button></div>
        <div class="muted small">Saves data and switches the Pi off cleanly. Do this before unplugging it, so the SD card is
        not damaged. To switch it on again, unplug and reconnect the power.</div>`
      : `<div></div><div class="muted small">Config-only mode: lightnet does not restart or shut down this computer.</div>`}
    </div>
    ${live ? `<p class="muted small">While lightnet is not running, devices keep their addresses until their lease runs out, but
      new devices get no address, local names (DNS) do not resolve and there is no internet access via the gateway.</p>` : ""}
    <div class="form-actions"><button class="btn" onclick="closeModal()">Cancel</button></div>`);
  const bind = (id, action) => { const b = $(id); if (b) b.onclick = () => powerAction(action, pw.instance); };
  bind("#pw-restart", "restart");
  bind("#pw-reboot", "reboot");
  bind("#pw-shutdown", "shutdown");
});

async function powerAction(action, instance) {
  try { await api("POST", "/api/system/power", { action }); }
  catch (err) { toast(err.message, "error"); return; }
  stopPolling();
  const shutdown = action === "shutdown";
  const title = { shutdown: "Shutting down…", reboot: "Restarting the Pi…", restart: "Restarting lightnet…" }[action];
  const what = { shutdown: "Shutdown", reboot: "Restart", restart: "Restart" }[action];
  openModal(`<div class="modal-head"><h2>${title}</h2></div>
    <p id="pw-info">Saving data and stopping services…</p>
    <p class="muted small" id="pw-time"></p>`);
  const started = Date.now();
  const limit = action === "restart" ? 60000 : 300000;
  let downSince = 0;
  const check = async () => {
    const ctl = new AbortController();
    const t = setTimeout(() => ctl.abort(), 3000);
    try {
      const r = await fetch("/api/system/power", { cache: "no-store", signal: ctl.signal });
      return r.ok ? await r.json() : { instance: "?" };  // e.g. 401: answering, but a new process
    } catch (e) { return null; } finally { clearTimeout(t); }
  };
  const set = (id, html) => { const el = $(id); if (el) el.innerHTML = html; };
  const poll = async () => {
    const st = await check();
    set("#pw-time", `${Math.round((Date.now() - started) / 1000)} s`);
    if (st && st.instance === instance && st.state === "error") {
      set("#pw-info", `<span class="error-text">${what} failed: ${esc(st.error)}</span>`);
      set("#pw-time", "");
      startPolling();
      return;
    }
    if (!st && !downSince) downSince = Date.now();
    if (shutdown) {
      if (downSince && Date.now() - downSince > 15000) {
        set("#pw-info", `<b>The Pi is off.</b> It is safe to unplug it once its green LED has stopped
          flashing (the red one stays on).`);
        set("#pw-time", "");
        return;
      }
      if (downSince) set("#pw-info", "lightnet has stopped. The Pi is finishing its shutdown…");
      else if (Date.now() - started > 90000) {
        set("#pw-info", '<span class="error-text">The server is still running after 90 s. Check the Log page.</span>');
        startPolling();
        return;
      }
    } else {
      if (st && st.instance !== instance) { location.reload(); return; }  // a new process answers: back
      if (downSince) set("#pw-info", action === "reboot" ? "Waiting for the Pi to start again (about a minute)…"
        : "Waiting for lightnet to start again…");
      if (Date.now() - started > limit) {
        set("#pw-info", `<span class="error-text">lightnet did not come back within ${limit / 60000} minute${limit > 60000 ? "s" : ""}.
          ${action === "restart" ? "Check it on the Pi with: journalctl -u lightnet" : ""}</span>`);
        return;
      }
    }
    setTimeout(poll, 1500);
  };
  setTimeout(poll, 1500);
}

/* ------------------------------------------------------------------ polling */

async function refreshCore() {
  const [status, evs] = await Promise.all([
    api("GET", "/api/status"),
    api("GET", "/api/events?since=" + S.lastEvent),
  ]);
  S.status = status;
  if (evs.length) {
    S.events = S.events.concat(evs).slice(-1000);
    S.lastEvent = evs[evs.length - 1].id;
  }
  renderChrome();
}

async function tick() {
  try {
    await refreshCore();
    if (S.page && S.page.refresh) await S.page.refresh();
  } catch (e) {
    if (e.message !== "login required") console.warn(e);
  }
}

function startPolling() { stopPolling(); S.timer = setInterval(tick, 3000); }
function stopPolling() { if (S.timer) clearInterval(S.timer); S.timer = null; }

async function startApp() {
  $("#login").hidden = true;
  $("#app").hidden = false;
  S.events = []; S.lastEvent = 0;
  await refreshCore();
  route();
  startPolling();
}

function renderChrome() {
  const st = S.status;
  if (!st) return;
  const live = st.mode === "live";
  setHTML($("#mode-badge"), (live
    ? '<span class="badge ok">● live</span>'
    : '<span class="badge warn">● config-only</span>')
    + `<div class="muted small" style="margin-top:6px">v${esc(st.version)}${st.update && st.update.local ? " · " + esc(st.update.local) : ""}</div>`);
  let html = live ? "" :
    `<div class="banner warn"><b>Config-only mode.</b> Every change is saved to
     <code>${esc(st.config_dir)}</code>, but DHCP, DNS, the gateway and the network settings are not
     applied on this machine. Copy the config folder to the Pi (or use export/import in Settings) to apply it.</div>`;
  const p = st.network_pending;
  if (p) {
    html += `<div class="banner warn row"><span><b>Network change pending.</b> Confirm that you can still reach
      this page, otherwise the previous settings (${esc(p.old_ip)}) are restored in <b>${p.seconds_left} s</b>.</span>
      <span class="spacer"></span><button class="btn primary small" data-net="confirm">Keep new settings</button>
      <button class="btn small" data-net="revert">Revert now</button></div>`;
  }
  if (st.update && st.update.available && S.page !== PAGES.settings) {
    html += `<div class="banner info">A software update is available. <a href="#/settings">Settings → Software update</a></div>`;
  }
  setHTML($("#banner"), html);
}

function setHTML(el, html) {
  if (el && el._html !== html) { el.innerHTML = html; el._html = html; }
}

$("#banner").addEventListener("click", async (e) => {
  const a = e.target.dataset.net;
  if (!a) return;
  try {
    await api("POST", "/api/network/" + a);
    toast(a === "confirm" ? "Network settings kept" : "Network settings reverted", a === "confirm" ? "ok" : "warn");
    tick();
  } catch (err) { toast(err.message, "error"); }
});

/* ------------------------------------------------------------------ router */

function route() {
  const name = (location.hash.replace(/^#\/?/, "") || "dashboard").split("?")[0];
  const page = PAGES[name] || PAGES.dashboard;
  $$(".nav a").forEach((a) => a.classList.toggle("active", a.dataset.page === name));
  S.page = page;
  closeModal();
  page.enter().catch((e) => toast(e.message, "error"));
}
window.addEventListener("hashchange", route);

/* ------------------------------------------------------------------ modal */

function openModal(html) {
  $("#modal-root").innerHTML = `<div class="modal-bg"><div class="modal">${html}</div></div>`;
  const bg = $(".modal-bg");
  bg.addEventListener("mousedown", (e) => { if (e.target === bg) closeModal(); });
  return $(".modal");
}
function closeModal() { $("#modal-root").innerHTML = ""; }
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeModal(); });
const modalOpen = () => !!$(".modal-bg");

/* ------------------------------------------------------------------ generic settings forms */

const FIELDS = {
  network: [
    { k: "manage_lan", label: "Configure interface", type: "bool", text: "let lightnet set the address of the lighting interface (NetworkManager)", help: "Off: configure the interface yourself; lightnet only uses the values below." },
    { k: "lan_interface", label: "Lighting network interface", type: "text", help: "Interface DHCP/DNS are served on, e.g. eth0." },
    { k: "server_ip", label: "Server IP", type: "ip", help: "Static address of this server on the lighting network." },
    { k: "netmask", label: "Netmask", type: "ip" },
    { k: "extra_addresses", label: "Additional addresses", type: "iplist", help: "Optional, comma separated with prefix, e.g. 2.0.0.10/8 to also reach an Art-Net 2.x network." },
    { k: "wan_interface", label: "Internet interface", type: "text", help: "WiFi interface for the venue/internet connection, e.g. wlan0." },
  ],
  dhcp: [
    { k: "enabled", label: "DHCP server", type: "bool", text: "enabled" },
    { k: "pool_start", label: "Pool start", type: "ip" },
    { k: "pool_end", label: "Pool end", type: "ip", help: "New devices get the next free address of this range. Devices keep their address (by MAC) forever." },
    { k: "excluded_ranges", label: "Excluded ranges", type: "ranges", help: "Never handed out automatically (e.g. for statically configured gear)." },
    { k: "lease_time", label: "Lease time", type: "duration", help: "e.g. 12h, 30m, 1d. Shorter leases make IP changes apply faster. Can be overridden per device." },
    { k: "serve_unknown", label: "Unknown devices", type: "bool", text: "assign an address and register them", help: "If off, only devices already in the list get an address." },
    { k: "authoritative", label: "Authoritative", type: "bool", text: "reject (NAK) requests for addresses this server did not assign", help: "Makes devices pick up changed IPs immediately at their next renewal." },
    { k: "conflict_check", label: "Conflict check", type: "bool", text: "ARP-probe new pool addresses before handing them out" },
    { k: "skip_dot0_dot255", label: "Skip .0 / .255", type: "bool", text: "do not hand out x.x.x.0 and x.x.x.255 from the pool" },
    { k: "offer_gateway", label: "Offer gateway", type: "bool", text: "send a default gateway to devices" },
    { k: "gateway", label: "Default gateway", type: "ip", optional: true },
    { k: "offer_dns", label: "Offer DNS", type: "bool", text: "send DNS servers to devices" },
    { k: "dns_servers", label: "Default DNS servers", type: "iplist", help: "Comma separated." },
    { k: "send_domain", label: "Domain option", type: "bool", text: "send the DNS domain (option 15)" },
    { k: "send_hostname", label: "Hostname option", type: "bool", text: "send the device's custom hostname (option 12)" },
  ],
  dns: [
    { k: "enabled", label: "DNS server", type: "bool", text: "enabled" },
    { k: "domain", label: "Local domain", type: "text", help: "Custom hostnames resolve as <hostname>.<domain>, e.g. foh.internal" },
    { k: "server_hostname", label: "Name of this server", type: "text", help: "e.g. lightnet -> lightnet.internal opens this web UI. Empty = no name." },
    { k: "resolve_bare_names", label: "Bare names", type: "bool", text: "also resolve names without the domain (e.g. 'foh')" },
    { k: "extra_records", label: "Extra records", type: "records", help: "Additional names, e.g. aliases or gear that is not in the device list. A name without dots gets the local domain." },
    { k: "forward_for_blocked", label: "Devices without internet", type: "bool", text: "still resolve internet names for them", help: "Off: they get 'refused' and the attempt shows up as blocked." },
    { k: "log_queries", label: "Query log", type: "bool", text: "log which names each device looks up" },
    { k: "upstream_mode", label: "Upstream DNS", type: "select", options: [["auto", "automatic (from the internet interface)"], ["custom", "custom servers"]] },
    { k: "upstream_servers", label: "Custom upstream servers", type: "iplist", help: "Used when upstream mode is 'custom'." },
    { k: "ttl", label: "TTL for local names", type: "int", help: "Seconds devices may cache local answers." },
  ],
  gateway: [
    { k: "enabled", label: "Internet gateway", type: "bool", text: "enabled (share the internet connection)" },
    { k: "default_allow_internet", label: "New devices", type: "bool", text: "allow internet access by default", help: "Applies to devices registered from now on. Change existing devices in the table above." },
    { k: "allow_unlisted", label: "Unlisted hosts", type: "bool", text: "allow hosts that are not in the device list", help: "E.g. gear with a static IP that never asked for DHCP. They are counted either way." },
    { k: "rate_limit_kbit", label: "Bandwidth limit", type: "int", help: "kbit/s per device and direction, 0 = unlimited. Keeps the connection 'thin' (e.g. 2000 = 2 Mbit/s)." },
    { k: "metering", label: "Metering", type: "bool", text: "record traffic per device" },
    { k: "log_blocked", label: "Blocked attempts", type: "bool", text: "record devices that try to reach the internet without permission" },
    { k: "history_days", label: "Keep history", type: "int", help: "Days of per-day statistics to keep." },
  ],
  wifi: [
    { k: "country", label: "Country code", type: "text", help: "WiFi regulatory domain, 2 letters (e.g. DE). Determines the allowed channels." },
  ],
  web: [
    { k: "pin", label: "PIN", type: "text", help: "At least 4 characters. Changing it logs out all other sessions." },
    { k: "session_hours", label: "Stay logged in", type: "int", help: "Hours." },
    { k: "allow_wan_access", label: "Access from venue wifi", type: "bool", text: "allow the web UI on the internet interface", help: "Off: the UI is only reachable from the lighting network." },
  ],
  update: [
    { k: "repo_url", label: "Repository URL", type: "text", help: "e.g. https://github.com/you/lightnet or you/lightnet. Empty = the repository this installation was cloned from." },
    { k: "branch", label: "Branch", type: "text" },
    { k: "token", label: "Access token", type: "secret", help: "Only needed for private repositories (GitHub token with read access). Stored in the config file." },
    { k: "auto_check", label: "Automatic check", type: "bool", text: "check for updates every 6 hours (never installs automatically)" },
  ],
};

function fieldInput(sec, f, v) {
  const id = `f-${sec}-${f.k}`;
  switch (f.type) {
    case "bool":
      return `<div class="check"><input type="checkbox" id="${id}" ${v ? "checked" : ""}><label for="${id}">${esc(f.text || "")}</label></div>`;
    case "select":
      return `<select id="${id}">${f.options.map(([val, t]) => `<option value="${esc(val)}" ${val === v ? "selected" : ""}>${esc(t)}</option>`).join("")}</select>`;
    case "duration":
      return `<input id="${id}" value="${esc(fmtDuration(v))}">`;
    case "iplist":
      return `<input id="${id}" value="${esc((v || []).join(", "))}">`;
    case "int":
      return `<input id="${id}" type="number" value="${esc(v)}">`;
    case "secret":
      return `<input id="${id}" type="password" autocomplete="new-password" value="${esc(v)}" placeholder="not set">`;
    case "records":
      return `<div id="${id}" class="ranges">${(v || []).map(recordRow).join("")}
        <button type="button" class="btn small" data-add-record="${id}">+ add record</button></div>`;
    case "ranges":
      return `<div id="${id}" class="ranges">${(v || []).map(rangeRow).join("")}
        <button type="button" class="btn small" data-add-range="${id}">+ add range</button></div>`;
    default:
      return `<input id="${id}" value="${esc(v)}" ${f.type === "ip" ? 'class="mono"' : ""}>`;
  }
}

function recordRow(r = {}) {
  return `<div class="ranges-row records-row">
    <input class="mono" placeholder="name" data-rec="name" value="${esc(r.name || "")}">
    <input class="mono" placeholder="IP address" data-rec="ip" value="${esc(r.ip || "")}">
    <span></span>
    <button type="button" class="btn small ghost" data-del-range>✕</button></div>`;
}

function rangeRow(r = {}) {
  return `<div class="ranges-row">
    <input class="mono" placeholder="start" data-r="start" value="${esc(r.start || "")}">
    <input class="mono" placeholder="end" data-r="end" value="${esc(r.end || "")}">
    <input placeholder="note" data-r="note" value="${esc(r.note || "")}">
    <button type="button" class="btn small ghost" data-del-range>✕</button></div>`;
}

function sectionForm(sec, values, opts = {}) {
  return `<form class="settings-form" data-sec="${sec}">
    <div class="form">
      ${FIELDS[sec].map((f) => `<label for="f-${sec}-${f.k}">${esc(f.label)}</label>
        <div>${fieldInput(sec, f, values[f.k])}${f.help ? `<div class="help">${esc(f.help)}</div>` : ""}</div>`).join("")}
    </div>
    <div class="form-actions"><button class="btn primary" type="submit">Save</button>
      ${opts.note ? `<span class="muted small">${esc(opts.note)}</span>` : ""}</div>
  </form>`;
}

function collectSection(sec, form) {
  const out = {};
  for (const f of FIELDS[sec]) {
    const el = $(`#f-${sec}-${f.k}`, form);
    if (f.type === "bool") out[f.k] = el.checked;
    else if (f.type === "int") out[f.k] = el.value === "" ? null : Number(el.value);
    else if (f.type === "duration") out[f.k] = parseDuration(el.value);
    else if (f.type === "iplist") out[f.k] = el.value.split(/[,;\s]+/).filter(Boolean);
    else if (f.type === "records") {
      out[f.k] = $$(".records-row", el).map((row) => ({
        name: $('[data-rec="name"]', row).value.trim(),
        ip: $('[data-rec="ip"]', row).value.trim(),
      })).filter((r) => r.name || r.ip);
    } else if (f.type === "ranges") {
      out[f.k] = $$(".ranges-row:not(.records-row)", el).map((row) => ({
        start: $('[data-r="start"]', row).value.trim(),
        end: $('[data-r="end"]', row).value.trim(),
        note: $('[data-r="note"]', row).value.trim(),
      })).filter((r) => r.start || r.end);
    } else out[f.k] = el.value.trim();
  }
  return out;
}

function bindSectionForms(root, after) {
  $$(".settings-form", root).forEach((form) => {
    form.addEventListener("click", (e) => {
      const add = e.target.closest("[data-add-range]");
      if (add) add.insertAdjacentHTML("beforebegin", rangeRow());
      const addRec = e.target.closest("[data-add-record]");
      if (addRec) addRec.insertAdjacentHTML("beforebegin", recordRow());
      const del = e.target.closest("[data-del-range]");
      if (del) del.parentElement.remove();
    });
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const sec = form.dataset.sec;
      try {
        const values = collectSection(sec, form);
        const res = await api("PUT", "/api/settings", { [sec]: values });
        S.settings = res;
        toast("Saved", "ok");
        if (after) after(sec);
      } catch (err) { toast(err.message, "error"); }
    });
  });
}

async function loadSettings() { S.settings = await api("GET", "/api/settings"); return S.settings; }

/* ------------------------------------------------------------------ pages */

const STATE_BADGE = {
  running: ["ok", "running"], stopped: ["", "stopped"], error: ["bad", "error"],
  disabled: ["", "disabled"], config_only: ["warn", "not started"],
};
function serviceBadge(s) {
  const [cls, text] = STATE_BADGE[s.state] || ["", s.state];
  return `<span class="badge ${cls}">${esc(text)}</span>`;
}

const PAGES = {};

/* ---- dashboard */
PAGES.dashboard = {
  async enter() {
    await PAGES.devices.load();
    this.render();
  },
  async refresh() { await PAGES.devices.load(); this.render(); },
  render() {
    const st = S.status, live = st.mode === "live";
    const sv = st.services;
    const leased = S.devices.filter((d) => d.lease && d.lease.state === "bound").length;
    const blocked = S.devices.filter((d) => !d.allow_internet).length;
    const used = st.pool.assigned_in_pool;
    const pct = st.pool.usable ? Math.min(100, (100 * used) / st.pool.usable) : 0;
    const iface = (i) => live
      ? `<span class="mono">${esc(i.name)}</span> ${i.up ? '<span class="badge ok">up</span>' : '<span class="badge bad">down</span>'}
         <span class="mono">${esc(i.ip || "no address")}</span>`
      : `<span class="mono">${esc(i.name)}</span> <span class="muted">not checked</span>`;
    const recent = S.events.filter((e) => e.level !== "debug").slice(-12).reverse();
    $("#page").innerHTML = `
      <h1>Dashboard</h1>
      <div class="grid">
        <div class="card"><h2>Services</h2><div class="kv">
          <span>DHCP</span><span>${serviceBadge(sv.dhcp)} <span class="muted small">${esc(sv.dhcp.detail || "")}</span></span>
          <span>DNS</span><span>${serviceBadge(sv.dns)}</span>
          <span>Gateway</span><span>${serviceBadge(sv.gateway)}</span>
          <span>WiFi</span><span>${serviceBadge(sv.wifi)}</span>
        </div>${sv.dhcp.stats ? `<div class="muted small" style="margin-top:10px">DHCP packets: ${sv.dhcp.stats.received} received, ${sv.dhcp.stats.sent} sent, ${sv.dhcp.stats.errors} errors</div>` : ""}</div>
        <div class="card"><h2>Interfaces</h2><div class="kv">
          <span>Lighting</span><span>${iface(st.interfaces.lan)}</span>
          <span>WiFi</span><span>${iface(st.interfaces.wan)}</span>
          <span>Internet</span><span>${live ? uplinkBadge(st.uplink) : '<span class="muted">not checked</span>'}</span>
        </div></div>
        <div class="card"><h2>Devices</h2>
          <div class="row" style="gap:28px">
            <div><div class="stat">${S.devices.length}</div><div class="muted">known</div></div>
            <div><div class="stat">${live ? leased : "—"}</div><div class="muted">active lease</div></div>
            <div><div class="stat">${blocked}</div><div class="muted">no internet</div></div>
          </div></div>
        <div class="card"><h2>DHCP pool</h2>
          <div class="bar"><div style="width:${pct}%"></div></div>
          <div class="muted">${used} of ${st.pool.usable} addresses assigned · ${st.pool.free} free
            <span class="small">(range: ${st.pool.size} addresses incl. excluded/skipped)</span></div>
        </div>
        ${st.conflicts.length ? `<div class="card wide"><div class="row"><h2>Address conflicts</h2><span class="spacer"></span>
            <button class="btn small" id="clear-conflicts">Clear</button></div>
          <div class="muted small">These addresses answered an ARP probe or were declined by a device, so they are skipped for one hour:</div>
          <div class="mono">${st.conflicts.map((c) => `${esc(c.ip)} <span class="muted">(${ago(c.time)})</span>`).join(", ")}</div></div>` : ""}
        <div class="card wide"><div class="row"><h2>Recent events</h2><span class="spacer"></span><a href="#/log">full log</a></div>
          ${recent.length ? `<table><tbody>${recent.map(eventRow).join("")}</tbody></table>` : '<div class="muted">No events yet.</div>'}
        </div>
      </div>`;
    const cc = $("#clear-conflicts");
    if (cc) cc.onclick = async () => { await api("POST", "/api/dhcp/conflicts/clear"); tick(); };
  },
};

function eventRow(e) {
  return `<tr class="lvl-${esc(e.level)}"><td class="muted small" style="white-space:nowrap">${new Date(e.time * 1000).toLocaleTimeString()}</td>
    <td><span class="badge">${esc(e.source)}</span></td><td>${esc(e.message)}</td></tr>`;
}

/* ---- devices */
PAGES.devices = {
  async load() {
    const [devices, g] = await Promise.all([api("GET", "/api/devices"), api("GET", "/api/groups")]);
    S.devices = devices;
    S.groups = g.groups;
    S.groupColors = g.colors;
  },
  async enter() {
    await Promise.all([this.load(), S.settings ? null : loadSettings()]);
    $("#page").innerHTML = `
      <div class="row"><h1>Devices</h1><span class="spacer"></span>
        <button class="btn" id="manage-groups">Manage groups</button>
        <button class="btn primary" id="add-dev">+ Add device</button></div>
      <div class="toolbar">
        <input class="search" id="dev-q" placeholder="Search name, IP, MAC, note, group…" value="${esc(S.filter.q)}">
        <label class="row small"><input type="checkbox" id="dev-lease" ${S.filter.lease ? "checked" : ""}> active lease only</label>
        <label class="row small"><input type="checkbox" id="dev-groupview" ${S.groupView ? "checked" : ""}> show groups</label>
        <span id="tag-filter"></span>
        <span class="spacer"></span><span class="muted small" id="dev-count"></span>
      </div>
      <div id="bulk"></div>
      <div class="table-wrap"><table>
        <thead><tr>
          <th style="width:28px"><input type="checkbox" id="sel-all"></th>
          <th style="width:24px" title="Lease"></th>
          <th class="sortable" data-sort="name">Name</th>
          <th class="sortable" data-sort="ip">IP</th>
          <th class="sortable" data-sort="mac">MAC</th>
          <th>Hostname</th>
          <th>Tags</th>
          <th title="Internet access through the gateway">Internet</th>
          <th class="sortable" data-sort="seen">Last seen</th>
          <th style="width:1%"></th>
        </tr></thead>
        <tbody id="dev-body"></tbody></table></div>`;
    $("#add-dev").onclick = () => openDevice(null);
    $("#manage-groups").onclick = () => manageGroups();
    $("#dev-q").oninput = (e) => { S.filter.q = e.target.value; this.renderTable(); };
    $("#dev-lease").onchange = (e) => { S.filter.lease = e.target.checked; this.renderTable(); };
    $("#dev-groupview").onchange = (e) => {
      S.groupView = e.target.checked;
      localStorage.setItem("ln.groupView", S.groupView ? "1" : "0");
      this.renderTable();
    };
    $$("th[data-sort]").forEach((th) => th.onclick = () => {
      const k = th.dataset.sort;
      S.sort = { key: k, dir: S.sort.key === k ? -S.sort.dir : 1 };
      this.renderTable();
    });
    $("#sel-all").onchange = (e) => {
      this.visible().forEach((d) => e.target.checked ? S.sel.add(d.id) : S.sel.delete(d.id));
      this.renderTable();
    };
    const body = $("#dev-body");
    body.onclick = (e) => {
      const gr = e.target.closest("tr[data-group]");
      if (gr) { this.groupClick(e, gr.dataset.group); return; }
      const tr = e.target.closest("tr[data-id]");
      if (!tr) return;
      const id = tr.dataset.id;
      if (e.target.closest("a[data-open]")) return;  // plain link, opens a new tab
      if (e.target.closest("[data-ping]")) { pingDevice(id); return; }
      if (e.target.matches("input.sel")) {
        e.target.checked ? S.sel.add(id) : S.sel.delete(id);
        this.renderTable();
      } else if (e.target.closest(".tag")) {
        const t = e.target.closest(".tag").dataset.tag;
        S.filter.tags.has(t) ? S.filter.tags.delete(t) : S.filter.tags.add(t);
        this.renderTable();
      } else if (e.target.closest("[data-inet]")) {
        const d = S.devices.find((x) => x.id === id);
        api("PUT", "/api/devices/" + id, { allow_internet: !d.allow_internet })
          .then(() => this.refresh()).catch((err) => toast(err.message, "error"));
      } else {
        openDevice(S.devices.find((x) => x.id === id));
      }
    };
    // drag devices onto a group header to move them (all selected devices if the dragged one is selected)
    body.addEventListener("dragstart", (e) => {
      const tr = e.target.closest("tr[data-id]");
      if (!tr) return;
      const ids = S.sel.has(tr.dataset.id) ? [...S.sel] : [tr.dataset.id];
      e.dataTransfer.setData("text/plain", JSON.stringify(ids));
      e.dataTransfer.effectAllowed = "move";
      body.classList.add("dragging");
    });
    body.addEventListener("dragend", () => {
      body.classList.remove("dragging");
      $$("tr.drop", body).forEach((r) => r.classList.remove("drop"));
    });
    body.addEventListener("dragover", (e) => {
      const gr = e.target.closest("tr[data-group]");
      if (!gr) return;
      e.preventDefault();
      $$("tr.drop", body).forEach((r) => r !== gr && r.classList.remove("drop"));
      gr.classList.add("drop");
    });
    body.addEventListener("drop", (e) => {
      const gr = e.target.closest("tr[data-group]");
      if (!gr) return;
      e.preventDefault();
      gr.classList.remove("drop");
      let ids = [];
      try { ids = JSON.parse(e.dataTransfer.getData("text/plain")); } catch (err) { return; }
      this.moveToGroup(ids, gr.dataset.group);
    });
    $("#tag-filter").onclick = (e) => {
      const t = e.target.closest(".tag");
      if (!t) return;
      S.filter.tags.has(t.dataset.tag) ? S.filter.tags.delete(t.dataset.tag) : S.filter.tags.add(t.dataset.tag);
      this.renderTable();
    };
    this.renderTable();
  },
  async refresh() { await this.load(); this.renderTable(); },
  groupOf(d) {
    return S.groups.find((g) => g.id === d.group) || null;
  },
  visible() {
    const q = S.filter.q.trim().toLowerCase();
    let list = S.devices.filter((d) => {
      if (S.filter.lease && !(d.lease && d.lease.state === "bound")) return false;
      for (const t of S.filter.tags) if (!d.tags.includes(t)) return false;
      if (!q) return true;
      const g = this.groupOf(d);
      return [d.internal_name, d.own_name, d.hostname, d.ip, d.mac, d.note, d.tags.join(" "),
        d.lease && d.lease.vendor_class, g && g.name].some((x) => (x || "").toLowerCase().includes(q));
    });
    const key = {
      name: (d) => devName(d).toLowerCase(), ip: (d) => ipNum(d.ip), mac: (d) => d.mac,
      seen: (d) => (d.lease && d.lease.last_seen) || 0,
    }[S.sort.key];
    list.sort((a, b) => (key(a) < key(b) ? -1 : key(a) > key(b) ? 1 : 0) * S.sort.dir);
    return list;
  },
  filtering() {
    return !!(S.filter.q.trim() || S.filter.tags.size || S.filter.lease);
  },
  groupClick(e, gid) {
    const inGroup = this.visible().filter((d) => (this.groupOf(d) ? d.group : "") === gid);
    if (e.target.matches("input.gsel")) {
      inGroup.forEach((d) => e.target.checked ? S.sel.add(d.id) : S.sel.delete(d.id));
      this.renderTable();
      return;
    }
    if (e.target.closest("[data-gadd]")) { openDevice(null, { group: gid }); return; }
    if (e.target.closest("[data-gedit]")) { manageGroups(); return; }
    S.collapsed.has(gid) ? S.collapsed.delete(gid) : S.collapsed.add(gid);
    localStorage.setItem("ln.collapsed", JSON.stringify([...S.collapsed]));
    this.renderTable();
  },
  async moveToGroup(ids, gid) {
    if (!ids.length) return;
    try {
      const res = await api("POST", "/api/devices/bulk", { ids, action: "set", values: { group: gid } });
      res.errors.forEach((x) => toast(x, "error"));
      const g = S.groups.find((x) => x.id === gid);
      toast(`${res.done} device(s) moved to ${g ? g.name : "no group"}`, "ok");
      await this.refresh();
    } catch (err) { toast(err.message, "error"); }
  },
  deviceRow(d, live, color) {
    const l = d.lease;
    const lstate = l ? l.state : "";
    const ltitle = !live ? "lease state unavailable in config-only mode"
      : l ? `${l.state}${l.expires ? " · expires " + fmtTime(l.expires) : ""}` : "no lease yet";
    const sub = d.internal_name && d.own_name ? d.own_name : "";
    const g = !S.groupView && this.groupOf(d);
    return `<tr class="clickable ${S.sel.has(d.id) ? "selected" : ""}" data-id="${esc(d.id)}" draggable="true">
      <td style="${color ? `box-shadow: inset 3px 0 0 ${esc(color)}` : ""}"><input type="checkbox" class="sel" ${S.sel.has(d.id) ? "checked" : ""}></td>
      <td title="${esc(ltitle)}">${live ? `<span class="ldot ${esc(lstate)}"></span>` : ""}</td>
      <td><div class="name-main">${esc(devName(d))}${d.dhcp_enabled ? "" : ' <span class="badge">DHCP off</span>'}
          ${g ? `<span class="gchip" style="border-color:${esc(g.color)};color:${esc(g.color)}">${esc(g.name)}</span>` : ""}
          ${d.conn && d.conn.value === "wifi" ? `<span class="conn-chip" title="${esc(d.conn.source === "manual" ? "WiFi (set manually)" : "WiFi (detected: " + d.conn.reason + ")")}">WiFi${d.conn.source === "detected" ? " ?" : ""}</span>` : ""}</div>
          ${sub ? `<div class="name-sub">${esc(sub)}</div>` : ""}</td>
      <td class="mono">${esc(d.ip)}${d.in_pool ? "" : ' <span class="badge" title="fixed address outside the pool">fixed</span>'}
          ${d.pending_ip_change ? `<div class="name-sub" title="device still holds its old lease">still on ${esc(l.ip)}</div>` : ""}</td>
      <td class="mono small">${esc(d.mac)}</td>
      <td class="mono small">${esc(d.effective.fqdn)}</td>
      <td>${d.tags.map((t) => `<span class="tag ${S.filter.tags.has(t) ? "on" : ""}" data-tag="${esc(t)}">${esc(t)}</span>`).join("")}</td>
      <td><button class="btn small ghost" data-inet title="click to toggle">${d.allow_internet ? '<span style="color:var(--ok)">allowed</span>' : '<span style="color:var(--bad)">blocked</span>'}</button></td>
      <td class="small muted" title="${esc(l ? fmtTime(l.last_seen) : "")}">${live && l ? ago(l.last_seen) : "—"}</td>
      <td style="white-space:nowrap">${pingCell(d, live)}
        <a class="btn small ghost" data-open href="http://${esc(d.ip)}/" target="_blank" rel="noopener" title="open http://${esc(d.ip)}/ in a new tab">Open ↗</a></td>
    </tr>`;
  },
  groupHeader(g, devs, live) {
    const collapsed = S.collapsed.has(g.id);
    const leased = devs.filter((d) => d.lease && d.lease.state === "bound").length;
    const blocked = devs.filter((d) => !d.allow_internet).length;
    const wifi = devs.filter((d) => d.conn && d.conn.value === "wifi").length;
    const allSel = devs.length > 0 && devs.every((d) => S.sel.has(d.id));
    return `<tr class="group-row" data-group="${esc(g.id)}">
      <td style="box-shadow: inset 3px 0 0 ${esc(g.color)}"><input type="checkbox" class="gsel" ${allSel ? "checked" : ""} ${devs.length ? "" : "disabled"} title="select all devices of this group"></td>
      <td colspan="9"><div class="row">
        <span class="chev">${collapsed ? "▸" : "▾"}</span>
        <span class="gdot" style="background:${esc(g.color)}"></span>
        <b>${esc(g.name)}</b>
        <span class="muted small">${devs.length} device${devs.length === 1 ? "" : "s"}${live && devs.length ? ` · ${leased} with lease` : ""}${wifi ? ` · ${wifi} WiFi` : ""}${blocked ? ` · ${blocked} without internet` : ""}</span>
        <span class="spacer"></span>
        ${g.id ? `<button class="btn small ghost" data-gadd title="add a device to this group">+ Add</button>
          <button class="btn small ghost" data-gedit>Edit</button>` : ""}
      </div></td></tr>`;
  },
  renderTable() {
    const body = $("#dev-body");
    if (!body) return;
    const live = S.status && S.status.mode === "live";
    const ids = new Set(S.devices.map((d) => d.id));
    [...S.sel].forEach((id) => { if (!ids.has(id)) S.sel.delete(id); });
    const list = this.visible();
    const allTags = [...new Set(S.devices.flatMap((d) => d.tags))].sort();
    $("#tag-filter").innerHTML = allTags.map((t) =>
      `<span class="tag ${S.filter.tags.has(t) ? "on" : ""}" data-tag="${esc(t)}">${esc(t)}</span>`).join("");
    $("#dev-count").textContent = `${list.length} of ${S.devices.length}`;
    $$("th[data-sort]").forEach((th) => {
      th.textContent = th.textContent.replace(/ [▲▼]$/, "") + (th.dataset.sort === S.sort.key ? (S.sort.dir > 0 ? " ▲" : " ▼") : "");
    });
    $("#sel-all").checked = list.length > 0 && list.every((d) => S.sel.has(d.id));
    let html;
    if (!S.devices.length) {
      html = `<tr><td colspan="10" class="empty">No devices yet. Devices appear here automatically when they request an address, or add one manually.</td></tr>`;
    } else if (S.groupView && S.groups.length) {
      const sections = S.groups.concat([{ id: "", name: "Ungrouped", color: "#4b5263" }]);
      html = sections.map((g) => {
        const devs = list.filter((d) => (this.groupOf(d) ? d.group : "") === g.id);
        if (!devs.length && this.filtering()) return "";  // hide empty sections while filtering
        let rows = "";
        if (!S.collapsed.has(g.id)) {
          const wifi = devs.filter((d) => d.conn && d.conn.value === "wifi");
          if (!devs.length) {
            rows = `<tr class="group-empty"><td></td><td colspan="9" class="muted small">No devices. Drag devices onto the group header, or select some and use "Move to group".</td></tr>`;
          } else if (!wifi.length) {
            rows = devs.map((d) => this.deviceRow(d, live, g.color)).join("");
          } else {
            // only groups that contain WiFi devices are split into ethernet / WiFi
            const eth = devs.filter((d) => !(d.conn && d.conn.value === "wifi"));
            const sub = (label, n, title) => `<tr class="sub-row"><td style="box-shadow: inset 3px 0 0 ${esc(g.color)}"></td>
              <td colspan="9" title="${esc(title)}">${label} <span class="muted">${n}</span></td></tr>`;
            rows = (eth.length ? sub("Ethernet", eth.length, "includes devices without WiFi indicators") + eth.map((d) => this.deviceRow(d, live, g.color)).join("") : "")
              + sub("WiFi", wifi.length, "connected through the access point") + wifi.map((d) => this.deviceRow(d, live, g.color)).join("");
          }
        }
        // a bit of space between the groups and the ungrouped devices
        const gap = g.id === "" && S.groups.length ? '<tr class="group-gap"><td colspan="10"></td></tr>' : "";
        return gap + this.groupHeader(g, devs, live) + rows;
      }).join("") || `<tr><td colspan="10" class="empty">No device matches the filter.</td></tr>`;
    } else {
      html = list.length ? list.map((d) => this.deviceRow(d, live, this.groupOf(d) && this.groupOf(d).color)).join("")
        : `<tr><td colspan="10" class="empty">No device matches the filter.</td></tr>`;
      if (S.groupView && !S.groups.length) {
        html += `<tr><td colspan="10" class="muted small" style="text-align:center">Tip: create groups (e.g. FOH, lights, video) with "Manage groups" to organise this list.</td></tr>`;
      }
    }
    body.innerHTML = html;
    this.renderBulk();
  },
  renderBulk() {
    const n = S.sel.size;
    const el = $("#bulk");
    if (!n) { el.innerHTML = ""; return; }
    el.innerHTML = `<div class="bulkbar"><b>${n} selected</b>
      <select data-b="group" style="width:auto;padding:4px 8px;font-size:12px">
        <option value="">Move to group…</option>
        ${S.groups.map((g) => `<option value="${esc(g.id)}">${esc(g.name)}</option>`).join("")}
        <option value="__none">(no group)</option>
        <option value="__new">+ new group…</option>
      </select>
      <select data-b="conn" style="width:auto;padding:4px 8px;font-size:12px">
        <option value="">Connection…</option><option value="ethernet">Ethernet</option>
        <option value="wifi">WiFi</option><option value="auto">Automatic</option>
      </select>
      <button class="btn small" data-b="allow">Allow internet</button>
      <button class="btn small" data-b="block">Block internet</button>
      <button class="btn small" data-b="addtag">Add tag…</button>
      <button class="btn small" data-b="rmtag">Remove tag…</button>
      <button class="btn small danger" data-b="delete">Delete</button>
      <span class="spacer"></span><button class="btn small ghost" data-b="clear">Clear selection</button></div>`;
    $('select[data-b="group"]', el).onchange = async (e) => {
      let gid = e.target.value;
      if (!gid) return;
      if (gid === "__new") {
        const name = prompt("Name of the new group:");
        if (!name || !name.trim()) { e.target.value = ""; return; }
        try {
          const color = S.groupColors[S.groups.length % S.groupColors.length];
          gid = (await api("POST", "/api/groups", { name: name.trim(), color })).id;
        } catch (err) { toast(err.message, "error"); e.target.value = ""; return; }
      }
      this.moveToGroup([...S.sel], gid === "__none" ? "" : gid);
    };
    $('select[data-b="conn"]', el).onchange = async (e) => {
      const v = e.target.value;
      if (!v) return;
      try {
        const res = await api("POST", "/api/devices/bulk", { ids: [...S.sel], action: "set", values: { connection: v === "auto" ? "" : v } });
        res.errors.forEach((x) => toast(x, "error"));
        toast(`${res.done} device(s) updated`, "ok");
        await this.refresh();
      } catch (err) { toast(err.message, "error"); }
    };
    el.onclick = async (e) => {
      const b = e.target.dataset.b;
      if (!b || b === "group" || b === "conn") return;
      const ids = [...S.sel];
      let req;
      if (b === "clear") { S.sel.clear(); this.renderTable(); return; }
      if (b === "allow" || b === "block") req = { action: "set", values: { allow_internet: b === "allow" } };
      if (b === "addtag" || b === "rmtag") {
        const t = prompt(b === "addtag" ? "Tag to add:" : "Tag to remove:");
        if (!t || !t.trim()) return;
        req = { action: "set", values: {}, [b === "addtag" ? "add_tags" : "remove_tags"]: [t.trim()] };
      }
      if (b === "delete") {
        if (!confirm(`Delete ${ids.length} device(s)? They will get a new address from the pool when they request one again.`)) return;
        req = { action: "delete" };
      }
      try {
        const res = await api("POST", "/api/devices/bulk", Object.assign({ ids }, req));
        res.errors.forEach((x) => toast(x, "error"));
        toast(`${res.done} device(s) updated`, "ok");
        if (b === "delete") S.sel.clear();
        await this.refresh();
      } catch (err) { toast(err.message, "error"); }
    };
  },
};

/* group management dialog: changes apply immediately */
async function manageGroups() {
  const render = () => {
    const counts = {};
    S.devices.forEach((d) => { counts[d.group] = (counts[d.group] || 0) + 1; });
    const swatches = (g) => S.groupColors.map((c) => `<button type="button" class="swatch ${g.color === c ? "on" : ""}"
      style="background:${c}" data-color="${c}" title="${c}"></button>`).join("");
    const m = openModal(`<div class="modal-head"><h2>Groups</h2><span class="spacer"></span>
        <button class="btn ghost small" data-close>✕</button></div>
      <div class="muted small" style="margin-bottom:10px">Each device can be in one group. Changes are saved immediately.
        Deleting a group keeps its devices (they become ungrouped).</div>
      <div id="glist">${S.groups.length ? S.groups.map((g, i) => `<div class="grow" data-g="${esc(g.id)}">
          <span class="gdot" style="background:${esc(g.color)}"></span>
          <input class="gname" value="${esc(g.name)}" maxlength="40">
          <span class="swatches">${swatches(g)}</span>
          <span class="muted small" style="width:80px">${counts[g.id] || 0} device${counts[g.id] === 1 ? "" : "s"}</span>
          <button class="btn small ghost" data-move="-1" ${i === 0 ? "disabled" : ""} title="move up">↑</button>
          <button class="btn small ghost" data-move="1" ${i === S.groups.length - 1 ? "disabled" : ""} title="move down">↓</button>
          <button class="btn small danger" data-del>Delete</button></div>`).join("")
        : '<div class="placeholder">No groups yet.</div>'}</div>
      <form id="gadd" class="input-group" style="margin-top:14px">
        <input id="gadd-name" placeholder="New group, e.g. FOH, lights, video, network" maxlength="40">
        <button class="btn primary">Add group</button></form>`);
    $$("[data-close]", m).forEach((b) => b.onclick = () => { closeModal(); PAGES.devices.refresh().catch(() => {}); });
    const reload = async () => { const g = await api("GET", "/api/groups"); S.groups = g.groups; render(); };
    const act = async (fn) => { try { await fn(); } catch (err) { toast(err.message, "error"); } await reload(); };
    $("#gadd", m).onsubmit = (e) => {
      e.preventDefault();
      const name = $("#gadd-name").value.trim();
      if (!name) return;
      const color = S.groupColors[S.groups.length % S.groupColors.length];
      act(() => api("POST", "/api/groups", { name, color }));
    };
    $$(".grow", m).forEach((row) => {
      const id = row.dataset.g;
      const g = S.groups.find((x) => x.id === id);
      const name = $(".gname", row);
      const saveName = () => { if (name.value.trim() && name.value.trim() !== g.name) act(() => api("PUT", "/api/groups/" + id, { name: name.value.trim() })); };
      name.onblur = saveName;
      name.onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); name.blur(); } };
      row.onclick = (e) => {
        const sw = e.target.closest("[data-color]");
        if (sw) act(() => api("PUT", "/api/groups/" + id, { color: sw.dataset.color }));
        const mv = e.target.closest("[data-move]");
        if (mv) {
          const ids = S.groups.map((x) => x.id);
          const i = ids.indexOf(id), j = i + Number(mv.dataset.move);
          [ids[i], ids[j]] = [ids[j], ids[i]];
          act(() => api("POST", "/api/groups/order", { ids }));
        }
        if (e.target.closest("[data-del]")) {
          const n = counts[id] || 0;
          if (confirm(`Delete group "${g.name}"?${n ? ` Its ${n} device(s) become ungrouped.` : ""}`)) {
            act(async () => { await api("DELETE", "/api/groups/" + id); S.devices.forEach((d) => { if (d.group === id) d.group = ""; }); });
          }
        }
      };
    });
    $("#gadd-name", m).focus();
  };
  if (!S.groupColors) await PAGES.devices.load();
  render();
}

/* ping: the result is kept per device so the 3 s table refresh doesn't wipe it */
const PING_CLS = { ok: "ok", present: "warn", conflict: "bad", down: "bad" };
const PING_TEXT = { present: "no ping, but present", conflict: "conflict!", down: "no reply" };

function pingCell(d, live) {
  if (!live) return `<button class="btn small ghost" disabled title="ping is only available on the Pi (not in config-only mode)">Ping</button>`;
  const r = S.ping[d.id];
  if (r && r.ip === d.ip && Date.now() - r.time < 60000) {
    if (r.state === "busy") return `<button class="btn small ghost" disabled>Ping…</button>`;
    return `<button class="btn small ghost" data-ping title="${esc(r.title)} (click to ping again)"><span class="badge ${PING_CLS[r.state] || ""}">${esc(r.text)}</span></button>`;
  }
  return `<button class="btn small ghost" data-ping title="ping ${esc(d.ip)} from the server">Ping</button>`;
}

async function pingDevice(id) {
  const d = S.devices.find((x) => x.id === id);
  if (!d || (S.ping[id] && S.ping[id].state === "busy")) return;
  const redraw = () => {
    PAGES.devices.renderTable();
    const m = $("#m-ping");
    if (m) m.innerHTML = pingCell(d, true);
  };
  S.ping[id] = { state: "busy", ip: d.ip, time: Date.now() };
  redraw();
  try {
    const r = await api("POST", `/api/devices/${id}/ping`);
    const text = r.status === "ok"
      ? (r.rtt_ms != null ? `${r.rtt_ms < 1 ? "<1" : Math.round(r.rtt_ms)} ms` : "reachable")
      : PING_TEXT[r.status];
    S.ping[id] = { state: r.status, text, title: r.message, ip: d.ip, time: Date.now() };
    if (r.status === "conflict") toast(`${devName(d)}: ${r.message}`, "error");
  } catch (err) {
    S.ping[id] = { state: "down", text: "error", title: err.message, ip: d.ip, time: Date.now() };
    toast(err.message, "error");
  }
  redraw();
}

function openDevice(dev, prefill) {
  const isNew = !dev;
  const st = S.settings;
  const d = dev || { mac: "", ip: "", internal_name: "", hostname: "", gateway: null, dns_servers: null,
    lease_time: null, allow_internet: st.gateway.default_allow_internet, dhcp_enabled: true, note: "", tags: [], group: "", connection: "", ...(prefill || {}) };
  const defGw = st.dhcp.offer_gateway ? st.dhcp.gateway : "none";
  const defDns = st.dhcp.offer_dns && st.dhcp.dns_servers.length ? st.dhcp.dns_servers.join(", ") : "none";
  const gwVal = d.gateway === null ? "" : d.gateway === "" ? "none" : d.gateway;
  const dnsVal = d.dns_servers === null ? "" : d.dns_servers.length ? d.dns_servers.join(", ") : "none";
  const l = d.lease;
  const live = S.status.mode === "live";
  const m = openModal(`
    <div class="modal-head"><h2>${isNew ? "Add device" : esc(devName(d))}</h2><span class="spacer"></span>
      ${isNew ? "" : `<span id="m-ping">${pingCell(d, live)}</span>
        <a class="btn small ghost" href="http://${esc(d.ip)}/" target="_blank" rel="noopener">Open ↗</a>`}
      <button class="btn ghost small" data-close>✕</button></div>
    ${isNew ? "" : `<div class="info"><div class="kv small">
      <span>Reported name</span><span>${esc(d.own_name || "—")}</span>
      <span>Vendor class</span><span>${esc((l && l.vendor_class) || "—")}</span>
      <span>Lease</span><span>${!live ? "not available in config-only mode" : l ? `${esc(l.state)} · ${esc(l.ip || "")}${l.expires ? " · expires " + fmtTime(l.expires) : ""}` : "no lease yet"}</span>
      <span>Last seen</span><span>${live && l ? fmtTime(l.last_seen) : "—"}</span>
      <span>Internet usage</span><span>${live && d.traffic ? `today ↑ ${fmtBytes(d.traffic.today_up)} ↓ ${fmtBytes(d.traffic.today_down)} · total ↑ ${fmtBytes(d.traffic.up)} ↓ ${fmtBytes(d.traffic.down)}${d.traffic.blocked ? ` · <span class="lvl-warn">${d.traffic.blocked} blocked packets</span>` : ""}` : "—"}</span>
      <span>Added</span><span>${esc(d.created || "")} (${d.source === "dhcp" ? "automatically" : "manually"})</span>
      <span>Looked up</span><span id="m-names">${live ? '<span class="muted">…</span>' : "—"}</span>
    </div></div>`}
    <form id="dev-form" class="form">
      <label>Name</label><div><input id="d-name" value="${esc(d.internal_name)}" placeholder="${esc(d.own_name || "e.g. FOH grandMA3")}">
        <div class="help">Display name in this tool.</div></div>
      <label>Group</label><div><select id="d-group">
        <option value="">(no group)</option>
        ${S.groups.map((g) => `<option value="${esc(g.id)}" ${g.id === d.group ? "selected" : ""}>${esc(g.name)}</option>`).join("")}
        </select>${S.groups.length ? "" : '<div class="help">Create groups with "Manage groups" on the devices page.</div>'}</div>
      <label>Connection</label><div><select id="d-conn">
        <option value="">Automatic${d.conn && d.conn.source !== "manual" ? ` (${d.conn.value === "wifi" ? "detected: WiFi" : "ethernet"})` : ""}</option>
        <option value="ethernet" ${d.connection === "ethernet" ? "selected" : ""}>Ethernet</option>
        <option value="wifi" ${d.connection === "wifi" ? "selected" : ""}>WiFi (via the access point)</option></select>
        <div class="help">${d.conn && d.conn.source !== "manual" ? esc("Automatic: " + d.conn.reason + ".") : ""}
          The server cannot see this directly (the access point bridges WiFi onto the cable), so automatic only recognises clear WiFi indicators.</div></div>
      <label>Hostname</label><div><div class="input-suffix"><input id="d-host" class="mono" value="${esc(d.hostname)}" placeholder="e.g. foh"><span>.${esc(st.dns.domain)}</span></div>
        <div class="help">Resolved by the DNS server of this tool.</div></div>
      <label>MAC address</label><div><input id="d-mac" class="mono" value="${esc(d.mac)}" placeholder="aa:bb:cc:dd:ee:ff"></div>
      <label>IP address</label><div><div class="input-group"><input id="d-ip" class="mono" value="${esc(d.ip)}" placeholder="${isNew ? "empty = next free pool address" : ""}">
        <button type="button" class="btn" id="d-next">Next free</button></div>
        <div class="help">Can be any address, also outside the pool. A device picks up a changed address at its next lease renewal (or when reconnected).</div></div>
      <label>Gateway</label><div><input id="d-gw" class="mono" value="${esc(gwVal)}" placeholder="default (${esc(defGw)})">
        <div class="help">Empty = global default, "none" = send no gateway.</div></div>
      <label>DNS servers</label><div><input id="d-dns" class="mono" value="${esc(dnsVal)}" placeholder="default (${esc(defDns)})">
        <div class="help">Empty = global default, "none" = send no DNS, or a comma separated list.</div></div>
      <label>Lease time</label><div><input id="d-lt" value="${esc(fmtDuration(d.lease_time))}" placeholder="default (${esc(fmtDuration(st.dhcp.lease_time))})"></div>
      <label>Internet</label><div class="check"><input type="checkbox" id="d-inet" ${d.allow_internet ? "checked" : ""}><label for="d-inet">allow traffic through the gateway</label></div>
      <label>DHCP</label><div class="check"><input type="checkbox" id="d-dhcp" ${d.dhcp_enabled ? "checked" : ""}><label for="d-dhcp">answer DHCP requests from this device</label></div>
      <label>Tags</label><div><input id="d-tags" value="${esc(d.tags.join(", "))}" placeholder="e.g. console, foh"><div class="help">Comma separated.</div></div>
      <label>Note</label><div><textarea id="d-note">${esc(d.note)}</textarea></div>
    </form>
    <div class="form-actions">
      <button class="btn primary" id="d-save">${isNew ? "Add" : "Save"}</button>
      <button class="btn" data-close>Cancel</button>
      <span class="spacer"></span>
      ${isNew ? "" : '<button class="btn danger" id="d-del">Delete</button>'}
    </div>`);
  $$("[data-close]", m).forEach((b) => b.onclick = closeModal);
  if (!isNew && live) {
    api("GET", "/api/dns/names?limit=8&key=" + encodeURIComponent("dev:" + d.id)).then((rows) => {
      const el = $("#m-names");
      if (!el) return;
      el.innerHTML = rows.length
        ? rows.map((r) => `<span class="mono">${esc(r.name)}</span> <span class="muted">${r.count}×</span>`).join(", ")
          + ` <a href="javascript:void 0" id="m-names-all">all…</a>`
        : '<span class="muted">no internet names yet</span>';
      const all = $("#m-names-all");
      if (all) all.onclick = () => namesModal("dev:" + d.id, devName(d));
    }).catch(() => {});
  }
  if (!isNew) $("#m-ping", m).onclick = (e) => { if (e.target.closest("[data-ping]")) pingDevice(d.id); };
  $("#d-next", m).onclick = async () => {
    const r = await api("GET", "/api/dhcp/next-ip");
    if (r.ip) $("#d-ip").value = r.ip; else toast("No free address in the pool", "warn");
  };
  const save = async () => {
    try {
      const gw = $("#d-gw").value.trim(), dns = $("#d-dns").value.trim();
      const payload = {
        internal_name: $("#d-name").value.trim(),
        hostname: $("#d-host").value.trim(),
        mac: $("#d-mac").value.trim(),
        ip: $("#d-ip").value.trim(),
        gateway: gw === "" ? null : gw.toLowerCase() === "none" ? "" : gw,
        dns_servers: dns === "" ? null : dns.toLowerCase() === "none" ? [] : dns.split(/[,;\s]+/).filter(Boolean),
        lease_time: parseDuration($("#d-lt").value),
        allow_internet: $("#d-inet").checked,
        dhcp_enabled: $("#d-dhcp").checked,
        tags: $("#d-tags").value.split(",").map((t) => t.trim()).filter(Boolean),
        group: $("#d-group").value,
        connection: $("#d-conn").value,
        note: $("#d-note").value,
      };
      const res = isNew ? await api("POST", "/api/devices", payload) : await api("PUT", "/api/devices/" + d.id, payload);
      showWarnings(res);
      toast(isNew ? "Device added" : "Saved", "ok");
      closeModal();
      await PAGES.devices.refresh();
    } catch (err) { toast(err.message, "error"); }
  };
  $("#d-save", m).onclick = save;
  $("#dev-form", m).addEventListener("keydown", (e) => { if (e.key === "Enter" && e.target.tagName === "INPUT") { e.preventDefault(); save(); } });
  if (!isNew) $("#d-del", m).onclick = async () => {
    if (!confirm(`Delete ${devName(d)}? It will get a new address from the pool when it requests one again.`)) return;
    try { await api("DELETE", "/api/devices/" + d.id); toast("Deleted", "ok"); closeModal(); await PAGES.devices.refresh(); }
    catch (err) { toast(err.message, "error"); }
  };
  (isNew ? $("#d-mac") : $("#d-name")).focus();
}

/* ---- DNS */
const DNS_RESULT_CLS = { local: "ok", forwarded: "", cached: "", nxdomain: "", blocked: "bad", servfail: "bad",
  offline: "warn", "no upstream": "warn", "upstream down": "warn", refused: "bad", "not forwarded": "" };

function namesModal(key, title) {
  openModal(`<div class="modal-head"><h2>Looked-up names: ${esc(title)}</h2><span class="spacer"></span>
      <button class="btn ghost small" data-close>✕</button></div>
    <div class="muted small" style="margin-bottom:8px">Internet names this client asked the DNS server for (most frequent first).</div>
    <div id="names-list" class="muted">loading…</div>`);
  $$("[data-close]").forEach((b) => b.onclick = closeModal);
  api("GET", "/api/dns/names?key=" + encodeURIComponent(key)).then((rows) => {
    const el = $("#names-list");
    if (el) el.outerHTML = namesTable(rows);
  }).catch((err) => toast(err.message, "error"));
}

function namesTable(rows) {
  if (!rows.length) return '<div class="placeholder">No internet names looked up yet.</div>';
  return `<div class="table-wrap"><table><thead><tr><th>Name</th><th>Lookups</th><th>Blocked</th><th>Last</th></tr></thead><tbody>
    ${rows.map((r) => `<tr><td class="mono small">${esc(r.name)}</td><td>${r.count}</td>
      <td class="${r.blocked ? "lvl-warn" : "muted"}">${r.blocked || ""}</td><td class="muted small">${ago(r.last)}</td></tr>`).join("")}
    </tbody></table></div>`;
}

PAGES.dns = {
  data: null,
  queries: [],
  filter: { q: "", hideLocal: true, onlyBlocked: false },
  async enter() {
    const st = await loadSettings();
    const live = S.status.mode === "live";
    $("#page").innerHTML = `<h1>DNS</h1>
      <div class="grid">
        <div class="card"><h2>Status</h2><div id="dns-status"></div></div>
        <div class="card"><h2>Look up a name</h2>
          <form id="dns-test" class="input-group">
            <input id="dns-test-name" placeholder="e.g. foh, foh.${esc(st.dns.domain)}, ${live ? "example.com, " : ""}10.0.0.2">
            <select id="dns-test-type" style="width:auto"><option>A</option><option>AAAA</option><option>PTR</option><option>MX</option><option>TXT</option></select>
            <button class="btn primary">Look up</button></form>
          <div id="dns-test-out" style="margin-top:10px"></div>
          ${live ? "" : '<div class="muted small" style="margin-top:8px">Config-only mode: only local names are answered, nothing is sent to the network.</div>'}
        </div>
        <div class="card wide"><h2>Local names</h2>
          <div class="muted small" style="margin-bottom:8px">From the device hostnames, this server's name and the extra records below.
            ${st.dns.resolve_bare_names ? `Also resolvable without <span class="mono">.${esc(st.dns.domain)}</span>.` : ""}</div>
          <div id="dns-records"></div></div>
        <div class="card wide">
          <div class="row"><h2>Recent queries</h2><span class="spacer"></span>
            <button class="btn small danger" id="dns-reset">Clear log</button></div>
          <div class="toolbar">
            <input class="search" id="dns-q" placeholder="Filter by name or client…" value="${esc(this.filter.q)}">
            <label class="row small"><input type="checkbox" id="dns-hide-local" ${this.filter.hideLocal ? "checked" : ""}> hide local names</label>
            <label class="row small"><input type="checkbox" id="dns-blocked" ${this.filter.onlyBlocked ? "checked" : ""}> only blocked / failed</label>
          </div>
          <div id="dns-queries"></div></div>
        <div class="card wide"><h2>Settings</h2>${sectionForm("dns", st.dns)}</div>
      </div>`;
    bindSectionForms($("#page"), () => this.refresh());
    $("#dns-q").oninput = (e) => { this.filter.q = e.target.value; this.renderQueries(); };
    $("#dns-hide-local").onchange = (e) => { this.filter.hideLocal = e.target.checked; this.renderQueries(); };
    $("#dns-blocked").onchange = (e) => { this.filter.onlyBlocked = e.target.checked; this.renderQueries(); };
    $("#dns-reset").onclick = async () => {
      if (!confirm("Clear the query log and the per-device name statistics?")) return;
      await api("POST", "/api/dns/reset-log");
      this.refresh();
    };
    $("#dns-test").onsubmit = async (e) => {
      e.preventDefault();
      const out = $("#dns-test-out");
      out.innerHTML = '<span class="muted">looking up…</span>';
      try {
        const r = await api("POST", "/api/dns/test", { name: $("#dns-test-name").value, type: $("#dns-test-type").value });
        const ok = r.rcode === "NOERROR";
        out.innerHTML = `<div><span class="badge ${ok ? (r.answers.length ? "ok" : "") : "bad"}">${esc(r.rcode)}</span>
          ${r.authoritative ? '<span class="muted small">local answer</span>' : ""}
          ${!ok && r.local_only ? '<span class="muted small">(public names are not resolved in config-only mode)</span>' : ""}
          ${ok && !r.answers.length ? '<span class="muted small">name exists, but has no record of this type</span>' : ""}</div>
          ${r.answers.map((a) => `<div class="mono small">${esc(a.type)} ${esc(a.data)} <span class="muted">ttl ${a.ttl}</span></div>`).join("")}`;
      } catch (err) { out.innerHTML = `<span class="error-text">${esc(err.message)}</span>`; }
    };
    $("#dns-queries").onclick = (e) => {
      const n = e.target.closest("[data-names]");
      if (n) namesModal(n.dataset.names, n.dataset.title);
    };
    await this.refresh();
  },
  async refresh() {
    const [data, queries] = await Promise.all([api("GET", "/api/dns"), api("GET", "/api/dns/queries?limit=500")]);
    this.data = data;
    this.queries = queries;
    this.render();
  },
  render() {
    if (!$("#dns-status")) return;
    const d = this.data, s = d.status, st = s.stats;
    const live = S.status.mode === "live";
    setHTML($("#dns-status"), `<div class="kv">
      <span>DNS server</span><span>${serviceBadge(s)} <span class="muted small">${esc(s.detail || "")}</span></span>
      <span>Upstream</span><span class="mono">${live ? esc(d.upstreams.join(", ") || "none found") : "—"}
        <span class="muted small">(${d.upstream_mode === "auto" ? "from the internet interface" : "custom"})</span></span>
      <span>Internet</span><span>${live ? uplinkBadge(S.status.uplink) : '<span class="muted">not checked</span>'}</span>
      ${st ? `<span>Queries</span><span>${st.queries} <span class="muted small">· ${st.local} local · ${st.forwarded} forwarded ·
        ${st.cached} from cache · ${st.blocked} blocked · ${st.failed} failed</span></span>` : ""}
    </div>`);
    setHTML($("#dns-records"), d.records.length ? `<div class="table-wrap"><table><thead><tr><th>Name</th><th>Address</th><th>Source</th></tr></thead><tbody>
      ${d.records.map((r) => `<tr><td class="mono">${esc(r.name)}</td><td class="mono">${esc(r.ip)}</td><td class="muted">${esc(r.source)}</td></tr>`).join("")}
      </tbody></table></div>` : '<div class="placeholder">No local names yet. Give devices a hostname in the device editor.</div>');
    this.renderQueries();
  },
  renderQueries() {
    const el = $("#dns-queries");
    if (!el) return;
    const live = S.status.mode === "live";
    if (!live) { setHTML(el, '<div class="placeholder">The DNS server does not run in config-only mode.</div>'); return; }
    const f = this.filter, q = f.q.toLowerCase();
    const rows = this.queries.filter((r) => {
      if (f.hideLocal && (r.result === "local" || r.result === "nxdomain")) return false;
      if (f.onlyBlocked && !["blocked", "servfail", "offline", "no upstream", "upstream down", "refused"].includes(r.result)) return false;
      return !q || [r.name, r.client, r.label].some((x) => (x || "").toLowerCase().includes(q));
    }).slice(0, 300);
    setHTML(el, rows.length ? `<div class="table-wrap"><table><thead><tr><th>Time</th><th>Client</th><th>Name</th><th>Type</th><th>Result</th></tr></thead><tbody>
      ${rows.map((r) => `<tr><td class="small muted" style="white-space:nowrap">${new Date(r.time * 1000).toLocaleTimeString()}</td>
        <td><a href="javascript:void 0" data-names="${esc(r.key)}" data-title="${esc(r.label || r.client)}" title="all names of this client">${esc(r.label || r.client)}</a>
          ${r.label ? `<span class="muted small mono">${esc(r.client)}</span>` : ""}</td>
        <td class="mono small">${esc(r.name)}</td><td class="small muted">${esc(r.type)}</td>
        <td><span class="badge ${DNS_RESULT_CLS[r.result] || ""}">${esc(r.result)}</span></td></tr>`).join("")}
      </tbody></table></div>` : '<div class="placeholder">No queries match.</div>');
  },
};

/* ---- Gateway */
function fmtBytes(n) {
  if (n == null) return "—";
  const u = ["B", "kB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1000 && i < u.length - 1) { n /= 1000; i++; }
  return (i === 0 ? n : n.toFixed(n < 10 ? 1 : 0)) + " " + u[i];
}
const fmtRate = (bps) => (bps ? fmtBytes(bps) + "/s" : "—");

PAGES.gateway = {
  data: null,
  filter: { q: "", active: false },
  async enter() {
    const st = await loadSettings();
    $("#page").innerHTML = `<h1>Gateway <span class="muted small">internet access for the lighting network</span></h1>
      <div class="grid">
        <div class="card"><h2>Status</h2><div id="gw-status"></div></div>
        <div class="card"><h2>Today</h2><div id="gw-today"></div></div>
        <div class="card wide">
          <div class="row"><h2>Usage per device</h2><span class="spacer"></span>
            <button class="btn small danger" id="gw-reset">Reset statistics</button></div>
          <div class="toolbar">
            <input class="search" id="gw-q" placeholder="Filter…" value="${esc(this.filter.q)}">
            <label class="row small"><input type="checkbox" id="gw-active" ${this.filter.active ? "checked" : ""}> only devices with traffic or blocked attempts</label>
            <span class="spacer"></span><span class="muted small" id="gw-since"></span>
          </div>
          <div id="gw-usage"></div>
        </div>
        <div class="card wide"><h2>Last 14 days</h2><div id="gw-daily"></div></div>
        <div class="card wide"><h2>Settings</h2>${sectionForm("gateway", st.gateway)}</div>
      </div>`;
    bindSectionForms($("#page"), () => this.refresh());
    $("#gw-q").oninput = (e) => { this.filter.q = e.target.value; this.render(); };
    $("#gw-active").onchange = (e) => { this.filter.active = e.target.checked; this.render(); };
    $("#gw-reset").onclick = async () => {
      if (!confirm("Delete all traffic statistics (totals and history)?")) return;
      await api("POST", "/api/gateway/reset-stats");
      toast("Statistics reset", "ok");
      this.refresh();
    };
    $("#gw-usage").onclick = async (e) => {
      const inet = e.target.closest("[data-inet]");
      if (inet) {
        try {
          await api("PUT", "/api/devices/" + inet.dataset.inet, { allow_internet: inet.dataset.allow !== "1" });
          toast("Saved", "ok");
        } catch (err) { toast(err.message, "error"); }
        this.refresh();
        return;
      }
      const nm = e.target.closest("[data-names]");
      if (nm) { namesModal(nm.dataset.names, nm.dataset.title); return; }
      const add = e.target.closest("[data-add-ip]");
      if (add) {
        if (!S.settings) await loadSettings();
        await PAGES.devices.load();  // groups for the editor
        openDevice(null, { ip: add.dataset.addIp, mac: add.dataset.mac || "" });
        return;
      }
      const open = e.target.closest("[data-dev]");
      if (open) {
        await PAGES.devices.load();
        const d = S.devices.find((x) => x.id === open.dataset.dev);
        if (d) openDevice(d);
      }
    };
    await this.refresh();
  },
  async refresh() {
    this.data = await api("GET", "/api/gateway");
    this.render();
  },
  render() {
    if (!this.data || !$("#gw-status")) return;
    const { status, report, uplink, wan } = this.data;
    const live = S.status.mode === "live";
    const v = (x) => (live ? x : "—");
    setHTML($("#gw-status"), `<div class="kv">
      <span>Gateway</span><span>${serviceBadge(status)} <span class="muted small">${esc(status.detail || "")}</span></span>
      <span>Uplink</span><span>${live ? `<span class="mono">${esc(wan.name)}</span> ${esc(wan.ip || "no address")}` : '<span class="muted">not checked</span>'}</span>
      <span>Internet</span><span>${live ? uplinkBadge(uplink) : '<span class="muted">not checked</span>'}</span>
      <span>Right now</span><span>${v(`↑ ${fmtRate(report.rate.up)} &nbsp; ↓ ${fmtRate(report.rate.down)}`)}</span>
    </div>
    ${live && !report.dynamic ? '<div class="muted small" style="margin-top:8px">This nftables version cannot count unlisted hosts individually; they are shown as one entry.</div>' : ""}`);
    const t = report.daily[0] || { up: 0, down: 0, blocked: 0, active: 0 };
    setHTML($("#gw-today"), `<div class="row" style="gap:28px">
      <div><div class="stat">${v(fmtBytes(t.up))}</div><div class="muted">uploaded</div></div>
      <div><div class="stat">${v(fmtBytes(t.down))}</div><div class="muted">downloaded</div></div>
      <div><div class="stat">${v(t.blocked)}</div><div class="muted">blocked packets</div></div>
      <div><div class="stat">${v(t.active)}</div><div class="muted">active devices</div></div></div>`);
    $("#gw-since").textContent = live ? "totals since " + fmtTime(report.since) : "";

    const q = this.filter.q.trim().toLowerCase();
    const rows = report.rows.filter((r) => {
      if (this.filter.active && !(r.up || r.down || r.blocked)) return false;
      return !q || [r.label, r.ip, r.mac].some((x) => (x || "").toLowerCase().includes(q));
    }).sort((a, b) => (b.today_up + b.today_down + b.today_blocked) - (a.today_up + a.today_down + a.today_blocked)
      || (b.up + b.down) - (a.up + a.down) || ipNum(a.ip) - ipNum(b.ip));
    setHTML($("#gw-usage"), `<div class="table-wrap"><table><thead><tr>
        <th>Device</th><th>IP</th><th>Internet</th><th>Now ↑ / ↓</th><th>Today ↑ / ↓</th><th>Total ↑ / ↓</th>
        <th title="packets dropped because internet access is not allowed">Blocked today / total</th><th>Last activity</th></tr></thead><tbody>
      ${rows.length ? rows.map((r) => {
        let name, access;
        if (r.kind === "device") {
          name = `<a href="javascript:void 0" data-dev="${esc(r.id)}">${esc(r.label)}</a>`;
          access = `<button class="btn small ghost" data-inet="${esc(r.id)}" data-allow="${r.allow ? 1 : 0}" title="click to toggle">${r.allow
            ? '<span style="color:var(--ok)">allowed</span>' : '<span style="color:var(--bad)">blocked</span>'}</button>`;
        } else if (r.kind === "unlisted") {
          name = `<span class="lvl-warn">unlisted host</span>${r.mac ? ` <span class="mono small muted">${esc(r.mac)}</span>` : ""}`;
          access = r.now_listed ? '<span class="muted small">now in device list</span>'
            : `<button class="btn small" data-add-ip="${esc(r.ip)}" data-mac="${esc(r.mac || "")}">Add as device</button>`;
        } else {
          name = `<span class="muted">${esc(r.label)}${r.kind === "deleted" ? " (deleted)" : ""}</span>`;
          access = "";
        }
        if (live && r.kind !== "other") name += ` <a href="javascript:void 0" class="small" data-names="${esc(r.key)}" data-title="${esc(r.label || r.ip)}" title="names this client looked up">names</a>`;
        const last = Math.max(r.last_active || 0, r.last_blocked || 0);
        return `<tr><td>${name}</td><td class="mono">${esc(r.ip)}</td><td>${access}</td>
          <td class="small">${v(r.rate.up || r.rate.down ? `${fmtRate(r.rate.up)} / ${fmtRate(r.rate.down)}` : "—")}</td>
          <td class="small">${v(`${fmtBytes(r.today_up)} / ${fmtBytes(r.today_down)}`)}</td>
          <td class="small">${v(`${fmtBytes(r.up)} / ${fmtBytes(r.down)}`)}</td>
          <td class="small ${r.today_blocked ? "lvl-warn" : ""}">${v(`${r.today_blocked} / ${r.blocked}`)}</td>
          <td class="small muted">${live && last ? ago(last) : "—"}</td></tr>`;
      }).join("") : '<tr><td colspan="8" class="empty">Nothing to show.</td></tr>'}
      </tbody></table></div>`);
    setHTML($("#gw-daily"), `<div class="table-wrap"><table><thead><tr><th>Day</th><th>Uploaded</th><th>Downloaded</th><th>Blocked packets</th><th>Active devices</th></tr></thead><tbody>
      ${report.daily.map((d) => `<tr><td>${esc(new Date(d.day + "T12:00:00").toLocaleDateString())}</td>
        <td>${v(fmtBytes(d.up))}</td><td>${v(fmtBytes(d.down))}</td><td>${v(d.blocked)}</td><td>${v(d.active)}</td></tr>`).join("")}
      </tbody></table></div>`);
  },
};

/* ---- WiFi */
function bars(signal) {
  const n = signal >= 75 ? 4 : signal >= 50 ? 3 : signal >= 25 ? 2 : 1;
  return `<span class="bars" title="${signal}%">${[1, 2, 3, 4].map((i) => `<i class="${i <= n ? "on" : ""}" style="height:${i * 3 + 2}px"></i>`).join("")}</span>`;
}

function uplinkBadge(u) {
  if (!u || u.online == null) return '<span class="muted">checking…</span>';
  return u.online ? '<span class="badge ok">reachable</span>' : '<span class="badge bad">not reachable</span>';
}

PAGES.wifi = {
  scan: null,
  scanning: false,
  data: null,
  async enter() {
    const st = await loadSettings();
    this.data = await api("GET", "/api/wifi");
    const avail = this.data.available;
    $("#page").innerHTML = `<h1>WiFi <span class="muted small">venue / internet connection</span></h1>
      ${avail ? "" : `<div class="banner info">WiFi is controlled on the Pi through NetworkManager and is
        not available here (${esc(this.data.reason)}). Only the country setting below is saved.</div>`}
      <div class="grid">
        ${avail ? `
        <div class="card"><div class="row"><h2>Connection</h2><span class="spacer"></span>
          <label class="row small"><input type="checkbox" id="w-radio"> WiFi on</label></div>
          <div id="w-status"></div>
          <div class="form-actions"><button class="btn" id="w-disc">Disconnect</button>
            <button class="btn" id="w-check">Check internet</button></div>
        </div>
        <div class="card"><h2>Connecting</h2><div id="w-job"></div>
          <div class="muted small" style="margin-top:10px">WPA/WPA2/WPA3 personal (password) and open networks are supported.
          Networks that need a login page in the browser (captive portal) or a username (enterprise) cannot be used by the Pi.</div>
        </div>
        <div class="card wide"><div class="row"><h2>Available networks</h2><span class="spacer"></span>
          <button class="btn small" id="w-hidden">Hidden network…</button>
          <button class="btn small primary" id="w-scan">Scan</button></div>
          <div id="w-scan-list"></div></div>
        <div class="card wide"><h2>Saved networks</h2>
          <div class="muted small" style="margin-bottom:8px">The Pi connects automatically to saved networks in range, highest priority first.</div>
          <div id="w-saved"></div></div>` : ""}
        <div class="card wide"><h2>Settings</h2>${sectionForm("wifi", st.wifi)}
          <div class="muted small" style="margin-top:8px">The WiFi interface is set on the Ethernet page (internet interface).</div></div>
      </div>`;
    bindSectionForms($("#page"));
    if (!avail) return;
    $("#w-radio").onchange = (e) => this.act("POST", "/api/wifi/radio", { enabled: e.target.checked }, e.target.checked ? "WiFi on" : "WiFi off");
    $("#w-disc").onclick = () => this.act("POST", "/api/wifi/disconnect", {}, "Disconnected");
    $("#w-check").onclick = async () => { await api("POST", "/api/uplink/check"); this.refresh(); };
    $("#w-scan").onclick = () => this.doScan();
    $("#w-hidden").onclick = () => this.connectDialog(null, true);
    $("#w-scan-list").onclick = (e) => {
      const b = e.target.closest("[data-ssid]");
      if (b) this.connectDialog(this.scan.find((n) => n.ssid === b.dataset.ssid));
    };
    $("#w-saved").onclick = (e) => {
      const c = e.target.closest("[data-up]"), f = e.target.closest("[data-forget]");
      if (c) this.act("POST", "/api/wifi/connect", { uuid: c.dataset.up }, null);
      if (f && confirm("Forget this network and its password?")) this.act("DELETE", "/api/wifi/saved/" + f.dataset.forget, {}, "Network forgotten");
    };
    $("#w-saved").onchange = (e) => {
      const tr = e.target.closest("tr[data-uuid]");
      if (!tr) return;
      const body = e.target.dataset.f === "auto" ? { autoconnect: e.target.checked } : { priority: Number(e.target.value) };
      this.act("PUT", "/api/wifi/saved/" + tr.dataset.uuid, body, "Saved");
    };
    this.render();
    if (!this.scan) this.doScan();
  },
  async act(method, path, body, okMsg) {
    try { await api(method, path, body); if (okMsg) toast(okMsg, "ok"); }
    catch (err) { toast(err.message, "error"); }
    await this.refresh();
  },
  async refresh() {
    if (!this.data || !this.data.available) return;
    this.data = await api("GET", "/api/wifi");
    this.render();
  },
  async doScan() {
    if (this.scanning) return;
    this.scanning = true;
    this.renderScan();
    try { this.scan = await api("POST", "/api/wifi/scan"); }
    catch (err) { toast("Scan failed: " + err.message, "error"); }
    this.scanning = false;
    this.renderScan();
  },
  render() {
    const d = this.data, dev = d.device || {};
    if (!$("#w-status")) return;
    $("#w-radio").checked = !!d.radio;
    const connected = (dev.state || "").startsWith("connected");
    setHTML($("#w-status"), `<div class="kv">
      <span>Interface</span><span class="mono">${esc(d.interface)}</span>
      <span>State</span><span>${connected ? '<span class="badge ok">connected</span>' : `<span class="badge">${esc(dev.state || "unknown")}</span>`}</span>
      <span>Network</span><span>${connected ? esc(d.ssid) + (d.signal != null ? " " + bars(d.signal) : "") : "—"}</span>
      <span>Address</span><span class="mono">${esc((dev.addresses || []).join(", ") || "—")}</span>
      <span>Gateway</span><span class="mono">${esc(dev.gateway || "—")}</span>
      <span>DNS</span><span class="mono">${esc((dev.dns || []).join(", ") || "—")}</span>
      <span>Internet</span><span>${uplinkBadge(d.uplink)}</span>
    </div>${d.error ? `<div class="error-text small" style="margin-top:8px">${esc(d.error)}</div>` : ""}
    ${connected && d.uplink && d.uplink.online === false ? '<div class="small lvl-warn" style="margin-top:8px">Connected, but the internet is not reachable. The network may require a browser login (captive portal).</div>' : ""}`);
    const j = d.job;
    setHTML($("#w-job"), !j ? '<div class="muted">Pick a network below to connect.</div>'
      : j.state === "running" ? `<div class="badge warn">connecting to ${esc(j.ssid)}… (up to 45 s)</div>`
      : j.state === "ok" ? `<div class="badge ok">${esc(j.message)}</div> <span class="muted small">${ago(j.finished)}</span>`
      : `<div class="badge bad">failed: ${esc(j.ssid)}</div><div class="error-text small" style="margin-top:6px">${esc(j.message)}</div>`);
    const saved = d.saved || [];
    setHTML($("#w-saved"), saved.length ? `<div class="table-wrap"><table><thead><tr><th>Network</th><th>Status</th><th>Auto-connect</th><th style="width:110px">Priority</th><th></th></tr></thead><tbody>
      ${saved.map((n) => `<tr data-uuid="${esc(n.uuid)}"><td>${esc(n.ssid || n.name)}${n.name !== n.ssid ? ` <span class="muted small">(${esc(n.name)})</span>` : ""}</td>
        <td>${n.active ? '<span class="badge ok">connected</span>' : ""}</td>
        <td><input type="checkbox" data-f="auto" ${n.autoconnect ? "checked" : ""}></td>
        <td><input type="number" data-f="prio" value="${n.priority}"></td>
        <td style="text-align:right">${n.active ? "" : `<button class="btn small" data-up="${esc(n.uuid)}">Connect</button>`}
          <button class="btn small danger" data-forget="${esc(n.uuid)}">Forget</button></td></tr>`).join("")}
      </tbody></table></div>` : '<div class="placeholder">No saved networks yet.</div>');
    this.renderScan();
  },
  renderScan() {
    const el = $("#w-scan-list");
    if (!el) return;
    $("#w-scan").disabled = this.scanning;
    $("#w-scan").textContent = this.scanning ? "Scanning…" : "Scan";
    const busy = this.data.job && this.data.job.state === "running";
    if (!this.scan) { setHTML(el, `<div class="placeholder">${this.scanning ? "Scanning…" : "Not scanned yet."}</div>`); return; }
    setHTML(el, this.scan.length ? `<div class="table-wrap"><table><thead><tr><th>Network</th><th>Signal</th><th>Security</th><th>Band</th><th></th></tr></thead><tbody>
      ${this.scan.map((n) => `<tr><td>${esc(n.ssid)} ${n.in_use ? '<span class="badge ok">connected</span>' : n.saved ? '<span class="badge">saved</span>' : ""}</td>
        <td>${bars(n.signal)} <span class="muted small">${n.signal}%</span></td>
        <td class="small">${n.security ? esc(n.security) : '<span class="lvl-warn">open</span>'}</td>
        <td class="small muted">${esc(n.bands.join(", "))}</td>
        <td style="text-align:right">${n.in_use ? "" : `<button class="btn small" data-ssid="${esc(n.ssid)}" ${busy ? "disabled" : ""}>Connect</button>`}</td></tr>`).join("")}
      </tbody></table></div>` : '<div class="placeholder">No networks found.</div>');
  },
  connectDialog(net, hidden = false) {
    const secured = hidden || !!(net && net.security);
    const m = openModal(`<div class="modal-head"><h2>${hidden ? "Hidden network" : "Connect to " + esc(net.ssid)}</h2>
        <span class="spacer"></span><button class="btn ghost small" data-close>✕</button></div>
      <form id="wc" class="form">
        ${hidden ? '<label>Network (SSID)</label><input id="wc-ssid">' : ""}
        ${secured ? `<label>Password</label><div><input id="wc-pw" type="password" autocomplete="new-password">
          <div class="check small"><input type="checkbox" id="wc-show"><label for="wc-show">show</label></div>
          ${net && net.saved ? '<div class="help">Leave empty to use the saved password.</div>' : ""}
          ${hidden ? '<div class="help">Leave empty for an open network.</div>' : ""}</div>` : ""}
        ${!secured ? '<div></div><div class="lvl-warn">This network is open (unencrypted).</div>' : ""}
      </form>
      <div class="form-actions"><button class="btn primary" id="wc-go">Connect</button><button class="btn" data-close>Cancel</button></div>`);
    $$("[data-close]", m).forEach((b) => b.onclick = closeModal);
    const pw = $("#wc-pw", m);
    if ($("#wc-show", m)) $("#wc-show", m).onchange = (e) => { pw.type = e.target.checked ? "text" : "password"; };
    const go = async () => {
      const body = { ssid: hidden ? $("#wc-ssid").value : net.ssid, password: pw ? pw.value : "", hidden };
      try { await api("POST", "/api/wifi/connect", body); closeModal(); toast("Connecting…"); }
      catch (err) { toast(err.message, "error"); return; }
      this.refresh();
    };
    $("#wc-go", m).onclick = go;
    $("#wc", m).onsubmit = (e) => { e.preventDefault(); go(); };
    $("#wc", m).addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); go(); } });
    (hidden ? $("#wc-ssid") : pw || $("#wc-go"))?.focus();
  },
};

/* ---- Ethernet */
PAGES.ethernet = {
  data: null,
  async enter() {
    this.data = await api("GET", "/api/network");
    const live = S.status.mode === "live";
    $("#page").innerHTML = `<h1>Ethernet <span class="muted small">lighting network</span></h1>
      ${live ? "" : `<div class="banner info">In config-only mode these settings are only saved. They are
        applied to the interface when lightnet starts on the Pi.</div>`}
      <div class="grid">
        <div class="card"><h2>Status</h2><div id="eth-status"></div></div>
        <div class="card"><h2>How changes are applied</h2><div class="small muted">
          ${live ? `Changes to addresses or the interface are applied immediately. If you change the server IP, open the
          new address in your browser and confirm within 2 minutes, otherwise the previous settings come back
          automatically. Global DHCP gateway/DNS that point to this server follow the new address.`
          : "Nothing is applied on this machine."}</div></div>
        <div class="card wide"><h2>Settings</h2>${sectionForm("network", this.data.settings)}</div>
      </div>`;
    const form = $(".settings-form");
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const values = collectSection("network", form);
        const res = await api("POST", "/api/network/apply", values);
        S.settings = null;
        if (res.pending) this.movedDialog(res.pending); else toast("Saved", "ok");
        await tick();
        this.refresh();
      } catch (err) { toast(err.message, "error"); }
    });
    this.render();
  },
  async refresh() { this.data = await api("GET", "/api/network"); this.render(); },
  render() {
    const el = $("#eth-status");
    if (!el) return;
    const st = this.data.status, i = this.data.interfaces.lan, dev = st.device;
    const live = S.status.mode === "live";
    setHTML(el, `<div class="kv">
      <span>Interface</span><span class="mono">${esc(i.name)}</span>
      <span>Link</span><span>${!live ? '<span class="muted">not checked</span>' : i.up ? '<span class="badge ok">up</span>' : '<span class="badge bad">down (no cable?)</span>'}</span>
      <span>Configured</span><span class="mono">${esc(st.addresses.join(", "))}</span>
      <span>Active</span><span class="mono">${live ? esc((dev && dev.addresses.join(", ")) || i.ip || "none") : "—"}</span>
      <span>MAC</span><span class="mono">${esc(i.mac || (dev && dev.mac) || "—")}</span>
      <span>Managed by</span><span>${st.managed ? `lightnet <span class="muted small">(NetworkManager profile ${esc(st.profile)}${dev ? ", " + esc(dev.state) : ""})</span>` : "the OS (not lightnet)"}</span>
    </div>
    ${live && st.nm_available === false ? '<div class="error-text small" style="margin-top:8px">NetworkManager (nmcli) not found: the interface cannot be configured.</div>' : ""}
    ${st.error ? `<div class="error-text small" style="margin-top:8px">${esc(st.error)}</div>` : ""}`);
  },
  movedDialog(p) {
    if (p.new_ip === p.old_ip) {
      toast("Applied. Confirm with 'Keep new settings' at the top within 2 minutes.", "warn", 8000);
      return;
    }
    const url = `${location.protocol}//${p.new_ip}${location.port ? ":" + location.port : ""}/`;
    openModal(`<div class="modal-head"><h2>Server address changed</h2></div>
      <p>The server now uses <b class="mono">${esc(p.new_ip)}</b>. Open the new address, log in and click
      <b>Keep new settings</b> within 2 minutes. Otherwise it goes back to <span class="mono">${esc(p.old_ip)}</span>.</p>
      <p class="muted small">Your computer needs an address in the same network to reach it.</p>
      <div class="form-actions"><a class="btn primary" href="${esc(url)}">Open ${esc(url)}</a>
        <button class="btn" onclick="closeModal()">Stay here</button></div>`);
  },
};

/* ---- Settings */
PAGES.settings = {
  async enter() {
    const st = await loadSettings();
    const backups = await api("GET", "/api/backups");
    $("#page").innerHTML = `<h1>Settings</h1>
      <div class="grid">
        <div class="card wide"><h2>DHCP</h2>${sectionForm("dhcp", st.dhcp)}</div>
        <div class="card wide"><h2>Web interface</h2>${sectionForm("web", st.web)}</div>
        <div class="card wide"><h2>Software update</h2>
          <div id="upd-status"></div>
          <div class="form-actions"><button class="btn" id="upd-check">Check for updates</button>
            <button class="btn primary" id="upd-install">Install update &amp; restart</button></div>
          <div id="upd-job" style="margin-top:12px"></div>
          <h3>Source</h3>${sectionForm("update", st.update)}
        </div>
        <div class="card wide"><h2>Configuration file</h2>
          <div class="kv" style="margin-bottom:12px"><span>Location</span><span class="mono">${esc(S.status.config_dir)}</span></div>
          <div class="row">
            <a class="btn" href="/api/config/export">Export config</a>
            <label class="btn">Import config…<input type="file" id="imp" accept=".json,application/json" hidden></label>
            <button class="btn" id="mk-backup">Create backup now</button>
          </div>
          <h3>Backups</h3>
          <div class="muted small" style="margin-bottom:8px">A backup is made automatically before changes (at most every 5 minutes) and before imports/restores. The newest 30 are kept.</div>
          <div class="table-wrap"><table><thead><tr><th>Backup</th><th>Time</th><th>Size</th><th></th></tr></thead><tbody>
          ${backups.length ? backups.map((b) => `<tr><td class="mono small">${esc(b.name)}</td><td class="small">${fmtTime(b.time)}</td>
            <td class="small muted">${(b.size / 1024).toFixed(1)} KB</td>
            <td style="text-align:right"><a class="btn small" href="/api/backups/${encodeURIComponent(b.name)}">Download</a>
            <button class="btn small" data-restore="${esc(b.name)}">Restore</button></td></tr>`).join("")
            : '<tr><td colspan="4" class="empty">No backups yet.</td></tr>'}
          </tbody></table></div>
        </div>
      </div>`;
    bindSectionForms($("#page"));
    $("#imp").onchange = async (e) => {
      const f = e.target.files[0];
      if (!f) return;
      try {
        const data = JSON.parse(await f.text());
        if (!confirm(`Replace the whole configuration with ${f.name}? A backup of the current config is made first.`)) return;
        await api("POST", "/api/config/import", data);
        toast("Config imported", "ok");
        this.enter();
      } catch (err) { toast("Import failed: " + err.message, "error"); }
      e.target.value = "";
    };
    $("#mk-backup").onclick = async () => { await api("POST", "/api/backups"); toast("Backup created", "ok"); this.enter(); };
    $$("[data-restore]").forEach((b) => b.onclick = async () => {
      if (!confirm(`Restore ${b.dataset.restore}? The current config is backed up first.`)) return;
      try { await api("POST", `/api/backups/${encodeURIComponent(b.dataset.restore)}/restore`); toast("Restored", "ok"); this.enter(); }
      catch (err) { toast(err.message, "error"); }
    });
    $("#upd-check").onclick = () => this.updAct("check");
    $("#upd-install").onclick = () => {
      const u = this.upd;
      const n = u && u.commits ? u.commits.length : 0;
      if (!confirm(`Install the update${n ? ` (${n} new commit${n > 1 ? "s" : ""})` : ""} and restart lightnet?\n\n`
        + "DHCP and the web UI are unavailable for a few seconds. Leases are kept.")) return;
      this.updAct("install");
    };
    await this.refresh();
  },
  upd: null,
  restarting: false,
  async updAct(what) {
    try { await api("POST", "/api/update/" + what); }
    catch (err) { toast(err.message, "error"); }
    await this.refresh();
  },
  async refresh() {
    if (!$("#upd-status") || this.restarting) return;
    const u = this.upd = await api("GET", "/api/update");
    const short = (sha) => sha ? esc(sha.slice(0, 7)) : "—";
    const running = u.job && u.job.state === "running";
    let avail = '<span class="muted">not checked yet</span>';
    if (u.available === true) avail = '<span class="badge warn">update available</span>';
    if (u.available === false) avail = '<span class="badge ok">up to date</span>';
    setHTML($("#upd-status"), `<div class="kv">
      <span>Installed</span><span>v${esc(S.status.version)} · <span class="mono">${short(u.local && u.local.sha)}</span>
        ${u.local ? `<span class="muted small">${esc(u.local.subject)} (${fmtTime(u.local.time)})</span>` : ""}</span>
      <span>Repository</span><span class="mono">${esc(u.repo_url || "not configured")} <span class="muted">(${esc(u.branch)})</span></span>
      <span>Status</span><span>${avail} ${u.checked_at ? `<span class="muted small">checked ${ago(u.checked_at)}</span>` : ""}</span>
    </div>
    ${!u.git ? '<div class="error-text small" style="margin-top:8px">git is not installed on this machine (sudo apt install git).</div>' : ""}
    ${u.git && !u.is_repo ? `<div class="lvl-warn small" style="margin-top:8px">${esc(u.install_dir)} is not a git clone, so updates cannot be installed. Reinstall with git clone (see README).</div>` : ""}
    ${!u.live ? '<div class="muted small" style="margin-top:8px">Config-only mode: you can check for updates, but they are only installed on the Pi.</div>' : ""}
    ${u.error && !running ? `<div class="error-text small" style="margin-top:8px">${esc(u.error)}</div>` : ""}
    ${u.commits && u.commits.length ? `<h3>New commits</h3><div class="table-wrap"><table><tbody>
      ${u.commits.map((c) => `<tr><td class="mono small">${short(c.sha)}</td><td>${esc(c.subject)}</td>
        <td class="muted small">${esc(c.author)}</td><td class="muted small">${fmtTime(c.time)}</td></tr>`).join("")}
      </tbody></table></div>` : ""}`);
    $("#upd-check").disabled = running || !u.git;
    $("#upd-install").disabled = running || !u.live || !u.is_repo || u.available === false;
    const j = u.job;
    setHTML($("#upd-job"), !j ? "" : `<div class="${j.state === "error" ? "error-text" : j.state === "running" ? "lvl-warn" : "muted"} small">
      ${j.state === "running" ? (j.kind === "install" ? "Installing…" : "Checking…") : esc(j.message)}</div>
      ${j.log.length ? `<div class="mono small muted" style="margin-top:6px">${j.log.map(esc).join("<br>")}</div>` : ""}`);
    if (j && j.state === "restarting") this.waitForRestart();
  },
  waitForRestart() {
    if (this.restarting) return;
    this.restarting = true;
    stopPolling();
    openModal(`<div class="modal-head"><h2>Restarting…</h2></div>
      <p>lightnet is restarting with the new version. This page reloads automatically.</p>
      <p class="muted small" id="rs-info">waiting for the server…</p>`);
    const started = Date.now();
    const poll = async () => {
      if (Date.now() - started > 4000) {
        try {
          const r = await fetch("/api/session", { cache: "no-store" });
          if (r.ok) { location.reload(); return; }
        } catch (e) { /* still down */ }
      }
      const info = $("#rs-info");
      if (info) info.textContent = `waiting for the server… ${Math.round((Date.now() - started) / 1000)} s`;
      if (Date.now() - started > 120000 && info) info.textContent = "The server did not come back within 2 minutes. Check it with: journalctl -u lightnet";
      setTimeout(poll, 2000);
    };
    poll();
  },
};

/* ---- Log */
PAGES.log = {
  async enter() {
    const f = S.logFilter;
    $("#page").innerHTML = `<h1>Log</h1>
      <div class="toolbar">
        <input class="search" id="log-q" placeholder="Filter…" value="${esc(f.q)}">
        <select id="log-src" style="width:auto"><option value="">all sources</option>
          ${["system", "config", "devices", "dhcp", "dns", "gateway", "network", "wifi", "uplink", "update", "web"].map((s) => `<option ${f.source === s ? "selected" : ""}>${s}</option>`).join("")}</select>
        <label class="row small"><input type="checkbox" id="log-debug" ${f.debug ? "checked" : ""}> show offers &amp; renewals</label>
        <span class="spacer"></span><span class="muted small">since server start, newest first</span>
      </div>
      <div class="table-wrap"><table><tbody id="log-body"></tbody></table></div>`;
    $("#log-q").oninput = (e) => { f.q = e.target.value; this.render(); };
    $("#log-src").onchange = (e) => { f.source = e.target.value; this.render(); };
    $("#log-debug").onchange = (e) => { f.debug = e.target.checked; this.render(); };
    this.render();
  },
  refresh() { this.render(); },
  render() {
    const f = S.logFilter, q = f.q.toLowerCase();
    const list = S.events.filter((e) => (f.debug || e.level !== "debug") && (!f.source || e.source === f.source)
      && (!q || e.message.toLowerCase().includes(q))).slice().reverse();
    $("#log-body").innerHTML = list.length ? list.map(eventRow).join("") : '<tr><td class="empty">No events.</td></tr>';
  },
};

/* ------------------------------------------------------------------ boot */

(async () => {
  try {
    const s = await api("GET", "/api/session");
    if (s.logged_in) startApp(); else showLogin();
  } catch (e) { showLogin(); }
})();
