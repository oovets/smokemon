// @ts-check
// The same selected heartbeat drives the fleet row and the single-node view.
import { exactTime, value } from "./format.mjs";
import { html, useState } from "./html.mjs";
import { field, link, stat, tag } from "./ui.mjs";

const temp = n => value(n, " °C");
const pct = n => value(n, "%");
const sub = s => s ? html`<small class="wf-sub">${s}</small>` : null;
const available = h => !!h && Object.keys(h).length > 0;
const platform = r => r.inventory.model || r.inventory.arch;
const live = r => r.liveness === "live";
const status = r => tag(live(r) ? "Live" : r.liveness === "dead" ? "Offline" : r.liveness, live(r) ? "ok" : "unknown");

function limits(h) {
  const bits = h.throttle_bits;
  if (bits != null) {
    const active = [[1, "Low voltage"], [2, "Clock capped"], [4, "Throttled"], [8, "Soft limit"]]
      .filter(([flag]) => bits & Number(flag)).map(([, text]) => text);
    return active.length ? active.join(" · ") : "No active flags";
  }
  return h.throttle_count == null ? "—" : value(h.throttle_count) + " since boot";
}

const readings = [
  ["cpu_temp_c", "CPU temperature", " °C"], ["cpu_mhz", "CPU clock", " MHz"],
  ["gpu_temp_c", "GPU temperature", " °C"], ["gpu_mhz", "GPU clock", " MHz"],
  ["gpu_pct", "GPU load", "%"], ["power_w", "Board power", " W"], ["fan_rpm", "Fastest fan", " RPM"],
];

function readingsGrid(h) {
  return html`<div class="kv hw-grid">
    ${readings.map(([k, title, unit]) => h[k] != null ? field(title, value(h[k], unit)) : null)}
    ${h.power_mode ? field("Power mode", h.power_mode) : null}
    ${h.cooling_requests != null ? field("Cooling requests", h.cooling_requests) : null}
    ${h.throttle_count != null || h.throttle_bits != null ?
      field(h.throttle_bits != null ? "Power / thermal flags" : "Throttle events", limits(h)) : null}
  </div>`;
}

function sensors(h) {
  const groups = [
    ["Temperature zones", h.temperatures, "temp_c", " °C"],
    ["Power rails", h.rails, "watts", " W"],
    ["Fans", h.fans, "rpm", " RPM"],
  ];
  return html`<div class="hw-sensors">${groups.map(([label, rows, key, unit]) => rows?.length ?
    html`<div><h4>${label}</h4>
      <dl>${rows.map(r => html`<div><dt>${r.name}</dt><dd>${value(r[key], unit)}</dd></div>`)}</dl>
    </div>` : null)}</div>`;
}

// Incident evidence comes exclusively from that transition, never a later heartbeat.
export function HardwareEvidence({ data }) {
  if (!available(data)) return null;
  return html`<div class="hw-evidence">${readingsGrid(data)}${sensors(data)}</div>`;
}

function thermal(r) {
  const t = r.hottest_c;
  if (t == null) return "—";
  return html`<b class="mono">${temp(t)}</b><svg class="hw-gauge" aria-hidden="true" viewBox="0 0 120 5" preserveAspectRatio="none">
    <rect width="120" height="5" fill="var(--rule)"></rect>
    <rect width=${Math.max(0, Math.min(120, t))} height="5" fill="var(--warn)"></rect>
  </svg>`;
}

const columns = [
  ["Node / site", 22, r => [link("hardware", r.node), sub(r.site || "Unassigned")]],
  ["Platform", 18, r => [platform(r) || "—", sub(r.inventory.model ? r.inventory.arch : null)]],
  ["Hottest", 12, thermal],
  ["CPU", 12, r => [pct(r.cpu_pct), sub(r.sensors.cpu_mhz != null && value(r.sensors.cpu_mhz, " MHz"))]],
  ["GPU", 12, r => [pct(r.sensors.gpu_pct), sub(r.sensors.gpu_temp_c != null && temp(r.sensors.gpu_temp_c))]],
  ["Power", 11, r => [value(r.sensors.power_w, " W"), sub(r.sensors.power_mode)]],
  ["Status", 13, r => [status(r), sub(exactTime(r.ts))]],
];

function fleetTable(rows) {
  return html`<table class="wf-table" id="hardware-table">
    <colgroup>${columns.map(([, width]) => html`<col style=${{width: width + "%"}} />`)}</colgroup>
    <thead><tr>${columns.map(([label]) => html`<th scope="col">${label}</th>`)}</tr></thead>
    <tbody>${rows.map(r => html`<tr key=${r.node}>${columns.map(([label, , read], index) =>
      html`<td data-label=${label}>${!live(r) && index >= 2 && index <= 5 ? "—" : read(r)}</td>`)}</tr>`)}</tbody>
  </table>`;
}

