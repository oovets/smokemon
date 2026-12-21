"""Latency + packet loss via fping, fed to the detector.

Runs one fping cycle per interval. Loss, late replies and median RTT feed the detector under
the configured target name. Keep the individual RTTs local to this call. The
heartbeat summarizes available cycles and incidents can retain peer context.
Missing results generate a coverage event on the first affected cycle."""

import collections
import math
import statistics
import subprocess
import time

from .. import config, events, incidents, ping_path, signals
from .gateway import Gateway

# Same-cycle comparisons only. Prioritize gateway and affected-target
# measurements over additional peers. Never run another probe.
CONTEXT_MAX = 4

_path = ping_path.Path(None, None, ())
_path_since = 0.0
_gateway = Gateway()
_icmp = None
# The hop past the gateway is measured for comparison only: routers often answer pings to
# themselves late or not at all, so it never opens incidents of its own. Its runs are kept
# here (monotonic ts, loss, median RTT) for the heartbeat summary.
_hop_runs: collections.deque = collections.deque(maxlen=720)


def hop_summary(since: float) -> dict:
    """Heartbeat fields for the hop past the gateway, over runs since the monotonic `since`."""
    runs = [(loss, rtt) for t, loss, rtt in _hop_runs if t >= since]
    losses = [loss for loss, _ in runs if loss is not None]
    rtts = [rtt for _, rtt in runs if rtt is not None]
    return {"ping_hop": _path.hop,
            "ping_hop_loss_pct": round(statistics.fmean(losses), 2) if losses else None,
            "ping_hop_rtt_ms": round(statistics.median(rtts), 2) if rtts else None}


def last_path() -> tuple[str | None, str | None]:
    """Interface and first hop selected for the last cycle, if known."""
    return _path.iface, _path.gateway


def last_targets() -> tuple[str, ...]:
    return _path.targets


def path_since() -> float:
    """Monotonic lower bound for summaries of the current path."""
    return _path_since


def gateway_icmp() -> str | None:
    """Classification of the latest burst on the current interface."""
    return _icmp


def _run_fping() -> dict[str, list[float | None]]:
    # The last packet still needs its full timeout. Allow for fping's
    # default 10 ms gap between packets sent to different targets.
    period_ms = max(config.PING_PERIOD, 10 * len(_path.targets))
    expected_s = (config.PING_COUNT * period_ms + config.PING_TIMEOUT_MS) / 1000.0 + 1.0
    timeout_s = max(3.0, expected_s)
    cmd = [config.FPING, "-C", str(config.PING_COUNT), "-p", str(config.PING_PERIOD),
           "-t", str(config.PING_TIMEOUT_MS)]
    if _path.iface:
        cmd += ["-I", _path.iface]
    cmd += ["-q", "--", *_path.targets]
    interrupted = False
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
        if proc.returncode not in (0, 1, 2):  # fatal / usage error or signal
            return {}
        out = proc.stderr or proc.stdout
    except subprocess.TimeoutExpired as e:
        interrupted = True
        out = e.stderr or e.stdout or ""
        if isinstance(out, bytes):
            out = out.decode(errors="replace")
        # A kill can leave the last token truncated (e.g. "51.3" as "5").
        out = out.rpartition("\n")[0]
    results: dict[str, list[float | None]] = {}
    for line in out.splitlines():
        # A configured IPv6 address may itself contain several colons.
        target, sep, rest = line.rpartition(":")
        target = target.strip()
        if not sep or target not in _path.targets:
            continue
        got = _parse_rtts(rest)
        # Only a parsed result line counts. fping emits other lines under the same
        # "<target> : ..." prefix -- most commonly
        #     1.1.1.1 : duplicate for [0], 64 bytes, 12.1 ms
        # when a duplicate ICMP reply arrives. An empty parse must not overwrite
        # a real result that already came in and create a false coverage gap.
        # A short line of dashes may represent unfinished probes. Keep
        # observed replies from peers, never turn an incomplete run into loss.
        complete = not interrupted and len(got) == config.PING_COUNT
        if got and (complete or all(v is not None and v <= config.PING_TIMEOUT_MS for v in got)):
            results[target] = got
    return results


def _parse_rtts(rest: str) -> list[float | None]:
    """Tokens of an fping -C result line, or [] if this is not one.

    A result line is entirely "-" and numbers. Anything else is a diagnostic ("Name or service
    not known", "duplicate for [0], 64 bytes, 12.1 ms") and is rejected whole rather than
    raising: one unresolvable or chatty target must not kill the probe for every other."""
    out: list[float | None] = []
    for tok in rest.split():
        if tok == "-":
            out.append(None)
            continue
        try:
            value = float(tok)
            if not math.isfinite(value) or value < 0:
                return []
            out.append(value)
        except ValueError:
            return []
    return out


def _stats(rtts: list[float]) -> tuple[float | None, ...]:
    """(min, p25, median, p75, mean, max, stddev) or all-None if empty.
    quantiles(n=4) returns the three cut points [p25, p50, p75]; needs >= 2 samples."""
    if not rtts:
        return (None, None, None, None, None, None, None)
    mn, mx = min(rtts), max(rtts)
    if len(rtts) >= 2:
        p25, p50, p75 = statistics.quantiles(rtts, n=4)
    else:
        p25 = p50 = p75 = rtts[0]
    return (mn, p25, p50, p75, statistics.fmean(rtts), mx,
            statistics.pstdev(rtts) if len(rtts) > 1 else 0.0)


