"""Retention / pruning for the node DB. Without this the append-only tables grow forever,
the WAL balloons, and an SD card wears out from write amplification. Read-light, stdlib-only.

Safety rule: a row is deleted only when it is BOTH older than RETENTION_DAYS AND already
shipped (id <= the ship_state cursor) when a hub is configured. So a long hub outage backs up
on disk rather than silently dropping un-shipped data. With no hub configured, age alone applies
(the data is local-only and nothing is waiting to be sent).

Reclaiming space: SQLite reuses freed pages for later inserts, so the main file stops growing
after a prune even without VACUUM. The WAL is the part that grows unbounded between checkpoints,
so we always `wal_checkpoint(TRUNCATE)` it back down. SMOKEMON_PRUNE_VACUUM=1 additionally runs a
full VACUUM to hand pages back to the filesystem (heavier; needs transient free space).

Run once from a timer: `python -m smokemon.prune` (see deploy/).
"""

import sqlite3
import sys
import time

from . import config, core, schema


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    return row is not None


def _shipped_last(conn: sqlite3.Connection, table: str, dests: list[str]) -> int:
    """Highest ship_state cursor for `table` across the configured destinations - i.e. the row
    id that AT LEAST ONE hub has confirmed (the delete-when-one-confirmed policy). Restricting to
    `dests` means a never-reachable hub (cursor 0) can't block pruning of data another hub took,
    and a stale/orphan dest can't influence it either. 0 if nothing shipped / no ship_state."""
    if not dests:
        return 0
    placeholders = ",".join("?" * len(dests))
    try:
        row = conn.execute(
            f"SELECT MAX(last_id) FROM ship_state WHERE table_name=? AND dest IN ({placeholders})",
            (table, *dests)).fetchone()
    except sqlite3.OperationalError:
        return 0
    return row[0] if row and row[0] is not None else 0


def prune(conn: sqlite3.Connection, now: float | None = None,
          retention_days: float | None = None, require_shipped: bool | None = None,
          dests: list[str] | None = None) -> dict[str, int]:
    """Delete shipped rows older than the retention window. Returns {table: rows_deleted}.
    Does not checkpoint/vacuum - main() does that after, so the function stays pure/testable."""
    now = time.time() if now is None else now
    retention_days = config.RETENTION_DAYS if retention_days is None else retention_days
    if retention_days <= 0:
        return {}  # pruning disabled
    if require_shipped is None:
        require_shipped = bool(config.HUBS)
    if dests is None:
        dests = [config.hub_dest(u) for u, _ in config.HUBS]
    cutoff = now - retention_days * 86400.0
    deleted: dict[str, int] = {}

    has_current = _has_table(conn, "smoke_current")
    for t in sorted(schema.STD_TABLES, key=lambda name: name == "incidents"):
        if not _has_table(conn, t):
            continue
        conditions = ["ts < ?"]
        args = [cutoff]
        # Excluded tables are deliberately local-only. Waiting for an acknowledgment they
        # can never get would make opting out of shipping logs fill the disk instead.
        if require_shipped and t not in config.SHIP_EXCLUDE:
            conditions.append("id <= ?")
            args.append(_shipped_last(conn, t, dests))
        if has_current and "uid" in schema.columns(t):
            # A stale signal can resume using the same UID, even after weeks offline.
            # Keep its evidence along with open and recently ended incidents.
            conditions.append(f"NOT EXISTS (SELECT 1 FROM smoke_current c WHERE c.node={t}.node "
                              f"AND c.uid={t}.uid AND (c.state IN ('ongoing','unknown') OR c.last_ts>=?))")
            args.append(cutoff)
            if t == "incidents":
                # Samples may still be queued even if the transitions already shipped.
                conditions.append("NOT EXISTS (SELECT 1 FROM incident_samples s "
                                  "WHERE s.uid=incidents.uid AND s.node=incidents.node)")
                # A clock step can date an open later than its close.
                conditions.append("NOT EXISTS (SELECT 1 FROM incidents i WHERE i.uid=incidents.uid "
                                  "AND i.node=incidents.node AND i.ts>=?)")
                args.append(cutoff)
        cur = conn.execute(f"DELETE FROM {t} WHERE {' AND '.join(conditions)}", args)
        if cur.rowcount and cur.rowcount > 0:
            deleted[t] = cur.rowcount

    conn.commit()
    return deleted


def main() -> int:
    core.install_signals()
    conn = core.connect(config.DB_PATH)
    if config.RETENTION_DAYS <= 0:
        core.log("prune: SMOKEMON_RETENTION_DAYS<=0, pruning disabled")
        conn.close()
        return 0
    deleted = prune(conn)
    total = sum(deleted.values())
    if config.PRUNE_VACUUM:
        conn.execute("VACUUM")  # must run outside a transaction; prune() already committed
    # Truncate the WAL back to zero so the on-disk footprint actually drops after a big prune.
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.OperationalError as e:
        core.log(f"prune: wal_checkpoint failed: {e!r}")
    conn.close()
    detail = ", ".join(f"{t}={n}" for t, n in sorted(deleted.items(), key=lambda kv: -kv[1])) or "nothing"
    core.log(f"prune: deleted {total} rows ({detail}) older than {config.RETENTION_DAYS}d "
             f"(require_shipped={bool(config.HUBS)}, vacuum={config.PRUNE_VACUUM})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
