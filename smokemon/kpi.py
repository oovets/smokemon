"""Hub-only heartbeat rollups. One compact row per node and time bucket.

A background pass follows the hub's local heartbeat IDs, never the source
clock. Deduplication happens before that point. A late report can therefore
add to a sealed hour or day without rescanning or replacing earlier totals.
The archive is independent of the raw rows used by replay and diagnostics.
"""

from __future__ import annotations

import json
import math
import time
from collections import defaultdict

from . import config
from .probes import hardware

_DAY = 86400
_TIERS = ((300, 7), (3600, 90), (_DAY, 365))
# Store a separate count per mean. An absent sensor neither contributes zero
# nor changes the weight of an already aggregated interval.
_MEANS = ("loss", "rtt", "late", "gateway_loss", "cpu", "avg_temp", "gpu", "power", "fan", "cpu_mhz", "gpu_mhz")
_SUMS = ("heartbeats", "drops", "roams", "disconnects", *_MEANS, *(f"n_{k}" for k in _MEANS))
_LOW = ("first_ts", "rssi")
_HIGH = ("last_ts", "temp", "max_cpu", "disk", "mem", "db", "uptime", "cpu_temp", "gpu_temp")
_FIELDS = (*_LOW, *_HIGH, *_SUMS)
_NAMES = ",".join(_FIELDS)
_INPUT = (
    "id", "node", "ts", "ping_loss_pct", "ping_rtt_ms", "ping_late_pct", "ping_gateway_loss_pct", "cpu_pct",
    "temp_c", "disk_used_pct", "mem_used_pct", "db_mb", "signal_drops_interval", "agent_uptime_s", "ping_iface",
    "wifi_json", "hardware_json",
)


def _merge_sql(k):
    # SQLite's two-argument min/max propagate NULL. A missing reading should
    # only be NULL when neither side has one.
    a, b = f"kpi_buckets.{k}", f"excluded.{k}"
    op = f"min({a},{b})" if k in _LOW else f"max({a},{b})" if k in _HIGH else f"{a}+{b}"
    return f"{k}=coalesce({op},{a},{b})"


_UPSERT = f"""INSERT INTO kpi_buckets(node,span,stamp,{_NAMES}) VALUES({','.join('?' for _ in range(3 + len(_FIELDS)))})
              ON CONFLICT(node,span,stamp) DO UPDATE SET {','.join(_merge_sql(k) for k in _FIELDS)}"""


def install(conn):
    """O(1) installation. Maintenance backfills pre-existing reports in bounded batches."""
    conn.executescript(f"""
        CREATE TABLE IF NOT EXISTS kpi_buckets (
          node TEXT NOT NULL, span INTEGER NOT NULL, stamp INTEGER NOT NULL,
          {','.join(k + ' NUMERIC' for k in _FIELDS)},
          PRIMARY KEY(node,span,stamp)
        ) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS ix_kpi_age ON kpi_buckets(span,stamp);
        CREATE TABLE IF NOT EXISTS kpi_cursor (id INTEGER PRIMARY KEY CHECK(id=1), through_id INTEGER NOT NULL);
        INSERT OR IGNORE INTO kpi_cursor VALUES(1,0);
        -- Hub IDs can be reused after pruning the highest local ID. Rewind
        -- only to its predecessor, never past another projected heartbeat.
        CREATE TRIGGER IF NOT EXISTS kpi_deleted AFTER DELETE ON heartbeats
        WHEN OLD.id=(SELECT through_id FROM kpi_cursor WHERE id=1) BEGIN
          UPDATE kpi_cursor SET through_id=coalesce((SELECT max(id) FROM heartbeats WHERE id<OLD.id),0) WHERE id=1;
        END;
    """)


def _columns(conn):
    names = {r[1] for r in conn.execute("PRAGMA table_info(heartbeats)")}
    # Do not materialize oversized JSON strings during a batch backfill.
    guarded = {k: f"CASE WHEN length({k})<={limit} THEN {k} END"
               for k, limit in (("wifi_json", 16384), ("hardware_json", 4096))}
    return ",".join(guarded.get(k, k) if k in names else "NULL" for k in _INPUT)


def _cursor(conn):
    return conn.execute("SELECT through_id FROM kpi_cursor WHERE id=1").fetchone()[0]


def _number(value, low=0, high=1e12):
    if type(value) in (float, int) and low <= value <= high:
        return value
    return None


