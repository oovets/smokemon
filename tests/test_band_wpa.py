"""Replay the control protocol. Never contact an actual supplicant."""

import json
import subprocess
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from smokemon import band_wpa
from smokemon.band_wpa import Radio, RadioError

SSID = "Test Shop = A"


class Supplicant:
    def __init__(self):
        self.active = "7"
        self.networks = {"7": SSID, "9": SSID, "1": "Unaffected"}
        self.config = {
            "7": dict(priority="3", freq_list="2412 2437", key_mgmt="WPA-PSK", disabled="0", scan_ssid="0"),
            "9": dict(priority="2", freq_list="5180 5300", key_mgmt="WPA-PSK", disabled="0", scan_ssid="0"),
        }
        self.flags = {}
        self.idx, self.level, self.age = 16, -75, 0
        self.candidate, self.freq = SSID, "5300"
        self.calls = []
        self.scanning = False
        self.fail = None

    def __call__(self, cmd, **kwargs):
        assert cmd[:5] == ["wpa_cli", "-s", "/run/smokemon-band", "-i", "wlan0"]
        assert not kwargs.get("shell") and 0 < kwargs["timeout"] <= 2
        args = tuple(cmd[5:])
        self.calls.append(args)
        out = "FAIL" if args == self.fail else self.reply(*args)
        return subprocess.CompletedProcess(cmd, 0, stdout=out)

    def reply(self, verb, *args):
        if verb == "status":
            if self.active is None:
                return "wpa_state=DISCONNECTED\n"
            freq = 2412 if self.active == "7" else 5300
            return f"wpa_state=COMPLETED\nfreq={freq}\nid={self.active}\nssid={self.networks[self.active]}\n"
        if verb == "list_networks":
            out = "network id / ssid / bssid / flags\n"
            for idx, ssid in self.networks.items():
                flags = self.flags.get(idx, "[CURRENT]" if idx == self.active else "")
                out += f"{idx}\t{ssid}\tany\t{flags}\n"
            return out
        if verb == "get_network":
            idx, field = args
            return self.config[idx][field]
        if verb == "bss":
            assert args == ("RANGE=ALL", "MASK=421284")
            idx = self.idx if self.scanning else 15
            return ("freq=2412\nlevel=-60\nage=0\nssid=Other\nupdate_idx=15\n====\n"
                    f"freq={self.freq}\nlevel={self.level}\nage={self.age}\nssid={self.candidate}\nupdate_idx={idx}\n####\n")
        if verb == "scan":
            self.scanning = True
        elif verb == "set_network":
            idx, field, value = args
            assert field == "priority"
            self.config[idx][field] = value
        elif verb == "reassociate":
            self.active = max(self.config, key=lambda i: int(self.config[i]["priority"]))
        else:
            pytest.fail(f"unexpected command: {verb}")
        return "OK\n"

    @property
    def mutations(self):
        return [args for args in self.calls if args[0] in ("set_network", "reassociate")]


@pytest.fixture
def radio(monkeypatch):
    fake = Supplicant()
    monkeypatch.setattr(band_wpa, "os", SimpleNamespace(path=SimpleNamespace(isdir=lambda p: True)))
    monkeypatch.setattr(band_wpa, "time", SimpleNamespace(monotonic=lambda: 500.0, sleep=lambda _: None))
    monkeypatch.setattr(subprocess, "run", fake)
    return Radio("wlan0"), fake


@pytest.mark.parametrize("source", ["2.4", "5"])
def test_trial_and_restore_in_either_direction(radio, source):
    adapter, fake = radio
    if source == "5":
        fake.config["7"]["priority"], fake.config["9"]["priority"] = "2", "3"
        fake.active, fake.freq = "9", "2412"
    initial = fake.active
    target = "9" if initial == "7" else "7"
    ticket = json.loads(json.dumps(adapter.prepare(source), sort_keys=True))
    assert not fake.mutations and adapter.current(ticket) == source
    assert ("scan", "TYPE=ONLY", "only_new=1", "freq=" + fake.config[target]["freq_list"].replace(" ", ","),
            "scan_id=" + target) in fake.calls
    assert not adapter.validate(ticket)
    adapter.apply(ticket)
    assert adapter.validate(ticket) and adapter.current(ticket) == ("5" if source == "2.4" else "2.4")
    assert fake.mutations == [("set_network", target, "priority", "3"),
                              ("set_network", initial, "priority", "2"), ("reassociate",)]
    adapter.restore(ticket)
    assert adapter.validate(ticket, restored=True) and fake.active == target
    fake.scanning, fake.freq = False, fake.config[initial]["freq_list"].split()[0]
    adapter.rejoin(ticket)
    assert fake.scanning
    assert adapter.current(ticket) == source and not adapter.validate(ticket)
    adapter.restore(ticket)
    assert len(fake.mutations) == 6 and fake.config[initial]["priority"] == "3"
    assert SSID not in repr((ticket, fake.calls))


