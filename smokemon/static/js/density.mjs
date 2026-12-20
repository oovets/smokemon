// @ts-check
// Density tab: incident spans per node and hour over the last 7 days.
import { clock } from "./format.mjs";
import { html } from "./html.mjs";

// Colour by the worst severity in the hour (CSS .w2-.w4), strength by how many incidents.
const cellClass = (count, worst) => "cell" + (count ? " w" + Math.min(4, Math.max(2, worst)) : "");
const cellStyle = count => count ? "opacity:" + Math.min(1, .45 + count * .18) : null;

export function DensitySection({ on, data }) {
  let body = null;
  if (on && data) {
    body = !data.nodes.length ? html`<div class="empty">No incidents recorded in this window.</div>` :
      html`<table><tbody>${data.nodes.map(n => html`<tr><th>${n}</th>${data.counts[n].map((c, i) => html`<td>
        <div class=${cellClass(c, data.worst[n][i])} style=${cellStyle(c)} title=${n + " · " + clock(data.hour0 + i * 3600) + " · " + c + " incident(s)"}></div></td>`)}</tr>`)}</tbody></table>`;
  }
  return html`<section id="v-density" class=${on ? "on" : ""}><h2>Incident density · last 7 days</h2>
    <p class="muted">Each cell counts incident spans in one hour. Blank hours can include gaps in monitoring.</p>
    <div class="grid" id="density">${body}</div></section>`;
}
