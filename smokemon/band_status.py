"""Public, bounded subset of the node's adaptive Wi-Fi decision.

Apply the same allow-list before shipping and when serving a peer's report.
Local radio identifiers and recovery state must stay on the node.
"""

import json
import os
import stat
from pathlib import Path

STATUS = Path("/run/smokemon-band/status.json")

_STATES = ("watching", "trial", "kept", "restored", "blocked", "recovering",
           "returning", "returned", "fallback")
_REASONS = ("healthy", "insufficient", "degraded", "improved", "no_gain", "worse",
            "connectivity", "radio", "timeout", "interrupted", "disabled", "preferred")
_MEASURES = (("loss", 100), ("rtt", 60_000), ("failures", 1_000_000))
_MAX_TS = 253_402_300_799  # end of year 9999 in UTC


def _valid(value, upper, lower=0):
    return type(value) in (float, int) and lower <= value <= upper


def sanitize(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    state, reason, ts = raw.get("state"), raw.get("reason"), raw.get("ts")
    if state not in _STATES or reason not in _REASONS or not _valid(ts, _MAX_TS, 1):
        return None
    result = {"state": state, "reason": reason, "ts": ts}
    for key in ("source", "target"):
        if raw.get(key) in ("2.4", "5"):
            result[key] = raw[key]
    if _valid(raw.get("until"), _MAX_TS, ts):
        result["until"] = raw["until"]
    for key in ("before", "after"):
        data = raw.get(key)
        if isinstance(data, dict):
            valid = {k: data[k] for k, limit in _MEASURES if _valid(data.get(k), limit)}
            if valid:
                result[key] = valid
    return result


def current(now: float) -> dict | None:
    """Only show a live local worker. Its next timer tick is at most ~140 s away."""
    try:
        with os.fdopen(os.open(STATUS, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 2048 or not 0 <= now - info.st_mtime <= 300:
                return None
            return sanitize(json.loads(stream.read(2049)))
    except (OSError, ValueError, RecursionError):
        return None
