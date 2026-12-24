"""Wi-Fi fleet diagnostics and bounded history over existing heartbeat rows.

The gateway/target data can only describe the wireless link when the route
actually used it. Missing measurements are unknown, including silent nodes.
"""

from __future__ import annotations

import json
import math
import re
import statistics
import time
from collections import defaultdict, deque

from . import band_status, config, hubapi, query


def _object(raw):
    if not isinstance(raw, str) or len(raw) > 16384:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _number(value, low=0, high=1e12):
    if type(value) in (float, int) and low <= value <= high:
        return value
    return None


def _count(value):
    return value if type(value) is int and 0 <= value <= 10**12 else None


def _ap(value):
    return value if isinstance(value, str) and re.fullmatch(r"AP-[a-fA-F0-9]{10}", value) else None


def _band(freq):
    if freq is None:
        return None
    if 2400 <= freq < 2500:
        return "2.4 GHz"
    if 4900 <= freq < 5925:
        return "5 GHz"
    if 5925 <= freq <= 7125:
        return "6 GHz"
    if 57000 <= freq <= 71000:
        return "60 GHz"
    return None


def _mode(w, route):
    iface = w.get("iface")
    # A heartbeat can fall between a ping path change and the next radio poll.
    # In that case the signal and loss describe different links.
    if route and route == iface and "active" in w and w["active"] is not True:
        return "unknown"
    if iface and (route == iface or (not route and w.get("active") is True)):
        return "wifi"
    if route and iface and route != iface and w.get("state") == "connected":
        return "standby"
    if route and route.lower().startswith(("en", "eth", "bond")):
        return "ethernet"
    return "unknown"


def _observed(w):
    """The last poll can fail even when the interval has valid earlier samples."""
    state = w.get("state")
    if state in ("connected", "disconnected"):
        return True
    return state == "unavailable" and bool(_count(w.get("rssi_samples")) or _count(w.get("disconnects")))


def _both_lossy(gateway, external):
    return (_number(gateway, 0, 100) or 0) >= 5 and (_number(external, 0, 100) or 0) >= 5


def _diagnose(row):
    """Offer a likely next check. ICMP alone cannot identify radio interference."""
    mode, state, rssi = row["mode"], row["state"], row["rssi"]
    if row["liveness"] != "live":
        return "unknown", "No recent report. The last reading may be out of date."
    if mode == "router":
        if rssi is None:
            return "unknown", "No client signal readings from this access point."
        if row.get("weak"):
            return "fair", "Some clients have weak reception. Check coverage around the access point."
        return ("good" if rssi >= -67 else "fair"), "Access point view. Signal is averaged across measured clients."
    if mode == "standby":
        return "unknown", "Wi-Fi is on standby. The ping measurements use a different interface."
    if state == "disabled":
        return "unknown", "Wi-Fi monitoring is disabled."
    if state == "unavailable":
        return "unknown", "No Wi-Fi measurement. Check iw, the driver and the service account."
    if mode == "ethernet":
        return "unknown", "Traffic uses Ethernet."
    if state == "absent":
        return "unknown", "No wireless adapter detected."
    if state == "disconnected":
        if mode == "wifi":
            return "poor", "Wi-Fi disconnected. Check access point availability and authentication."
        return "unknown", "No Wi-Fi association. The active route is unknown."
    if state != "connected":
        return "unknown", "No Wi-Fi report yet. Check the agent version and probe status."
    if mode != "wifi":
        return "unknown", "Wi-Fi is associated but the traffic path is unknown."
    gateway, external = row["gateway_loss"], row["internet_loss"]
    if rssi is not None and rssi < -75:
        return "poor", "Weak reception. Check coverage and antenna placement."
    if row.get("disconnects") or "disconnects" in row["unstable_reasons"]:
        return "poor", "Connection dropped. Review the event times and access point changes."
    if row["unstable"]:
        if {"retries", "failures"}.intersection(row["unstable_reasons"]):
            return "poor", "Frequent retries or failed transmissions. Check interference and channel load."
        return "poor", "Unstable signal. Check roaming and changes in radio coverage."
    if row.get("gateway_icmp") == "filtered" and external is not None:
        if external >= 5:
            return "fair", "External loss. The gateway normally ignores ping. Check another external target."
        return ("good" if rssi is not None and rssi >= -67 else "fair"), "ICMP filtered / unsupported. External traffic gets through."
    if _both_lossy(gateway, external):
        return "poor", "Loss to both gateway and target. Check Wi-Fi contention and the local network first."
    if rssi is None:
        return "unknown", "Connected without an RSSI reading. Check the wireless driver."
    quality = "good" if rssi >= -67 else "fair"
    if gateway is not None and gateway >= 5:
        if external is not None:
            return quality, "Only the gateway shows substantial loss. It may limit ping replies."
        return "fair", "Gateway loss without a target measurement. Check the local link and ICMP policy."
    if external is not None and external >= 5:
        if gateway is not None:
            return quality, "Gateway is responding. Check the upstream connection or the external target."
        return quality, "External loss with no gateway measurement. The cause is unclear."
    if (row["gateway_late"] or 0) >= 10:
        return "fair", "Frequent late gateway replies. Check access point load and local contention."
    if quality == "fair":
        return quality, "Limited signal margin. Watch for dips and retransmissions."
    if gateway is None or external is None:
        return quality, "Good reception. Path measurements are incomplete."
    return quality, "Good reception with no substantial packet loss."


