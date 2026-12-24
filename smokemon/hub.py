"""Central ingest server (runs on the hub). Receives delta batches from nodes' shipper
via POST /ingest and writes a hub DB (same schema + node + src_id). Idempotent via
UNIQUE(node,generation,src_id) + conflict handling in one transaction. Stdlib http.server."""

import collections
import concurrent.futures
import gzip
import hmac
import json
import math
import sys
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import (
    config,
    core,
    delivery,
    enroll,
    evidence,
    hardwareapi,
    hubapi,
    integrations,
    kpi,
    notify,
    operators,
    routing,
    schema,
    sites,
    storage,
    triage,
    updates,
    wifiapi,
)

_conn = None              # writer connection: ingest + housekeeping, guarded by _lock
_lock = threading.Lock()  # serialize writes to the single sqlite connection
_ro_conn = None           # read-only connection: dashboard/API GETs, guarded by _read_lock
_read_lock = threading.Lock()
# Live navigation must not queue behind a day of Wi-Fi history or a long replay.
# Fixed WAL readers for the live overview and Wi-Fi aggregates.
_live_conn = None
_live_lock = threading.Lock()
_wifi_conn = None
_wifi_lock = threading.Lock()
_rank_cache = None
# Bounded number of in-flight HTTP requests so a spike cannot exhaust threads/RSS.
_MAX_CONCURRENT = 100
_request_sem = threading.Semaphore(_MAX_CONCURRENT)
# Short-TTL memoization for the expensive aggregate endpoints. Keyed by path+params; a per-key
# lock makes concurrent identical misses collapse into a single recompute (single-flight) so the
# dashboard's polls/tabs/reloads/users share one result instead of each paying seconds.
# Bounded LRU, because part of every key comes from the query string: `node` is free-form text
# and an unbounded dict would let anyone grow the hub's RSS without limit by walking node names.
_RESP_CACHE_MAX = 256
_resp_cache: collections.OrderedDict[str, tuple[float, object]] = collections.OrderedDict()
_resp_cache_locks: dict[str, threading.Lock] = {}
_resp_meta_lock = threading.Lock()
_hub_cols: dict[str, set[str]] = {}
_settings_epoch = 0  # invalidate alert plans if an operator changes routing during a pass
_test_slots = threading.BoundedSemaphore(4)
_preview_slot = threading.BoundedSemaphore(1)
_last_prune = 0.0  # ingest_log housekeeping throttle (prune at most hourly)
_INGEST_LOG_RETENTION_S = 14 * 86400

# Live ingest-rate gauge: a bounded in-memory ring buffer of (ts, wire_bytes, raw_bytes, rows)
# for each accepted POST /ingest. Deliberately NOT persisted (the durable per-node ship cost is
# already in ingest_log) - this is cheap, ephemeral, and only powers the realtime dashboard gauge.
# maxlen caps memory; snapshots also drop anything older than the rate window so it stays flat.
_INGEST_RATE_WINDOW_S = 900.0  # 15 min horizon backing the live gauge sparkline
_INGEST_BUF_MAX = 8000  # hard cap on retained ingest events (~0.5 MB worst case)
_ingest_events: collections.deque = collections.deque(maxlen=_INGEST_BUF_MAX)
_ingest_buf_lock = threading.Lock()


def _record_ingest(ts: float, wire_bytes: int, raw_bytes: int, rows: int) -> None:
    """Append one accepted ingest to the bounded in-memory ring buffer behind /api/ingest-rate."""
    with _ingest_buf_lock:
        _ingest_events.append((ts, int(wire_bytes), int(raw_bytes), int(rows)))


def _ingest_snapshot(now: float | None = None) -> list[tuple[float, int, int, int]]:
    """Copy of the ring buffer trimmed to the rate window, compacting the deque so retained
    memory tracks the live window even when traffic is sparse."""
    now = time.time() if now is None else now
    cutoff = now - _INGEST_RATE_WINDOW_S
    with _ingest_buf_lock:
        events = [e for e in _ingest_events if e[0] >= cutoff]
        if len(events) != len(_ingest_events):  # drop aged-out events from the live buffer
            _ingest_events.clear()
            _ingest_events.extend(events)
        return events


def _insert_std(conn, table, node, columns, rows, generation="legacy", scoped=False) -> int:
    """Keep replay idempotent on either side of the retention boundary.

    Only an actual duplicate is silently skipped. A malformed row must roll back the POST
    rather than be acknowledged and lost. rowcount excludes any projection trigger writes.
    """
    if scoped and (not isinstance(columns, list) or columns.count("node") > 1):
        raise ValueError("invalid column list")
    body = [c for c in schema.columns(table) if c in columns]
    idx = [columns.index(c) for c in body]
    snapshots = [(i, c) for i, c in enumerate(body, 3) if c in ("diagnostics_json", "hardware_json")]
    id_i = columns.index("id")
    node_i = columns.index("node") if "node" in columns else None
    insert_cols = ["node", "generation", "src_id", *body]
    sql = (f"INSERT INTO {table} ({','.join(insert_cols)}) SELECT {','.join('?' * len(insert_cols))} "
           "WHERE ?3 > COALESCE((SELECT hi FROM ship_retired "
           "WHERE node=?1 AND generation=?2 AND table_name=? AND lo<=?3 ORDER BY lo DESC LIMIT 1), 0) "
           "ON CONFLICT(node,generation,src_id) DO NOTHING")

    def _row_args(r):
        row_node = r[node_i] if node_i is not None and r[node_i] is not None else node
        if scoped and row_node != node:
            raise PermissionError("row belongs to a different node")
        if not isinstance(r[id_i], int) or r[id_i] <= 0 or not row_node:
            raise ValueError("invalid delivery identity")
        args = [row_node, generation, r[id_i], *(r[i] for i in idx), table]
        for i, column in snapshots:
            args[i] = evidence.incoming(column, args[i])
        return args

    return conn.executemany(sql, (_row_args(r) for r in rows)).rowcount


