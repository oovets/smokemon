"""Router input stays node-scoped. Only a fresh sample can move its heartbeat."""

import json
import socket

import pytest

from smokemon import baseline, config, detect, incidents, openwrt, signals


def sample(**changes):
    return dict({"boot_id": "10234567-1234-1234-1234-123456789abc", "uptime_s": 1000,
                 "mem_total_kb": 120000, "mem_available_kb": 30000, "cpu_total_ticks": 10000,
                 "cpu_busy_ticks": 6500, "load1": 0.1, "wifi_clients": 3,
                 "wan_up": True, "lan_up": True, "dns_ok": True, "wan_rx_bytes": 10000000,
                 "wan_tx_bytes": 80000, "ping_loss_pct": 0, "ping_rtt_ms": 8.5, "radio_temp_c": 51.5,
                 "conntrack_count": 134, "conntrack_max": 1500}, **changes)


def encode(**changes):
    return (json.dumps(sample(**changes)) + "\n").encode()


@pytest.fixture
def receiver(node_db, monkeypatch):
    signals.reset()
    detect.reset()
    detect.reload_rules("")
    baseline.reset()
    monkeypatch.setattr(config, "HEARTBEAT_INTERVAL", 60)
    baseline.load(node_db)
    openwrt.configure()
    incidents.load_open(node_db)
    yield node_db
    signals.reset()
    detect.reset()
    detect.reload_rules("")
    baseline.reset()


@pytest.mark.parametrize("changes", [
    {"node": "someone_else"}, {"ts": 99}, {"wifi_clients": -1}, {"wan_up": "yes"},
    {"dns_ok": 0}, {"load1": float("inf")}, {"wifi_rssi_dbm": float("nan")},
    {"cpu_busy_ticks": True}, {"boot_id": "bad"}, {"model": "bad\nname"},
    {"ping_loss_pct": 101}, {"ping_rtt_ms": -1}, {"mem_total_kb": 0}, {"mem_available_kb": 999999},
])
def test_bad_input(changes):
    with pytest.raises(ValueError):
        openwrt.parse(encode(**changes))


def test_short_and_oversize():
    for raw in (b"[]\n", b"\xff\n", encode().strip(), b" " * 4096 + encode()):
        with pytest.raises(ValueError):
            openwrt.parse(raw)


@pytest.mark.parametrize("measured,weak,mean,weakest", [
    (3, 1, -64, -82), (2, 0, -70, -75), (0, 0, None, None), (None, None, -66, None),
])
def test_router_client_summary(receiver, measured, weak, mean, weakest):
    fields = {"wifi_measured": measured, "wifi_weak": weak, "wifi_rssi_dbm": mean,
              "wifi_rssi_min_dbm": weakest}
    raw = fields if measured is not None else {"wifi_rssi_dbm": mean}  # Earlier probe.
    openwrt.record(receiver, openwrt.parse(encode(**raw)), None, 1000)
    row, = receiver.execute("SELECT router_json FROM heartbeats").fetchone()
    details = json.loads(row)
    assert details["wifi_clients"] == 3
    assert fields.items() <= details.items()


@pytest.mark.parametrize("changes", [
    {"wifi_measured": 4}, {"wifi_measured": None}, {"wifi_weak": 3},
    {"wifi_weak": True}, {"wifi_weak": 0}, {"wifi_rssi_min_dbm": None},
    {"wifi_rssi_min_dbm": -130}, {"wifi_rssi_dbm": -89}, {"wifi_rssi_min_dbm": -75},
    {"wifi_measured": 0, "wifi_weak": 0}, {"wifi_clients": None}, {"wifi_stations": []},
])
def test_inconsistent_router_client_summary(changes):
    fields = {"wifi_measured": 2, "wifi_weak": 1, "wifi_rssi_dbm": -70, "wifi_rssi_min_dbm": -81}
    with pytest.raises(ValueError):
        openwrt.parse(encode(**(fields | changes)))


def test_deltas(receiver):
    previous = sample()
    s = sample(uptime_s=1060, cpu_total_ticks=16000, cpu_busy_ticks=7100,
               wan_rx_bytes=16000000, wan_tx_bytes=1000)
    assert openwrt.rates(s, previous) == {"cpu_pct": 10, "wan_rx_bps": 800000}
    assert not openwrt.rates(s, None)
    for altered in ({"boot_id": "12345678-9999-8888-7777-123456789abc"}, {"uptime_s": 1100}, {"uptime_s": 1}):
        assert not openwrt.rates(s, sample(**altered))


