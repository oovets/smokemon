// @ts-check
// Node page extras: what the node reports about itself (inventory) and when its own footprint
// governor reduced detail. Shown under the node card on #node=<name>.
import { clock } from "./format.mjs";
import { html } from "./html.mjs";
import { tag } from "./ui.mjs";

const DAY = 86400;

/** Inventory facts as rows, newest change first; `recent` marks changes in the last day. */
export function inventoryRows(facts, now) {
  return Object.entries(facts || {})
    .map(([key, f]) => ({key, value: f.value, ts: f.ts, recent: now - f.ts < DAY}))
    .sort((a, b) => (b.recent - a.recent) || a.key.localeCompare(b.key));
}

export function NodeDetails({ info, now }) {
  if (!info) return null;
  const rows = inventoryRows(info.facts, now);
  // A node's first report makes every fact "recent"; only call out changes on a node that has
  // been reporting for longer than that.
  const established = rows.length && rows.some(r => !r.recent);
  const governor = info.events.filter(e => e.source === "governor");
  return html`<div class="node-details">
    <div class="frame">
      <div class="title-row"><h3>Detail level · 7 days</h3>${governor.length ?
        tag(governor.length + " reductions", "warn") : tag("full detail", "ok")}</div>
      <p class="muted">When smokemon itself gets too heavy for this node it skips its least essential probes for a cycle.
        A reduction means less was looked at, not that nothing happened.</p>
      ${governor.length ? html`<ul class="tape">${governor.map(e => html`<li key=${e.ts}><span>${clock(e.ts)}</span>
        <b class="warn">${e.event}</b><span class="muted">${e.detail}</span></li>`)}</ul>` : null}
    </div>
    <div class="frame">
      <div class="title-row"><h3>Inventory</h3>${established && rows.some(r => r.recent) ?
        tag(rows.filter(r => r.recent).length + " changed in 24 h", "warn") : null}</div>
      ${rows.length ? html`<dl class="facts">${rows.map(r => html`<div key=${r.key} class=${established && r.recent ? "changed" : ""}>
        <dt>${r.key}</dt><dd>${r.value}</dd><dd class="muted">${established && r.recent ? "changed " : "since "}${clock(r.ts)}</dd></div>`)}</dl>` :
        html`<p class="muted">This node has not reported any device facts.</p>`}
    </div>
  </div>`;
}
