"""Receive one OpenWrt router's samples locally on the hub host.

The SSH account can only submit a bounded line through a Unix socket. The
collector owns the node identity, timestamps, rules, database and destination.
Silence never produces a heartbeat. All persistence happens off the router.
"""

import http.client
import ipaddress
import json
import math
import os
import re
import socket
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__, baseline, config, core, detect, enroll, incidents, prune, schema, ship, signals

SOCKET = "/run/smokemon-openwrt/submit.sock"
MAX_LINE = 4096
PORTS = ("wan", "lan")
LINKS = tuple(f"{port}_{flow}" for port in PORTS for flow in ("rx", "tx"))
WIFI_COUNTS = ("wifi_clients", "wifi_measured", "wifi_weak")
COUNTERS = ("uptime_s", "cpu_total_ticks", "cpu_busy_ticks", "mem_total_kb", "mem_available_kb",
            *WIFI_COUNTS, "conntrack_count", "conntrack_max", *(k + "_bytes" for k in LINKS))
STATUS = ("wan_up", "lan_up", "dns_ok")
PING_FIELDS = (*schema.PING_PATH, "ping_late_pct", "ping_gateway_loss_pct", "ping_gateway_late_pct")
RANGES = {"load1": (0, 1_000_000), "radio_temp_c": (-100, 250),
          "wifi_rssi_dbm": (-128, 0), "wifi_rssi_min_dbm": (-127, -1),
          "ping_loss_pct": (0, 100), "ping_late_pct": (0, 100), "ping_gateway_loss_pct": (0, 100),
          "ping_gateway_late_pct": (0, 100), "ping_rtt_ms": (0, 120_000), "ping_rtt_mean_ms": (0, 120_000)}
LABELS = ("model", "os_release")
FIELDS = frozenset((*COUNTERS, *STATUS, *RANGES, *LABELS, *PING_FIELDS, "boot_id"))
DETAILS = (*LABELS, *STATUS, *WIFI_COUNTS, "wifi_rssi_dbm", "wifi_rssi_min_dbm",
           "radio_temp_c", "conntrack_count", "conntrack_max", "ping_rtt_mean_ms")


def _validate_wifi(s: dict) -> None:
    clients, measured, weak = (s.get(k) for k in WIFI_COUNTS)
    mean, weakest = s.get("wifi_rssi_dbm"), s.get("wifi_rssi_min_dbm")
    if measured is None and weak is None and weakest is None:
        return  # Older probes supplied just the associated count and mean.
    if None in (clients, measured, weak) or not weak <= measured <= clients:
        raise ValueError("inconsistent Wi-Fi client counts")
    if measured == 0:
        if mean is not None or weakest is not None:
            raise ValueError("RSSI without measurements")
    elif mean is None or weakest is None or weakest > mean or (weakest < -75) != bool(weak):
        raise ValueError("inconsistent Wi-Fi signal summary")


