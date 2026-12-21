// @ts-check
// One incident: the timing arithmetic, the saved-measurement plot and the detail body.
// incidentView() is a pure function of its arguments so it can be rendered under Node in tests.
import { pingSettings, pingSummary } from "./fleet.mjs";
import { snapshots } from "./diagnostics.mjs";
import { clock, elapsed, exactTime, num, value } from "./format.mjs";
import { html } from "./html.mjs";
import { field, link, tag } from "./ui.mjs";

/** State label for a table row or the detail header, plus "ack" when acknowledged. */
export function stateTag(i) {
  const label = i.state === "unknown" ? i.unknown_reason : i.state === "closed" ? "resolved" : "ongoing";
  return [tag(label, i.state === "unknown" ? "unknown" : i.state === "closed" ? "ok" : "err"),
    i.acknowledged ? [" ", tag("ack", "ack")] : null];
}

/** Confirmed alarm episodes of one incident and the time spent in them. */
export function alarmPeriods(i, now) {
  // A uid can cover several confirmed episodes. Never add time between close and reopen.
  const ranges = [];
  let start = null, complete = i.transitions[0]?.transition === "open", reopens = 0;
  for (const t of i.transitions) {
    if (t.transition === "open" || t.transition === "reopen") {
      if (start != null) complete = false;
      start = t.ts;
      if (t.transition === "reopen") reopens++;
    } else if (["close", "stale", "expired"].includes(t.transition)) {
      if (start != null && t.ts >= start) ranges.push([start, t.ts]);
      else complete = false;
      start = null;
    }
  }
  if (start != null) {
    if (i.state === "ongoing" && now >= start) ranges.push([start, now]);
    else complete = false;
  }
  const active = complete ? ranges.reduce((sum, [a, b]) => sum + (b - a), 0) : null;
  const span = (i.ended_ts ?? (i.state === "ongoing" ? now : NaN)) - i.opened_ts;
  return {ranges, active, span, reopens};
}

/** Saved measurements in time order, including the values recorded on transitions. */
export function readings(i) {
  // Persistent and expired checks carry the running extreme, not a fresh measurement.
  const points = new Map();
  for (const p of i.samples) {
    if (Number.isFinite(p.value)) points.set(p.ts, p);
  }
  for (const t of i.transitions) {
    if (["open", "reopen", "close", "update"].includes(t.transition) && Number.isFinite(t.value)) {
      points.set(t.ts, {...t, phase: t.transition === "close" ? "post" : "during"});
    }
  }
  return [...points.values()].sort((a, b) => a.ts - b.ts);
}