def _sample(row):
    h = dict(zip(_INPUT, row))
    hw = hardware.normalize(h["hardware_json"])
    raw = h["wifi_json"]
    try:
        w = json.loads(raw) if isinstance(raw, str) and len(raw) <= 16384 else None
    except (ValueError, RecursionError):
        w = None
    if not isinstance(w, dict) or w.get("active") is not True or (h["ping_iface"] and w.get("iface") != h["ping_iface"]):
        w = {}
    stats = dict(
        first_ts=h["ts"], last_ts=h["ts"], heartbeats=1,
        loss=_number(h["ping_loss_pct"], 0, 100), late=_number(h["ping_late_pct"], 0, 100),
        rtt=_number(h["ping_rtt_ms"]), gateway_loss=_number(h["ping_gateway_loss_pct"], 0, 100),
        cpu=_number(h["cpu_pct"], 0, 100), temp=_number(h["temp_c"], -60, 200),
        mem=_number(h["mem_used_pct"], 0, 100), disk=_number(h["disk_used_pct"], 0, 100),
        db=_number(h["db_mb"]), drops=_number(h["signal_drops_interval"]), uptime=_number(h["agent_uptime_s"]),
        rssi=_number(w.get("rssi_min"), -128, -1) or _number(w.get("rssi"), -128, -1),
        roams=_number(w.get("roams")), disconnects=_number(w.get("disconnects")),
        cpu_temp=hw.get("cpu_temp_c"), gpu_temp=hw.get("gpu_temp_c"), gpu=hw.get("gpu_pct"),
        power=hw.get("power_w"), fan=hw.get("fan_rpm"), cpu_mhz=hw.get("cpu_mhz"), gpu_mhz=hw.get("gpu_mhz"),
    )
    stats["avg_temp"], stats["max_cpu"] = stats["temp"], stats["cpu"]
    stats.update((f"n_{k}", 1) for k in _MEANS if stats[k] is not None)
    return stats


def _combine(dest, values):
    for k, v in values.items():
        if v is None:
            continue
        if dest.get(k) is None:
            dest[k] = v
        elif k in _LOW:
            dest[k] = min(dest[k], v)
        elif k in _HIGH:
            dest[k] = max(dest[k], v)
        else:
            dest[k] += v


def _write(conn, groups):
    conn.executemany(_UPSERT, ((*key, *(stats.get(k) for k in _FIELDS)) for key, stats in groups.items()))


def _record(conn, rows, now):
    groups = defaultdict(dict)
    for row in rows:
        _, node, ts = row[:3]
        if not node or _number(ts, 0, 253402300799) is None:
            continue
        for span, days in _TIERS:
            stamp = int(ts) // span * span
            if stamp + span > now - days * _DAY:
                _combine(groups[node, span, stamp], _sample(row))
                break
    _write(conn, groups)


def preserve(conn, ids, now):
    """Project pending deletions in the raw pruner's transaction, including late arrivals."""
    done = _cursor(conn)
    pending = [i for i in ids if i > done]
    if not pending:
        return
    cols = _columns(conn)
    for i in range(0, len(pending), 500):
        batch = pending[i:i + 500]
        _record(conn, conn.execute(f"SELECT {cols} FROM heartbeats WHERE id IN ({','.join('?' * len(batch))})", batch), now)


