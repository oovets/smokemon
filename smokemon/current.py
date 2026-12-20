"""Small, rebuildable SQLite indexes for the live views.

The transition log is authoritative. Both local writes and hub replay go through
these triggers, in the same transaction. Hub arrival order is not source order.
The projection stores pointers and keys, never copies evidence or log bodies.
"""

from __future__ import annotations


def available(conn):
    return (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='smoke_current'").fetchone() is not None
    )


def install(conn):
    hub = any(r[1] == "src_id" for r in conn.execute("PRAGMA table_info(incidents)"))
    if hub:
        from . import triage
    if available(conn):
        if hub:
            triage.install(conn)
        return
    # A hub row with no src_id was written by a direct, local importer.
    seq = "coalesce(src_id, id)" if hub else "id"
    new_seq = "coalesce(NEW.src_id, NEW.id)" if hub else "NEW.id"

    def projection(f, sequence):
        columns = f"""{f}node, {f}uid, CASE {f}transition
          WHEN 'close' THEN 'closed' WHEN 'stale' THEN 'unknown'
          WHEN 'expired' THEN 'expired' ELSE 'ongoing' END,
          {f}id, {sequence}, {f}ts, coalesce({f}opened_ts, {f}ts)"""
        values = f"VALUES({columns})" if f else f"SELECT {columns} FROM incidents WHERE node IS NOT NULL"
        return f"""
        INSERT INTO smoke_current(node, uid, state, last_id, source_seq, last_ts, opened_ts)
        {values}
        ON CONFLICT(node,uid) DO UPDATE SET
          state=excluded.state, last_id=excluded.last_id, source_seq=excluded.source_seq,
          last_ts=excluded.last_ts, opened_ts=excluded.opened_ts
        WHERE excluded.source_seq>smoke_current.source_seq;
        """

    # Build once on upgrade, atomically with installing the triggers. Keep
    # updates to the node roster off the heartbeat table's hot read path.
    ddl = f"""
    BEGIN IMMEDIATE;
    CREATE TABLE smoke_current (
      node TEXT, uid TEXT, state TEXT NOT NULL, last_id INTEGER NOT NULL,
      source_seq INTEGER NOT NULL, last_ts REAL NOT NULL, opened_ts REAL NOT NULL,
      PRIMARY KEY(node,uid)) WITHOUT ROWID;
    {projection("", seq)}
    CREATE INDEX smoke_active ON smoke_current(node, opened_ts DESC, uid)
      WHERE state IN ('ongoing','unknown');
    CREATE INDEX smoke_history ON smoke_current(last_ts DESC, node, uid)
      WHERE state IN ('closed','expired');
    CREATE INDEX smoke_history_node ON smoke_current(node, last_ts DESC, uid)
      WHERE state IN ('closed','expired');
    CREATE TABLE smoke_nodes(node TEXT PRIMARY KEY) WITHOUT ROWID;
    INSERT OR IGNORE INTO smoke_nodes SELECT node FROM heartbeats WHERE node IS NOT NULL;
    INSERT OR IGNORE INTO smoke_nodes SELECT node FROM ext_events WHERE node IS NOT NULL;
    INSERT OR IGNORE INTO smoke_nodes SELECT node FROM smoke_current;
    CREATE TRIGGER smoke_heartbeat AFTER INSERT ON heartbeats WHEN NEW.node IS NOT NULL BEGIN
      INSERT INTO smoke_nodes VALUES(NEW.node) ON CONFLICT DO NOTHING;
    END;
    CREATE TRIGGER smoke_event AFTER INSERT ON ext_events WHEN NEW.node IS NOT NULL BEGIN
      INSERT INTO smoke_nodes VALUES(NEW.node) ON CONFLICT DO NOTHING;
    END;
    CREATE TRIGGER smoke_transition AFTER INSERT ON incidents WHEN NEW.node IS NOT NULL BEGIN
      INSERT INTO smoke_nodes VALUES(NEW.node) ON CONFLICT DO NOTHING;
      {projection("NEW.", new_seq)}
    END;
    CREATE TRIGGER smoke_remove AFTER DELETE ON incidents WHEN NOT EXISTS
      (SELECT 1 FROM incidents WHERE uid=OLD.uid AND node=OLD.node) BEGIN
      DELETE FROM smoke_current WHERE node=OLD.node AND uid=OLD.uid;
    END;
    CREATE TABLE smoke_orphans(id INTEGER PRIMARY KEY, node TEXT, uid TEXT, ts REAL);
    CREATE INDEX smoke_orphans_parent ON smoke_orphans(node,uid);
    INSERT INTO smoke_orphans SELECT id,node,uid,ts FROM incident_samples s WHERE NOT EXISTS
      (SELECT 1 FROM smoke_current c WHERE c.node=s.node AND c.uid=s.uid);
    CREATE TRIGGER smoke_sample_insert AFTER INSERT ON incident_samples WHEN NOT EXISTS
      (SELECT 1 FROM smoke_current WHERE node=NEW.node AND uid=NEW.uid) BEGIN
      INSERT INTO smoke_orphans VALUES(NEW.id,NEW.node,NEW.uid,NEW.ts);
    END;
    CREATE TRIGGER smoke_orphan_resolved AFTER INSERT ON incidents BEGIN
      DELETE FROM smoke_orphans WHERE node=NEW.node AND uid=NEW.uid;
    END;
    CREATE TRIGGER smoke_sample_delete AFTER DELETE ON incident_samples BEGIN
      DELETE FROM smoke_orphans WHERE id=OLD.id;
    END;
    CREATE TRIGGER smoke_new_orphans AFTER DELETE ON incidents WHEN NOT EXISTS
      (SELECT 1 FROM incidents WHERE uid=OLD.uid AND node=OLD.node) BEGIN
      INSERT OR IGNORE INTO smoke_orphans SELECT id,node,uid,ts FROM incident_samples
      WHERE node=OLD.node AND uid=OLD.uid;
    END;
    COMMIT;
    """
    try:
        conn.executescript(ddl)
        if hub:
            triage.install(conn)
    except Exception:
        conn.rollback()
        raise


