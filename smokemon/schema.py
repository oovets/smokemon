"""Single source of truth for the SQLite schema (node-side and hub-side).

Each table's body columns are declared once. Node DDL, hub DDL (adds generation and
src_id for idempotent ingest), STD_TABLES and the generic INSERT all derive from it.
Membership in _BODY is exactly "this table ships to the hub" -- node-local working state
(incident_state, signal_baseline, log_cursors) is deliberately declared by its owning module
instead, so the shipper never sees it."""

import re
import sqlite3
import uuid

from . import config

PING_PATH = ("ping_iface", "ping_gateway", "ping_timeout_ms", "ping_late_ms")
_PING_DDL = "ping_iface TEXT, ping_gateway TEXT, ping_timeout_ms INTEGER, ping_late_ms INTEGER"

# Body = everything except `id INTEGER PRIMARY KEY` and the trailing node/src_id.
_BODY = {
    # uid links an event to the incident that was open when it fired (precise for
    # incident-open/-close, best-effort via active_uid() for everything else). NULL means
    # unlinked -- a governor shed or probe crash with no incident open.
    "ext_events": "ts REAL NOT NULL, source TEXT NOT NULL, severity TEXT, event TEXT NOT NULL, "
                  "detail TEXT, uid TEXT",
    "device_facts": "ts REAL NOT NULL, key TEXT NOT NULL, value TEXT, kind TEXT",
    # One row per STATE TRANSITION (open|reopen|close|stale|expired|persistent), never updated
    # in place. The shipper's monotonic rowid cursor makes an UPDATE to an already-shipped row
    # invisible to the hub forever, so the lifecycle is an append-only log keyed by uid and the
    # hub reduces rows per (node, uid). threshold/baseline/baseline_mad/z are stored AS
    # EVALUATED so an incident stays interpretable after a rule change -- the raw data that
    # would otherwise let you re-derive them no longer exists.
    "incidents": "ts REAL NOT NULL, uid TEXT NOT NULL, transition TEXT NOT NULL, "
                 "signal TEXT NOT NULL, entity TEXT, kind TEXT, rule TEXT, rule_hash TEXT, "
                 "detector_version INTEGER, schema_version INTEGER, severity TEXT, "
                 "value REAL, threshold REAL, baseline REAL, baseline_mad REAL, z REAL, "
                 "peak_mode TEXT, worst_value REAL, comparison_direction TEXT, "
                 "opened_ts REAL, duration_s REAL, n_samples INTEGER, detail TEXT, "
                 + _PING_DDL + ", diagnostics_json TEXT",
    # Evidence samples around an incident. phase: pre (from the in-memory ring at trip time) |
    # during (decimated) | post (recovery tail). Joined to incidents on (node, uid), NOT on a
    # rowid FK: the hub does not remap ids for this table, so a rowid reference would be
    # meaningless there. A sample arriving before its parent is valid but unjoined.
    "incident_samples": "ts REAL NOT NULL, uid TEXT NOT NULL, phase TEXT NOT NULL, "
                        "signal TEXT NOT NULL, entity TEXT, value REAL",
    # Liveness + slow trend + detector self-observation. Periodic summaries even on a healthy node.
    # interval_s is carried IN the row so the hub derives staleness from what the node actually
    # does rather than from hub-side config -- one node may run a slower heartbeat without the
    # hub declaring it dead. agent_uptime_s is the only signal that catches a crash loop that
    # restarts faster than any rule's for_s. db_mb/wal_mb make "smokemon eats its own disk"
    # self-observable, which is the failure mode this design is most likely to introduce.
    "heartbeats": "ts REAL NOT NULL, interval_s REAL, uptime_s REAL, agent_uptime_s REAL, "
                  "db_mb REAL, wal_mb REAL, disk_free_gb REAL, disk_used_pct REAL, "
                  "inode_used_pct REAL, write_mb_day REAL, wear_pct REAL, "
                  "rss_mb REAL, cpu_pct REAL, load1 REAL, mem_used_pct REAL, "
                  "swap_used_pct REAL, temp_c REAL, throttle_bits INTEGER, "
                  "open_incidents INTEGER, signals INTEGER, signal_kb REAL, "
                  "signal_drops INTEGER, ver TEXT, site TEXT, signal_drops_interval INTEGER, "
                  "probe_faults TEXT, ping_loss_pct REAL, ping_rtt_ms REAL, router_json TEXT, "
                  "ping_late_pct REAL, ping_gateway_loss_pct REAL, ping_gateway_late_pct REAL, wifi_json TEXT, "
                  + _PING_DDL
                  # The hop past the gateway (opt-in "hop" target): address, mean loss, median RTT.
                  + ", ping_hop TEXT, ping_hop_loss_pct REAL, ping_hop_rtt_ms REAL, hardware_json TEXT, "
                    "ping_gateway_icmp TEXT",
    # event-driven, capped, redacted log tails (opt-in). reason = what triggered the capture;
    # dropped = bytes skipped by the drop-oldest cap; excerpt = redacted text (wire-gzipped by
    # the shipper). Written only on incident, never as a stream.
    # uid links an excerpt to the incident that triggered it. NULL means unlinked evidence
    # (captured by a governor shed or probe crash with no incident open) -- readers must
    # tolerate that rather than inner-joining it away.
    "log_excerpts": "ts REAL NOT NULL, source TEXT NOT NULL, path TEXT, reason TEXT, "
                    "bytes INTEGER, dropped INTEGER, excerpt TEXT, uid TEXT",
}
_IX = {"ext_events": "source",
       "device_facts": "key", "log_excerpts": "source",
       "incidents": "signal", "incident_samples": "uid"}

