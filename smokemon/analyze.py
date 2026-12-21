"""Hub-side shaping of incidents the nodes already detected: correlation into clusters,
target classification and the robust statistics those need.

Detection itself moved to smokemon.detect on the node -- the continuous series it used to
run over is no longer stored, so nothing here re-derives incidents. What remains works on
the reconstructed incident list from query.load_incidents.

Guardrail: this module is hub-side and read-only. It is NEVER imported by collectors /
ship / probes / adapters. Pure stdlib so it also runs unchanged on a node when someone
wants a local report."""

import ipaddress
import statistics

from . import config

# ---------- small statistics helpers (pure, list-based) ----------


def _finite(seq):
    """Drop None and NaN; return a plain list of floats."""
    return [float(v) for v in seq if v is not None and v == v]


def _median(seq):
    f = _finite(seq)
    return statistics.median(f) if f else None


def _mad(seq, center=None):
    """Median absolute deviation. Robust spread estimate that ignores outliers,
    which is exactly what an anomaly baseline wants. Returns None when empty."""
    f = _finite(seq)
    if not f:
        return None
    c = statistics.median(f) if center is None else center
    return statistics.median([abs(v - c) for v in f])


def robust_z(value, center, mad, tiny=1e-9):
    """How many robust-sigma `value` sits from `center`. Uses 1.4826*MAD (the MAD->
    stddev scale factor for a normal). When MAD is ~0 (a near-constant baseline) any
    real deviation is effectively infinite, so report a large finite z instead of
    dividing by zero. Returns 0.0 when value equals center."""
    if value is None or center is None or mad is None:
        return 0.0
    scale = 1.4826 * mad
    if scale < tiny:
        return 0.0 if abs(value - center) < tiny else (50.0 if value > center else -50.0)
    return (value - center) / scale


# ---------- ping target classification ----------

# Anything in these RFC1918 / CGNAT / loopback ranges is a local/gateway path, not
# the internet. Tailscale (100.64/10) is its own class so a tailnet blip is not
# misread as an ISP outage.
_PRIVATE_PREFIXES = ("192.168.", "10.", "172.16.", "172.17.", "172.18.", "172.19.",
                     "172.2", "172.30.", "172.31.", "127.")


def classify_target(name: str) -> str:
    """'gw' (LAN/gateway), 'tailscale', or 'internet' for a ping target name/IP.
    Honours config.TARGET_LABELS first (an explicit 'gw'/'internet' label wins)."""
    label = config.TARGET_LABELS.get(name, "").lower()
    if "gw" in label or "gateway" in label or "lan" in label:
        return "gw"
    if "tailscale" in label or "tailnet" in label:
        return "tailscale"
    if name.startswith("100.") or "tailscale" in name.lower():
        return "tailscale"
    if name.startswith(_PRIVATE_PREFIXES):
        return "gw"
    return "internet"


def classify_targets(ping_data: dict) -> dict[str, list[str]]:
    """{class: [target names]} for every target name in an iterable of targets."""
    out: dict[str, list[str]] = {"internet": [], "gw": [], "tailscale": []}
    for name in ping_data:
        out[classify_target(name)].append(name)
    return out


# ---------- correlation + shared formatting ----------

# detect.py stores severity as the rule's word; ordering and the numeric paging bar
# (config.NOTIFY_MIN_SEVERITY, 1-4) both need a rank, so the mapping lives here rather than
# being re-guessed by every surface that sorts or gates on it.
SEVERITY_RANK = {"info": 1, "warn": 2, "warning": 2, "error": 3, "err": 3, "crit": 4,
                 "critical": 4, "fatal": 4}


def severity_rank(severity: str | None) -> int:
    """Shared 1..4 scale. Unknown words are visible at the warning level."""
    if isinstance(severity, int):
        return severity
    return SEVERITY_RANK.get(str(severity or "").strip().lower(), 2)


def unit(signal: str, entity: str = "") -> str:
    if signal.startswith("app."):
        return "s" if entity == "age" else ""
    return {"ping.rtt_med": "ms", "wifi.rssi": "dBm", "net.err_rate": "/s", "host.temp": "°C"}.get(
        signal, "%" if signal.startswith(("host.", "disk.", "ping.")) else "")