def ingest(payload: dict, wire_bytes: int = 0, raw_bytes: int = 0, *, node_key: str | None = None) -> dict:
    global _last_prune
    node, tables = payload["node"], payload["tables"]
    generation = payload.get("generation", "legacy")
    if not isinstance(generation, str) or not 1 <= len(generation) <= 64:
        raise ValueError("invalid source generation")
    counts: dict[str, int] = {}
    with _lock:
        try:
            _conn.execute("BEGIN IMMEDIATE" if node_key is not None else "BEGIN")
            if node_key is not None:
                # Check inside the same transaction as the write, including revocations.
                principal = enroll.lookup(_conn, node_key)
                if principal is None or principal != node:
                    raise PermissionError("node credential does not match")
            for table in schema.STD_TABLES:
                if table not in tables:
                    continue
                t = tables[table]
                counts[table] = _insert_std(_conn, table, node, t["columns"], t["rows"], generation,
                                            scoped=node_key is not None)
            # record actual wire cost of this push (measured, not estimated) for the cost view
            now = time.time()
            _conn.execute("INSERT INTO ingest_log (ts, node, wire_bytes, raw_bytes, rows) VALUES (?,?,?,?,?)",
                          (now, node, wire_bytes, raw_bytes, sum(counts.values())))
            if now - _last_prune > 3600:
                # Bound work per POST even when starting up with a long maintenance backlog.
                removed = _conn.execute("DELETE FROM ingest_log WHERE rowid IN ("
                                        "SELECT rowid FROM ingest_log WHERE ts < ? ORDER BY ts LIMIT ?)",
                                        (now - _INGEST_LOG_RETENTION_S, config.HUB_PRUNE_BATCH)).rowcount
                if removed < config.HUB_PRUNE_BATCH:
                    _last_prune = now
            _conn.commit()
        except Exception:
            _conn.rollback()
            raise
    # feed the ephemeral live-rate gauge (outside the DB lock; cheap deque append)
    _record_ingest(time.time(), wire_bytes, raw_bytes, sum(counts.values()))
    return counts


def _ingest_secret() -> str | None:
    """The ingest secret to authorize against, or None when no real secret is configured.
    Failing closed here prevents the empty/default-secret auth bypass (hmac.compare_digest('','')
    is True), which matters because the hub binds 0.0.0.0 by default."""
    s = config.HUB_SECRET
    return s if s and s != "changeme" else None


def _ap_group_key(conn, principal, secret):
    """Derive a separate AP pseudonym key for the node's effective site."""
    row = conn.execute("""
        SELECT COALESCE(
            (SELECT site FROM node_sites WHERE node=? ORDER BY revision DESC LIMIT 1),
            (SELECT site FROM heartbeats WHERE node=? ORDER BY ts DESC,id DESC LIMIT 1))
    """, (principal, principal)).fetchone()
    site = row[0] if row else None
    if not isinstance(site, str) or not site.strip() or len(site) > 80:
        return None
    return hmac.digest(secret.encode(), b"smokemon/wifi/ap-group/v1\0" + site.encode(), "sha256").hex()


def _gunzip_bounded(data: bytes, limit: int) -> bytes:
    """Streaming gzip inflate capped at `limit` bytes, so a small compressed body cannot expand
    into a multi-GB decompression bomb that OOMs the hub. Raises ValueError once output exceeds
    the cap."""
    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = bytearray()
    for i in range(0, len(data), 65536):
        out += dec.decompress(data[i:i + 65536], max(1, limit - len(out) + 1))
        if len(out) > limit:
            raise ValueError("decompressed body too large")
    out += dec.flush()
    if len(out) > limit:
        raise ValueError("decompressed body too large")
    return bytes(out)


_MAX_HOURS = 24 * 90  # clamp the window so ?hours=1e9 can't drive an unbounded scan
# The window is snapped to this ladder before it is used OR cached. Two reasons: a float taken
# straight from the query string is an unbounded set of cache keys (?hours=1.0000001 ad
# infinitum), and rounding up never shows the caller less data than it asked for.
_HOUR_BUCKETS = (1.0, 6.0, 24.0, 72.0, 168.0, 720.0, float(_MAX_HOURS))


def _clamp_hours(qs: dict, default: float = 24.0, *, annual=False) -> float:
    """Parse the `hours` query param defensively: non-numeric input falls back to the default
    instead of throwing into the 500 path, and the value is clamped and snapped to _HOUR_BUCKETS."""
    try:
        hours = float(qs.get("hours", [str(default)])[0])
    except (TypeError, ValueError):
        hours = default
    if annual and hours > _MAX_HOURS:
        return 365.0 * 24
    hours = max(0.0, min(hours, _MAX_HOURS))
    return next(b for b in _HOUR_BUCKETS if b >= hours)


def _past_time(qs: dict) -> float | None:
    """The `at` query param as a whole-second unix time in the past, or None for "now".

    Garbage, the future and anything within a minute of now all mean "now". Older than the
    longest history window is clamped to it, so a request cannot ask for a full replay of an
    arbitrarily old database."""
    try:
        at = float(qs.get("at", [""])[0])
    except (TypeError, ValueError):
        return None
    now = time.time()
    if not math.isfinite(at) or at > now - 60:
        return None
    return float(int(max(at, now - _MAX_HOURS * 3600)))


def _clamp_int(qs: dict, name: str, default: int, lo: int, hi: int) -> int:
    """Bounded integer query param. Same contract as _clamp_hours: garbage falls back to the
    default rather than into the 500 path, and the range keeps it out of unbounded-scan territory."""
    try:
        return max(lo, min(int(qs.get(name, [str(default)])[0]), hi))
    except (TypeError, ValueError):
        return default


# A client that reloads, navigates away, or hits its own fetch timeout aborts the in-flight
# request; the next write from our side then raises one of these. It's normal for a polling
# dashboard, not a server fault - swallow it instead of dumping a traceback per cancelled fetch.
_CLIENT_GONE = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)


