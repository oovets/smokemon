// @ts-check
// Node cards: the Sites & nodes tab, and the node header on a filtered incident list.
import { bySite, clock, dur, value } from "./format.mjs";
import { html, useEffect, useState } from "./html.mjs";
import { SiteEditor } from "./sites.mjs";
import { joined, link, tag } from "./ui.mjs";
import { NodeUpdates } from "./updates.mjs";

/** Why a node's view of the world may be incomplete, as one line of text ("" when it isn't). */
export function coverage(n) {
  const issues = [];
  if (!n.heartbeat) issues.push("No heartbeat received");
  else if (n.liveness !== "live") issues.push("Last heartbeat " + dur(n.age_s) + " ago");
  if (n.dropped) issues.push(n.dropped + " dropped signals");
  if (n.faults.length) issues.push("Probe errors · " + n.faults.join(", "));
  if (n.heartbeat?.signals === 0) issues.push("No active signals");
  if (n.unknown_incidents) issues.push(n.unknown_incidents + " unconfirmed");
  return issues.join(" · ");
}

/** Router heartbeat details (OpenWrt and friends), or null when the node is not a router. */
export function routerDetails(h) {
  if (!h.router_json) return null;
  let r;
  try { r = JSON.parse(h.router_json); } catch { return null; }
  if (!r || typeof r !== "object" || Array.isArray(r)) return null;

  const text = s => typeof s === "string" ? s.trim() : "";
  const metric = (label, v, unit = "") => Number.isFinite(v) ? label + value(v, unit) : "";
  const line = (...fields) => {
    const body = joined(fields, " · ");
    return body.length ? html`<div class="m">${body}</div>` : null;
  };
  const rate = (label, bps) => {
    if (!Number.isFinite(bps) || bps < 0) return "";
    if (bps >= 1e6) return label + value(bps / 1e6, " Mb/s");
    if (bps >= 1e3) return label + value(bps / 1e3, " kb/s");
    return label + value(bps, " b/s");
  };
  const port = (name, up, rx, tx) => {
    const rates = [rate("RX ", rx), rate("TX ", tx)].filter(Boolean);
    if (typeof up !== "boolean" && !rates.length) return null;
    return line(up === false ? tag(name + " down", "err") : name + (up === true ? " up" : ""), ...rates);
  };
  const clients = metric("Wi-Fi ", r.wifi_clients, r.wifi_clients === 1 ? " client" : " clients");
  const dns = r.dns_ok === true ? "DNS OK" : r.dns_ok === false ? tag("DNS failed", "err") : "";
  const connections = metric("Conntrack ", r.conntrack_count);
  const details = [
    line(text(r.model), text(r.os_release)),
    port("WAN", r.wan_up, r.wan_rx_bps, r.wan_tx_bps),
    port("LAN", r.lan_up, r.lan_rx_bps, r.lan_tx_bps),
    line(clients, metric("Mean RSSI ", r.wifi_rssi_dbm, " dBm")),
    line(dns, connections && connections + metric(" / ", r.conntrack_max)),
    line(metric("Wi-Fi radio ", r.radio_temp_c, "°C")),
  ].filter(Boolean);
  if (!details.length) return null;
  return [...details, line(metric("CPU ", h.cpu_pct, "%"), metric("RAM ", h.mem_used_pct, "%"))];
}

/** How ping probes were configured, as text: "Via eth0 · gateway 192.168.1.1 · late > 50 ms". */
export function pingSettings(h) {
  return [h.ping_iface && "Via " + h.ping_iface,
    h.ping_gateway && "gateway " + h.ping_gateway,
    h.ping_hop && "ISP edge " + h.ping_hop,
    Number.isFinite(h.ping_late_ms) && "late > " + value(h.ping_late_ms, " ms"),
    Number.isFinite(h.ping_timeout_ms) && "timeout " + value(h.ping_timeout_ms, " ms")].filter(Boolean).join(" · ");
}

/** The latest heartbeat's ping figures, or null when it carries none. */
export function pingSummary(h) {
  const row = (title, loss, late, rtt) => {
    const fields = [Number.isFinite(loss) && value(loss, "%") + " lost",
      Number.isFinite(late) && value(late, "%") + " late",
      Number.isFinite(rtt) && value(rtt, " ms") + " RTT"].filter(Boolean);
    return fields.length ? html`<div><b>${title}</b> ${fields.join(" · ")}</div>` : null;
  };
  const icmp = h.ping_gateway_icmp;
  const body = [row(h.ping_timeout_ms != null ? "External" : "Ping", h.ping_loss_pct, h.ping_late_pct, h.ping_rtt_ms),
    icmp === "filtered" ?
      html`<div><b>Gateway</b> ICMP filtered / unsupported · ${value(h.ping_gateway_loss_pct, "%")} unanswered</div>` :
      row("Gateway", h.ping_gateway_loss_pct, h.ping_gateway_late_pct),
    icmp === "changed" ? html`<div class="warn">Previously responsive gateway has stopped answering ping.</div>` : null,
    icmp === "learning" ? html`<div class="muted">Checking whether this gateway answers ping.</div>` : null,
    row("ISP edge", h.ping_hop_loss_pct, null, h.ping_hop_rtt_ms),
    pingSettings(h)].filter(Boolean);
  return body.length ? html`<div class="ping">${body}</div>` : null;
}

