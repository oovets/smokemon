# Monitoring a site and its applications

Start with the work the machine should complete. A camera process can stay alive while its
last frame grows older. Checking the age of the last successful output catches that failure.
A service check helps explain why it happened.

## Install and verify

The installer needs Linux, systemd and Python 3.10 or later. It downloads the selected
branch, builds a single Python archive and installs `smoke` on PATH. The hub runs
`smokemon-hub.service`. A node runs `smokemon.service`, which schedules measurements,
shipping and pruning. A fresh hub binds to its Tailscale IPv4 address if available,
otherwise to loopback. Use `--bind ADDRESS` to choose another private interface.
The built-in dashboard and read API have no authentication. Restrict access to trusted
operators and use a TLS reverse proxy for HTTPS.

From a checkout, install a hub and inspect its configuration locally.

```bash
sudo bash install.sh --hub
sudo systemctl status smokemon-hub
```

The generated secret stays in `/etc/smokemon.env`. For a managed deployment, use
`sudo smokemon-fleet --help` on the hub. For manual enrollment, transfer just the
value of `SMOKEMON_HUB_SECRET` to a protected file on the node. Replace the illustrative
HTTPS address below with your reverse proxy URL. The shipper also accepts plain HTTP
to a literal Tailscale IP or loopback. A generic HTTP hostname will be refused by default.

```bash
sudo bash install.sh --node camera-07 --site stockholm-west \
  --hub-url https://monitor.example/ingest --secret-file /root/smokemon.key
sudo -u smokemon smoke doctor
smoke doctor --hub-url https://monitor.example --node camera-07
smoke incidents --node camera-07
```

Omit the hub URL and key for a standalone node. Give each node a **globally unique**
name. The site label groups its reports with related nodes. It does not change the
node's identity. The node reports its local `SMOKEMON_SITE` setting.
An administrator can override it on the hub at **Sites & nodes → Edit site**
without restarting the agent.

For several stores, leave **Site** empty in **+ Add nodes**. Run the same
command on each machine while the code is valid. Give each a unique hostname.
In **Sites & nodes → Manage sites**, select **Unassigned only**, enter or
select the stores and **Save changes**. You can also search by node or site.
The hub saves all edited rows together, including rows hidden by a filter.

Site assignments apply to incident grouping, alert rules and their preview,
and the full 24-hour Wi-Fi ranking. Replay shows the assignment in effect
at the selected time. **Clear** keeps the node unassigned even if it reports
a site. **Use reported** restores the local setting and groups Wi-Fi
measurements by the site each heartbeat reported.

### Monitoring store Wi-Fi

When Site is empty the ranking uses the node name.
New installations from a 0.20 hub include the
Wi-Fi collector. For existing installations update the hub first, then the
node archive. Earlier reports remain readable with gaps in radio history.

Open **Wi-Fi** or press `g w`. The table ranks stores by the share of observed
active Wi-Fi intervals affected in the last 24 hours. An interval counts
once if the median signal is below −75 dBm, the link disconnected, the
instability rule fired, or both gateway and external loss reached 5%.
The last check excludes gateways known to ignore ping.
The **Weak samples** column counts individual readings below −75 dBm.
Check the number of intervals before comparing a recent installation with
a full day of measurements. A silent node has unknown current quality.
Standby radios, router client summaries and unmeasured intervals are excluded
from the ranking.

Select a node for a day, week or 30 days of history. The chart summarizes
reports in five-minute, hourly or four-hour buckets. It preserves the
extremes and uses the median of report medians for the center line. Link
speed describes the negotiated radio rate. Gateway and external loss come
from the same routed Wi-Fi interface. When both rise, check local radio
conditions and the store network first. External loss alone can point
upstream. A gateway may also limit ICMP replies. These are diagnostic hints.

Linux samples passively every ten seconds and records one summary with each
heartbeat, normally every five minutes. Events shorter than one sample
interval can be missed. Roaming labels are local to the node. Network names
and raw AP addresses stay on the node. Reports include up to 12 recent
transitions each and the timeline shows the latest 100. During an outage
completed summaries queue locally for delivery after reconnection. Unsaved
samples can be lost when the agent restarts. A gap means missing evidence.
The [detector specification](detector-spec.md) describes the alarm rules.

### Interpreting gateway and access point alarms

Open **Overview** to see which gateways ignore ping. Expand **Gateway ping
filtered or unsupported** to inspect the nodes. A node card can show 100%
unanswered gateway pings while the external target is reachable. Linux
nodes learn this behaviour per interface and gateway. If a gateway used to
answer, the node treats new silence as a change for at least 30 minutes.
External checks keep running throughout.

