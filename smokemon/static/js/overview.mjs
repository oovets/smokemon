// @ts-check
// Overview tab: the instrument readout, monitoring gaps, the grouped problems, the detectors
// and recurring incidents.
import { coverage, detector } from "./fleet.mjs";
import { bySite, clock, value } from "./format.mjs";
import { html } from "./html.mjs";
import { ShareButtons, permalink, problemSummary } from "./share.mjs";
import { joined, link, stat, tag } from "./ui.mjs";

/** Nodes whose view of the world is incomplete: not fully covered, or holding unconfirmed incidents. */
export const uncertainNodes = fleet => fleet.filter(n => n.coverage !== "ok" || n.unknown_incidents);

/** Overall state for the readout: the most serious open problem, else whether coverage is complete. */
export function fleetLevel(problems, uncertain, fleet) {
  if (problems.some(p => p.state !== "unknown" && ["crit", "error"].includes(p.severity))) return "alarm";
  if (problems.some(p => p.state !== "unknown")) return "warn";
  if (problems.length || uncertain.length || !fleet.length) return "unknown";
  return "ok";
}

const LEVEL_LABEL = {alarm: "Alarm", warn: "Warning", unknown: "Uncertain", ok: "Quiet"};

function Readout({ o, fleet, uncertain }) {
  if (!o) {
    return html`<div class="readout"><div class="lead"><div class="status unknown"><span class="led unknown"></span>Connecting</div>
      <div class="big">—</div></div><div id="summary" class="stats"></div></div>`;
  }
  const problems = o.problems;
  const live = fleet.filter(n => n.liveness === "live").length;
  const known = fleet.filter(n => n.liveness === "live").reduce((k, n) => k + n.open_incidents, 0);
  const level = fleetLevel(problems, uncertain, fleet);
  const sites = new Set(problems.map(p => p.site || "Unassigned"));
  const big = problems.length ? `${problems.length}${o.truncated ? "+" : ""} problem${problems.length === 1 && !o.truncated ? "" : "s"}` :
    !fleet.length ? "No nodes yet" : uncertain.length ? "Check coverage" : "All quiet";
  const line = problems.length ? `${problems[0].finding}. ${problems[0].step}` :
    !fleet.length ? "Waiting for the first node. Run smoke doctor on the node." :
      uncertain.length ? `No confirmed open incidents, but ${uncertain.length} ${uncertain.length === 1 ? "node has" : "nodes have"} gaps in monitoring.` :
        "Every reporting node is quiet. Nothing is being recorded.";
  return html`<div class="readout">
    <div class="lead">
      <div class=${"status " + level}><span class=${"led " + level}></span>${LEVEL_LABEL[level]}${sites.size ? " · " + [...sites].join(", ") : ""}</div>
      <div class="big">${big}</div>
      <p>${line}</p>
    </div>
    <div id="summary" class="stats">
      ${stat("Reporting", live + " / " + fleet.length, "Recent heartbeat")}
      ${stat("Problems", problems.length + (o.truncated ? "+" : ""), "Grouped by onset and scope")}
      ${stat("Open incidents", known, "On reporting nodes")}
      ${stat("Uncertain", uncertain.length, "Nodes to verify")}
    </div>
  </div>`;
}

const SEV_TONE = sev => sev === "warn" ? "warn" : sev === "info" ? "" : "err";

/** When each symptom started, on a shared axis from the first onset to now. */
function Sequence({ members, now }) {
  const starts = members.map(m => m.opened_ts).filter(Number.isFinite);
  if (starts.length < 2) return null;
  const t0 = Math.min(...starts), span = Math.max(now - t0, 1);
  const first = members.find(m => m.opened_ts === t0);
  return html`<div class="sequence" role="img" aria-label=${"Onsets: " + members.map(m => m.signal + " at " + clock(m.opened_ts)).join(", ")}>
    <h4>Sequence · ${first.node} ${first.signal} first</h4>
    ${members.map(m => html`<div class="lane" key=${m.uid}>
      <span class="mono">${m.node} ${m.signal}</span>
      <span class="track"><i class=${"run " + SEV_TONE(m.severity)} style=${"left:" + (100 * (m.opened_ts - t0) / span) + "%"}></i></span>
      <span class="mono muted">${clock(m.opened_ts)}</span></div>`)}
  </div>`;
}

