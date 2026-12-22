"""Reversible, runtime-only band trials for a pair of existing supplicant profiles.

The caller journals the ticket before apply(). A crash between the two priority
changes leaves both bands enabled. Neither credentials nor radio addresses are
needed. No save_config, select_network or disconnect operations are used.
"""

import hashlib
import json
import os
import re
import socket
import subprocess
import tempfile
import time
from dataclasses import dataclass

from .adapters.linux import _ap_label

RUNTIME = "/run/smokemon-band"


class RadioError(RuntimeError):
    """Only fixed messages may escape the control interface."""


def _label(*values) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _fields(reply: str) -> dict:
    return dict(line.split("=", 1) for line in reply.splitlines() if "=" in line)


def _band(freq: str) -> str | None:
    if re.fullmatch(r"[0-9]{4}", freq):
        if 2400 <= int(freq) < 2500:
            return "2.4"
        if 4900 <= int(freq) < 5925:
            return "5"
    return None


@dataclass(frozen=True)
class _Profile:
    id: str
    freqs: list[str]
    key_mgmt: str
    priority: int


class Radio:
    def __init__(self, iface: str):
        if not isinstance(iface, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}", iface):
            raise RadioError("invalid interface")
        self.iface = iface

    def _cmd(self, *args: str) -> str:
        # With PrivateTmp the supplicant cannot reach a client socket in /tmp.
        socket_dir = ["-s", RUNTIME] if os.path.isdir(RUNTIME) else []
        try:
            p = subprocess.run(["wpa_cli", *socket_dir, "-i", self.iface, *args], timeout=2, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                               env={"LC_ALL": "C", "PATH": "/usr/sbin:/usr/bin:/sbin:/bin"})
        except (OSError, UnicodeError, subprocess.TimeoutExpired):
            raise RadioError("supplicant unavailable") from None
        if p.returncode or p.stdout.startswith(("FAIL", "UNKNOWN COMMAND")):
            raise RadioError("supplicant rejected request")
        return p.stdout.rstrip("\r\n")

    def _ok(self, *args: str) -> None:
        if self._cmd(*args) != "OK":
            raise RadioError("missing acknowledgement")

    def _profiles(self, network: str, source: str, *, restoring=False) -> tuple[_Profile, _Profile]:
        # LIST_NETWORKS and STATUS return the same escaped spelling of the SSID.
        # The local fingerprint lets us find the pair even with no association.
        rows = [line.split("\t") for line in self._cmd("list_networks").splitlines()[1:]]
        if any(len(row) != 4 for row in rows):
            raise RadioError("invalid profile list")
        pair = [row for row in rows if _label(self.iface, row[1]) == network]
        if len(pair) != 2 or pair[0][0] == pair[1][0]:
            raise RadioError("need exactly two profiles")
        profiles = {}
        for ident, _, pin, flags in pair:
            if restoring:
                # Authentication failure can temporarily suppress a profile.
                flags = flags.replace("[TEMP-DISABLED]", "")
            if not re.fullmatch("[0-9]{1,9}", ident) or pin != "any" or flags not in ("", "[CURRENT]"):
                raise RadioError("pinned or unavailable profile")
            if self._cmd("get_network", ident, "disabled") != "0":
                raise RadioError("disabled profile")
            freqs = self._cmd("get_network", ident, "freq_list").split()
            bands = {_band(f) for f in freqs}
            if len(bands) != 1 or None in bands or len(freqs) > 64:
                raise RadioError("need separate band restrictions")
            priority = self._cmd("get_network", ident, "priority")
            key = self._cmd("get_network", ident, "key_mgmt")
            if not re.fullmatch("-?[0-9]{1,9}", priority) or not key:
                raise RadioError("invalid profile")
            profiles[bands.pop()] = _Profile(ident, freqs, key, int(priority))
        if set(profiles) != {"2.4", "5"} or profiles["2.4"].key_mgmt != profiles["5"].key_mgmt:
            raise RadioError("incompatible pair")
        return profiles[source], profiles["5" if source == "2.4" else "2.4"]

    def _bss(self) -> list[dict]:
        # WPA_BSS_MASK_{FREQ,LEVEL,AGE,SSID,DELIM,UPDATE_IDX}. The ordinary
        # scan_results list also contains cached APs from previous scans.
        reply = self._cmd("bss", "RANGE=ALL", "MASK=421284")
        return [_fields(block) for block in re.split(r"(?m)^(?:====|####)$", reply) if block.strip()]

    def _request_scan(self, target: _Profile, *, associate=False) -> None:
        freqs = "freq=" + ",".join(target.freqs)
        if self._cmd("get_network", target.id, "scan_ssid") != "1":
            if associate:
                self._ok("reassociate")
            else:
                self._ok("scan", "TYPE=ONLY", "only_new=1", freqs, "scan_id=" + target.id)
            return
        # A manual scan_id can still send a wildcard probe for a hidden SSID.
        # Pass the exact bytes privately to the supplicant, never in argv.
        name = self._cmd("get_network", target.id, "ssid")
        if name.startswith('"') and name.endswith('"'):
            name = name[1:-1].encode().hex()
        if not re.fullmatch(r"(?:[a-fA-F0-9]{2}){1,32}", name):
            raise RadioError("invalid hidden profile")
        # A plain REASSOCIATE starts another scan which can miss the hidden
        # target. Allow network selection on the directed scan itself, only
        # after a separate scan-only preflight and priority checks.
        mode = "" if associate else "TYPE=ONLY "
        request = f"SCAN {mode}only_new=1 {freqs} ssid {name}"
        try:
            with tempfile.TemporaryDirectory(dir=RUNTIME) as tmp, socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
                sock.settimeout(2)
                sock.bind(tmp + "/scan")
                sock.connect("/run/wpa_supplicant/" + self.iface)
                sock.send(request.encode("ascii"))
                if sock.recv(32).strip() != b"OK":
                    raise RadioError("directed scan rejected")
        except OSError:
            raise RadioError("directed scan unavailable") from None

    def _scan(self, network: str, target: _Profile) -> None:
        try:
            previous = max((int(row["update_idx"]) for row in self._bss()), default=-1)
            self._request_scan(target)
            started = time.monotonic()
            for _ in range(12):
                time.sleep(0.5)
                for row in self._bss():
                    if (row["freq"] in target.freqs and _label(self.iface, row["ssid"]) == network
                            and int(row["update_idx"]) > previous and -75 <= int(row["level"]) < 0
                            and 0 <= int(row["age"]) <= time.monotonic() - started + 1):
                        return
                if time.monotonic() - started >= 6:
                    break
        except (KeyError, ValueError):
            raise RadioError("unsupported scan results") from None
        raise RadioError("no fresh candidate")

    @staticmethod
    def _binding(source: _Profile, target: _Profile, ticket: dict) -> str:
        return _label(ticket["network"], ticket["source"], ticket["priorities"], ticket.get("profiles"), source.id,
                      source.freqs, target.id, target.freqs, source.key_mgmt)

    def prepare(self, source: str) -> dict:
        """Bind the ticket to the preferred profile even when using fallback."""
        state = _fields(self._cmd("status"))
        if (state.get("wpa_state") != "COMPLETED" or not state.get("ssid") or source not in ("2.4", "5")
                or _band(state.get("freq", "")) != source):
            raise RadioError("association changed")
        network = _label(self.iface, state["ssid"])
        old, new = self._profiles(network, source)
        if old.id != state.get("id") or state["freq"] not in old.freqs or old.priority == new.priority:
            raise RadioError("ambiguous profile preference")
        if old.priority < new.priority:
            # A return uses rejoin(), which scans immediately before the move.
            old, new = new, old
            source = _band(old.freqs[0])
        else:
            self._scan(network, new)
        ticket = dict(source=source, network=network, priorities=[old.priority, new.priority], ready=time.monotonic())
        ticket["profiles"] = {_band(p.freqs[0]): _label(network, p.id) for p in (old, new)}
        ticket["binding"] = self._binding(old, new, ticket)
        return ticket

    def _check(self, ticket: dict, *, restoring=False) -> tuple[_Profile, _Profile]:
        if not isinstance(ticket, dict) or ticket.get("source") not in ("2.4", "5"):
            raise RadioError("invalid ticket")
        priorities = ticket.get("priorities")
        if (not isinstance(priorities, list) or len(priorities) != 2
                or not all(type(p) is int and abs(p) < 10**9 for p in priorities) or priorities[0] <= priorities[1]):
            raise RadioError("invalid priorities")
        old, new = self._profiles(ticket.get("network"), ticket["source"], restoring=restoring)
        if self._binding(old, new, ticket) != ticket.get("binding"):
            raise RadioError("profile identities changed")
        return old, new

    def current(self, ticket: dict) -> str | None:
        state = _fields(self._cmd("status"))
        network = _label(self.iface, state.get("ssid"))
        band = _band(state.get("freq", ""))
        if (state.get("wpa_state") == "COMPLETED" and isinstance(ticket, dict) and network == ticket.get("network")
                and isinstance(ticket.get("profiles"), dict) and ticket["profiles"].get(band) == _label(network, state.get("id"))):
            return band
        return None

    def at_ap(self, label: str | None) -> bool:
        """A successful roam can invalidate the most recent heartbeat in seconds."""
        state = _fields(self._cmd("status"))
        addr = state.get("bssid", "")
        return bool(label and state.get("wpa_state") == "COMPLETED"
                    and re.fullmatch(r"(?:[a-fA-F0-9]{2}:){5}[a-fA-F0-9]{2}", addr)
                    and _ap_label(addr) == label)

    def apply(self, ticket: dict) -> None:
        """Caller must already have armed rollback, including for partial failures."""
        old, new = self._check(ticket)
        ready = ticket.get("ready")
        if ([old.priority, new.priority] != ticket["priorities"] or self.current(ticket) != ticket["source"]
                or type(ready) not in (int, float) or not 0 <= time.monotonic() - ready <= 10):
            raise RadioError("stale trial")
        # Promote first. Either direction can be interrupted only at high/high.
        self._ok("set_network", new.id, "priority", str(old.priority))
        self._ok("set_network", old.id, "priority", str(new.priority))
        self._request_scan(new, associate=True)

    def validate(self, ticket: dict, *, restored=False) -> bool:
        try:
            old, new = self._check(ticket, restoring=restored)
        except RadioError:
            return False
        expected = [old.priority, new.priority] if restored else [new.priority, old.priority]
        return expected == ticket["priorities"]

    def rejoin(self, ticket: dict) -> None:
        """Request the preferred band only from the matching, enabled fallback."""
        preferred, fallback = self._check(ticket)
        if [preferred.priority, fallback.priority] != ticket["priorities"]:
            raise RadioError("preference changed")
        other = "5" if ticket["source"] == "2.4" else "2.4"
        if self.current(ticket) != other:
            raise RadioError("not on fallback")
        self._scan(ticket["network"], preferred)
        if not self.validate(ticket, restored=True) or self.current(ticket) != other:
            raise RadioError("association changed during scan")
        self._request_scan(preferred, associate=True)

    def restore(self, ticket: dict) -> None:
        """Undo only our own transitions, including an interrupted two-step swap."""
        old, new = self._check(ticket, restoring=True)
        high, low = ticket["priorities"]
        if (old.priority, new.priority) not in ((high, low), (high, high), (low, high)):
            raise RadioError("priorities changed independently")
        if old.priority != high:
            self._ok("set_network", old.id, "priority", str(high))
        if new.priority != low:
            self._ok("set_network", new.id, "priority", str(low))
        old, new = self._check(ticket, restoring=True)
        if (old.priority, new.priority) != (high, low):
            raise RadioError("restored priorities unconfirmed")
        # An operator may have moved to another network. Do not disturb it.
        state = _fields(self._cmd("status"))
        # The controller handles a connected fallback with a fresh directed
        # scan and verifies the actual association, route and hub together.
        if state.get("wpa_state") != "COMPLETED":
            self._ok("reassociate")