def _ro_call(fn, *, live=False, wifi=False):
    """Keep all reads for a response on one WAL snapshot during concurrent ingest."""
    conn, lock = _ro_conn, _read_lock
    if live and _live_conn is not None:
        conn, lock = _live_conn, _live_lock
    elif wifi and _wifi_conn is not None:
        conn, lock = _wifi_conn, _wifi_lock
    with lock:
        conn.execute("BEGIN")
        try:
            return fn(conn)
        finally:
            conn.rollback()


def _cached(key: str, producer, ttl: float | None = None):
    """Serve `producer()` memoized for up to `ttl` seconds (default HUB_CACHE_TTL_S). On a miss a
    single thread recomputes while concurrent callers wait on the per-key lock and then get the
    fresh value (single-flight), so the dashboard's repeated/parallel polls don't each pay the full
    recompute. A per-key ttl lets fast-poll endpoints use a SHORTER window (fleet-status/spark) and
    slow-changing ones a LONGER window (the hourly heatmap) than the default. Setting the global
    HUB_CACHE_TTL_S<=0 is the kill-switch: it disables caching for every key regardless of ttl."""
    if config.HUB_CACHE_TTL_S <= 0:  # global off-switch
        return producer()
    ttl = config.HUB_CACHE_TTL_S if ttl is None else ttl
    if ttl <= 0:
        return producer()
    with _resp_meta_lock:
        hit = _resp_cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            _resp_cache.move_to_end(key)
            return hit[1]
        lock = _resp_cache_locks.setdefault(key, threading.Lock())
    with lock:
        with _resp_meta_lock:
            hit = _resp_cache.get(key)  # another thread may have refreshed while we waited
            if hit and time.time() - hit[0] < ttl:
                return hit[1]
            epoch = _settings_epoch
        val = producer()
        with _resp_meta_lock:
            if epoch != _settings_epoch:
                return val  # don't repopulate the cache with a pre-edit snapshot
            _resp_cache[key] = (time.time(), val)
            _resp_cache.move_to_end(key)
            _evict_locked()
        return val


def _evict_locked() -> None:
    """Drop least-recently-used entries past the cap. Caller holds _resp_meta_lock.

    The lock dict is evicted alongside the value, otherwise it becomes the unbounded map the cap
    was meant to prevent. Evicting a lock another thread is currently holding is harmless: that
    thread already has its reference, and the worst case is one lost single-flight collapse."""
    while len(_resp_cache) > _RESP_CACHE_MAX:
        old, _ = _resp_cache.popitem(last=False)
        _resp_cache_locks.pop(old, None)


def _wifi_overview():
    cache = _rank_cache if config.HUB_CACHE_TTL_S > 0 else None
    return _cached("wifi", lambda: _ro_call(lambda c: wifiapi.overview(c, cache=cache), wifi=True), ttl=30)


def _warm_wifi():
    # The first day of radio history is expensive. Build it once after startup
    # without blocking the listener, ingest, alert checks or other dashboard reads.
    try:
        _wifi_overview()
    except Exception as exc:
        core.log(f"Wi-Fi cache warmup failed ({type(exc).__name__})")


def _accepts_gzip(headers):
    """Only opt in on an explicit gzip offer with a positive quality value."""
    for header in headers.get_all("Accept-Encoding", []):
        for item in header.lower().split(","):
            coding, sep, options = item.strip().partition(";")
            if coding.strip() != "gzip":
                continue
            if not sep:
                return True
            key, _, value = options.partition("=")
            try:
                return key.strip() == "q" and 0 < float(value) <= 1
            except ValueError:
                return False
    return False


