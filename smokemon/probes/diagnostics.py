"""Small incident snapshots. The node's scheduler is the sole owner of these caches.

Never sleep for a second sample. Use the existing network probe cycle for traffic
rates, and the detector's confirmation and recovery holds for per-process CPU.
No process list is scanned while the detector is healthy.
"""

from __future__ import annotations

import os
import re
import time
from collections import deque
from typing import NamedTuple

from .. import adapters, config, detect

_RESOURCE = ("host.temp", "host.mem", "host.swap", "host.psi_cpu", "host.psi_io")
_MAX_PIDS = 2048
_SCAN_S = 0.05
_TOP = 5


class _Processes(NamedTuple):
    mono: float
    # PID and start ticks identify a process even when a PID is reused.
    items: dict[tuple[int, int], tuple[str, int, int]]  # name, CPU ticks, resident pages
    truncated: bool


_holds: dict[tuple[str, str], _Processes] = {}
_recent: _Processes | None = None


def _scan(mono: float) -> _Processes:
    """Bound the work even on a busy server. Never read command lines or environments."""
    items = {}
    seen = 0
    truncated = False
    try:
        with os.scandir("/proc") as entries:
            for entry in entries:
                if not entry.name.isdecimal():
                    continue
                if seen >= _MAX_PIDS or time.monotonic() - mono >= _SCAN_S:
                    truncated = True
                    break
                seen += 1
                try:
                    with open(entry.path + "/stat", errors="replace") as f:
                        # comm can contain whitespace, newlines and parentheses.
                        left, _, tail = f.read(4096).rpartition(")")
                    name = " ".join(left.partition("(")[2].split())[:64]
                    fields = tail.split()  # starts at field 3, state
                    ticks = int(fields[11]) + int(fields[12])
                    items[int(entry.name), int(fields[19])] = name, ticks, int(fields[21])
                except (OSError, ValueError, IndexError):
                    continue  # process exited or access restricted
    except OSError:
        pass
    return _Processes(mono, items, truncated)


def _process_sample() -> _Processes:
    global _recent
    now = time.monotonic()
    # Several signals may arm or open in a single host probe.
    if _recent is None or not 0 <= now - _recent.mono < 0.5:
        _recent = _scan(now)
    return _recent


def prepare_processes() -> None:
    """Remember the first sample of each candidate hold, release it if the fault fades."""
    global _recent
    pending = set()
    if config.INCIDENT_PROCESSES:
        for signal in _RESOURCE:
            state = detect.state_of(detect.incident_key(signal, ""))
            if state in (detect.ARMED, detect.CLOSING):
                pending.add((signal, state))
    for key in _holds.keys() - pending:
        del _holds[key]
    for key in pending - _holds.keys():
        _holds[key] = _process_sample()
    if not pending:
        _recent = None


def _processes(signal, transition):
    from . import host

    first = _holds.get((signal, detect.CLOSING if transition == "close" else detect.ARMED))
    current = _process_sample()
    delta = current.mono - first.mono if first else 0
    rows = []
    for identity, (name, ticks, pages) in current.items.items():
        prev = first.items.get(identity) if first else None
        row = dict(pid=identity[0], name=name, rss_mb=round(max(0, pages) * host._PAGE / 1048576, 1))
        if prev and delta > 0 and ticks >= prev[1] and host._CLK > 0:
            row["cpu_pct"] = round(100 * (ticks - prev[1]) / (delta * host._CLK), 1)
        if row["rss_mb"] or row.get("cpu_pct"):
            rows.append(row)
    # A fast reopen or a zero-second hold has no CPU baseline. Never display
    # CPU since boot or a made-up zero in place of an unavailable delta.
    by_cpu = signal not in ("host.mem", "host.swap") and any("cpu_pct" in r for r in rows)
    rows.sort(key=lambda r: (r.get("cpu_pct", -1) if by_cpu else 0, r["rss_mb"]), reverse=True)
    return dict(rows=rows[:_TOP], interval_s=round(delta, 2) if delta > 0 else None,
                rank_by="cpu" if by_cpu else "rss", truncated=current.truncated or bool(first and first.truncated))


class _Network(NamedTuple):
    mono: float
    counters: dict
    traffic: dict[str, tuple[int, int]]  # physical interface -> received, sent bytes


_samples: deque[_Network] = deque(maxlen=2)
_ts_iface: str | None = None


def _network_sample() -> _Network:
    from . import host

    now = time.monotonic()
    # Ping, Wi-Fi and link incidents often coincide. Reuse readings in the same cycle.
    if not _samples or not 0 <= now - _samples[-1].mono < 1:
        traffic = {name: (rx, tx) for name, rx, tx, _, _ in adapters.read_net_counters()[:64]}
        _samples.append(_Network(now, host._tcp_metrics_linux(), traffic))
    return _samples[-1]


