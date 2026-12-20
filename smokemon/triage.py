"""Hub-only operator actions. No changes to the node transition log."""

from __future__ import annotations

import time

MAX_AHEAD_S = 30 * 86400  # how far ahead a maintenance window may be scheduled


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
    _add_window_start(conn)


def _add_window_start(conn):
    """Give maintenance rows a start time so a window can be scheduled ahead (additive).

    Before this column, the newest maintenance row of a node was its whole state: a later row
    replaced an earlier window, and "0 minutes" ended it. Windows are now independent, so on
    upgrade every row that a later one replaced is trimmed to end where its successor began.
    Nothing that was inactive becomes active, and nothing active changes."""
    columns = {r[1] for r in conn.execute("PRAGMA table_info(operator_actions)")}
    if "from_ts" in columns:
        return
    with conn:
        conn.execute("ALTER TABLE operator_actions ADD COLUMN from_ts REAL")
        conn.execute("""
            UPDATE operator_actions SET until_ts=(
                SELECT min(b.ts) FROM operator_actions b
                WHERE b.node=operator_actions.node AND b.action='maintenance' AND b.id>operator_actions.id)
            WHERE action='maintenance' AND until_ts>(
                SELECT min(b.ts) FROM operator_actions b
                WHERE b.node=operator_actions.node AND b.action='maintenance' AND b.id>operator_actions.id)""")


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
    until = start = window = None
    if action == "maintenance":
        minutes = payload.get("minutes")
        if type(minutes) is not int or not 0 <= minutes <= 10080:
            raise ValueError("duration must be 0 to 10080 minutes")
        if not isinstance(node, str) or not conn.execute("SELECT 1 FROM smoke_nodes WHERE node=?", (node,)).fetchone():
            raise ValueError("unknown node")
        start = payload.get("starts_at")
        if start is None:
            start = now
        elif type(start) not in (int, float) or not now - 300 <= start <= now + MAX_AHEAD_S:
            raise ValueError("a window can start at most 30 days ahead")
        start = max(float(start), now)
        if start > now and not minutes:
            raise ValueError("a scheduled window needs a duration")
        uid = None
        until = start + minutes * 60
    elif action == "maintenance_cancel":
        window = payload.get("window")
        if type(window) is not int:
            raise ValueError("missing window id")
        # A cancelled window keeps its row with until_ts at its start, so it no longer matches.
        row = conn.execute("SELECT node FROM operator_actions WHERE id=? AND action='maintenance' AND until_ts>? "
                           "AND until_ts>coalesce(from_ts,ts)", (window, now)).fetchone()
        if not row:
            raise ValueError("no such upcoming or active window")
        node, uid = row[0], None
        note = note or f"cancelled window {window}"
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
            conn.execute(
                "DELETE FROM operator_actions WHERE action='maintenance' AND until_ts<=? AND ts<?",
                (now, now - 7 * 86400),
            )
            if start <= now:
                # Starting now replaces whatever window is running: "60 minutes" sets the end, and
                # "0 minutes" ends maintenance. Scheduled windows ahead are left alone.
                conn.execute(
                    "UPDATE operator_actions SET until_ts=? WHERE action='maintenance' AND node=? "
                    "AND coalesce(from_ts,ts)<=? AND until_ts>?", (now, node, now, now))
        elif action == "maintenance_cancel":
            # End it now, or before it starts if it is still ahead; the cancel row below is the record.
            conn.execute("UPDATE operator_actions SET until_ts=max(coalesce(from_ts,ts),?) WHERE id=?", (now, window))
        conn.execute(
            "INSERT INTO operator_actions(ts,node,uid,action,note,until_ts,from_ts) VALUES(?,?,?,?,?,?,?)",
            (now, node, uid, action, note, until, start if action == "maintenance" else None),
        )
    return {"ok": True, "action": action, "node": node, "uid": uid, "until_ts": until,
            "from_ts": start if action == "maintenance" else None}


def enabled(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name='operator_actions'").fetchone() is not None


def maintenance(conn, now):
    """node -> end of the maintenance window it is in at `now`. Works for any past `now` too."""
    if not enabled(conn):
        return {}
    return dict(
        conn.execute(
            "SELECT node, max(until_ts) FROM operator_actions WHERE action='maintenance' "
            "AND coalesce(from_ts,ts)<=? AND until_ts>? GROUP BY node",
            (now, now),
        )
    )


def windows(conn, now, node=None):
    """Maintenance windows that are running or still to come, soonest first."""
    if not enabled(conn):
        return []
    sql = ("SELECT id,node,coalesce(from_ts,ts),until_ts,note,ts FROM operator_actions "
           "WHERE action='maintenance' AND until_ts>? AND until_ts>coalesce(from_ts,ts)")
    params = [now]
    if node:
        sql += " AND node=?"
        params.append(node)
    return [dict(id=i, node=n, from_ts=f, until_ts=u, note=text, created_ts=c,
                 state="active" if f <= now else "scheduled")
            for i, n, f, u, text, c in conn.execute(sql + " ORDER BY 3,1 LIMIT 200", params)]


def notes(conn, uid):
    if not enabled(conn):
        return []
    return [
        dict(ts=t, action=a, note=text)
        for t, a, text in conn.execute(
            "SELECT ts,action,note FROM operator_actions WHERE uid=? ORDER BY id DESC LIMIT 100", (uid,)
        )
    ]


def acknowledged(conn, uid, until=None):
    """Whether the latest ack/unack for `uid` is an ack; with `until`, only actions made by then."""
    if not enabled(conn):
        return False
    sql = "SELECT action FROM operator_actions WHERE uid=? AND action IN ('ack','unack')"
    params = [uid]
    if until is not None:
        sql += " AND ts<=?"
        params.append(until)
    row = conn.execute(sql + " ORDER BY id DESC LIMIT 1", params).fetchone()
    return bool(row and row[0] == "ack")
