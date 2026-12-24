"""Shared read-side: time window + the incident-centric loaders the hub reads.
All loaders return raw epoch-second timestamps and accept an optional node filter
(required when reading a hub DB that holds multiple nodes)."""

import sqlite3
import time
from datetime import datetime
from urllib.parse import urlparse

from . import current, schema

# Shown when a viewer finds no DB yet, so first-run users know the next step.
COLLECT_HINT = ("Nothing collected yet.  systemctl status smokemon   |   journalctl -u smokemon -f\n"
                "  A healthy node writes only a heartbeat, so give it one interval (5 min) before"
                " expecting rows.")


def window(hours: float, minutes: float | None, since: str | None, until: str | None) -> tuple[float, float]:
    u = datetime.fromisoformat(until).timestamp() if until else datetime.now().timestamp()
    if since:
        s = datetime.fromisoformat(since).timestamp()
    elif minutes is not None:
        s = u - minutes * 60
    else:
        s = u - hours * 3600
    return s, u


def host_label(url: str) -> str:
    h = urlparse(url).netloc.replace("www.", "")
    return h.rsplit(".", 1)[0] if "." in h else (h or url)  # strip domain suffix (.com etc.)


def last_value(seq):
    """Most recent non-None value in a time-ordered sequence, or None. Used for the
    'current' annotation on any series a caller has already assembled."""
    return next((v for v in reversed(seq) if v is not None), None)


def _q(conn, sql: str, params):
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        return []


def _filt(node: str | None) -> tuple[str, list]:
    return (" AND node=?", [node]) if node else ("", [])


def open_ro(db: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True)


def load_ext_events(conn, since, until, node=None, limit: int = 20):
    """External events (scrape failures, non-2xx/3xx statuses), newest last."""
    nf, np_ = _filt(node)
    rows = _q(conn, "SELECT ts,source,severity,event,detail FROM ext_events "
              "WHERE ts BETWEEN ? AND ?" + nf + " ORDER BY ts DESC LIMIT ?",
              [since, until, *np_, limit])
    return [{"ts": ts, "source": source, "severity": severity, "event": event, "detail": detail}
            for ts, source, severity, event, detail in reversed(rows)]


# ---------- incident-centric loaders ----------

# A terminal transition ends an occurrence. Anything else (open / reopen / persist) leaves it
# running, so `state` is decided by which of the two came last -- not by whether a close exists
# at all, because a reopen legitimately follows a close within the same uid.
_TERMINAL = ("close", "stale", "expired")


def _summary_filter(until):
    """Seek the few source rows the overview's reducer needs for each picked UID."""
    # Keep the cut inside *every* seek. A late upload, clock step or replay
    # can make either arrival order or wall time disagree with source order.
    # Selecting rowids lets SQLite deduplicate coincident anchors via IN.
    def seek(where="", direction="DESC"):
        return f"""(SELECT id FROM incidents INDEXED BY ix_incidents_uid_node_source
                    WHERE uid=s.uid AND node=s.node AND ts<=? {where}
                    ORDER BY coalesce(src_id,id) {direction},id {direction} LIMIT 1)"""

    ids = [
        seek(direction="ASC"),  # signal, entity, rule identity and initial opening
        seek(),  # state and generation
        seek("AND transition IN ('open','reopen')"),  # latest evaluation and AP episode
        seek("AND worst_value IS NOT NULL"),
        seek("AND opened_ts IS NOT NULL"),
        # A nonterminal resets duration even if an earlier close had a value.
        seek("AND (duration_s IS NOT NULL OR transition NOT IN ('close','stale','expired'))"),
    ]
    return "i.id IN (" + ",".join(ids) + ")", [until] * len(ids)