/** One node's card. */
export function nodeTile(n, onEditSite = null) {
  const h = n.heartbeat || {};
  const tone = n.state === "ok" ? "ok" : n.state === "critical" ? "err" : n.liveness === "live" ? "warn" : "unknown";
  return html`<article class=${"node s-" + n.state}>
    <div class="n"><span>${link("node", n.node)}</span>${tag(n.state === "dead" ? "silent" : n.state, tone)}</div>
    <div class="m">Last heartbeat ${clock(h.ts)} · ${n.open_incidents} open</div>
    ${routerDetails(h) || html`<div class="m">Disk ${value(h.disk_used_pct, "%")} · Temp ${value(h.temp_c, "°C")} · DB ${value(h.db_mb, " MB")}</div>`}
    ${pingSummary(h)}
    <div class="warn">${coverage(n)}</div>
    ${n.maintenance_until ? tag("Maintenance until " + clock(n.maintenance_until), "warn") : null}
    <div class="actions">${link("node", n.node, "Incidents")} ${link("wifi", n.node, "Wi-Fi")} ${link("hardware", n.node, "Hardware")} ${link("trend", n.node, "Trends")} ${link("history", n.node, "History")}
      ${onEditSite ? html`<button type="button" data-edit-site=${n.node} aria-haspopup="dialog"
        onClick=${() => onEditSite(n.node)}>Edit site</button>` : null}
    </div>
  </article>`;
}

/** Short note under a detector ring: open count, silence, or quiet. */
function detectorNote(n) {
  if (n.state === "dead") return "silent";
  if (n.liveness !== "live") return n.state + (n.age_s != null ? " · " + dur(n.age_s) : "");
  if (n.open_incidents) return n.open_incidents + " open";
  return n.state === "ok" ? "quiet" : n.state;
}

/** One node as a detector ring with a status light, linking to its incidents. */
export function detector(n) {
  return html`<a class=${"detector s-" + n.state} key=${n.node} href=${"#node=" + encodeURIComponent(n.node)}
    title=${n.node + " · " + n.state + (n.heartbeat ? " · last heartbeat " + clock(n.heartbeat.ts) : "")}>
    <span class="ring"><i></i></span><span class="name">${n.node}</span><span class="note">${detectorNote(n)}</span></a>`;
}

/** Sites & nodes tab body: per site, a strip of detectors and then the node cards. */
function fleetCards(fleet, onEditSite) {
  const sites = bySite(fleet);
  if (!sites.length) return "Waiting for the first heartbeat.";
  return sites.map(([site, nodes]) => {
    const alarms = nodes.filter(n => n.state === "critical").length;
    const silent = nodes.filter(n => n.liveness !== "live").length;
    return html`<div class="site-plan">
      <h3 class="site">${site || "Unassigned"} ${tag(nodes.length)}<span class="count">${joined([
        alarms && html`<span class="bad">${alarms} in alarm</span>`,
        silent && html`<span class="warn">${silent} not reporting</span>`,
        !alarms && !silent && html`<span class="ok">all quiet</span>`], " · ")}</span></h3>
      <div class="detectors">${nodes.map(detector)}</div>
    </div>
    <div class="fleet">${nodes.map(n => nodeTile(n, onEditSite))}</div>`;
  });
}

export function FleetView({ overview, updates, onInvite, onDone }) {
  const {fleet} = overview;
  const [editor, setEditor] = useState(null);
  const [saved, setSaved] = useState("");
  useEffect(() => {
    if (!saved) return;
    const timer = setTimeout(() => setSaved(""), 5000);
    return () => clearTimeout(timer);
  }, [saved]);

  const edit = overview.can_edit_sites === true ? (node = "") => {
    setSaved("");
    // Keep both the initial labels and their revisions through background refreshes.
    setEditor({fleet, node});
  } : null;
  const applied = count => {
    setEditor(null);
    setSaved("Saved site changes for " + count + (count === 1 ? " node." : " nodes."));
    onDone();
  };
  return html`<div class="title-row"><h2>Sites & nodes</h2>
    <div class="actions">
      ${edit ? html`<button id="manage-sites" aria-haspopup="dialog" disabled=${!fleet.length}
        onClick=${() => edit()}>Manage sites</button>` : null}
      <button class="primary" data-invite aria-haspopup="dialog" hidden=${!overview.can_invite}
        onClick=${onInvite}><span aria-hidden="true">+</span> Add nodes</button>
    </div>
  </div>
  <${NodeUpdates} data=${updates} onDone=${onDone} />
  <div id="fleet-full">${fleetCards(fleet, edit)}</div>
  <div id="site-saved" role="status">${saved}</div>
  ${edit && editor ? html`<${SiteEditor} fleet=${editor.fleet} node=${editor.node} onCancel=${() => setEditor(null)}
    onSaved=${applied} onRefresh=${onDone} />` : null}`;
}
