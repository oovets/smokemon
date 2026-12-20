// @ts-check
import { clock, dur } from "./format.mjs";
import { html, useState } from "./html.mjs";
import { Controls, Editor, readOnly, types } from "./integrations.mjs";
import { OperatorControl } from "./operator.mjs";
import { link, tag } from "./ui.mjs";

const days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const levels = ["", "Info", "Warning", "Error", "Critical"];
const signals = new Map(Object.entries({
  contact: "Lost contact", coverage: "Missing checks", "wifi.rssi": "Weak Wi-Fi signal",
  "wifi.unstable": "Unstable Wi-Fi", "ping.loss": "Packet loss", "ping.loss_run": "Sustained packet loss",
  "ping.late": "Late replies", "ping.rtt_med": "Latency", "app.*": "Application checks",
  "host.temp": "Temperature", "host.mem": "Memory usage", "host.swap": "Swap usage",
  "host.psi_cpu": "CPU pressure", "host.psi_io": "I/O pressure", "disk.used_pct": "Disk usage",
  "disk.inode_used_pct": "Inode usage", "net.err_rate": "Network errors",
}));
const signalName = key => signals.get(key) || key || "All signals";
const units = new Map([["wifi.rssi", "dBm"], ["ping.rtt_med", "ms"], ["host.temp", "°C"], ["net.err_rate", "/s"]]);
const unit = kind => units.get(kind) || (/^(ping|host|disk)\./.test(kind) && !kind.includes("*") ? "%" : "");
const base = {kind: "", label: "", min_severity: 2, minutes: 0, min_nodes: 1, comparison: "", value: ""};
// Presets only set matching conditions. Keep the chosen store, destination and delivery hours.
const presets = {
  offline: {name: "Node offline", kind: "contact", min_severity: 4},
  outage: {name: "Site outage", kind: "contact", min_severity: 4, min_nodes: 2},
  weak: {name: "Weak Wi-Fi", kind: "wifi.rssi", comparison: "<=", value: -80},
  unstable: {name: "Unstable Wi-Fi", kind: "wifi.unstable"},
  loss: {name: "High packet loss", kind: "ping.loss", comparison: ">=", value: 20, minutes: 5},
  latency: {name: "High latency", kind: "ping.rtt_med", comparison: ">=", value: 100, minutes: 5},
  coverage: {name: "Missing checks", kind: "coverage", minutes: 5},
  heat: {name: "High temperature", kind: "host.temp", comparison: ">=", value: 80},
  disk: {name: "Low disk space", kind: "disk.used_pct", comparison: ">=", value: 92},
  apps: {name: "Application issue", kind: "app.*"},
};
const everyDay = days.map((_, i) => i);
const schedules = {
  always: {title: "Every day · 24 hours", days: everyDay, start: "00:00", end: "00:00"},
  business: {title: "Mon–Fri · 09:00–17:00", days: everyDay.slice(0, 5), start: "09:00", end: "17:00"},
  store: {title: "Every day · 08:00–20:00", days: everyDay, start: "08:00", end: "20:00"},
  night: {title: "Every night · 20:00–08:00", days: everyDay, start: "20:00", end: "08:00"},
};
const zone = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
const zones = typeof Intl.supportedValuesOf === "function" ? Intl.supportedValuesOf("timeZone") : [zone];
const sortNames = new Intl.Collator(undefined, {numeric: true}).compare;
const unique = values => [...new Set(values.filter(Boolean))].sort(sortNames);
const pairs = values => values.map(v => [v, v]);
const delays = [[0, "Immediately"], [1, "1 minute"], [2, "2 minutes"], [5, "5 minutes"],
  [10, "10 minutes"], [15, "15 minutes"], [30, "30 minutes"], [60, "1 hour"], [120, "2 hours"]];
const operators = [["", "Any value"], ["<", "Below"], ["<=", "At most"], [">", "Above"], [">=", "At least"]];