def _row(snapshot):
    h = snapshot["heartbeat"] or {}
    w = _object(h.get("wifi_json"))
    router = _object(h.get("router_json"))
    iface = w.get("iface")
    route = h.get("ping_iface")
    mode = "router" if router else _mode(w, route)
    state = w.get("state")
    if state not in ("connected", "disconnected", "disabled", "unavailable", "absent"):
        state = "unknown"
    row = {k: snapshot[k] for k in ("node", "site", "liveness")}
    row.update(ts=h.get("ts"), mode=mode, state=state, ping_iface=route,
               gateway_icmp=h.get("ping_gateway_icmp") if mode == "wifi" else None,
               iface=iface if isinstance(iface, str) else None, ap=_ap(w.get("ap")),
               freq_mhz=_number(w.get("freq_mhz"), 1, 100000), unstable=w.get("unstable") is True,
               reason=w["reason"][:80] if isinstance(w.get("reason"), str) else None)
    row["band"] = _band(row["freq_mhz"])
    if not router and (adaptive := band_status.sanitize(w.get("adaptive"))):
        row["adaptive"] = adaptive
    reasons = w.get("unstable_reasons")
    row["unstable_reasons"] = [s for s in ("swings", "disconnects", "retries", "failures")
                               if isinstance(reasons, list) and s in reasons]
    for key in ("rssi", "rssi_min", "rssi_med", "rssi_max", "noise_dbm"):
        row[key] = _number(w.get(key), -128, -1)
    for key in ("tx_mbps", "tx_min", "tx_med", "tx_max"):
        row[key] = _number(w.get(key), 0, 1000000)
    for key in ("retries", "failed", "tx_packets", "samples", "connected", "rssi_samples",
                "weak", "roams", "disconnects", "reconnects"):
        row[key] = _count(w.get(key))
    if router:
        row.update(clients=_count(router.get("wifi_clients")), measured=_count(router.get("wifi_measured")),
                   weak=_count(router.get("wifi_weak")), rssi=_number(router.get("wifi_rssi_dbm"), -128, -1),
                   rssi_min=_number(router.get("wifi_rssi_min_dbm"), -128, -1))
    for k, field in (("gateway_loss", "ping_gateway_loss_pct"), ("internet_loss", "ping_loss_pct"),
                     ("gateway_late", "ping_gateway_late_pct")):
        row[k] = _number(h.get(field), 0, 100) if mode == "wifi" and route == iface and iface else None
    row["quality"], row["diagnosis"] = _diagnose(row)
    return row


def _pct(n, total):
    return round(100 * min(n, total) / total, 1) if total else None


