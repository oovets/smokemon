"""Incremental hub retention and read-only storage diagnostics.

No VACUUM on the ingest path. Expired pages are reused by SQLite. One pass considers
at most HUB_PRUNE_BATCH candidates per table, including rows pinned by a silent node or
a long-running incident. A restart can pick up from the last committed scan position.
"""

import os
import shutil
import sqlite3
import time
from pathlib import Path

from . import config, kpi, schema


def _retire(conn, table, keys):
    """Coalesce adjacent source IDs into durable receipts. Never use MAX(id) alone:
    a late batch can legitimately fill a gap, e.g. after a hub has been repointed."""
    spans = []
    for node, generation, src_id in sorted(keys):
        origin = (node, generation, table)
        if spans and origin == spans[-1][0] and src_id == spans[-1][2] + 1:
            spans[-1] = (origin, spans[-1][1], src_id)
        else:
            spans.append((origin, src_id, src_id))

    where = "WHERE node=? AND generation=? AND table_name=?"
    for origin, lo, hi in spans:
        left = conn.execute(f"SELECT lo,hi FROM ship_retired {where} AND lo<? ORDER BY lo DESC LIMIT 1",
                            (*origin, lo)).fetchone()
        if left and left[1] + 1 == lo:
            lo = left[0]
        right = conn.execute(f"SELECT hi FROM ship_retired {where} AND lo=?", (*origin, hi + 1)).fetchone()
        if right:
            conn.execute(f"DELETE FROM ship_retired {where} AND lo=?", (*origin, hi + 1))
            hi = right[0]
        conn.execute("INSERT INTO ship_retired(node,generation,table_name,lo,hi) VALUES (?,?,?,?,?) "
                     "ON CONFLICT(node,generation,table_name,lo) DO UPDATE SET hi=excluded.hi", (*origin, lo, hi))


def _scan(conn, table, cutoff, batch, now):
    """Indexed, oldest first. Pinned rows advance the scan too, then get revisited on wrap."""
    cursor = conn.execute("SELECT cursor_ts,cursor_id FROM hub_prune WHERE table_name=?", (table,)).fetchone()
    resume = cursor and cursor[0] is not None
    args = []
    if table in ("heartbeats", "device_facts"):
        # A silent node may have only a single, very old heartbeat or an unchanged fact.
        extra = " AND newer.key=r.key" if table == "device_facts" else " AND newer.ts<=?"
        if table == "heartbeats":
            args.append(now)
        pinned = (f"r.id=(SELECT id FROM {table} newer WHERE newer.node IS r.node{extra} "
                  "ORDER BY newer.ts DESC,newer.id DESC LIMIT 1)")
    else:
        # A stale probe can resume the same UID after a long outage. Only a later
        # heartbeat from a different installation lets an unresolved UID age out.
        # Match the live view's clock bound and tie break. Both lookups use indexes.
        pinned = """EXISTS (
            SELECT 1 FROM smoke_current c WHERE c.node=r.node AND c.uid=r.uid AND (
                c.last_ts>=? OR (c.state IN ('ongoing','unknown') AND NOT EXISTS (
                    SELECT 1 FROM incidents i JOIN heartbeats h ON h.id=(
                        SELECT id FROM heartbeats WHERE node=c.node AND ts<=?
                        ORDER BY ts DESC,id DESC LIMIT 1)
                    WHERE i.id=c.last_id AND h.ts>c.last_ts AND h.generation<>i.generation
                ))
            )
        )"""
        args.extend((cutoff, now))
        if table == "incidents":
            # Samples can far outnumber transitions. Hold the parent until its samples
            # have drained, so routine retention cannot manufacture an orphan alarm.
            pinned += " OR EXISTS (SELECT 1 FROM incident_samples s WHERE s.uid=r.uid AND s.node=r.node)"
            # A terminal transition can arrive already past the cutoff. Alert delivery
            # must first see the recovery or silently retire an expired rule.
            pinned += (" OR EXISTS (SELECT 1 FROM alert_state a JOIN smoke_current c "
                       "ON c.node=a.node AND c.uid=a.key WHERE a.key=r.uid AND a.node=r.node "
                       "AND c.state IN ('closed','expired'))")
            # A wall-clock correction can date the close before the open. Source order
            # decides current state. Never remove the latest source transition first.
            outside = "(i.ts,i.id)>(r.ts,r.id)"
            if resume:
                # A late close or changed cutoff may have made a previously pinned occurrence
                # eligible. Leave its close in place until the scan wraps around.
                outside += " OR (i.ts,i.id)<=(?,?)"
                args.extend(cursor)
            pinned += (" OR (r.id=(SELECT last_id FROM smoke_current WHERE node=r.node AND uid=r.uid) "
                       "AND EXISTS (SELECT 1 FROM incidents i WHERE i.uid=r.uid AND i.node=r.node "
                       f"AND ({outside})))")
    args.append(cutoff)
    after = ""
    if resume:
        after = " AND (r.ts,r.id)>(?,?)"
        args.extend(cursor)
    return conn.execute(
        f"SELECT r.id,r.ts,r.node,r.generation,r.src_id,({pinned}) FROM {table} r "
        f"WHERE r.ts<?{after} ORDER BY r.ts,r.id LIMIT ?", (*args, batch)).fetchall()


