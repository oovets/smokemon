// @ts-check
// Dashboard shell: routing, the refresh loop, the header, the tabs and the incident dialog.
//
// State lives in one plain object, S. Loaders fill it, paint() renders the whole page from it,
// and Preact's diff keeps DOM state the operator owns (scroll positions, open <details>, text
// being typed) across the periodic refresh.
import { ActionForm, actionState } from "./actions.mjs";
import { get } from "./api.mjs";
import { DensitySection } from "./density.mjs";
import { FleetView } from "./fleet.mjs";
import { clock, exactTime, num } from "./format.mjs";
import { HealthSection } from "./health.mjs";
import { html, render, useEffect, useRef } from "./html.mjs";
import { alarmPeriods, incidentView } from "./incident.mjs";
import { IncidentsSection } from "./incidents.mjs";
import { InviteDialog, invite } from "./invite.mjs";
import { LogsSection } from "./logs.mjs";
import { OverviewSection } from "./overview.mjs";
import { TrendsSection } from "./trends.mjs";
import { tag } from "./ui.mjs";

const VIEWS = [["overview", "Overview"], ["incidents", "Incidents"], ["fleet", "Sites & nodes"],
  ["history", "History"], ["trends", "Trends"], ["density", "Density"], ["logs", "Events"], ["health", "Monitoring"]];
const PAGE_SIZE = 50;

const S = {
  overview: /** @type {any} */ (null), fleet: /** @type {any[]} */ ([]),
  view: "overview", node: "", modalUID: "", parentHash: "#overview", offset: 0,
  version: 0, refreshing: false, failure: "", incidentWarning: "",
  filter: "", histHours: "24", trendNode: "", trendHours: "168",
  table: /** @type {any} */ (null), trends: /** @type {any} */ (null), density: null, logs: null, health: null,
  incident: /** @type {any} */ (null),
};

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

async function loadTrends(id) {
  const target = S.node || S.trendNode || S.fleet[0]?.node;
  if (!target || !S.fleet.some(n => n.node === target)) { S.trendNode = ""; S.trends = null; return; }
  S.trendNode = target;
  const data = await get("/api/trends?" + new URLSearchParams({node: target, hours: S.trendHours}));
  if (id !== S.version) return;
  S.trends = data;
}

async function loadHealth(id) {
  const [storage, hub] = await Promise.all([get("/api/storage"), get("/api/hub-health")]);
  if (id !== S.version) return;
  S.health = {storage, hub};
}

async function refresh() {
  const id = ++S.version;
  S.refreshing = true;
  try {
    const summary = await get("/api/overview");
    if (id !== S.version) return;
    S.fleet = summary.fleet;
    S.overview = summary;
    invite.canInvite = Boolean(summary.can_invite);
    if (!invite.canInvite) invite.close();
    S.failure = "";
    paint();
    if (S.modalUID) {
      const uid = S.modalUID;
      const i = await get("/api/incident?uid=" + encodeURIComponent(uid));
      if (id !== S.version || uid !== S.modalUID) return;
      S.incident = i;
      S.incidentWarning = "";
      return;
    }
    if (S.view === "incidents" || S.view === "history") await loadTable(S.view === "history", id);
    if (S.view === "trends") await loadTrends(id);
    if (S.view === "density") S.density = await get("/api/density?hours=168");
    if (S.view === "logs") S.logs = await get("/api/logs?hours=24&severity=elevated");
    if (S.view === "health") await loadHealth(id);
  } catch (error) {
    if (id !== S.version) return;
    S.failure = "Could not refresh. Displayed data may be stale. " + error.message;
    if (S.modalUID) S.incidentWarning = S.failure;
  } finally {
    if (id === S.version) { S.refreshing = false; paint(); }
  }
}

/* ---------- routing: the hash is the only navigation state ---------- */

function route() {
  invite.close();
  const hash = location.hash.slice(1) || "overview";
  const [mode, encoded] = hash.split("=", 2);
  let name = "";
  try { name = decodeURIComponent(encoded || ""); } catch { /* invalid bookmark */ }
  S.modalUID = mode === "incident" ? name : "";
  S.incident = null;
  S.incidentWarning = "";
  if (!S.modalUID) {
    S.parentHash = "#" + hash;
    S.view = mode === "node" ? "incidents" : mode === "trend" ? "trends" :
      VIEWS.some(([v]) => v === mode) ? mode : "overview";
    S.node = ["node", "history", "trend"].includes(mode) ? name : "";
    S.offset = 0;
    S.filter = "";
    S.table = null;
  }
  paint();
  refresh();
}

function hideDetail() {
  if (S.modalUID) location.hash = S.parentHash || "#overview";
}

/* ---------- rendering ---------- */