def _rank_totals(conn, icmp, start, end, *, inclusive=False):
    """Keep the original site until the current overrides are known."""
    groups = {}
    upper = "<=" if inclusive else "<"
    sql = f"""SELECT node,site,ping_iface,wifi_json,ping_gateway_loss_pct,ping_loss_pct,{icmp}
              FROM heartbeats WHERE ts>=? AND ts{upper}? AND wifi_json IS NOT NULL"""
    for node, site, route, raw, gateway, external, mode in conn.execute(sql, (start, end)):
        w = _object(raw)
        if _mode(w, route) != "wifi" or not _observed(w):
            continue
        median = _number(w.get("rssi_med"), -128, -1)
        disconnected = w.get("state") == "disconnected"
        drops = _count(w.get("disconnects")) or 0
        affected = (disconnected or drops > 0 or w.get("unstable") is True
                    or (median is not None and median < -75)
                    or (bool(route) and mode != "filtered" and _both_lossy(gateway, external)))
        if median is None and not affected:
            continue
        key = (node, site)
        if key not in groups:
            groups[key] = dict(windows=0, bad=0, weak=0, samples=0, disconnects=0, roams=0)
        g = groups[key]
        g["windows"] += 1
        g["bad"] += int(affected)
        g["weak"] += _count(w.get("weak")) or 0
        g["samples"] += _count(w.get("rssi_samples")) or 0
        g["disconnects"] += drops
        g["roams"] += _count(w.get("roams")) or 0
    return groups


class RankCache:
    """Per-reader site totals for at most 48 complete half-hours. No raw JSON.

    The hub serializes calls on one WAL snapshot per response. Heartbeats are
    append-only except for retention. Counting all rows and checking the newest
    local ID uses the covering timestamp index and detects backfills and purges.
    """

    _SPAN = 1800
    _MAX_GROUPS = 512

    def __init__(self):
        self._conn = None
        self._buckets = {}

    def totals(self, conn, icmp, since, now):
        previous = self._buckets if self._conn is conn else {}
        buckets = {}
        # A prune can free the highest rowid for immediate reuse. If retention
        # reaches inside the last day, never cache a bucket eligible for pruning.
        keep = config.HUB_RETENTION_DAYS
        floor = now - 86400 * keep if 0 < keep < 1 else since
        start = min(now, math.ceil(floor / self._SPAN) * self._SPAN)
        if start > since:
            yield _rank_totals(conn, icmp, since, start)
        while start + self._SPAN <= now:
            end = start + self._SPAN
            stamp = conn.execute("SELECT COUNT(*),MAX(id) FROM heartbeats WHERE ts>=? AND ts<?",
                                 (start, end)).fetchone()
            old = previous.get(start)
            if old and old[0] == stamp:
                totals = old[1]
            else:
                totals = _rank_totals(conn, icmp, start, end) if stamp[0] else {}
            # Unusual cardinalities or oversized labels still count in the
            # response but must not pin unbounded client data between polls.
            if len(totals) <= self._MAX_GROUPS and all(len(n or "") <= 255 and len(s or "") <= 255 for n, s in totals):
                buckets[start] = stamp, totals
            yield totals
            start = end
        # Half-open buckets above. Include a reading exactly at 'now' once.
        yield _rank_totals(conn, icmp, start, now, inclusive=True)
        self._conn, self._buckets = conn, buckets


def _rank_sites(conn, since, now, snapshot, cache=None):
    """Apply hub assignments to the full window, otherwise keep each reported site."""
    columns = query._heartbeat_cols(conn)
    if "wifi_json" not in columns:
        return []
    icmp = "ping_gateway_icmp" if "ping_gateway_icmp" in columns else "NULL"
    chunks = (cache.totals(conn, icmp, since, now) if cache else
              (_rank_totals(conn, icmp, since, now, inclusive=True),))
    groups = {}
    for totals in chunks:
        for (node, site), counts in totals.items():
            override = snapshot.get(node, {}).get("site_override")
            key = (site if override is None else override) or node
            if key not in groups:
                groups[key] = dict(site=key, nodes=set(), **dict.fromkeys(counts, 0))
            g = groups[key]
            g["nodes"].add(node)
            for name, value in counts.items():
                g[name] += value
    for g in groups.values():
        g["nodes"] = len(g["nodes"])
        g["bad_pct"] = _pct(g.pop("bad"), g["windows"])
        g["weak_pct"] = _pct(g.pop("weak"), g.pop("samples"))
    return sorted(groups.values(), key=lambda s: (-s["bad_pct"], -s["disconnects"], -s["windows"], s["site"]))


def overview(conn, now=None, *, cache: RankCache | None = None):
    now = time.time() if now is None else now
    since = now - 86400
    snapshot = hubapi._snapshot(conn, now)
    rows = [_row(s) for s in snapshot.values()]
    order = {"poor": 0, "fair": 1, "unknown": 2, "good": 3}
    rows.sort(key=lambda r: (r["mode"] != "wifi", order[r["quality"]], r["rssi"] or 0, r["node"]))
    return {"now": now, "since": since, "nodes": rows, "sites": _rank_sites(conn, since, now, snapshot, cache)}