@pytest.mark.parametrize(("fallback", "preferred"), [("5", "2.4"), ("2.4", "5")])
def test_rejoin_preferred_from_fallback_without_priority_swap(radio, fallback, preferred):
    adapter, fake = radio
    if fallback == "5":
        fake.active, fake.freq = "9", "2412"
    else:
        fake.config["7"]["priority"], fake.config["9"]["priority"] = "2", "3"
    ticket = adapter.prepare(fallback)
    assert not fake.scanning and ticket["source"] == preferred
    assert adapter.current(ticket) == fallback and adapter.validate(ticket, restored=True)
    with pytest.raises(RadioError):
        adapter.apply(ticket)
    adapter.rejoin(ticket)
    assert fake.scanning and adapter.current(ticket) == preferred
    with pytest.raises(RadioError):
        adapter.rejoin(ticket)
    assert fake.mutations == [("reassociate",)]


@pytest.mark.parametrize("changed", ["priority", "profile", "active"])
def test_rejoin_rechecks_profiles_and_association_after_scan(radio, monkeypatch, changed):
    adapter, fake = radio
    fake.active, fake.freq = "9", "2412"
    ticket = adapter.prepare("5")
    scan = adapter._scan

    def race(*args):
        scan(*args)
        if changed == "priority":
            fake.config["7"]["priority"] = "1"
        elif changed == "profile":
            fake.config["7"]["freq_list"] = "2437"
        else:
            fake.active = "1"

    monkeypatch.setattr(adapter, "_scan", race)
    with pytest.raises(RadioError):
        adapter.rejoin(ticket)
    assert fake.scanning and not fake.mutations


def test_rejoin_requires_fresh_preferred_candidate(radio):
    adapter, fake = radio
    fake.active, fake.freq, fake.idx = "9", "2412", 15
    ticket = adapter.prepare("5")
    with pytest.raises(RadioError, match="no fresh candidate"):
        adapter.rejoin(ticket)
    assert adapter.current(ticket) == "5" and not fake.mutations


@pytest.fixture
def hidden(radio, monkeypatch):
    adapter, fake = radio
    fake.active, fake.freq = "9", "2412"
    fake.config["7"].update(scan_ssid="1", ssid=f'"{SSID}"')
    sock = Mock()
    sock.recv.return_value = b"OK\n"
    sock.send.side_effect = lambda _: setattr(fake, "scanning", True)
    folder = Mock(return_value=nullcontext("/run/smokemon-band/private"))
    socket = Mock(return_value=nullcontext(sock))
    monkeypatch.setattr(band_wpa.tempfile, "TemporaryDirectory", folder)
    monkeypatch.setattr(band_wpa.socket, "socket", socket)
    return adapter, fake, sock, folder, socket


@pytest.mark.parametrize("name", [f'"{SSID}"', SSID.encode().hex()])
def test_hidden_scan_is_directed_and_private(hidden, name):
    adapter, fake, sock, folder, socket = hidden
    fake.config["7"]["ssid"] = name
    ticket = adapter.prepare("5")
    adapter.rejoin(ticket)
    assert folder.call_args_list == [call(dir="/run/smokemon-band")] * 2
    assert socket.call_args_list == [call(band_wpa.socket.AF_UNIX, band_wpa.socket.SOCK_DGRAM)] * 2
    assert sock.bind.call_args_list == [call("/run/smokemon-band/private/scan")] * 2
    assert sock.settimeout.call_args_list == [call(2)] * 2
    assert sock.connect.call_args_list == [call("/run/wpa_supplicant/wlan0")] * 2
    encoded = SSID.encode().hex()
    assert sock.send.call_args_list == [
        call(f"SCAN TYPE=ONLY only_new=1 freq=2412,2437 ssid {encoded}".encode()),
        call(f"SCAN only_new=1 freq=2412,2437 ssid {encoded}".encode()),
    ]
    assert not any(args[0] == "scan" for args in fake.calls)
    assert all(value not in repr((ticket, fake.calls)) for value in (SSID, encoded))
    assert not fake.mutations


@pytest.mark.parametrize("failure", ["timeout", "reject", "malformed"])
def test_hidden_scan_failure_preserves_working_fallback(hidden, failure):
    adapter, fake, sock, _, _ = hidden
    if failure == "timeout":
        sock.recv.side_effect = TimeoutError(SSID)
    elif failure == "reject":
        sock.recv.return_value = b"FAIL-BUSY\n"
    else:
        fake.config["7"]["ssid"] = "ab" * 33
    ticket = adapter.prepare("5")
    with pytest.raises(RadioError) as err:
        adapter.rejoin(ticket)
    if failure == "malformed":
        sock.send.assert_not_called()
    assert not fake.mutations and fake.active == "9"
    assert SSID not in str(err.value)