function initialRule(r, destinations) {
  const active = destinations.filter(t => t.enabled);
  const selected = active.length === 1 ? [active[0].id] : [];
  return {...base, name: "", site: "", node: "", timezone: zone, ...schedules.always,
    enabled: true, targets: selected, ...r, minutes: (r.duration_s || 0) / 60, value: r.value ?? ""};
}

// Native selects cover the common case. An explicit custom option preserves wildcard filters,
// unpublished targets and durations that don't fall on the preset intervals.
function Choice({ title, name, value, options, onChange, number = null }) {
  const [manual, setManual] = useState(false);
  const custom = manual || !options.some(([v]) => String(v) === String(value));
  const other = "\u0001"; // never a printable filter value
  const choose = e => {
    const next = e.currentTarget.value;
    setManual(next === other);
    if (next !== other) onChange(next);
  };
  return html`<div class="rule-choice">
    <label>${title}
      <select name=${custom ? null : name} value=${custom ? other : String(value)} onChange=${choose}>
        ${options.map(([v, label]) => html`<option value=${v}>${label}</option>`)}
        <option value=${other}>${number ? "Custom…" : "Custom pattern…"}</option>
      </select>
    </label>
    ${custom ? html`<input type=${number ? "number" : "text"} name=${name} aria-label=${"Custom " + title}
      placeholder=${number ? title : "Name or pattern, e.g. shop-*"} maxlength="120" value=${value}
      required min=${number?.[0]} max=${number?.[1]} step=${number?.[2]} onInput=${e => onChange(e.currentTarget.value)} />` : null}
  </div>`;
}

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
        <td>${row.uid ? link("incident", row.uid, row.kind + " · " + row.label) : signalName(row.kind)}</td>
        <td>${levels[row.severity]}</td></tr>`)}</tbody>
    </table></div>` : null}
    ${result.count > result.matches.length ? html`<p>Showing the latest ${result.matches.length} matches.</p>` : null}
  </div>`;
}

function RuleEditor({ data, edit, fleet, onClose, onDone }) {
  const destinations = data.integrations.filter(t => t.id);
  const [r, setRule] = useState(() => initialRule(edit.item, destinations));
  const [preset, setPreset] = useState("");
  const [named, setNamed] = useState(Boolean(edit.item.id));
  const [schedule, setSchedule] = useState(() => Object.keys(schedules).find(k => {
    const s = schedules[k];
    return s.start === r.start && s.end === r.end && String(s.days) === String(r.days);
  }) || "custom");
  const change = patch => setRule(prev => ({...prev, ...patch}));
  const toggle = (items, n) => items.includes(n) ? items.filter(v => v !== n) : [...items, n];
  const automatic = (id, site, node) => {
    if (!id) return "";
    const title = [presets[id].name, node || site].filter(Boolean).join(" · ");
    const existing = new Set(data.rules.map(rule => rule.name));
    let name = title.slice(0, 80);
    for (let n = 2; existing.has(name); n++) name = title.slice(0, 70) + " (" + n + ")";
    return name;
  };
  const apply = id => {
    const p = presets[id] || base;
    const node = p.min_nodes > 1 ? "" : r.node;
    setPreset(id);
    change({...base, ...p, name: named ? r.name : automatic(id, r.site, node), node});
  };
  const scopeChange = (site, node) => change({site, node, name: named ? r.name : automatic(preset, site, node)});
  const modified = preset && Object.keys(base).some(k => String(r[k]) !== String(presets[preset][k] ?? base[k]));
  const submit = () => ({
    name: r.name.trim(), kind: r.kind.trim(), node: r.node.trim(), site: r.site.trim(), label: r.label.trim(),
    min_severity: Number(r.min_severity), min_nodes: Number(r.min_nodes), duration_s: Math.round(r.minutes * 60),
    comparison: r.comparison, value: r.comparison && r.value !== "" ? Number(r.value) : null,
    days: r.days, timezone: r.timezone, start: r.start, end: r.end, targets: r.targets, enabled: r.enabled,
  });
  const sites = unique(fleet.map(n => n.site));
  const pattern = v => /[*?\[]/.test(v);
  const scope = fleet.filter(n => !r.site || pattern(r.site) || n.site === r.site);
  const nodes = unique(scope.map(n => n.node));
  const atSite = scope.filter(n => !r.node || pattern(r.node) || n.node === r.node);
  const grouped = new Map();
  for (const n of atSite) if (n.site) grouped.set(n.site, (grouped.get(n.site) || 0) + 1);
  const impossible = !pattern(r.site) && !pattern(r.node) && (!atSite.length ||
    (r.min_nodes > 1 && ![...grouped.values()].some(count => count >= r.min_nodes)));
  const seen = data.observed || {};
  const kinds = [...new Set([...signals.keys(), ...data.signals, ...Object.keys(seen), ...data.rules.map(rule => rule.kind).filter(Boolean)])];
  const health = r.kind === "contact" || r.kind === "coverage";
  const labels = health ? sites : unique(Object.entries(seen)
    .filter(([kind]) => !r.kind || kind === r.kind || (r.kind.endsWith("*") && kind.startsWith(r.kind.slice(0, -1))))
    .flatMap(([, targets]) => targets));
  const customHours = schedule === "custom";
  const advanced = [levels[r.min_severity] + (r.min_severity < 4 ? " or higher" : ""),
    Number(r.min_nodes) > 1 && "At least " + r.min_nodes + " nodes per site", r.label && "Target " + r.label,
    r.comparison && "Peak " + r.comparison + " " + r.value + " " + unit(r.kind)].filter(Boolean).join(" · ");
  const choice = (name, title, all, options, onChange) => html`<${Choice}
    key=${name + preset + (name === "node" ? r.site : name === "label" ? r.kind : "")} name=${name}
    title=${title} value=${r[name]} options=${[["", all], ...options]} onChange=${onChange} />`;

  return html`<${Editor} edit=${edit} access=${data} rules values=${submit} onClose=${onClose} onDone=${onDone} preview=${preview}>
    <div class="rule-start">
      <label>Preset<select id="rule-preset" value=${modified ? "modified" : preset} onChange=${e => apply(e.currentTarget.value)}>
        ${modified ? html`<option value="modified" disabled>Custom conditions</option>` : null}
        <option value="">${preset ? "Reset conditions" : edit.item.id ? "Current conditions" : "Choose a preset or build your own"}</option>
        ${Object.entries(presets).map(([id, p]) => html`<option value=${id}>${p.name}</option>`)}
      </select></label>
      <label>Rule name<input name="name" required maxlength="80" value=${r.name} placeholder="Name this rule"
        onInput=${e => { setNamed(Boolean(e.currentTarget.value)); change({name: e.currentTarget.value}); }} /></label>
    </div>
    <div class="rule-match">
      ${choice("kind", "Signal", "All signals", kinds.map(k => [k, signalName(k)]),
        kind => change({kind, comparison: "", value: "", label: ""}))}
      ${choice("site", "Site", "All sites", pairs(sites), site => scopeChange(site, ""))}
      ${choice("node", "Node", "All nodes", pairs(nodes), node => scopeChange(r.site, node))}
      <${Choice} key=${"minutes" + preset} name="minutes" title="Open for (minutes)" value=${r.minutes}
        options=${delays} number=${[0, 43200, "any"]} onChange=${minutes => change({minutes})} />
    </div>
    ${impossible ? html`<p class="warn" role="status">No current site matches this node selection and minimum count.</p>` :
      r.kind === "contact" ? html`<p class="muted">Lost contact starts after three missed heartbeat intervals. The delay starts then.</p>` : null}
    <details class="rule-advanced">
      <summary>Advanced filters <span>${advanced}</span></summary>
      <div class="rule-match">
        <label>Minimum severity<select name="min_severity" value=${r.min_severity}
          onChange=${e => change({min_severity: Number(e.currentTarget.value)})}>
          ${levels.slice(1).map((text, i) => html`<option value=${i + 1}>${text}</option>`)}
        </select></label>
        <${Choice} key=${"nodes" + preset} name="min_nodes" title="Minimum nodes per site" value=${r.min_nodes}
          options=${[1, 2, 3, 4, 5, 10].map(n => [n, n === 1 ? "1 node" : n + " nodes"])}
          number=${[1, 100000, 1]} onChange=${min_nodes => change({min_nodes})} />
        ${choice("label", "Target", "All targets", pairs(labels), label => change({label}))}
        <div class="route-peak"><label>Recorded peak<select name="comparison" value=${r.comparison}
          disabled=${health && !r.comparison} onChange=${e => change({comparison: e.currentTarget.value})}>
          ${operators.map(([op, text]) => html`<option value=${op}>${text}</option>`)}
        </select></label>
        ${r.comparison ? html`<label>Threshold ${unit(r.kind)}
          <input name="value" type="number" step="any" required value=${r.value}
            onInput=${e => change({value: e.currentTarget.value})} /></label>` : null}</div>
      </div>
      <p class="muted">Use * in a custom pattern to match a group. Peaks use the worst recorded value during an incident.</p>
    </details>
    <div class="rule-delivery">
      <label>Delivery hours<select name="schedule" value=${schedule} onChange=${e => {
        const id = e.currentTarget.value;
        setSchedule(id);
        if (id !== "custom") change(schedules[id]);
      }}>
        ${Object.entries(schedules).map(([id, s]) => html`<option value=${id}>${s.title}</option>`)}
        <option value="custom">Custom hours…</option>
      </select></label>
      ${schedule !== "always" ? html`<label>Time zone<select name="timezone" value=${r.timezone}
        onChange=${e => change({timezone: e.currentTarget.value})}>
        ${[...new Set([zone, "UTC", r.timezone, ...zones])].map(z => html`<option value=${z}>${z}</option>`)}
      </select></label>` : null}
      <div class="rule-recipients"><b>Send to</b><div class="flex route-options">
        ${destinations.map(t => html`<label class="route-check" key=${t.id}>
          <input type="checkbox" name="targets" value=${t.id} checked=${r.targets.includes(t.id)}
            onChange=${() => change({targets: toggle(r.targets, t.id)})} />
          ${t.name} · ${types[t.kind]} ${t.enabled ? "" : "(disabled)"}
        </label>`)}
      </div></div>
      <label class="route-check"><input name="enabled" type="checkbox" checked=${r.enabled}
        onChange=${e => change({enabled: e.currentTarget.checked})} /> Rule enabled</label>
    </div>
    ${customHours ? html`<div class="rule-custom-time">
      <div class="flex route-days">${days.map((day, i) => html`<label class="route-check">
        <input type="checkbox" name="days" value=${i} checked=${r.days.includes(i)}
          onChange=${() => change({days: toggle(r.days, i).sort()})} /> ${day}
      </label>`)}</div>
      ${["start", "end"].map(k => html`<label>${k === "start" ? "Start" : "End"}
        <input name=${k} type="time" required value=${r[k]} onInput=${e => change({[k]: e.currentTarget.value})} /></label>`)}
    </div><p class="muted">Equal times cover 24 hours. An overnight shift starts on the selected weekday.</p>` : null}
    ${!r.targets.length ? html`<p class="muted">Choose a destination to save. You can preview without one.</p>` :
      !destinations.some(t => t.enabled && r.targets.includes(t.id)) ? html`<p class="warn">No selected destination is enabled.</p>` : null}
  </${Editor}>`;
}

function summary(r) {
  const schedule = [r.days.length === 7 ? "Every day" : r.days.map(i => days[i]).join(", "),
    r.start === r.end && r.start === "00:00" ? "All day" : r.start + "–" + r.end, r.timezone];
  const filters = [r.site && "Site " + r.site, r.node && "Node " + r.node, signalName(r.kind),
    r.label && "Target " + r.label, r.comparison && "Peak " + r.comparison + " " + r.value + " " + unit(r.kind),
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
