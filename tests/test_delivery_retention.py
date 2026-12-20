"""Cross-boundary delivery tests. Every database and destination is local to the test."""

import gzip
import json
import sqlite3

import pytest

from smokemon import config, core, hub, hubapi, prune, schema, ship, storage

NOW = 2_000_000.0
OLD = NOW - 15 * 86400


def _incident(uid, ts, transition="open"):
    return {"uid": uid, "ts": ts, "signal": "ping.loss", "transition": transition,
            "severity": "info" if transition == "close" else "error"}


def _batch(table, columns, rows, generation="legacy"):
    return {"node": "pi", "generation": generation, "tables": {table: {"columns": columns, "rows": rows}}}


def test_ship_after_complete_prune_and_reimage(node_db, hub_conn, tmp_path, monkeypatch):
    """After a quiet fortnight even the first new incident must reach a former hub."""
    url = "https://hub.example/ingest"
    monkeypatch.setattr(hub, "_conn", hub_conn)
    monkeypatch.setattr(config, "HUBS", [(url, "test")])
    shipped = []

    def accept(url, secret, body):
        batch = json.loads(gzip.decompress(body))
        shipped.append(batch)
        assert hub.ingest(batch) == {"incidents": 2}
        assert hub.ingest(batch) == {"incidents": 0}
        return True

    monkeypatch.setattr(ship, "_post_body", accept)

    def send(db, uid, ts):
        schema.init_node(db)
        ship.init_state(db)
        schema.insert(db, "incidents", [_incident(uid, ts), _incident(uid, ts + 10, "close")], node="pi")
        db.commit()
        assert ship.drain(db) == 2

    send(node_db, "first", OLD)
    assert prune.prune(node_db, now=NOW, retention_days=14) == {"incidents": 2}
    assert ship.gather(node_db, config.hub_dest(url)) == ({}, {})
    send(node_db, "second", NOW)
    new = core.connect(str(tmp_path / "reimaged.db"))
    try:
        send(new, "third", NOW + 100)
    finally:
        new.close()
    assert shipped[0]["generation"] == shipped[1]["generation"] != shipped[2]["generation"]
    assert hub_conn.execute("SELECT uid,src_id FROM incidents ORDER BY id").fetchall() == [
        ("first", 1), ("first", 2), ("second", 3), ("second", 4), ("third", 1), ("third", 2)]


def test_node_upgrade_keeps_custom_columns_indexes_and_largest_cursor(tmp_db):
    conn = core.connect(str(tmp_db))
    conn.executescript("""
        CREATE TABLE heartbeats(id INTEGER PRIMARY KEY, ts REAL NOT NULL, node TEXT, old_extra TEXT);
        CREATE INDEX ix_custom_hb ON heartbeats(old_extra);
        INSERT INTO heartbeats VALUES(7, 100, 'pi', 'old build');
        CREATE TABLE incidents(id INTEGER PRIMARY KEY, ts REAL, uid TEXT, signal TEXT, transition TEXT, node TEXT);
        CREATE TABLE ship_state(dest TEXT, table_name TEXT, last_id INTEGER, PRIMARY KEY(dest, table_name));
        INSERT INTO ship_state VALUES ('a','incidents',99),('b','incidents',300),('b','heartbeats',4);
    """)
    schema.init_node(conn)
    assert schema.generation(conn) == "legacy"
    assert conn.execute("SELECT id,old_extra FROM heartbeats").fetchone() == (7, "old build")
    assert conn.execute("SELECT name FROM sqlite_master WHERE name='ix_custom_hb'").fetchone()
    assert ship._last(conn, "b", "incidents") == 300
    assert schema.insert_one(conn, "incidents", _incident("new", NOW)) == 301
    assert schema.insert_one(conn, "heartbeats", {"ts": NOW}) == 8
    conn.commit()
    schema.init_node(conn)
    assert schema.insert_one(conn, "incidents", _incident("new", NOW + 30, "close")) == 302
    conn.close()


