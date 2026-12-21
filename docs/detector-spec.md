# Detector specification

The operational reference for the node-side detector: `signals.py`, `baseline.py`,
`detect.py`, `incidents.py`.

For *why* it works this way, see [`adr/0001-incident-pivot.md`](adr/0001-incident-pivot.md).
This document is the *what*: exact thresholds, exact transitions, exact defaults.

---

## The signal registry

A **signal** is a named scalar series a probe produces as a side effect of what it already
computes: `(name, entity, value)`.

* `name` is the rule namespace — `ping.loss`, `host.temp`, `disk.used_pct`.
* `entity` is the per-instance discriminator — the ping target, the mount point, the interface.
  The probe canonicalises it, so an interface alias or a mount-path variant does not silently
  become a second signal with its own cold baseline.

Each `(name, entity)` gets a fixed-capacity ring of `(wall, mono, value)` triples. This is the
only place a sample lives while things are normal, and it is never written to disk.

### The memory bound, with the arithmetic

```
SIGNAL_MAX × SIGNAL_RING × 3 slots × 8 bytes
      48    ×      64    ×    3    ×    8     =  73 728 bytes  (72 KB)
```

Plus about 200 bytes per signal for the dict entry, the `Ring` object and three `array` headers:
`48 × 200 = 9 600 bytes`. Steady-state ceiling ≈ **83 KB**.

The three slots are three parallel `array('d')` — 8 bytes per element with no per-element Python
object — rather than a deque of tuples, which would cost roughly 120 bytes per `(wall, value)`
pair. That is the difference between ~83 KB and ~250 KB of RSS, and RSS is a number smokemon
publishes about itself. The observer must not move the thing it measures.

This bound covers the rings. Baselines, detector state, pending transitions and
Python runtime memory are separate. Each target can consume up to four slots
for loss, total loss, late replies and median RTT. The gateway is evaluated first. Ping, link,
Wi-Fi and non-root disk signals together can consume at most
`SIGNAL_MAX − min(7 + number_of_app_checks, SIGNAL_MAX // 2)` slots. This leaves
room for five host readings, two root filesystem readings and configured checks
at the default capacity. Raise `SMOKEMON_SIGNAL_MAX` when adding more targets.

A rejected feed increments `signal_drops`. Heartbeats include that cumulative
count, drops since the previous heartbeat and the names of unavailable probes.
Run `smoke doctor` to check coverage. A successful heartbeat proves the agent
reported. It cannot prove that every configured signal was measured.

`SIGNAL_RING` (64) is roughly 10× `INCIDENT_PRE_SAMPLES` (6), so the same ring serves both the
pre-incident evidence window and debounce evaluation without a second buffer.

---

## Signal kinds

The kind decides whether a robust-z rule is meaningful at all.

| kind | z-eligible | why |
|---|---|---|
| `gauge` | yes | continuous, has meaningful spread |
| `latency` | yes | continuous, has meaningful spread |
| `ratio` | yes | continuous, has meaningful spread |
| `capacity` | no | absolute thresholds are the meaningful ones; z adds nothing to "disk is 92% full" |
| `counter_rate` | no | zero-inflated and bursty; z produces confident nonsense |
| `binary` | no | `{0,1}` has no useful spread |
| `state` | no | not ordered; a z-score over it is meaningless |

`Z_ELIGIBLE = {gauge, latency, ratio}`. The restriction applies to the **generic fallback
rule**, which is z-only. An explicit rule may still use absolute thresholds on any kind — that
is how `disk.used_pct` (capacity) and `net.err_rate` (counter_rate) are monitored.

**Consequence worth knowing:** an unregistered signal whose kind is not z-eligible falls back
to `FALLBACK._replace(trip_z=None, clear_z=None)` — which has no absolute threshold either, so
it can never trip. A new counter/binary/state signal is effectively unmonitored until someone
gives it an explicit rule. This is deliberate (better silent than confidently wrong) but it is
not obvious from the outside.

---

## The state machine

The detector uses monotonic elapsed time for holds, cooldown, stale detection
and incident age. It stores wall time for operator displays and restart recovery.
A hold of zero seconds accepts the first qualifying sample.