def test_sample_and_replay(receiver):
    def send(previous):
        a, b = socket.socketpair()
        with a, b:
            a.sendall(encode())
            return openwrt.receive(b, receiver, previous)

    previous = send(None)
    with pytest.raises(ValueError):
        send(previous)
    with pytest.raises(ValueError):
        send(sample(uptime_s=2000))
    rows = receiver.execute(
        "SELECT cpu_pct,mem_used_pct,temp_c,router_json,probe_faults,ping_loss_pct,signals FROM heartbeats"
    ).fetchall()
    assert len(rows) == 1
    cpu, mem, temp, raw, faults, loss, count = rows[0]
    assert cpu is None and mem == 75 and temp is None and faults is None and loss == 0 and count > 0
    assert json.loads(raw)["radio_temp_c"] == 51.5
    assert "boot_id" not in raw


def test_dns_recovery_and_gaps(receiver, monkeypatch):
    for now in range(0, 360, 60):
        monkeypatch.setattr(signals.time, "monotonic", lambda t=now: t)
        openwrt.record(receiver, sample(dns_ok=now >= 180, ping_loss_pct=None, ping_rtt_ms=None), None, now + 1000)
    assert receiver.execute("SELECT signal,transition FROM incidents ORDER BY id").fetchall() == [
        ("app.dns", "open"), ("app.dns", "close")]
    assert receiver.execute("SELECT DISTINCT probe_faults FROM heartbeats").fetchall() == [("ping_loss_pct",)]


def path_sample(**changes):
    return sample(**dict({"ping_iface": "eth0", "ping_gateway": "192.0.2.1",
                          "ping_timeout_ms": 1000, "ping_late_ms": 50,
                          "ping_late_pct": 0.0, "ping_rtt_mean_ms": 7.5,
                          "ping_gateway_loss_pct": 0.0, "ping_gateway_late_pct": 0.0}, **changes))


@pytest.mark.parametrize("changes", [
    {"ping_iface": "other\npath"}, {"ping_iface": None}, {"ping_gateway": "fe80::1"},
    {"ping_gateway": 10}, {"ping_gateway": "0.0.0.0"}, {"ping_gateway": "bad"},
    {"ping_timeout_ms": True}, {"ping_timeout_ms": 10}, {"ping_late_ms": 0},
    {"ping_loss_pct": 66.67, "ping_late_pct": 66.67}, {"ping_gateway_late_pct": 101},
    {"ping_gateway_loss_pct": 100, "ping_gateway_late_pct": 1}, {"ping_rtt_mean_ms": -1},
])
def test_bad_path(changes):
    with pytest.raises(ValueError):
        openwrt.parse(encode(**path_sample(**changes)))


def test_router_path_heartbeat_and_context(receiver, monkeypatch):
    from smokemon import evidence

    def forbidden(*args):
        pytest.fail("The receiver cannot describe its own hardware or processes as the router's")

    monkeypatch.setattr(evidence, "capture", forbidden)
    monkeypatch.setattr(evidence, "heartbeat", forbidden)
    s = openwrt.parse(encode(**path_sample(ping_loss_pct=33.3333, ping_late_pct=33.3333,
                                         ping_gateway_late_pct=66.6667, ping_rtt_ms=40, ping_rtt_mean_ms=40)))
    for now in range(0, 180, 60):
        monkeypatch.setattr(signals.time, "monotonic", lambda t=now: t)
        openwrt.record(receiver, s, None, now + 1000)
    row = receiver.execute(
        "SELECT ping_iface,ping_gateway,ping_timeout_ms,ping_late_ms,ping_loss_pct,ping_late_pct,"
        "ping_gateway_loss_pct,ping_gateway_late_pct,ping_rtt_ms,probe_faults,router_json FROM heartbeats"
    ).fetchone()
    assert row[:-1] == ("eth0", "192.0.2.1", 1000, 50, 33.3333, 33.3333, 0, 66.6667, 40, None)
    assert json.loads(row[-1])["ping_rtt_mean_ms"] == 40
    assert receiver.execute(
        "SELECT DISTINCT ping_iface,ping_gateway,ping_timeout_ms,ping_late_ms "
        "FROM incidents WHERE transition='open'"
    ).fetchall() == [("eth0", "192.0.2.1", 1000, 50)]
    for signal, peer in [("ping.loss", "ping.late"), ("ping.late", "ping.loss")]:
        context = receiver.execute(
            "SELECT s.signal,s.entity,s.value FROM incident_samples s JOIN incidents i USING(uid) "
            "WHERE i.signal=? AND i.transition='open' AND s.phase='context'", (signal,)).fetchall()
        assert ("ping.gateway_loss", "192.0.2.1", 0) in context
        assert ("ping.gateway_late", "192.0.2.1", 66.6667) in context
        assert (peer, "wan", 33.3333) in context


def test_missing_gateway_does_not_invent_external_loss(receiver):
    s = openwrt.parse(encode(**path_sample(ping_gateway=None, ping_gateway_loss_pct=None,
                                         ping_gateway_late_pct=None)))
    openwrt.record(receiver, s, None, 1000)
    row = receiver.execute("SELECT ping_loss_pct,ping_gateway,ping_gateway_loss_pct,ping_gateway_late_pct,"
                           "probe_faults FROM heartbeats").fetchone()
    assert row == (0, None, None, None, None)
