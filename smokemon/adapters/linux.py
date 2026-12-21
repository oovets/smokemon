"""Linux adapters: /proc/net/dev counters, tailscale0, iw/proc WiFi. Stdlib + iw."""

import hmac
import ipaddress
import os
import re
import secrets
import shutil
import subprocess
import time
from functools import lru_cache
from pathlib import Path

from .. import config

_TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")
_SKIP = ("lo", "veth", "docker", "br-", "virbr", "vnet", "tap")
_IW = shutil.which("iw")  # cached at import: the binary path does not move at runtime
_group_key: tuple[tuple[str, str], bytes] | None = None


def detect_tailscale_iface() -> str | None:
    try:
        with open("/proc/net/dev") as f:
            if any(line.split(":", 1)[0].strip() == "tailscale0" for line in f if ":" in line):
                return "tailscale0"
    except OSError:
        pass
    try:
        out = subprocess.run(["ip", "-o", "-4", "addr", "show"], capture_output=True, text=True, timeout=10).stdout
    except Exception:  # noqa: BLE001
        return None
    for line in out.splitlines():
        p = line.split()
        if len(p) >= 4 and p[2] == "inet":
            try:
                if ipaddress.ip_address(p[3].split("/")[0]) in _TAILSCALE_NET:
                    return p[1]
            except ValueError:
                continue
    return None


def read_net_counters() -> list[tuple[str, int, int, int, int]]:
    rows: list[tuple[str, int, int, int, int]] = []
    try:
        with open("/proc/net/dev") as f:
            lines = f.readlines()
    except OSError:
        return rows
    for line in lines[2:]:  # two header rows
        if ":" not in line:
            continue
        name, _, rest = line.partition(":")
        iface = name.strip()
        if iface.startswith(_SKIP):
            continue
        fields = rest.split()
        # rx: bytes packets ... (0,1); tx: bytes packets ... (8,9)
        if len(fields) < 16:
            continue
        try:
            rows.append((iface, int(fields[0]), int(fields[8]),
                         int(fields[1]), int(fields[9])))  # iface, ib, ob, ip, op
        except (ValueError, IndexError):
            continue
    return rows


def read_net_errors() -> list[tuple[str, int]]:
    """[(iface, errs_plus_drops)] as cumulative counters, both directions summed.

    /proc/net/dev columns are rx: bytes packets errs drop ... (0-3), tx: bytes packets errs
    drop ... (8-11). Errors and drops are summed because for the question this feeds -- "is
    this link misbehaving" -- a dropped frame and a malformed one mean the same thing."""
    rows: list[tuple[str, int]] = []
    try:
        with open("/proc/net/dev") as f:
            lines = f.readlines()
    except OSError:
        return rows
    for line in lines[2:]:
        if ":" not in line:
            continue
        name, _, rest = line.partition(":")
        iface = name.strip()
        if iface.startswith(_SKIP):
            continue
        fields = rest.split()
        if len(fields) < 16:
            continue
        try:
            rows.append((iface, int(fields[2]) + int(fields[3])
                         + int(fields[10]) + int(fields[11])))
        except (ValueError, IndexError):
            continue
    return rows


def _wifi_ifaces() -> list[str]:
    # A modern driver can expose phy80211 without the old WEXT wireless directory.
    return sorted(name for name in os.listdir("/sys/class/net")
                  if any(os.path.isdir(f"/sys/class/net/{name}/{entry}") for entry in ("wireless", "phy80211")))


def _wireless_stats(iface: str) -> dict:
    """Parse /proc/net/wireless data row for `iface`. Returns noise + counters when
    present; missing values become None. The data line for an interface has the layout:
       face: status link level noise   nwid crypt frag retry misc   beacon
    indices after the colon: 0=status 1=link 2=level 3=noise 4..8=discard 9=beacon."""
    out: dict = {"noise_dbm": None, "retry_count": None, "discard_count": None, "beacon_loss": None}
    try:
        with open("/proc/net/wireless") as f:
            for line in f:
                if not line.strip().startswith(iface + ":"):
                    continue
                cols = line.split(":", 1)[1].split()
                try:
                    noise = int(float(cols[3].rstrip(".")))
                    out["noise_dbm"] = noise if -128 < noise < 0 else None
                except (IndexError, ValueError):
                    pass
                try:
                    out["retry_count"] = int(cols[7].rstrip("."))
                except (IndexError, ValueError):
                    pass
                try:
                    discard = sum(int(cols[i].rstrip(".")) for i in (4, 5, 6, 8))
                    out["discard_count"] = discard
                except (IndexError, ValueError):
                    pass
                try:
                    out["beacon_loss"] = int(cols[9].rstrip("."))
                except (IndexError, ValueError):
                    pass
                break
    except OSError:
        pass
    return out


@lru_cache(maxsize=1)
def _machine_key() -> bytes:
    """Keep the identifier local. A node without a machine ID gets process-local labels."""
    for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            value = Path(path).read_bytes().strip()
        except OSError:
            continue
        if re.fullmatch(rb"[0-9a-f]{32}", value) and value != b"0" * 32:
            return value
    return secrets.token_bytes(32)


