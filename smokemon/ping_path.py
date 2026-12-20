"""Resolve the path and expand automatic ping targets on each measurement."""

import ipaddress
import json
import os
import re
import socket
import struct
import subprocess
import time
from typing import NamedTuple

from . import config

_AUTO = ("gw", "gateway", "auto")
# The first router past the gateway, usually the ISP's edge. Opt-in: add "hop" to SMOKEMON_TARGETS.
_HOP = ("hop", "isp")
HOP_TTL_S = 1800.0      # keep a discovered hop this long before asking again
HOP_RETRY_S = 300.0     # after a failed discovery, wait this long before retrying
_TTL_EXCEEDED = re.compile(r"[Ff]rom ([0-9A-Fa-f:.]+)\S*.*[Tt]ime to live exceeded")
_hop_cache: dict = {}


class Path(NamedTuple):
    iface: str | None
    gateway: str | None
    targets: tuple[str, ...]
    missing_gateway: bool = False
    hop: str | None = None


def discover_hop(dst: str, iface: str | None, gateway: str | None) -> str | None:
    """Address of the second hop towards `dst`: one echo with TTL 2, read from the router's
    "time to live exceeded" reply. None when it stays silent (many do), equals the gateway or
    is not an address. One packet, one second at most."""
    cmd = ["ping", "-n", "-c", "1", "-W", "1", "-t", "2"]
    if iface:
        cmd += ["-I", iface]
    try:
        p = subprocess.run([*cmd, dst], capture_output=True, text=True, timeout=3.0)
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = _TTL_EXCEEDED.search(p.stdout + p.stderr)
    if not m:
        return None
    try:
        addr = str(ipaddress.ip_address(m.group(1).rstrip(":")))
    except ValueError:
        return None
    return None if addr in (gateway, dst) else addr


def _hop(dst: str, iface: str | None, gateway: str | None) -> str | None:
    """discover_hop(), remembered per route so a measurement cycle does not wait on it."""
    key = (dst, iface, gateway)
    hit = _hop_cache.get(key)
    now = time.monotonic()
    if hit and hit[1] > now:
        return hit[0]
    addr = discover_hop(dst, iface, gateway)
    _hop_cache.clear()
    _hop_cache[key] = (addr, now + (HOP_TTL_S if addr else HOP_RETRY_S))
    return addr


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
    want_hop = any(t.lower() in _HOP for t in specs)
    if resolved:
        startup = config.default_gateway()
        gateway = override or (startup if startup in specs else gateway)
        hop = _hop(dst, iface, gateway) if want_hop and gateway else None
        targets = [hop if t.lower() in _HOP else t for t in specs]
        return Path(iface, gateway, tuple(dict.fromkeys(t for t in targets if t)), hop=hop)
    gateway = override or gateway
    # The hop is only worth measuring next to a gateway: on its own it says nothing new.
    hop = _hop(dst, iface, gateway) if want_hop and gateway else None
    targets = [gateway if t.lower() in _AUTO else hop if t.lower() in _HOP else t for t in specs]
    # A silent hop is not a missing gateway: drop it rather than reporting incomplete coverage.
    missing = any(t.lower() in _AUTO for t in specs) and gateway is None
    return Path(iface, gateway, tuple(dict.fromkeys(t for t in targets if t)), missing, hop if hop in targets else None)