def prune_hub(conn, now=None, retention_days=None, batch_size=None) -> dict[str, int]:
    """Run one bounded pass under the hub writer lock. Disabled on existing installations
    unless explicitly configured. Payload, receipt and scan position commit atomically."""
    now = time.time() if now is None else now
    days = config.HUB_RETENTION_DAYS if retention_days is None else retention_days
    if days <= 0:
        return {}
    batch = max(1, min(10000, config.HUB_PRUNE_BATCH if batch_size is None else batch_size))
    cutoff = now - days * 86400
    deleted = {}
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        # Sweep samples before considering their parent transitions.
        for table in sorted(schema.STD_TABLES, key=lambda t: t == "incidents"):
            rows = _scan(conn, table, cutoff, batch, now)
            victims = [r for r in rows if not r[5]]
            if victims:
                if table == "heartbeats":
                    kpi.preserve(conn, [r[0] for r in victims], now)
                _retire(conn, table, [(r[2], r[3], r[4]) for r in victims if r[4] is not None and r[2]])
                conn.executemany(f"DELETE FROM {table} WHERE id=?", ((r[0],) for r in victims))
                deleted[table] = len(victims)
            ts, rowid = (rows[-1][1], rows[-1][0]) if len(rows) == batch else (None, None)
            conn.execute("INSERT OR REPLACE INTO hub_prune(table_name,cursor_ts,cursor_id,ran,removed) "
                         "VALUES (?,?,?,?,?)", (table, ts, rowid, now, len(victims)))
    return deleted


def table_sizes(conn) -> dict[str, int] | None:
    """Optional full inspection; the live health endpoint must never walk dbstat."""
    try:
        return dict(conn.execute(
            "SELECT m.tbl_name,SUM(d.pgsize) AS bytes FROM dbstat d JOIN sqlite_master m ON d.name=m.name "
            "WHERE m.type IN ('table','index') GROUP BY m.tbl_name ORDER BY bytes DESC"))
    except sqlite3.OperationalError as e:
        if "no such table: dbstat" in str(e):
            return None
        raise


