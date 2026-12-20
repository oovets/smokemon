// @ts-check
// Show only the bounded observations saved by the node at this transition.
import { elapsed, exactTime, num, value } from "./format.mjs";
import { HardwareEvidence } from "./hardware.mjs";
import { html } from "./html.mjs";
import { field, tag } from "./ui.mjs";

function rate(bits) {
  if (bits >= 1e9) return value(bits / 1e9, " Gb/s");
  if (bits >= 1e6) return value(bits / 1e6, " Mb/s");
  if (bits >= 1e3) return value(bits / 1e3, " kb/s");
  return value(bits, " b/s");
}

function network(n) {
  const w = n.wifi;
  const counters = [
    ["TCP retransmits", n.retrans_delta], ["TCP resets", n.resets_delta], ["UDP errors", n.udp_errors_delta],
    ["Received", n.rx_bps, rate], ["Sent", n.tx_bps, rate],
  ];
  return html`<div class="snapshot-part">
    <h4>Network ${n.iface ? " · " + n.iface : ""}</h4>
    <div class="kv">
      ${counters.map(([name, v, fmt]) => v != null ? field(name, fmt ? fmt(v) : num(v)) : null)}
      ${n.conntrack_used != null ? field("Connections", num(n.conntrack_used) +
        (n.conntrack_max ? " / " + num(n.conntrack_max) : "")) : null}
    </div>
    ${n.interval_s ? html`<p class="muted">Previous ${elapsed(n.interval_s)} · TCP and UDP counters cover the whole node. Traffic rates use the selected interface.</p>` : null}
    ${w ? html`<h4>Wi-Fi · ${w.state}${w.window_s ? " · last " + elapsed(w.window_s) : ""}</h4>
      <div class="kv">${[
        ["Signal", "rssi", " dBm"], ["Weakest signal", "rssi_min", " dBm"], ["Retries / 100 TX", "retries_per_100", ""],
        ["Failed TX", "failed", ""], ["Roams", "roams", ""], ["Disconnects", "disconnects", ""],
        ["Reconnects", "reconnects", ""], ["Link rate", "tx_mbps", " Mb/s"], ["Frequency", "freq_mhz", " MHz"],
      ].map(([label, key, unit]) => w[key] != null ? field(label, value(w[key], unit)) : null)}</div>` : null}
  </div>`;
}

function processes(p) {
  const cpu = p.rank_by === "cpu";
  const sampled = p.rows.some(r => r.cpu_pct != null);
  return html`<div class="snapshot-part">
    <h4>Top processes by ${cpu ? "CPU" : "resident memory"}</h4>
    <table class="processes">
      <thead><tr><th>Process</th><th>PID</th><th>CPU</th><th>RAM (MiB)</th></tr></thead>
      <tbody>${p.rows.map(r => html`<tr>
        <td>${r.name}</td><td>${r.pid}</td><td>${value(r.cpu_pct, "%")}</td><td>${num(r.rss_mb)}</td>
      </tr>`)}</tbody>
    </table>
    <p class="muted">${sampled ?
      "CPU averaged over " + elapsed(p.interval_s) + ". One fully used core equals 100%." :
      "No earlier sample for CPU usage. Ranked by memory."}
      ${p.truncated ? " The scan reached its limit. Results are partial." : ""}</p>
  </div>`;
}

export function snapshots(items) {
  if (!items?.length) return null;
  const opening = items.find(s => s.transition !== "close") || items[0];
  return html`<div class="snapshots">
    <h2>Incident diagnostics</h2>
    ${items.map(s => html`<details key=${s.ts + s.transition} open=${s === opening}>
      <summary>${tag(s.transition === "close" ? "Recovery" : s.transition === "reopen" ? "Reopened" : "Opened",
        s.transition === "close" ? "ok" : "")}
        <time>${exactTime(s.ts)}</time>
        <span class="muted">${[s.network && "Network", s.processes && "Processes", s.hardware && "Hardware"].filter(Boolean).join(" · ")}</span></summary>
      ${s.network ? network(s.network) : null}
      ${s.processes ? processes(s.processes) : null}
      ${s.hardware ? html`<div class="snapshot-part"><h4>Hardware</h4><${HardwareEvidence} data=${s.hardware} /></div>` : null}
    </details>`)}
  </div>`;
}