def correlate_incidents(incidents: list[dict], window_s: float = 120.0) -> list[dict]:
    """Group incidents that overlap (or sit within `window_s` of each other) in time into
    correlated clusters, so one root cause - a thermal throttle trips loss + latency + a
    docker restart at once - reads as a single incident instead of a storm of separate rows.

    Each group is {start, end, duration_s, severity, root, members} where `root` is the
    highest-severity member (tie-broken by earliest start) and `members` keeps every raw
    incident so a genuine second fault inside the window is never hidden. Pure stdlib; the
    grouping reuses the same gap-merge logic as merge_spans but carries the members along.
    Incidents need only {start, end, severity}, which the reconstructed incidents from
    query.load_incidents provide."""
    if not incidents:
        return []
    ordered = sorted(incidents, key=lambda i: i["start"])
    groups: list[list[dict]] = [[ordered[0]]]
    span_end = ordered[0]["end"]
    for inc in ordered[1:]:
        if inc["start"] <= span_end + window_s:
            groups[-1].append(inc)
            span_end = max(span_end, inc["end"])
        else:
            groups.append([inc])
            span_end = inc["end"]
    out: list[dict] = []
    for members in groups:
        root = max(members, key=lambda i: (i.get("severity", 1), -i["start"]))
        start = min(m["start"] for m in members)
        end = max(m["end"] for m in members)
        out.append({
            "start": start, "end": end, "duration_s": end - start,
            "severity": root.get("severity", 1), "root": root, "members": members,
        })
    return out


