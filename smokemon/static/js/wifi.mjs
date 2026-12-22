// @ts-check
// Wireless fleet, link measurements and access point changes. A standby radio
// can report signal strength even when all pings go over another interface.
import { clock, dur, elapsed, exactTime, num, value } from "./format.mjs";
import { html, useRef, useState } from "./html.mjs";
import { field, link, stat, tag } from "./ui.mjs";

const siteOf = r => r.site || r.node;
const count = (n, noun) => n + " " + noun + (n === 1 ? "" : "s");
const sub = text => text ? html`<small class="wf-sub">${text}</small>` : null;
const empty = text => html`<div class="empty">${text}</div>`;
const title = text => text ? text[0].toUpperCase() + text.slice(1) : "Unknown";

function bandDecision(a) {
  if (a.state === "fallback") return "On fallback";
  const band = ["restored", "recovering"].includes(a.state) ? a.source : a.target;
  const label = {watching: "Monitoring", trial: "Testing", kept: "Kept", restored: "Restored",
    blocked: "Blocked", recovering: "Restoring", returning: "Returning to", returned: "Returned to"}[a.state];
  if (!band && ["returning", "returned"].includes(a.state)) return label + " preferred band";
  return band && !["watching", "blocked"].includes(a.state) ? label + " " + band + " GHz" : label;
}

function connection(r) {
  if (r.liveness !== "live") return tag(r.liveness === "dead" ? "Offline" : title(r.liveness), "unknown");
  const mode = {wifi: "Active Wi-Fi", standby: "Wi-Fi standby", ethernet: "Ethernet", router: "Router"};
  const detail = r.mode === "standby" ? [r.band, "Traffic via " + r.ping_iface].filter(Boolean).join(" · ") :
    r.mode === "router" ? (r.clients == null ? "Client average" : count(r.clients, "client")) :
    r.state === "connected" ? [r.iface, r.band].filter(Boolean).join(" · ") : "Wi-Fi " + (r.state || "unknown");
  return [tag(mode[r.mode] || "Unknown", r.mode === "wifi" ? "ok" : ""), sub(detail)];
}

function signal(r) {
  if (r.liveness !== "live" || !Number.isFinite(r.rssi)) return "—";
  const [bars, tone, label] = r.rssi < -75 ? [1, "bad", "Weak"] :
    r.rssi < -67 ? [3, "warn", "Fair"] : [4, "ok", "Strong"];
  return html`<span class="wf-reading"><span aria-hidden="true" class=${"wf-signal " + tone}>
    ${[5, 8, 11, 14].map((h, i) => html`<i class=${i < bars ? "lit" : ""} style=${{height: h}}></i>`)}
  </span>${value(r.rssi, " dBm")}</span>${sub(r.mode === "router" ? "Client mean" : label)}`;
}

function assessment(r) {
  if (r.liveness !== "live") return ["Current link unknown", sub("Last report · " + exactTime(r.ts))];
  const quality = r.quality === "unknown" ? null :
    [tag(r.quality, r.quality === "poor" ? "err" : r.quality === "fair" ? "warn" : "ok"), " "];
  const note = r.mode === "router" && r.weak != null ? count(r.weak, "weak client") :
    r.unstable ? ["Unstable link", ...(r.unstable_reasons || [])].join(" · ") : "";
  return [quality, r.diagnosis || "Insufficient measurements", sub(note)];
}

// The same cells form a ledger on desktop and labelled rows on a narrow screen.
function ledger(columns, rows) {
  return html`<table class="wf-table">
    <colgroup>${columns.map(([, width]) => html`<col style=${{width: width + "%"}} />`)}</colgroup>
    <thead><tr>${columns.map(([label]) => html`<th scope="col">${label}</th>`)}</tr></thead>
    <tbody>${rows.map(cells => html`<tr>${cells.map((cell, i) => html`<td data-label=${columns[i][0]}
      class=${columns[i][2] ? "wf-wide" : ""}>${cell}</td>`)}</tr>`)}</tbody></table>`;
}

