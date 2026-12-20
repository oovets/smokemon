// @ts-check
// Hub tab: whether the page can be trusted, what monitoring costs on the wire and on disk.
import { clock, dur, num } from "./format.mjs";
import { html } from "./html.mjs";
import { hubTrust } from "./trust.mjs";
import { field, link, stat, tag } from "./ui.mjs";

const mib = b => b == null ? "—" : num(b / 1048576) + " MiB";
const kb = b => b == null ? "—" : b >= 1048576 ? num(b / 1048576) + " MB" : num(b / 1024) + " kB";

const TRUST_TEXT = {
  complete: "Every node reported recently and every saved sample belongs to an incident. Quiet means quiet.",
  partial: "Some of what this page shows may be incomplete. Problems from the nodes below can be missing.",
  blind: "Nothing current is reaching this page. Treat any \"all quiet\" as a guess.",
  unknown: "Waiting for the hub.",
};

function Reporting({ fleet }) {
  // Bar length: heartbeat age against three intervals, the point where liveness stops being "live".
  return html`<ul class="tape reporting">${fleet.map(n => {
    const interval = n.heartbeat?.interval_s || 60;
    const share = n.age_s == null ? 100 : Math.min(100, 100 * n.age_s / (3 * interval));
    const late = n.liveness !== "live";
    return html`<li key=${n.node}><span class="who">${link("node", n.node)}</span>
      <span class="meter"><i class=${late ? "late" : ""} style=${"width:" + Math.max(2, share) + "%"}></i></span>
      <span class=${late ? "warn" : "muted"}>${n.age_s == null ? "never" : dur(n.age_s)}</span></li>`;
  })}</ul>`;
}

function Footprint({ cost, ingest }) {
  const nodes = cost.nodes;
  const total = cost.wire_bytes || 0;
  return [
    html`<div class="stats">
      ${stat("On the wire", kb(total), "last " + num(cost.hours) + " h")}
      ${stat("Per day", kb(cost.per_day_bytes), "at this rate")}
      ${stat("Rows shipped", nodes.reduce((a, n) => a + n.rows, 0), "incidents, samples, heartbeats")}
      ${stat("Ingest now", num(ingest.rows_per_s) + " rows/s", num(ingest.wire_bps) + " B/s · " + dur(ingest.window_s))}
    </div>`,
    nodes.length ? html`<div class="scroll"><table class="footprint">
      <thead><tr><th scope="col" style="width:22%">Node</th><th scope="col" style="width:12%">Posts</th>
        <th scope="col" style="width:12%">Rows</th><th scope="col" style="width:14%">Wire</th>
        <th scope="col" style="width:14%">Unpacked</th><th scope="col" style="width:26%">Share of wire</th></tr></thead>
      <tbody>${nodes.map(n => html`<tr key=${n.node}><td>${link("node", n.node)}</td><td>${n.posts}</td><td>${n.rows}</td>
        <td>${kb(n.wire_bytes)}</td><td>${kb(n.raw_bytes)}</td>
        <td><span class="meter"><i style=${"width:" + (total ? Math.max(2, 100 * n.wire_bytes / total) : 0) + "%"}></i></span></td></tr>`)}</tbody>
    </table></div>` : html`<div class="empty">Nothing shipped in this window.</div>`,
  ];
}

function HealthBody({ data, overview, fleet, failure }) {
  const { storage: s, hub: h, cost, ingest } = data;
  const trust = hubTrust(overview, fleet, failure);
  return [
    html`<div class=${"trust " + trust.level}>
      <div class="trust-head"><span class=${"led " + (trust.level === "complete" ? "ok" : trust.level === "partial" ? "warn" : "alarm")}></span>
        <h3>Hub · ${trust.label}</h3></div>
      <p>${TRUST_TEXT[trust.level]}</p>
      ${trust.reasons.length ? html`<ul class="tape">${trust.reasons.map(r => html`<li>${r}</li>`)}</ul>` : null}
    </div>`,
    html`<h3 class="panel-title">Every node reporting</h3>`,
    html`<p class="muted">Time since each node's last heartbeat. The bar fills at three heartbeat intervals, where a node stops counting as live.</p>`,
    fleet.length ? html`<${Reporting} fleet=${fleet} />` : html`<div class="empty">No nodes yet.</div>`,
    html`<h3 class="panel-title">Evidence delivery</h3>`,
    html`<div class="frame">${h.orphan_samples ? [tag(h.orphan_samples + " unmatched samples", "warn"), " · oldest " + dur(h.oldest_orphan_s)] :
      "All samples have a parent incident."}
      <div class="kv">${Object.entries(h.rows).map(([k, v]) => field(k, v))}</div></div>`,
    html`<h3 class="panel-title">Footprint · what monitoring sends</h3>`,
    html`<${Footprint} cost=${cost} ingest=${ingest} />`,
    html`<h3 class="panel-title">Storage</h3>`,
    ...s.warnings.map(x => html`<div class="notice warn">${x}</div>`),
    html`<div class="stats">
      ${stat("Database", mib(s.db_bytes), "File on disk")}
      ${stat("Write-ahead log", mib(s.wal_bytes), "WAL on disk")}
      ${stat("Reusable space", mib(s.reusable_bytes), "Inside SQLite")}
      ${stat("Free disk", s.disk_free_pct == null ? "—" : s.disk_free_pct + "%", mib(s.disk_free_bytes))}
    </div>`,
    html`<div class="frame"><h3>Retention and ingest</h3>
      <div class="kv">${field("Keep history", s.retention_days > 0 ? s.retention_days + " days" : "Unlimited")}
      ${field("Last sweep", clock(s.last_prune_ts))}${field("Rows removed", s.last_pruned_rows)}
      ${field("Oldest heartbeat", clock(s.oldest_heartbeat_ts))}${field("Last ingest", clock(s.last_ingest_ts))}</div>
      <p class="muted">Reusable pages can hold new data. To release them to the filesystem, use smoke storage --compact with the service stopped and a verified backup.</p>
    </div>`,
  ];
}

export function HealthSection({ on, data, overview, fleet, failure }) {
  return html`<section id="v-health" class=${on ? "on" : ""}><h2>Hub trust & footprint</h2>
    <div id="storage">${on && data ? html`<${HealthBody} data=${data} overview=${overview} fleet=${fleet} failure=${failure} />` : null}</div></section>`;
}
