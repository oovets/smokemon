# Node probes

`smokemon.collect` starts one scheduler for the node. Most probes expose
`collect(conn)` and run synchronously on the scheduler thread. They use Linux
reads in `adapters/`, standard library calls and selected system tools.
`apps.Monitor` moves application I/O to workers. The scheduler alone evaluates
their results and updates incident state.

## Schedule

The defaults below come from `smokemon/config.py` and `collect._probes()`.
Callbacks run once at startup and then on individual schedules. The scheduler
adds a stable per-node offset and skips slots missed while work was running.

| Callback | Default interval | Setting or condition |
| --- | --- | --- |
| `ping`, `net` | 10 s | `SMOKEMON_INTERVAL` |
| `host` | 30 s | `SMOKEMON_HOST_INTERVAL` |
| `wifi` | 10 s | `SMOKEMON_WIFI_INTERVAL` (minimum 1 s). Disable with `SMOKEMON_WIFI=0`. |
| Detector sweep | 60 s | `SMOKEMON_PROBE_INTERVAL` |
| Application checks | 30 s | `SMOKEMON_APP_INTERVAL`, enabled by `SMOKEMON_APP_CHECKS_FILE`. The scheduler polls workers every 2 s. |
| `inventory` | 1 h | `SMOKEMON_INVENTORY_INTERVAL`, enabled by default |
| `logexcerpt` | 60 s | `SMOKEMON_LOGEXCERPT_INTERVAL`, requires explicit enablement and paths |
| Heartbeat | 5 min | `SMOKEMON_HEARTBEAT_INTERVAL` |
| Baseline flush | 15 min | `SMOKEMON_BASELINE_FLUSH_S` |
| Shipping | 60 s | `SMOKEMON_SHIP_INTERVAL`. Every 10 s the scheduler checks for a deadline or elevated event. |
| Node prune | 1 day | `SMOKEMON_PRUNE_INTERVAL`, disabled when retention is zero |

The scheduler checks `governor.py` before each callback. When an enabled RSS
or database budget is exceeded, only inventory and log capture are eligible
to be skipped. The collector records the gap and rate-limits governor events.
A callback exception marks `collector.<name>` unavailable. SQLite operational
errors generate a warning, other exceptions generate a probe error. The next
successful callback clears the scheduler's own fault. A probe may still report
missing measurements independently.

## Signals and evidence

A signal name selects the detection rule. The entity identifies the measured
target, interface or mount. Host-wide signals use the empty string. Keep both
stable across samples so the baseline and incident history stay connected.

| Module | Signal | Entity |
| --- | --- | --- |
| `ping.py` | `ping.loss`, `ping.loss_run`, `ping.late`, `ping.rtt_med` | Configured target or current first hop |
| `net.py` | `net.err_rate` | Interface name, normalized to `tailscale` for the detected Tailscale interface |
| `wifi.py` | `wifi.rssi`, `wifi.unstable` | Empty, including when roaming |
| `host.py` | `host.temp`, `host.mem`, `host.swap`, `host.psi_cpu`, `host.psi_io` | Empty |
| `host.py` | `disk.used_pct`, `disk.inode_used_pct` | Mount point |
| `apps.py` | `app.<name>` | Check type |

### Network

`ping.py` asks the kernel for the route to the first public target IP on
each cycle. This uses `ip -j route get` under the collector's user ID.
If no public IP is configured, the lookup uses a local target or a representative
Internet route for automatic gateway discovery. The lookup sends no packets.
The fallback for IPv4 is the active default route with the lowest metric
in `/proc/net/route`. `SMOKEMON_GATEWAY` overrides the first hop. A single
`fping -C` command binds all targets, including `gw`, to the selected interface
with `-I` when known. A route change starts a new summary window and interrupts
pending detection and recovery holds. `smoke doctor` can display the selected path
without starting a ping cycle.

The default period between packets is 50 ms. Replies above
`SMOKEMON_PING_LATE_MS` (50 ms) through `SMOKEMON_PING_TIMEOUT_MS` (500 ms)
count as late. A missed deadline counts as loss. Both percentages use the
number of packets sent as the denominator. The median includes all received
replies within the timeout. A complete line of dashes means 100% loss.
Missing or invalid results and interrupted runs with uncertain timeouts
produce a `ping-unmeasured` event. Valid replies from other targets still
contribute. Each incident can store up to four same-cycle observations,
including the gateway when measured. This adds no network requests.