Open the incident to compare measurements taken together. Loss on both
hops suggests a local problem. Loss beyond a responsive gateway points
upstream. If neither replies, check for an outage. A normally silent
gateway gives little evidence about where external packet loss began.
The OpenWrt sender measures WAN reachability and does not learn a Linux
gateway profile.

**Access point issue** means at least two affected nodes shared a site,
gateway and active Wi-Fi access point. Their incidents overlap and began
within two minutes. Weak signal alone is insufficient. Check the radio
and its uplink before attributing the problem to the AP itself.

Linux nodes enrolled with one hub over HTTPS, Tailscale or loopback can
report a second AP identifier scoped to the assigned site. It becomes
available after a successful upload. The hub cannot group earlier readings
by their node-local labels or correlate unassigned sites. Network names
and raw radio addresses remain on the device.

### Reading the results

- `smoke doctor` opens the local database read-only. It checks recent heartbeats,
  probe faults, dropped measurements, and, on a node, available tools and delivery
  acknowledgements. Run as the service user to read protected configuration.
- `smoke doctor --db /var/lib/smokemon/hub.db --node camera-07` checks the node
  from the hub's perspective. Omit `--node` to check the whole database.
- `--hub-url` requests the hub's fleet view for the selected node, defaulting to
  the local node name. Add `--db` to check both sources. A local acknowledgement
  proves the shipper received a response. The hub view confirms a recent heartbeat
  reached that hub. No test incident or notification is sent.
- A zero exit status means the specified monitoring checks passed. Application faults
  are listed separately by `smoke incidents`. A first run can precede the initial
  delivery. If it stays unacknowledged, inspect `journalctl -u smokemon`, check the
  destination and key, then repeat the hub check.

## Application checks

All checks are optional. Set the following in `/etc/smokemon.env` on the node.

```text
SMOKEMON_SITE=stockholm-west
SMOKEMON_APP_CHECKS_FILE=/etc/smokemon-checks.json
SMOKEMON_APP_INTERVAL=30
```

Save the selected checks in the named JSON file. The installer also accepts
`--app-checks /etc/smokemon-checks.json`. Use stable names, as the incident signal
is `app.<name>`. The check type appears as the entity. Only enable checks that
match the actual application.

```json
[
  {"name": "last-frame", "type": "age", "path": "/run/camera/last-frame", "trip": 120, "clear": 30},
  {"name": "camera-service", "type": "service", "unit": "camera.service"},
  {"name": "worker", "type": "process", "comm": "camera-worker"},
  {"name": "api", "type": "http", "url": "http://127.0.0.1:8080/health", "severity": "crit"},
  {"name": "queue", "type": "value", "path": "/run/camera/queue", "trip": 100, "clear": 50, "max_age_s": 90},
  {"name": "fps", "type": "value", "path": "/run/camera/fps", "direction": "-", "trip": 10, "clear": 15, "for_s": 60}
]
```

| Type | Observation | When the measurement indicates a fault |
| --- | --- | --- |
| `age` | Seconds since a regular file's last modification | Age exceeds `trip`. Update this file only after useful work succeeds. |
| `value` | One finite number in a local regular file, up to 128 bytes | Above `trip` by default, below `trip` with `"direction":"-"`. |
| `service` | `systemctl is-active` for one literal `.service` unit | systemd reports inactive. |
| `process` | Exact Linux `/proc/PID/comm`, up to 15 bytes | No such process is visible to the agent. |
| `http` | HTTP(S) GET of the configured path, headers only | Connection failure or non-2xx response. No redirect is followed. |

For numerical checks `clear` defaults to `trip`. Set it further into the healthy
range to avoid repeated alerts. Binary checks use 1 for failure and 0 for success.
The default hold is 30 seconds before an incident opens and 60 seconds before it
closes. Set `for_s` and `clear_for_s` per check, or use zero for an immediate
transition. Severity is `warn`, `error` (default), or `crit`.

Store input files on a local filesystem readable by the service user. Publish
numeric files with an atomic rename. A missing, unreadable, malformed or excessively
old metric (`max_age_s`) produces a coverage warning and interrupts any pending
recovery. If a stalled producer itself needs to page someone, add an `age` check
to the same file. Do not put credentials in HTTP URLs or check names.

Application sampling defaults to every 30 seconds with a five-second minimum.
Keep the interval below `SMOKEMON_SIGNAL_STALE_S`. Each check may have one read
in progress. The scheduler collects completed readings every two seconds.
A stalled worker is flagged after six seconds and cannot accumulate more jobs.
The config accepts 1–16 distinct checks and up to 64 KiB. Invalid configuration
disables application sampling and records a fault while host monitoring continues.