def test_hub_upgrade_retains_old_delivery_identity_and_accepts_fresh_origins(hub_db, monkeypatch):
    conn = core.connect(str(hub_db))
    conn.executescript("""
        CREATE TABLE heartbeats(id INTEGER PRIMARY KEY, ts REAL NOT NULL, node TEXT, src_id INTEGER,
                                UNIQUE(node, src_id));
        INSERT INTO heartbeats(id,ts,node,src_id) VALUES(81,100,'pi',1);
        CREATE TABLE audit(ts REAL);
        CREATE TRIGGER watch AFTER INSERT ON heartbeats BEGIN INSERT INTO audit VALUES(NEW.ts); END;
    """)
    monkeypatch.setattr(hub, "_conn", conn)
    schema.init_hub(conn)
    schema.init_hub(conn)
    assert conn.execute("SELECT id,node,src_id,generation FROM heartbeats").fetchone() == (81, "pi", 1, "legacy")
    batch = _batch("heartbeats", ["id", "ts"], [[1, 100]])
    assert hub.ingest(batch) == {"heartbeats": 0}
    del batch["generation"]  # original protocol
    assert hub.ingest(batch) == {"heartbeats": 0}
    batch["generation"] = "new-source"
    assert hub.ingest(batch) == {"heartbeats": 1}
    assert hub.ingest(batch) == {"heartbeats": 0}
    assert conn.execute("SELECT ts FROM audit").fetchall() == [(100,)]
    conn.close()


def test_unexpected_old_schema_rolls_back_whole_upgrade(hub_db):
    conn = core.connect(str(hub_db))
    conn.executescript("""
        CREATE TABLE ext_events(id INTEGER PRIMARY KEY, ts REAL, node TEXT, src_id INTEGER, UNIQUE(node,src_id));
        INSERT INTO ext_events VALUES(15,100,'pi',26);
        CREATE TABLE device_facts(id INTEGER PRIMARY KEY, ts REAL);
    """)
    with pytest.raises(sqlite3.DatabaseError, match="upgrade rolled back"):
        schema.init_hub(conn)
    assert conn.execute("SELECT * FROM ext_events").fetchall() == [(15, 100, "pi", 26)]
    assert not conn.execute("SELECT name FROM sqlite_master WHERE name LIKE '_upgrade_%'").fetchall()
    conn.close()


def test_invalid_row_cannot_be_acknowledged_as_a_duplicate(hub_conn, monkeypatch):
    monkeypatch.setattr(hub, "_conn", hub_conn)
    batch = _batch("heartbeats", ["id", "ts"], [[1, NOW], [2, None]])
    with pytest.raises(sqlite3.IntegrityError):
        hub.ingest(batch)
    assert hub_conn.execute("SELECT COUNT(*) FROM heartbeats").fetchone() == (0,)
    assert hub_conn.execute("SELECT COUNT(*) FROM smoke_nodes").fetchone() == (0,)


def test_hub_pruning_keeps_live_context_and_last_known_inventory(hub_conn):
    db = hub_conn
    for node in ("pi", "silent"):
        schema.insert(db, "heartbeats", [{"ts": OLD}, {"ts": OLD + 5}], node=node)
        schema.insert(db, "device_facts", [{"key": k, "ts": OLD + t, "value": str(t)}
                                         for k in ("os", "model") for t in (0, 1)], node=node)
    for uid, end in (("live", None), ("ancient", OLD + 10), ("recent", NOW - 60)):
        schema.insert(db, "incidents", [_incident(uid, OLD)], node="pi")
        if end:
            schema.insert(db, "incidents", [_incident(uid, end, "close")], node="pi")
        schema.insert(db, "incident_samples",
                      [dict(ts=OLD, uid=uid, signal="ping.loss", phase="pre")], node="pi")
        schema.insert(db, "log_excerpts", [dict(ts=OLD, uid=uid, source="app")], node="pi")
        schema.insert(db, "ext_events", [dict(ts=OLD, uid=uid, source="app", event="failure")], node="pi")
    db.commit()
    assert storage.prune_hub(db, NOW, retention_days=0) == {}
    for _ in range(10):
        assert all(v <= 1 for v in storage.prune_hub(db, NOW, 14, batch_size=1).values())
    assert db.execute("SELECT node,ts FROM heartbeats ORDER BY node").fetchall() == [
        ("pi", OLD + 5), ("silent", OLD + 5)]
    assert db.execute("SELECT node,key,value FROM device_facts ORDER BY node,key").fetchall() == [
        ("pi", "model", "1"), ("pi", "os", "1"), ("silent", "model", "1"), ("silent", "os", "1")]
    assert db.execute("SELECT uid,state FROM smoke_current ORDER BY uid").fetchall() == [
        ("live", "ongoing"), ("recent", "closed")]
    for t in ("log_excerpts", "ext_events", "incident_samples"):
        assert db.execute(f"SELECT uid FROM {t} ORDER BY uid").fetchall() == [("live",), ("recent",)]
    assert db.execute("SELECT COUNT(*) FROM incidents").fetchone() == (3,)


