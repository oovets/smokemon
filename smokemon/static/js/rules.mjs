// @ts-check
import { clock, dur } from "./format.mjs";
import { html, useState } from "./html.mjs";
import { Controls, Editor, readOnly, types } from "./integrations.mjs";
import { OperatorControl } from "./operator.mjs";
import { link, tag } from "./ui.mjs";

const days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const levels = ["", "Info", "Warning", "Error", "Critical"];
const signals = {contact: "Lost contact", coverage: "Missing checks", "ping.loss": "Packet loss",
  "ping.loss_run": "Sustained packet loss", "ping.rtt_med": "Latency", "wifi.rssi": "Wi-Fi signal",
  "app.*": "Application checks", "host.temp": "Temperature"};

function preview(result) {
  return html`<div class="rule-preview" role="status">
    <h3>${result.count} matching occurrences · last 7 days</h3>
    ${result.truncated ? html`<p class="warn">The history limit was reached. Results are partial.</p>` : null}
    <p class="muted">Estimate from retained incidents and heartbeats using current site labels and recorded peaks.
      Ignores mute, acknowledgement, maintenance, repeat timing and delivery status. Nothing was sent.</p>
    ${result.matches.length ? html`<div class="scroll"><table>
      <thead><tr><th>First match</th><th>Site</th><th>Node</th><th>Signal</th><th>Severity</th></tr></thead>
      <tbody>${result.matches.map(row => html`<tr>
        <td>${clock(row.matched_ts)}</td><td>${row.site || "—"}</td><td>${link("node", row.node)}</td>
        <td>${row.uid ? link("incident", row.uid, row.kind + " · " + row.label) : signals[row.kind]}</td>
        <td>${levels[row.severity]}</td></tr>`)}</tbody>
    </table></div>` : null}
    ${result.count > result.matches.length ? html`<p>Showing the latest ${result.matches.length} matches.</p>` : null}
  </div>`;
}

function readRule(f) {
  const values = Object.fromEntries(["name", "site", "node", "kind", "label", "comparison", "timezone", "start", "end"]
    .map(k => [k, String(f.get(k) ?? "").trim()]));
  return {...values, enabled: f.has("enabled"), min_severity: Number(f.get("min_severity")),
    min_nodes: Number(f.get("min_nodes")), duration_s: Number(f.get("minutes")) * 60,
    days: f.getAll("days").map(Number), targets: f.getAll("targets").map(Number),
    value: f.get("value") ? Number(f.get("value")) : null};
}

function RuleEditor({ data, edit, fleet, onClose, onDone }) {
  const r = edit.item;
  const [severity, setSeverity] = useState(String(r.min_severity || 2));
  const [comparison, setComparison] = useState(r.comparison || "");
  const field = (key, title, hint, choices = []) => html`<label>${title}
    <input name=${key} defaultValue=${r[key] || ""} list=${"options-" + key} maxlength="120" placeholder=${hint} />
    <datalist id=${"options-" + key}>${choices.map(v => html`<option value=${v}>${signals[v] || ""}</option>`)}</datalist>
  </label>`;
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  const zones = typeof Intl.supportedValuesOf === "function" ? Intl.supportedValuesOf("timeZone") : [zone];
  const sites = [...new Set(fleet.map(n => n.site).filter(Boolean))].sort();
  const kinds = [...new Set([...data.signals, ...data.rules.map(rule => rule.kind).filter(Boolean)])];
  return html`<${Editor} edit=${edit} rules values=${readRule} onClose=${onClose} onDone=${onDone} preview=${preview}>
    <div class="route-fields">
      <label>Rule name<input name="name" required maxlength="80" defaultValue=${r.name || ""} placeholder="Store offline" /></label>
      <label>Minimum severity<select name="min_severity" value=${severity} onChange=${e => setSeverity(e.currentTarget.value)}>
        ${levels.slice(1).map((text, i) => html`<option value=${i + 1}>${text}</option>`)}
      </select></label>
      <label>Open for (minutes)<input name="minutes" type="number" min="0" max="43200" required
        defaultValue=${String((r.duration_s || 0) / 60)} /></label>
      <label>Minimum nodes per site<input name="min_nodes" type="number" min="1" max="100000" required
        defaultValue=${String(r.min_nodes || 1)} /></label>
    </div>
    <h4>Match alerts</h4>
    <div class="route-fields">
      ${field("site", "Site", "All sites", sites)}
      ${field("node", "Node", "All nodes", fleet.map(n => n.node).sort())}
      ${field("kind", "Signal", "All signals", kinds)}
      ${field("label", "Target", "All targets")}
      <div class="route-peak"><label>Recorded peak<select name="comparison" value=${comparison} onChange=${e => setComparison(e.currentTarget.value)}>
        <option value="">Any value</option>
        ${[["<", "Below"], ["<=", "At most"], [">", "Above"], [">=", "At least"]].map(([op, label]) =>
          html`<option value=${op}>${label}</option>`)}
      </select></label>
      ${comparison ? html`<label>Threshold<input name="value" type="number" step="any" required defaultValue=${r.value ?? ""} /></label>` : null}</div>
    </div>
    <p class="muted">Blank matches all. Use * for a group such as shop-* or app.*. Use contact for missing heartbeats and coverage for missing checks.
      Peak filters use the signal's units. Duration measures how long the incident has been open.</p>
    <h4>Delivery hours</h4>
    <div class="flex route-days">${days.map((day, i) => html`<label class="route-check">
      <input type="checkbox" name="days" value=${i} defaultChecked=${!r.days || r.days.includes(i)} /> ${day}
    </label>`)}</div>
    <div class="route-fields">
      <label>Start<input name="start" type="time" required defaultValue=${r.start || "00:00"} /></label>
      <label>End<input name="end" type="time" required defaultValue=${r.end || "00:00"} /></label>
      <label>Time zone<input name="timezone" list="rule-zones" required maxlength="80" defaultValue=${r.timezone || zone} /></label>
      <datalist id="rule-zones"><option value="UTC" />${zones.map(z => html`<option value=${z} />`)}</datalist>
    </div>
    <p class="muted">Equal times cover 24 hours. An overnight shift starts on the selected weekday.</p>
    <h4>Send to</h4>
    <div class="flex route-options">${data.integrations.filter(t => t.id).map(t => html`<label class="route-check" key=${t.id}>
      <input type="checkbox" name="targets" value=${t.id} defaultChecked=${r.targets?.includes(t.id) || false} />
      ${t.name} · ${types[t.kind]} ${t.enabled ? "" : "(disabled)"}
    </label>`)}</div>
    <label class="route-check"><input name="enabled" type="checkbox" defaultChecked=${r.enabled ?? true} /> Rule enabled</label>
  </${Editor}>`;
}