def sample_network(tailscale_iface=None):
    """Keep the previous readings in memory for the next incident."""
    global _ts_iface
    _ts_iface = tailscale_iface
    if config.INCIDENT_NETWORK:
        _network_sample()
    else:
        _samples.clear()


def _network(iface):
    from . import ping, wifi

    iface = iface or ping.last_path()[0]
    if iface == "tailscale":
        iface = _ts_iface
    sample = _network_sample()
    net = {k: sample.counters.get(k) for k in ("conntrack_used", "conntrack_max")}
    net["iface"] = iface
    prev = _samples[0]
    dt = sample.mono - prev.mono
    if 0 < dt <= 2.5 * config.PING_INTERVAL:
        net["interval_s"] = round(dt, 2)
        for key, name in (("retrans_segs", "retrans_delta"), ("estab_resets", "resets_delta"),
                          ("udp_in_errors", "udp_errors_delta")):
            before, after = prev.counters.get(key), sample.counters.get(key)
            if before is not None and after is not None and after >= before:
                net[name] = after - before
        if iface in prev.traffic and iface in sample.traffic:
            for name, before, after in zip(("rx_bps", "tx_bps"), prev.traffic[iface], sample.traffic[iface]):
                if after >= before:
                    net[name] = round(8 * (after - before) / dt)
    now = time.monotonic()
    radio = wifi.summary(now - wifi.WINDOW_S, now)
    if radio and radio.get("active") is True and (not iface or iface == radio.get("iface")):
        net["iface"] = radio.get("iface")
        net["wifi"] = dict(radio, window_s=wifi.WINDOW_S)
    return net


def _numbers(source, names, *, integer=False):
    allowed = (int,) if integer else (int, float)
    return {k: source[k] for k in names if type(source.get(k)) in allowed and 0 <= source[k] <= 1e15}


def sanitize(data) -> dict:
    """Allow only bounded scalar evidence, both before writing and on untrusted hub reads."""
    if not isinstance(data, dict):
        return {}
    out = {}
    network = data.get("network")
    if isinstance(network, dict):
        net = _numbers(network, ("retrans_delta", "resets_delta", "udp_errors_delta",
                                 "conntrack_used", "conntrack_max", "rx_bps", "tx_bps"), integer=True)
        net.update(_numbers(network, ("interval_s",)))
        iface = network.get("iface")
        if isinstance(iface, str) and 0 < len(iface) <= 32 and iface.isprintable():
            net["iface"] = iface
        radio = network.get("wifi")
        if isinstance(radio, dict) and radio.get("state") in ("connected", "disconnected"):
            w = _numbers(radio, ("roams", "disconnects", "reconnects", "tx_packets", "failed",
                                 "retries"), integer=True)
            w.update(_numbers(radio, ("window_s", "freq_mhz", "tx_mbps")))
            w["state"] = radio["state"]
            group = radio.get("ap_group")
            if (w["state"] == "connected" and radio.get("active", True) is True
                    and radio.get("iface", iface) == iface and isinstance(group, str)
                    and re.fullmatch(r"AP-[A-F0-9]{20}", group)):
                w["ap_group"] = group
            for key in ("rssi", "rssi_min"):
                if type(radio.get(key)) in (int, float) and -128 <= radio[key] <= -1:
                    w[key] = radio[key]
            if w.get("tx_packets") and "retries" in w:
                w["retries_per_100"] = round(100 * w["retries"] / w["tx_packets"], 1)
            net["wifi"] = w
        if net.keys() - {"iface", "interval_s"}:
            out["network"] = net
    processes = data.get("processes")
    if isinstance(processes, dict) and isinstance(processes.get("rows"), list):
        rows = []
        for raw in processes["rows"][:_TOP]:
            if not isinstance(raw, dict):
                continue
            pid, name = raw.get("pid"), raw.get("name")
            if type(pid) is not int or not 0 < pid < 2**31 or not isinstance(name, str) or not name[:64].isprintable():
                continue
            row = _numbers(raw, ("cpu_pct", "rss_mb"))
            if name and row:
                rows.append(dict(row, pid=pid, name=name[:64]))
        if rows:
            rank = "cpu" if processes.get("rank_by") == "cpu" else "rss"
            out["processes"] = dict(_numbers(processes, ("interval_s",)), rows=rows, rank_by=rank,
                                    truncated=processes.get("truncated") is True)
    return out


def capture(signal: str, entity: str, transition: str, *, iface: str | None = None) -> dict:
    """Return one bounded snapshot. Missing facilities never imply zero load or errors."""
    if transition not in ("open", "reopen", "close"):
        return {}
    if config.INCIDENT_PROCESSES and signal in _RESOURCE:
        return sanitize({"processes": _processes(signal, transition)})
    if config.INCIDENT_NETWORK and signal.startswith(("ping.", "wifi.", "net.")):
        return sanitize({"network": _network(entity if signal == "net.err_rate" else iface)})
    return {}