| From | Observation | Next state | Stored transition |
|---|---|---|---|
| `OK` | within limits | `OK` | none, update the baseline in memory |
| `OK` | breach | `ARMED` | none |
| `ARMED` | breach held for `for_s` | `OPEN` | `open` or `reopen` |
| `ARMED` | breach ends or measurement is missing | `OK` | none |
| `OPEN` | still bad or inside hysteresis band | `OPEN` | optional peak `update` |
| `OPEN` | clear on all axes | `CLOSING` | none |
| `CLOSING` | clear for `clear_for_s` | `COOLDOWN` | `close` |
| `CLOSING` | no longer clear or measurement is missing | `OPEN` | optional peak `update` |
| `COOLDOWN` | breach before cooldown ends | `OPEN` | `open` or `reopen` |
| `COOLDOWN` | cooldown elapsed | `OK` | evaluate current observation normally |
| `OPEN` or `CLOSING` | silent for `SIGNAL_STALE_S` | `STALE` | `stale` |
| `STALE` | breach confirmed by a fresh observation | `OPEN` | `reopen` under the same uid |
| `STALE` | fresh, clear for `clear_for_s` | `COOLDOWN` | `close` under the same uid |
| `OPEN` or `CLOSING` | absolute rule at the age limit | unchanged | `persistent` |
| `OPEN` or `CLOSING` | relative rule at the age limit | `OK` | `expired`, forget baseline |

The periodic sweep checks silence first. A stale incident stays uncertain until
fresh evidence arrives. An observation in the hysteresis band leaves it uncertain.
Missing and non-finite samples break both confirmation and recovery holds.

`open`, `reopen`, `persistent` and `update` carry the rule severity.
`close`, `stale` and `expired` carry `info` about the transition. Only
`close` confirms recovery. The reader retains the opening severity and thresholds.

### Ping deadlines and missing results

The Linux agent sends 20 requests per target, spaced 50 ms apart. Each request
gets 500 ms to receive a reply. The share of requests answered after 50 ms and
within that deadline is `ping.late`. The share unanswered by that deadline is
`ping.loss`. Both use sent packets as denominator, so a reply counts at most
once. For example, 13 fast replies and 7 late replies out of 20 yield 35%
late and 0% lost. The OpenWrt sender uses a 1 s deadline with BusyBox ping.

An explicit line of dashes from `fping` means measured 100% loss. A missing
result, failed executable or unreadable result is a gap. The agent records
`ping-unmeasured` once and `ping-unmeasured-recovered` after every target
has a valid result again. It continues evaluating any targets with usable
results. DNS or permissions problems thus show up as incomplete coverage.

### Trip and clear tests

**Trip** is absolute **OR** z, never AND (`detect._breach`). The z-score is the addition that
gives per-node context, not a second hurdle. A rule with one side `None` degenerates cleanly to
the other.

**Clear** must be clear on **both** axes (`detect._clearing`) — the negation of the OR. A signal
back under its absolute threshold but still 4σ from this node's normal is not yet recovered.

Direction is per rule: `+` means high is bad, `-` means low is bad. `wifi.rssi` is the case that
proves the flag is needed — RSSI is dBm, so −50 is good and −90 is bad, and without an explicit
`direction="-"` it would inherit the fallback's `+` and open an incident every time reception
*improved*.

The detector tracks the worst observed value from the first breach, including
samples discarded by the evidence ladder. A rule chooses `max`, `min` or
`max_abs_z`. The peak and its mode travel with the incident. See the write
budget below for when new peaks reach disk and the hub.

---

## The rule table

Generated from `detect.RULES` so it cannot drift from the code:

```sh
python3 -c 'from smokemon import detect; [print(r) for r in detect.RULES.values()]'
```

`tests/test_docs_rules.py` asserts this table matches `detect.RULES`.