function summary(r) {
  const schedule = [r.days.length === 7 ? "Every day" : r.days.map(i => days[i]).join(", "),
    r.start === r.end && r.start === "00:00" ? "All day" : r.start + "–" + r.end, r.timezone];
  const filters = [r.site && "Site " + r.site, r.node && "Node " + r.node, r.kind || "Any signal",
    r.label && "Target " + r.label, r.comparison && "Peak " + r.comparison + " " + r.value,
    levels[r.min_severity] + (r.min_severity < 4 ? "+" : ""),
    r.duration_s && "Open for " + dur(r.duration_s), r.min_nodes > 1 && "At least " + r.min_nodes + " nodes per site"];
  return html`<div class="route-summary">${filters.filter(Boolean).join(" · ")}
    <div class="mono muted">${schedule.join(" · ")}</div></div>`;
}

export function RuleManager({ data, fleet, onDone }) {
  const [edit, setEdit] = useState(null);
  const [message, setMessage] = useState("");
  const reason = readOnly(data);
  const open = (action, item = {}) => { setMessage(""); setEdit({action, item}); };
  const close = msg => { setEdit(null); setMessage(msg); };
  const targets = new Map(data.integrations.filter(t => t.id).map(t => [t.id, t]));
  return html`<div id="alert-rules">
    <div class="flex"><h3>Alert rules</h3><span class="spacer"></span><a href="#integrations">Integrations</a>
      <${OperatorControl} data=${data} onDone=${onDone} />
      ${reason || edit || !targets.size ? null : html`<button class="primary" onClick=${() => open("save")}>+ Add rule</button>`}
    </div>
    ${reason ? html`<p class="notice">${reason}</p>` : null}
    ${message ? html`<p role="status" class="ok">${message}</p>` : null}
    ${!reason && edit ? html`<${RuleEditor} data=${data} edit=${edit} fleet=${fleet} onClose=${close} onDone=${onDone} />` : null}
    ${data.rules.length ? data.rules.map(r => html`<article class="rule-row" key=${r.id}>
      <div><h3>${r.name}</h3>${tag(r.enabled ? "Enabled" : "Disabled", r.enabled ? "ok" : "")}</div>
      ${summary(r)}
      <div><h4>Send to</h4>${r.targets.map(i => html`<div>${targets.get(i)?.name}${targets.get(i)?.enabled ? "" : " (disabled)"}</div>`)}</div>
      ${edit || reason ? null : html`<${Controls} item=${r} open=${open} />`}
    </article>`) : edit ? null : html`<p class="empty">${targets.size ?
      "No rules yet. Add a rule to route matching alerts to your integrations." :
      html`<a href="#integrations">Add a destination in Integrations</a> before creating your first rule.`}</p>`}
  </div>`;
}