def test_hub_receipts_survive_pruning_without_discarding_late_missing_ids(hub_conn, monkeypatch):
    monkeypatch.setattr(hub, "_conn", hub_conn)
    a = _batch("heartbeats", ["id", "ts"], [[1, OLD], [3, OLD + 2], [4, NOW]])
    late = _batch("heartbeats", ["id", "ts"], [[2, OLD + 1]])
    assert hub.ingest(a) == {"heartbeats": 3}
    assert storage.prune_hub(hub_conn, NOW, 14) == {"heartbeats": 2}
    assert hub.ingest(a) == {"heartbeats": 0}
    assert hub.ingest(late) == {"heartbeats": 1}
    assert storage.prune_hub(hub_conn, NOW, 14) == {"heartbeats": 1}
    assert hub_conn.execute("SELECT lo,hi FROM ship_retired").fetchall() == [(1, 3)]
    assert hub.ingest(late) == {"heartbeats": 0}
    assert hub.ingest({**late, "generation": "new"}) == {"heartbeats": 1}


def test_old_pinned_incident_closing_mid_scan_is_not_reopened(hub_conn):
    db = hub_conn
    schema.insert(db, "incidents", [_incident("u", OLD)], node="pi")
    db.commit()
    assert storage.prune_hub(db, NOW, 14, 1) == {}
    schema.insert(db, "incidents", [_incident("u", OLD + 1, "close")], node="pi")
    db.commit()
    assert storage.prune_hub(db, NOW, 14, 1) == {}
    assert db.execute("SELECT transition FROM incidents ORDER BY id").fetchall() == [("open",), ("close",)]
    for _ in range(4):
        storage.prune_hub(db, NOW, 14, 1)
    assert not db.execute("SELECT * FROM smoke_current").fetchall()


def test_node_preserves_active_incident_and_expires_excluded_logs(node_db, monkeypatch):
    monkeypatch.setattr(config, "SHIP_EXCLUDE", {"log_excerpts"})
    ship.init_state(node_db)
    schema.insert(node_db, "incidents", [_incident("u", OLD)])
    schema.insert(node_db, "log_excerpts", [dict(ts=OLD, source="unlinked"), dict(ts=OLD, uid="u", source="linked")])
    ship._set_last(node_db, "d", "incidents", 1)
    node_db.commit()
    assert prune.prune(node_db, NOW, 14, True, ["d"]) == {"log_excerpts": 1}
    assert node_db.execute("SELECT uid FROM incidents").fetchall() == [("u",)]
    assert node_db.execute("SELECT source FROM log_excerpts").fetchall() == [("linked",)]


def test_diagnostics_read_only_and_bounded(hub_conn, hub_db, monkeypatch):
    schema.insert(hub_conn, "heartbeats", [{"ts": OLD + i} for i in range(5000)])
    hub_conn.commit()
    monkeypatch.setattr(config, "HUB_RETENTION_DAYS", 14)
    assert storage.prune_hub(hub_conn, NOW, batch_size=80) == {"heartbeats": 80}
    ro = core.connect_ro(str(hub_db))
    try:
        ro.set_progress_handler(lambda: 1, 2000)  # fail on a full history scan
        data = storage.diagnostics(ro, NOW + 2000)
        ro.set_progress_handler(None, 0)
        assert data["oldest_heartbeat_ts"] == OLD + 80
        assert data["last_prune_ts"] == NOW and data["last_pruned_rows"] == 80
        assert "Hub retention sweep overdue" in data["warnings"]
        assert data["logical_bytes"] > 0 and data["disk_free_bytes"] > 0
        sizes = storage.table_sizes(ro)
        if sizes is not None:
            assert sizes["heartbeats"] > sizes["incidents"]
    finally:
        ro.close()


