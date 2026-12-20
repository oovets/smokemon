// @ts-check
// Alerts tab: where notifications go, which alerts the hub is tracking and what happened to each.
import { clock, dur } from "./format.mjs";
import { html } from "./html.mjs";
import { link, tag } from "./ui.mjs";

const SEVERITY = {1: "info", 2: "warn", 3: "error", 4: "crit"};
const STATUS = {
  sent: ["sent", "ok", "Delivered to the destination."],
  held: ["held", "warn", "Not paged: the node is in maintenance or the incident is acknowledged."],
  muted: ["muted", "", "Not paged: matches SMOKEMON_ALERT_MUTE."],
  tracked: ["tracked", "", "Tracked only: no destination is configured."],
  unsent: ["not sent", "err", "The last send failed; it is retried on the next pass."],
};

function Destination({ a }) {
  const d = a.destination;
  return html`<div class="frame destination">
    <div class="flex"><span class=${"led " + (d.kind ? "ok" : "unknown")}></span>
      <h3>${d.kind ? d.kind + " · " + d.host : "No destination configured"}</h3></div>
    <p class="muted">${d.kind ? "Only the kind and host are shown here; the full address stays on the hub." :
      a.tracking ? "Alerts are tracked below but nothing is sent. Set SMOKEMON_NOTIFY_URL on the hub to page an ntfy topic, Slack, Discord or any JSON webhook." :
        "The alert pass is off (SMOKEMON_ALERT_TRACK=0 and no SMOKEMON_NOTIFY_URL)."}</p>
    <div class="kv">
      <div><span>Pages from</span>${SEVERITY[a.min_severity] || a.min_severity}</div>
      <div><span>Repeats after</span>${dur(a.renotify_s)}</div>
      <div><span>Recoveries</span>${a.notify_resolved ? "sent" : "not sent"}</div>
      <div><span>Checked every</span>${dur(a.eval_interval_s)}</div>
      <div><span>Muted</span>${a.mute.length ? a.mute.join(", ") : "nothing"}</div>
    </div>
  </div>`;
}

export function AlertsSection({ on, data, fleet }) {
  let body = null;
  if (on && data) {
    const windows = data.windows || [];
    body = [
      html`<${Destination} a=${data} />`,
      html`<h3 class="panel-title">Maintenance windows</h3>`,
      windows.length ? html`<ul class="tape">${windows.map(w => html`<li key=${w.id}>
        ${tag(w.state, w.state === "active" ? "warn" : "")} ${link("node", w.node)}
        <span>${clock(w.from_ts)} – ${clock(w.until_ts)}</span><span class="muted">${w.note}</span></li>`)}</ul>` :
        html`<p class="muted">No window is running or scheduled. Plan one from a node's page (operator token required).</p>`,
      html`<p class="muted">During a window, notifications for that node are held; incidents are still recorded, and one still open when the window ends alerts then.</p>`,
      html`<h3 class="panel-title">Tracked alerts</h3>`,
      data.alerts.length ? html`<div class="scroll"><table>
        <thead><tr><th scope="col" style="width:14%">Since</th><th scope="col" style="width:10%">Severity</th>
          <th scope="col" style="width:14%">Node</th><th scope="col" style="width:34%">Alert</th>
          <th scope="col" style="width:14%">Last sent</th><th scope="col" style="width:14%">Status</th></tr></thead>
        <tbody>${data.alerts.map(r => {
          const [label, tone, why] = STATUS[r.status] || [r.status, "", ""];
          // Incident alerts are keyed by uid; node health alerts by "silent:<node>" or "coverage:<node>".
          const what = r.key.includes(":") ? r.detail : [r.kind, r.label === "-" ? "" : r.label].join(" ").trim();
          return html`<tr key=${r.key}><td>${clock(r.first_ts)}</td><td>${tag(SEVERITY[r.severity] || r.severity,
            r.severity >= 3 ? "err" : r.severity === 2 ? "warn" : "")}</td>
            <td>${link("node", r.node)}</td>
            <td>${r.key.includes(":") ? what : link("incident", r.key, what)}</td>
            <td>${r.notified_ts ? clock(r.notified_ts) : "—"}</td>
            <td><span title=${why}>${tag(label, tone)}</span></td></tr>`;
        })}</tbody></table></div>` :
        html`<div class="empty">No alerts are firing.</div>`,
    ];
  }
  return html`<section id="v-alerts" class=${on ? "on" : ""}><h2>Alerts</h2><div id="alerts">${body}</div></section>`;
}
