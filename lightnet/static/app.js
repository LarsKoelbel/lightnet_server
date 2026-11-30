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
  $("#mode-badge").innerHTML = live
    ? '<span class="badge ok">● live</span>'
    : '<span class="badge warn">● config-only</span>';
  $("#banner").innerHTML = live ? "" :
    `<div class="banner warn"><b>Config-only mode.</b> Every change is saved to
     <code>${esc(st.config_dir)}</code>, but DHCP, DNS and the gateway are not running on this machine.
     Copy the config folder to the Pi (or use export/import in Settings) to apply it.</div>`;
}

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
    { k: "lan_interface", label: "Lighting network interface", type: "text", help: "Interface DHCP/DNS are served on, e.g. eth0." },
    { k: "server_ip", label: "Server IP", type: "ip", help: "Static address of this server on the lighting network. This does not change the OS network config; set the same address there." },
    { k: "netmask", label: "Netmask", type: "ip" },
    { k: "wan_interface", label: "Internet interface", type: "text", help: "Interface with the venue/internet connection, e.g. wlan0." },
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
    { k: "resolve_bare_names", label: "Bare names", type: "bool", text: "also resolve names without the domain (e.g. 'foh')" },
    { k: "upstream_mode", label: "Upstream DNS", type: "select", options: [["auto", "automatic (from the internet interface)"], ["custom", "custom servers"]] },
    { k: "upstream_servers", label: "Custom upstream servers", type: "iplist", help: "Used when upstream mode is 'custom'." },
    { k: "ttl", label: "TTL for local names", type: "int", help: "Seconds." },
  ],
  gateway: [
    { k: "enabled", label: "Internet gateway", type: "bool", text: "enabled (share the internet connection)" },
    { k: "default_allow_internet", label: "New devices", type: "bool", text: "allow internet access by default" },
    { k: "metering", label: "Metering", type: "bool", text: "count traffic per device" },
    { k: "log_blocked", label: "Blocked attempts", type: "bool", text: "log devices that try to reach the internet without permission" },
  ],
  wifi: [
    { k: "country", label: "Country code", type: "text", help: "Regulatory domain, 2 letters (e.g. DE)." },
    { k: "wpa_supplicant_path", label: "wpa_supplicant.conf", type: "text" },
  ],
  web: [
    { k: "pin", label: "PIN", type: "text", help: "At least 4 characters. Changing it logs out all other sessions." },
    { k: "session_hours", label: "Stay logged in", type: "int", help: "Hours." },
    { k: "allow_wan_access", label: "Access from venue wifi", type: "bool", text: "allow the web UI on the internet interface", help: "Off: the UI is only reachable from the lighting network." },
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
    case "ranges":
      return `<div id="${id}" class="ranges">${(v || []).map(rangeRow).join("")}
        <button type="button" class="btn small" data-add-range="${id}">+ add range</button></div>`;
    default:
      return `<input id="${id}" value="${esc(v)}" ${f.type === "ip" ? 'class="mono"' : ""}>`;
  }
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
    else if (f.type === "ranges") {
      out[f.k] = $$(".ranges-row", el).map((row) => ({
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

function notImplemented(what) {
  return `<div class="banner info"><b>Preview.</b> ${esc(what)} is not implemented yet. The settings on this
    page are real and saved, but nothing is applied to the network yet.</div>`;
}

/* ------------------------------------------------------------------ pages */

const STATE_BADGE = {
  running: ["ok", "running"], stopped: ["", "stopped"], error: ["bad", "error"],
  disabled: ["", "disabled"], config_only: ["warn", "not started"], not_implemented: ["info", "planned"],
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
    const used = st.pool.size - st.pool.free;
    const pct = st.pool.size ? Math.min(100, (100 * used) / st.pool.size) : 0;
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
          <span>Internet</span><span>${iface(st.interfaces.wan)}</span>
        </div></div>
        <div class="card"><h2>Devices</h2>
          <div class="row" style="gap:28px">
            <div><div class="stat">${S.devices.length}</div><div class="muted">known</div></div>
            <div><div class="stat">${live ? leased : "—"}</div><div class="muted">active lease</div></div>
            <div><div class="stat">${blocked}</div><div class="muted">no internet</div></div>
          </div></div>
        <div class="card"><h2>DHCP pool</h2>
          <div class="bar"><div style="width:${pct}%"></div></div>
          <div class="muted">${used} of ${st.pool.size} used · ${st.pool.free} free · ${st.pool.assigned_in_pool} devices in pool</div>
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
  async load() { S.devices = await api("GET", "/api/devices"); },
  async enter() {
    await Promise.all([this.load(), S.settings ? null : loadSettings()]);
    $("#page").innerHTML = `
      <div class="row"><h1>Devices</h1><span class="spacer"></span>
        <button class="btn primary" id="add-dev">+ Add device</button></div>
      <div class="toolbar">
        <input class="search" id="dev-q" placeholder="Search name, IP, MAC, note…" value="${esc(S.filter.q)}">
        <label class="row small"><input type="checkbox" id="dev-lease" ${S.filter.lease ? "checked" : ""}> active lease only</label>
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
        </tr></thead>
        <tbody id="dev-body"></tbody></table></div>`;
    $("#add-dev").onclick = () => openDevice(null);
    $("#dev-q").oninput = (e) => { S.filter.q = e.target.value; this.renderTable(); };
    $("#dev-lease").onchange = (e) => { S.filter.lease = e.target.checked; this.renderTable(); };
    $$("th[data-sort]").forEach((th) => th.onclick = () => {
      const k = th.dataset.sort;
      S.sort = { key: k, dir: S.sort.key === k ? -S.sort.dir : 1 };
      this.renderTable();
    });
    $("#sel-all").onchange = (e) => {
      this.visible().forEach((d) => e.target.checked ? S.sel.add(d.id) : S.sel.delete(d.id));
      this.renderTable();
    };
    $("#dev-body").onclick = (e) => {
      const tr = e.target.closest("tr[data-id]");
      if (!tr) return;
      const id = tr.dataset.id;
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
    $("#tag-filter").onclick = (e) => {
      const t = e.target.closest(".tag");
      if (!t) return;
      S.filter.tags.has(t.dataset.tag) ? S.filter.tags.delete(t.dataset.tag) : S.filter.tags.add(t.dataset.tag);
      this.renderTable();
    };
    this.renderTable();
  },
  async refresh() { await this.load(); this.renderTable(); },
  visible() {
    const q = S.filter.q.trim().toLowerCase();
    let list = S.devices.filter((d) => {
      if (S.filter.lease && !(d.lease && d.lease.state === "bound")) return false;
      for (const t of S.filter.tags) if (!d.tags.includes(t)) return false;
      if (!q) return true;
      return [d.internal_name, d.own_name, d.hostname, d.ip, d.mac, d.note, d.tags.join(" "),
        d.lease && d.lease.vendor_class].some((x) => (x || "").toLowerCase().includes(q));
    });
    const key = {
      name: (d) => devName(d).toLowerCase(), ip: (d) => ipNum(d.ip), mac: (d) => d.mac,
      seen: (d) => (d.lease && d.lease.last_seen) || 0,
    }[S.sort.key];
    list.sort((a, b) => (key(a) < key(b) ? -1 : key(a) > key(b) ? 1 : 0) * S.sort.dir);
    return list;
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
    body.innerHTML = list.length ? list.map((d) => {
      const l = d.lease;
      const lstate = l ? l.state : "";
      const ltitle = !live ? "lease state unavailable in config-only mode"
        : l ? `${l.state}${l.expires ? " · expires " + fmtTime(l.expires) : ""}` : "no lease yet";
      const sub = d.internal_name && d.own_name ? d.own_name : "";
      return `<tr class="clickable ${S.sel.has(d.id) ? "selected" : ""}" data-id="${esc(d.id)}">
        <td><input type="checkbox" class="sel" ${S.sel.has(d.id) ? "checked" : ""}></td>
        <td title="${esc(ltitle)}">${live ? `<span class="ldot ${esc(lstate)}"></span>` : ""}</td>
        <td><div class="name-main">${esc(devName(d))}${d.dhcp_enabled ? "" : ' <span class="badge">DHCP off</span>'}</div>
            ${sub ? `<div class="name-sub">${esc(sub)}</div>` : ""}</td>
        <td class="mono">${esc(d.ip)}${d.in_pool ? "" : ' <span class="badge" title="fixed address outside the pool">fixed</span>'}
            ${d.pending_ip_change ? `<div class="name-sub" title="device still holds its old lease">still on ${esc(l.ip)}</div>` : ""}</td>
        <td class="mono small">${esc(d.mac)}</td>
        <td class="mono small">${esc(d.effective.fqdn)}</td>
        <td>${d.tags.map((t) => `<span class="tag ${S.filter.tags.has(t) ? "on" : ""}" data-tag="${esc(t)}">${esc(t)}</span>`).join("")}</td>
        <td><button class="btn small ghost" data-inet title="click to toggle">${d.allow_internet ? '<span style="color:var(--ok)">allowed</span>' : '<span style="color:var(--bad)">blocked</span>'}</button></td>
        <td class="small muted" title="${esc(l ? fmtTime(l.last_seen) : "")}">${live && l ? ago(l.last_seen) : "—"}</td>
      </tr>`;
    }).join("") : `<tr><td colspan="9" class="empty">${S.devices.length ? "No device matches the filter." :
      "No devices yet. Devices appear here automatically when they request an address, or add one manually."}</td></tr>`;
    this.renderBulk();
  },
  renderBulk() {
    const n = S.sel.size;
    const el = $("#bulk");
    if (!n) { el.innerHTML = ""; return; }
    el.innerHTML = `<div class="bulkbar"><b>${n} selected</b>
      <button class="btn small" data-b="allow">Allow internet</button>
      <button class="btn small" data-b="block">Block internet</button>
      <button class="btn small" data-b="addtag">Add tag…</button>
      <button class="btn small" data-b="rmtag">Remove tag…</button>
      <button class="btn small danger" data-b="delete">Delete</button>
      <span class="spacer"></span><button class="btn small ghost" data-b="clear">Clear selection</button></div>`;
    el.onclick = async (e) => {
      const b = e.target.dataset.b;
      if (!b) return;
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

function openDevice(dev) {
  const isNew = !dev;
  const st = S.settings;
  const d = dev || { mac: "", ip: "", internal_name: "", hostname: "", gateway: null, dns_servers: null,
    lease_time: null, allow_internet: st.gateway.default_allow_internet, dhcp_enabled: true, note: "", tags: [] };
  const defGw = st.dhcp.offer_gateway ? st.dhcp.gateway : "none";
  const defDns = st.dhcp.offer_dns && st.dhcp.dns_servers.length ? st.dhcp.dns_servers.join(", ") : "none";
  const gwVal = d.gateway === null ? "" : d.gateway === "" ? "none" : d.gateway;
  const dnsVal = d.dns_servers === null ? "" : d.dns_servers.length ? d.dns_servers.join(", ") : "none";
  const l = d.lease;
  const live = S.status.mode === "live";
  const m = openModal(`
    <div class="modal-head"><h2>${isNew ? "Add device" : esc(devName(d))}</h2><span class="spacer"></span>
      <button class="btn ghost small" data-close>✕</button></div>
    ${isNew ? "" : `<div class="info"><div class="kv small">
      <span>Reported name</span><span>${esc(d.own_name || "—")}</span>
      <span>Vendor class</span><span>${esc((l && l.vendor_class) || "—")}</span>
      <span>Lease</span><span>${!live ? "not available in config-only mode" : l ? `${esc(l.state)} · ${esc(l.ip || "")}${l.expires ? " · expires " + fmtTime(l.expires) : ""}` : "no lease yet"}</span>
      <span>Last seen</span><span>${live && l ? fmtTime(l.last_seen) : "—"}</span>
      <span>Added</span><span>${esc(d.created || "")} (${d.source === "dhcp" ? "automatically" : "manually"})</span>
    </div></div>`}
    <form id="dev-form" class="form">
      <label>Name</label><div><input id="d-name" value="${esc(d.internal_name)}" placeholder="${esc(d.own_name || "e.g. FOH grandMA3")}">
        <div class="help">Display name in this tool.</div></div>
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

/* ---- DNS (preview) */
PAGES.dns = {
  async enter() {
    await Promise.all([loadSettings(), PAGES.devices.load()]);
    const st = S.settings;
    const named = S.devices.filter((d) => d.hostname).sort((a, b) => a.hostname.localeCompare(b.hostname));
    $("#page").innerHTML = `<h1>DNS</h1>${notImplemented("The DNS server")}
      <div class="grid">
        <div class="card wide"><h2>Local names</h2>
          <div class="muted small" style="margin-bottom:10px">Derived from the hostnames set on the devices. Everything else will be forwarded upstream.</div>
          <div class="table-wrap"><table><thead><tr><th>Name</th>${st.dns.resolve_bare_names ? "<th>Also</th>" : ""}<th>Address</th><th>Device</th></tr></thead><tbody>
          ${named.length ? named.map((d) => `<tr><td class="mono">${esc(d.effective.fqdn)}</td>${st.dns.resolve_bare_names ? `<td class="mono muted">${esc(d.hostname)}</td>` : ""}
            <td class="mono">${esc(d.ip)}</td><td>${esc(devName(d))}</td></tr>`).join("")
            : `<tr><td colspan="4" class="empty">No device has a hostname yet. Set one in the device editor.</td></tr>`}
          </tbody></table></div></div>
        <div class="card wide"><h2>Settings</h2>${sectionForm("dns", st.dns)}</div>
      </div>`;
    bindSectionForms($("#page"), () => this.enter());
  },
};

/* ---- Gateway (preview) */
PAGES.gateway = {
  async enter() {
    await Promise.all([loadSettings(), PAGES.devices.load()]);
    const st = S.settings;
    const list = [...S.devices].sort((a, b) => ipNum(a.ip) - ipNum(b.ip));
    $("#page").innerHTML = `<h1>Gateway</h1>${notImplemented("Internet sharing and traffic metering")}
      <div class="grid">
        <div class="card"><h2>Status</h2><div class="kv">
          <span>Internet uplink</span><span class="muted">unknown (not implemented yet)</span>
          <span>Forwarding</span><span class="muted">not managed yet</span>
        </div></div>
        <div class="card"><h2>Settings</h2>${sectionForm("gateway", st.gateway)}</div>
        <div class="card wide"><h2>Internet access per device</h2>
          <div class="table-wrap"><table><thead><tr><th>Device</th><th>IP</th><th>Access</th><th>Traffic</th><th>Blocked attempts</th></tr></thead><tbody>
          ${list.length ? list.map((d) => `<tr><td>${esc(devName(d))}</td><td class="mono">${esc(d.ip)}</td>
            <td><label class="row"><input type="checkbox" data-inet="${esc(d.id)}" ${d.allow_internet ? "checked" : ""}> allowed</label></td>
            <td class="muted">—</td><td class="muted">—</td></tr>`).join("")
            : '<tr><td colspan="5" class="empty">No devices yet.</td></tr>'}
          </tbody></table></div>
          <div class="muted small" style="margin-top:8px">Traffic and blocked-attempt columns will be filled once metering is implemented.</div>
        </div>
      </div>`;
    bindSectionForms($("#page"));
    $$("[data-inet]").forEach((cb) => cb.onchange = async () => {
      try { await api("PUT", "/api/devices/" + cb.dataset.inet, { allow_internet: cb.checked }); toast("Saved", "ok"); }
      catch (err) { toast(err.message, "error"); cb.checked = !cb.checked; }
    });
  },
};

/* ---- WiFi (preview) */
PAGES.wifi = {
  async enter() {
    const st = await loadSettings();
    $("#page").innerHTML = `<h1>WiFi</h1>${notImplemented("Connecting to the venue WiFi")}
      <div class="grid">
        <div class="card"><h2>Connection</h2><div class="kv">
          <span>Interface</span><span class="mono">${esc(st.network.wan_interface)}</span>
          <span>Network</span><span class="muted">—</span>
          <span>Address</span><span class="muted">—</span>
          <span>Signal</span><span class="muted">—</span>
        </div></div>
        <div class="card"><h2>Connect to a network</h2>
          <div class="form">
            <label>Network (SSID)</label><input disabled placeholder="select or type">
            <label>Password</label><input type="password" disabled>
            <label>Hidden network</label><div class="check"><input type="checkbox" disabled></div>
          </div>
          <div class="form-actions"><button class="btn primary" disabled>Connect</button></div>
        </div>
        <div class="card wide"><div class="row"><h2>Available networks</h2><span class="spacer"></span>
          <button class="btn small" disabled>Scan</button></div>
          <div class="placeholder">Scanning will be available in a later step.</div></div>
        <div class="card wide"><h2>Saved networks</h2><div class="placeholder">Will list the networks in wpa_supplicant.conf.</div></div>
        <div class="card wide"><h2>Settings</h2>${sectionForm("wifi", st.wifi)}</div>
      </div>`;
    bindSectionForms($("#page"));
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
        <div class="card wide"><h2>Network</h2>${sectionForm("network", st.network, { note: "Changing these restarts the DHCP server." })}</div>
        <div class="card wide"><h2>Web interface</h2>${sectionForm("web", st.web)}</div>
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
          ${["system", "config", "devices", "dhcp", "web"].map((s) => `<option ${f.source === s ? "selected" : ""}>${s}</option>`).join("")}</select>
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