def load_incidents(conn, since, until, node=None, uid=None, *, picked=None, summary=False) -> list[dict]:
    """One dict per incident, reduced from the append-only transition rows in `incidents`.

    Reduce transitions in source order. The optional projection selects a page of
    (node, uid) pairs before reduction. Newest first. An incident whose open
    predates `since` is still returned from whatever transitions fall in the window -- with
    opened_ts recovered from the column the node stamps on every row, so a window that catches
    only the close still reports the true start.

    With summary=True for a picked hub page, transitions contain only the
    anchors needed by the dashboard. Feeds and details need the full list."""
    fields = ("node,uid,ts,transition,signal,entity,severity,worst_value,"
              "opened_ts,duration_s,threshold,baseline,baseline_mad,z,detail,rule_hash,value")
    cols = ",".join("i." + name for name in fields.split(","))
    names = {r[1] for r in conn.execute("PRAGMA table_info(incidents)")}
    is_hub = "src_id" in names
    cols += ",i.generation" if "generation" in names else ",'legacy'"
    cols += "".join(",i." + key if key in names else ",NULL" for key in schema.PING_PATH)
    order = "coalesce(i.src_id,i.id)" if is_hub else "i.id"
    compact = summary and picked is not None and is_hub and conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name='ix_incidents_uid_node_source'"
    ).fetchone() is not None
    if picked is not None:
        # Force the short list to drive indexed lookups, even for an active
        # incident opened long before the start of the displayed history.
        subset, params = picked
        where, values = _summary_filter(until) if compact else ("i.uid=s.uid AND i.node=s.node AND i.ts<=?", [until])
        sql = f"SELECT {cols} FROM ({subset}) s CROSS JOIN incidents i WHERE {where}"
        params = [*params, *values]
    else:
        criteria = ["i.ts BETWEEN ? AND ?"]
        params = [since, until]
        if uid:
            criteria.append("i.uid=?")
            params.append(uid)
        if node:
            criteria.append("i.node=?")
            params.append(node)
        sql = f"SELECT {cols} FROM incidents i WHERE " + " AND ".join(criteria)
    rows = conn.execute(sql + f" ORDER BY {order}", params).fetchall()
    out: dict[tuple, dict] = {}
    incomplete = set()
    for (n, uid_, ts, transition, signal, entity, severity, worst, opened, dur,
         thresh, base, mad, z, detail, rhash, value, generation, *path) in rows:
        inc = out.get((n, uid_))
        # A normal stream has one initial open, then reopens with their
        # own evaluation. Only replay anomalous or incomplete UIDs.
        if compact and ((inc is None) != (transition == "open")
                        or (inc and (inc["signal"] != signal or inc["generation"] != generation))
                        or (transition in ("open", "reopen") and severity is None)):
            incomplete.add((n, uid_))
        if inc is None:
            inc = out[(n, uid_)] = {
                "uid": uid_, "node": n, "signal": signal, "entity": entity,
                "severity": None, "opened_ts": opened if opened is not None else ts,
                "ended_ts": None, "duration_s": None, "worst_value": None,
                "threshold": None, "baseline": None, "baseline_mad": None, "z": None,
                "detail": None, "rule_hash": rhash,
                "transitions": [], "state": "ongoing"}
        inc["generation"] = generation
        observed = dict(zip(schema.PING_PATH, path)) if signal.startswith("ping.") else {}
        inc["transitions"].append({"ts": ts, "transition": transition, "value": value,
                                   "detail": detail, **observed})
        if opened is not None:
            inc["opened_ts"] = opened
        # Terminal rows carry severity 'info' (they report the end, not the fault), so keep the
        # severity the opening transition evaluated -- otherwise every closed incident reads as info.
        if transition in ("open", "reopen") or (transition not in _TERMINAL and inc["severity"] is None):
            inc["severity"] = severity
            # Likewise for the evaluation context. threshold/baseline/z are stored as they were
            # AT THE MOMENT the rule fired precisely so the incident stays interpretable after a
            # threshold change; a terminal row carries the clear threshold instead, and letting
            # that overwrite would make every resolved incident look like it tripped at the
            # wrong number.
            inc["threshold"] = thresh
            inc["baseline"] = base
            inc["baseline_mad"] = mad
            inc["z"] = z
            inc["detail"] = detail
            inc.update(observed)
        elif inc["severity"] is None:
            inc["severity"] = severity
        if worst is not None:
            inc["worst_value"] = worst
        if dur is not None:
            inc["duration_s"] = dur
        if transition in _TERMINAL:
            inc["ended_ts"] = ts
            inc["state"] = "closed"
        else:
            inc["ended_ts"] = None
            inc["duration_s"] = None
            inc["state"] = "ongoing"
    for key in incomplete:
        if len(out[key]["transitions"]) == 1:  # First and last coincide. Nothing could be missing.
            continue
        original = load_incidents(conn, since, until, picked=("SELECT ? AS node, ? AS uid", key))
        if original:
            out[key] = original[0]
    for inc in out.values():
        if inc["duration_s"] is None and inc["ended_ts"] is not None:
            inc["duration_s"] = inc["ended_ts"] - inc["opened_ts"]
    return sorted(out.values(), key=lambda i: i["opened_ts"], reverse=True)


