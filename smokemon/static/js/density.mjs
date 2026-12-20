// @ts-check
// Density tab: incident spans per node and hour over the last 7 days.
import { clock } from "./format.mjs";
import { html } from "./html.mjs";

function cellStyle(count, worst) {
  if (!count) return null;
  const bg = worst >= 4 ? "#ff6b6b" : worst >= 3 ? "#f85149" : "#d29922";
  return "background:" + bg + ";opacity:" + Math.min(1, .45 + count * .18);
}

export function DensitySection({ on, data }) {
  let body = null;
  if (on && data) {
    body = !data.nodes.length ? html`<div class="empty">No incidents recorded in this window.</div>` :
      html`<table><tbody>${data.nodes.map(n => html`<tr><th>${n}</th>${data.counts[n].map((c, i) => html`<td>
        <div class="cell" style=${cellStyle(c, data.worst[n][i])} title=${n + " · " + clock(data.hour0 + i * 3600) + " · " + c + " incident(s)"}></div></td>`)}</tr>`)}</tbody></table>`;
  }
  return html`<section id="v-density" class=${on ? "on" : ""}><h2>Incident density · last 7 days</h2>
    <p class="muted">Each cell counts incident spans in one hour. Blank hours can include gaps in monitoring.</p>
    <div class="grid" id="density">${body}</div></section>`;
}
