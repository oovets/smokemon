// @ts-check
// Dashboard shell: routing, the refresh loop, the header, the tabs, the incident dialog, the
// command palette and keyboard shortcuts.
//
// State lives in one plain object, S. Loaders fill it, paint() renders the whole page from it,
// and Preact's diff keeps DOM state the operator owns (scroll positions, open <details>, text
// being typed) across the periodic refresh.
import { ActionForm, actionState } from "./actions.mjs";
import { AlertsSection } from "./alerts.mjs";
import { get } from "./api.mjs";
import { DensitySection } from "./density.mjs";
import { FleetView } from "./fleet.mjs";
import { clock, exactTime, num } from "./format.mjs";
import { HardwareSection } from "./hardware.mjs";
import { HealthSection } from "./health.mjs";
import { html, render, useEffect, useRef } from "./html.mjs";
import { alarmPeriods, incidentView } from "./incident.mjs";
import { IncidentsSection } from "./incidents.mjs";
import { IntegrationsSection } from "./integrations.mjs";
import { InviteDialog, invite } from "./invite.mjs";
import { LogsSection } from "./logs.mjs";
import { operatorAccess } from "./operator.mjs";
import { OverviewSection } from "./overview.mjs";
import { Palette, ShortcutSheet } from "./palette.mjs";
import { REPLAY_STEP_S, ReplayBar, replayMarks, replayRoute } from "./replay.mjs";
import { ShareButtons, copyText, incidentSummary, permalink } from "./share.mjs";
import { TrendsSection } from "./trends.mjs";
import { hubTrust } from "./trust.mjs";
import { tag } from "./ui.mjs";
import { loadUpdates } from "./updates.mjs";
import { WifiSection } from "./wifi.mjs";

const VIEWS = [["overview", "Overview"], ["incidents", "Incidents"], ["fleet", "Sites & nodes"],
  ["wifi", "Wi-Fi"], ["hardware", "Hardware"], ["history", "History"], ["trends", "Trends"], ["density", "Density"], ["logs", "Events"],
  ["alerts", "Alerts"], ["integrations", "Integrations"], ["health", "Hub trust"]];
// Second key after "g" for each tab.
const GOTO = {o: "overview", i: "incidents", n: "fleet", h: "history", t: "trends", d: "density",
  w: "wifi", b: "hardware", e: "logs", a: "alerts", r: "integrations", u: "health"};
const PAGE_SIZE = 50;

// Colour theme: "auto" follows the system; the choice is kept per browser.
const THEMES = ["auto", "light", "dark"];
function storedTheme() {
  try { const t = localStorage.getItem("smokemon-theme"); return THEMES.includes(t) ? t : "auto"; } catch { return "auto"; }
}
function applyTheme(theme) {
  if (theme === "auto") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = theme;
}

const S = {
  overview: /** @type {any} */ (null), fleet: /** @type {any[]} */ ([]),
  view: "overview", node: "", modalUID: "", parentHash: "#overview", offset: 0,
  version: 0, refreshing: false, failure: "", incidentWarning: "",
  filter: "", histHours: "24", trendNode: "", trendHours: "168",
  hardware: /** @type {any} */ (null),
  wifi: /** @type {any} */ (null), wifiHours: "24",
  routing: /** @type {any} */ (null),
  updates: /** @type {any} */ (null),
  table: /** @type {any} */ (null), trends: /** @type {any} */ (null), density: null, logs: null,
  health: /** @type {any} */ (null), alerts: /** @type {any} */ (null), nodeInfo: /** @type {any} */ (null),
  incident: /** @type {any} */ (null),
  palette: false, help: false, theme: storedTheme(),
  at: /** @type {number|null} */ (null), marks: /** @type {any[]} */ ([]), marksAt: 0,
};
applyTheme(S.theme);

function nextTheme() {
  S.theme = THEMES[(THEMES.indexOf(S.theme) + 1) % THEMES.length];
  try { localStorage.setItem("smokemon-theme", S.theme); } catch { /* private mode: this page only */ }
  applyTheme(S.theme);
  paint();
}

