"""Passive Linux Wi-Fi observations, bounded summaries and active-link incidents.

The adapter strips network identifiers. Only the heartbeat summary and ordinary
incident evidence can reach disk. Durations use the monotonic clock throughout.
"""

import math
import statistics
import time
from collections import deque
from dataclasses import dataclass

from .. import adapters, config, incidents, signals
from . import ping

WINDOW_S = 300
MAX_EVENTS = 12
_COUNTERS = ("tx_packets", "retries", "failed")


@dataclass(slots=True)
class _Sample:
    mono: float
    link: dict
    active: bool | None
    delta: dict | None = None
    swing: bool = False
    event: dict | None = None
    outage: tuple[float, str] | None = None  # first disconnected sample and previous AP
    reasons: tuple[str, ...] = ()


# One observation per interval, plus room for first/last samples and scheduler jitter.
# Even a very long custom heartbeat cannot grow this without bound.
_history: deque[_Sample] = deque(maxlen=min(
    360, 3 + math.ceil(max(WINDOW_S, config.HEARTBEAT_INTERVAL) / config.WIFI_INTERVAL)))


def _gateway_loss(iface: str, mono: float) -> float | None:
    route, gateway = ping.last_path()
    if iface != route or not gateway:
        return None
    ring = signals.ring("ping.loss", gateway)
    last = ring.last() if ring else None
    if last and last[1] >= ping.path_since() and 0 <= mono - last[1] <= 15:
        return last[2]
    return None


def _transition(row: _Sample, prev: _Sample, wall: float) -> None:
    old, new = prev.link, row.link
    before, after = old.get("ap"), new.get("ap")
    active = row.active
    gap = None
    if new["state"] == "disconnected":
        if not before:
            row.outage = prev.outage
            return
        kind = "disconnect"
        active = prev.active
        row.outage = row.mono, before
    elif new["state"] != "connected":
        return
    elif prev.outage:
        kind = "reconnect"
        if active is None:
            active = prev.active
        started, before = prev.outage
        gap = round(row.mono - started, 1)
    elif before and before != after:
        kind = "roam"
        if active != prev.active:
            active = None
    elif before and prev.active == row.active:
        # A driver reset or association change starts a fresh counter baseline.
        if old.get("rssi") is not None and new.get("rssi") is not None:
            row.swing = abs(new["rssi"] - old["rssi"]) >= 12
        delta = {k: new[k] - old[k] for k in _COUNTERS if old.get(k) is not None and new.get(k) is not None}
        if "tx_packets" in delta and min(delta.values()) >= 0:
            row.delta = delta
        return
    else:
        return
    row.event = {"ts": round(wall, 3), "kind": kind, "from": before, "to": after, "active": active,
                 "gap_s": gap, "gateway_loss": _gateway_loss(new["iface"], row.mono)}


def _totals(rows: list[_Sample]) -> dict:
    # Never divide retries from just a few intervals by packets from all of them.
    pairs = [r.delta for r in rows if r.delta is not None]
    return {k: sum(d[k] for d in pairs) if pairs and all(k in d for d in pairs) else None for k in _COUNTERS}


def _instability(last: _Sample) -> dict:
    """Count active observations since the last path change or observation gap."""
    rows = []
    for r in reversed(_history):
        if (last.mono - r.mono >= WINDOW_S or r.link.get("iface") != last.link.get("iface")
                or r.active is False or r.link["state"] not in ("connected", "disconnected")
                or (rows and rows[-1].mono - r.mono > 2.5 * config.WIFI_INTERVAL)):
            break
        if r.active:
            rows.append(r)
    reasons = {}
    swings = sum(r.swing for r in rows)
    disconnects = sum(1 for r in rows if r.event and r.event["active"] and r.event["kind"] == "disconnect")
    if swings >= 3:
        reasons["swings"] = swings
    if disconnects >= 2:
        reasons["disconnects"] = disconnects
    counts = _totals(rows)
    packets = counts["tx_packets"]
    if packets and packets >= 100:
        # Retries per 100 packets can exceed 100. This is not a packet loss percentage.
        for key, threshold, reason in (("retries", 30, "retries"), ("failed", 5, "failures")):
            if counts[key] is None:
                continue
            per_100 = counts[key] * 100 / packets
            if per_100 >= threshold:
                reasons[reason] = round(per_100, 1)
    return reasons