function hardwareFleet(nodes, search, setSearch) {
  const needle = search.trim().toLowerCase();
  const matches = needle ? nodes.filter(r =>
    [r.node, r.site, platform(r)].some(s => s?.toLowerCase().includes(needle))) : nodes;
  const current = matches.filter(live);
  const hottest = current.find(r => r.hottest_c != null);
  const highest = (label, read) => {
    const node = current.reduce((best, row) =>
      Number.isFinite(read(row)) && (!best || read(row) > read(best)) ? row : best, null);
    return stat(label, node ? pct(read(node)) : "—", node?.node || "No readings");
  };
  return html`<div class="stats">
      ${stat("Reporting", current.length + " / " + matches.length, "Nodes with fresh heartbeats")}
      ${stat("Hottest sensor", temp(hottest?.hottest_c), hottest?.node || "No temperatures reported")}
      ${highest("Highest CPU load", r => r.cpu_pct)}
      ${current.some(r => r.sensors.gpu_pct != null) ? highest("Highest GPU load", r => r.sensors.gpu_pct) :
        highest("Most memory used", r => r.mem_used_pct)}
    </div>
    <div class="frame">
      <div class="wf-heading"><h3>Nodes by temperature <span class="muted">(${matches.length})</span></h3>
        <input type="search" id="hardware-filter" aria-label="Find node, store or platform" placeholder="Node, store or platform"
          value=${search} onInput=${e => setSearch(e.currentTarget.value)} />
      </div>
      <p class="wf-note">Select a node for its sensors and clocks. Hottest shows the highest reported temperature, including board sensors. A dash means no reading.</p>
      ${matches.length ? fleetTable(matches) : html`<div class="empty">${nodes.length ?
        "No matches. Try a different node, store or platform." : "Waiting for the first node report."}</div>`}
    </div>`;
}

function hardwareDetail(r) {
  const h = r.sensors, inv = r.inventory;
  return html`<div class="stack">
    <div class="frame">
      <div class="wf-heading"><h3>${r.node} ${status(r)}</h3>
        <div class="flex">${link("node", r.node, "Incidents")}${link("trend", r.node, "Trends")}${link("wifi", r.node, "Wi-Fi")}</div>
      </div>
      <p class="wf-note">${r.site || "Unassigned"} · ${r.ts ? "Reported " + exactTime(r.ts) : "No heartbeat"}</p>
      ${!live(r) && r.ts ? html`<div class="notice">These are the last known readings. Current hardware conditions are unknown.</div>` : null}
      <div class="kv hw-grid">
        ${field("Hottest sensor", temp(r.hottest_c))}${field("CPU load", pct(r.cpu_pct))}
        ${field("Memory used", pct(r.mem_used_pct))}
      </div>
      ${available(h) ? html`<${HardwareEvidence} data=${h} />
        <p class="wf-note">Reports show up to three temperature zones and three power rails. CPU clock shows the highest sampled frequency. Board power uses a measured input rail.
          ${h.cooling_requests != null ? "Cooling requests count CPU and GPU limiters the kernel has asked to engage." : null}</p>`
        : html`<div class="empty">No detailed sensors in this report. Sensor support depends on the device, driver and agent version.</div>`}
    </div>
    <div class="frame"><h3>Device inventory</h3>
      <dl class="hw-inventory">
        ${[["Model", inv.model], ["Architecture", inv.arch], ["CPU cores", inv.cpu_count],
          ["Installed memory", inv.mem_total_mb && inv.mem_total_mb + " MiB"], ["OS", inv.os], ["Kernel", inv.kernel], ["L4T", inv.l4t]]
          .map(([k, v]) => v ? html`<div><dt>${k}</dt><dd>${v}</dd></div>` : null)}
      </dl>${!available(inv) ? html`<p class="muted">No inventory reported.</p>` : null}
    </div>
  </div>`;
}

export function HardwareSection({ on, fleet, target, data, onNode }) {
  const [search, setSearch] = useState("");
  if (!on) return html`<section id="v-hardware"></section>`;
  const names = fleet.map(n => n.node).sort((a, b) => a.localeCompare(b));
  if (target && !names.includes(target)) names.unshift(target);
  const selected = data?.nodes?.find(r => r.node === target);
  return html`<section id="v-hardware" class="on">
    <div class="title-row"><h2>Hardware</h2><select id="hardware-node" aria-label="Hardware node"
      value=${target} onChange=${e => onNode(e.currentTarget.value)}>
      <option value="">All nodes</option>${names.map(n => html`<option value=${n}>${n}</option>`)}
    </select></div>
    ${!data?.nodes ? html`<div role="status" class="muted">${data?.error || "Loading hardware…"}</div>`
      : !target ? hardwareFleet(data.nodes, search, setSearch)
      : selected ? hardwareDetail(selected)
      : html`<div class="empty">No report for this node at the selected time. <a href="#hardware">View all nodes</a></div>`}
  </section>`;
}