def load_incident_samples(conn, uid: str, node: str | None = None) -> list[dict]:
    """Evidence samples for one incident, oldest first. Deliberately queries incident_samples
    alone: samples can arrive before their parent transition row (the shipper orders tables for
    latency, not for referential integrity), and a join would hide exactly the rows that prove
    what happened."""
    nf, params = _filt(node)
    return [{"ts": ts, "phase": phase, "signal": signal, "entity": entity, "value": value}
            for ts, phase, signal, entity, value in _q(
                conn, "SELECT ts,phase,signal,entity,value FROM incident_samples "
                      "WHERE uid=?" + nf + " ORDER BY ts", [uid,*params])]


def _heartbeat_cols(conn):
    # A CLI may be reading an older database that has not been upgraded yet.
    allowed = {"node", "generation", *schema.columns("heartbeats")}
    return [r[1] for r in conn.execute("PRAGMA table_info(heartbeats)") if r[1] in allowed]


def load_heartbeats(conn, since, until, node=None) -> list[dict]:
    """Heartbeat rows in the window, oldest first, as plain dicts keyed by column name."""
    nf, np_ = _filt(node)
    cols = _heartbeat_cols(conn)
    rows = _q(conn, f"SELECT {','.join(cols)} FROM heartbeats WHERE ts BETWEEN ? AND ?" + nf
              + " ORDER BY ts", [since, until, *np_])
    return [dict(zip(cols, r)) for r in rows]


def latest_heartbeat(conn, node: str, until: float | None = None) -> dict | None:
    """The node's newest heartbeat, or None when it has never reported. Staleness is derived
    from the row's own interval_s, so a node running a slower heartbeat is not called dead."""
    cols = _heartbeat_cols(conn)
    bound = " AND ts<=?" if until is not None else ""
    rows = _q(conn, f"SELECT {','.join(cols)} FROM heartbeats WHERE node=?{bound} ORDER BY ts DESC,id DESC LIMIT 1",
              [node,until] if until is not None else [node])
    return dict(zip(cols, rows[0])) if rows else None


def orphan_stats(conn, now: float | None = None) -> tuple[int, float]:
    """(orphan_count, oldest_orphan_age_s) for incident_samples with no matching incidents row.

    A steady trickle of orphans is normal (samples ship ahead of their parent), a growing
    backlog of OLD ones is not: it means transition rows are being lost while their evidence
    arrives, which no other metric would reveal. Age 0.0 when there are none."""
    now = time.time() if now is None else now
    if current.available(conn):
        count, oldest = conn.execute("SELECT COUNT(*), MIN(ts) FROM smoke_orphans").fetchone()
        return count, now - oldest if oldest is not None else 0.0
    rows = _q(conn, "SELECT COUNT(*), MIN(s.ts) FROM incident_samples s WHERE NOT EXISTS ("
                    "SELECT 1 FROM incidents i WHERE i.uid = s.uid AND i.node IS s.node)", [])
    if not rows:
        return 0, 0.0
    count, oldest = rows[0]
    return int(count or 0), (now - oldest) if oldest is not None else 0.0