def collect(conn) -> None:
    route, _ = ping.last_path()
    link = adapters.wifi_probe(route) if config.WIFI_ENABLED else {"state": "disabled"}
    wall, mono = time.time(), time.monotonic()
    iface = link.get("iface")
    prev = _history[-1] if _history else None
    if prev and (prev.link.get("iface") != iface or not 0 < mono - prev.mono <= 2.5 * config.WIFI_INTERVAL):
        # A long scheduler pause or an adapter change breaks both detector holds.
        if prev.active:
            for name in ("wifi.rssi", "wifi.unstable"):
                incidents.evaluate(conn, name, "", None, wall)
        prev = None
    active = iface == route if iface and route else None
    # Dropping the wireless link can also remove its route. Do not lose that outage
    # or promote an unrelated standby radio to the active path.
    if active is None and link["state"] == "disconnected" and prev and prev.active:
        active = True
    row = _Sample(mono, link, active)
    if prev:
        _transition(row, prev, wall)
    _history.append(row)
    error = link.get("reason") if link["state"] == "unavailable" else None
    signals.report_probe("wifi", error)
    reasons = _instability(row) if active and link["state"] in ("connected", "disconnected") else {}
    row.reasons = tuple(reasons)
    # A missing signal or inactive interface can neither trigger nor clear an alert.
    rssi = link.get("rssi") if active else None
    unstable = 1 if reasons else (0 if rssi is not None else None)
    incidents.evaluate(conn, "wifi.rssi", "", rssi, wall)
    context = tuple(("wifi." + name, "", value) for name, value in reasons.items())
    incidents.evaluate(conn, "wifi.unstable", "", unstable, wall, context=context)


def _counts(events: list[dict]) -> dict:
    kinds = [event["kind"] for event in events]
    return {kind + "s": kinds.count(kind) for kind in ("roam", "disconnect", "reconnect")}


def summary(since: float, mono: float) -> dict | None:
    """Read the interval without consuming events until the heartbeat commit succeeds."""
    if not _history:
        return None
    last = _history[-1]
    stale = not 0 <= mono - last.mono <= 2.5 * config.WIFI_INTERVAL
    link = {"state": "unavailable", "reason": "stale"} if stale else last.link
    interval = [r for r in _history if since < r.mono <= mono]
    events = [r.event for r in interval if r.event]
    if link["state"] in ("disabled", "absent") and not events:
        return {"state": link["state"]}
    # Preserve the event timeline, but a spare radio cannot pollute the active summary.
    rows = [r for r in interval if r.link.get("iface") == last.link.get("iface") and r.active == last.active]
    counts = _counts([r.event for r in interval if r.event and r.event["active"] == last.active
                      and r.link.get("iface") == last.link.get("iface")])
    result = {k: link.get(k) for k in ("state", "iface", "ap", "freq_mhz", "rssi", "tx_mbps", "noise_dbm")}
    if (last.active is True and link.get("ap_group") and link["state"] == "connected" and not counts["roams"]
            and all(not r.link.get("ap") or r.link["ap"] == link.get("ap") for r in rows)):
        # An interval containing a roam cannot place a fault on one radio.
        result["ap_group"] = link["ap_group"]
    totals = _counts(events)
    if totals != counts:
        result["event_totals"] = totals
    if link.get("reason"):
        result["reason"] = link["reason"]
    for field, name in (("rssi", "rssi"), ("tx_mbps", "tx")):
        values = [r.link[field] for r in rows if r.link.get(field) is not None]
        result[name + "_min"] = min(values, default=None)
        result[name + "_med"] = statistics.median(values) if values else None
        result[name + "_max"] = max(values, default=None)
        if field == "rssi":
            result["rssi_samples"] = len(values)
            result["weak"] = sum(v < -75 for v in values)
    reasons = () if stale else last.reasons
    return {
        **result, **_totals(rows), "active": None if stale else last.active,
        "samples": len(rows), "connected": sum(r.link["state"] == "connected" for r in rows),
        **counts,
        "unstable": bool(reasons), "unstable_reasons": list(reasons), "events": events[-MAX_EVENTS:],
    }
