"""Hub-only operator actions. No changes to the node transition log."""

from __future__ import annotations

import time


def install(conn):
    conn.executescript("""
    CREATE INDEX IF NOT EXISTS ix_events_incident ON ext_events(uid,ts) WHERE uid IS NOT NULL;
    CREATE INDEX IF NOT EXISTS ix_logs_incident ON log_excerpts(uid,ts) WHERE uid IS NOT NULL;
    CREATE TABLE IF NOT EXISTS operator_actions (
        id INTEGER PRIMARY KEY, ts REAL NOT NULL, node TEXT NOT NULL, uid TEXT,
        action TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', until_ts REAL);
    CREATE INDEX IF NOT EXISTS operator_incident ON operator_actions(uid,id);
    CREATE INDEX IF NOT EXISTS operator_maintenance ON operator_actions(until_ts) WHERE action='maintenance';
    CREATE TRIGGER IF NOT EXISTS operator_retire AFTER DELETE ON smoke_current BEGIN
        DELETE FROM operator_actions WHERE uid=OLD.uid AND node=OLD.node;
    END;
    CREATE INDEX IF NOT EXISTS operator_node ON operator_actions(node,action,id);
    """)


def record(conn, payload, now=None):
    """Append one local operator action. Untrusted API requests never select SQL."""
    now = time.time() if now is None else now
    if not isinstance(payload, dict):
        raise ValueError("expected an object")
    action = payload.get("action")
    node = payload.get("node")
    uid = payload.get("uid")
    note = payload.get("note", "")
    if not isinstance(note, str) or len(note) > 2000:
        raise ValueError("use at most 2000 characters")
    note = note.strip()
    until = None
    if action == "maintenance":
        minutes = payload.get("minutes")
        if type(minutes) is not int or not 0 <= minutes <= 10080:
            raise ValueError("duration must be 0 to 10080 minutes")
        if not isinstance(node, str) or not conn.execute("SELECT 1 FROM smoke_nodes WHERE node=?", (node,)).fetchone():
            raise ValueError("unknown node")
        uid = None
        until = now + minutes * 60
    elif action in ("ack", "unack", "comment", "cause"):
        if not isinstance(uid, str) or not uid:
            raise ValueError("missing incident uid")
        if action in ("comment", "cause") and not note:
            raise ValueError("enter a note")
        row = conn.execute("SELECT node FROM incidents WHERE uid=? LIMIT 1", (uid,)).fetchone()
        if not row:
            raise ValueError("unknown incident")
        node = row[0]
    else:
        raise ValueError("unknown action")
    with conn:
        if action == "maintenance":
            # Never revive an earlier window when a newer cancellation expires.
            conn.execute(
                "DELETE FROM operator_actions WHERE action='maintenance' AND until_ts<=? AND ts<?",
                (now, now - 7 * 86400),
            )
        conn.execute(
            "INSERT INTO operator_actions(ts,node,uid,action,note,until_ts) VALUES(?,?,?,?,?,?)",
            (now, node, uid, action, note, until),
        )
    return {"ok": True, "action": action, "node": node, "uid": uid, "until_ts": until}


def enabled(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name='operator_actions'").fetchone() is not None


def maintenance(conn, now):
    if not enabled(conn):
        return {}
    return dict(
        conn.execute(
            "SELECT a.node, a.until_ts FROM operator_actions a WHERE a.action='maintenance' "
            "AND a.until_ts>? AND a.id=(SELECT max(id) FROM operator_actions b WHERE b.node=a.node "
            "AND b.action='maintenance')",
            (now,),
        )
    )


def notes(conn, uid):
    if not enabled(conn):
        return []
    return [
        dict(ts=t, action=a, note=text)
        for t, a, text in conn.execute(
            "SELECT ts,action,note FROM operator_actions WHERE uid=? ORDER BY id DESC LIMIT 100", (uid,)
        )
    ]


def acknowledged(conn, uid):
    if not enabled(conn):
        return False
    row = conn.execute(
        "SELECT action FROM operator_actions WHERE uid=? AND action IN ('ack','unack') ORDER BY id DESC LIMIT 1", (uid,)
    ).fetchone()
    return bool(row and row[0] == "ack")
