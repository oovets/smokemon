// @ts-check
// Trends tab: heartbeat summaries for one node, bucketed, plus its most frequent incidents.
import { pingSummary } from "./fleet.mjs";
import { clock, dur, exactTime, value } from "./format.mjs";
import { html } from "./html.mjs";
import { link, tag } from "./ui.mjs";

function TrendsBody({ data, target, fleet }) {
  if (!target) return "Select a reporting node to see trends.";
  if (!data) return null;
  const buckets = Array.from({length: data.bucket_count}, () => ({}));
  for (const p of data.points) buckets[p.bucket] = p;
  const chart = (name, title, unit) => {
    const nums = buckets.map(p => p[name]).filter(v => v != null);
    if (!nums.length) return null;
    const peak = Math.max(...nums);
    const scale = unit === "%" ? 100 : Math.max(peak, .01);
    return html`<div class="trend-row"><span>${title}</span><div class="bars">${buckets.map((p, j) => {
      const v = p[name], when = clock(data.since + j * data.bucket_s);
      const title = when + " · " + value(v, unit);
      return v == null ? html`<i class="gap" title=${title}></i>` :
        html`<i style=${"height:" + (v === 0 ? 0 : Math.min(100, Math.max(3, 100 * v / scale))) + "%"} title=${title}></i>`;
    })}</div><span class="mono">${value(peak, unit)}</span></div>`;
  };
  const h = fleet.find(n => n.node === target)?.heartbeat;
  const summary = h ? pingSummary(h) : null;
  return html`<div class="frame"><div class="title-row"><b>${clock(data.since)} → ${clock(data.until)}</b><h4>Peak bucket</h4></div>
    <p class="muted">Each column covers ${dur(data.bucket_s)} of heartbeat summaries. Stripes indicate missing values. Hover for time and value.</p>
    ${summary ? [html`<b>Latest heartbeat · ${exactTime(h.ts)}</b>`, summary,
      html`<p class="muted">Earlier summaries may include gateway checks. New nodes report the gateway separately.</p>`] : null}
    ${chart("heartbeats", "Heartbeats", "")}${chart("loss", "Avg loss", "%")}${chart("late", "Avg late", "%")}${chart("rtt", "Avg RTT", " ms")}
    ${chart("cpu", "Avg CPU", "%")}${chart("temp", "Max temp", " °C")}${chart("disk", "Max disk", "%")}
    ${chart("mem", "Max memory", "%")}${chart("db", "Max DB", " MB")}${chart("drops", "Dropped signals", "")}
    ${!data.points.length ? html`<div class="empty">No heartbeats in this window.</div>` : null}</div>
    <h3 class="panel-title">Most frequent incidents · ${link("history", target, "History")}</h3>
    <div class="frame">${data.recurring.length ?
      data.recurring.map(r => html`<p>${tag(r.count + "×")} ${r.signal} ${r.entity} · latest ${clock(r.last)}</p>`) :
      "No openings in this window."}</div>`;
}

export function TrendsSection({ on, fleet, target, hours, data, onNode, onHours }) {
  return html`<section id="v-trends" class=${on ? "on" : ""}>
    <div class="title-row"><h2>Heartbeat trends</h2><div class="flex">
      <select id="trend-node" aria-label="Node" value=${target} onChange=${e => onNode(e.currentTarget.value)}>
        ${fleet.map(n => html`<option value=${n.node}>${n.node}</option>`)}</select>
      <select id="trend-hours" aria-label="Trend window" value=${hours} onChange=${e => onHours(e.currentTarget.value)}>
        <option value="24">Last 24 hours</option><option value="168">Last 7 days</option><option value="720">Last 30 days</option></select>
    </div></div>
    <div id="trend-body">${on ? html`<${TrendsBody} data=${data} target=${target} fleet=${fleet} />` : null}</div>
  </section>`;
}