function Header({ o, fleet }) {
  const live = fleet.filter(n => n.liveness === "live").length;
  const known = fleet.filter(n => n.liveness === "live").reduce((k, n) => k + n.open_incidents, 0);
  const trust = !o ? null : o.orphan_samples ? o.orphan_samples + " unmatched samples" :
    o.can_operate ? "Operator mode" : o.can_invite ? "Monitoring" : "Read only";
  return html`<header inert=${Boolean(S.modalUID && S.incident)}>
  <h1><svg viewBox="0 0 34 34" width="32" height="32" aria-hidden="true"><circle cx="17" cy="17" r="15" fill="none" stroke="#1a1915" stroke-width="2.5" />
    <circle cx="17" cy="17" r="9" fill="none" stroke="#1a1915" stroke-width="1.5" stroke-dasharray="2 3" />
    <circle cx="17" cy="17" r="3.5" fill="#e8461e" /></svg>smokemon</h1>
  <span class=${"pill" + (o && live !== fleet.length ? " bad" : "")} id="sum-nodes">${o ? `${live}/${fleet.length} live` : "—"}</span>
  <span class="pill" id="sum-open">${o ? `${known} open` : "—"}</span>
  <span class="spacer"></span>
  <span class="pill" id="sum-trust">${trust ? html`<a href="#health">${trust}</a>` : null}</span>
  <span class="pill" id="sum-age">${o ? "Updated " + clock(o.until) : "—"}</span>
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
      html`<h2>Operator notes</h2>`,
      html`<div id="incident-notes">${incident.notes.length ?
        incident.notes.map(n => html`<p>${exactTime(n.ts)} ${tag(n.action)} ${n.note}</p>`) :
        html`<p class="muted">No notes yet.</p>`}</div>`,
      html`<div id="incident-action"><${ActionForm} key=${uid} target="uid" acknowledged=${incident.acknowledged}
        canOperate=${o.can_operate} uid=${uid} onDone=${refresh} /></div>`,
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
  const modal = Boolean(S.modalUID && S.incident);
  const goto = v => { location.hash = v; };
  const inviteButton = html`<button class="primary" data-invite aria-haspopup="dialog" hidden=${!o?.can_invite}
    onClick=${() => invite.open()}><span aria-hidden="true">+</span> Add nodes</button>`;
  return html`
<${Header} o=${o} fleet=${fleet} />
<nav inert=${modal}>${VIEWS.map(([v, label]) => html`<button data-v=${v} class=${v === view ? "on" : ""} onClick=${() => goto(v)}>${label}</button>`)}</nav>
<main inert=${modal}>
  <div id="failure" role="alert">${S.failure}${S.failure && S.modalUID && !modal ?
    [" · ", html`<a href="#overview">Return to overview</a>`] : null}</div>
  <${OverviewSection} on=${view === "overview"} overview=${o} fleet=${fleet} onInvite=${() => invite.open()} />
  <${IncidentsSection} history=${false} on=${view === "incidents"} table=${S.table} node=${S.node} fleet=${fleet}
    overview=${o} offset=${S.offset} filter=${S.filter} hours=${S.histHours} onDone=${refresh}
    onFilter=${v => { S.filter = v; paint(); }} onPage=${step => { S.offset += step * PAGE_SIZE; refresh(); }} />
  <${IncidentsSection} history=${true} on=${view === "history"} table=${S.table} node=${S.node} fleet=${fleet}
    overview=${o} offset=${S.offset} filter=${S.filter} hours=${S.histHours} onDone=${refresh}
    onFilter=${v => { S.filter = v; paint(); }} onPage=${step => { S.offset += step * PAGE_SIZE; refresh(); }}
    onHours=${v => { S.histHours = v; S.offset = 0; refresh(); }} />
  <section id="v-fleet" class=${view === "fleet" ? "on" : ""}>
    <div class="title-row"><h2>Sites & nodes</h2>${inviteButton}</div>
    <div id="fleet-full">${view === "fleet" && o ? html`<${FleetView} fleet=${fleet} />` : null}</div>
  </section>
  <${TrendsSection} on=${view === "trends"} fleet=${fleet} target=${S.trendNode} hours=${S.trendHours} data=${S.trends}
    onNode=${v => { location.hash = "trend=" + encodeURIComponent(v); }} onHours=${v => { S.trendHours = v; refresh(); }} />
  <${DensitySection} on=${view === "density"} data=${S.density} />
  <${LogsSection} on=${view === "logs"} data=${S.logs} />
  <${HealthSection} on=${view === "health"} data=${S.health} />
</main>
<${IncidentDialog} uid=${S.modalUID} incident=${S.incident} warning=${S.incidentWarning} o=${o} fleet=${fleet} />
<${InviteDialog} />`;
}

const root = /** @type {HTMLElement} */ (document.getElementById("app"));
function paint() { render(html`<${App} />`, root); }

document.addEventListener("keydown", e => { if (e.key === "Escape") hideDetail(); });
window.addEventListener("hashchange", route);
// Browser checks in scripts/ trigger an immediate refresh through this.
Object.assign(window, {refresh});
route();
const every = Math.max(2, Number(new URLSearchParams(location.search).get("refresh")) || 10);
setInterval(() => {
  if (!document.hidden && !actionState.submitting && !S.refreshing &&
    (S.modalUID || !document.querySelector("details[open] form"))) refresh();
}, every * 1000);
