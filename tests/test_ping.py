"""Ping sample classification, bounded fping invocation and output parsing."""

import statistics
import subprocess

from smokemon import config, ping_path
from smokemon.probes import ping


def test_stats_empty_returns_all_none():
    assert ping._stats([]) == (None, None, None, None, None, None, None)


def test_stats_single_sample_collapses_percentiles():
    # len < 2: quantiles() can't run, so p25/p50/p75 all fall back to the lone value
    # and stddev is 0.0 (not a raise).
    mn, p25, p50, p75, mean, mx, sd = ping._stats([5.0])
    assert mn == 5.0 and mx == 5.0 and mean == 5.0
    assert p25 == 5.0 and p50 == 5.0 and p75 == 5.0
    assert sd == 0.0


def test_stats_multi_sample_matches_stdlib():
    rtts = [5.0, 6.0, 7.0, 8.0, 9.0, 10.0]
    mn, p25, p50, p75, mean, mx, sd = ping._stats(rtts)
    exp_p25, exp_p50, exp_p75 = statistics.quantiles(rtts, n=4)
    assert mn == 5.0 and mx == 10.0
    assert mean == statistics.fmean(rtts)
    assert (p25, p50, p75) == (exp_p25, exp_p50, exp_p75)
    assert sd == statistics.pstdev(rtts)


def test_build_run_loss_pct_and_columns():
    # 5 sent, 2 lost (None) -> 3 received -> 40% loss; rtts list excludes the None holes.
    samples = [10.0, None, 12.0, None, 11.0]
    run, rtts = ping._build_run(1000.0, "1.1.1.1", samples)
    assert run["ts"] == 1000.0 and run["target"] == "1.1.1.1"
    assert run["sent"] == 5 and run["recv"] == 3
    assert run["loss_pct"] == 40.0
    assert rtts == [10.0, 12.0, 11.0]
    assert run["rtt_p25"] is not None and run["rtt_p75"] is not None


def test_build_run_all_lost():
    run, rtts = ping._build_run(1000.0, "gw", [None, None])
    assert run["sent"] == 2 and run["recv"] == 0
    assert run["loss_pct"] == 100.0
    assert run["late_pct"] == 0.0
    assert rtts == []
    assert run["rtt_median"] is None


def test_build_run_no_result_line_is_a_gap():
    """No packets observed. Collection errors have their own coverage event."""
    run, rtts = ping._build_run(1000.0, "nosuchhost.invalid", [])
    assert run["sent"] == 0 and run["recv"] == 0
    assert run["loss_pct"] is None
    assert run["late_pct"] is None
    assert rtts == []
    assert run["rtt_median"] is None


def test_parse_rtts_handles_mixed_tokens():
    assert ping._parse_rtts("10.0 - 12.5") == [10.0, None, 12.5]
    assert ping._parse_rtts("") == []


def test_parse_rtts_rejects_diagnostic_line():
    """fping writes diagnostics to the same stream as results ("<host>: Name or service not
    known"). Calling float() on those tokens used to raise and kill the probe for *every*
    target, not just the broken one."""
    assert ping._parse_rtts("Name or service not known") == []
    assert ping._parse_rtts("10.0 bogus 12.0") == []


def _parse_run(monkeypatch, lines, count=4):
    monkeypatch.setattr(ping, "_path", ping_path.Path("eth0", None, ("1.1.1.1",)))
    monkeypatch.setattr(config, "PING_COUNT", count)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", lines))
    return ping._run_fping().get("1.1.1.1", [])


def test_duplicate_line_does_not_erase_a_good_result(monkeypatch):
    """fping prints `<target> : duplicate for [0], 64 bytes, 12.1 ms` when a duplicate ICMP
    reply arrives. It shares the result-line prefix, so an unguarded parse used to overwrite
    the real samples with nothing -- and a run with no samples is reported as total loss, so a
    healthy link read as a complete outage. Two cycles of that opens a crit incident."""
    samples = _parse_run(monkeypatch, "1.1.1.1 : 12.3 11.9 12.1 12.0\n"
                                      "1.1.1.1 : duplicate for [0], 64 bytes, 12.1 ms")
    assert samples == [12.3, 11.9, 12.1, 12.0]
    run, _ = ping._build_run(1000.0, "1.1.1.1", samples)
    assert run["loss_pct"] == 0.0, "a duplicate reply was reported as a total outage"


def test_diagnostic_before_the_result_does_not_block_it(monkeypatch):
    assert _parse_run(monkeypatch, "1.1.1.1 : duplicate for [0], 64 bytes, 12.1 ms\n"
                                   "1.1.1.1 : 12.3 11.9", count=2) == [12.3, 11.9]


def test_genuine_total_loss_is_still_recorded(monkeypatch):
    """The guard must not swallow a real outage: an all-lost line is dashes, which parse to
    Nones and are truthy, so it is a result line like any other."""
    samples = _parse_run(monkeypatch, "1.1.1.1 : - - - -")
    assert samples == [None, None, None, None]
    run, _ = ping._build_run(1000.0, "1.1.1.1", samples)
    assert run["loss_pct"] == 100.0


def test_late_and_lost_are_disjoint_percentages_of_packets_sent(monkeypatch):
    monkeypatch.setattr(config, "PING_LATE_MS", 50)
    monkeypatch.setattr(config, "PING_TIMEOUT_MS", 500)
    run, rtts = ping._build_run(100, "dst", [None, 50.0, 50.1, 500.0, 500.1])
    assert rtts == [50.0, 50.1, 500.0]
    assert run["rtt_median"] == 50.1
    assert run["late"] == 2 and run["late_pct"] == 40
    assert run["timed_out"] == 2 and run["loss_pct"] == 40


def test_no_loss_from_truncated_output(monkeypatch):
    assert _parse_run(monkeypatch, "1.1.1.1 : - -") == []
    assert _parse_run(monkeypatch, "1.1.1.1 : - 1.0") == []

    def timeout(*args, **kwargs):
        data = b"dst : - - - -\npeer : 5 6 7 8\nother : 1 2 3 4"
        raise subprocess.TimeoutExpired("fping", 3, stderr=data)

    monkeypatch.setattr(subprocess, "run", timeout)
    monkeypatch.setattr(ping, "_path", ping_path.Path(None, None, ("dst", "peer", "other")))
    assert ping._run_fping() == {"peer": [5, 6, 7, 8]}


def test_fping_budget_covers_last_reply_even_when_cycle_runs_long(monkeypatch):
    monkeypatch.setattr(ping, "_path", ping_path.Path("eth0", "gw", ("gw", "dst")))
    monkeypatch.setattr(config, "PING_COUNT", 20)
    monkeypatch.setattr(config, "PING_PERIOD", 200)
    monkeypatch.setattr(config, "PING_TIMEOUT_MS", 1000)
    monkeypatch.setattr(config, "PING_INTERVAL", 2)

    def run(cmd, timeout, **kwargs):
        assert cmd == [config.FPING, "-C", "20", "-p", "200", "-t", "1000", "-I", "eth0", "-q", "--", "gw", "dst"]
        assert 4.81 < timeout < 10
        return subprocess.CompletedProcess(cmd, 4, "", "permission denied")

    monkeypatch.setattr(subprocess, "run", run)
    assert ping._run_fping() == {}