| signal              | kind         | abs | dir | trip | clear | trip_z | clear_z | for_s | clear_for_s | cooldown_s | sev   | peak | abs_floor | rel_floor | min_n | dyn |
|---------------------|--------------|-----|-----|------|-------|--------|---------|-------|-------------|------------|-------|------|-----------|-----------|-------|-----|
| ping.loss           | ratio        | yes | +   | 10   | 1     | -      | -       | 20    | 60          | 300        | error | max  | 0         | 0         | 30    | -   |
| ping.late           | ratio        | yes | +   | 10   | 1     | -      | -       | 20    | 60          | 300        | warn  | max  | 0         | 0         | 30    | -   |
| ping.loss_run       | ratio        | yes | +   | 99.5 | 50    | -      | -       | 20    | 60          | 300        | crit  | max  | 0         | 0         | 30    | -   |
| ping.rtt_med        | latency      | no  | +   | -    | -     | 4      | 2       | 20    | 90          | 300        | warn  | max  | 2         | 0.05      | 30    | rtt |
| host.temp           | gauge        | yes | +   | 75   | 70    | -      | -       | 60    | 180         | 600        | warn  | max  | 0         | 0         | 30    | -   |
| host.mem            | gauge        | yes | +   | 92   | 80    | -      | -       | 120   | 300         | 900        | warn  | max  | 0         | 0         | 30    | -   |
| host.swap           | gauge        | yes | +   | 25   | 10    | -      | -       | 300   | 600         | 1800       | warn  | max  | 0         | 0         | 30    | -   |
| disk.used_pct       | capacity     | yes | +   | 92   | 85    | -      | -       | 300   | 900         | 3600       | error | max  | 0         | 0         | 30    | -   |
| disk.inode_used_pct | capacity     | yes | +   | 90   | 80    | -      | -       | 300   | 900         | 3600       | error | max  | 0         | 0         | 30    | -   |
| host.psi_cpu        | gauge        | yes | +   | 50   | 20    | -      | -       | 120   | 300         | 900        | warn  | max  | 0         | 0         | 30    | -   |
| host.psi_io         | gauge        | yes | +   | 40   | 15    | -      | -       | 120   | 300         | 900        | warn  | max  | 0         | 0         | 30    | -   |
| net.err_rate        | counter_rate | yes | +   | 1    | 0.1   | -      | -       | 60    | 180         | 600        | warn  | max  | 0         | 0         | 30    | -   |
| wifi.rssi           | gauge        | no  | -   | -80  | -75   | -      | -       | 120   | 300         | 900        | warn  | min  | 0         | 0         | 30    | -   |
| wifi.unstable       | binary       | yes | +   | 0.5  | 0     | -      | -       | 0     | 60          | 300        | warn  | max  | 0         | 0         | 30    | -   |
| `*` (fallback)      | gauge        | no  | +   | -    | -     | 4      | 3       | 60    | 180         | 600        | warn  | max  | 0         | 0         | 30    | -   |

Notes on specific rules:

* **`host.temp`** derives its thresholds from `THROTTLE_TEMP_C` (default 80 °C):
  `trip = THROTTLE_TEMP_C − 5`, `clear = THROTTLE_TEMP_C − 10`. Move `SMOKEMON_THROTTLE_TEMP`
  for a different SoC and both move together.
* **`ping.rtt_med`** is the only `dynamic="rtt"` rule. Its thresholds come from the persisted
  per-node baseline rather than a fixed number: `trip = max(centre × 3, centre + 30)`,
  `clear = centre × 1.5`. Until the baseline has `min_baseline_n` (30) samples,
  `_thresholds()` returns `(None, None)` and only the z test can fire — and z is also gated on
  the same readiness, so **this rule cannot trip at all during warmup**. That is intentional:
  a latency rule with no idea what normal looks like has nothing to say.
* **`wifi.rssi`** has fixed thresholds but is marked `absolute=False`, so it takes the `expire`
  path (baseline thawed) rather than `persistent` if it outlives `INCIDENT_MAX_OPEN_S`.
  Harmless in practice — thawing the baseline does not move a fixed `trip` — but it means a
  24-hour-long weak-signal condition is reported as expired rather than persistent.
* **`wifi.unstable`** evaluates the active Linux wireless link over a rolling five minutes.
  It trips on three signal changes of at least 12 dB between adjacent readings on the
  same AP, two observed disconnections, or at least 30 retries or five failed transmissions
  per 100 TX packets. Counter checks require at least 100 packets. Multiple retries
  can occur per packet. These counts describe the radio link and can increase even
  when the signal is strong. The incident clears after 60 seconds of stable observations.

### Gateway echo support

