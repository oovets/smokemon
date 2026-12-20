"""Resolve the path and expand automatic ping targets on each measurement."""

import ipaddress
import json
import os
import socket
import struct
import subprocess
from typing import NamedTuple

from . import config

_AUTO = ("gw", "gateway", "auto")


class Path(NamedTuple):
    iface: str | None
    gateway: str | None
    targets: tuple[str, ...]
    missing_gateway: bool = False


def _route_get(dst: str) -> tuple[str, str | None] | None:
    """Ask the kernel under the collector's own uid, including policy routes."""
    try:
        p = subprocess.run(["ip", "-j", "route", "get", dst],
                           capture_output=True, text=True, timeout=1.0)
        if p.returncode:
            return None
        route = json.loads(p.stdout)[0]
        iface, gateway = route["dev"], route.get("gateway")
        if isinstance(iface, str) and iface and (gateway is None or isinstance(gateway, str)):
            # A directly connected or point-to-point route may have no next hop.
            return iface, gateway or None
    except (OSError, subprocess.TimeoutExpired, ValueError, TypeError, IndexError, KeyError):
        pass
    return None


def _proc_default() -> tuple[str | None, str | None]:
    """Best active IPv4 default route when iproute2 is unavailable."""
    try:
        with open("/proc/net/route") as f:
            lines = f.read().splitlines()[1:]
    except OSError:
        return None, None
    best_metric = None
    path = (None, None)
    for line in lines:
        fields = line.split()
        if len(fields) < 8 or fields[1] != "00000000" or fields[7] != "00000000":
            continue
        try:
            flags, metric = int(fields[3], 16), int(fields[6])
            if not flags & 1 or flags & 0x200:  # !RTF_UP or RTF_REJECT
                continue
            if best_metric is not None and metric >= best_metric:
                continue
            gw = int(fields[2], 16)
            gateway = socket.inet_ntoa(struct.pack("=I", gw)) if gw and flags & 2 else None
        except (ValueError, struct.error):
            continue
        best_metric = metric
        path = (fields[0], gateway)
    return path


def _destination(specs: list[str], override: str | None) -> str:
    # Keep name resolution in the bounded fping subprocess. A route lookup
    # makes no network request, even for the gateway-only fallback below.
    first = None
    for target in specs:
        try:
            addr = ipaddress.ip_address(target)
        except ValueError:
            continue
        if addr.is_global and not addr.is_multicast:
            return str(addr)
        first = first or str(addr)
    if not any(t.lower() in _AUTO for t in specs) and first:
        return first
    if override:
        try:
            return str(ipaddress.ip_address(override))
        except ValueError:
            pass
    return "1.1.1.1"


def resolve(env: dict[str, str] | None = None) -> Path:
    """Resolve probe settings or the corresponding file overrides read by doctor."""
    # TARGETS is the historical, already-expanded list. Keep explicit
    # overrides from callers, but normally re-expand the original aliases.
    env = env or {}
    resolved = "SMOKEMON_TARGETS" not in env and tuple(config.TARGETS) != config.TARGETS_DEFAULT
    specs = config.TARGETS if resolved else config.TARGET_SPECS
    if "SMOKEMON_TARGETS" in env:
        specs = [s.strip() for s in env["SMOKEMON_TARGETS"].split(",") if s.strip()]
    if not specs:
        return Path(None, None, ())
    override = env.get("SMOKEMON_GATEWAY", os.environ.get("SMOKEMON_GATEWAY", "")).strip() or None
    dst = _destination(specs, override)
    path = _route_get(dst)
    if path is None:
        path = _proc_default() if ":" not in dst else (None, None)
    iface, gateway = path
    if resolved:
        startup = config.default_gateway()
        return Path(iface, override or (startup if startup in specs else gateway), tuple(specs))
    gateway = override or gateway
    targets = [gateway if t.lower() in _AUTO else t for t in specs]
    return Path(iface, gateway, tuple(dict.fromkeys(t for t in targets if t)), None in targets)
