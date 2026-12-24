"""Incremental Wi-Fi ranking must match a fresh, inclusive 24-hour query."""

import json
import sqlite3
from contextlib import closing

import pytest

from smokemon import config, core, schema, sites, storage, wifiapi

NOW = 1_800_000_000
DAY = 86400


def report(seed, ts, site="South", node="till", **changes):
    radio = dict(state="connected", iface="wlan0", active=True, rssi_med=-60, rssi_samples=10, weak=1)
    seed.heartbeat(node, ts, site=site, ping_iface="wlan0", wifi_json=json.dumps(radio | changes))


@pytest.mark.parametrize("offset", [0, 317.5])
def test_exact_boundaries_follow_time_in_both_directions(seed, offset):
    now = NOW + offset
    for ts in [now - DAY - 0.25, now - DAY, NOW - DAY + 1800, NOW - 1800, now, now + 0.25]:
        report(seed, ts)
    cache = wifiapi.RankCache()
    for stamp in [now, now + 0.25, now + 1800, now, now - 0.25, now + 2 * DAY]:
        actual = wifiapi.overview(seed.conn, stamp, cache=cache)
        assert actual == wifiapi.overview(seed.conn, stamp)
        if stamp == now:
            assert actual["sites"][0]["windows"] == 4
        assert len(cache._buckets) <= DAY // cache._SPAN


def test_reuse_full_buckets_and_detect_late_data_and_purges(seed, hub_db, monkeypatch):
    for i in range(1, 289):
        report(seed, NOW - i * 300)
    cache = wifiapi.RankCache()
    original = wifiapi._object
    decoded = []

    def count(raw):
        if raw:
            decoded.append(raw)
        return original(raw)

    monkeypatch.setattr(wifiapi, "_object", count)
    with closing(core.connect_ro(str(hub_db))) as reader:
        def rank():
            decoded.clear()
            return wifiapi.overview(reader, NOW, cache=cache)["sites"][0]

        assert rank()["windows"] == 288 and len(decoded) == 289
        assert rank()["windows"] == 288 and len(decoded) == 1  # current node only
        report(seed, NOW - 3601, disconnects=2, weak=10)
        assert rank()["disconnects"] == 2 and len(decoded) == 8  # one changed half-hour
        with seed.conn:
            seed.conn.execute("DELETE FROM heartbeats WHERE ts=?", (NOW - 4200,))
        assert rank()["windows"] == 288 and len(decoded) == 7  # deletion leaves the latest ID unchanged
        # A late replacement can keep the number of rows unchanged.
        with seed.conn:
            seed.conn.execute("DELETE FROM heartbeats WHERE ts=?", (NOW - 4800,))
        report(seed, NOW - 4501, roams=3)
        assert rank()["roams"] == 3 and len(decoded) == 7
        assert rank() == wifiapi.overview(reader, NOW)["sites"][0]


def test_cached_totals_follow_site_overrides_without_double_counting_nodes(seed):
    report(seed, NOW - 3650, "North", weak=4, rssi_med=-80)
    report(seed, NOW - 1850, "South", disconnects=1)
    report(seed, NOW - 50, "South", node="shelf", roams=2)
    cache = wifiapi.RankCache()
    for revision, name in enumerate(("South", "", None)):
        before = wifiapi.overview(seed.conn, NOW, cache=cache)
        sites.save(seed.conn, {"changes": [dict(node="till", revision=revision, site=name)]},
                   history_s=DAY, now=NOW)
        after = wifiapi.overview(seed.conn, NOW, cache=cache)
        assert before["sites"] != after["sites"]
        assert after == wifiapi.overview(seed.conn, NOW)
        if name == "South":
            assert after["sites"] == [dict(site="South", windows=3, nodes=2, weak_pct=20.0,
                                          bad_pct=66.7, disconnects=1, roams=2)]


def test_short_retention_can_reuse_a_pruned_rowid(seed, monkeypatch):
    monkeypatch.setattr(config, "HUB_RETENTION_DAYS", 0.25)
    cache = wifiapi.RankCache()
    report(seed, NOW - 1)
    report(seed, NOW - 28800, roams=3)
    assert wifiapi.overview(seed.conn, NOW, cache=cache)["sites"][0]["roams"] == 3
    assert storage.prune_hub(seed.conn, now=NOW)["heartbeats"] == 1
    report(seed, NOW - 28800, roams=8)
    assert seed.conn.execute("SELECT MAX(id) FROM heartbeats").fetchone()[0] == 2
    assert wifiapi.overview(seed.conn, NOW, cache=cache)["sites"][0]["roams"] == 8


def test_cache_bound_and_connection_isolation(seed, monkeypatch):
    cache = wifiapi.RankCache()
    report(seed, NOW - 2000, roams=3)
    assert wifiapi.overview(seed.conn, NOW, cache=cache)["sites"][0]["roams"] == 3
    with closing(sqlite3.connect(":memory:")) as other:
        schema.init_hub(other)
        # Same count, local ID, timestamp and node. Different radio coverage.
        schema.insert(other, "heartbeats", [dict(ts=NOW - 2000, wifi_json="{}")], node="till")
        assert wifiapi.overview(other, NOW, cache=cache)["sites"] == []
    monkeypatch.setattr(cache, "_MAX_GROUPS", 1)
    report(seed, NOW - 2000, node="other")
    report(seed, NOW - 4000, site="x" * 256)
    assert wifiapi.overview(seed.conn, NOW, cache=cache) == wifiapi.overview(seed.conn, NOW)
    assert not any(totals for _, totals in cache._buckets.values())