/* ---------- loaders: each fills one slot of S for the current view ---------- */

async function loadTable(history, id) {
  const params = new URLSearchParams({scope: history ? "history" : "active", node: S.node,
    hours: S.histHours, limit: String(PAGE_SIZE), offset: String(S.offset)});
  const data = await get("/api/incidents?" + params);
  if (id !== S.version) return;
  if (S.offset && !data.incidents.length) { S.offset = 0; return loadTable(history, id); }
  S.table = {history, truncated: data.truncated,
    incidents: data.incidents.map(i => ({...i, lasted_s: alarmPeriods(i, data.until).active}))};
}

async function loadNodeInfo(id) {
  const node = S.node;
  const [inventory, logs, alerts] = await Promise.all([get("/api/inventory"),
    get("/api/logs?" + new URLSearchParams({node, hours: "168", severity: "all"})), get("/api/alerts")]);
  if (id !== S.version || node !== S.node) return;
  S.nodeInfo = {node, facts: inventory.nodes?.[node] || {}, events: logs.events,
    windows: alerts.windows.filter(w => w.node === node)};
}

async function loadMarks(id) {
  // Incident openings for the replay track; once a minute is plenty.
  const now = Date.now() / 1000;
  if (now - S.marksAt < 60) return;
  const data = await get("/api/incidents?scope=all&hours=24&limit=200");
  if (id !== S.version) return;
  S.marks = replayMarks(data.incidents, now);
  S.marksAt = now;
}

async function loadTrends(id) {
  const target = S.node || S.trendNode || S.fleet[0]?.node;
  if (!target || !S.fleet.some(n => n.node === target)) { S.trendNode = ""; S.trends = null; return; }
  if (S.trendNode !== target) S.trends = null;
  S.trendNode = target;
  const data = await get("/api/trends?" + new URLSearchParams({node: target, hours: S.trendHours}));
  if (id !== S.version) return;
  S.trends = data;
}

async function loadWifi(id) {
  const node = S.node;
  if (node && !S.fleet.some(n => n.node === node)) {
    S.wifi = {error: "Unknown node. Choose a node from the list."};
    return;
  }
  const query = node ? "?" + new URLSearchParams({node, hours: S.wifiHours}) : "";
  const data = await get("/api/wifi" + query);
  if (id === S.version) S.wifi = data;
}

async function loadHealth(id) {
  const [storage, hub, cost, ingest] = await Promise.all([get("/api/storage"), get("/api/hub-health"),
    get("/api/cost?hours=24"), get("/api/ingest-rate")]);
  if (id !== S.version) return;
  S.health = {storage, hub, cost, ingest};
}

async function refresh() {
  const id = ++S.version;
  S.refreshing = true;
  try {
    const summary = await get("/api/overview" + (S.at ? "?at=" + S.at : ""));
    if (id !== S.version) return;
    S.fleet = summary.fleet;
    S.overview = summary;
    invite.canInvite = Boolean(summary.can_invite);
    if (!invite.canInvite) invite.close();
    S.failure = "";
    paint();
    if (S.modalUID) {
      const uid = S.modalUID;
      const i = await get("/api/incident?uid=" + encodeURIComponent(uid) + (S.at ? "&at=" + S.at : ""));
      if (id !== S.version || uid !== S.modalUID) return;
      S.incident = i;
      S.incidentWarning = "";
      return;
    }
    if (S.view === "overview") await loadMarks(id);
    if (S.view === "incidents" || S.view === "history") await loadTable(S.view === "history", id);
    if (S.view === "incidents" && S.node) await loadNodeInfo(id);
    if (S.view === "fleet") {
      const updates = await loadUpdates();
      if (id === S.version) S.updates = updates;
    }
    if (S.view === "trends") await loadTrends(id);
    if (S.view === "wifi") await loadWifi(id);
    if (S.view === "hardware") {
      const hardware = await get("/api/hardware" + (S.at ? "?at=" + S.at : ""));
      if (id === S.version) S.hardware = hardware;
    }
    if (S.view === "density") S.density = await get("/api/density?hours=168");
    if (S.view === "logs") S.logs = await get("/api/logs?hours=24&severity=elevated");
    if (S.view === "alerts" || S.view === "integrations") {
      const [routing, alerts] = await Promise.all([get("/api/integrations"),
        S.view === "alerts" ? get("/api/alerts") : null]);
      if (id !== S.version) return;
      S.routing = routing;
      if (alerts) S.alerts = alerts;
    }
    if (S.view === "health") await loadHealth(id);
  } catch (error) {
    if (id !== S.version) return;
    S.failure = "Could not refresh. Displayed data may be stale. " + error.message;
    if (S.view === "fleet") S.updates = null;
    if (S.modalUID) S.incidentWarning = S.failure;
    else if (S.view === "hardware") S.hardware = {error: "Hardware measurements unavailable. Retrying on refresh."};
    else if (S.view === "wifi") S.wifi = {error: "Wi-Fi measurements unavailable. Retrying on refresh."};
  } finally {
    if (id === S.version) { S.refreshing = false; paint(); }
  }
}

