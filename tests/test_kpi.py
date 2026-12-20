"""KPI tiers share raw delivery identity but have independent lifetimes."""

import json
import sqlite3

import pytest

from smokemon import core, hub, kpi, schema, storage

DAY = 86400
NOW = 1_800_000_000


def _points(db, now=NOW, hours=365 * 24):
    return kpi.trends(db, "pi", hours, now)["points"]


def _count(db, **kwargs):
    return sum(p["heartbeats"] for p in _points(db, **kwargs))


def _tiers(db):
    return db.execute("SELECT span,count(*),sum(heartbeats) FROM kpi_buckets GROUP BY span").fetchall()


def test_weighted_sparse_rollups_and_tier_expiry(seed):
    db = seed.conn
    for i, cpu, temp in [(0, 4, 45), (30, 8, None), (600, 60, 55)]:
        seed.heartbeat("pi", NOW + i, cpu_pct=cpu, temp_c=temp, signal_drops_interval=i, ping_loss_pct=0)
    kpi.maintain(db, NOW + 1000)
    assert _tiers(db) == [(300, 2, 3)]
    kpi.maintain(db, NOW + 8 * DAY)
    assert _tiers(db) == [(3600, 1, 3)]
    kpi.maintain(db, NOW + 91 * DAY)
    assert _tiers(db) == [(DAY, 1, 3)]
    p, = _points(db, NOW + 120 * DAY)
    assert (p["cpu"], p["max_cpu"], p["avg_temp"], p["temp"]) == (24, 60, 50, 55)
    assert p["loss"] == 0 and p["rtt"] is None and p["drops"] == 630
    kpi.maintain(db, NOW + 366 * DAY)
    assert _tiers(db) == []
    assert db.execute("SELECT count(*) FROM heartbeats").fetchone()[0] == 3


def test_replay_boundary_and_new_reports_during_backfill(seed):
    db = seed.conn
    t = NOW - 120 * DAY
    for i in range(5):
        seed.heartbeat("pi", t + i * 60, cpu_pct=i * 10)
    seed.heartbeat("other", t, cpu_pct=98)
    assert _count(db) == 5
    kpi.maintain(db, NOW, batch_size=2)
    assert _count(db) == 5
    schema.init_hub(db)
    kpi.maintain(db, NOW)
    assert _count(db) == 5
    point, = _points(db, t + 60)
    assert point["heartbeats"] == 2 and point["cpu"] == 5 and point["max_cpu"] == 10
    assert _count(db, now=t - 1) == 0
    seed.heartbeat("pi", NOW, cpu_pct=1)
    storage.prune_hub(db, NOW, retention_days=30)
    assert _count(db) == 6
    # The daily bucket extends beyond the selected time and raw data expired.
    assert _points(db, t + 60) == []


def test_late_reports_pruned_before_worker_and_reused_local_ids(hub_conn, monkeypatch):
    db = hub_conn
    monkeypatch.setattr(hub, "_conn", db)

    def send(data):
        batch = {"node": "pi", "tables": {"heartbeats": {"columns": ["id", "ts"], "rows": data}}}
        return hub.ingest(batch)["heartbeats"]

    old = NOW - 120 * DAY
    assert send([[1, NOW], [2, old]]) == 2
    kpi.maintain(db, NOW)
    assert storage.prune_hub(db, NOW, retention_days=7) == {"heartbeats": 1}
    assert send([[3, old + 1], [4, old + 2]]) == 2
    assert storage.prune_hub(db, NOW, retention_days=7) == {"heartbeats": 2}
    assert send([[2, old], [4, old + 2]]) == 0
    assert send([[5, old + 3]]) == 1
    kpi.maintain(db, NOW)
    kpi.maintain(db, NOW)
    assert _tiers(db) == [(300, 1, 1), (DAY, 1, 4)]
    assert _count(db) == 5