def _bytes(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def compact(path) -> dict[str, int]:
    """Offline VACUUM only. Never initialize, migrate or prune the selected file.

    Set exclusive mode *before* opening the WAL. Keep its file lock across COMMIT,
    because SQLite requires VACUUM to run outside any explicit transaction.
    """
    file = Path(path).resolve(strict=True)
    if not file.is_file():
        raise ValueError("compact requires an existing SQLite file")
    db = sqlite3.connect(file.as_uri() + "?mode=rw", uri=True, isolation_level=None, timeout=0.25)
    try:
        try:
            if db.execute("PRAGMA locking_mode=EXCLUSIVE").fetchone()[0] != "exclusive":
                raise RuntimeError("SQLite exclusive locking unavailable")
            db.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as e:
            raise RuntimeError("cannot acquire exclusive access. Stop Smokemon and close all readers") from e
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not set(schema.STD_TABLES) <= tables:
            raise ValueError("selected database is not a Smokemon incident store")
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        required = 2 * page_size * db.execute("PRAGMA page_count").fetchone()[0] + 16 * 1024**2
        if shutil.disk_usage(file).free < required:
            raise RuntimeError(f"insufficient free disk space for VACUUM. Need at least {required} bytes")
        if db.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
            raise RuntimeError("pre-compaction integrity check failed")
        before = _bytes(file) + _bytes(str(file) + "-wal")
        db.commit()
        if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
            raise RuntimeError("WAL checkpoint busy. Close all readers")
        db.execute("VACUUM")
        if db.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
            raise RuntimeError("post-compaction integrity check failed")
        if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
            raise RuntimeError("post-compaction WAL checkpoint busy")
        after = _bytes(file) + _bytes(str(file) + "-wal")
        return {"before_bytes": before, "after_bytes": after, "reclaimed_bytes": max(0, before - after)}
    finally:
        db.close()


def diagnostics(conn, now=None) -> dict:
    """Cheap, read-only snapshot. Avoid COUNT(*) and dbstat even on very large hubs."""
    now = time.time() if now is None else now
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    logical = page_size * conn.execute("PRAGMA page_count").fetchone()[0]
    reusable = page_size * conn.execute("PRAGMA freelist_count").fetchone()[0]
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    incident_store = set(schema.STD_TABLES) <= tables
    warnings = []
    read_error = None
    if not incident_store:
        warnings.append("Not a current incident store. Preserve the file and inspect a copy before upgrading.")
    last, removed, ingest, oldest = None, 0, None, None
    try:
        if "hub_prune" in tables:
            last, removed = conn.execute("SELECT MAX(ran),COALESCE(SUM(removed),0) FROM hub_prune").fetchone()
        if "ingest_log" in tables:
            ingest = conn.execute("SELECT MAX(ts) FROM ingest_log").fetchone()[0]
        if "heartbeats" in tables:
            oldest = conn.execute("SELECT MIN(ts) FROM heartbeats").fetchone()[0]
    except sqlite3.DatabaseError as exc:
        # Keep capacity information usable even when a legacy table is damaged.
        read_error = str(exc)
        warnings.append(f"SQLite read failed ({exc}). Preserve the original and check a copy.")
    days = config.HUB_RETENTION_DAYS if "ingest_log" in tables else config.RETENTION_DAYS
    wal = _bytes(path + "-wal") if path else 0
    free = free_pct = None
    if path:
        try:
            usage = shutil.disk_usage(path)
            free = usage.free
            free_pct = round(100 * free / usage.total, 2) if usage.total else None
        except OSError:
            warnings.append("Disk space unavailable")
    if free_pct is not None and free_pct < 5:
        warnings.append("Less than 5% disk space available")
    if wal >= 64 * 1024 * 1024:
        warnings.append("WAL at least 64 MiB, check for long-running readers")
    if days > 0 and last is not None and now - last > max(300, 3 * config.HUB_PRUNE_INTERVAL):
        warnings.append("Hub retention sweep overdue")
    status = "critical" if read_error or (free_pct is not None and free_pct < 1) else ("warning" if warnings else "ok")
    return {
        "schema_version": version,
        "incident_store": incident_store,
        "read_error": read_error,
        "db_bytes": _bytes(path) if path else logical,
        "wal_bytes": wal,
        "logical_bytes": logical,
        "reusable_bytes": reusable,
        "disk_free_bytes": free,
        "disk_free_pct": free_pct,
        "retention_days": days if incident_store else None,
        "oldest_heartbeat_ts": oldest,
        "last_ingest_ts": ingest,
        "last_prune_ts": last,
        "last_pruned_rows": removed,
        "status": status,
        "warnings": warnings,
    }


def inspect_local(conn, *, check=False, tables=False):
    """Optional, potentially slow scans stay off the HTTP request path."""
    data = diagnostics(conn)
    try:
        if check:
            data["quick_check"] = conn.execute("PRAGMA quick_check(1)").fetchone()[0]
            if data["quick_check"] != "ok":
                data["status"] = "critical"
                data["warnings"].append("Integrity check failed. Preserve the original and avoid compaction.")
        if tables:
            data["tables"] = table_sizes(conn)
    except sqlite3.DatabaseError as exc:
        data["read_error"] = str(exc)
        data["status"] = "critical"
        data["warnings"].append(f"SQLite inspection failed ({exc}). Preserve the original and inspect a backup.")
    return data