/* ---------- routing: the hash is the only navigation state ---------- */

function route() {
  invite.close();
  S.palette = S.help = false;
  const hash = location.hash.slice(1) || "overview";
  const [mode, encoded] = hash.split("=", 2);
  let name = "";
  try { name = decodeURIComponent(encoded || ""); } catch { /* invalid bookmark */ }
  S.modalUID = mode === "incident" ? name : "";
  const at = mode === "overview" && /^\d+$/.test(name) ? Number(name) : null;
  if (!S.modalUID && at !== S.at) { S.at = at; S.overview = null; }
  S.incident = null;
  S.incidentWarning = "";
  if (!S.modalUID) {
    S.parentHash = "#" + hash;
    S.view = mode === "node" ? "incidents" : mode === "trend" ? "trends" :
      VIEWS.some(([v]) => v === mode) ? mode : "overview";
    S.node = ["node", "history", "trend", "wifi", "hardware"].includes(mode) ? name : "";
    S.wifi = S.hardware = S.trends = null;
    S.updates = null;
    if (S.view === "wifi" || S.view === "hardware") window.scrollTo(0, 0);
    S.offset = 0;
    S.filter = "";
    S.table = null;
    if (S.nodeInfo?.node !== S.node) S.nodeInfo = null;
  }
  paint();
  refresh();
}

function hideDetail() {
  if (S.modalUID) location.hash = S.parentHash || "#overview";
}

/* ---------- palette and keyboard ---------- */

function paletteItems() {
  const go = route => () => { location.hash = route; };
  const enc = encodeURIComponent;
  const problems = S.overview?.problems || [];
  return [
    ...VIEWS.map(([v, label]) => ({group: "Tabs", label, hint: "#" + v, run: go(v)})),
    ...problems.map(p => ({group: "Problems", label: p.finding, hint: [p.site, ...p.nodes].filter(Boolean).join(" · "),
      run: go("incident=" + enc(p.uid))})),
    ...problems.flatMap(p => p.members).map(m => ({group: "Incidents", label: [m.node, m.signal, m.entity].filter(Boolean).join(" "),
      hint: m.severity, run: go("incident=" + enc(m.uid))})),
    ...S.fleet.map(n => ({group: "Nodes", label: n.node, hint: [n.site, n.state].filter(Boolean).join(" · "), run: go("node=" + enc(n.node))})),
    ...S.fleet.map(n => ({group: "Trends", label: n.node + " trends", run: go("trend=" + enc(n.node))})),
    ...S.fleet.map(n => ({group: "Hardware", label: n.node + " hardware", hint: n.site || "sensors", run: go("hardware=" + enc(n.node))})),
    ...S.fleet.map(n => ({group: "Wi-Fi", label: n.node + " Wi-Fi", hint: n.site || "wifi", run: go("wifi=" + enc(n.node))})),
    {group: "Actions", label: "Copy link to this view", run: () => copyText(location.href)},
    {group: "Actions", label: "Refresh now", run: () => refresh()},
    ...[1, 3, 6, 12].map(h => ({group: "Replay", label: `Overview ${h} h ago`, hint: "[ and ] step 15 minutes",
      run: go(replayRoute(Date.now() / 1000 - h * 3600))})),
    {group: "Replay", label: "Back to live", hint: "l", run: go("overview")},
    ...THEMES.map(t => ({group: "Actions", label: "Theme: " + t, hint: t === S.theme ? "current" : "",
      run: () => { S.theme = THEMES[(THEMES.indexOf(t) + THEMES.length - 1) % THEMES.length]; nextTheme(); }})),
    {group: "Actions", label: "Keyboard shortcuts", hint: "?", run: () => { S.help = true; paint(); }},
  ];
}

