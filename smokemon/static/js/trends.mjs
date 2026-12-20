// @ts-check
// Trends tab: heartbeat summaries for one node, bucketed, plus its most frequent incidents.
import { pingSummary } from "./fleet.mjs";
import { clock, dur, exactTime, value } from "./format.mjs";
import { html, useRef, useState } from "./html.mjs";
import { link, tag } from "./ui.mjs";

// A 365-day window can start and end on the same calendar date.
const longDate = new Intl.DateTimeFormat(undefined, {day: "numeric", month: "short", year: "numeric"});
const calendar = ts => longDate.format(ts * 1000);

function TrendsBody({ data, target, fleet }) {
  const [selected, setSelected] = useState(null);
  const labels = useRef({data: null, ticks: []});
  if (!target) return "Select a reporting node to see trends.";
  if (!data) return null;
  const buckets = Array.from({length: data.bucket_count}, () => ({}));
  for (const p of data.points) buckets[p.bucket] = p;
  const focus = selected == null ? null : Math.min(selected, buckets.length - 1);
  const date = data.bucket_s >= 86400 ? calendar : clock;
  if (labels.current.data !== data) {
    const start = data.bucket_start ?? data.since;
    labels.current = {data, ticks: buckets.map((_, j) => date(Math.max(data.since, start + j * data.bucket_s)))};
  }
  const stamp = j => labels.current.ticks[j];
  const inspect = e => {
    const rect = e.currentTarget.getBoundingClientRect();
    setSelected(Math.max(0, Math.min(buckets.length - 1, Math.floor(buckets.length * (e.clientX - rect.left) / rect.width))));
  };
  const chart = (name, title, unit = "") => {
    const nums = buckets.map(p => p[name]).filter(v => v != null);
    if (!nums.length) return null;
    const low = name === "rssi";
    const scale = unit === "%" ? 100 : Math.max(...nums, .01);
    const extreme = low ? Math.min(...nums) : Math.max(...nums);
    const readout = focus == null ? extreme : buckets[focus][name];
    return html`<div class="trend-row"><span>${title}</span>
      <div class="bars" onClick=${inspect} onPointerMove=${e => e.pointerType === "mouse" && inspect(e)}>
        ${buckets.map((p, j) => {
          const v = p[name], when = stamp(j);
          const hint = when + " · " + value(v, unit);
          const height = low ? (-v / 110) * 100 : (v / scale) * 100;
          const active = j === focus ? " inspect" : "";
          return v == null ? html`<i class=${"gap" + active} title=${hint}></i>` :
            html`<i class=${"bar" + active} style=${"height:" + (v === 0 ? 1 : Math.min(100, Math.max(3, height))) + "%"} title=${hint}></i>`;
        })}
      </div><span class="mono">${value(readout, unit)}</span></div>`;
  };
  const group = (title, charts) => {
    const rows = charts.filter(Boolean);
    return rows.length ? html`<div class="trend-group"><h4>${title}</h4>${rows}</div>` : null;
  };
  const h = fleet.find(n => n.node === target)?.heartbeat;
  const summary = h ? pingSummary(h) : null;
  const reports = data.points.reduce((n, p) => n + p.heartbeats, 0);
  const days = data.incident_retention_days;
  const span = data.bucket_s >= 86400 ? (data.bucket_s / 86400 === 1 ? "1 day" : data.bucket_s / 86400 + " days") : dur(data.bucket_s);
  return html`<div class="frame"><div class="title-row"><b>${date(data.since)} → ${date(data.until)}</b>${link("hardware", target, "Hardware")}</div>
    ${reports ? html`<p>${reports.toLocaleString()} ${reports === 1 ? "report" : "reports"} · First ${date(data.points[0].first_ts)} · Last ${date(data.points[data.points.length - 1].last_ts)}</p>` : null}
    <p class="muted">Stored resolution · 5 minutes for 7 days, hourly to 90 days, daily to 1 year.
      Each chart column covers ${span}. Stripes show missing measurements.</p>
    ${summary ? [html`<b>Latest heartbeat · ${exactTime(h.ts)}</b>`, summary,
      html`<p class="muted">Earlier summaries may include gateway checks. New nodes report the gateway separately.</p>`] : null}
    ${data.points.length ? html`<div class="trend-inspector">
      <b>${focus == null ? "Peak values" : stamp(focus)}</b>
      <input type="range" min="0" max=${buckets.length - 1} value=${focus ?? buckets.length - 1}
        aria-label="Inspect time interval" aria-valuetext=${stamp(focus ?? buckets.length - 1)}
        onInput=${e => setSelected(e.currentTarget.valueAsNumber)} />
      <button type="button" onClick=${() => setSelected(null)} disabled=${focus == null}>Show peaks</button>
    </div>` : null}
    ${group("Network", [chart("loss", "Avg loss", "%"), chart("gateway_loss", "Gateway loss", "%"),
        chart("late", "Avg late", "%"), chart("rtt", "Avg RTT", " ms")])}
    ${group("Wi-Fi · taller signal bars indicate weaker reception", [
        chart("rssi", "Weakest signal", " dBm"), chart("roams", "Roams"), chart("disconnects", "Disconnects")])}
    ${group("System", [chart("cpu", "Avg CPU", "%"), chart("max_cpu", "Max CPU", "%"),
        chart("mem", "Max memory", "%"), chart("disk", "Max disk", "%")])}
    ${group("Hardware", [chart("temp", "Max temp", " °C"), chart("avg_temp", "Avg temp", " °C"),
        chart("cpu_temp", "Max CPU temp", " °C"), chart("gpu_temp", "Max GPU temp", " °C"),
        chart("gpu", "Avg GPU", "%"), chart("power", "Avg input", " W"), chart("fan", "Avg fan", " RPM"),
        chart("cpu_mhz", "Avg CPU clock", " MHz"), chart("gpu_mhz", "Avg GPU clock", " MHz")])}
    ${group("Monitoring", [chart("heartbeats", "Heartbeats"), chart("db", "Max DB", " MB"), chart("drops", "Dropped signals")])}
    ${!data.points.length ? html`<div class="empty">No heartbeats in this window.</div>` : null}</div>
    <h3 class="panel-title">Most frequent incidents · ${link("history", target, "History")}</h3>
    <div class="frame">
      ${days > 0 && data.until - data.since > days * 86400 ?
        html`<p class="muted">The hub keeps incident details for ${days} days. Counts include only retained incidents.</p>` : null}
      ${data.recurring.length ?
        data.recurring.map(r => html`<p>${tag(r.count + "×")} ${r.signal} ${r.entity} · latest ${date(r.last)}</p>`) :
        "No recorded openings in this window."}</div>`;
}

export function TrendsSection({ on, fleet, target, hours, data, onNode, onHours }) {
  return html`<section id="v-trends" class=${on ? "on" : ""}>
    <div class="title-row"><h2>Heartbeat trends</h2><div class="flex">
      <select id="trend-node" aria-label="Node" value=${target} onChange=${e => onNode(e.currentTarget.value)}>
        ${fleet.map(n => html`<option value=${n.node}>${n.node}</option>`)}</select>
      <select id="trend-hours" aria-label="Trend window" value=${hours} onChange=${e => onHours(e.currentTarget.value)}>
        <option value="24">Last 24 hours</option><option value="168">Last 7 days</option><option value="720">Last 30 days</option>
        <option value="2160">Last 90 days</option><option value="8760">Last year</option></select>
    </div></div>
    <div id="trend-body">${on ? html`<${TrendsBody} key=${target + hours} data=${data} target=${target} fleet=${fleet} />` : null}</div>
  </section>`;
}