def merge_spans(spans: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Union of (start, end) intervals so overlapping per-target incidents are counted
    once. Returns disjoint spans sorted by start."""
    out: list[list[float]] = []
    for s, e in sorted(spans):
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return [(s, e) for s, e in out]


def _dur(seconds: float) -> str:
    """Compact duration: '45s' / '6m' / '2h13m'."""
    s = int(round(seconds))
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m" if s == 0 else f"{m}m{s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"


PATH_FINDINGS = {
    "filtered": ("ICMP filtered / unsupported",
                 "The gateway did not answer ping while traffic got through. Keep monitoring the external target."),
    "changed": ("Gateway stopped answering ping",
                "This gateway previously replied. Check for an ICMP policy change and compare external reachability."),
    "local": ("Local network degradation",
              "Both first-hop and external probes lost packets. Compare the local link, Wi-Fi retries and nearby nodes."),
    "upstream": ("Upstream connectivity issue",
                 "The gateway responded. Check the uplink and compare a second external target before blaming the ISP."),
    "external": ("External connectivity issue",
                 "The gateway normally ignores ping. Check another external target and local link counters."),
    "outage": ("Network outage",
               "Gateway and external probes both went unanswered. Check link state, power and other nodes at the site."),
    "ap": ("Access point issue",
           "Multiple nodes on the same access point were affected. Check radio load, roaming and the AP uplink."),
}


def _external(target):
    if target == "wan":  # OpenWrt
        return True
    try:
        address = ipaddress.IPv4Address(str(target))
        return address.is_global and not address.is_multicast
    except ValueError:
        return False


def path_issue(inc, context):
    """Compare the same probe cycle. A peak from later in the incident cannot establish an outage."""
    if inc.get("state") == "unknown":
        return None
    if inc.get("ap_issue"):
        return "ap"
    if inc["signal"] not in ("ping.loss", "ping.loss_run") or not inc.get("ping_iface"):
        return None
    transitions = inc.get("transitions", ())
    if any(t["transition"] == "reopen" for t in transitions):
        return None
    opening = next((t for t in transitions if t["transition"] == "open"), {})
    stamp = opening.get("ts")
    points = [p for p in context if (stamp is None or p.get("ts", stamp) == stamp)
              and isinstance(p.get("value"), (float, int)) and 0 <= p["value"] <= 100]
    gateway = next((p for p in points if p["signal"] == "ping.gateway_loss"), None)
    if not gateway or not gateway.get("entity") or inc.get("ping_gateway") != gateway["entity"]:
        return None
    gw = gateway["value"]
    target = inc.get("entity")
    peers = [p["value"] for p in points if p["signal"] == "ping.loss" and
             p["entity"] != gateway["entity"] and _external(p["entity"])]
    if target != gateway["entity"]:
        if not _external(target):
            return None
        loss = opening.get("value")
        if not isinstance(loss, (int, float)) or not 0 <= loss <= 100:
            return None
        peers.append(loss)
    if not peers:
        return None
    markers = {p["signal"] for p in points if p.get("entity") == gateway["entity"] and p["value"] == 1}
    if "ping.gateway_unverified" in markers:
        return None
    if gw == 100 and min(peers) == 100:
        return "outage"
    if gw == 100 and target == gateway["entity"] and min(peers) <= 10:
        return "changed" if "ping.gateway_changed" in markers else "filtered"
    if "ping.gateway_filtered" in markers:
        return "external" if target != gateway["entity"] else None
    if gw >= 5 and min(peers) >= 5:
        return "local"
    if gw < 5 and min(peers) >= 5 and not any(p["signal"] == "ping.hop_loss" for p in points):
        return "upstream"
    return None


def diagnosis(inc, context, snapshots=()):
    """Recommend a check only from observations captured with the incident."""
    sig = inc["signal"]
    if inc["state"] == "unknown":
        return ("No recovery confirmed", "Check the last heartbeat and probe availability before assuming recovery.")
    issue = inc.get("path_issue") or path_issue(inc, context)
    if issue in PATH_FINDINGS:
        finding, step = PATH_FINDINGS[issue]
        if issue == "ap":
            step = f"{inc['ap_issue']} · {', '.join(inc['ap_nodes'])}. {step}"
        return finding, step
    if sig.startswith("ping."):
        gateway = next((p for p in context if p["signal"] == "ping.gateway_loss"), None)
        first = next((s for s in snapshots if s["transition"] == "open"), {})
        radio = first.get("network", {}).get("wifi", {})
        # The gateway sample belongs to the first burst. Never pair it with
        # measurements from a later reopening or a different interface.
        if (sig.startswith("ping.loss") and gateway and (gateway.get("value") or 0) > 0
                and not any(t["transition"] == "reopen" for t in inc.get("transitions", []))):
            if radio.get("disconnects", 0) > 0 or radio.get("state") == "disconnected":
                return ("Wi-Fi interruption and gateway loss at onset",
                        "Check the local wireless link and access point before investigating the uplink.")
            if radio.get("rssi", 0) <= -80:
                return ("Weak Wi-Fi and gateway loss at onset",
                        "Compare signal and retries with nearby nodes on the same access point.")
        peers = [p for p in context if p["signal"] == "ping.loss" and p["value"] is not None
                 and p["entity"] != inc.get("entity")]
        if sig == "ping.late":
            first_hop = next((p for p in context if p["signal"] == "ping.gateway_late"), None)
            if first_hop and (first_hop.get("value") or 0) > 0:
                return ("Late replies also observed at the first hop",
                        "Check the local link and router load before investigating the uplink.")
            return ("Replies arrived after the late threshold",
                    "Compare first-hop timing with the target. Check loss separately for unanswered probes.")
        if sig.startswith("ping.loss") and any(t["transition"] == "reopen" for t in inc.get("transitions", ())):
            return ("Repeated bursts exceeded the loss threshold",
                    "Check each opening separately. The first gateway sample only describes the first burst.")
        if gateway and gateway["entity"] == inc.get("entity"):
            if gateway["value"] == 100:
                return ("No gateway ping reply", "Check an external target on this interface before assuming an outage.")
            return ("Gateway performance degraded", "Check latency, packet loss and the local link.")
        # The hop past the gateway (opt-in "hop" target) splits "beyond the gateway" in two.
        hop = next((p for p in context if p["signal"] == "ping.hop_loss" and p["value"] is not None), None)
        if gateway and gateway["value"] == 0 and hop and sig.startswith("ping.loss"):
            if hop["value"] == 0:
                return ("Gateway and ISP edge responded",
                        "The loss starts past your ISP's first router. Test another target and compare "
                        "from another site before contacting the ISP.")
            return ("Loss also at the ISP edge",
                    "The first router past your gateway dropped probes too. Routers can deprioritise "
                    "pings to themselves, so confirm with a second target, then check the modem and line.")
        if gateway and gateway["value"] == 0:
            if any(p["value"] == 0 for p in peers):
                return (
                    "Gateway and another target responded",
                    "Compare this target from another site and check the service.",
                )
            if (
                peers
                and all(p["value"] == 100 for p in peers)
                and sig.startswith("ping.loss")
                and inc["worst_value"] == 100
            ):
                return (
                    "Multiple targets unreachable beyond a responding gateway",
                    "Check the router uplink and compare the same targets from another site.",
                )
            if not inc.get("ping_iface"):
                return ("Gateway replied, interface unconfirmed",
                        "Verify that both checks used the same interface and check the reply timeout.")
            return ("Gateway responded at onset", "Compare late replies and test another target on this interface.")
        if gateway and gateway["value"] == 100:
            return ("No gateway ping reply", "Check an external target on this interface before assuming an outage.")
        return ("Network disturbance", "Check gateway reachability, link errors and another target.")
    if sig.startswith("disk."):
        return ("Storage pressure", "Check free space, inodes and recent file growth on this mount.")
    if sig.startswith("app."):
        return ("Application check failed", "Check the last successful job and service logs on this node.")
    if sig == "wifi.unstable":
        return ("Unstable wireless link", "Compare signal swings, retries and disconnections with gateway loss.")
    if sig.startswith("wifi."):
        return ("Weak wireless signal", "Check power, antenna and access point coverage.")
    if sig == "host.temp":
        return ("Temperature above limit", "Check cooling, CPU load and throttling events.")
    return ("Host anomaly", "Compare the captured measurements with nearby events and the node baseline.")


def problems(rows, window_s=120):
    """Group related network symptoms. Never merge unrelated sites by time alone.

    Preserve individual UIDs and host failures. A common target (or the same node)
    plus a close onset links network symptoms within an explicitly configured site.
    """
    partitions = {}
    losses = {}
    groups = []
    def onset(row):
        if row.get("ap_issue"):
            return next((t["ts"] for t in reversed(row.get("transitions", ())) if t["transition"] == "reopen"),
                        row.get("ap_since", row["opened_ts"]))
        return row["opened_ts"]

    for inc in sorted(rows, key=lambda x: (onset(x), x["uid"])):
        site = inc.get("site")
        node = inc["node"]
        target = inc.get("entity")
        network = inc["signal"].startswith("ping.")
        keys = []
        if inc.get("ap_issue") and site:
            keys.append(("ap", site, inc["ap_issue"], tuple(inc.get("ap_nodes", ())), inc["state"]))
        elif network:
            keys.append(("node", node, inc["state"]))
            if site and target:
                keys.append(("site", site, target, inc["state"]))
        group = next(
            (partitions[k] for k in keys if k in partitions and onset(inc) - partitions[k]["start"] <= window_s),
            None,
        )
        # A partial loss can escalate into total loss much later. As long as
        # both rules are active on that target they describe the same outage.
        is_loss = inc["signal"] in ("ping.loss", "ping.loss_run") and inc["state"] == "ongoing"
        if is_loss:
            group = losses.get((node, target, inc.get("ap_issue")), group)
        if group is None:
            group = {"start": onset(inc), "members": []}
            groups.append(group)
        if is_loss:
            losses[(node, target, inc.get("ap_issue"))] = group
        for k in keys:
            partitions[k] = group
        group["members"].append(inc)
    for group in groups:
        members = group["members"]
        root = max(members, key=lambda i: (severity_rank(i["severity"]), -i["opened_ts"]))
        group["root"] = root
        group["nodes"] = sorted({i["node"] for i in members})
        group["severity"] = severity_rank(root["severity"])
    return sorted(groups, key=lambda g: (-g["severity"], -g["start"]))