function ranking(sites, choose) {
  const ranked = sites.filter(s => s.windows && Number.isFinite(s.bad_pct));
  if (!ranked.length) return empty("No active Wi-Fi intervals in the last 24 hours. Standby and router measurements appear below.");
  return ledger([["Store", 23], ["Affected", 27, true], ["Weak samples", 14], ["Disconnects", 14], ["Roams", 10], ["Intervals", 12]],
    ranked.map((s, i) => [
      [html`<button type="button" class="wf-store" onClick=${() => choose(s.site)}>${i + 1}. ${s.site}</button>`,
        sub(count(s.nodes, "node"))],
      html`<div class="wf-share"><i><b style=${{width: s.bad_pct + "%"}}></b></i>${value(s.bad_pct, "%")}</div>`,
      value(s.weak_pct, "%"), num(s.disconnects), num(s.roams), num(s.windows),
    ]));
}

function nodeTable(rows) {
  return ledger([["Node / site", 16], ["Connection", 17], ["Signal", 14], ["TX link", 11], ["Loss · GW / Internet", 15], ["Assessment", 27, true]],
    rows.map(r => [
      [link("wifi", r.node, r.node), sub(r.site || "Unassigned")],
      [connection(r), r.liveness === "live" && r.adaptive ? sub("Adaptive · " + bandDecision(r.adaptive)) : null],
      signal(r),
      r.liveness === "live" && r.mode !== "router" ? value(r.tx_mbps, " Mb/s") : "—",
      r.liveness === "live" && r.mode === "wifi" ? value(r.gateway_loss, "%") + " / " + value(r.internet_loss, "%") : "—",
      assessment(r),
    ]));
}

function WifiFleet({ data, site, filter, setSite, setFilter }) {
  const selector = useRef(null);
  const { nodes, sites } = data;
  const live = nodes.filter(r => r.liveness === "live"), active = live.filter(r => r.mode === "wifi");
  const names = [...new Set([...nodes.map(siteOf), ...sites.map(s => s.site)])].sort((a, b) => a.localeCompare(b));
  const selected = names.includes(site) ? site : "";
  const needle = filter.trim().toLowerCase();
  const rows = nodes.filter(r => (!selected || siteOf(r) === selected) &&
    (!needle || [r.node, r.site].some(s => s && s.toLowerCase().includes(needle))));
  const choose = name => {
    setSite(name);
    setFilter("");
    selector.current.focus({preventScroll: true});
    selector.current.scrollIntoView({block: "center"});
  };
  return html`<div id="wifi-fleet">
    <div id="wifi-summary" class="stats">
      ${stat("Active Wi-Fi", active.length, "Nodes using Wi-Fi")}
      ${stat("Poor quality", active.filter(r => r.quality === "poor").length, "Active Wi-Fi only")}
      ${stat("Standby", live.filter(r => r.mode === "standby").length, "Ping uses another interface")}
      ${stat("Stale or offline", nodes.length - live.length, "Current link unknown")}
    </div>
    <div class="frame"><h3>Stores · worst first</h3>
      <p class="wf-note">Last 24 hours of active Wi-Fi. An affected interval has weak median signal (below −75 dBm), a disconnect, an unstable link or at least 5% loss to both gateway and Internet. Select a store to filter the nodes.</p>
      <div id="wifi-ranks">${ranking(sites, choose)}</div>
    </div>
    <div class="frame" id="wifi-nodes">
      <div class="wf-heading"><h3>Node quality <span class="muted">(${rows.length}${rows.length !== nodes.length ? " of " + nodes.length : ""})</span></h3>
        <div class="flex">
          <select id="wifi-site" aria-label="Filter by store" ref=${selector} value=${selected}
            onChange=${e => setSite(e.currentTarget.value)}>
            <option value="">All stores</option>${names.map(s => html`<option value=${s}>${s}</option>`)}</select>
          <input id="wifi-filter" type="search" aria-label="Find node or store" placeholder="Node or store"
            value=${filter} onInput=${e => setFilter(e.currentTarget.value)} />
        </div>
      </div>
      <p class="wf-note">Select a node for history. Signal is stronger closer to 0 dBm. TX is the link rate. Loss shows gateway and Internet checks over active Wi-Fi only.</p>
      <div id="wifi-table">${rows.length ? nodeTable(rows) :
        empty(nodes.length ? "No matching nodes. Try another store or search." : "Waiting for the first node report.")}</div>
    </div>
  </div>`;
}

