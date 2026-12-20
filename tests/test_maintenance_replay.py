"""Scheduled maintenance windows and the overview at a past moment (time travel)."""

import json
import sqlite3
import threading
import time
import urllib.error
import urllib.request

import pytest

from smokemon import alerts, config, core, hub, hubapi, schema, triage

NOW = 1_000_000.0


# ---------- maintenance windows ----------

@pytest.fixture
def node_pi(seed):
    seed.heartbeat("pi", NOW - 1, interval_s=60)
    return seed.conn


def test_upgrade_keeps_what_the_newest_row_meant(tmp_path):
    """Before windows had a start, the newest row of a node replaced earlier ones."""
    db = sqlite3.connect(tmp_path / "old.db")
    db.execute("CREATE TABLE operator_actions (id INTEGER PRIMARY KEY, ts REAL NOT NULL, node TEXT NOT NULL, "
               "uid TEXT, action TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', until_ts REAL)")
    rows = [(0, "pi", 36000), (60, "pi", 660),       # 10 hours, then changed to 10 minutes
            (0, "nas", 36000), (60, "nas", 36060), (120, "nas", 120)]  # set, set, then ended
    db.executemany("INSERT INTO operator_actions(ts,node,action,until_ts) VALUES(?,?,'maintenance',?)", rows)
    triage._add_window_start(db)
    triage._add_window_start(db)  # idempotent
    assert triage.maintenance(db, 300) == {"pi": 660}
    assert triage.maintenance(db, 700) == {}


def test_scheduled_window_holds_paging_only_while_it_runs(node_pi, seed, monkeypatch):
    db = node_pi
    seed.incident("pi", "a", opened_ts=NOW - 300, severity="error")
    monkeypatch.setattr(config, "NOTIFY_URL", "https://example.invalid")

    def paging(at):
        return [a["key"] for a in alerts.to_page(list(alerts.evaluate(db, at).values()))]

    triage.record(db, dict(action="maintenance", minutes=30, node="pi", starts_at=NOW + 600), NOW)
    assert paging(NOW) == ["a"], "a window ahead must not hold anything yet"
    assert paging(NOW + 900) == []
    seed.heartbeat("pi", NOW + 2400, interval_s=60)  # still reporting when the window ends
    assert paging(NOW + 600 + 1801) == ["a"], "still open when the window ends: pages then"
    [w] = triage.windows(db, NOW)
    assert w["state"] == "scheduled" and w["from_ts"] == NOW + 600 and w["until_ts"] == NOW + 2400


def test_starting_now_replaces_the_running_window_but_not_one_ahead(node_pi):
    db = node_pi
    triage.record(db, dict(action="maintenance", minutes=60, node="pi"), NOW)
    triage.record(db, dict(action="maintenance", minutes=60, node="pi", starts_at=NOW + 7200), NOW)
    triage.record(db, dict(action="maintenance", minutes=10, node="pi"), NOW + 60)
    assert triage.maintenance(db, NOW + 120) == {"pi": NOW + 660}
    assert [w["state"] for w in triage.windows(db, NOW + 120)] == ["active", "scheduled"]
    triage.record(db, dict(action="maintenance", minutes=0, node="pi"), NOW + 180)
    assert triage.maintenance(db, NOW + 200) == {}
    assert [w["state"] for w in triage.windows(db, NOW + 200)] == ["scheduled"]


def test_cancel_removes_a_window_ahead(node_pi):
    db = node_pi
    triage.record(db, dict(action="maintenance", minutes=60, node="pi", starts_at=NOW + 3600), NOW)
    [w] = triage.windows(db, NOW)
    triage.record(db, dict(action="maintenance_cancel", window=w["id"]), NOW + 10)
    assert triage.windows(db, NOW + 10) == [] and triage.maintenance(db, NOW + 4000) == {}
    with pytest.raises(ValueError, match="no such upcoming"):
        triage.record(db, dict(action="maintenance_cancel", window=w["id"]), NOW + 20)


@pytest.mark.parametrize(("payload", "message"), [
    (dict(minutes=30, starts_at=NOW + 40 * 86400), "30 days"),
    (dict(minutes=0, starts_at=NOW + 600), "needs a duration"),
    (dict(minutes=30, starts_at="soon"), "30 days"),
    (dict(minutes=30, starts_at=True), "30 days"),
])
def test_schedule_validation(node_pi, payload, message):
    with pytest.raises(ValueError, match=message):
        triage.record(node_pi, dict(action="maintenance", node="pi", **payload), NOW)


def test_alerts_view_lists_windows(node_pi):
    triage.record(node_pi, dict(action="maintenance", minutes=30, node="pi", starts_at=NOW + 600, note="disk swap"), NOW)
    [w] = hubapi.alerts_view(node_pi, NOW)["windows"]
    assert w["node"] == "pi" and w["note"] == "disk swap" and w["state"] == "scheduled"


# ---------- time travel ----------

