"""Optional local Wi-Fi controller. The collector never gains radio control.

The timer starts one short-lived reader. Only a trial keeps it alive. Every
mutation is preceded by a durable undo ticket, also usable by ExecStopPost.
"""

from __future__ import annotations

import argparse
import fcntl
import http.client
import ipaddress
import json
import os
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from . import band_policy as policy
from . import band_status, config, ping_path
from .band_wpa import Radio, RadioError

STATE = Path("/var/lib/smokemon-band")
COOLDOWN = 6 * 3600
RETRY = 3600
VERIFY_SECONDS = 45
CHECK_SECONDS = 30


def _write(path: Path, data: dict, *, durable=True):
    """Replace a whole document. Never leave a half-written recovery record."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(json.dumps(data, allow_nan=False, separators=(",", ":")).encode())
            tmp.flush()
            if durable:
                os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    if durable:
        fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _publish(report: dict):
    # This file lives in tmpfs. Never ship the ticket or read it from the hub.
    try:
        _write(band_status.STATUS, band_status.sanitize(report), durable=False)
    except OSError:
        # A dashboard failure must never prevent restoration of the radio.
        print("adaptive Wi-Fi: status unavailable", file=sys.stderr)


def _finish(result, reason, details, *, cooldown=COOLDOWN):
    now = time.time()
    report = dict(details, state=result, reason=reason, ts=now, until=now + cooldown)
    _write(STATE / "last.json", report)
    (STATE / "pending.json").unlink(missing_ok=True)
    _publish(report)
    print(f"adaptive Wi-Fi: {result} ({reason})", flush=True)


def _rows(n: int):
    uri = Path(config.DB_PATH).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        return db.execute("""
            SELECT ts,interval_s,agent_uptime_s,ping_iface,ping_gateway,ping_timeout_ms,
                   ping_loss_pct,ping_gateway_loss_pct,ping_gateway_late_pct,ping_rtt_ms,
                   ping_gateway_icmp,wifi_json,probe_faults,signal_drops_interval
              FROM heartbeats WHERE node=? ORDER BY id DESC LIMIT ?
        """, (config.NODE, n)).fetchall()[::-1]


def _hub_up() -> bool:
    # Plain GET to the configured endpoint only. Never forward the node key,
    # use a proxy or follow redirects. Enrolled nodes use literal hub addresses.
    if not config.HUBS:
        return False
    try:
        url = urlsplit(config.HUBS[0][0])
        if url.scheme not in ("http", "https") or not url.hostname:
            return False
        host = str(ipaddress.ip_address(url.hostname))
        connection = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        with closing(connection(host, url.port, timeout=3)) as conn:
            conn.request("GET", "/health")
            response = conn.getresponse()
            body = json.loads(response.read(1024))
            return response.status == 200 and isinstance(body, dict) and body.get("ok") is True
    except (ValueError, OSError, http.client.HTTPException, RecursionError):
        return False


def _online(iface: str, gateway: str) -> bool:
    # Check the real public route again. The heartbeat may be minutes old.
    path = ping_path.resolve()
    return (path.iface == iface and path.gateway == gateway and not path.missing_gateway
            and gateway in path.targets and _hub_up())


def _confirmed(radio, ticket, target, link):
    deadline = time.monotonic() + VERIFY_SECONDS
    while time.monotonic() < deadline:
        time.sleep(3)
        if radio.current(ticket) == target and _online(link.iface, link.gateway):
            return radio.validate(ticket)
    return False


def _measure(radio, ticket, link, before, previous, report):
    """Wait for complete, comparable heartbeats, excluding the switch interval."""
    interval = config.HEARTBEAT_INTERVAL
    n = policy.window_size(interval)
    start, mono = time.time(), time.monotonic()
    target = report["target"]
    deadline = mono + (n + 1) * interval + CHECK_SECONDS + 5
    report["until"] = start + deadline - mono
    missed = 0
    while time.monotonic() < deadline:
        _publish(report)
        time.sleep(CHECK_SECONDS)
        now = time.time()
        if abs(now - start - (time.monotonic() - mono)) > 5:
            return "interrupted"
        if radio.current(ticket) != target or not _online(link.iface, link.gateway):
            missed += 1
            if missed >= 2:
                return "connectivity"
            continue
        missed = 0
        rows = _rows(n)
        if not rows or not 0 <= now - rows[-1]["ts"] <= interval + CHECK_SECONDS:
            return "timeout"
        # Include the partial heartbeat in the continuity check, never in the score.
        if (previous["agent_uptime_s"] is None or rows[-1]["agent_uptime_s"] is None
                or abs((rows[-1]["agent_uptime_s"] - previous["agent_uptime_s"])
                       - (rows[-1]["ts"] - previous["ts"])) > 5):
            return "interrupted"
        samples = []
        for row in rows:
            if row["ts"] - interval < start:
                continue
            item = policy.sample(row, interval, config.WIFI_INTERVAL)
            if (not item or item.link.band != target or item.link.iface != link.iface
                    or item.link.gateway != link.gateway or item.link.filtered != link.filtered
                    or item.link.timeout != link.timeout):
                return "insufficient"
            samples.append(item)
        if not samples:
            continue
        if not policy.consecutive(samples, interval):
            return "interrupted"
        after = policy.aggregate(samples)
        report["after"] = after.public()
        # Abandon a large regression on the first complete adverse interval.
        if (after.loss > before.loss + 2 or after.failures > before.failures + 2
                or after.rtt > before.rtt + max(30, before.rtt / 2)):
            return "worse"
        if len(samples) == n:
            if not radio.validate(ticket) or not radio.at_ap(samples[-1].link.ap):
                return "radio"
            return policy.verdict(before, after)
    return "timeout"


def _rescue_fallback(radio, pending, fallback):
    """The preferred radio connected but lost the hub. Try the last working link once."""
    ticket = pending["ticket"]
    try:
        if (radio.current(ticket) != ticket["source"] or not radio.validate(ticket, restored=True)
                or ping_path.resolve().iface not in (None, pending["iface"])):
            return
        fresh = radio.prepare(ticket["source"])
        if fresh["binding"] != ticket["binding"] or _online(pending["iface"], pending["gateway"]):
            return
    except RadioError:
        return
    # Borrow the normal trial swap for association only. A crash here must
    # undo it and must not initiate another move to the unreachable band.
    _write(STATE / "pending.json", dict(pending, ticket=fresh, rescuing=True))
    try:
        radio.apply(fresh)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            time.sleep(2)
            if radio.current(ticket) == fallback and _online(pending["iface"], pending["gateway"]):
                break
    except RadioError:
        pass
    finally:
        radio.restore(ticket)


def _recover(pending, reason, report):
    radio = Radio(pending["iface"])
    ticket = pending["ticket"]
    returning = pending.get("returning", False)
    rescuing = pending.get("rescuing", False)
    if returning:
        # Already on fallback before this run. Only a rescue can change priorities.
        reason = "preferred"
    _publish(dict(report, state="returning" if returning else "recovering", reason=reason, ts=time.time()))
    if not returning or rescuing:
        # A failed restore leaves the ticket for ExecStopPost and the next tick.
        radio.restore(ticket)
    preferred = ticket["source"]
    fallback = "5" if preferred == "2.4" else "2.4"

    def verified(current):
        return (current in (preferred, fallback) and _online(pending["iface"], pending["gateway"])
                and radio.validate(ticket, restored=True) and radio.current(ticket) == current)

    requested = False
    deadline = time.monotonic() + VERIFY_SECONDS
    while time.monotonic() < deadline:
        try:
            current = radio.current(ticket)
            if current == fallback and rescuing:
                break
            if current == fallback and not requested:
                # One directed refresh only. ACK alone says nothing about
                # which profile the supplicant actually ended up using.
                if returning and not _online(pending["iface"], pending["gateway"]):
                    break
                requested = True
                radio.rejoin(ticket)
            elif current == preferred and verified(current):
                _finish("returned" if returning else "restored", reason, report)
                return
        except RadioError:
            pass
        time.sleep(3)
    if returning and requested:
        _rescue_fallback(radio, pending, fallback)
    try:
        current = radio.current(ticket)
        if verified(current):
            if current == preferred:
                _finish("returned" if returning else "restored", reason, report)
                return
            # Keep the original verdict. Only this exact pair may retry a
            # failed recovery without another sustained degradation.
            _finish("fallback", reason, dict(report, retry_binding=ticket["binding"]), cooldown=RETRY)
            return
    except RadioError:
        pass
    _finish("blocked", "connectivity", report, cooldown=RETRY)


def _trial(link, quality, previous, *, retry_binding=None):
    target = "5" if link.band == "2.4" else "2.4"
    report = dict(source=link.band, target=target, before=quality.public())
    if not _online(link.iface, link.gateway):
        _finish("blocked", "connectivity", report, cooldown=RETRY)
        return
    try:
        radio = Radio(link.iface)
        if not radio.at_ap(link.ap):
            raise RadioError("access point changed")
        ticket = radio.prepare(link.band)
        returning = ticket["source"] == target
        if retry_binding and (not returning or ticket["binding"] != retry_binding):
            raise RadioError("fallback changed")
        if not radio.at_ap(link.ap):
            raise RadioError("access point changed")
    except RadioError:
        _finish("blocked", "radio", report, cooldown=RETRY)
        return
    if not _online(link.iface, link.gateway):
        _finish("blocked", "connectivity", report, cooldown=RETRY)
        return

    pending = dict(ticket=ticket, iface=link.iface, gateway=link.gateway, report=report, returning=returning)
    _write(STATE / "pending.json", pending)
    if returning:
        print(f"adaptive Wi-Fi: returning from {link.band} GHz to preferred {target} GHz", flush=True)
        _recover(pending, "preferred", report)
        return
    print(f"adaptive Wi-Fi: testing {target} GHz from {link.band} GHz", flush=True)
    reason = "interrupted"
    try:
        _publish(dict(report, state="trial", reason="degraded", ts=time.time()))
        radio.apply(ticket)
        if _confirmed(radio, ticket, target, link):
            trial = dict(report, state="trial", reason="degraded", ts=time.time())
            reason = _measure(radio, ticket, link, quality, previous, trial)
            if "after" in trial:
                report["after"] = trial["after"]
        else:
            reason = "connectivity"
    except RadioError:
        reason = "radio"
    finally:
        if reason == "improved":
            _finish("kept", reason, report)
        else:
            _recover(pending, reason, report)


def run(action):
    retry_binding = retry_band = None
    if action != "plan":
        pending = STATE / "pending.json"
        if pending.exists():
            data = json.loads(pending.read_bytes())
            _recover(data, "interrupted", data["report"])
            return
        if action == "recover":
            return
        last = STATE / "last.json"
        if last.exists():
            report = json.loads(last.read_bytes())
            if time.time() < report["until"]:
                _publish(report)
                return
            if report["state"] == "fallback" and time.time() < report["until"] + RETRY:
                retry_binding = report.get("retry_binding")
                retry_band = report["source"] if report["reason"] == "preferred" else report["target"]

    interval = config.HEARTBEAT_INTERVAL
    n = policy.baseline_size(interval)
    rows = _rows(n) if config.WIFI_ENABLED and n else []
    reason, quality, link = policy.evidence(rows, time.time(), interval, config.WIFI_INTERVAL)
    if not config.WIFI_ENABLED:
        reason = "disabled"
    if action == "plan":
        print(json.dumps({"reason": reason, "band": link.band if link else None,
                          "measurements": quality.public() if quality else None,
                          "would_test": ("5" if link.band == "2.4" else "2.4") if reason == "degraded" else None}))
    elif reason == "degraded":
        _trial(link, quality, rows[-1])
    elif reason == "healthy" and retry_binding and link.band == retry_band:
        _trial(link, quality, rows[-1], retry_binding=retry_binding)
    else:
        report = dict(state="watching", reason=reason, ts=time.time())
        if quality:
            report.update(source=link.band, before=quality.public())
            if retry_binding and link.band != retry_band:
                last.unlink(missing_ok=True)
        _publish(report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "tick", "recover"), nargs="?", default="plan",
                        help="plan reads measurements only. The systemd service owns tick and recover.")
    action = parser.parse_args().action
    try:
        if action == "plan":
            run(action)
        else:
            with (STATE / "lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                run(action)
    except (OSError, sqlite3.Error, RadioError, ValueError, TypeError, KeyError) as error:
        print(f"adaptive Wi-Fi: {action} failed ({type(error).__name__})", file=sys.stderr)
        return 1
    return 0