class Handler(BaseHTTPRequestHandler):
    # A peer that opens a connection and then stalls (half-open TCP, a node whose link dropped
    # mid-POST) otherwise holds a ThreadingHTTPServer thread forever; enough of them and the hub
    # stops accepting ingest entirely.
    timeout = 30

    def _write(self, code: int, data: bytes, content_type: str,
               extra: dict | None = None, no_store: bool = False, *, compress=False) -> None:
        """Write a complete response, tolerating a client that hung up mid-flight."""
        try:
            if compress and len(data) >= 2048:
                extra = {**(extra or {}), "Vary": "Accept-Encoding"}
                if _accepts_gzip(self.headers):
                    data = gzip.compress(data, compresslevel=1, mtime=0)
                    extra["Content-Encoding"] = "gzip"
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            if content_type.startswith("text/html") and config.WEB_INVITE_ORIGINS:
                self.send_header("X-Frame-Options", "SAMEORIGIN")
            if no_store:
                self.send_header("Cache-Control", "no-store")  # always serve fresh html/css/png
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)
        except _CLIENT_GONE:
            self.close_connection = True  # client went away; nothing to send, don't raise

    def _send(self, code: int, obj: dict) -> None:
        self._write(code, json.dumps(obj).encode(), "application/json", compress=code == 200 and self.command == "GET")

    def _send_text(self, code: int, body: str, content_type: str) -> None:
        self._write(code, body.encode(), content_type, no_store=True)

    def _send_bytes(self, code: int, data: bytes, content_type: str, extra: dict | None = None) -> None:
        self._write(code, data, content_type, extra=extra, no_store=True)

    def do_GET(self):  # noqa: N802
        if not _request_sem.acquire(blocking=False):
            return self._send(503, {"error": "server busy"})
        try:
            return self._do_get()
        finally:
            _request_sem.release()

    def _install_enabled(self):
        return (enroll.allowed_address(self.client_address[0]) and _ingest_secret() is not None
                and enroll.enabled(config.PUBLIC_URL, config.ENROLL_ARCHIVE))

    def _dashboard_origin(self):
        # Check the configured Host independently of Origin to exclude DNS rebinding.
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or not config.WEB_INVITE_ORIGINS:
            return None
        origin = "http://" + hosts[0].lower()
        return origin if origin in config.WEB_INVITE_ORIGINS else None

    def _install_origin(self):
        return self._dashboard_origin() if self._install_enabled() else None

    def _direct_admin(self, addresses):
        # Direct tailnet connections only. A reverse proxy must never confer
        # its own administrator privilege on the clients behind it.
        return (self.client_address[0] in addresses
                and not any(name in self.headers for name in ("Forwarded", "X-Forwarded-For", "X-Real-IP")))

    def _update_origin(self):
        return self._install_origin() if self._direct_admin(config.UPDATE_ADMINS) else None

    def _direct_device(self, addresses):
        return (self._direct_admin(addresses)
                and enroll.allowed_address(self.client_address[0])
                and enroll.allowed_address(self.connection.getsockname()[0])
                and "Via" not in self.headers
                and not any(k.lower().startswith("x-forwarded-") for k in self.headers))

    def _invite_device(self):
        return config.INVITE_ADMINS is None or self._direct_device(config.INVITE_ADMINS)

    def _operator_origin(self):
        return self._dashboard_origin() if self._direct_device(config.OPERATOR_ADMINS) else None

    def _operator_status(self, conn):
        device = self._operator_origin() is not None
        direct = device and self.client_address[0] in config.OPERATOR_DIRECT
        return operators.status(conn, device, direct)

    def _authorize_operator(self, conn):
        # A browser must explicitly request device access. Never fall back to it
        # for a missing or rejected bearer credential on an ordinary API request.
        if "X-Smokemon-Action" not in self.headers:
            return operators.authorize(conn, self.headers)
        origin = self._operator_origin()
        if (not origin or self.client_address[0] not in config.OPERATOR_DIRECT
                or self.path not in ("/api/actions", "/api/integrations", "/api/alert-rules")
                or self.headers.get_all("Origin") != [origin]
                or self.headers.get_all("X-Smokemon-Action") != ["operator"]
                or self.headers.get_all("Sec-Fetch-Site", ["same-origin"]) != ["same-origin"]
                or "Authorization" in self.headers):
            raise operators.Denied(403, "Use the dashboard on an authorized device.")

    def _do_get(self) -> None:
        """Read-only surfaces. Live navigation and history have separate WAL readers."""
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        hours = _clamp_hours(qs, annual=u.path == "/api/trends")
        try:
            if self.path == "/api/updates":
                data = {"enabled": False}
                if enroll.updates_enabled() and self._install_enabled():
                    targets = updates.artifacts()
                    allowed = bool(self._update_origin())
                    data = _ro_call(lambda c: updates.overview(c, targets, allowed))
                return self._write(200, json.dumps(data).encode(), "application/json", no_store=True)
            if u.path in ("/install", "/install/smokemon.pyz"):
                if self.path != u.path or not self._install_enabled():
                    return self._send(404, {"error": "not found"})
                script = u.path == "/install"
                content_type = "text/plain; charset=utf-8" if script else "application/octet-stream"
                return self._send_bytes(200, enroll.download(script), content_type, {"X-Content-Type-Options": "nosniff"})
            if u.path == "/metrics":
                text = _cached("metrics",
                               lambda: _ro_call(hubapi.prometheus),
                               ttl=10.0)
                return self._send_text(200, text, "text/plain; version=0.0.4; charset=utf-8")
            if u.path == "/":
                return self._write(200, hubapi.dashboard_html(versioned=True).encode(), "text/html; charset=utf-8",
                                   extra={"Content-Security-Policy": hubapi.DASHBOARD_CSP}, no_store=True)
            if u.path.startswith("/static/"):
                # The dashboard's modules, stylesheet and fonts. hubapi.static_asset() allows only
                # .mjs, .css and .woff2 names inside smokemon/static/, so nothing else is reachable.
                asset = hubapi.dashboard_asset(u.path[len("/static/"):])
                if asset is None:
                    return self._send(404, {"error": "not found"})
                if asset[2]:
                    return self._write(200, asset[0], asset[1], extra={
                        "X-Content-Type-Options": "nosniff", "Cache-Control": "public, max-age=31536000, immutable"},
                        compress=asset[1] != "font/woff2")
                if asset[1] == "font/woff2":
                    # Fonts only change with scripts/vendor-fonts.sh; let the browser keep them
                    # for a day instead of refetching ~170 kB on every page load.
                    return self._write(200, asset[0], asset[1], extra={
                        "X-Content-Type-Options": "nosniff", "Cache-Control": "public, max-age=86400"})
                return self._send_bytes(200, asset[0], asset[1], {"X-Content-Type-Options": "nosniff"})
            if u.path in ("/favicon.svg", "/favicon.ico"):  # tab icon = the header sparkline; no more 404
                return self._send_bytes(200, hubapi.FAVICON_SVG, "image/svg+xml")
            if u.path == "/health":
                return self._send(200, {"ok": True, "service": "smokemon-hub"})
            if u.path == "/api/nodes":
                return self._send(200, {"nodes": _ro_call(hubapi.nodes)})
            if u.path == "/api/fleet":
                # short TTL: the live grid polls this every ~5s; caching collapses concurrent
                # viewers/tabs onto one liveness pass without feeling stale.
                data = _cached("fleet", lambda: {"fleet": _ro_call(hubapi.fleet, live=True)}, ttl=3.0)
                return self._send(200, data)
            if u.path == "/api/storage":
                return self._send(200, _ro_call(storage.diagnostics))
            if u.path == "/api/hardware":
                at = _past_time(qs)
                data = _cached(f"hardware:{at}", lambda: _ro_call(
                    lambda c: hardwareapi.overview(c, at, replay=at is not None)), ttl=30)
                return self._send(200, data)
            if u.path == "/api/wifi":
                node = qs.get("node", [""])[0]
                if not node:
                    return self._send(200, _wifi_overview())
                hours = max(24, min(hours, 720))
                data = _cached(f"wifi:{hours}:{node}", lambda: _ro_call(lambda c: wifiapi.history(c, node, hours)), ttl=30)
                if data is None:
                    return self._send(404, {"error": "No such node"})
                return self._send(200, data)
            if u.path == "/api/overview":
                at = _past_time(qs)
                if at is None:
                    data = _cached("overview", lambda: _ro_call(hubapi.overview, live=True), ttl=3)
                else:
                    # A moment in the past: rebuilt from the transition log and heartbeats up to
                    # `at`. Whole seconds keep the cache keys few; a past view does not change.
                    data = _cached(f"overview@{at}", lambda: _ro_call(lambda c: hubapi.overview(c, at, replay=True)), ttl=60)
                # Permissions belong to this client, never to the shared cached snapshot.
                reply = {**data, **_ro_call(self._operator_status, live=True),
                         "can_invite": self._install_origin() is not None and self._invite_device(),
                         "can_edit_sites": at is None and self._update_origin() is not None}
                return self._write(200, json.dumps(reply).encode(), "application/json", no_store=True, compress=True)
            if u.path == "/api/replay-marks":
                return self._send(200, _cached("replay-marks", lambda: _ro_call(hubapi.replay_marks, live=True), ttl=30))
            if u.path == "/api/trends":
                node = qs.get("node",[""])[0]
                if not node:
                    return self._send(400,{"error":"choose a node"})
                at = _past_time(qs)
                data = _cached(f"trends:{hours}:{at}:{node}", lambda: _ro_call(
                    lambda c: hubapi.trends(c, node, hours, at)))
                return self._send(200,data)
            if u.path == "/api/incidents":
                node = qs.get("node", [""])[0]
                min_sev = _clamp_int(qs, "min_severity", 1, 1, 4)
                limit = _clamp_int(qs, "limit", 200, 1, 1000)
                offset = _clamp_int(qs,"offset",0,0,1000000)
                scope = qs.get("scope",["all"])[0]
                if scope not in ("all","active","history"):
                    return self._send(400,{"error":"bad scope"})
                data = _cached(
                    f"incidents:{node}:{min_sev}:{hours}:{limit}:{scope}:{offset}",
                    lambda: _ro_call(lambda c: hubapi.incidents_feed(
                        c, hours, node or None, min_sev, limit, scope=scope, offset=offset)),ttl=3)
                return self._send(200, data)
            if u.path == "/api/incident":
                uid = qs.get("uid", [""])[0]
                # Not cached: uid is free-form caller input, so every distinct value would claim
                # a cache slot, and a single incident lookup is cheap enough not to need one.
                at = _past_time(qs)
                inc = _ro_call(lambda c: hubapi.incident_detail(c, uid, at, replay=at is not None))
                if inc is None:
                    return self._send(404, {"error": "no such incident"})
                return self._send(200, inc)
            if u.path == "/api/density":
                # node x hour incident counts: it only changes when an incident opens or closes,
                # so a long TTL (clamped down by HUB_CACHE_TTL_S if that global is set lower)
                # keeps the dashboard's polls off it.
                data = _cached(f"density:{hours}",
                               lambda: _ro_call(lambda c: hubapi.incident_density(c, hours)),
                               ttl=600.0)
                return self._send(200, data)
            if u.path == "/api/logs":
                node = qs.get("node", [""])[0]
                sev = qs.get("severity", ["elevated"])[0]
                if sev not in ("all", "elevated"):
                    sev = "elevated"
                data = _cached(f"logs:{node}:{sev}:{hours}",
                               lambda: _ro_call(lambda c: hubapi.events_log(c, node or None, sev, hours)))
                return self._send(200, data)
            if u.path == "/api/inventory":
                return self._send(200, _ro_call(hubapi.inventory))
            if u.path == "/api/integrations":
                data = _ro_call(lambda c: {**integrations.view(c), **self._operator_status(c)})
                return self._write(200, json.dumps(data).encode(), "application/json", no_store=True)
            if u.path == "/api/alerts":
                data = _cached("alerts", lambda: _ro_call(hubapi.alerts_view), ttl=10.0)
                return self._send(200, data)
            if u.path == "/api/hub-health":
                data = _cached("hub-health",
                               lambda: _ro_call(hubapi.hub_health),
                               ttl=10.0)
                return self._send(200, data)
            if u.path == "/api/cost":
                data = _cached(f"cost:{hours}", lambda: _ro_call(lambda c: hubapi.ship_volume(c, hours)))
                return self._send(200, data)
            if u.path == "/api/ingest-rate":
                # in-memory ring buffer, not the DB - no _lock needed (own buffer lock)
                return self._send(200, hubapi.ingest_rate(_ingest_snapshot()))
        except _CLIENT_GONE:
            return None  # client hung up before/while we responded - normal, not an error
        except Exception as e:  # noqa: BLE001
            core.log(f"GET {u.path} error: {e!r}")
            return self._send(500, {"error": "internal error"})
        return self._send(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        if not _request_sem.acquire(blocking=False):
            return self._send(503, {"error": "server busy"})
        try:
            return self._do_post()
        finally:
            _request_sem.release()

    def _create_invite(self) -> None:
        origin = self._install_origin()
        if not origin:
            return self._send(404, {"error": "Web invitations are disabled for this dashboard."})
        if not self._invite_device():
            return self._send(403, {"error": "Use the dashboard on a device authorized to add nodes."})
        if (self.headers.get_all("Origin") != [origin]
                or self.headers.get_all("X-Smokemon-Action") != ["invite"]
                or self.headers.get_all("Sec-Fetch-Site", ["same-origin"]) != ["same-origin"]
                or self.headers.get_content_type() != "application/json"):
            return self._send(403, {"error": "Generate the code from this dashboard."})
        try:
            data = self._dashboard_json(2048)
            if not isinstance(data, dict) or data.keys() - {"uses", "minutes", "site"}:
                return self._send(400, {"error": "Invalid invitation options."})
            uses, minutes, site = data.get("uses", 10), data.get("minutes", 60), data.get("site", "")
            with _lock:
                code, expires = enroll.issue_grant(_conn, uses, minutes, site)
            command = enroll.unattended_command(config.PUBLIC_URL, code)
        except OverflowError:
            return self._send(413, {"error": "Invalid invitation length."})
        except (json.JSONDecodeError, UnicodeError, RecursionError):
            return self._send(400, {"error": "Invalid invitation request."})
        except ValueError:
            return self._send(400, {"error": "Check node count, duration and site name."})
        except _CLIENT_GONE:
            return None
        except Exception:
            return self._send(503, {"error": "Could not create an installation code."})
        # Never put codes in a GET, shared dashboard cache, URL or log.
        payload = {"ok": True, "command": command, "expires": expires,
                   "uses": uses, "minutes": minutes, "site": site}
        self._write(200, json.dumps(payload).encode(), "application/json", no_store=True)

    def _dashboard_json(self, limit):
        """Bound administrative requests and reject ambiguous framing before parsing JSON."""
        if (self.headers.get_content_type() != "application/json" or "Transfer-Encoding" in self.headers
                or len(self.headers.get_all("Content-Length", [])) != 1
                or len(self.headers.get_all("Content-Type", [])) != 1):
            raise ValueError
        length = int(self.headers["Content-Length"])
        if not 0 < length <= limit:
            raise OverflowError
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ValueError
        return json.loads(raw)

    def _edit_sites(self):
        global _settings_epoch
        origin = self._update_origin()
        if (not origin or self.headers.get_all("Origin") != [origin]
                or self.headers.get_all("X-Smokemon-Action") != ["sites"]):
            return self._send(403, {"error": "Use the dashboard on an authorized device."})
        try:
            data = self._dashboard_json(512 * 1024)
            with _lock:
                changed = sites.save(_conn, data, history_s=_MAX_HOURS * 3600)
                if changed:
                    with _resp_meta_lock:
                        _settings_epoch += 1  # site changes can affect alert routing
                        _resp_cache.clear()
        except OverflowError:
            return self._send(413, {"error": "Invalid site request length."})
        except sites.Conflict:
            return self._send(409, {"error": "Sites changed elsewhere. Reopen the editor and try again."})
        except KeyError:
            return self._send(404, {"error": "Unknown node. Refresh and try again."})
        except (ValueError, RecursionError):
            return self._send(400, {"error": "Check the nodes and site names (up to 80 characters)."})
        except Exception as exc:
            core.log(f"Site edit failed ({type(exc).__name__})")
            return self._send(503, {"error": "Could not save sites. Try again."})
        if changed:
            core.log(f"Site assignments changed by {self.client_address[0]} (count={changed})")
        reply = {"ok": True, "changed": changed}
        return self._send_bytes(200, json.dumps(reply).encode(), "application/json")

    def _update_request(self, poll):
        if not enroll.updates_enabled() or not self._install_enabled():
            return self._send(404, {"error": "Updates are disabled."})
        peer = self.client_address[0]
        if poll:
            keys = self.headers.get_all("X-Smokemon-Key", [])
            if len(keys) != 1 or not 1 <= len(keys[0]) <= 512:
                return self._send(401, {"error": "Missing node key."})
        else:
            origin = self._update_origin()
            if (not origin or self.headers.get_all("Origin") != [origin]
                    or self.headers.get_all("X-Smokemon-Action") != ["update"]):
                return self._send(403, {"error": "Use the dashboard on an authorized device."})
        try:
            if (self.headers.get_content_type() != "application/json" or "Transfer-Encoding" in self.headers
                    or len(self.headers.get_all("Content-Length", [])) != 1):
                raise ValueError
            length = int(self.headers["Content-Length"])
            if not 0 < length <= 1024:
                return self._send(413, {"error": "Invalid update request length."})
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError
            targets = updates.artifacts()
            if poll:
                with _lock:
                    job = updates.poll(_conn, data, keys[0], peer, _ingest_secret(), targets)
                reply = {"ok": True, "job": job}
            else:
                if data.keys() != {"release"}:
                    raise ValueError
                if data["release"] != targets["linux"]:
                    return self._send(409, {"error": "The release changed. Refresh and try again."})
                with _lock:
                    queued = updates.queue(_conn, targets, peer)
                core.log(f"Fleet update requested by {peer} for {targets['linux'][:12]} ({queued} queued)")
                reply = {"ok": True, "queued": queued}
        except PermissionError:
            return self._send(403, {"error": "Node key or identity rejected."})
        except (ValueError, RecursionError):
            return self._send(400, {"error": "Invalid update request."})
        except Exception as exc:
            core.log(f"Fleet update unavailable ({type(exc).__name__})")
            return self._send(503, {"error": "Could not check the update. Try again."})
        return self._write(200, json.dumps(reply).encode(), "application/json", no_store=True)

    def _operator_token(self):
        origin = self._operator_origin()
        if (not origin or config.OPERATOR_TOKEN or self.headers.get_all("Origin") != [origin]
                or self.headers.get_all("X-Smokemon-Action") != ["operator-token"]):
            return self._send(403, {"error": "Operator setup is unavailable on this device."})
        try:
            data = self._dashboard_json(1024)
            with _lock:
                token = operators.change(_conn, data)
        except OverflowError:
            return self._send(413, {"error": "Invalid request length."})
        except operators.Conflict:
            return self._send(409, {"error": "Operator access changed. Reopen this dialog and try again."})
        except (ValueError, RecursionError):
            return self._send(400, {"error": "Invalid operator request."})
        except Exception as exc:
            core.log(f"Operator setup failed ({type(exc).__name__})")
            return self._send(503, {"error": "Could not change operator access."})
        core.log(f"Operator token action {data['action']} by {self.client_address[0]}")
        reply = {"ok": True, "token": token} if token else {"ok": True}
        return self._send_bytes(200, json.dumps(reply).encode(), "application/json")

    def _manage_notifications(self, rules):
        global _settings_epoch
        try:
            try:
                data = self._dashboard_json(16384)
            except OverflowError:
                return self._send(413, {"error": "Invalid request length."})
            if not isinstance(data, dict):
                raise routing.Invalid("Expected a JSON object.")
            if rules and data.get("action") == "preview":
                if not _preview_slot.acquire(blocking=False):
                    return self._send(429, {"error": "Another preview is running. Please retry."})
                try:
                    draft = {k: v for k, v in data.items() if k not in ("action", "id")}
                    rule = routing.validate(draft, _ro_call(integrations.directory), preview=True)
                    # Keep expensive history reads off the shared live-dashboard connection.
                    conn = core.connect_ro(config.HUB_DB)
                    try:
                        conn.execute("BEGIN")
                        reply = routing.preview(conn, rule, time.time())
                    finally:
                        conn.close()
                finally:
                    _preview_slot.release()
            elif not rules and data.get("action") == "test":
                if not _test_slots.acquire(blocking=False):
                    return self._send(429, {"error": "Tests are busy. Please retry."})
                try:
                    target_id = routing.integer(data.get("id"), 0, 2**63 - 1)
                    with _lock:
                        self._authorize_operator(_conn)
                        target = integrations.directory(_conn).get(target_id)
                        if target is None:
                            raise routing.Invalid("Unknown integration.")
                        target = _destination(target)
                    title, error = delivery.send(target, "test", [])
                    with _lock, _conn:
                        delivery.finish(_conn, target, "test", [], title, error, time.time())
                    reply = {"ok": not error, "error": error}
                finally:
                    _test_slots.release()
            else:
                change = integrations.change_rule if rules else integrations.change_target
                with _lock:
                    self._authorize_operator(_conn)
                    saved_id = change(_conn, data)
                    _settings_epoch += 1
                reply = {"ok": True, "id": saved_id}
                _clear_alert_cache()
        except operators.Denied as e:
            return self._send(e.status, {"error": str(e)})
        except routing.Invalid as e:
            return self._send(400, {"error": str(e)})
        except (ValueError, TypeError, RecursionError, OverflowError):
            return self._send(400, {"error": "Invalid notification settings."})
        except Exception as e:
            # URLs, tokens and provider replies must never be logged or echoed.
            core.log(f"notification management failed ({type(e).__name__})")
            return self._send(503, {"error": "Could not access notification settings."})
        return self._write(200, json.dumps(reply).encode(), "application/json", no_store=True)

    def _do_post(self) -> None:
        u = urlparse(self.path)
        if self.path == "/api/operator-token":
            return self._operator_token()
        if self.path in ("/api/integrations", "/api/alert-rules") or u.path == "/api/actions":
            try:
                _ro_call(self._authorize_operator)
            except operators.Denied as e:
                return self._send(e.status, {"error": str(e)})
        if self.path == "/api/sites":
            return self._edit_sites()
        if self.path in ("/api/integrations", "/api/alert-rules"):
            return self._manage_notifications(rules=self.path == "/api/alert-rules")
        if self.path in ("/api/updates", "/api/updates/poll"):
            return self._update_request(poll=self.path == "/api/updates/poll")
        if self.path == "/api/invites":
            return self._create_invite()
        if self.path == "/api/enroll":
            if not self._install_enabled():
                return self._send(404, {"error": "not found"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 2048:
                    return self._send(413, {"error": "invalid length"})
                claim = json.loads(self.rfile.read(length))
                with _lock:
                    status, reply = enroll.register(_conn, claim)
                return self._send(status, reply)
            except (TypeError, ValueError, RecursionError):
                return self._send(400, {"error": "invalid enrollment"})
            except _CLIENT_GONE:
                return None
            except Exception:
                # No credentials or raw input in logs.
                return self._send(503, {"error": "enrollment unavailable"})
        if u.path == "/api/actions":
            try:
                if "X-Smokemon-Action" in self.headers:
                    payload = self._dashboard_json(16384)
                else:
                    # Preserve existing bearer clients that omit Content-Type.
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 16384:
                        raise OverflowError
                    payload = json.loads(self.rfile.read(length))
            except OverflowError:
                return self._send(413, {"error": "invalid length"})
            except (ValueError,TypeError,RecursionError):
                return self._send(400,{"error":"invalid action, target or note"})
            try:
                with _lock:
                    self._authorize_operator(_conn)
                    data = triage.record(_conn,payload)
                with _resp_meta_lock:
                    _resp_cache.clear()
                return self._send(200,data)
            except operators.Denied as e:
                return self._send(e.status, {"error": str(e)})
            except ValueError as e:
                # triage's own messages are written for the operator ("unknown node", ...).
                return self._send(400,{"error":str(e) or "invalid action, target or note"})
            except (TypeError,RecursionError):
                return self._send(400,{"error":"invalid action, target or note"})
            except Exception as e:
                core.log(f"operator action failed: {e!r}")
                return self._send(500,{"error":"could not save action"})
        if self.path != "/ingest":
            return self._send(404, {"error": "not found"})
        # Fail closed: refuse ingest entirely when no real secret is configured, so an empty/
        # default HUB_SECRET can't accept unauthenticated pushes (hmac.compare_digest('','') is True).
        secret = _ingest_secret()
        if secret is None:
            return self._send(503, {"error": "ingest disabled: server secret not configured"})
        # compare_digest and the Content-Length parse both live inside the try: compare_digest
        # raises TypeError on a non-ASCII header value and int() raises ValueError on a
        # non-numeric one, and either escaping here is an uncaught traceback per request.
        try:
            supplied = self.headers.get("X-Smokemon-Key", "")
            node_key = None
            if not hmac.compare_digest(supplied.encode(), secret.encode()):
                # Authenticate before reading or inflating a potentially large POST.
                with _lock:
                    principal = enroll.lookup(_conn, supplied)
                if principal is None:
                    return self._send(401, {"error": "unauthorized"})
                node_key = supplied
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except (TypeError, ValueError):
                return self._send(413, {"error": "bad length"})
            if length <= 0 or length > config.HUB_MAX_BODY:
                return self._send(413, {"error": "bad length"})
            compressed = self.rfile.read(length)
            body = compressed
            if "gzip" in self.headers.get("Content-Encoding", "").lower():
                try:  # bounded inflate: a small gzip can't expand into a multi-GB OOM
                    body = _gunzip_bounded(compressed, config.HUB_MAX_BODY)
                except ValueError:
                    return self._send(413, {"error": "decompressed body too large"})
            # wire_bytes = what actually crossed the network (compressed); raw_bytes = decoded size
            counts = ingest(json.loads(body), wire_bytes=len(compressed), raw_bytes=len(body), node_key=node_key)
        except PermissionError:
            return self._send(403, {"error": "node mismatch"})
        except (ValueError, KeyError, TypeError, IndexError, RecursionError):
            return self._send(400, {"error": "invalid ingest payload"})
        except _CLIENT_GONE:
            return None  # node dropped the connection mid-push - the shipper will retry next drain
        except Exception as e:  # noqa: BLE001
            core.log(f"ingest error: {e!r}")
            return self._send(500, {"error": "internal error"})
        reply = {"ok": True, "counts": counts}
        if node_key is not None and self.headers.get_all("X-Smokemon-AP-Group") == ["1"]:
            # Never include the site key in a dashboard response, shared-key
            # ingest, failed claim or response intended for a legacy collector.
            with _lock:
                reply["ap_group_key"] = _ap_group_key(_conn, principal, secret)
            return self._write(200, json.dumps(reply).encode(), "application/json", no_store=True)
        self._send(200, reply)

    def log_message(self, *_args):  # silence default access log
        pass


def _clear_alert_cache():
    with _resp_meta_lock:
        _resp_cache.pop("alerts", None)


def _destination(target):
    try:
        return integrations.destination(_conn, target)
    except (OSError, ValueError, TypeError):
        return dict(target, missing=True)


def _alert_pass(now):
    epoch = _settings_epoch
    plan = _ro_call(lambda c: delivery.plan(c, now))
    if plan is None:
        return
    with _lock, _conn:
        if epoch != _settings_epoch:
            return
        jobs = delivery.enqueue(_conn, plan, now)

    def dispatch(job):
        target, tasks = job
        with _lock:
            if epoch != _settings_epoch:
                return
            destination = _destination(target)
        for event, group in tasks:
            for batch in delivery.batches(target, event, group):
                if epoch != _settings_epoch:
                    return
                title, error = delivery.send(destination, event, batch)
                with _lock, _conn:
                    delivery.finish(_conn, destination, event, batch, title, error, now)
                if error:
                    break

    if len(jobs) > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="notify") as pool:
            list(pool.map(dispatch, jobs))
    elif jobs:
        dispatch(jobs[0])
    _clear_alert_cache()


def _maintenance_pass(now):
    with _lock:
        kpi.maintain(_conn, now)
        return storage.prune_hub(_conn, now=now)


def _background(stop, seconds, task):
    while not stop.wait(max(5.0, seconds)):
        try:
            task(time.time())
        except Exception as e:
            core.log(f"{task.__name__} failed: {e!r}")


def main() -> int:
    global _conn, _ro_conn, _live_conn, _wifi_conn, _rank_cache
    if config.HUB_SECRET == "changeme":
        core.log("WARNING: SMOKEMON_HUB_SECRET is default 'changeme' - set a real secret.")
    _conn = core.connect(config.HUB_DB, check_same_thread=False)
    schema.init_hub(_conn)
    # Dashboard/API reads use a separate read-only connection (opened after the schema exists)
    # so GETs read under WAL without contending on the writer's lock.
    _ro_conn = core.connect_ro(config.HUB_DB)
    _live_conn = core.connect_ro(config.HUB_DB)
    _wifi_conn = core.connect_ro(config.HUB_DB)
    _rank_cache = wifiapi.RankCache()
    _hub_cols.update(
        {t: {r[1] for r in _conn.execute(f"PRAGMA table_info({t})").fetchall()} for t in schema.STD_TABLES}
    )
    stop = threading.Event()
    workers = []

    def schedule(seconds, task):
        worker = threading.Thread(target=_background, args=(stop, seconds, task), daemon=True, name=task.__name__)
        workers.append(worker)
        worker.start()

    schedule(config.HUB_PRUNE_INTERVAL, _maintenance_pass)
    # Rules can be enabled from the dashboard after startup, even with tracking off.
    schedule(config.ALERT_EVAL_INTERVAL, _alert_pass)
    if config.ALERT_TRACK or config.NOTIFY_URL:
        if config.NOTIFY_URL:
            core.log(
                f"alert delivery on: every {config.ALERT_EVAL_INTERVAL:.0f}s "
                f"-> {config.NOTIFY_KIND or notify.detect_kind(config.NOTIFY_URL)} "
                f"(min severity {config.NOTIFY_MIN_SEVERITY})"
            )
        else:
            core.log(
                f"alert tracking on: every {config.ALERT_EVAL_INTERVAL:.0f}s (dashboard rules only)"
            )
    srv = ThreadingHTTPServer((config.HUB_BIND, config.HUB_PORT), Handler)
    if config.HUB_CACHE_TTL_S > 0:
        warm = threading.Thread(target=_warm_wifi, daemon=True, name="wifi-warmup")
        workers.append(warm)
        warm.start()
    core.log(
        f"hub listening on {config.HUB_BIND}:{config.HUB_PORT} db={config.HUB_DB} "
        "(dashboard GET / · POST /ingest · GET /metrics /api/fleet /api/incidents "
        "/api/incident /api/density /api/logs /api/nodes /api/inventory "
        "/api/wifi /api/hardware /api/trends /api/hub-health /api/alerts /api/cost /api/ingest-rate)"
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        srv.server_close()
        for worker in workers:
            worker.join()
        _conn.close()
        if _ro_conn is not None:
            _ro_conn.close()
        _live_conn.close()
        _wifi_conn.close()
        _live_conn = _wifi_conn = _rank_cache = None
    return 0


if __name__ == "__main__":
    sys.exit(main())