def test_overview_at_a_past_moment(hub_conn):
    for k in range(40):
        schema.insert(hub_conn, "heartbeats", [dict(ts=NOW + k * 60, interval_s=60, site="Lab")], node="pi")
    schema.insert(hub_conn, "incidents", [
        dict(ts=NOW + 600, uid="A", transition="open", signal="ping.loss", entity="1.1.1.1", severity="error",
             opened_ts=NOW + 600, worst_value=50),
        dict(ts=NOW + 1500, uid="A", transition="close", signal="ping.loss", entity="1.1.1.1", severity="info",
             opened_ts=NOW + 600)], node="pi")
    hub_conn.commit()
    during = hubapi.overview(hub_conn, NOW + 900)
    after = hubapi.overview(hub_conn, NOW + 1600)
    assert [p["uid"] for p in during["problems"]] == ["A"] and during["until"] == NOW + 900
    assert after["problems"] == [] and after["fleet"][0]["open_incidents"] == 0


@pytest.mark.parametrize(("raw", "expect"), [
    ("", None), ("soon", None), ("nan", None), ("inf", None), (str(time.time() + 60), None), (str(time.time()), None),
])
def test_past_time_parameter_means_now_unless_clearly_past(raw, expect):
    assert hub._past_time({"at": [raw]}) is expect


def test_past_time_is_whole_seconds_and_bounded():
    now = time.time()
    assert hub._past_time({"at": [str(now - 3600.7)]}) == float(int(now - 3600.7))
    assert hub._past_time({"at": ["0"]}) >= now - hub._MAX_HOURS * 3600 - 1


def test_overview_route_serves_a_past_moment(hub_db, monkeypatch):
    conn = core.connect(str(hub_db), check_same_thread=False)
    schema.init_hub(conn)
    ro = core.connect_ro(str(hub_db))
    monkeypatch.setattr(hub, "_conn", conn)
    monkeypatch.setattr(hub, "_ro_conn", ro)
    monkeypatch.setattr(config, "HUB_CACHE_TTL_S", 0)
    hub._resp_cache.clear()
    past = time.time() - 7200
    from http.server import ThreadingHTTPServer
    srv = ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}/api/overview"
        with urllib.request.urlopen(f"{base}?at={past}", timeout=5) as r:
            assert json.loads(r.read())["until"] == float(int(past))
        with urllib.request.urlopen(f"{base}?at=garbage", timeout=5) as r:
            assert abs(json.loads(r.read())["until"] - time.time()) < 60
    except urllib.error.HTTPError as e:  # pragma: no cover - surfaced as a clear failure
        pytest.fail(f"overview route failed: {e}")
    finally:
        srv.shutdown()
        srv.server_close()
        conn.close()
        ro.close()


def _replay_fixture(conn):
    """pi reports from T; "late" first reports at T+1000. Incident A on pi opens at T, gets a
    sample at T+600 and an acknowledgement at T+700."""
    T = 2000.0
    schema.insert(conn, "heartbeats", [dict(ts=T + k * 60, interval_s=60) for k in range(20)], node="pi")
    schema.insert(conn, "heartbeats", [dict(ts=T + 1000, interval_s=60)], node="late")
    schema.insert(conn, "incidents", [dict(ts=T, uid="A", transition="open", signal="ping.loss", entity="1.1.1.1",
                                           severity="error", opened_ts=T, worst_value=50)], node="pi")
    schema.insert(conn, "incident_samples", [dict(ts=T + 600, uid="A", phase="during", signal="ping.loss",
                                                  entity="1.1.1.1", value=60)], node="pi")
    conn.commit()
    triage.record(conn, dict(action="ack", uid="A"), T + 700)
    return T


def test_replay_leaves_out_nodes_that_had_not_reported_yet(hub_conn):
    T = _replay_fixture(hub_conn)
    early = hubapi.overview(hub_conn, T + 50, replay=True)
    assert [n["node"] for n in early["fleet"]] == ["pi"]
    later = hubapi.overview(hub_conn, T + 1100, replay=True)
    assert {n["node"] for n in later["fleet"]} == {"pi", "late"}


def test_replay_keeps_a_node_known_only_from_its_incidents(hub_conn):
    schema.insert(hub_conn, "incidents", [dict(ts=500, uid="Z", transition="open", signal="disk.used_pct", entity="/",
                                               severity="warn", opened_ts=500, worst_value=95)], node="quiet")
    hub_conn.commit()
    assert [n["node"] for n in hubapi.overview(hub_conn, 600, replay=True)["fleet"]] == ["quiet"]
    assert hubapi.overview(hub_conn, 400, replay=True)["fleet"] == []


def test_replay_shows_evidence_and_acknowledgements_as_they_were_then(hub_conn):
    T = _replay_fixture(hub_conn)
    [early] = hubapi.overview(hub_conn, T + 50, replay=True)["problems"]
    assert early["last_ts"] == T and not early["members"][0]["acknowledged"]
    [later] = hubapi.overview(hub_conn, T + 800, replay=True)["problems"]
    assert later["last_ts"] == T + 600 and later["members"][0]["acknowledged"]


def test_live_overview_is_unchanged_by_the_replay_bounds(hub_conn):
    T = _replay_fixture(hub_conn)
    [live] = hubapi.overview(hub_conn, T + 50)["problems"]
    assert live["last_ts"] == T + 600 and live["members"][0]["acknowledged"]
    assert {n["node"] for n in hubapi.overview(hub_conn, T + 50)["fleet"]} == {"pi", "late"}