STD_TABLES = tuple(_BODY)  # generic append-only tables (id + body + node [+ src_id])


def columns(table: str) -> list[str]:
    """Body column names (excludes id/node/src_id)."""
    return [c.split()[0] for c in _BODY[table].split(",")]


def _node_ddl() -> str:
    parts = []
    for t, body in _BODY.items():
        # A ship cursor can outlive every row in the table. Plain ROWIDs are reusable after DELETE.
        parts.append(f"CREATE TABLE IF NOT EXISTS {t} (id INTEGER PRIMARY KEY AUTOINCREMENT, {body}, node TEXT);")
        parts.append(f"CREATE INDEX IF NOT EXISTS ix_{t}_ts ON {t}(ts);")
        if t in _IX:
            parts.append(f"CREATE INDEX IF NOT EXISTS ix_{t}_{_IX[t]}_ts ON {t}({_IX[t]}, ts);")
    # The incident detail view loads transitions by uid alone, with no node predicate.
    # The generic (signal, ts) index above cannot serve that: signal leads, so SQLite falls back
    # to scanning every transition the node has ever received.
    parts.append("CREATE INDEX IF NOT EXISTS ix_incidents_uid_ts ON incidents(uid, ts);")
    return "\n".join(parts)


def _hub_ddl() -> str:
    parts = []
    for t, body in _BODY.items():
        parts.append(f"CREATE TABLE IF NOT EXISTS {t} (id INTEGER PRIMARY KEY, {body}, "
                     "node TEXT, src_id INTEGER, generation TEXT NOT NULL DEFAULT 'legacy', "
                     "UNIQUE(node, generation, src_id));")
        # (node, ts): per-node time-range scans (the fleet/risks per-node loaders) + GROUP BY node.
        parts.append(f"CREATE INDEX IF NOT EXISTS ix_{t}_node_ts ON {t}(node, ts);")
        # (ts): the dashboard runs many CROSS-node `WHERE ts >= ?` windows. Without a leading-ts
        # index those full-scan the table - a big reason a large hub DB makes GETs time out.
        parts.append(f"CREATE INDEX IF NOT EXISTS ix_{t}_ts ON {t}(ts);")
        # (node, <entity>, ts): the "latest value per (node, entity)" queries - inventory's
        # current value per device fact, the events log per source - become a loose index scan
        # that jumps to each group's max-ts tail instead of scanning all history.
        if t in _IX:
            parts.append(f"CREATE INDEX IF NOT EXISTS ix_{t}_node_{_IX[t]}_ts ON {t}(node, {_IX[t]}, ts);")
    # (uid, ts): the incident detail view loads evidence by uid ALONE, with no node predicate --
    # samples can arrive before their parent incident row, so the loader must not join. The
    # (node, uid, ts) index above cannot serve that: node leads, so SQLite falls back to scanning
    # every sample the hub has ever received. This is the index that query actually needs.
    parts.append("CREATE INDEX IF NOT EXISTS ix_incident_samples_uid_ts ON incident_samples(uid, ts);")
    # Same reasoning for the incident transitions themselves: hubapi.incident_detail selects
    # every row for one uid, without a node filter, so the existing (node, signal, ts) index
    # does not help.
    parts.append("CREATE INDEX IF NOT EXISTS ix_incidents_uid_ts ON incidents(uid, ts);")
    # Live summaries seek the first and last transitions in the sender's order.
    # A flapping incident can accumulate thousands of rows with the same UID.
    parts.append("CREATE INDEX IF NOT EXISTS ix_incidents_uid_node_source "
                 "ON incidents(uid,node,coalesce(src_id,id));")
    # A compact receipt survives deletion of a payload. A contiguous stream of retired rows
    # needs one interval per table and source, not a tombstone per sample.
    parts.append("CREATE TABLE IF NOT EXISTS ship_retired ("
                 "node TEXT, generation TEXT, table_name TEXT, lo INTEGER, hi INTEGER NOT NULL, "
                 "PRIMARY KEY(node, generation, table_name, lo)) WITHOUT ROWID;")
    parts.append("CREATE TABLE IF NOT EXISTS hub_prune ("
                 "table_name TEXT PRIMARY KEY, cursor_ts REAL, cursor_id INTEGER, "
                 "ran REAL NOT NULL, removed INTEGER NOT NULL);")
    return "\n".join(parts)


