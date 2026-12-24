"""Compact dashboard reads must agree with the full transition reducer."""

import pytest

from smokemon import analyze, apissues, current, hubapi, query


def _insert(conn, node, rows):
    conn.executemany("""
        INSERT INTO incidents(node,uid,src_id,ts,transition,severity,worst_value,
                              opened_ts,duration_s,signal,entity,rule_hash,threshold,
                              detail,ping_iface,ping_gateway,value)
        VALUES (?, 'flap', ?,?,?,?,?,?,?, 'ping.loss','1.1.1.1',?,?,?,?, '10.0.0.1', 42)
    """, [(node, *row, f"rule-{row[0]}", row[0], f"event-{row[0]}", f"wlan{row[0]}") for row in rows])


def _view(incident):
    transitions = incident["transitions"]
    return (
        {k: v for k, v in incident.items() if k != "transitions"},
        transitions[0], transitions[-1], apissues._opening(incident),
        analyze.diagnosis(incident, [dict(ts=100, signal="ping.gateway_loss", entity="10.0.0.1", value=0)]),
    )


@pytest.mark.parametrize("cut", [99, 100, 109, 110, 125, 130, 145, 150, 160, 200])
def test_summary_preserves_source_order_metadata_and_replay_cut(hub_conn, cut):
    # Arrival order, wall time and source sequence differ. A late transition
    # can carry the last peak or opening time without being the last row.
    _insert(hub_conn, "a", [
        (4, 125, "reopen", "crit", 71, 108, None),
        (1, 100, "open", "warn", 50, 100, None),
        (3, 130, "close", "info", 75, None, 30),
        (2, 110, "update", "warn", 59, 105, None),
        (5, 140, "update", "warn", 68, None, None),
        (6, 150, "persistent", "warn", None, None, None),
        (7, 160, "stale", "info", None, None, 52),
        (8, 200, "expired", "info", None, None, None),
    ])
    _insert(hub_conn, "b", [(1, 90, "open", "error", 90, 90, None)])
    picked = ("SELECT node,uid FROM smoke_current", [])
    original = query.load_incidents(hub_conn, 0, cut, picked=picked)
    summary = query.load_incidents(hub_conn, 0, cut, picked=picked, summary=True)
    assert list(map(_view, summary)) == list(map(_view, original))


def test_incomplete_stream_falls_back_only_for_that_node(hub_conn):
    _insert(hub_conn, "incomplete", [
        (1, 100, "close", "info", 50, 50, 50),
        (2, 110, "reopen", None, 60, 50, None),
        (3, 120, "update", "crit", 80, 50, None),
        (4, 130, "persistent", "warn", 80, 50, None),
    ])
    _insert(hub_conn, "normal", [
        (1, 100, "open", "warn", 50, 100, None),
        (2, 110, "close", "info", 50, 100, 10),
        (3, 120, "reopen", "crit", 80, 100, None),
    ])
    picked = current.selection(0, 150, scope="active")
    normal, partial = query.load_incidents(hub_conn, 0, 150, picked=picked, summary=True)
    full, original = query.load_incidents(hub_conn, 0, 150, picked=picked)
    assert partial == original and partial["severity"] == "crit"
    assert len(normal["transitions"]) == 2 and _view(normal) == _view(full)


def test_long_flap_seeks_endpoints_and_public_feed_keeps_full_history(seed):
    db = seed.conn
    seed.heartbeat("pi", 5001)
    _insert(db, "pi", [(k, 100+k, "open" if k == 1 else "reopen" if k % 2 else "close",
                        "crit" if k % 2 else "info", 75, 101, None if k % 2 else k-1)
                       for k in range(1, 4002)])
    db.execute("ANALYZE")
    picked = current.selection(0, 5100, scope="active")
    steps = []
    db.set_progress_handler(lambda: steps.append(1), 100)
    try:
        summary, = query.load_incidents(db, 0, 5100, picked=picked, summary=True)
    finally:
        db.set_progress_handler(None, 0)
    assert len(steps) < 100, "dashboard summary scanned the flap history"
    assert [t["ts"] for t in summary["transitions"]] == [101, 4101]
    original, = query.load_incidents(db, 0, 5100, picked=picked)
    assert _view(summary) == _view(original)
    feed = hubapi.incidents_feed(db, now=5100)
    assert len(feed["incidents"][0]["transitions"]) == 4001
    before = hubapi.overview(db, 5100), hubapi.replay_marks(db, 5100)
    # Read-only tools may open a database before the next hub schema upgrade.
    db.execute("DROP INDEX ix_incidents_uid_node_source")
    assert query.load_incidents(db, 0, 5100, picked=picked, summary=True) == [original]
    assert (hubapi.overview(db, 5100), hubapi.replay_marks(db, 5100)) == before