let pendingG = 0;
function onKey(e) {
  if (document.querySelector("#sites-editor[open], #operator-dialog[open]")) return;
  if (e.key === "Escape") {
    if (S.palette || S.help) { S.palette = S.help = false; paint(); return; }
    return hideDetail();
  }
  const typing = e.target instanceof HTMLElement && e.target.closest("input, textarea, select, [contenteditable]");
  if ((e.key === "k" || e.key === "K") && (e.ctrlKey || e.metaKey)) {
    e.preventDefault(); S.palette = !S.palette; S.help = false; return paint();
  }
  if (typing || e.ctrlKey || e.metaKey || e.altKey || S.palette || S.help || document.querySelector("dialog[open]")) return;
  if (e.key === "/") { e.preventDefault(); S.palette = true; return paint(); }
  if (e.key === "?") { S.help = true; return paint(); }
  if (S.view === "overview" && !S.modalUID && ["[", "]", "l"].includes(e.key)) {
    const now = Date.now() / 1000;
    const from = S.at ?? now;
    location.hash = replayRoute(e.key === "l" ? null : e.key === "[" ? from - REPLAY_STEP_S : S.at == null ? null : from + REPLAY_STEP_S, now);
    return;
  }
  if (e.key === "g") { pendingG = Date.now(); return; }
  if (pendingG && Date.now() - pendingG < 1200 && GOTO[e.key]) { pendingG = 0; location.hash = GOTO[e.key]; }
  pendingG = 0;
}

/* ---------- rendering ---------- */

function Header({ o, fleet }) {
  const live = fleet.filter(n => n.liveness === "live").length;
  const known = fleet.filter(n => n.liveness === "live").reduce((k, n) => k + n.open_incidents, 0);
  const trust = hubTrust(o, fleet, S.failure);
  const mode = !o ? "" : o.can_operate && operatorAccess(o) ? "Operator mode" :
    o.can_invite || o.can_edit_sites || o.can_manage_operator ? "Monitoring" : "Read only";
  return html`<header inert=${Boolean(S.modalUID && S.incident)}>
  <h1><svg viewBox="0 0 34 34" width="32" height="32" aria-hidden="true"><circle class="ring" cx="17" cy="17" r="15" fill="none" stroke="#1a1915" stroke-width="2.5" />
    <circle class="ring" cx="17" cy="17" r="9" fill="none" stroke="#1a1915" stroke-width="1.5" stroke-dasharray="2 3" />
    <circle cx="17" cy="17" r="3.5" fill="#e8461e" /></svg>smokemon</h1>
  <span class=${"pill" + (o && live !== fleet.length ? " bad" : "")} id="sum-nodes">${o ? `${live}/${fleet.length} live` : "—"}</span>
  <span class="pill" id="sum-open">${o ? `${known} open` : "—"}</span>
  <span class="spacer"></span>
  ${S.at ? html`<a href="#overview" class="trust-chip replaying" title="Back to live">Replay · ${clock(S.at)}</a>` : html`<a href="#health" id="sum-trust" class=${"trust-chip " + trust.level} title=${trust.reasons.join("\n") || "Every node reported recently."}>
    <span class=${"led " + (trust.level === "complete" ? "ok" : trust.level === "partial" ? "warn" : trust.level === "blind" ? "alarm" : "unknown")}></span>Hub · ${trust.label}</a>`}
  ${mode ? html`<span class="pill stamp" id="sum-mode">${mode}</span>` : null}
  <button type="button" class="theme-button" onClick=${nextTheme}
    aria-label=${"Colour theme: " + S.theme + ". Switch to " + THEMES[(THEMES.indexOf(S.theme) + 1) % THEMES.length] + "."}>
    <span aria-hidden="true">${S.theme === "dark" ? "☾" : S.theme === "light" ? "☀" : "◐"}</span> ${S.theme}</button>
  <button type="button" class="palette-button" aria-label="Open command palette (Ctrl K)" onClick=${() => { S.palette = true; paint(); }}>
    <span aria-hidden="true">⌕</span> Search <kbd>/</kbd></button>
  <span class="pill" id="sum-age">${o ? (S.at ? "As of " : "Updated ") + clock(o.until) : "—"}</span>
</header>`;
}