Linux compares a complete gateway burst with a complete public IPv4 check
in the same cycle. The route to that target must still use the same
interface and gateway. A silent gateway with at most 10% external loss
enters learning. Three consecutive qualifying bursts establish filtering.
If the gateway previously replied, the change must also persist for 30
minutes. A reply restores responsive status immediately. The node retains
up to 16 profiles keyed by node, interface and gateway. Restarting or
switching paths discards unfinished learning.

Learning holds new gateway loss alarms. Confirmed filtering closes existing
ones after the normal clear hold, with a reason and the original measured
loss. A learned filter requires a current external reply to suppress gateway
loss. Missing evidence or total external loss restores normal evaluation.
External loss rules, raw measurements and latency checks remain active.

### Application checks

Set `SMOKEMON_APP_CHECKS_FILE` to a local JSON file containing 1–16 checks with
distinct names. With no file configured the collector starts no check workers.
Each check registers an absolute rule named `app.<name>` before open incidents
are restored. The entity identifies the check type. The destination URL or file
path stays on the node. Choose a new name when changing what a check means.

```json
[
  {"name": "worker", "type": "service", "unit": "worker.service"},
  {"name": "export", "type": "age", "path": "/var/lib/app/export.json", "trip": 300, "clear": 120},
  {"name": "queue", "type": "value", "path": "/run/app/depth", "trip": 50, "clear": 10, "max_age_s": 90}
]
```

| Type | Input | Threshold |
|---|---|---|
| `age` | `path` to an existing regular file | age in seconds above `trip` |
| `value` | `path` to a regular file containing one finite number | above `trip` or below it with `direction` set to `-` |
| `http` | `url` | a response outside 2xx or a connection failure |
| `process` | Linux process name in `comm` | no matching process |
| `service` | single systemd service in `unit` | inactive |

For numeric checks `clear` defaults to `trip`. For binary checks a failure is
1, healthy is 0 and the trip threshold is 0.5. Checks default to
`for_s=30`, `clear_for_s=60`, severity `error` and cooldown 300 seconds.
`SMOKEMON_APP_INTERVAL` defaults to 30 seconds with a minimum of 5 seconds.
An unreadable input, stale numeric file or late result produces a coverage
event and breaks any pending hold. Use `smoke doctor` to validate configuration.

### Overrides

Sparse, per-field, so an operator never restates a whole rule to move one number:

```sh
SMOKEMON_RULES='ping.loss:trip=15,for_s=30;host.temp:trip=75'
```

Overridable fields: `trip`, `clear`, `trip_z`, `clear_z`, `for_s`, `clear_for_s`, `cooldown_s`,
`abs_floor`, `rel_floor`, `min_baseline_n` (numeric), and `severity`, `direction`, `peak_mode`
(string). A clause naming a signal with no rule creates one from the defaults. A malformed
clause is **skipped, not raised** — a typo in an env var must not stop a node monitoring.

Every incident row stores a `rule_hash` (sha1 of the effective rule after overrides, 12 hex
chars). An incident from last month is not interpretable after a threshold change unless the
row says which thresholds it was evaluated under.

---

## The baseline

Per-node learned estimate of what normal looks like on *this* box. A fleet-wide threshold
cannot know that one node sits behind a 4G modem where 90 ms is fine and another is on fibre
where 90 ms is a fault.

**Estimator:** EWMA of the centre, plus an EWMA of the absolute deviation as an online MAD
surrogate. Not a decaying-window median — that requires keeping the window, which is exactly
the memory and disk cost this pivot exists to remove.

### dt-derived alpha

```
a = 1 − exp(−dt / tau)          tau = BASELINE_TAU_S (86400 s)
```

`dt` is the actual wall-clock gap since the last update, so a signal fed every 10 s and one fed
every 300 s decay at the same real-world rate. Deriving `a` from a sample *count* instead would
make fast signals learn 30× faster than slow ones, and the central claim of the pivot — that
sampling rate stops being the important thing — would quietly stop holding right here.

### The MAD floor

```
scale = max(dev × 0.7979 × 1.4826,  abs_floor,  rel_floor × |centre|)
z     = (value − centre) / scale
```

`0.7979` converts `E|x−μ|` to MAD for a normal distribution; `1.4826` scales MAD to a
standard-deviation equivalent.

