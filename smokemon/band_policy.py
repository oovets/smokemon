"""Decide when to compare Wi-Fi bands using existing, consecutive node heartbeats."""

from __future__ import annotations

import json
import math
import statistics
from dataclasses import dataclass

# Require prolonged degradation before disrupting a working link. Keep the
# trial shorter to limit time on a potentially worse band.
MIN_BASELINE = 1800
MIN_WINDOW = 900


@dataclass(frozen=True)
class Link:
    iface: str
    gateway: str
    band: str
    ap: str | None
    timeout: int
    filtered: bool


@dataclass(frozen=True)
class Quality:
    loss: float
    rtt: float
    failures: float
    gateway: float | None
    late: float | None

    def public(self) -> dict:
        return {key: round(getattr(self, key), 3) for key in ("loss", "rtt", "failures")}

    def degraded(self) -> bool:
        # External loss alone could be anywhere upstream. A silent or rate-
        # limited gateway alone is not evidence that a different band helps.
        local_delay = self.failures >= 0.5 or (self.late or 0) >= 10
        local_loss = local_delay or (self.gateway or 0) >= 1
        return (self.loss >= 1 and local_loss or self.rtt >= 80 and local_delay
                or self.failures >= 2 and ((self.gateway or 0) >= 0.5 or (self.late or 0) >= 5))


@dataclass(frozen=True)
class Sample:
    ts: float
    uptime: float
    link: Link
    quality: Quality
    failed: int
    packets: int


def _number(value, maximum=1e12):
    return type(value) in (float, int) and 0 <= value <= maximum


def sample(row, interval: float, wifi_interval: float) -> Sample | None:
    """Missing counters, unmeasured targets and partial associations are unknown."""
    raw = row["wifi_json"]
    if not isinstance(raw, str) or len(raw) > 16384:
        return None
    try:
        w = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(w, dict):
        return None
    freq = w.get("freq_mhz")
    if not _number(freq):
        return None
    band = "2.4" if 2400 <= freq < 2500 else "5" if 4900 <= freq < 5925 else None
    count, sent, failed = w.get("samples"), w.get("tx_packets"), w.get("failed")
    if (not band or not w.get("iface") or w["iface"] != row["ping_iface"] or not row["ping_gateway"]
            or w.get("state") != "connected" or w.get("active") is not True
            or type(count) is not int or count < max(3, 0.8 * interval / wifi_interval)
            or w.get("connected") != count or any(w.get(k) != 0 for k in ("roams", "disconnects", "reconnects"))
            or type(sent) is not int or not 100 <= sent <= 10**12
            or type(failed) is not int or not 0 <= failed <= 10**12
            or row["interval_s"] != interval or row["signal_drops_interval"] != 0
            or not _number(row["agent_uptime_s"]) or row["agent_uptime_s"] < interval - 1
            or not _number(row["ts"]) or not _number(row["ping_timeout_ms"], 60000)
            or row["ping_timeout_ms"] <= 0):
        return None
    faults = set((row["probe_faults"] or "").split(","))
    if faults.intersection(("ping", "wifi", "collector.ping", "collector.wifi", "collector.heartbeat")):
        return None
    mode = row["ping_gateway_icmp"]
    if mode not in ("responsive", "filtered"):
        return None
    loss, rtt = row["ping_loss_pct"], row["ping_rtt_ms"]
    gateway, late = row["ping_gateway_loss_pct"], row["ping_gateway_late_pct"]
    if not (_number(loss, 100) and _number(rtt, row["ping_timeout_ms"])
            and _number(gateway, 100) and _number(late, 100)):
        return None
    if mode == "filtered":
        gateway = late = None
    link = Link(w["iface"], row["ping_gateway"], band, w.get("ap"), row["ping_timeout_ms"], mode == "filtered")
    return Sample(row["ts"], row["agent_uptime_s"], link,
                  Quality(loss, rtt, 100 * failed / sent, gateway, late), failed, sent)


def _size(interval: float, duration: int) -> int:
    # Bound query size, trial time and the minimum number of independent reports.
    return max(3, math.ceil(duration / interval)) if 60 <= interval <= 600 else 0


def baseline_size(interval: float) -> int:
    return _size(interval, MIN_BASELINE)


def window_size(interval: float) -> int:
    return _size(interval, MIN_WINDOW)


def consecutive(samples: list[Sample], interval: float) -> bool:
    return all(b.link == a.link and abs(b.ts - a.ts - interval) <= 5
               and abs(b.uptime - a.uptime - interval) <= 5 for a, b in zip(samples, samples[1:]))


def aggregate(samples: list[Sample]) -> Quality:
    def avg(field):
        values = [getattr(s.quality, field) for s in samples]
        return None if None in values else statistics.fmean(values)

    return Quality(avg("loss"), statistics.median(s.quality.rtt for s in samples),
                   100 * sum(s.failed for s in samples) / sum(s.packets for s in samples),
                   avg("gateway"), avg("late"))


def evidence(rows, now, interval, wifi_interval) -> tuple[str, Quality | None, Link | None]:
    n = baseline_size(interval)
    if not n or len(rows) != n:
        return "insufficient", None, None
    samples = [sample(r, interval, wifi_interval) for r in rows]
    if (None in samples or not consecutive(samples, interval)
            or not 0 <= now - samples[-1].ts <= interval + 10):
        return "insufficient", None, None
    quality = aggregate(samples)
    sustained = quality.degraded() and all(s.quality.degraded() for s in samples)
    return "degraded" if sustained else "healthy", quality, samples[-1].link


def verdict(before: Quality, after: Quality) -> str:
    """Veto regressions before testing meaningful gains. Units are points or ms."""
    if (after.loss > before.loss + 0.25 or after.failures > before.failures + 0.25
            or after.rtt > before.rtt + max(5, before.rtt * 0.20)
            or (after.gateway or 0) > (before.gateway or 0) + 0.5
            or (after.late or 0) > (before.late or 0) + 5):
        return "worse"
    if (before.loss - after.loss >= max(0.5, 0.25 * before.loss)
            or before.rtt - after.rtt >= max(10, 0.20 * before.rtt)
            or before.failures - after.failures >= max(0.5, 0.3 * before.failures)):
        return "improved"
    return "no_gain"
