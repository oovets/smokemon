// @ts-check
// Overview tab: headline figures, monitoring gaps, the grouped problems and recurring incidents.
import { coverage } from "./fleet.mjs";
import { bySite, clock, value } from "./format.mjs";
import { html } from "./html.mjs";
import { link, stat, tag } from "./ui.mjs";

/** Nodes whose view of the world is incomplete: not fully covered, or holding unconfirmed incidents. */
export const uncertainNodes = fleet => fleet.filter(n => n.coverage !== "ok" || n.unknown_incidents);

function Problem({ p }) {
  const unknown = p.state === "unknown";
  const ack = p.members.filter(m => m.acknowledged).length;
  const root = p.members.find(m => m.uid === p.uid);
  const kind = unknown ? "unknown" : p.severity === "crit" || p.severity === "error" ? "crit" : "";
  return html`<article class=${"case " + kind}>
    <div class="flex">${tag(unknown ? "unconfirmed" : p.severity, unknown ? "unknown" : p.severity === "warn" ? "warn" : "err")}
      <b>${p.site || "Unassigned"}</b>
      ${p.nodes.flatMap((n, j) => j ? [" · ", link("node", n)] : [link("node", n)])}
      <span class="muted">since ${clock(p.start)}</span>
      ${ack ? tag(ack + " acknowledged", "ack") : null}</div>
    <h3>${p.finding}</h3>
    <p class="mono">${root.signal} ${root.entity} · ${value(p.worst_value, p.unit)} worst · last change ${clock(p.last_ts)}</p>
    <p><span class="next">Check first</span>${p.step}</p>
    <div class="actions">${link("incident", p.uid, "View evidence →")} ${link("trend", root.node, "Trends")}</div>
    ${p.members.length > 1 ? html`<details data-uid=${p.uid}>
      <summary>${p.members.length} related incidents</summary>
      ${p.members.map(m => html`<span class="member">${link("incident", m.uid, [m.node, m.signal, m.entity].join(" "))} ${m.acknowledged ? "✓" : ""}</span>`)}</details>` : null}
  </article>`;
}

export function OverviewSection({ on, overview, fleet, onInvite }) {
  const o = overview;
  const uncertain = uncertainNodes(fleet);
  let body = null;
  if (o) {
    const live = fleet.filter(n => n.liveness === "live").length;
    const known = fleet.filter(n => n.liveness === "live").reduce((k, n) => k + n.open_incidents, 0);
    const problems = o.problems;
    const empty = !fleet.length ? "Waiting for the first node. Run smoke doctor on the node." : uncertain.length ?
      "No confirmed open incidents. Check the gaps in monitoring above." : "No open incidents on reporting nodes.";
    body = {
      summary: [stat("Reporting", live + " / " + fleet.length, "Recent heartbeat"),
        stat("Problems", problems.length + (o.truncated ? "+" : ""), "Grouped by onset and scope"),
        stat("Open incidents", known, "On reporting nodes"),
        stat("Uncertain", uncertain.length, "Nodes to verify")],
      coverage: bySite(uncertain).map(([site, nodes]) => html`<div class="notice">
        <strong>${site || "Unassigned"} · ${nodes.length} with limited visibility</strong>
        ${nodes.map(n => html`<div>${link("node", n.node)} · ${coverage(n)}</div>`)}</div>`),
      issues: [problems.length ? problems.map(p => html`<${Problem} key=${p.uid} p=${p} />`) : html`<div class="empty">${empty}</div>`,
        o.truncated ? html`<p class="muted">More incidents available in <a href="#incidents">Incidents</a>.</p>` : null],
      recurring: o.recurring.length ? [html`<h2 class="panel-title">Recurring incidents</h2>`,
        html`<div class="frame"><div class="muted">Repeated recoveries among the latest 200 incident endings in 7 days</div>
          ${o.recurring.map(r => html`<p class="flex">${tag(r.count + "×")} ${link("trend", r.node)} <b>${r.signal}</b> ${r.entity} <span class="muted">last closed ${clock(r.last)}</span> ${link("history", r.node, "History →")}</p>`)}</div>`] : null,
    };
  }
  return html`<section id="v-overview" class=${on ? "on" : ""}>
    <div class="title-row">
      <h2>Fleet overview</h2>
      <div class="flex"><span class="muted">Live status across all sites</span>
        <button class="primary" data-invite aria-haspopup="dialog" hidden=${!o?.can_invite} onClick=${onInvite}><span aria-hidden="true">+</span> Add nodes</button>
      </div>
    </div>
    <div id="summary" class="stats">${body?.summary}</div>
    <div id="coverage">${body?.coverage}</div>
    <h2 class="panel-title">Needs attention</h2>
    <div id="issues" class="stack">${body?.issues}</div>
    <div id="recurring">${body?.recurring}</div>
  </section>`;
}
