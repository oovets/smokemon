"""Per-interface link errors, fed to the detector as a rate.

Samples /proc/net/dev, canonicalises the interface name (the Tailscale interface is relabeled
"tailscale" so an incident keeps the same entity across a tailscaled restart that renumbers
it), and hands the value to incidents.evaluate(). Nothing is written per cycle: the detector
keeps samples in memory and persists only what a rule confirms.

Keep a short in-memory baseline for traffic and transport counters. Only an incident
transition can persist those measurements."""

import time

from .. import adapters, config, incidents
from . import diagnostics

_ts = {"iface": None, "exp": 0.0}
_prev_err: dict[str, tuple[int, float]] = {}   # iface -> (cumulative errs+drops, ts)
# Interfaces that vanish for more than 10 ping cycles stop being tracked; this bounds memory
# on hosts with churning container/virtual interfaces while keeping stable interfaces across
# a missed cycle or two.
_IFACE_STALE_S = 10 * config.PING_INTERVAL


def _tailscale_iface() -> str | None:
    now = time.time()
    if now >= _ts["exp"]:
        _ts["iface"] = adapters.detect_tailscale_iface()
        _ts["exp"] = now + 300
    return _ts["iface"]


def collect(conn) -> None:
    tsi = _tailscale_iface()
    diagnostics.sample_network(tsi)
    _feed_error_rates(conn, time.time(), tsi)


def _feed_error_rates(conn, ts: float, tsi: str | None) -> None:
    """Interface errors/drops as a per-second rate.

    Throughput is deliberately NOT a signal: high traffic is context, not an anomaly, and a
    z-rule over it would open an incident every time somebody downloaded something large.
    Errors are different -- a link dropping frames is wrong at any bandwidth.

    A counter that goes backwards means the interface (or the box) restarted; that is a reset,
    not a negative error rate, so it re-seeds without emitting."""
    for iface, errs in adapters.read_net_errors():
        name = "tailscale" if iface == tsi else iface
        prev = _prev_err.get(name)
        _prev_err[name] = (errs, ts)
        if prev is None:
            continue
        prev_errs, prev_ts = prev
        dt = ts - prev_ts
        if dt <= 0 or errs < prev_errs:
            continue
        incidents.evaluate(conn, "net.err_rate", name, (errs - prev_errs) / dt, ts)
    # Evict stale entries (e.g. removed container veths) so the dict stays bounded.
    for name in list(_prev_err):
        if ts - _prev_err[name][1] > _IFACE_STALE_S:
            del _prev_err[name]