/** The saved-measurement plot with alarm periods shaded, its legend and a caption. */
export function plot(i, points, periods) {
  // Typical range: the node's learned baseline plus or minus its robust spread (MAD), as the
  // detector saw it when the incident opened.
  const band = Number.isFinite(i.baseline) && Number.isFinite(i.baseline_mad) && i.baseline_mad > 0 ?
    [i.baseline - i.baseline_mad, i.baseline + i.baseline_mad] : null;
  const values = [i.threshold, i.baseline, ...(band || []), ...points.map(p => p.value)].filter(Number.isFinite);
  const pct = i.unit === "%" && values.every(v => v >= 0 && v <= 100);
  const lo = pct || !values.length ? 0 : Math.min(...values);
  let hi = Math.max(...values, lo);
  if (pct) hi = Math.max(5, Math.ceil(hi / 5) * 5);
  if (hi === lo) hi++;
  const times = [...points, ...i.transitions].map(p => p.ts);
  const t0 = Math.min(...times, i.opened_ts);
  const t1 = Math.max(...times, periods.ranges.at(-1)?.[1] ?? t0);
  const x = t => (t0 === t1 ? 50 : 100 * (t - t0) / (t1 - t0)) + "%";
  const y = v => 136 - (v - lo) / (hi - lo) * 124;
  const stamp = t => new Date(t * 1000).toLocaleTimeString(undefined,
    {hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23"});
  const ticks = t0 === t1 ? [.5] : t1 - t0 > 86400 ? [0, .5, 1] : [0, .25, .5, .75, 1];
  const colours = {pre: "#56524a", during: "#e8461e", post: "#2f7d57"};
  const guide = (v, colour, dash, kind) => Number.isFinite(v) ?
    html`<line class=${kind} x1="0" x2="100%" y1=${y(v)} y2=${y(v)} stroke=${colour} stroke-dasharray=${dash} />` : null;
  const dayChange = new Date(t0 * 1000).toDateString() !== new Date(t1 * 1000).toDateString();
  return html`<div class="plot">
    <svg id="win" role="img" aria-label="Retained measurements at local times with shaded alarm periods">
      ${band ? html`<rect class="band" x="0" width="100%" y=${y(Math.min(hi, band[1]))} height=${Math.max(1, y(Math.max(lo, band[0])) - y(Math.min(hi, band[1])))} fill="#2f7d57" fill-opacity=".14"><title>Typical range for this node · ${value(band[0], i.unit)} – ${value(band[1], i.unit)}</title></rect>` : null}
      ${periods.ranges.map(([a, b]) => html`<rect class="alarm" x=${x(a)} y="7" width=${(t0 === t1 ? 0 : 100 * (b - a) / (t1 - t0)) + "%"} height="134" fill="#e8461e" fill-opacity=".1"><title>Alarm open · ${exactTime(a)} – ${exactTime(b)} · ${elapsed(b - a)}</title></rect>`)}
      ${[hi, (hi + lo) / 2, lo].map(v => html`<line class="gridline" x2="100%" y1=${y(v)} y2=${y(v)} stroke="#d6d0c2" /><text x="-8" y=${y(v) + 4} text-anchor="end">${num(v)}</text>`)}
      ${ticks.map(f => {
        const ts = t0 + (t1 - t0) * f;
        const label = t1 - t0 > 86400 ? clock(ts) : stamp(ts);
        const minor = f === .25 || f === .75 || (f === .5 && t1 - t0 > 86400);
        return html`<text class=${minor ? "minor" : ""} x=${x(ts)} y="162" text-anchor=${f === 0 ? "start" : f === 1 ? "end" : "middle"}>${label}</text>`;
      })}
      ${guide(i.baseline, "#56524a", "2 4", "baseline")}${guide(i.threshold, "#c08a00", "5 4", "trigger")}
      ${points.map(p => html`<circle class=${p.phase || "pre"} cx=${x(p.ts)} cy=${y(p.value)} r=${p.transition ? 4.7 : 3.4} fill=${colours[p.phase] || "#56524a"}><title>${exactTime(p.ts)} · ${value(p.value, i.unit)} · ${p.transition || p.phase}</title></circle>`)}
    </svg></div>
    <div class="legend">
      <span><i class="sw-pre"></i>Before</span><span><i class="sw-during"></i>During</span>
      <span><i class="sw-post"></i>Recovery</span><span><i class="sw-alarm"></i>Alarm open</span>
      ${i.threshold != null ? html`<span><i class="sw-trigger"></i>Trigger</span>` : null}
      ${i.baseline != null ? html`<span><i class="sw-baseline"></i>Baseline</span>` : null}
      ${band ? html`<span><i class="sw-band"></i>Typical range ${value(band[0], i.unit)} – ${value(band[1], i.unit)}</span>` : null}</div>
    <p class="muted">${dayChange ? exactTime(t0) + " – " + exactTime(t1) + " · " : ""}${points.length ?
      "Dots show saved readings only. Gaps have no saved readings." : "No readings were retained for this incident."}</p>`;
}

/**
 * Where along the route a loss incident sat when it first opened: this node, its gateway, the
 * first router past it (when the opt-in "hop" target is measured) and the target. Built only
 * from the same-burst context saved with the incident, so it shows what was measured, not a guess.
 */
export function routeTrace(i) {
  if (!i.signal.startsWith("ping.loss")) return null;
  const ctx = signal => i.context.find(c => c.signal === signal && c.value != null);
  const gateway = ctx("ping.gateway_loss");
  if (!gateway) return null;
  const hop = ctx("ping.hop_loss");
  const opened = i.transitions.find(t => t.transition === "open" && Number.isFinite(t.value));
  const peer = i.entity === gateway.entity ? ctx("ping.loss") : null;
  const target = peer ? peer.value : opened?.value;
  const filtered = i.path_issue === "filtered" || i.path_issue === "external";
  const tone = v => v == null ? "unknown" : v === 0 ? "ok" : "bad";
  const stops = [
    {name: i.node, sub: "this node", v: 0, self: true},
    {name: "gateway", sub: gateway.entity, v: gateway.value, filtered},
    {name: "ISP edge", sub: hop ? hop.entity : "not measured", v: hop ? hop.value : null},
    {name: peer?.entity || (i.entity === gateway.entity ? "external" : i.entity),
      sub: i.entity === gateway.entity && !peer ? "not measured" : "target",
      v: i.entity === gateway.entity && !peer ? null : target},
  ];
  return html`<div class="route" role="img" aria-label=${"Loss at first opening: " + stops.slice(1).map(s => s.name + " " + (s.v == null ? "not measured" : value(s.v, "%"))).join(", ")}>
    <h4>Ping responses at first opening</h4>
    <ol>${stops.map((s, j) => [
      j ? html`<li class=${"link " + (s.filtered ? "unknown" : tone(s.v))} aria-hidden="true"><span>${s.filtered ? "No echo" : s.v == null ? "—" : value(s.v, "%") + " loss"}</span></li>` : null,
      html`<li class=${"stop " + (s.self ? "ok" : s.filtered ? "unknown" : tone(s.v))}><span class="ring"><i></i></span><b>${s.name}</b><small>${s.sub}</small></li>`])}</ol>
    ${hop ? null : html`<p class="muted">Add <code>hop</code> to SMOKEMON_TARGETS on the node to also measure the first router past the gateway.</p>`}
  </div>`;
}

/** The body of the incident dialog. `h` is the node's latest heartbeat, if known. */
export function incidentView(i, now, h) {
  const last = i.transitions.at(-1);
  const periods = alarmPeriods(i, now);
  const points = readings(i), latest = points.at(-1);
  const isPing = i.signal.startsWith("ping.");
  const settings = isPing ? pingSettings(i) : "";
  const summary = isPing && h ? pingSummary(h) : null;
  const recorded = i.transitions.filter(t => ["open", "reopen"].includes(t.transition)).at(-1);
  const settingsText = settings || "Ping settings were not recorded for this opening.";
  const changes = i.transitions.slice().reverse().map(t => {
    const v = ["open", "reopen", "close", "update"].includes(t.transition) ? t.value : null;
    const path = isPing ? pingSettings(t) : "";
    return html`<p><time>${exactTime(t.ts)}</time><b>${t.transition}</b>${v != null ? " · " + value(v, i.unit) : ""} ${t.detail ? html`<span class="muted">${t.detail}</span>` : null}${path ? html`<br /><span class="muted">${path}</span>` : null}</p>`;
  });
  const explain = i.signal === "ping.late" ? "Late replies arrived after the late threshold but before timeout." :
    i.signal.startsWith("ping.loss") ? "Loss is the share of probes without a reply by the timeout in one burst." : "";
  return html`<div class="flex">${stateTag(i)} ${tag(i.severity)} ${i.site} ${link("node", i.node)} ${link("trend", i.node, "Trends")}
      ${isPing || i.signal.startsWith("wifi.") ? link("wifi", i.node, "Wi-Fi") : null}
      ${link("hardware", i.node, "Hardware")}</div>
    <h3>${i.signal} ${i.entity}</h3>
    <div class="mono muted">${link("incident", i.uid)} · Checked ${exactTime(now)}</div>
    <div class="kv">
      <div class="reading"><span>Last recorded</span>${value(latest?.value, i.unit)}<small>${exactTime(latest?.ts)}</small></div>
      <div><span>Worst overall</span>${value(i.worst_value, i.unit)}</div>
      <div><span>Trigger</span>${value(i.threshold, i.unit)}</div>
      <div><span>Baseline</span>${value(i.baseline, i.unit)}</div>
      ${field("Time open", elapsed(periods.active))}${field("Full span", elapsed(periods.span))}
      ${field("Reopens", periods.reopens)}${field("First opened", exactTime(i.opened_ts))}
      ${field("Last change", exactTime(last.ts))}
    </div>
    ${periods.reopens ? html`<p class="muted">Time open excludes closed intervals. The full span includes them.</p>` : null}
    ${isPing ? html`<p>${explain} <span class="muted">At last opening · ${settingsText}</span></p>` : null}
    ${i.signal === "wifi.unstable" ? html`<p>Five-minute observation window · 0 = stable · 1 = unstable</p>` : null}
    <div class="verdict"><h4>Check first</h4><p><b>${i.finding}</b> · ${i.step}</p></div>
    ${i.detail ? html`<p class="muted">Last opening · ${exactTime(recorded?.ts)} · ${i.detail}</p>` : null}
    ${routeTrace(i)}
    ${snapshots(i.diagnostics)}
    ${i.context.length ? [html`<h2>${isPing ? "Same burst at first opening" : "Other checks at first opening"}</h2>`, ...i.context.map(s => {
      if (s.signal.startsWith("wifi.")) {
        const label = new Map([["wifi.swings", "Signal swings"], ["wifi.disconnects", "Disconnects"],
          ["wifi.retries", "Retries"], ["wifi.failures", "Failed transmissions"]]).get(s.signal) || s.signal;
        const unit = ["wifi.retries", "wifi.failures"].includes(s.signal) ? " per 100 TX packets" : s.signal === "wifi.rssi" ? " dBm" : "";
        return html`<div class="mono">${exactTime(s.ts)} · ${label} · ${value(s.value, unit)}</div>`;
      }
      const target = s.signal === "ping.gateway_loss" || s.signal === "ping.gateway_late" ? "gateway" :
        s.signal === "ping.hop_loss" || s.signal === "ping.hop_late" ? "ISP edge" :
        s.entity === i.entity ? "same target" : "other target";
      const kind = ["ping.late", "ping.gateway_late", "ping.hop_late"].includes(s.signal) ? "late" : "loss";
      return html`<div class="mono">${exactTime(s.ts)} · ${s.entity} · ${target} · ${value(s.value, "%")} ${kind}</div>`;
    })] : null}
    <h2>Saved measurements${i.unit ? " (" + i.unit + ")" : ""}</h2>
    ${plot(i, points, periods)}
    <h2>Alarm history · local time</h2><div class="changes" tabindex="0">${changes}</div>
    ${summary ? [html`<h2>Node summary · ${exactTime(h.ts)}</h2>`, summary,
      html`<p class="muted">The latest heartbeat summarizes ping checks across the reporting interval.</p>`] : null}`;
}