The floor exists because `dev` tends to 0 on a stable signal, and without it 0.1 ms of jitter
reads as z = 200. `ping.rtt_med` sets `abs_floor=2.0` (ms) and `rel_floor=0.05` (5% of the
centre), so both a fast fibre link and a slow modem get a sane denominator.

If `scale` is still below 1e-9 — a constant signal with no configured floor, typically a ratio
pinned at 0.0 — the spread is treated as unmeasurable rather than dividing by zero: identical to
the centre reads as 0, anything else saturates at ±50. Saturating rather than returning `inf`
keeps the value storable and comparable.

### The three poison defences

A baseline that learns during an incident teaches the node that the fault is normal. Three
independent mechanisms prevent that:

1. **Update only in `OK`.** `detect.evaluate` calls `baseline.update()` in exactly one branch:
   `OK` and not breaching. `ARMED`, `OPEN`, `CLOSING`, `STALE` and `COOLDOWN` all freeze it. `COOLDOWN`
   freezing matters as much as `OPEN` — the recovery tail is not representative either.
   (`baseline.py` itself refuses nothing; the freeze policy lives in one place, in `detect`.)
2. **Outlier gating (winsorising).** A sample beyond `BASELINE_GATE_Z` (4.0) still updates, but
   with its weight divided by `|z|`. A single spike that never persists long enough to arm an
   incident does not drag the centre; a genuine sustained shift still gets there, because each
   of its samples is gated less as the centre moves toward it.
3. **Alpha clamping.** `_alpha` clamps to `min(1.0, …)` and returns 1.0 for a non-positive `dt`.
   A `dt` of hours — node asleep, or a clock step — would otherwise give `a ≈ 1.0` and throw
   away everything learned so far in a single sample.

### Flush interval and the restart-gap trade-off

The collector schedules dirty baselines for a flush to `signal_baseline` every
`BASELINE_FLUSH_S` (900 s). Opening a dynamic or z-score incident also saves its
baseline in the same transaction so a restart can apply the recovery threshold. Per-sample would be roughly 8 600 extra commits a day on a node whose entire purpose is
to stop writing constantly, and would spend the whole SD-write budget on bookkeeping.

The accepted cost: **a crash loses up to one flush interval of learning.** `n` can go backwards
and warmup can lengthen after a restart. An EWMA with a one-day tau does not notice 15 minutes
of missed samples; the warmup counter (`min_baseline_n`) is the part that actually regresses,
and on a signal that was already warm it stays warm.

`baseline.thaw()` is the deliberate forget. It is called from exactly one place — `sweep()`, on
an expired **relative** rule — so the signal relearns the current regime.

---

## Reopen policy vs cooldown

Two different knobs answering two different questions. Conflating them is the most likely
future mistake here.

| | `cooldown_s` (per rule) | `INCIDENT_REOPEN_WINDOW_S` (global, 900 s) |
|---|---|---|
| question | when may the detector believe a re-trip without re-debouncing? | does a re-trip count as the *same occurrence*? |
| lives in | `detect.py`, the state machine | `incidents.py`, next to the persisted `closed_wall` |
| effect | governs the `COOLDOWN → OK` timer | governs `uid` reuse: same `uid` + `reopen` transition, or a new `uid` + `open` |

**What `cooldown_s` actually does.** Note carefully: it does **not** suppress a re-trip. A
breach while in `COOLDOWN` opens immediately, with no `ARMED` phase — the condition already
proved it persists, so it is believed at once and the onset is that very sample. What
`cooldown_s` governs is how long the machine waits before returning to `OK`, and therefore
(a) how long the baseline stays frozen through the recovery tail, and (b) how long a re-trip
gets to skip the `for_s` debounce.

**What the reopen window does.** Reusing a `uid` forever would fold a morning outage and an
evening outage into one semantically enormous incident. Minting a new `uid` on every re-trip
would turn a flapping link into a dozen incidents. The window separates the two cases:

```
same uid (reopen)   ⟺   same (node, signal, entity)  AND  0 ≤ (now − closed_wall) ≤ 900 s
```

