// @ts-check
// Monitoring tab: the hub's own storage, retention and evidence delivery.
import { clock, dur, num } from "./format.mjs";
import { html } from "./html.mjs";
import { field, stat, tag } from "./ui.mjs";

const mib = b => b == null ? "—" : num(b / 1048576) + " MiB";

function HealthBody({ storage: s, hub: h }) {
  return [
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
    html`<h3 class="panel-title">Evidence delivery</h3>`,
    html`<div class="frame">${h.orphan_samples ? [tag(h.orphan_samples + " unmatched samples", "warn"), " · oldest " + dur(h.oldest_orphan_s)] :
      "All samples have a parent incident."}
      <div class="kv">${Object.entries(h.rows).map(([k, v]) => field(k, v))}</div></div>`,
  ];
}

export function HealthSection({ on, data }) {
  return html`<section id="v-health" class=${on ? "on" : ""}><h2>Monitoring health</h2>
    <div id="storage">${on && data ? html`<${HealthBody} storage=${data.storage} hub=${data.hub} />` : null}</div></section>`;
}