@pytest.mark.parametrize(("field", "value"), [
    ("level", -76), ("level", 0), ("idx", 15), ("age", 90), ("freq", "5220"),
    ("candidate", "Test Shop = AA"), ("candidate", "anonymous"),
])
def test_reject_stale_weak_wrong_candidate(radio, field, value):
    adapter, fake = radio
    setattr(fake, field, value)
    with pytest.raises(RadioError, match="no fresh candidate"):
        adapter.prepare("2.4")
    assert not fake.mutations


@pytest.mark.parametrize(("field", "value"), [
    ("freq_list", "2412 5220"), ("freq_list", "5955"), ("freq_list", "0"),
    ("freq_list", "2412"), ("freq_list", ""), ("priority", "3"), ("priority", "bad"),
    ("key_mgmt", "NONE"), ("disabled", "1"),
])
def test_skip_unsupported_pair_before_scanning(radio, field, value):
    adapter, fake = radio
    fake.config["9"][field] = value
    with pytest.raises(RadioError):
        adapter.prepare("2.4")
    assert not fake.mutations and not fake.scanning


def test_skip_ambiguous_pair(radio):
    adapter, fake = radio
    fake.networks["1"] = SSID
    with pytest.raises(RadioError):
        adapter.prepare("2.4")
    assert not fake.mutations and not fake.scanning


def test_recheck_before_apply(radio):
    adapter, fake = radio
    ticket = adapter.prepare("2.4")
    fake.active = "1"
    with pytest.raises(RadioError):
        adapter.apply(ticket)
    fake.active = "7"
    fake.config["9"]["freq_list"] = "5300"
    with pytest.raises(RadioError):
        adapter.apply(ticket)
    assert not fake.mutations


def test_match_local_ap_label_without_sharing_address(radio, monkeypatch):
    adapter, _ = radio
    addr = "02:00:00:00:00:01"
    monkeypatch.setattr(adapter, "_cmd", lambda cmd: f"wpa_state=COMPLETED\nbssid={addr}\n")
    assert adapter.at_ap(band_wpa._ap_label(addr))
    assert not adapter.at_ap(None)
    assert not adapter.at_ap(band_wpa._ap_label("02:00:00:00:00:02"))


def test_restore_partial_swap(radio):
    adapter, fake = radio
    ticket = adapter.prepare("2.4")
    fake.fail = ("set_network", "7", "priority", "2")
    with pytest.raises(RadioError):
        adapter.apply(ticket)
    assert fake.config["7"]["priority"] == fake.config["9"]["priority"] == "3"
    adapter.restore(ticket)
    assert fake.config["9"]["priority"] == "2" and fake.active == "7"
    assert ("reassociate",) not in fake.calls


def test_restore_without_connection_and_despite_temporary_backoff(radio):
    adapter, fake = radio
    ticket = adapter.prepare("2.4")
    adapter.apply(ticket)
    fake.active = None
    fake.flags["9"] = "[TEMP-DISABLED]"
    assert adapter.current(ticket) is None
    adapter.restore(ticket)
    assert fake.active == "7" and fake.config["9"]["priority"] == "2"


def test_restore_without_interrupting_another_network(radio):
    adapter, fake = radio
    ticket = adapter.prepare("2.4")
    adapter.apply(ticket)
    fake.active = "1"
    adapter.restore(ticket)
    assert fake.active == "1" and fake.config["9"]["priority"] == "2"


@pytest.mark.parametrize("changed", ["id", "priority", "ssid", "ticket"])
def test_rollback_rejects_profile_replacement_or_manual_changes(radio, changed):
    adapter, fake = radio
    ticket = adapter.prepare("2.4")
    adapter.apply(ticket)
    if changed == "id":
        fake.networks["42"] = fake.networks.pop("7")
        fake.config["42"] = fake.config.pop("7")
    elif changed == "priority":
        fake.config["7"]["priority"] = "8"
    elif changed == "ssid":
        fake.networks["7"] = fake.networks["9"] = "Renamed"
    else:
        ticket["priorities"][0] += 5
    assert not adapter.validate(ticket)
    with pytest.raises(RadioError):
        adapter.restore(ticket)
    assert len(fake.mutations) == 3


def test_fail_closed_and_never_report_output(radio, monkeypatch):
    adapter, _ = radio
    for bad in ("-iwlan", "../wlan", "id\n", "", None):
        with pytest.raises(RadioError):
            Radio(bad)

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(SSID, 2)

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(RadioError) as err:
        adapter.prepare("2.4")
    assert SSID not in str(err.value)