def _events(w, since, now):
    events = w.get("events")
    if not isinstance(events, list):
        return
    for event in events[-12:]:
        if not isinstance(event, dict) or event.get("kind") not in ("roam", "disconnect", "reconnect"):
            continue
        ts = _number(event.get("ts"), since, now)
        if ts is not None:
            yield {"kind": event["kind"], "ts": ts, "from": _ap(event.get("from")), "to": _ap(event.get("to")),
                   "active": event.get("active") if isinstance(event.get("active"), bool) else None,
                   "gap_s": _number(event.get("gap_s")), "gateway_loss": _number(event.get("gateway_loss"), 0, 100)}


def _point(ts, windows, columns):
    point = {"ts": ts, "windows": windows}
    for key, aggregate in (("rssi_min", min), ("rssi_med", statistics.median), ("rssi_max", max),
                           ("tx_min", min), ("tx_med", statistics.median), ("tx_max", max),
                           ("gateway_loss", statistics.fmean), ("internet_loss", statistics.fmean)):
        values = columns.get(key)
        point[key] = round(aggregate(values), 2) if values else None
    return point


def _window_values(raw, router_raw, route, gateway, internet):
    if router_raw:
        r = _object(router_raw)
        if not r:
            return {}, {}
        # The AP reports aggregate client reception. Its ping data is on the WAN.
        return {"rssi_samples": r.get("wifi_measured"), "weak": r.get("wifi_weak")}, {
            "rssi_med": _number(r.get("wifi_rssi_dbm"), -128, -1),
            "rssi_min": _number(r.get("wifi_rssi_min_dbm"), -128, -1),
        }
    w = _object(raw)
    if not _observed(w):
        return (w if w.get("events") else {}), {}
    values = {k: _number(w.get(k), -128, -1) for k in ("rssi_min", "rssi_med", "rssi_max")}
    values.update({k: _number(w.get(k), 0, 1000000) for k in ("tx_min", "tx_med", "tx_max")})
    if route and _mode(w, route) == "wifi":
        values["gateway_loss"] = _number(gateway, 0, 100)
        values["internet_loss"] = _number(internet, 0, 100)
    return w, values


def history(conn, node, hours=24, now=None):
    """Stream one indexed node range. Keep a single bucket and the last 100 transitions."""
    now = time.time() if now is None else now
    hours, bucket = next((h, b) for h, b in ((24, 300), (168, 3600), (720, 14400)) if h >= min(720, hours))
    since = now - hours * 3600
    count = hours * 3600 // bucket
    snap = hubapi._snapshot(conn, now).get(node)
    if snap is None:
        return None
    available = query._heartbeat_cols(conn)
    fields = ("wifi_json", "router_json", "ping_iface", "ping_gateway_loss_pct", "ping_loss_pct")
    selected = ",".join(k if k in available else "NULL" for k in fields)
    sql = f"""SELECT ts,{selected} FROM heartbeats
              WHERE node=? AND ts BETWEEN ? AND ? ORDER BY ts,id"""
    points, columns, events = [], defaultdict(list), deque(maxlen=100)
    totals = dict(windows=0, disconnects=0, reconnects=0, roams=0)
    weak = samples = windows = 0
    for ts, *raw in conn.execute(sql, (node, since, now)):
        index = min(int((ts - since) // bucket), count - 1)
        while len(points) < index:
            points.append(_point(since + len(points) * bucket, windows, columns))
            columns.clear()
            windows = 0
        w, values = _window_values(*raw)
        if not w:
            continue
        for key, value in values.items():
            if value is not None:
                columns[key].append(value)
        if values:
            windows += 1
            totals["windows"] += 1
        counts = w.get("event_totals") if isinstance(w.get("event_totals"), dict) else w
        for key in ("disconnects", "reconnects", "roams"):
            totals[key] += _count(counts.get(key)) or 0
        weak += _count(w.get("weak")) or 0
        samples += _count(w.get("rssi_samples")) or 0
        events.extend(_events(w, since, now))
    while len(points) < count:
        points.append(_point(since + len(points) * bucket, windows, columns))
        columns.clear()
        windows = 0
    totals["weak_pct"] = _pct(weak, samples)
    return {"now": now, "since": since, "bucket_s": bucket, "row": _row(snap), "points": points,
            "events": sorted(events, key=lambda e: e["ts"], reverse=True), "totals": totals}