function IncidentDialog({ uid, incident, warning, o, fleet }) {
  const open = Boolean(uid && incident);
  const close = useRef(null);
  const wasOpen = useRef(false);
  useEffect(() => {
    if (open && !wasOpen.current) close.current?.focus({preventScroll: true});
    wasOpen.current = open;
  });
  return html`<div id="detail" role="dialog" aria-modal="true" aria-label="Incident detail" hidden=${!open}
    onClick=${e => { if (e.target.id === "detail") hideDetail(); }}>
    <div class="card" id="detail-card">${open ? [
      html`<button type="button" class="close" aria-label="Close" ref=${close} onClick=${hideDetail}>×</button>`,
      html`<div id="incident-warning" role="alert" class="warn">${warning}</div>`,
      html`<div id="incident-body">${incidentView(incident, o.until, fleet.find(n => n.node === incident.node)?.heartbeat)}</div>`,
      html`<h2>Share</h2>`,
      html`<${ShareButtons} make=${kind => kind === "link" ? permalink("incident=" + encodeURIComponent(uid)) :
        incidentSummary(incident, kind === "md")} />`,
      html`<h2>Operator notes</h2>`,
      html`<div id="incident-notes">${incident.notes.length ?
        html`<ul class="tape">${incident.notes.map(n => html`<li><span class="muted">${exactTime(n.ts)}</span> ${tag(n.action, n.action === "ack" ? "ack" : "")} <span>${n.note}</span></li>`)}</ul>` :
        html`<p class="muted">No notes yet.</p>`}</div>`,
      html`<div id="incident-action"><${ActionForm} key=${uid} target="uid" acknowledged=${incident.acknowledged}
        access=${o} uid=${uid} onDone=${refresh} /></div>`,
      html`<div id="incident-extra">${incident.events.length ? html`<h2>Related events</h2>` : null}
        ${incident.events.map(e => html`<p>${exactTime(e.ts)} · ${e.source} · ${e.event} ${e.detail}</p>`)}
        <h2>Log evidence</h2>
        ${incident.evidence.length ? incident.evidence.map(e => [
          html`<div>${e.path} · ${e.reason} · ${num(e.dropped)} bytes dropped</div>`, html`<pre>${e.excerpt}</pre>`]) :
          html`<p class="muted">No excerpts. Log capture is opt-in.</p>`}</div>`,
    ] : null}</div></div>`;
}

