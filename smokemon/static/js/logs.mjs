// @ts-check
// Events tab: elevated events and captured log excerpts from the last 24 hours.
import { clock } from "./format.mjs";
import { html } from "./html.mjs";
import { link } from "./ui.mjs";

export function LogsSection({ on, data }) {
  let body = null;
  if (on && data) {
    body = !data.events.length && !data.excerpts.length ? html`<div class="empty">No elevated events in this window.</div>` : [
      html`<table><thead><tr><th>when</th><th>node</th><th>source</th><th>event</th><th>detail</th></tr></thead>
        <tbody>${data.events.map(e => html`<tr>
          <td><span class=${"dot sev" + e.rank}></span>${clock(e.ts)}</td>
          <td>${e.node}</td><td>${e.source}</td><td>${e.event}</td>
          <td class="muted">${e.detail}</td></tr>`)}</tbody></table>`,
      ...data.excerpts.map(e => html`<p class="mono">${clock(e.ts)} · ${e.node} · ${e.uid ? link("incident", e.uid, e.path) : e.path} · ${e.reason}</p>`),
    ];
  }
  return html`<section id="v-logs" class=${on ? "on" : ""}><h2>Elevated events · last 24 hours</h2><div id="logs">${body}</div></section>`;
}