def test_log_backlog_uses_small_batches_and_complete_delivery(node_db, monkeypatch):
    ship.init_state(node_db)
    schema.insert(node_db, "log_excerpts", [dict(ts=OLD + i, source="app") for i in range(7)])
    node_db.commit()
    monkeypatch.setattr(config, "LOGEXCERPT_MAX_BYTES", 512 * 1024)
    seen = []

    def accept(url, secret, body):
        seen.append(len(json.loads(gzip.decompress(body))["tables"]["log_excerpts"]["rows"]))
        return True

    monkeypatch.setattr(ship, "_post_body", accept)
    assert ship.drain(node_db, [("https://example.invalid", "test")]) == 7
    assert seen == [2, 2, 2, 1]


def test_offline_compact_reclaims_free_pages_without_pruning_or_resetting_ids(tmp_db):
    conn = core.connect(str(tmp_db))
    schema.init_node(conn)
    generation = schema.generation(conn)
    schema.insert(conn, "log_excerpts", [dict(ts=OLD, source="app", excerpt="x" * 8192) for _ in range(500)])
    conn.execute("DELETE FROM log_excerpts WHERE id<>1")
    conn.commit()
    with pytest.raises(RuntimeError, match="exclusive"):
        storage.compact(tmp_db)
    conn.close()
    result = storage.compact(tmp_db)
    assert result["before_bytes"] > result["after_bytes"]
    assert result["reclaimed_bytes"] > 3 * 1024**2
    conn = core.connect(str(tmp_db))
    assert schema.generation(conn) == generation
    assert conn.execute("SELECT id,ts FROM log_excerpts").fetchall() == [(1, OLD)]
    assert schema.insert_one(conn, "log_excerpts", dict(ts=NOW, source="app")) == 501
    conn.close()


def test_compact_rejects_missing_or_unrelated_db_and_low_disk(hub_db, monkeypatch):
    from types import SimpleNamespace
    with pytest.raises(FileNotFoundError):
        storage.compact(hub_db)
    assert not hub_db.exists()
    conn = core.connect(str(hub_db))
    conn.execute("CREATE TABLE unrelated(a TEXT)")
    conn.close()
    with pytest.raises(ValueError, match="Smokemon"):
        storage.compact(hub_db)
    conn = core.connect(str(hub_db))
    schema.init_hub(conn)
    conn.close()
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda path: SimpleNamespace(free=0))
    with pytest.raises(RuntimeError, match="insufficient"):
        storage.compact(hub_db)


def test_hub_prune_objects_remain_consistent_as_evidence_pages_out(hub_conn):
    schema.insert(hub_conn, "incidents", [_incident("a", OLD), _incident("a", OLD + 5, "close")], node="pi")
    schema.insert(hub_conn, "incident_samples", [
        dict(ts=OLD + i, uid="a", signal="ping.loss", phase="during") for i in range(4)], node="pi")
    hub_conn.commit()
    for remaining in (3, 2, 1, 0):
        storage.prune_hub(hub_conn, NOW, 14, batch_size=1)
        assert hub_conn.execute("SELECT count(*) FROM incident_samples").fetchone()[0] == remaining
        assert hub_conn.execute("SELECT count(*) FROM smoke_orphans").fetchone()[0] == 0
    for _ in range(4):
        storage.prune_hub(hub_conn, NOW, 14, batch_size=1)
    assert hub_conn.execute("SELECT count(*) FROM smoke_current").fetchone()[0] == 0


def test_clock_step_cannot_remove_the_close_before_its_opener(hub_conn):
    schema.insert(hub_conn, "incidents", [_incident("a", NOW), _incident("a", OLD, "close")], node="pi")
    hub_conn.commit()
    assert storage.prune_hub(hub_conn, NOW, 14) == {}
    assert hub_conn.execute("SELECT state FROM smoke_current").fetchall() == [("closed",)]
    for _ in range(5):
        storage.prune_hub(hub_conn, NOW + 15 * 86400, 14, batch_size=1)
    assert hub_conn.execute("SELECT COUNT(*) FROM smoke_current").fetchone()[0] == 0


@pytest.mark.parametrize("terminal,state", [("close", "closed"), ("expired", "expired")])
def test_late_terminal_stays_available_until_alert_processing(hub_conn, terminal, state):
    schema.insert(hub_conn, "incidents", [_incident("a", OLD), _incident("a", OLD + 5, terminal)], node="pi")
    hub_conn.execute("INSERT INTO alert_state(key,node,notified_ts) VALUES('a','pi',?)", (OLD,))
    hub_conn.commit()
    assert storage.prune_hub(hub_conn, NOW, 14) == {}
    assert hub_conn.execute("SELECT state FROM smoke_current").fetchall() == [(state,)]
    hub_conn.execute("DELETE FROM alert_state WHERE key='a'")
    hub_conn.commit()
    assert storage.prune_hub(hub_conn, NOW, 14) == {"incidents": 2}