def test_sensor_aggregation_handles_absent_bad_and_standby_inputs(seed):
    db = seed.conn
    wifi = dict(active=True, iface="wlan0", rssi=-75, rssi_min=-82, roams=2, disconnects=1)
    hw = dict(cpu_temp_c=82, gpu_temp_c=65, gpu_pct=10, fan_rpm=800, power_w=12.5, cpu_mhz=1512, gpu_mhz=550)
    seed.heartbeat("pi", NOW - 200, hardware_json=json.dumps(hw), wifi_json=json.dumps(wifi), ping_iface="wlan0")
    seed.heartbeat("pi", NOW - 100, hardware_json='{"gpu_pct": 50, "fan_rpm": -1}',
                   wifi_json=json.dumps(dict(wifi, rssi_min=-100)), ping_iface="eth0")
    seed.heartbeat("pi", NOW - 20, hardware_json="[]", wifi_json="broken", ping_rtt_ms="bad")
    before = _points(db)
    kpi.maintain(db, NOW)
    assert before == _points(db)
    p, = before
    assert (p["rssi"], p["roams"], p["disconnects"]) == (-82, 2, 1)
    assert (p["cpu_temp"], p["gpu_temp"], p["gpu"], p["fan"], p["power"]) == (82, 65, 30, 800, 12.5)
    assert p["rtt"] is None and p["cpu_mhz"] == 1512 and p["gpu_mhz"] == 550


def test_restart_after_failed_maintenance_and_backfill_from_older_database(hub_conn):
    db = hub_conn
    db.executescript("""DROP TRIGGER kpi_deleted; DROP TABLE kpi_buckets; DROP TABLE kpi_cursor;
        INSERT INTO heartbeats(node,ts,temp_c) VALUES ('pi',1800000000,40);""")
    assert _count(db) == 1
    kpi.install(db)
    db.executescript("""CREATE TRIGGER stop_cursor_update BEFORE UPDATE ON kpi_cursor BEGIN
                         SELECT RAISE(ABORT,'interrupted'); END;""")
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        kpi.maintain(db, NOW)
    assert not _tiers(db)
    db.execute("DROP TRIGGER stop_cursor_update")
    kpi.maintain(db, NOW)
    assert _count(db) == 1 and _tiers(db) == [(300, 1, 1)]


def test_year_window_is_bounded_and_reads_one_node_from_archive(seed, hub_db):
    db = seed.conn
    seed.heartbeat("pi", NOW - 350 * DAY, cpu_pct=86)
    schema.insert(db, "heartbeats", [dict(ts=NOW - 30 * i) for i in range(5000)], node="other")
    db.commit()
    while kpi.maintain(db, NOW):
        pass
    ro = core.connect_ro(str(hub_db))
    try:
        ro.set_progress_handler(lambda: 1, 5000)
        data = kpi.trends(ro, "pi", 99999, NOW)
        assert data["since"] == NOW - 365 * DAY
        assert data["bucket_count"] <= 96 and data["points"][0]["cpu"] == 86
        assert [tier["days"] for tier in data["tiers"]] == [7, 90, 365]
    finally:
        ro.close()


def test_replay_during_partial_compaction_never_counts_a_late_report_twice(seed):
    db = seed.conn
    for seconds in (-300, 10, 200):
        seed.heartbeat("pi", NOW + seconds, cpu_pct=10, temp_c=65)
    kpi.maintain(db, NOW + 300)
    # A late sample goes straight into an hour while the earlier 5-minute
    # bucket still awaits its turn in the bounded compaction queue.
    seed.heartbeat("pi", NOW + 90, cpu_pct=20)
    kpi.maintain(db, NOW + 9 * DAY, batch_size=1)
    assert _tiers(db) == [(300, 1, 2), (3600, 2, 2)]
    assert _count(db, now=NOW + 100) == 3
    kpi.maintain(db, NOW + 9 * DAY)
    assert _count(db, now=NOW + 100) == 3


def test_day_rollups_stay_in_the_same_utc_chart_bin_as_the_window_moves(seed):
    db = seed.conn
    day = (NOW // (4 * DAY) - 30) * 4 * DAY
    for t in (day + 50, day + DAY - 1):
        seed.heartbeat("pi", t, cpu_pct=40)
    kpi.maintain(db, NOW)
    assert _tiers(db) == [(DAY, 1, 2)]
    for until in (NOW, NOW + 10 * 3600, NOW + 5 * DAY):
        data = kpi.trends(db, "pi", 8760, until)
        p, = data["points"]
        start = data["bucket_start"] + p["bucket"] * data["bucket_s"]
        assert start == day and start <= p["first_ts"] <= p["last_ts"] < start + data["bucket_s"]
        assert data["since"] == until - 365 * DAY and data["bucket_count"] <= 96
    # A short replay of old data must not turn a daily rollup into a
    # misleading five-minute sample, or include measurements from later on.
    data = kpi.trends(db, "pi", 24, day + 100)
    assert data["bucket_s"] == DAY and data["points"][0]["heartbeats"] == 1