def _ap_label(address: str) -> str:
    data = f"smokemon/wifi/{config.NODE}/{address.lower()}".encode()
    return "AP-" + hmac.digest(_machine_key(), data, "sha256").hex()[:10].upper()


def accept_ap_key(destination, key):
    """Keep the per-site key only in RAM, tied to this single enrolled destination."""
    global _group_key
    valid = (len(config.HUBS) == 1 and config.HUBS[0] == destination
             and isinstance(key, str) and re.fullmatch(r"[a-fA-F0-9]{64}", key))
    _group_key = (destination, bytes.fromhex(key)) if valid else None


def _ap_group(address):
    current = _group_key
    if current is None or len(config.HUBS) != 1 or config.HUBS[0] != current[0]:
        return None
    # Never group placeholder, broadcast or multicast BSSIDs.
    if address == "00:00:00:00:00:00" or int(address[:2], 16) & 1:
        return None
    data = b"smokemon/ap-group/v1\0" + address.lower().encode("ascii")
    return "AP-" + hmac.digest(current[1], data, "sha256").hex()[:20].upper()


def _iw(iface: str, *args: str, deadline: float) -> tuple[str, str | None]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return "", "timeout"
    try:
        result = subprocess.run([_IW, "dev", iface, *args], capture_output=True, text=True,
                                errors="replace", timeout=remaining, stdin=subprocess.DEVNULL,
                                env={"LC_ALL": "C"})
    except PermissionError:
        return "", "permission"
    except subprocess.TimeoutExpired:
        return "", "timeout"
    except OSError:
        return "", "iw_failed"
    if result.returncode:
        if "Operation not permitted" in result.stderr or "Permission denied" in result.stderr:
            return "", "permission"
        return "", "iw_failed"
    return result.stdout, None


def _number(text: str, field: str, low: int, high: int, *, rate=False) -> float | int | None:
    # Match the entire field label so that an SSID cannot masquerade as an observation.
    if rate:
        pattern = r"(\d{1,7}(?:\.\d+)?)\s+MBit/s"
    elif field == "freq":
        # iw versions differ, for example 2437 and 2437.0 MHz.
        pattern = r"(\d{1,6}(?:\.\d+)?)(?=\s|$)"
    else:
        pattern = r"(-?\d{1,20})(?=\s|$)"
    match = re.search(r"^[ \t]*" + field + r":[ \t]*" + pattern, text, re.MULTILINE)
    if match:
        value = float(match[1]) if "." in match[1] else int(match[1])
        if low <= value <= high:
            return value
    return None


def _link(iface: str, deadline: float) -> dict:
    out, error = _iw(iface, "link", deadline=deadline)
    if error:
        return {"iface": iface, "state": "unavailable", "reason": error}
    if out.strip().startswith("Not connected"):
        return {"iface": iface, "state": "disconnected"}
    match = re.match(r"Connected to ((?:[0-9a-f]{2}:){5}[0-9a-f]{2})\b", out, re.I)
    if not match:
        return {"iface": iface, "state": "unavailable", "reason": "invalid_link"}
    address = match[1]
    # Some client drivers return an empty dump but expose counters for a
    # specific AP. Other drivers only support a dump. Share one timeout.
    stations, error = _iw(iface, "station", "get", address, deadline=deadline)
    if not stations.strip() and error in (None, "iw_failed"):
        stations, error = _iw(iface, "station", "dump", deadline=deadline)
    # Discard other stations, including a new AP if roaming raced these two reads.
    station = next((s for s in re.split(r"(?m)^Station ", stations)[1:]
                    if s[:17].lower() == address.lower() and s[17:18].isspace()), "")
    fields = out + "\n" + station
    return {
        "state": "connected", "iface": iface, "ap": _ap_label(address), "ap_group": _ap_group(address),
        "freq_mhz": _number(out, "freq", 1, 100000),
        "rssi": _number(fields, "signal", -127, -1),
        "tx_mbps": _number(fields, "tx bitrate", 0, 100000, rate=True),
        "noise_dbm": _wireless_stats(iface)["noise_dbm"],
        # /proc/net/wireless's retry discard column is not an 802.11 retry count.
        "tx_packets": _number(station, "tx packets", 0, 2**64 - 1),
        "retries": _number(station, "tx retries", 0, 2**64 - 1),
        "failed": _number(station, "tx failed", 0, 2**64 - 1),
        "reason": error,
    }


def wifi_probe(preferred: str | None = None) -> dict:
    """Prefer the routed Wi-Fi adapter, otherwise a connected spare. Never scan."""
    try:
        ifaces = _wifi_ifaces()
    except OSError:
        return {"state": "unavailable", "reason": "sysfs"}
    if not ifaces:
        return {"state": "absent"}
    if not _IW:
        return {"state": "unavailable", "iface": preferred if preferred in ifaces else ifaces[0],
                "reason": "no_iw"}
    deadline = time.monotonic() + 2.0  # one total budget on the scheduler thread
    if preferred in ifaces:
        return _link(preferred, deadline)
    first = None
    for iface in ifaces[:4]:
        sample = _link(iface, deadline)
        if sample["state"] == "connected":
            return sample
        if first is None:
            first = sample
    return first