def _replace_table(conn, table, definition):
    """Rebuild a v2 table inside the caller's transaction, retaining IDs, extra columns,
    nullable fields from additive upgrades, user indexes and triggers. Never copy by position
    into a different schema or fire the old triggers a second time."""
    objects = conn.execute(
        "SELECT sql FROM sqlite_master WHERE tbl_name=? AND type IN ('index','trigger') AND sql IS NOT NULL",
        (table,)).fetchall()
    cols = ",".join('"' + r[1].replace('"', '""') + '"' for r in conn.execute(f"PRAGMA table_info({table})"))
    conn.execute(f"CREATE TABLE _upgrade_{table} {definition}")
    conn.execute(f"INSERT INTO _upgrade_{table} ({cols}) SELECT {cols} FROM {table}")
    conn.execute(f"DROP TABLE {table}")
    conn.execute(f"ALTER TABLE _upgrade_{table} RENAME TO {table}")
    for (sql,) in objects:
        conn.execute(sql)


def _upgrade_delivery(conn, *, hub):
    """Upgrade in place, without changing user_version (which would retire a v2 DB).

    An upgraded sender and its old hub rows share the legacy namespace. A genuinely new
    database gets its own generation, even on a previously used hostname. Keep this identity
    independent of hub selection, retries, restarts and retention.
    """
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        tables = dict(conn.execute("SELECT name,sql FROM sqlite_master WHERE type='table'"))
        if not hub:
            if "ingest_log" in tables:
                raise sqlite3.DatabaseError("refusing to initialize a hub database as a node")
            conn.execute("CREATE TABLE IF NOT EXISTS ship_origin (id INTEGER PRIMARY KEY CHECK(id=1), "
                         "generation TEXT NOT NULL)")
            if not conn.execute("SELECT 1 FROM ship_origin WHERE id=1").fetchone():
                generation = "legacy" if any(t in tables for t in STD_TABLES) else uuid.uuid4().hex
                conn.execute("INSERT INTO ship_origin VALUES (1,?)", (generation,))
        for t in STD_TABLES:
            if t not in tables:
                continue
            definition = tables[t][tables[t].index("("):]
            if hub:
                if "generation" in {r[1] for r in conn.execute(f"PRAGMA table_info({t})")}:
                    continue
                # SQLite cannot alter an inline UNIQUE constraint in place.
                new, n = re.subn(r"UNIQUE\s*\(\s*node\s*,\s*src_id\s*\)",
                                 "generation TEXT NOT NULL DEFAULT 'legacy', UNIQUE(node,generation,src_id)",
                                 definition, flags=re.IGNORECASE)
            else:
                if "AUTOINCREMENT" in definition.upper():
                    continue
                new, n = re.subn(r"\bINTEGER\s+PRIMARY\s+KEY\b", "INTEGER PRIMARY KEY AUTOINCREMENT",
                                 definition, count=1, flags=re.IGNORECASE)
            if n != 1:
                raise sqlite3.DatabaseError(f"unrecognised delivery schema for {t}; upgrade rolled back")
            _replace_table(conn, t, new)
            if not hub and "ship_state" in tables:
                # A partially or completely pruned table may end below an existing cursor.
                watermark = conn.execute("SELECT MAX(last_id) FROM ship_state WHERE table_name=?", (t,)).fetchone()[0]
                if watermark:
                    changed = conn.execute("UPDATE sqlite_sequence SET seq=MAX(seq,?) WHERE name=?", (watermark, t))
                    if not changed.rowcount:
                        conn.execute("INSERT INTO sqlite_sequence(name,seq) VALUES (?,?)", (t, watermark))