def selection(since, until, node=None, scope="all", limit=None, min_severity=1, offset=0):
    """Select UIDs before loading the original transitions. Live precedes closed history."""
    if scope == "all":
        # Page each ordered index separately. A combined OR and ORDER BY
        # forces a sort of the entire history even for the first page.
        take = None if limit is None else offset + limit
        active, a = selection(since, until, node, "active", take, min_severity)
        history, b = selection(since, until, node, "history", take, min_severity)
        sql = f"SELECT * FROM ({active}) UNION ALL SELECT * FROM ({history})"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            b.extend((limit, offset))
        return sql, a + b

    where = ["c.last_ts<=?"]
    params = [until]
    if node:
        where.append("c.node=?")
        params.append(node)
    if scope == "history":
        where.extend(["c.state IN ('closed','expired')", "c.last_ts>=?"])
        params.append(since)
        order = "c.last_ts DESC"
        index = "smoke_history_node" if node else "smoke_history"
    else:
        where.append("c.state IN ('ongoing','unknown')")
        order = "c.opened_ts DESC"
        index = "smoke_active"
    join = ""
    if min_severity > 1:
        # Only the opener is guaranteed to carry the severity on old databases.
        join = """JOIN incidents o ON o.id=(
            SELECT i.id FROM incidents i WHERE i.uid=c.uid AND i.node=c.node
            AND i.transition IN ('open','reopen') ORDER BY i.ts DESC,i.id DESC LIMIT 1)"""
        from .analyze import SEVERITY_RANK

        cases = " ".join(f"WHEN '{word}' THEN {rank}" for word, rank in SEVERITY_RANK.items())
        where.append(f"(CASE lower(o.severity) {cases} ELSE 2 END)>=?")
        params.append(min_severity)
    # With a node filter SQLite can otherwise prefer the primary key and
    # walk every historical row for that node, even after ANALYZE.
    sql = f"SELECT c.node,c.uid FROM smoke_current c INDEXED BY {index} {join} WHERE " + " AND ".join(where)
    if limit is not None:
        sql += f" ORDER BY {order},c.node,c.uid LIMIT ? OFFSET ?"
        params.extend([limit, offset])
    return sql, params