@pytest.mark.parametrize("role", ["hub", "node"])
def test_retention_cannot_turn_a_silent_probe_healthy(role, hub_conn, node_db):
    conn = hub_conn if role == "hub" else node_db
    schema.insert(conn, "heartbeats", [dict(ts=NOW - 1, interval_s=300, signals=6)], node="pi")
    schema.insert(conn, "incidents", [_incident("a", OLD), _incident("a", OLD + 700, "stale")], node="pi")
    schema.insert(conn, "incident_samples", [dict(ts=OLD, uid="a", signal="ping.loss", phase="pre")], node="pi")
    schema.insert(conn, "log_excerpts", [dict(ts=OLD, uid="a", source="app")], node="pi")
    conn.commit()
    if role == "hub":
        assert storage.prune_hub(conn, NOW, 14) == {}
    else:
        assert prune.prune(conn, NOW, 14, require_shipped=False) == {}
    assert hubapi.fleet(conn, NOW)[0]["state"] == "incomplete"
    assert hubapi.incidents_feed(conn, now=NOW, scope="active")["counts"]["unknown"] == 1
    schema.insert(conn, "incidents", [_incident("a", NOW, "reopen")], node="pi")
    conn.commit()
    detail = hubapi.incident_detail(conn, "a", NOW + 1)
    assert [r["transition"] for r in detail["transitions"]] == ["open", "stale", "reopen"]
    assert len(detail["samples"]) == len(detail["evidence"]) == 1


def test_proxy_http_200_is_not_a_delivery_ack(node_db, monkeypatch):
    from io import BytesIO

    ship.init_state(node_db)
    schema.insert(node_db, "heartbeats", [dict(ts=NOW)])
    node_db.commit()
    url = "https://hub.invalid/ingest"
    page = BytesIO(b"<html>Please log in</html>")
    page.status = 200
    monkeypatch.setattr(ship.urllib.request, "urlopen", lambda req, timeout: page)
    assert ship.drain(node_db, [(url, "test")]) == 0
    assert ship._last(node_db, config.hub_dest(url), "heartbeats") == 0
    ack = BytesIO(b'{"ok":true,"counts":{"heartbeats":0}}')
    ack.status = 200
    monkeypatch.setattr(ship.urllib.request, "urlopen", lambda req, timeout: ack)
    assert ship.drain(node_db, [(url, "test")]) == 1


@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("generation,ts,retire", [
    ("replacement", OLD + 30, True),
    ("legacy", NOW, False),
    ("replacement", OLD, False),
    ("replacement", NOW + 3600, False),
])
def test_unresolved_retention_requires_a_later_replacement_heartbeat(
        hub_conn, monkeypatch, stale, generation, ts, retire):
    monkeypatch.setattr(hub, "_conn", hub_conn)
    rows = [_incident("x", OLD + 1)]
    if stale:
        rows.append(_incident("x", OLD + 10, "stale"))
    schema.insert(hub_conn, "incidents", rows, node="pi")
    schema.insert(hub_conn, "incident_samples", [dict(ts=OLD, uid="x", signal="ping.loss", phase="pre")], node="pi")
    schema.insert(hub_conn, "log_excerpts", [dict(ts=OLD, uid="x", source="worker")], node="pi")
    hub_conn.commit()
    assert storage.prune_hub(hub_conn, NOW, 14) == {}
    # A same-timestamp heartbeat with a higher hub ID wins, as in the live view.
    if retire:
        hub.ingest(_batch("heartbeats", ["id", "ts"], [[1, ts]], "legacy"))
    hub.ingest(_batch("heartbeats", ["id", "ts"], [[1, ts]], generation))
    for _ in range(5):
        storage.prune_hub(hub_conn, NOW, 14, batch_size=1)
    for table in ("smoke_current", "incidents", "incident_samples", "log_excerpts"):
        assert bool(hub_conn.execute(f"SELECT 1 FROM {table} WHERE uid='x'").fetchone()) is not retire
    assert hub_conn.execute("SELECT COUNT(*) FROM smoke_orphans").fetchone() == (0,)