def maintain(conn, now=None, batch_size=None):
    """Advance the cursor and roll whole expired buckets forward in one transaction."""
    now = time.time() if now is None else now
    limit = max(1, min(2000, config.HUB_PRUNE_BATCH if batch_size is None else batch_size))
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(f"SELECT {_columns(conn)} FROM heartbeats WHERE id>? ORDER BY id LIMIT ?",
                            (_cursor(conn), limit)).fetchall()
        if rows:
            _record(conn, rows, now)
            conn.execute("UPDATE kpi_cursor SET through_id=? WHERE id=1", (rows[-1][0],))
        for index, (span, days) in enumerate(_TIERS):
            expired = conn.execute(f"""SELECT node,stamp,{_NAMES} FROM kpi_buckets
                WHERE span=? AND stamp<=? ORDER BY stamp LIMIT ?""", (span, now - days * _DAY - span, limit)).fetchall()
            if not expired:
                continue
            if index + 1 < len(_TIERS):
                next_span = _TIERS[index + 1][0]
                groups = defaultdict(dict)
                for node, stamp, *values in expired:
                    _combine(groups[node, next_span, stamp // next_span * next_span], dict(zip(_FIELDS, values)))
                _write(conn, groups)
            conn.executemany("DELETE FROM kpi_buckets WHERE node=? AND span=? AND stamp=?",
                             ((r[0], span, r[1]) for r in expired))
    return len(rows)


def _resolution(conn, node, since, until):
    """Avoid splitting an existing UTC hour or day across two chart columns."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='kpi_cursor'").fetchone():
        return 0, 0
    done = _cursor(conn)
    for span, _ in reversed(_TIERS):
        if conn.execute("""SELECT 1 FROM kpi_buckets WHERE node=? AND span=? AND stamp>? AND stamp<=?
                           AND last_ts>=? AND first_ts<=? LIMIT 1""",
                        (node, span, since - span, until, since, until)).fetchone():
            return span, done
    return 0, done


def _history(conn, node, since, until, resolution, done):
    """Read archive and pending rows on the dashboard's single read snapshot."""
    cols = _columns(conn)
    if resolution:
        # A burst of late data can leave parts of an hour/day at different
        # resolutions until the next sweep. Merge overlapping boundary bins
        # before falling back to raw data so no sample can be counted twice.
        edges = {}
        for span, _ in reversed(_TIERS):
            rows = conn.execute(f"""SELECT stamp,{_NAMES} FROM kpi_buckets WHERE node=? AND span=?
                    AND stamp>? AND stamp<=? AND last_ts>=? AND first_ts<=?""",
                                (node, span, since - span, until, since, until))
            for stamp, *values in rows:
                stats = dict(zip(_FIELDS, values))
                parent = next((key for key in edges if key[0] <= stamp < key[1]), None)
                if parent:
                    _combine(edges[parent], stats)
                elif stamp < since or stamp + span > until:
                    edges[stamp, stamp + span] = stats
                else:
                    yield stats

        for stats in edges.values():
            start, end = stats["first_ts"], stats["last_ts"]
            if start >= since and end <= until:
                yield stats
                continue
            # A replay/window boundary cuts through the summary. Recover
            # only matching raw observations, or leave a gap if pruned.
            for raw in conn.execute(f"""SELECT {cols} FROM heartbeats
                    WHERE node=? AND ts BETWEEN ? AND ? AND id<=?""",
                                    (node, max(since, start), min(until, end), done)):
                yield _sample(raw)

    # Normally only a handful of unprocessed IDs. During the initial backfill
    # prefer the node/time index to reading every pending heartbeat in the fleet.
    latest, = conn.execute("SELECT max(id) FROM heartbeats").fetchone()
    if latest and latest > done:
        index = "NOT INDEXED" if latest - done <= 2048 else ""
        for row in conn.execute(f"SELECT {cols} FROM heartbeats {index} WHERE id>? AND node=? AND ts BETWEEN ? AND ?",
                                (done, node, since, until)):
            yield _sample(row)


def trends(conn, node, hours=168.0, now=None):
    now = time.time() if now is None else now
    seconds = max(1.0, min(365 * 24, hours)) * 3600
    since = now - seconds
    resolution, done = _resolution(conn, node, since, now)
    # Include partial columns at both ends, but filter on the exact requested
    # window. Every width is a multiple of all selected storage resolutions.
    widths = (300, 600, 900, 1200, 1800, 3600, 7200, 14400, 28800, 43200, _DAY, 2 * _DAY, 4 * _DAY)
    width = next(w for w in widths if w >= resolution and w * 95 >= seconds)
    if resolution or seconds >= _DAY:
        origin = math.floor(since / width) * width
        count = int((now - origin) // width) + 1
    else:
        # Keep the short legacy API windows for unbucketed raw observations.
        origin, count = since, math.ceil(seconds / width)
    groups = defaultdict(dict)
    for stats in _history(conn, node, since, now, resolution, done):
        bucket = min(count - 1, int((stats["first_ts"] - origin) // width))
        _combine(groups[bucket], stats)

    points = []
    for bucket, stats in sorted(groups.items()):
        point = {k: stats.get(k) for k in (*_SUMS, *_LOW, *_HIGH) if not k.startswith("n_")}
        for k in _MEANS:
            if stats.get(f"n_{k}"):
                point[k] /= stats[f"n_{k}"]
        points.append(dict(point, bucket=bucket))

    frequent = conn.execute(
        """SELECT signal, entity, count(DISTINCT uid), max(ts) FROM incidents
           WHERE node=? AND ts BETWEEN ? AND ? AND transition IN ('open','reopen')
           GROUP BY signal,entity ORDER BY 3 DESC,4 DESC LIMIT 10""",
        (node, since, now),
    )
    return {
        "node": node, "since": since, "until": now, "bucket_start": origin, "bucket_s": width, "bucket_count": count,
        "tiers": [dict(bucket_s=span, days=days) for span, days in _TIERS],
        "incident_retention_days": config.HUB_RETENTION_DAYS,
        "points": points,
        "recurring": [dict(signal=s, entity=e, count=n, last=t) for s, e, n, t in frequent],
    }