def _build_run(ts: float, target: str, samples: list[float | None]) -> tuple[dict, list[float]]:
    rtts = [s for s in samples if s is not None and s <= config.PING_TIMEOUT_MS]
    sent, recv = len(samples), len(rtts)
    late = sum(rtt > config.PING_LATE_MS for rtt in rtts)
    mn, p25, p50, p75, mean, mx, sd = _stats(rtts)
    run = dict(zip(
        ("ts", "target", "sent", "recv", "loss_pct",
         "rtt_min", "rtt_p25", "rtt_median", "rtt_p75", "rtt_avg", "rtt_max", "rtt_stddev"),
        (ts, target, sent, recv, 100.0 * (sent - recv) / sent if sent else None,
         mn, p25, p50, p75, mean, mx, sd)))
    run.update(timed_out=sent - recv, late=late, late_pct=100.0 * late / sent if sent else None)
    return run, rtts


def collect(conn) -> None:
    global _path, _path_since, _gateway, _icmp
    _icmp = None
    ts = time.time()
    path = ping_path.resolve()
    gateway = path.gateway
    incidents.set_ping_path(path.iface, gateway, config.PING_TIMEOUT_MS, config.PING_LATE_MS)
    if path != _path:
        _path_since = time.monotonic()
        # Neither an outage nor a recovery hold should straddle two paths.
        for target in _path.targets:
            if target == _path.hop:
                continue
            for name in ("ping.loss", "ping.loss_run", "ping.rtt_med", "ping.late"):
                incidents.evaluate(conn, name, target, None, ts)
        _path = path
        _gateway = Gateway()
        _hop_runs.clear()
    if not path.targets and not path.missing_gateway:
        return
    try:
        results = _run_fping() if path.targets else {}
    except OSError as exc:
        results = {}
        reason = f"fping unavailable ({type(exc).__name__})"
    else:
        # A silent hop past the gateway is normal for routers, not a coverage gap.
        missing = [target for target in path.targets if not results.get(target) and target != path.hop]
        reason = (f"no fping result for {len(missing)}/{len(path.targets)} targets "
                  f"({', '.join(missing[:3])})") if missing else None
        if path.missing_gateway:
            reason = "gateway unavailable" + (f", {reason}" if reason else "")
    signals.report_probe("ping", reason)
    events.edge(conn, bool(reason), "ping:unmeasured", source="ping", severity="warn",
                event="ping-unmeasured", detail=reason or "", clear_detail="all targets measured")
    # Process the gateway first even when listed last and the registry is close
    # to capacity, then the hop past it. Construct all comparisons before evaluating any one target.
    hop = path.hop
    targets = sorted(path.targets, key=lambda t: (t != gateway, t != hop))
    runs = [(t, _build_run(ts, t, results.get(t, []))[0]) for t in targets]
    _icmp = _gateway.observe(conn, path, runs, ts)
    loss_name = {gateway: "ping.gateway_loss", hop: "ping.hop_loss"}
    measured = [(loss_name.get(t, "ping.loss"), t, run["loss_pct"])
                for t, run in runs if run["loss_pct"] is not None][:CONTEXT_MAX + 1]
    gateway_late = [("ping.gateway_late" if t == gateway else "ping.hop_late", t, run["late_pct"])
                    for t, run in runs if t in (gateway, hop) and run["late_pct"] is not None]

    # Feed the detector off values already computed -- no extra probing. loss is fed as the
    # run aggregate (sent/recv over the whole fping cycle), never a single ping, which would
    # only ever be 0 or 100 and make every threshold between them meaningless.
    # Entity is the target AS CONFIGURED, not a resolved address: a name that resolves
    # somewhere else tomorrow must stay the same signal rather than becoming a second one
    # with a cold baseline.
    for target, run in runs:
        if target == hop:
            if results.get(target):
                _hop_runs.append((time.monotonic(), run["loss_pct"], run["rtt_median"]))
            continue
        loss = run["loss_pct"]
        context = [p for p in measured if p[1] != target or p[1] == gateway][:CONTEXT_MAX]
        # Keep the two outcomes side by side even when one has no incident.
        late = run["late_pct"]
        loss_context = ([("ping.late", target, late)] + context)[:CONTEXT_MAX] if run["recv"] else context
        # A single metadata flag may follow the four measurements. Never
        # replace actual first-hop or external samples with inferred state.
        if _gateway.marker:
            loss_context = loss_context + [("ping.gateway_" + _gateway.marker, gateway, 1.0)]
        own_loss = [("ping.loss", target, loss)] if target != gateway and loss is not None else []
        late_context = (gateway_late + own_loss + context)[:CONTEXT_MAX]
        mode = _icmp if target == gateway else None
        incidents.evaluate(conn, "ping.loss", target, loss, ts, context=loss_context, gateway_icmp=mode)
        incidents.evaluate(conn, "ping.loss_run", target, loss, ts, context=loss_context, gateway_icmp=mode)
        incidents.evaluate(conn, "ping.rtt_med", target, run["rtt_median"], ts, context=context)
        incidents.evaluate(conn, "ping.late", target, late, ts, context=late_context)