function Problem({ p, now }) {
  const unknown = p.state === "unknown";
  const ack = p.members.filter(m => m.acknowledged).length;
  const root = p.members.find(m => m.uid === p.uid);
  return html`<article class=${"case" + (unknown ? " unknown" : "")}>
    <div class="bar">${tag(unknown ? "unconfirmed" : p.severity, unknown ? "unknown" : SEV_TONE(p.severity))}
      <b>${p.site || "Unassigned"}</b>
      <span>${joined(p.nodes.map(n => link("node", n)), " · ")}</span>
      <span class="muted">since ${clock(p.start)}</span>
      ${ack ? tag(ack + " acknowledged", "ack") : null}</div>
    <div class="body">
      <h3 class=${p.path_issue === "upstream" ? "warn" : ["ap", "outage", "local"].includes(p.path_issue) ? "bad" : ""}>${p.finding}</h3>
      <p class="mono">${root.signal} ${root.entity} · ${value(p.worst_value, p.unit)} worst · last change ${clock(p.last_ts)}</p>
      ${p.members.length > 1 ? html`<h4>${p.members.length} related incidents</h4>
        <ul class="members">${p.members.map(m => html`<li key=${m.uid}>
          ${tag(m.state === "unknown" ? "unconfirmed" : m.severity, m.state === "unknown" ? "unknown" : SEV_TONE(m.severity))}
          ${link("incident", m.uid, [m.node, m.signal, m.entity].join(" "))}
          ${m.worst_value != null ? html`<span>worst ${value(m.worst_value, m.unit || "")}</span>` : null}
          <span class="muted">since ${clock(m.opened_ts)}</span>
          ${m.acknowledged ? html`<span class="ackd">ACK</span>` : null}</li>`)}</ul>
        <${Sequence} members=${p.members} now=${now} />` : null}
    </div>
    <div class="check"><h4>Check first</h4><p>${p.step}</p>
      <div class="actions">${link("incident", p.uid, "Investigate")}${link("trend", root.node, "Trends")}</div></div>
    <div class="case-foot"><${ShareButtons} make=${kind => kind === "link" ? permalink("incident=" + encodeURIComponent(p.uid)) :
      problemSummary(p, kind === "md")} /></div>
  </article>`;
}

export function OverviewSection({ on, overview, fleet, onInvite, replay }) {
  const o = overview;
  const uncertain = uncertainNodes(fleet);
  const filtered = fleet.filter(n => n.liveness === "live" && n.heartbeat?.ping_gateway_icmp === "filtered");
  const problems = o ? o.problems : [];
  const empty = !fleet.length ? "Waiting for the first node. Run smoke doctor on the node." : uncertain.length ?
    "No confirmed open incidents. Check the gaps in monitoring above." : "No open incidents on reporting nodes.";
  return html`<section id="v-overview" class=${on ? "on" : ""}>
    <div class="title-row">
      <h2>Fleet overview</h2>
      <div class="flex"><span class="muted">Live status across all sites</span>
        <button class="primary" data-invite aria-haspopup="dialog" hidden=${!o?.can_invite} onClick=${onInvite}><span aria-hidden="true">+</span> Add nodes</button>
      </div>
    </div>
    ${replay}
    <${Readout} o=${o} fleet=${fleet} uncertain=${uncertain} />
    <div id="coverage">${o ? bySite(uncertain).map(([site, nodes]) => html`<div class="notice">
      <strong>${site || "Unassigned"} · ${nodes.length} with limited visibility</strong>
      ${nodes.map(n => html`<div>${link("node", n.node)} · ${coverage(n)}</div>`)}</div>`) : null}</div>
    ${filtered.length ? html`<details class="gateway-note">
      <summary>Gateway ping filtered or unsupported · ${filtered.length} ${filtered.length === 1 ? "node" : "nodes"}</summary>
      <p>External traffic still gets through. External loss and outages remain monitored.</p>
      ${filtered.map(n => html`<div key=${n.node}>${link("node", n.node)} · ${n.site || "Unassigned"} ·
        ${n.heartbeat.ping_gateway} · external loss ${value(n.heartbeat.ping_loss_pct, "%")}</div>`)}
    </details>` : null}
    <h2 class="panel-title">Problems</h2>
    <div id="issues" class="stack">${o ? [
      problems.length ? problems.map(p => html`<${Problem} key=${p.uid} p=${p} now=${o.until} />`) : html`<div class="empty">${empty}</div>`,
      o.truncated ? html`<p class="muted">More incidents available in <a href="#incidents">Incidents</a>.</p>` : null] : null}</div>
    <div class="overview-lower">
      <div>
        <div class="title-row panel-title"><h2>Detectors</h2><a href="#fleet">All nodes →</a></div>
        <div class="detectors">${fleet.map(detector)}</div>
      </div>
      <div id="recurring">${o?.recurring.length ? [
        html`<div class="title-row panel-title"><h2>Recurring incidents</h2></div>`,
        html`<p class="muted">Repeated recoveries among the latest 200 incident endings in 7 days</p>`,
        html`<ul class="tape">${o.recurring.map(r => html`<li>${tag(r.count + "×")} ${link("trend", r.node)} <b>${r.signal}</b> ${r.entity}
          <span class="muted">last closed ${clock(r.last)}</span> ${link("history", r.node, "History →")}</li>`)}</ul>`] : null}</div>
    </div>
  </section>`;
}