def _validate_path(s: dict) -> None:
    if s.keys().isdisjoint(PING_FIELDS):
        return  # Pre-path senders supplied external loss and mean RTT only.
    iface, gateway = s.get("ping_iface"), s.get("ping_gateway")
    if iface is not None and (not isinstance(iface, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}", iface)):
        raise ValueError("ping_iface")
    if gateway is not None and (not iface or not isinstance(gateway, str) or ipaddress.IPv4Address(gateway).is_unspecified):
        raise ValueError("ping_gateway")
    timeout, late = s.get("ping_timeout_ms"), s.get("ping_late_ms")
    if type(timeout) is not int or type(late) is not int or not 0 < late < timeout <= 120_000:
        raise ValueError("ping deadlines")
    if s.get("ping_loss_pct") in (None, 100) and any(s.get(k) is not None for k in ("ping_rtt_ms", "ping_rtt_mean_ms")):
        raise ValueError("RTT without replies")
    for path, prefix in ((iface, "ping_"), (gateway, "ping_gateway_")):
        loss, delayed = s.get(prefix + "loss_pct"), s.get(prefix + "late_pct")
        if not path and (loss is not None or delayed is not None):
            raise ValueError("unbound ping")
        # Both percentages use sent probes as the denominator, allowing for rounding.
        if delayed is not None and (loss is None or loss + delayed > 100.0001):
            raise ValueError("inconsistent ping results")


def parse(raw: bytes) -> dict:
    if len(raw) > MAX_LINE or not raw.endswith(b"\n"):
        raise ValueError("invalid length")
    s = json.loads(raw.decode("utf-8"))
    if not isinstance(s, dict) or s.keys() - FIELDS:
        raise ValueError("unexpected fields")
    if not isinstance(s.get("boot_id"), str) or not re.fullmatch(
            r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", s["boot_id"]):
        raise ValueError("invalid boot id")
    for k in COUNTERS:
        v = s.get(k)
        if v is not None and (type(v) is not int or not 0 <= v < 2**64):
            raise ValueError(k)
    for k in STATUS:
        if s.get(k) is not None and not isinstance(s[k], bool):
            raise ValueError(k)
    for k, (low, high) in RANGES.items():
        v = s.get(k)
        if v is not None and (type(v) not in (int, float) or not low <= v <= high or not math.isfinite(v)):
            raise ValueError(k)
    for k in LABELS:
        v = s.get(k)
        if v is not None and (not isinstance(v, str) or len(v) > 96 or not v.isprintable()):
            raise ValueError(k)
    if s.get("uptime_s") is None or not s.get("mem_total_kb"):
        raise ValueError("missing router measurements")
    if (s.get("mem_available_kb") or 0) > s["mem_total_kb"]:
        raise ValueError("memory")
    _validate_wifi(s)
    _validate_path(s)
    return s


def rates(s: dict, prev: dict | None) -> dict:
    """Never infer traffic from uptime, a reset counter or a long gap."""
    out = {}
    if not prev or prev["boot_id"] != s["boot_id"]:
        return out
    dt = s["uptime_s"] - prev["uptime_s"]
    if not 0 < dt <= 3 * config.HEARTBEAT_INTERVAL:
        return out

    def delta(key):
        a, b = prev.get(key), s.get(key)
        return b - a if a is not None and b is not None and b >= a else None

    busy, total = delta("cpu_busy_ticks"), delta("cpu_total_ticks")
    if total and busy is not None and busy <= total:
        out["cpu_pct"] = round(100 * busy / total, 1)
    for k in LINKS:
        amount = delta(k + "_bytes")
        if amount is not None:
            out[k + "_bps"] = round(8 * amount / dt)
    return out


def configure():
    for name in ("wan", "dns", "lan", "conntrack"):
        detect.register_app_rule(name, trip=90 if name == "conntrack" else 0.5,
                                 clear=75 if name == "conntrack" else 0, direction="+",
                                 for_s=90, clear_for_s=90, severity="warn" if name == "conntrack" else "error")


def record(conn, s: dict, prev: dict | None, now: float) -> None:
    data = rates(s, prev)
    cpu = data.pop("cpu_pct", None)
    data.update({k: s.get(k) for k in DETAILS})
    avail = s.get("mem_available_kb")
    mem = round(100 * (1 - avail / s["mem_total_kb"]), 1) if avail is not None else None
    loss, rtt = s.get("ping_loss_pct"), s.get("ping_rtt_ms")
    gateway = s.get("ping_gateway")
    incidents.set_ping_path(s.get("ping_iface"), gateway, s.get("ping_timeout_ms"), s.get("ping_late_ms"))
    context = [("ping.gateway_loss", gateway, s.get("ping_gateway_loss_pct")),
               ("ping.gateway_late", gateway, s.get("ping_gateway_late_pct")),
               ("ping.late", "wan", s.get("ping_late_pct")), ("ping.loss", "wan", loss)]
    # Never label the radio sensor as the CPU package temperature.
    measurements = [
        ("host.mem", "", mem), ("ping.loss", "wan", loss), ("ping.loss_run", "wan", loss),
        ("wifi.rssi", "clients", s.get("wifi_rssi_dbm")),
    ]
    # A missing reading breaks the detector's hold time. Older senders
    # supplied a mean, so only feed the median detector from path-aware probes.
    measurements.append(("ping.late", "wan", s.get("ping_late_pct")))
    measurements.append(("ping.rtt_med", "wan", rtt if s.get("ping_timeout_ms") is not None else None))
    for field in STATUS:
        value = s.get(field)
        measurements.append(("app." + field.split("_")[0], "router",
                             int(not value) if value is not None else None))
    used, limit = s.get("conntrack_count"), s.get("conntrack_max")
    measurements.append(("app.conntrack", "router", 100 * used / limit if limit and used is not None else None))
    for signal, entity, value in measurements:
        peers = [p for p in context if p[0] != signal and p[2] is not None] if signal.startswith("ping.") else ()
        # The receiver's /proc and sysfs describe the hub, never the router.
        incidents.evaluate(conn, signal, entity, value, now, context=peers, local=False)
    faults = [key for key in ("mem_available_kb", "cpu_total_ticks", "cpu_busy_ticks", "ping_loss_pct", *STATUS)
              if s.get(key) is None]
    if loss is not None and loss < 100 and rtt is None:
        faults.append("ping_rtt_ms")
    if s.get("ping_timeout_ms") is not None:
        if not s.get("ping_iface"):
            faults.append("ping_iface")
        if loss is not None and s.get("ping_late_pct") is None:
            faults.append("ping_late_pct")
        if gateway:
            faults.extend(k for k in ("ping_gateway_loss_pct", "ping_gateway_late_pct") if s.get(k) is None)
    schema.insert_one(conn, "heartbeats", {
        "ts": now, "interval_s": config.HEARTBEAT_INTERVAL, "uptime_s": s["uptime_s"],
        "cpu_pct": cpu, "load1": s.get("load1"), "mem_used_pct": mem,
        "open_incidents": incidents.open_count(conn), "site": config.SITE,
        "signals": sum(v is not None for _, _, v in measurements),
        "signal_drops": signals.drops(), "probe_faults": ",".join(faults + sorted(signals.probe_errors())) or None,
        "ping_loss_pct": loss, "ping_rtt_ms": rtt, "ver": "openwrt/" + __version__,
        **{k: s.get(k) for k in PING_FIELDS},
        "router_json": json.dumps(data, separators=(",", ":"), allow_nan=False),
    })
    conn.commit()


def update_reply(line: bytes) -> bytes:
    """Forward one fixed update query for this receiver. Never relay arbitrary response data."""
    m = re.fullmatch(rb"UPDATE ([a-f0-9]{64})(?: ([a-f0-9]{32}) (updated|failed|rolled_back))?\n", line)
    if not m or not re.fullmatch(r"http://[0-9.]+(?::[0-9]{1,5})?/ingest", config.HUB_URL):
        raise ValueError("invalid update poll or hub")
    hub = urlsplit(config.HUB_URL)
    if not hub.hostname or not enroll.allowed_address(hub.hostname) or hub.port == 0:
        raise ValueError("updates require a Tailscale or loopback address")
    data = {"node": config.NODE, "kind": "openwrt", "current": m[1].decode("ascii")}
    if m[2]:
        data.update(id=m[2].decode("ascii"), result=m[3].decode("ascii"))
    headers = {"Content-Type": "application/json", "X-Smokemon-Key": config.HUB_SECRET}
    # The receiver and hub are on the same host. No proxy or redirects.
    with closing(http.client.HTTPConnection(hub.hostname, hub.port, timeout=2)) as conn:
        conn.request("POST", "/api/updates/poll", json.dumps(data).encode(), headers)
        reply = conn.getresponse()
        body = reply.read(1025)
        if reply.status != 200 or len(body) > 1024:
            raise ValueError("update poll rejected")
    result = json.loads(body)
    if not isinstance(result, dict) or result.get("ok") is not True or "job" not in result:
        raise ValueError("invalid update reply")
    job = result["job"]
    if job is None:
        return b"OK\n"
    if (m[2] or not isinstance(job, dict)
            or not isinstance(job.get("id"), str) or not re.fullmatch("[a-f0-9]{32}", job["id"])
            or not isinstance(job.get("sha256"), str) or not re.fullmatch("[a-f0-9]{64}", job["sha256"])):
        raise ValueError("invalid update job")
    return f'JOB {job["id"]} {job["sha256"]}\n'.encode("ascii")


def receive(client: socket.socket, conn, previous: dict | None, accepted: float = -math.inf) -> dict | None:
    client.settimeout(3)
    with client.makefile("rb") as stream:
        line = stream.readline(MAX_LINE + 1)
    if line.startswith(b"UPDATE "):
        # A poll neither generates a heartbeat nor consumes the sample rate limit.
        client.sendall(update_reply(line))
        return None
    if time.monotonic() - accepted < 10:
        raise ValueError("rate limit")
    sample = parse(line)
    if previous and sample["boot_id"] == previous["boot_id"] and sample["uptime_s"] <= previous["uptime_s"]:
        raise ValueError("duplicate or out-of-order sample")
    record(conn, sample, previous, time.time())
    return sample


def run(server: socket.socket, conn) -> None:
    previous = None
    accepted = maintenance = prune_at = -math.inf
    server.settimeout(2)
    while not core.stopping():
        try:
            client, _ = server.accept()
        except TimeoutError:
            client = None
        if client is not None:
            with client:
                try:
                    sample = receive(client, conn, previous, accepted)
                    if sample is not None:
                        previous, accepted = sample, time.monotonic()
                        client.sendall(b"OK\n")
                except (ValueError, RecursionError, OSError, http.client.HTTPException) as exc:
                    core.log(f"openwrt: rejected request or lost reply ({type(exc).__name__})")
        now = time.monotonic()
        if now >= maintenance:
            incidents.apply(conn, detect.sweep(now, time.time()), local=False)
            baseline.maybe_flush(conn, time.time())
            maintenance = now + 30
        if now >= prune_at and config.RETENTION_DAYS > 0:
            prune.prune(conn)
            prune_at = now + max(60, config.PRUNE_INTERVAL)
        ship.tick(conn)


def main() -> int:
    if not config.HUBS or not ship.valid_hubs(config.HUBS) or config.HUB_SECRET in ("", "changeme"):
        raise SystemExit("OpenWrt receiver needs a configured hub and key")
    core.install_signals()
    conn = core.connect(config.DB_PATH)
    try:
        schema.init_node(conn)
        ship.init_state(conn)
        baseline.load(conn)
        configure()
        incidents.load_open(conn)
        with socket.socket(socket.AF_UNIX) as server:
            Path(SOCKET).unlink(missing_ok=True)
            server.bind(SOCKET)
            os.chmod(SOCKET, 0o660)
            server.listen(4)
            core.log(f"openwrt: ready for {config.NODE}")
            run(server, conn)
    finally:
        conn.close()
    return 0
