"""Hub delivery rules. Live selection and historical preview share the same filters and calendar."""

from __future__ import annotations

import fnmatch
import math
import re
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import analyze, config, hubapi

WEEK = 7 * 86400
MAX_INCIDENTS = 5000
MAX_BEATS = 100000


class Invalid(ValueError):
    """Only these validation messages may be shown to an operator."""


def string(value, limit=120, required=False):
    if (not isinstance(value, str) or len(value) > limit or not value.isprintable()
            or (required and not value.strip())):
        raise Invalid(f"Use printable text up to {limit} characters.")
    return value.strip()


def integer(n, low, high):
    if type(n) is not int or not low <= n <= high:
        raise Invalid(f"Expected a whole number from {low} to {high}.")
    return n


def boolean(value):
    if type(value) is not bool:
        raise Invalid("Expected an on/off switch.")
    return value


def validate(data, available, preview=False):
    fields = {"name", "enabled", "site", "node", "kind", "label", "min_severity", "duration_s",
              "min_nodes", "comparison", "value", "days", "start", "end", "timezone", "targets"}
    if not isinstance(data, dict) or data.keys() - fields:
        raise Invalid("Unknown rule fields.")
    rule = {key: string(data.get(key, "")) for key in ("site", "node", "kind", "label")}
    rule.update(name=string(data.get("name", ""), 80, required=not preview),
                enabled=boolean(data.get("enabled", True)),
                min_severity=integer(data.get("min_severity", 2), 1, 4),
                duration_s=integer(data.get("duration_s", 0), 0, 30 * 86400),
                min_nodes=integer(data.get("min_nodes", 1), 1, 100000))
    comparison, value = data.get("comparison", ""), data.get("value")
    if comparison not in ("", ">", "<", ">=", "<="):
        raise Invalid("Choose a valid comparison.")
    if comparison and (type(value) not in (int, float) or not -1e15 < value < 1e15):
        raise Invalid("Enter a numeric peak threshold.")
    rule.update(comparison=comparison, value=value if comparison else None)
    days = data.get("days", list(range(7)))
    if not isinstance(days, list) or not 1 <= len(days) <= 7:
        raise Invalid("Choose at least one weekday.")
    rule["days"] = sorted({integer(d, 0, 6) for d in days})
    for key in ("start", "end"):
        stamp = data.get(key, "00:00")
        if not isinstance(stamp, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", stamp, re.ASCII):
            raise Invalid("Use 24-hour times (HH:MM).")
        rule[key] = stamp
    rule["timezone"] = string(data.get("timezone", "UTC"), 80, True)
    try:
        ZoneInfo(rule["timezone"])
    except (ValueError, ZoneInfoNotFoundError):
        raise Invalid("Choose an installed time zone such as Europe/Stockholm.") from None
    ids = data.get("targets", [])
    if not isinstance(ids, list) or (not ids and not preview) or len(ids) > 64:
        raise Invalid("Choose one or more integrations.")
    rule["targets"] = sorted({integer(i, 1, 2**63 - 1) for i in ids})
    if set(rule["targets"]) - set(available):
        raise Invalid("One of the selected integrations no longer exists.")
    return rule


def _windows(rule, since, until):
    """Half-open intervals in absolute time. Overnight windows belong to the start weekday."""
    if len(rule["days"]) == 7 and rule["start"] == rule["end"]:
        yield since, until
        return
    tz = ZoneInfo(rule["timezone"])
    day = datetime.fromtimestamp(since, tz).date() - timedelta(days=1)
    last = datetime.fromtimestamp(until, tz).date()
    start, end = (time.fromisoformat(rule[k]) for k in ("start", "end"))
    while day <= last:
        if day.weekday() in rule["days"]:
            left = datetime.combine(day, start, tz).timestamp()
            right = datetime.combine(day + timedelta(days=end <= start), end, tz).timestamp()
            if left < until and right > since:
                yield max(left, since), min(right, until)
        day += timedelta(days=1)


def scheduled(rule, now):
    return any(a <= now < b for a, b in _windows(rule, now, now + 1))


def _matches(rule, alert):
    if alert["severity"] < rule["min_severity"]:
        return False
    for field in ("site", "node", "kind", "label"):
        if rule[field] and not fnmatch.fnmatchcase(alert.get(field) or "", rule[field]):
            return False
    op, n, val = rule["comparison"], rule["value"], alert.get("worst_value")
    if not op:
        return True
    if not isinstance(val, (float, int)) or not math.isfinite(val):
        return False
    return {">": val > n, "<": val < n, ">=": val >= n, "<=": val <= n}[op]


def _site(alert):
    # Unlabelled nodes cannot establish that they share a site.
    return (alert.get("site") or "", "" if alert.get("site") else alert["node"])


def select(rule, alerts, now):
    """Count distinct nodes after all individual filters, before cooldown or grouping."""
    if not scheduled(rule, now):
        return []
    matches = [a for a in alerts if _matches(rule, a) and now - a["since"] >= rule["duration_s"]]
    nodes = defaultdict(set)
    for a in matches:
        nodes[_site(a)].add(a["node"])
    return [a for a in matches if len(nodes[_site(a)]) >= rule["min_nodes"]]


def _health(conn, since, now, snapshot):
    """Reconstruct contact and missing-check intervals from retained heartbeats."""
    cols = "ts,interval_s,probe_faults,coalesce(signal_drops_interval,signal_drops,0),signals"
    beats = defaultdict(list)
    for node, *beat in conn.execute(
        f"SELECT node,{cols} FROM heartbeats WHERE ts BETWEEN ? AND ? ORDER BY ts DESC,id DESC LIMIT ?",
        (since, now, MAX_BEATS + 1),
    ):
        beats[node].append(beat)
    truncated = sum(map(len, beats.values())) > MAX_BEATS
    spans = []
    for node, row in snapshot.items():
        past = conn.execute(f"SELECT {cols} FROM heartbeats WHERE node=? AND ts<? "
                            "ORDER BY ts DESC,id DESC LIMIT 1", (node, since)).fetchone()
        series = list(reversed(beats[node]))
        if past and not truncated:
            series.insert(0, past)
        missing = None
        for j, (ts, interval, faults, drops, signals) in enumerate(series):
            end = series[j + 1][0] if j + 1 < len(series) else now + 0.001
            stale = ts + (interval or config.HEARTBEAT_INTERVAL) * hubapi.STALE_AFTER
            if faults or drops or signals == 0:
                if missing is None:
                    missing = ts
                if end > since:
                    if spans and spans[-1]["key"] == f"coverage:{node}:{missing}":
                        spans[-1]["until"] = min(end, stale)
                    else:
                        spans.append(dict(key=f"coverage:{node}:{missing}", node=node, site=row["site"],
                                          kind="coverage", label=row["site"] or "-", severity=3,
                                          since=missing, until=min(end, stale)))
            else:
                missing = None
            if end > stale and end > since:
                missing = None
                spans.append(dict(key=f"silent:{node}:{ts}", node=node, site=row["site"],
                                  kind="contact", label=row["site"] or "-", severity=4, since=stale, until=end))
    return spans, truncated


def _spans(conn, rule, since, now):
    snapshot = hubapi._snapshot(conn, now)
    pattern = rule["kind"] or "*"
    spans, truncated = [], False
    if any(fnmatch.fnmatchcase(k, pattern) for k in ("contact", "coverage")):
        spans, truncated = _health(conn, since, now, snapshot)
    if pattern not in ("contact", "coverage"):
        rows = hubapi._selected(conn, since, now, limit=MAX_INCIDENTS + 1)
        truncated |= len(rows) > MAX_INCIDENTS
        for i in rows[:MAX_INCIDENTS]:
            row = snapshot.get(i["node"], {})
            end = now + 0.001
            if row.get("liveness") != "live" and i["ended_ts"] is None:
                hb = row.get("heartbeat") or {}
                end = hb.get("ts", 0) + (hb.get("interval_s") or config.HEARTBEAT_INTERVAL) * hubapi.STALE_AFTER
            opened = i["opened_ts"]
            for t in i["transitions"]:
                if t["transition"] in ("close", "expired", "stale"):
                    if opened is not None:
                        spans.append(_incident(i, row, opened, t["ts"]))
                    opened = None
                elif opened is None:
                    opened = t["ts"]
            if opened is not None:
                spans.append(_incident(i, row, opened, end))
    return spans, truncated


def _incident(i, row, opened, end):
    return dict(key=i["uid"], uid=i["uid"], node=i["node"], site=row.get("site", ""),
                kind=i["signal"], label=i["entity"] or "-", severity=analyze.severity_rank(i["severity"]),
                since=opened, until=end, worst_value=i["worst_value"])


def preview(conn, rule, now):
    """One match per occurrence. Sweep overlapping intervals rather than sampling every minute."""
    since = now - WEEK
    spans, truncated = _spans(conn, rule, since, now)
    windows = list(_windows(rule, since, now + 0.001))
    by_site = defaultdict(list)
    for j, a in enumerate(spans):
        if not _matches(rule, a):
            continue
        for left, right in windows:
            start = max(left, a["since"] + rule["duration_s"])
            end = min(right, a["until"])
            if start < end:
                by_site[_site(a)].extend(((start, 1, j), (end, -1, j)))
    found = {}
    for events in by_site.values():
        nodes, waiting = Counter(), set()
        for stamp, delta, j in sorted(events):
            node = spans[j]["node"]
            nodes[node] += delta
            if not nodes[node]:
                del nodes[node]
            if delta < 0:
                waiting.discard(j)
                continue
            waiting.add(j)
            if len(nodes) >= rule["min_nodes"]:
                for k in waiting:
                    a = spans[k]
                    found.setdefault(a["key"], {**a, "matched_ts": stamp})
                waiting.clear()
    matches = sorted(found.values(), key=lambda a: a["matched_ts"], reverse=True)
    return dict(since=since, until=now, count=len(matches), matches=matches[:50], truncated=truncated)