// The API emits a point for every interval including gaps. Start a new path after
// each gap and give a lone measurement a round point instead of bridging outages.
function traces(points, series, unit) {
  const values = points.flatMap(p => series.map(([key]) => p[key])).filter(Number.isFinite);
  if (!values.length) return null;
  const signal = unit === "dBm";
  const lo = signal ? Math.min(-80, 10 * Math.floor(Math.min(...values) / 10)) : 0;
  const hi = signal ? Math.max(-40, 10 * Math.ceil(Math.max(...values) / 10)) : Math.max(5, 5 * Math.ceil(Math.max(...values) / 5));
  const y = v => 116 - 108 * (v - lo) / (hi - lo);
  const ticks = [hi, (hi + lo) / 2, lo];
  const paths = series.map(([key, , color], i) => {
    let d = "", join = false;
    for (const [j, p] of points.entries()) {
      if (!Number.isFinite(p[key])) { join = false; continue; }
      const x = 1000 * (j + .5) / points.length;
      d += (join ? "L" : "M") + x.toFixed(2) + " " + y(p[key]).toFixed(2) + (join ? "" : "h0.01");
      join = true;
    }
    return html`<path d=${d} fill="none" stroke=${color} stroke-width=${i === 0 ? 2.5 : 1.75}
      stroke-linecap="round" stroke-linejoin="round" vector-effect="non-scaling-stroke"
      stroke-dasharray=${unit === "%" && i === 1 ? "4 5" : null} />`;
  });
  return html`${ticks.map(v => html`<span class="wf-tick" style=${{top: y(v)}}>${num(v)}</span>`)}
    <svg viewBox="0 0 1000 124" preserveAspectRatio="none" aria-hidden="true">
      ${ticks.map(v => html`<line y1=${y(v)} y2=${y(v)} x2="1000" stroke="var(--rule-2)" />`)}
      ${signal ? html`<line y1=${y(-75)} y2=${y(-75)} x2="1000" stroke="var(--warn)" stroke-dasharray="5 6" />` : null}
      ${paths}
    </svg>`;
}

// Moving a single cursor inspects the same interval across all plots. The static
// traces come from the parent, so scrubbing does not redraw the entire history.
function WifiGraphs({ data, plots }) {
  const { points, since, now } = data;
  const [picked, setPicked] = useState(null);
  const last = points.length - 1;
  const current = picked == null ? Math.max(0, points.map(p => p.windows > 0).lastIndexOf(true)) : Math.min(picked, last);
  const select = i => setPicked(Math.max(0, Math.min(last, i)));
  const pointer = e => {
    const rect = e.currentTarget.getBoundingClientRect();
    select(Math.floor(points.length * (e.clientX - rect.left) / rect.width));
  };
  const keydown = e => {
    const index = {ArrowLeft: current - 1, ArrowDown: current - 1, ArrowRight: current + 1, ArrowUp: current + 1,
      Home: 0, End: last}[e.key];
    if (Number.isFinite(index)) { e.preventDefault(); select(index); }
  };
  return html`<div class="wf-graphs">${plots.map(({name, unit, series, fallback, plot}) => {
    const heading = html`<h3>${name} <span class="muted mono">${unit}</span></h3>`;
    if (!plot) return html`<article class="frame">${heading}<p class="wf-note">${fallback}</p></article>`;
    const point = points[current];
    const text = clock(point.ts) + " · " + series.map(([key, label]) => label + " " + num(point[key])).join(" · ");
    return html`<article class="frame">
      <div class="wf-heading">${heading}<div class="legend">${series.map(([, label, color]) =>
        html`<span><i style=${{background: color}}></i>${label}</span>`)}</div></div>
      <div class="wf-plot" role="slider" tabindex="0" aria-label=${"Inspect " + name + " intervals in " + unit}
        aria-valuemin="0" aria-valuemax=${last} aria-valuenow=${current} aria-valuetext=${text}
        onPointerMove=${pointer} onPointerDown=${pointer} onKeyDown=${keydown}>
        ${plot}<i class="wf-cursor" style=${{left: (current + .5) * 100 / points.length + "%"}}></i>
      </div>
      <div class="wf-stamps"><span>${clock(since)}</span><span>${clock(now)}</span></div>
      <div class="mono">${text}</div>
    </article>`;
  })}</div>`;
}