def generation(conn) -> str:
    """The standalone shipper may encounter an agent that hasn't upgraded its DB yet."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ship_origin'").fetchone():
        return "legacy"
    return conn.execute("SELECT generation FROM ship_origin WHERE id=1").fetchone()[0]


def _safe_add_column(conn: sqlite3.Connection, table: str, col_ddl: str) -> bool:
    """ALTER TABLE ADD COLUMN that tolerates a concurrent add of the same column.

    Two collector daemons (collect fast, collect slow) plus iperf open the same node
    DB and each run the migration at startup. On an in-place upgrade they all see the
    same columns missing and race the ALTERs; the loser would otherwise hit
    `OperationalError: duplicate column name`, which is SQLITE_ERROR (not SQLITE_BUSY),
    so busy_timeout does not retry it and the daemon would crash before its scheduler
    starts. Swallow only that specific error; re-raise anything else. Returns True when
    this call added the column, False when it was already present."""
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_ddl}")
        return True
    except sqlite3.OperationalError as e:
        if "duplicate column name" in str(e).lower():
            return False
        raise


def ensure_node_column(conn: sqlite3.Connection, tables=STD_TABLES) -> None:
    """Additive migration: add a `node` column to existing tables that lack it."""
    for t in tables:
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({t})").fetchall()]
        if cols and "node" not in cols and _safe_add_column(conn, t, "node TEXT"):
            conn.execute(f"UPDATE {t} SET node = ? WHERE node IS NULL", (config.NODE,))
    conn.commit()


def _body_cols(table: str) -> list[tuple[str, str]]:
    """Return [(name, full_ddl_fragment)] for each body column. Used by ensure_body_columns
    to detect and ALTER ADD missing columns on existing tables (additive migration)."""
    return [(c.strip().split()[0], c.strip()) for c in _BODY[table].split(",")]


def ensure_body_columns(conn: sqlite3.Connection, tables=STD_TABLES) -> None:
    """Additive migration: ALTER ADD any body columns missing from existing tables.
    Lets new columns (e.g. rtt_p25, rtt_p75) be introduced without breaking old DBs.
    Old rows keep NULL for the new columns; readers must tolerate that."""
    for t in tables:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({t})").fetchall()}
        if not cols:
            continue
        for name, ddl in _body_cols(t):
            if name in cols:
                continue
            # Strip NOT NULL on retro-added cols since old rows have no value to backfill.
            ddl_safe = ddl.replace(" NOT NULL", "")
            _safe_add_column(conn, t, ddl_safe)
    conn.commit()


def init_node(conn: sqlite3.Connection) -> None:
    _upgrade_delivery(conn, hub=False)
    conn.executescript(_node_ddl())
    conn.commit()
    ensure_node_column(conn)
    ensure_body_columns(conn)
    from . import current
    current.install(conn)


def init_hub(conn: sqlite3.Connection) -> None:
    _upgrade_delivery(conn, hub=True)
    conn.executescript(_hub_ddl())
    # Per-POST ingest accounting (hub-only): actual compressed bytes received on the wire per
    # node, so the dashboard can show real ship volume (not a from-the-DB estimate). wire_bytes
    # = Content-Length of the gzipped body; raw_bytes = decompressed JSON size.
    conn.executescript(
        "CREATE TABLE IF NOT EXISTS ingest_log ("
        "ts REAL NOT NULL, node TEXT, wire_bytes INTEGER, raw_bytes INTEGER, rows INTEGER);"
        "CREATE INDEX IF NOT EXISTS ix_ingest_log_ts ON ingest_log (ts);")
    # Alert-delivery flap-suppression state (hub-only, not shipped): one row per currently-firing
    # incident UID or health key. notified_ts shows the latest successful delivery. Rows are
    # deleted when the alert clears. Tiny (a handful of rows), so no extra index. See alerts.py.
    conn.executescript(
        "CREATE TABLE IF NOT EXISTS alert_state ("
        "key TEXT PRIMARY KEY, node TEXT, kind TEXT, label TEXT, severity INTEGER, "
        "detail TEXT, first_ts REAL, notified_ts REAL, recovered_ts REAL);")
    if "recovered_ts" not in {r[1] for r in conn.execute("PRAGMA table_info(alert_state)")}:
        _safe_add_column(conn, "alert_state", "recovered_ts REAL")
    from . import integrations
    integrations.install(conn)
    # Enrollment is local to this hub. Neither the grants nor the credentials are shipped.
    conn.executescript(
        "CREATE TABLE IF NOT EXISTS node_invites ("
        "digest BLOB PRIMARY KEY, expires REAL NOT NULL, remaining INTEGER NOT NULL, site TEXT NOT NULL);"
        "CREATE TABLE IF NOT EXISTS node_credentials ("
        "node TEXT PRIMARY KEY COLLATE NOCASE, digest BLOB NOT NULL UNIQUE, site TEXT NOT NULL, "
        "created REAL NOT NULL, revoked REAL);"
        # A single durable slot per updater, independent of telemetry retention.
        "CREATE TABLE IF NOT EXISTS node_updates ("
        "node TEXT PRIMARY KEY, kind TEXT NOT NULL, current_sha TEXT NOT NULL, seen REAL NOT NULL, "
        "job TEXT, target TEXT, state TEXT, started REAL, requested REAL, requested_by TEXT) WITHOUT ROWID;"
        # One row per operator edit. Heartbeats and enrollment defaults stay untouched.
        "CREATE TABLE IF NOT EXISTS node_sites ("
        "node TEXT NOT NULL, revision INTEGER NOT NULL, changed_at REAL NOT NULL, site TEXT, "
        "PRIMARY KEY(node,revision)) WITHOUT ROWID;"
        "CREATE TABLE IF NOT EXISTS operator_access ("
        "id INTEGER PRIMARY KEY CHECK(id=1), digest BLOB, revision INTEGER NOT NULL);")
    conn.commit()
    ensure_body_columns(conn)
    from . import kpi
    kpi.install(conn)
    # Give the planner stats so it picks the loose-index scan over a full (node,ts) scan for the
    # latest-value queries. analysis_limit caps the sampling so this stays cheap even on a large
    # hub DB (a few hundred index rows per table, not a full ANALYZE).
    try:
        conn.execute("PRAGMA analysis_limit=400")
        conn.execute("PRAGMA optimize")
    except sqlite3.OperationalError as e:
        # optimize is advisory; never let a stats hiccup stop the hub from starting.
        import sys
        print(f"[schema] PRAGMA optimize skipped: {e!r}", file=sys.stderr)
    from . import current
    current.install(conn)
    # The hub has one writer with bounded POSTs and retention batches. Keep
    # temporary statement journals in memory after large upgrade/index builds
    # have finished. The read connection and the node keep SQLite's default.
    if not conn.execute("SELECT 1 FROM sqlite_temp_master LIMIT 1").fetchone():
        conn.execute("PRAGMA temp_store=MEMORY")


_SQL_CACHE: dict[str, tuple[str, list[str]]] = {}


def _sql(table: str) -> tuple[str, list[str]]:
    """(insert_sql, body_cols), cached: _BODY is static so the SQL never changes.
    insert() is called several times per collect cycle, so skip re-parsing each time."""
    cached = _SQL_CACHE.get(table)
    if cached is None:
        cols = columns(table)
        sql = f"INSERT INTO {table} ({','.join(cols)},node) VALUES ({','.join('?' * (len(cols) + 1))})"
        cached = _SQL_CACHE[table] = (sql, cols)
    return cached


def insert(conn: sqlite3.Connection, table: str, rows: list[dict], node: str = config.NODE) -> None:
    """Generic INSERT of body columns + node. rows are dicts keyed by body column name."""
    sql, cols = _sql(table)
    conn.executemany(sql, [[r.get(c) for c in cols] + [node] for r in rows])


def insert_one(conn: sqlite3.Connection, table: str, row: dict, node: str = config.NODE) -> int:
    """INSERT a single row; return its rowid (used where a FK to it is needed, e.g. ping_runs)."""
    sql, cols = _sql(table)
    return conn.execute(sql, [row.get(c) for c in cols] + [node]).lastrowid