function App() {
  const o = S.overview, fleet = S.fleet, view = S.view;
  const modal = Boolean(S.modalUID && S.incident) || S.palette || S.help;
  const goto = v => { location.hash = v; };
  const closeOverlays = () => { S.palette = S.help = false; paint(); };
  return html`
<${Header} o=${o} fleet=${fleet} />
<nav inert=${modal}>${VIEWS.map(([v, label]) => html`<button data-v=${v} class=${v === view ? "on" : ""} onClick=${() => goto(v)}>${label}</button>`)}</nav>
<main inert=${modal}>
  <div id="failure" role="alert">${S.failure}${S.failure && S.modalUID && !S.incident ?
    [" · ", html`<a href="#overview">Return to overview</a>`] : null}</div>
  <${OverviewSection} on=${view === "overview"} overview=${o} fleet=${fleet} onInvite=${() => invite.open()}
    replay=${html`<${ReplayBar} at=${S.at} now=${Date.now() / 1000} marks=${S.marks} onGo=${t => { location.hash = replayRoute(t); }} />`} />
  <${IncidentsSection} history=${false} on=${view === "incidents"} table=${S.table} node=${S.node} fleet=${fleet}
    overview=${o} offset=${S.offset} filter=${S.filter} hours=${S.histHours} onDone=${refresh}
    nodeInfo=${S.nodeInfo?.node === S.node ? S.nodeInfo : null}
    onFilter=${v => { S.filter = v; paint(); }} onPage=${step => { S.offset += step * PAGE_SIZE; refresh(); }} />
  <${IncidentsSection} history=${true} on=${view === "history"} table=${S.table} node=${S.node} fleet=${fleet}
    overview=${o} offset=${S.offset} filter=${S.filter} hours=${S.histHours} onDone=${refresh}
    onFilter=${v => { S.filter = v; paint(); }} onPage=${step => { S.offset += step * PAGE_SIZE; refresh(); }}
    onHours=${v => { S.histHours = v; S.offset = 0; refresh(); }} />
  <section id="v-fleet" class=${view === "fleet" ? "on" : ""}>
    ${view === "fleet" && o ? html`<${FleetView} overview=${o} updates=${S.updates}
      onInvite=${() => invite.open()} onDone=${refresh} />` : null}
  </section>
  <${WifiSection} on=${view === "wifi"} fleet=${fleet} target=${S.node} hours=${S.wifiHours} data=${S.wifi}
    onNode=${v => goto(v ? "wifi=" + encodeURIComponent(v) : "wifi")}
    onHours=${v => { S.wifiHours = v; S.wifi = null; paint(); refresh(); }} />
  <${HardwareSection} on=${view === "hardware"} fleet=${fleet} target=${S.node} data=${S.hardware}
    onNode=${v => goto(v ? "hardware=" + encodeURIComponent(v) : "hardware")} />
  <${TrendsSection} on=${view === "trends"} fleet=${fleet} target=${S.trendNode} hours=${S.trendHours} data=${S.trends}
    onNode=${v => { location.hash = "trend=" + encodeURIComponent(v); }} onHours=${v => { S.trendHours = v; S.trends = null; paint(); refresh(); }} />
  <${DensitySection} on=${view === "density"} data=${S.density} />
  <${LogsSection} on=${view === "logs"} data=${S.logs} />
  <${AlertsSection} on=${view === "alerts"} data=${S.alerts} fleet=${fleet} routing=${S.routing} onDone=${refresh} />
  <${IntegrationsSection} on=${view === "integrations"} data=${S.routing} onDone=${refresh} />
  <${HealthSection} on=${view === "health"} data=${S.health} overview=${o} fleet=${fleet} failure=${S.failure} />
</main>
<${IncidentDialog} uid=${S.modalUID} incident=${S.incident} warning=${S.incidentWarning} o=${o} fleet=${fleet} />
${S.palette ? html`<${Palette} items=${paletteItems()} onClose=${closeOverlays} />` : null}
${S.help ? html`<${ShortcutSheet} onClose=${closeOverlays} />` : null}
<${InviteDialog} />`;
}

const root = /** @type {HTMLElement} */ (document.getElementById("app"));
function paint() { render(html`<${App} />`, root); }

document.addEventListener("keydown", onKey);
window.addEventListener("hashchange", route);
// Browser checks in scripts/ trigger an immediate refresh through this.
Object.assign(window, {refresh});
route();
const every = Math.max(2, Number(new URLSearchParams(location.search).get("refresh")) || 10);
setInterval(() => {
  if (!document.hidden && !actionState.submitting && !S.refreshing && !S.palette &&
    (S.modalUID || !document.querySelector("details[open] form"))) refresh();
}, every * 1000);