function charts(data, router) {
  const middle = "var(--ok)", low = "var(--alarm-line)", high = "var(--unknown)";
  const plots = [
    {name: router ? "Client RSSI" : "Signal strength", unit: "dBm", fallback: "No signal readings in this window.",
      series: router ? [["rssi_med", "Median client mean", middle], ["rssi_min", "Weakest", low]] :
        [["rssi_med", "Median", middle], ["rssi_min", "Min", low], ["rssi_max", "Max", high]]},
  ];
  if (!router) plots.push(
    {name: "TX link rate", unit: "Mb/s", fallback: "No TX rate readings in this window.",
      series: [["tx_med", "Median", middle], ["tx_min", "Min", low], ["tx_max", "Max", high]]},
    {name: "Average packet loss", unit: "%", fallback: "No ping measurements over Wi-Fi in this window.",
      series: [["gateway_loss", "Gateway", low], ["internet_loss", "Internet", middle]]});
  const ready = plots.map(p => ({...p, plot: traces(data.points, p.series, p.unit)}));
  return html`<${WifiGraphs} data=${data} plots=${ready} />`;
}

function timeline(events) {
  if (!events.length) return empty("No access point changes or link interruptions recorded in this window.");
  const rows = events.map(e => {
    const loss = e.active === false ? null : e.gateway_loss;
    const warn = e.kind === "disconnect" || loss > 0 || e.gap_s > 0;
    return [
      exactTime(e.ts),
      [tag(e.kind, warn ? "warn" : e.kind === "reconnect" ? "ok" : ""),
        sub(e.active === false ? "Standby" : e.active ? "Active Wi-Fi" : "Route unknown")],
      html`<span class="mono">${[e.from, e.to].filter(Boolean).join(" → ") || "—"}</span>`,
      elapsed(e.gap_s), loss > 0 ? tag(value(loss, "%"), "err") : value(loss, "%"),
    ];
  });
  return html`<div class="wf-timeline">${ledger([["Local time", 20], ["Event", 15], ["Access point", 30],
    ["Observed gap", 16], ["Gateway loss", 19]], rows)}</div>`;
}

function currentLink(r) {
  const router = r.mode === "router", live = r.liveness === "live";
  const measured = router || r.mode === "wifi" || r.state === "connected";
  const meta = router ? [
    field("Client mean", value(r.rssi, " dBm")), field("Weakest", value(r.rssi_min, " dBm")),
    field("Measured / clients", num(r.measured) + " / " + num(r.clients)), field("Below −75 dBm", num(r.weak)),
  ] : [
    field("Signal", value(r.rssi, " dBm")), field("TX link", value(r.tx_mbps, " Mb/s")),
    field("Access point", r.ap || "—"), field("Frequency", value(r.freq_mhz, " MHz")),
    field("Noise", value(r.noise_dbm, " dBm")), field("Ping interface", r.ping_iface || "—"),
    field("TX packets", num(r.tx_packets)), field("Retries", num(r.retries)), field("Failed", num(r.failed)),
    field("Wi-Fi interface", r.iface || "—"),
    ...(r.mode === "wifi" ? [field("Gateway loss", value(r.gateway_loss, "%")), field("Internet loss", value(r.internet_loss, "%"))] : []),
  ];
  return html`<div class="frame"><div class="wf-heading"><div class="flex">
      <h3>${r.node}</h3>${connection(r)}</div><span class="muted">Last report · ${exactTime(r.ts)}</span></div>
    <div>${live ? assessment(r) : r.diagnosis}</div>${live ? sub(r.reason) : null}
    ${live && measured ? html`<div class=${"kv wf-meta wf-" + r.mode}>${meta}</div>` : null}
    <p class="wf-note">${router ? "The router reports average client reception and the weakest measured client. Its ping checks run on the WAN." :
      "Signal and TX include standby readings. Only pings over the Wi-Fi interface count toward loss."}</p>
  </div>`;
}

