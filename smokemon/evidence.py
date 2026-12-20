"""Bounded optional details tied to the source transition, never a separate stream."""

from __future__ import annotations

import json

from . import config, core
from .probes import diagnostics, hardware

MAX_BYTES = 8192
HARDWARE_BYTES = 4096
MAX_SNAPSHOTS = 12


def _encode(data, limit):
    if data:
        try:
            raw = json.dumps(data, separators=(",", ":"), allow_nan=False)
        except (ValueError, TypeError, RecursionError):
            return None
        if len(raw) <= limit:  # JSON encoding is ASCII
            return raw
    return None


def _hardware():
    if config.HARDWARE_ENABLED:
        try:
            return hardware.normalize(hardware.snapshot())
        except Exception as exc:
            # Optional sensors must never stop the heartbeat or the incident.
            core.log(f"hardware unavailable ({type(exc).__name__})")
    return {}


def heartbeat():
    return _encode(hardware.summary(_hardware()), HARDWARE_BYTES)


def capture(act, transition):
    if transition not in ("open", "reopen", "close"):
        return None
    data = {}
    try:
        iface = act.ping_path[0] if act.ping_path else None
        data = diagnostics.capture(act.signal, act.entity, transition, iface=iface)
    except Exception as exc:
        core.log(f"incident snapshot unavailable ({type(exc).__name__})")
    if act.signal.startswith("host."):
        sensors = _hardware()
        if sensors:
            data["hardware"] = sensors
    return _encode(data, MAX_BYTES)


def normalize(raw):
    """Treat stored JSON as untrusted, including on imported or upgraded hubs."""
    if not isinstance(raw, str) or not raw or len(raw) > MAX_BYTES:
        return {}
    try:
        obj = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    if not isinstance(obj, dict):
        return {}
    result = diagnostics.sanitize(obj)
    sensors = hardware.normalize(obj.get("hardware"))
    if sensors:
        result["hardware"] = sensors
    return result


def incoming(column, raw):
    """Keep unknown fields and oversized snapshots off disk even on mixed-version hubs."""
    if not isinstance(raw, str):
        return None
    if column == "hardware_json":
        return _encode(hardware.summary(hardware.normalize(raw)), HARDWARE_BYTES)
    if column == "diagnostics_json":
        return _encode(normalize(raw), MAX_BYTES)
    raise ValueError("unexpected evidence column")


def detail(conn, node, uid, until):
    # Keep the extra payload off the overview, alert evaluation and list paths.
    if not any(r[1] == "diagnostics_json" for r in conn.execute("PRAGMA table_info(incidents)")):
        return []
    rows = conn.execute("""SELECT ts,transition,diagnostics_json FROM incidents
        WHERE uid=? AND node=? AND ts<=? AND transition IN ('open','reopen','close')
        AND diagnostics_json IS NOT NULL AND length(diagnostics_json)<=?
        ORDER BY ts DESC,id DESC LIMIT ?""", (uid, node, until, MAX_BYTES, MAX_SNAPSHOTS))
    return [{"ts": ts, "transition": phase, **data} for ts, phase, raw in rows if (data := normalize(raw))]
