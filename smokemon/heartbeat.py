"""Agent liveness, monitoring coverage and low-frequency summaries.

This is agent core, not a probe: it does not observe the host the way ping or temperature do,
it reports on the agent itself and on the few quantities that need a continuous series no
matter how quiet things are.

It exists because silence is ambiguous. Once normal operation stops reaching disk, a node with
nothing to say looks exactly like a node that died, and the hub has no way to tell the
difference. `interval_s` is carried in the row so the hub derives staleness from what the node
actually does rather than from hub-side config -- one node may run a slower heartbeat without
being declared dead.

It also carries the handful of signals that only make sense as a trend: disk headroom and SD
wear (death clocks measured in weeks, useless from incident windows alone) and the agent's own
database size, because "smokemon fills the disk it was watching" is the failure mode this whole
design is most likely to introduce and must therefore be self-observable.

At 300 seconds, a quiet node sends about 288 heartbeat rows per day. Local
baseline checkpoints and delivery cursors are accounted for separately.
"""

from __future__ import annotations

import json
import os
import statistics
import time

from . import __version__, band_status, config, core, evidence, incidents, schema, signals

_started_wall = time.time()
_started_mono = time.monotonic()
_last_beat = 0.0
_last_drops = 0


def _ping_summary(since: float) -> dict:
    """Keep first-hop samples separate and never mix two routes in one summary."""
    from .probes import ping

    iface, gateway = ping.last_path()
    since = max(since, ping.path_since())
    groups = {"ping_loss_pct": [], "ping_rtt_ms": [], "ping_late_pct": [],
              "ping_gateway_loss_pct": [], "ping_gateway_late_pct": []}
    fields = {"ping.loss": "ping_loss_pct", "ping.late": "ping_late_pct", "ping.rtt_med": "ping_rtt_ms"}
    for name, entity in signals.keys():  # noqa: SIM118 - signals is a module
        if name not in fields:
            continue
        key = fields[name]
        if entity == gateway:
            if name == "ping.rtt_med":
                continue
            key = key.replace("ping_", "ping_gateway_")
        ring = signals.ring(name, entity)
        if ring:
            groups[key].extend(v for _, v in ring.since(since, config.SIGNAL_RING))
    summary = {"ping_iface": iface, "ping_gateway": gateway,
               "ping_timeout_ms": config.PING_TIMEOUT_MS, "ping_late_ms": config.PING_LATE_MS}
    for key, values in groups.items():
        aggregate = statistics.median if key == "ping_rtt_ms" else statistics.fmean
        summary[key] = round(aggregate(values), 2) if values else None
    summary["ping_gateway_icmp"] = ping.gateway_icmp() if summary["ping_gateway_loss_pct"] is not None else None
    summary.update(ping.hop_summary(since))
    return summary


def _sizes(path: str) -> tuple[float | None, float | None]:
    """(db_mb, wal_mb). The WAL is reported separately because it is the part that grows
    between checkpoints, and a WAL that stops shrinking is the early sign of a reader holding
    a transaction open."""
    def mb(p: str) -> float | None:
        try:
            return round(os.path.getsize(p) / 1e6, 2)
        except OSError:
            return None
    return (mb(path), mb(path + "-wal"))


def _uptime_s() -> float | None:
    try:
        with open("/proc/uptime") as f:
            return round(float(f.read().split()[0]), 1)
    except (OSError, ValueError, IndexError):
        return None


def _disk(path: str) -> tuple[float | None, float | None, float | None]:
    """(free_gb, used_pct, inode_used_pct) for the filesystem holding the database -- the one
    that actually matters for the agent's own survival."""
    try:
        st = os.statvfs(os.path.dirname(path) or "/")
    except OSError:
        return (None, None, None)
    if not st.f_blocks:
        return (None, None, None)
    free_gb = round(st.f_bavail * st.f_frsize / 1e9, 2)
    used_pct = round(100.0 * (1 - st.f_bfree / st.f_blocks), 1)
    inode_pct = round(100.0 * (1 - st.f_ffree / st.f_files), 1) if st.f_files else None
    return (free_gb, used_pct, inode_pct)


def collect(conn) -> None:
    global _last_beat, _last_drops
    now = time.time()
    mono = time.monotonic()
    drops = signals.drops()
    errors = signals.probe_errors()
    ping_summary = _ping_summary(max(_last_beat, mono - config.HEARTBEAT_INTERVAL))
    from .probes import host as hostprobe  # local: keeps import order free of probe side effects
    from .probes import wifi

    db_mb, wal_mb = _sizes(config.DB_PATH)
    free_gb, used_pct, inode_pct = _disk(config.DB_PATH)
    n_signals, sig_bytes = signals.stats()
    h = hostprobe.last()
    wireless = wifi.summary(_last_beat, mono)
    if wireless and (adaptive := band_status.current(now)):
        wireless["adaptive"] = adaptive

    schema.insert(conn, "heartbeats", [{
        "ts": now,
        "interval_s": config.HEARTBEAT_INTERVAL,
        "uptime_s": _uptime_s(),
        # Rises monotonically while the agent stays up, so a restart is visible as a reset.
        # This is the ONLY thing that catches a crash loop restarting faster than any rule's
        # for_s -- such a node never keeps a candidate long enough to open an incident and
        # would otherwise look perfectly healthy.
        "agent_uptime_s": round(time.monotonic() - _started_mono, 1),
        "db_mb": db_mb, "wal_mb": wal_mb,
        "disk_free_gb": free_gb, "disk_used_pct": used_pct, "inode_used_pct": inode_pct,
        "write_mb_day": h.get("write_mb_day"), "wear_pct": h.get("wear_pct"),
        "rss_mb": h.get("rss_mb"), "cpu_pct": h.get("cpu_pct"),
        "load1": h.get("load1"),
        "mem_used_pct": h.get("mem_used_pct"),
        "swap_used_pct": h.get("swap_used_pct"),
        "temp_c": h.get("temp_c"),
        "throttle_bits": h.get("throttle_bits"),
        "open_incidents": incidents.open_count(conn),
        # A node whose detector has gone quiet because a probe stopped feeding signals looks
        # identical to a healthy one. These two make that distinguishable, and prove the
        # memory bound in production rather than only in a test.
        "signals": n_signals, "signal_kb": round(sig_bytes / 1024.0, 1),
        "signal_drops": drops,
        "signal_drops_interval": drops - _last_drops if drops >= _last_drops else drops,
        "probe_faults": ",".join(sorted(errors)) or None,
        "site": config.SITE or None,
        "hardware_json": evidence.heartbeat(),
        "wifi_json": json.dumps(wireless, separators=(",", ":"), allow_nan=False) if wireless else None,
        **ping_summary,
        "ver": __version__,
    }])
    conn.commit()
    _last_beat, _last_drops = mono, drops

    if signals.should_warn_drops(now):
        core.log(f"signals: registry full at {config.SIGNAL_MAX}; "
                 f"{signals.drops()} feeds dropped -- coverage is incomplete")