function adaptiveBand(r) {
  const a = r.adaptive;
  if (!a) return null;
  const reason = {
    healthy: "No band change needed.", insufficient: "Waiting for enough measurements.",
    degraded: "Link quality declined.", improved: "The other band performed better.",
    no_gain: "The trial showed no clear improvement.", worse: "Link quality fell during the trial.",
    connectivity: "Connectivity checks failed.", radio: "The radio or alternate band was unavailable.",
    timeout: "The trial timed out.", interrupted: "The trial was interrupted.", disabled: "Band selection was disabled.",
    preferred: a.state === "returned" ? "The hub responded on the preferred band." : "Trying the preferred Wi-Fi profile.",
  }[a.reason];
  let note = reason;
  if (a.state === "fallback") {
    const message = "The hub was reachable on the fallback band.";
    note = a.reason === "preferred" ? message : reason + " " + message;
  }
  const tone = {kept: "ok", returned: "ok", blocked: "warn", recovering: "warn", fallback: "warn"}[a.state] || "";
  const timing = {trial: "Trial deadline", fallback: "Retry allowed"}[a.state] || "Next trial allowed";
  const rows = [[a.state === "watching" ? "Current" : "Before", a.source, a.before], ["Trial", a.target, a.after]]
    .filter(([, , sample]) => sample)
    .map(([period, band, sample]) => [period, band ? band + " GHz" : "—",
      value(sample.loss, "%"), value(sample.rtt, " ms"), num(sample.failures)]);
  return html`<div class="frame"><div class="wf-heading">
    <div class="flex"><h3>Adaptive band selection</h3>${tag(bandDecision(a), tone)}</div>
    <span class="muted">${a.state === "watching" ? "Last check" : "Last decision"} · ${exactTime(a.ts)}</span>
    </div>
    <p class="wf-note">${note}${r.liveness === "live" && a.until > r.ts ? " " + timing + " · " + exactTime(a.until) : ""}</p>
    ${rows.length ? ledger([["Period", 15], ["Band", 15], ["Internet loss", 20], ["Median RTT", 20],
      ["Failures per 100 TX packets", 30]], rows) : null}
  </div>`;
}

function WifiDetail({ data }) {
  const { row, totals, events } = data;
  const router = row.mode === "router";
  return html`<div id="wifi-detail">
    <div class="wf-heading"><div class="flex"><a href="#wifi">← All nodes</a>${row.site || "Unassigned"}</div>
      <div class="flex">${link("node", row.node, "Incidents")}${link("history", row.node, "History")}</div></div>
    ${currentLink(row)}
    ${adaptiveBand(row)}
    <div class="wf-heading"><h3>Wireless history</h3><span class="muted">${clock(data.since)} → ${clock(data.now)}</span></div>
    ${totals.windows ? html`<div class="stats">
      ${stat("Reports", totals.windows, "With Wi-Fi data")}${stat("Weak samples", value(totals.weak_pct, "%"), "Below −75 dBm")}
      ${router ? null : [stat("Roams", totals.roams, "Access point changes"),
        stat("Disconnects", totals.disconnects, count(totals.reconnects, "reconnect"))]}
    </div>
    <p class="wf-note">${dur(data.bucket_s)} intervals · Dashed signal line at −75 dBm. Gaps have no measurements. Hover, tap or use arrow keys to inspect an interval.</p>
    ${charts(data, router)}` : empty("No Wi-Fi reports in this window. Choose a longer time range or check the node's Wi-Fi probe.")}
    ${events.length || (!router && totals.windows) ? html`<div class="frame">
      <h3>Roaming and interruptions</h3>
      <p class="wf-note">Latest 100 events · Local time. Access point names are anonymized. Gaps estimate the time from a detected disconnect to a reconnect. Gateway loss is measured near the event. A dash means unknown.</p>
      ${timeline(events)}
    </div>` : null}
  </div>`;
}

export function WifiSection({ on, fleet, target, hours, data, onNode, onHours }) {
  const [site, setSite] = useState(""), [filter, setFilter] = useState("");
  if (!on) return html`<section id="v-wifi"></section>`;
  const names = fleet.map(n => n.node).sort((a, b) => a.localeCompare(b));
  if (target && !names.includes(target)) names.unshift(target);
  const ready = target ? data?.row?.node === target : data?.nodes;
  return html`<section id="v-wifi" class="on">
    <div class="title-row"><h2>Wi-Fi health</h2><div class="flex">
      <select id="wifi-node" aria-label="Wi-Fi node" value=${target} onChange=${e => onNode(e.currentTarget.value)}>
        <option value="">All nodes</option>${names.map(n => html`<option value=${n}>${n}</option>`)}</select>
      ${target ? html`<select id="wifi-hours" aria-label="Wi-Fi history window" value=${hours} onChange=${e => onHours(e.currentTarget.value)}>
        <option value="24">Last 24 hours</option><option value="168">Last 7 days</option><option value="720">Last 30 days</option></select>` : null}
    </div></div>
    ${!ready ? html`<div role="status" class="muted">${data?.error || "Loading Wi-Fi…"}</div>` :
      target ? html`<${WifiDetail} key=${target + ":" + hours} data=${data} />` :
        html`<${WifiFleet} data=${data} site=${site} filter=${filter} setSite=${setSite} setFilter=${setFilter} />`}
  </section>`;
}