`net.py` converts interface errors and drops into a per-second rate. It seeds
a new reference after a counter reset.

### Wi-Fi

The Linux agent reads the routed wireless interface with `iw dev … link`.
When another interface carries traffic, it can also report a connected spare
radio. A single two-second budget covers the link and station reads. The
collector never initiates a wireless scan. It distinguishes missing adapters,
disabled collection, unavailable measurements and an observed disconnection.
If a previously active Wi-Fi link drops along with its route, the agent keeps
tracking that outage. Standby and unknown paths cannot trigger or clear alarms.

Each heartbeat includes one compact summary. It carries current, minimum,
median and maximum RSSI and negotiated TX link rate, frequency in MHz,
optional noise in dBm, and counts of valid and weak RSSI readings (below
−75 dBm). Link rate describes the radio connection, not application throughput.
Packet, retry and failure deltas use matching station counters on the same
association and route role. A reset or observation gap starts a fresh reference.
Missing measurements stay unknown. A bounded in-memory history covers the
default five-minute interval and retains at most 360 observations.

The last 12 link events per report include direct AP changes, observed
disconnections and reconnections. Reconnecting on a different AP records one
reconnection with both AP labels. Gaps estimate elapsed time between polls.
Shorter outages can be missed. Nearby gateway loss is included only when the
same interface was measured in the previous 15 seconds. The node omits SSIDs
and replaces each BSSID with a per-node label based on the local machine ID.
Labels reset at process restart if the machine ID is unavailable.

### Host

`host.py` measures memory, swap, temperature, pressure stall information (PSI)
and filesystem capacity. It records OOM kills and hardware throttling as
discrete events. Raspberry Pi throttle bits are checked every five minutes and
storage wear hourly when supported. `host.last()` exposes recent health and
agent resource observations for the heartbeat without repeating those reads.

### Applications

`apps.configure()` validates up to 16 checks and registers their rules with
`detect.register_app_rule()` before restoring open incidents. `age` measures
seconds since a file was modified. `value` reads one finite number from a file,
with optional freshness and direction settings. `process` matches a Linux
process name, `service` checks a systemd unit and `http` sends a GET and
accepts 2xx responses without following redirects.

Each check has at most one worker in flight. Results carry both wall time and
monotonic time. The scheduler rejects late results, records unavailable checks
and interrupts pending holds on missing data. For example, an unreadable queue
file gives no queue measurement. An HTTP 503 is an observed endpoint failure.
See [operations](../../docs/operations.md) for a complete configuration.

### Inventory and logs

`inventory.py` emits `device_facts` when a device, OS or network fact changes.
It seeds its comparison from the database on startup. `logexcerpt.py` seeds
new file cursors at EOF and normally captures new text only after elevated
events. The default cap is 16 KiB per file per capture. The excerpt carries
the triggering event's UID when available. Redaction covers common credential
patterns and cannot guarantee that all sensitive content is removed. Choose
log paths accordingly.

## Coverage and storage

`signals.py` bounds the registry and reserves capacity for host, root disk
and configured application signals. Ring samples stay in memory until selected
as incident evidence or summarized. The heartbeat persists dropped measurements
for the interval, active probe fault names and summaries of available ping cycles.
The loss summary is the mean of target-cycle percentages. The RTT summary is
the median of target-cycle medians. A gap does not contribute a zero.

A quiet node also writes local baseline checkpoints and delivery cursors.
Use `smoke doctor` to check observed coverage and `smoke storage` to inspect
database growth. See the [storage guide](../../docs/storage.md) for retention.

## Adding a probe

1. Choose a stable signal and entity and document units. Set a bound on I/O,
   execution time and entity count. Move potentially blocking application work
   off the scheduler. Keep SQLite connections on their owning threads.
2. On the scheduler, call `incidents.evaluate(conn, signal, entity, value, ts)`
   for each observation. Pass `None` for a known gap. For a required measurement,
   use `signals.report_probe(name, reason)` and clear it with
   `signals.report_probe(name, None)` once observed again.
3. Declare the signal kind in `detect.SIGNAL_KINDS` and specify the rule in
   `detect.RULES` if needed. Test a breach, a missing sample during a hold,
   a recovery and a restart. Keep detection and UID creation in their existing
   modules. See the [detector specification](../../docs/detector-spec.md).
4. Register the callback in `collect._probes()`, add settings in `config.py`
   and update configuration documentation. Decide whether the governor may
   defer the work. Test with local fixtures and check the heartbeat for drops.