After a change, validate the file, restart and verify fresh results.

```bash
sudo -u smokemon smoke doctor
sudo systemctl restart smokemon
sudo journalctl -u smokemon --since "-10min"
sudo -u smokemon smoke doctor
```

## Coverage and trends

Open **Trends**, select a node and choose **Last 90 days** or **Last year**
to compare network quality, load and temperatures. Averages use only reports
that include the measurement. Wi-Fi history here covers the active interface.
The hub [summarizes older readings](storage.md#kpi-history) independently of
the raw data retention window.

The existing heartbeat carries the site, names of currently failing probes and the
number of feeds dropped since the previous heartbeat. From 0.17, `ping_loss_pct`
and `ping_late_pct` average the loss and late percentages for targets other
than the gateway. The gateway has separate `ping_gateway_loss_pct` and
`ping_gateway_late_pct` fields. `ping_rtt_ms` is the median of the
available cycle medians. These summary values use the bounded in-memory samples
since the last heartbeat, at most one configured heartbeat interval. Each signal
can contribute at most `SMOKEMON_SIGNAL_RING` samples. A missing value means no
sample was available for that interval. Use the incident evidence for target-level
diagnosis.

The Linux probe asks the kernel for the route each cycle. It uses the same
interface for the target and the first hop. Check `ping_iface`, `ping_gateway`,
`ping_late_ms` and `ping_timeout_ms` on the heartbeat or incident opening.
After a route change the next summary only includes new-path samples.
Historical heartbeats can mix gateway and external measurements. Earlier
versions did not record reply deadlines, and historical loss cannot be
reclassified from saved percentages alone.

In the incident view, shading indicates when an alarm was open. Reopenings
reuse the same history within the configured window. The full span includes
closed intervals. Dots show retained readings. A blank interval has no
saved sample, so it cannot establish a recovery.

### Hardware and incident diagnostics

Open **Hardware** or press `g b` to find hot nodes by site or platform.
The hottest sensor may be on the board. Select a node to check individual
temperatures, CPU and GPU clocks, fan speed, power and throttling where the
driver reports them. Check the report time before acting on a stale reading.

On Linux nodes running 0.22 or later, open an incident and expand **Incident
diagnostics** to compare opening, reopening and recovery. The panel shows up
to 12 recent snapshots. Older incidents can lack these measurements.

- For ping, Wi-Fi and network faults, compare traffic on the selected interface
  with recent radio conditions. TCP retransmissions, resets, UDP errors and
  connection tracking cover the whole node. Other applications can affect them.
- For heat, CPU or I/O pressure, memory or swap incidents, check up to five
  processes ranked by CPU or resident memory. One fully used core counts as
  100%. A short incident may lack a second CPU sample, so the list uses
  resident memory alone. Access limits can hide processes from the service.

### Reproduce a delayed reply on Linux

Run `bash scripts/check_ping.sh` from the checkout as an ordinary user. To
check an installed archive, pass its path as the first argument. The script
requires `fping`, `unshare`, `ip`, `tc`, a kernel with the netem scheduler
and permission to create user and network namespaces. It checks that it has
an isolated network containing only loopback before applying any delay.
The namespace disappears on exit and the check writes no monitoring data.

With about 110 ms round trips, all 20 replies should be late at the default
500 ms deadline. Reducing the deadline to 50 ms on the same path should
give 100% loss. The check then restores the 500 ms deadline and verifies
both a missed deadline and a recovery.

## Upgrades and fleet operations

Run the installer again in the same role. Existing settings and credentials are
retained unless explicitly overridden. New hub installations set
`SMOKEMON_HUB_RETENTION_DAYS=90`. Existing configurations and databases keep
their retention policy. The installed wrapper records storage policy at install
time. Use `smoke storage --hub-url https://monitor.example` for the live hub policy
after manual changes. A node reload (`sudo systemctl reload smokemon`) updates
hub destinations and credentials. Restart for other configuration changes.

The fleet helper previews a redacted plan by default. Check the hub address, node
names and SSH targets before adding `--yes`. A normal run keeps configured node
credentials, destinations and local data. `--housekeeping` separately opts into
cleaning old system journals, apt caches and disabled snap revisions.
`--purge-data` removes the default node database including unsent observations.

For a local archive build, run `bash scripts/build-pyz.sh`. Start the hub with
`dist/smokemon.pyz serve` or the agent with `dist/smokemon.pyz collect`. Use
`dist/smokemon.pyz cli hub` to inspect shipping destinations. The installed
`smoke hub` shortcut selects the CLI automatically.
