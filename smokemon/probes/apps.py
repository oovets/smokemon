"""Optional application checks. Workers read only, the scheduler owns SQLite and detection."""

from __future__ import annotations

import json
import math
import os
import queue
import re
import stat
import subprocess
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from .. import config, core, detect, events, incidents, signals

_MAX_CHECKS = 16
_TIMEOUT = 3.0
_TARGET = {"age": "path", "value": "path", "http": "url", "process": "comm", "service": "unit"}


@dataclass(frozen=True)
class Check:
    name: str
    kind: str
    target: str
    trip: float
    clear: float
    direction: str
    for_s: float
    clear_for_s: float
    severity: str
    max_age_s: float | None = None

    @property
    def signal(self) -> str:
        return f"app.{self.name}"


def _number(value) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("expected finite number")
    return float(value)


def _parse(item: dict) -> Check:
    if not isinstance(item, dict):
        raise ValueError("expected object")
    name, kind = item.get("name"), item.get("type")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", name):
        raise ValueError("invalid name")
    if not isinstance(kind, str) or kind not in _TARGET:
        raise ValueError("invalid type")
    field = _TARGET[kind]
    allowed = {"name", "type", field, "for_s", "clear_for_s", "severity"}
    target = item.get(field)
    if not isinstance(target, str) or not target or len(target) > 1024 or not target.isprintable():
        raise ValueError(f"invalid {field}")
    if field == "path" and not os.path.isabs(target):
        raise ValueError("expected absolute local path")
    if kind == "service" and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_@.:-]*\.service", target):
        raise ValueError("expected a single .service unit")
    if kind == "process" and (len(target.encode()) > 15 or "/" in target):
        raise ValueError("expected Linux comm (up to 15 bytes)")
    if kind == "http":
        url = urlsplit(target)
        if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                or url.fragment or url.port == 0 or not target.isascii() or " " in target):
            raise ValueError("invalid HTTP health URL")

    # Failed HTTP, process and service checks measure 1, healthy checks 0.
    trip, clear, direction, max_age = 0.5, 0.0, "+", None
    if kind in ("age", "value"):
        allowed.update(("trip", "clear"))
        trip = _number(item.get("trip"))
        clear = _number(item.get("clear", trip))
        if kind == "age" and (trip <= 0 or clear < 0):
            raise ValueError("invalid age")
        if kind == "value":
            allowed.update(("direction", "max_age_s"))
            direction = item.get("direction", "+")
            if "max_age_s" in item:
                max_age = _number(item["max_age_s"])
                if max_age <= 0:
                    raise ValueError("invalid max_age_s")
        if direction not in ("+", "-") or (clear > trip if direction == "+" else clear < trip):
            raise ValueError("invalid direction or clear threshold")
    if set(item) - allowed:
        raise ValueError("unexpected option")
    hold = _number(item.get("for_s", 30))
    recovery = _number(item.get("clear_for_s", 60))
    severity = item.get("severity", "error")
    if min(hold, recovery) < 0 or severity not in ("warn", "error", "crit"):
        raise ValueError("invalid duration or severity")
    return Check(name, kind, target, trip, clear, direction, hold, recovery, severity, max_age)


def load(path: str) -> list[Check]:
    # This file is read synchronously on startup. A FIFO would stop all collection.
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise ValueError("expected a regular application checks file")
        raw = f.read(65537)
    if len(raw) > 65536:
        raise ValueError("application checks file exceeds 64 KiB")
    entries = json.loads(raw)
    if not isinstance(entries, list) or not 1 <= len(entries) <= _MAX_CHECKS:
        raise ValueError(f"expected a list of 1 to {_MAX_CHECKS} checks")
    checks = []
    for i, item in enumerate(entries, 1):
        try:
            checks.append(_parse(item))
        except (ValueError, OverflowError) as e:
            # URLs and path names belong on the node, even when malformed.
            raise ValueError(f"invalid application check #{i}") from e
    if len({c.name for c in checks}) != len(checks):
        raise ValueError("application check names must be unique")
    return checks


def _http_failed(target: str) -> float:
    import http.client

    url = urlsplit(target)
    cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    conn = cls(url.hostname, port=url.port, timeout=_TIMEOUT)
    try:
        # No redirects or body reads. A connection failure is an observed endpoint failure.
        conn.request("GET", (url.path or "/") + (("?" + url.query) if url.query else ""))
        with conn.getresponse() as response:
            return float(not 200 <= response.status < 300)
    except (OSError, http.client.HTTPException):
        return 1.0
    finally:
        conn.close()