`uid` is also the alert key (`hubapi.open_incident_alerts`) — it is stable for the life of one
occurrence and changes when a genuinely new occurrence begins, which is exactly what a
re-notify cooldown needs.

---

## Age limits and recovery

Every `INCIDENT_MAX_OPEN_S` (86 400 s by default), an absolute rule records
a `persistent` transition. Its uid, severity, frozen baseline and any recovery
hold survive. A disk at 96% remains a fault after a day. If it clears on the
next cycle the normal recovery hold still applies.

A relative rule records `expired`, clears the baseline from memory and removes
the previous estimate from disk in the same transaction. Learning resumes with
the next eligible sample. Expiry gives no evidence that the old fault recovered.

---

## The decimation ladder

Evidence per incident, by phase:

| phase | source | count |
|---|---|---|
| `pre` | `ring.before(onset_mono, …)` — samples strictly older than the moment the breach **started** | ≤ `INCIDENT_PRE_SAMPLES` = 6 |
| `during` | the onset head at native cadence, then an exponential ladder | ≤ `INCIDENT_DURING_MAX` = 24 |
| `post` | `ring.tail(…)` at first close | ≤ `INCIDENT_POST_SAMPLES` = 3 |
| `context` | same-cycle gateway, peer and late-reply comparisons plus an optional gateway flag at first ping opening | ≤ 5 |

The `pre` cutoff is the moment the breach *started*, not the moment it was confirmed. The
samples in between are already anomalous, and labelling them baseline would put the anomaly
inside its own reference window — wrong to read and wrong to plot. Those go in as the `during`
head instead.

**The ladder.** The first `INCIDENT_DURING_HEAD` (6) samples are kept at native cadence, so the
shape immediately after the trigger is intact. After that, a sample is kept only once
`next_step` seconds have passed since the last kept one, and `next_step` then grows by
`INCIDENT_DURING_GROWTH` (2.0×) up to `INCIDENT_DURING_STEP_MAX` (3600 s):

```
head:   6 samples at native cadence
then:  +60s  +120s  +240s  +480s  +960s  +1920s  +3600s  +3600s  …  (capped)
```

The default limit is **6 + 24 + 3 = 33 samples of the affected signal**.
A ping incident can also hold up to four same-cycle comparisons and one
gateway flag, for a total of 38 evidence rows. Gateway comparisons use
`ping.gateway_loss` and `ping.gateway_late`. Other readings use `ping.loss`
or `ping.late`. Measurements are percentages for the configured target.
The optional `ping.gateway_filtered`, `ping.gateway_changed` or
`ping.gateway_unverified` flag has value 1. No extra probes run to create
these comparisons.

Each uid has one shared evidence budget across reopens. The first opening
captures prehistory and context. Each new onset consumes remaining `during`
capacity. The first confirmed close captures the recovery tail. Later closes
still carry the recovery value on their transition. At or above
`INCIDENT_MAX_OPEN` simultaneous open incidents, new incidents record only
transitions throughout the occurrence.

### Peak updates and write retries

A constant fault stops causing per-sample writes once the ladder is exhausted.
The first new extreme after opening is published immediately as an `update`.
Later changes travel with retained samples, or at most once per 900 seconds
between ladder steps. A close, stale marker or persistent transition also
carries the running peak. A crash can lose a peak that was still in memory.

An incident transition, its evidence, local state and corresponding event
commit together. If SQLite rejects the transaction, the detector defers one
transition per affected signal with its original timestamp and evidence.
The next evaluation or sweep retries it before another transition can pass.
Ordinary samples may be lost during contention. A process restart also loses
an uncommitted retry. The heartbeat reports an incident storage fault when able.

---

## Restart semantics

The agent restores the latest committed state from `incident_state`.

| Prior state | Behavior after restart |
|---|---|
| `OK` or `ARMED` | start fresh, a candidate needs a new confirmation hold |
| `OPEN` or `CLOSING` | resume as open under the same uid and restart the recovery hold |
| `STALE` | remain uncertain until a new observation, with the original uid |
| `COOLDOWN` | restore remaining time, or return to `OK` if the deadline passed |

The detector seeds its monotonic timers with the nonnegative wall time elapsed
since the last committed change. The cooldown deadline is checked before any
new breach, including the first observation after a long shutdown.

---

