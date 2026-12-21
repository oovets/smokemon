// @ts-check
// Alerts tab: where notifications go, which alerts the hub is tracking and what happened to each.
import { clock, dur } from "./format.mjs";
import { html } from "./html.mjs";
import { RuleManager } from "./rules.mjs";
import { link, tag } from "./ui.mjs";

const SEVERITY = {1: "info", 2: "warn", 3: "error", 4: "crit"};
const STATUS = {
  sent: ["sent", "ok", "Delivered to the destination."],
  held: ["held", "warn", "Not paged: the node is in maintenance or the incident is acknowledged."],
  muted: ["muted", "", "Not paged: matches SMOKEMON_ALERT_MUTE."],
  tracked: ["tracked", "", "No matching delivery yet."],
  partial: ["retrying", "warn", "At least one delivery needs a retry."],
  scheduled: ["recovered", "ok", "Recovery will be sent in the next delivery window."],
  queued: ["queued", "warn", "Waiting for delivery."],
  unsent: ["not sent", "err", "The hub will retry eligible alerts. See delivery history for details."],
};

function Destination({ a }) {
  const d = a.destination;
  return html`<div class="frame destination">
    <div class="flex"><span class=${"led " + (d.kind || a.active_rules ? "ok" : "unknown")}></span>
      <h3>${d.kind ? "Environment · " + d.kind + " · " + d.host : a.active_rules ? "Rule delivery" : "Tracking"}</h3></div>
    <p class="muted">${d.kind ? "The environment destination runs independently of dashboard rules." :
      a.active_rules ? "Each rule chooses its own severity and destinations." :
      a.tracking ? "Tracking only. Add an integration and an alert rule to send notifications." :
        "Tracking is off. Enabling a rule with an active destination starts delivery."}</p>
    <div class="kv">
      <div><span>${d.kind ? "Environment from" : "Tracking default"}</span>${SEVERITY[a.min_severity] || a.min_severity}</div>
      <div><span>Repeats after</span>${dur(a.renotify_s)}</div>
      <div><span>Recoveries</span>${a.notify_resolved ? "sent" : "not sent"}</div>
      <div><span>Checked every</span>${dur(a.eval_interval_s)}</div>
      <div><span>Muted</span>${a.mute.length ? a.mute.join(", ") : "nothing"}</div>
    </div>
  </div>`;
}

export function AlertsSection({ on, data, fleet, routing, onDone }) {
  let body = null;
  if (on && data) {
    const windows = data.windows || [];
    body = [
      routing ? html`<${RuleManager} data=${routing} fleet=${fleet} onDone=${onDone} />` : null,
      html`<${Destination} a=${data} />`,
      html`<h3 class="panel-title">Maintenance windows</h3>`,
      windows.length ? html`<ul class="tape">${windows.map(w => html`<li key=${w.id}>
        ${tag(w.state, w.state === "active" ? "warn" : "")} ${link("node", w.node)}
        <span>${clock(w.from_ts)} – ${clock(w.until_ts)}</span><span class="muted">${w.note}</span></li>`)}</ul>` :
        html`<p class="muted">No window is running or scheduled. Plan one from a node's page${routing?.operator_direct === true ? "" : " (operator token required)"}.</p>`,
      html`<p class="muted">During a window, notifications for that node are held; incidents are still recorded, and one still open when the window ends alerts then.</p>`,
      html`<h3 class="panel-title">Tracked alerts</h3>`,
      data.alerts.length ? html`<div class="scroll"><table>
        <thead><tr><th scope="col" style="width:14%">Since</th><th scope="col" style="width:10%">Severity</th>
          <th scope="col" style="width:14%">Node</th><th scope="col" style="width:34%">Alert</th>
          <th scope="col" style="width:14%">Last sent</th><th scope="col" style="width:14%">Status</th></tr></thead>
        <tbody>${data.alerts.map(r => {
          const [label, tone, why] = STATUS[r.status] || [r.status, "", ""];
          // Incident alerts are keyed by uid; node health alerts by "silent:<node>" or "coverage:<node>".
          const what = ["contact", "coverage"].includes(r.kind) || (r.detail && r.kind.startsWith("ping.")) || r.detail?.startsWith("Access point issue")
            ? r.detail : [r.kind, r.label === "-" ? "" : r.label].join(" ").trim();
          return html`<tr key=${r.key}><td>${clock(r.first_ts)}</td><td>${tag(SEVERITY[r.severity] || r.severity,
            r.severity >= 3 ? "err" : r.severity === 2 ? "warn" : "")}</td>
            <td>${link("node", r.node)}</td>
            <td>${["contact", "coverage"].includes(r.kind) ? what : link("incident", r.key, what)}</td>
            <td>${r.notified_ts ? clock(r.notified_ts) : "—"}</td>
            <td><span title=${why}>${tag(label, tone)}</span>
              ${(r.deliveries || []).map(d => html`<div class="mono">${d.name} · ${d.retry_at ? "retry " + clock(d.retry_at) : d.pending || "sent"}</div>`)}</td></tr>`;
        })}</tbody></table></div>` :
        html`<div class="empty">No alerts are being tracked.</div>`,
    ];
  }
  return html`<section id="v-alerts" class=${on ? "on" : ""}><h2>Alerts</h2><div id="alerts">${body}</div></section>`;
}