def _process_missing(comm: str, proc: str = "/proc") -> float:
    with os.scandir(proc) as entries:
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                with open(entry.path + "/comm", "rb") as f:
                    if f.read(17).rstrip(b"\n") != comm.encode():
                        continue
                with open(entry.path + "/stat", "rb") as f:
                    # The comm field can itself contain a closing parenthesis.
                    state = f.read(512).rpartition(b") ")[2][:1]
                    if state and state not in (b"Z", b"X"):
                        return 0.0
            except (FileNotFoundError, ProcessLookupError):
                continue  # process exited between listing and reading
    return 1.0


def measure(check: Check) -> float:
    if check.kind == "http":
        return _http_failed(check.target)
    if check.kind == "service":
        rc = subprocess.run(["systemctl", "is-active", "--quiet", check.target],
                            timeout=_TIMEOUT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
        if rc not in (0, 3):
            raise ValueError("service state unavailable")
        return float(rc != 0)
    if check.kind == "process":
        return _process_missing(check.target)
    # O_NONBLOCK also handles a file replaced by a FIFO between checks.
    fd = os.open(check.target, os.O_RDONLY | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        age = time.time() - info.st_mtime
        if not stat.S_ISREG(info.st_mode) or age < -1:
            raise ValueError("invalid file or clock")
        if check.kind == "age":
            return max(0.0, age)
        if check.max_age_s is not None and age > check.max_age_s:
            raise ValueError("outdated metric")
        data = os.read(fd, 129)
        if len(data) > 128:
            raise ValueError("oversized metric")
        return _number(float(data))
    finally:
        os.close(fd)


class Monitor:
    """At most one worker per configured check. A hung reader cannot build a queue."""

    def __init__(self, checks: list[Check]):
        self.checks = checks
        self.results = queue.SimpleQueue()
        self.pending: dict[str, float] = {}
        self.due: dict[str, float] = {}
        for c in checks:
            detect.register_app_rule(c.name, trip=c.trip, clear=c.clear, direction=c.direction,
                                     for_s=c.for_s, clear_for_s=c.clear_for_s, severity=c.severity)

    def _read(self, check: Check) -> None:
        try:
            value, error = measure(check), None
        except Exception as exc:  # noqa: BLE001 - prevent a worker dying without a result
            value, error = None, type(exc).__name__
        self.results.put((check, value, error, time.time(), time.monotonic()))

    @staticmethod
    def _coverage(conn, check: Check, error: str | None) -> None:
        signals.report_probe(check.signal, error)
        events.edge(conn, bool(error), "check:" + check.signal, source="apps", severity="warn",
                    event="check-unavailable", detail=f"{check.signal}: {error}", clear_detail=check.signal)

    def collect(self, conn) -> None:
        now = time.monotonic()
        while True:
            try:
                check, value, error, wall, mono = self.results.get_nowait()
            except queue.Empty:
                break
            started = self.pending.pop(check.name)
            if mono - started > 2 * _TIMEOUT or now - mono > config.APP_INTERVAL:
                error = "late result"
            self._coverage(conn, check, error)
            incidents.apply(conn, detect.evaluate(check.signal, check.kind, None if error else value, wall, mono))
        for check in self.checks:
            if check.name in self.pending:
                if now - self.pending[check.name] > 2 * _TIMEOUT:
                    self._coverage(conn, check, "timeout")
                    incidents.apply(conn, detect.evaluate(check.signal, check.kind, None, time.time(), now))
                continue
            if now >= self.due.get(check.name, 0):
                threading.Thread(target=self._read, args=(check,), daemon=True, name=check.signal).start()
                self.pending[check.name] = now
                self.due[check.name] = now + config.APP_INTERVAL


def configure(conn) -> Monitor | None:
    if not config.APP_CHECKS_FILE:
        return None
    try:
        return Monitor(load(config.APP_CHECKS_FILE))
    except (OSError, ValueError, RecursionError) as exc:
        # Fail visibly but keep all non-application probes online.
        error = f"Cannot load SMOKEMON_APP_CHECKS_FILE ({type(exc).__name__}), run smoke doctor"
        core.log(error)
        signals.report_probe("apps-config", error)
        events.trip(conn, "apps-config", source="apps", severity="error", event="config-error", detail=error)
        return None