## Environment variables

Defaults are defined in `smokemon/config.py`.

### Signal registry

| var | default | meaning |
|---|---|---|
| `SMOKEMON_SIGNAL_MAX` | `48` | max distinct `(signal, entity)` pairs held in memory |
| `SMOKEMON_SIGNAL_RING` | `64` | samples retained per signal |
| `SMOKEMON_SIGNAL_STALE_S` | `600` | mark an open signal as `stale` after this much silence |

### Baseline

| var | default | meaning |
|---|---|---|
| `SMOKEMON_BASELINE_TAU_S` | `86400` | EWMA time constant, wall-clock seconds |
| `SMOKEMON_BASELINE_GATE_Z` | `4.0` | winsorising threshold; beyond this a sample's weight is divided by `\|z\|` |
| `SMOKEMON_BASELINE_MAX_N` | `100000` | saturation point of the warmup counter |
| `SMOKEMON_BASELINE_FLUSH_S` | `900` | max interval between disk flushes; also the worst-case learning lost to a crash |

### Rules

| var | default | meaning |
|---|---|---|
| `SMOKEMON_RULES` | `""` | sparse per-field rule overrides (see above) |
| `SMOKEMON_THROTTLE_TEMP` | `80` | °C at which the SoC throttles; `host.temp`'s trip/clear derive from it |

### Incidents and evidence

| var | default | meaning |
|---|---|---|
| `SMOKEMON_INCIDENT_PRE` | `6` | `pre`-phase samples captured at trip time |
| `SMOKEMON_INCIDENT_POST` | `3` | `post`-phase samples captured at close |
| `SMOKEMON_INCIDENT_DURING_MAX` | `24` | hard cap on `during` samples per incident |
| `SMOKEMON_INCIDENT_DURING_HEAD` | `6` | leading `during` samples kept at native cadence |
| `SMOKEMON_INCIDENT_DURING_STEP0` | `60` | first ladder step, seconds |
| `SMOKEMON_INCIDENT_DURING_GROWTH` | `2.0` | ladder step multiplier |
| `SMOKEMON_INCIDENT_DURING_STEP_MAX` | `3600` | ladder step ceiling, seconds |
| `SMOKEMON_INCIDENT_MAX_OPEN` | `16` | beyond this many concurrent incidents, new ones record transitions only |
| `SMOKEMON_INCIDENT_MAX_OPEN_S` | `86400` | interval for a persistence checkpoint or relative-rule expiry |
| `SMOKEMON_INCIDENT_REOPEN_WINDOW_S` | `900` | re-trip within this of the close continues the same `uid` |

### Operation

| var | default | meaning |
|---|---|---|
| `SMOKEMON_DETECT_DRYRUN` | `0` | run the full detector but log what it *would* have written instead of writing it |
| `SMOKEMON_HEARTBEAT_INTERVAL` | `300` | agent status, coverage and slow trends used to judge liveness |
| `SMOKEMON_NODE` | hostname | the node half of `incident_key` = `NODE/signal/entity` |

Dry run suppresses incident persistence. Heartbeats, probe events and periodic
baseline writes can still reach disk. Use a separate database and no hub URL
when testing rules in isolation.

---

## Write budget

The benchmark simulates one loss signal every 10 seconds, three host signals
every 30 seconds, heartbeats every 300 seconds and baseline flushes every 900
seconds. It runs the detector and SQLite locally without live probes, shipping
or pruning. Compare a healthy day, two short incidents and a day of continuous
packet loss with the following commands.

```sh
python3 scripts/bench_write_budget.py --incidents-per-day 0
python3 scripts/bench_write_budget.py
python3 scripts/bench_write_budget.py --continuous-loss
```

| Simulated day | SQLite commits | Heartbeats | Incident samples |
|---|---:|---:|---:|
| Healthy | 384 | 288 | 0 |
| Two three-minute incidents | 398 | 288 | 34 |
| Continuous 100% loss | 406 | 288 | 24 |

These example results use Python 3.12 with the default configuration.
The benchmark counts SQLite `COMMIT` statements. Summed growth of the DB and
WAL can undercount writes when space is reused. Linux also provides a process
write counter in `/proc/self/io`. Neither measure directly reports SD card wear.
