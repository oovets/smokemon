# Installing Smokemon

A node runs a single systemd service for sampling, local detection, delivery and
retention. A hub receives reports and hosts the dashboard. Both roles use Python's
standard library. A node also needs `fping` for network probes and `iw` for Wi-Fi.

On a small OpenWrt router, use the [lightweight router node](docs/openwrt.md).
It uses procd and ucode on the router and runs detection on the hub host.

For an in-place upgrade, read [Storage, upgrades and recovery](docs/storage.md).
For a complete reset with individual node keys, use the
[fleet migration dry run](docs/fleet-migration.md) before retiring the legacy agents.

## Try it locally on Linux

Use Python 3.10 or later. From a checkout, run these commands in one terminal.

```bash
sudo apt install fping iw
python3 -m smokemon.collect
```

Open another terminal in the same checkout.

```bash
python3 -m smokemon.cli doctor
python3 -m smokemon.cli status
python3 -m smokemon.cli incidents
```

Keep the collector running until the first heartbeat appears. Press Ctrl-C to stop it.
Normal samples stay in memory. At the default cadence, a quiet node produces about
288 heartbeat rows per day, periodically checkpoints its baseline and records changes
in device facts. A confirmed incident adds transitions and a bounded evidence window.

## Install the service

The installer downloads the selected GitHub branch (default `main`), builds
`/usr/local/lib/smokemon.pyz` and installs `/usr/local/bin/smoke`. It can install
missing OS packages with apt. The following example sets up a standalone node.

```bash
curl -fsSL https://raw.githubusercontent.com/oovets/smokemon/main/install.sh -o install-smokemon.sh
sudo bash install-smokemon.sh --node "$(hostname)"
sudo -u smokemon smoke doctor
```

For a fleet, download the script as above on each host. Run this command on the hub.

```bash
sudo bash install-smokemon.sh --hub
sudo systemctl status smokemon-hub
```

The installer reuses an existing secret or generates one in `/etc/smokemon.env`.
A fresh hub binds to its Tailscale IPv4 address if available, otherwise to
`127.0.0.1`. Select a private interface explicitly with `--bind ADDRESS`.

> [!WARNING]
> The built-in server uses HTTP on port 8765. Reads, including incident evidence,
> are unauthenticated. Restrict access to trusted operators. Use a TLS reverse
> proxy for HTTPS and keep the built-in server off the public internet.

To provision a node manually, provide the hub secret in a protected file on the
node. Substitute your own HTTPS proxy URL or the hub's literal Tailscale address
with `http://` and port 8765. A plain HTTP hostname fails transport validation
by default.

```bash
sudo bash install-smokemon.sh --node camera-07 --site stockholm-west \
  --hub-url https://monitor.example/ingest --secret-file /root/smokemon.key
sudo -u smokemon smoke doctor
smoke doctor --hub-url https://monitor.example --node camera-07
```

Run `smoke fleet live` on the hub. Its dashboard is served at `/`.
The node service is `smokemon.service` and the hub service is `smokemon-hub.service`.
Their respective databases are `/var/lib/smokemon/node.db` and
`/var/lib/smokemon/hub.db`. Reinstalling the same role preserves custom settings
unless you pass explicit overrides.

See [Monitoring a site and its applications](docs/operations.md) for fleet rollout,
age-of-data, queue, FPS, HTTP, process and service checks. The
[detector specification](docs/detector-spec.md) documents the thresholds, evidence
and state machine. See the [design decision](docs/adr/0001-incident-pivot.md) for
the reasoning behind selective persistence.

## Add Linux nodes using a group code

A hub can distribute its own packaged release to new nodes on Tailscale. Each node
needs a unique hostname, Linux with systemd, a working `tailscale0` route to the
hub, curl and administrator access. The script installs missing dependencies
using apt. On other distributions install Python 3.10+, fping, iproute2 and iw
before running it.

**Once on the hub**, enable the installer by adding the following to the hub
environment file. Substitute the hub's actual Tailscale IPv4 address and the
absolute path to its trusted, root-owned zipapp. Bind the server to that address.
The installer and archive are readable by peers that can reach the hub. Restrict
access to trusted devices and keep credentials out of the archive.

```text
SMOKEMON_HUB_BIND=100.80.90.10
SMOKEMON_PUBLIC_URL=http://100.80.90.10:8765
SMOKEMON_ENROLL_ARCHIVE=/usr/local/lib/smokemon.pyz
```

Restart `smokemon-hub` after changing those settings. An unset
`SMOKEMON_ENROLL_ARCHIVE` disables the download and enrollment routes.
Previously enrolled nodes can continue sending data.

**To issue codes in the private dashboard**, set both variables below in the
hub environment file and restart `smokemon-hub`. List the exact HTTP origins
you open in the browser, including the port. For `SMOKEMON_INVITE_ADMINS`,
list the direct Tailscale IPv4 addresses of the devices allowed to add nodes.
This example grants that permission to a Mac at `100.80.90.11`.

```text
SMOKEMON_WEB_INVITE_ORIGINS=http://monitor:8765,http://100.80.90.10:8765
SMOKEMON_INVITE_ADMINS=100.80.90.11
```

Only listed devices see **+ Add nodes** and can generate a command. Connect
directly over Tailscale. Keep shared devices and proxies off this list.
Nodes can redeem a valid code without being administrators. Fleet updates,
site edits and [direct operator access](#direct-operator-access) have separate permissions.

**Always set `SMOKEMON_INVITE_ADMINS` in production.** For compatibility,
omitting it lets anyone who can reach an enabled installer on a listed origin
generate codes. To restrict code generation to the hub CLI while keeping other
dashboard actions, set `SMOKEMON_INVITE_ADMINS=` explicitly. Removing all
origins also disables the other device-authorized dashboard actions.

**For each group**, open **Overview** or **Sites & nodes** and select
**+ Add nodes**. Set a node limit, duration and optional site, then choose
**Generate command** and **Copy command**. Run the same line on each node.
It includes the group code and runs unattended as root or via `sudo -n`.
If sudo requires a password, the command stops immediately. Run it from
a root shell or authenticate with `sudo -v` first in the same terminal.

**Keep the command private.** It may remain in clipboard and shell history.
Closing the dialog clears its contents. The code remains valid until its
deadline or usage limit. Generating another command preserves existing ones.

**For a rollout across stores**, leave **Site** empty and reuse the command
within that limit. On an [administrator device](#update-all-nodes-from-the-dashboard),
open **Sites & nodes → Manage sites** after the nodes appear. Filter by
**Unassigned only**, enter or select a store for each node and choose **Save changes**.
For a single node use **Edit site** on its card. The hub remembers assignments
across reports and restarts. **Clear** leaves a node unassigned.
**Use reported** follows the node's own site again. Neither action requires
reinstalling the agent or issuing another code.

**For a hidden prompt instead**, run `sudo smoke-invite` on the hub.
Both methods default to ten nodes within 60 minutes. For a smaller group
with a site label, run `sudo smoke-invite --uses 5 --minutes 30 --site west`.
Run the printed command in an interactive terminal on each node and enter
the code when prompted. For the example address above, the command is

```bash
curl -qfsS --noproxy '*' --interface tailscale0 http://100.80.90.10:8765/install | sudo bash
```

Both methods use the short hostname. To override a duplicate name, add
`--node camera-07` after `--code-file /dev/fd/3` in the dashboard command
or replace `sudo bash` with `sudo bash -s -- --node camera-07` in the
interactive command. The installer verifies
the archive checksum, creates a private node key, enables `smokemon-node.service`
and waits for a heartbeat acknowledgement. Look for `OK` and the node link.
Re-running checks the installation and preserves its data and configuration.
It also installs the optional updater when enabled on the hub. Use the
dashboard to upgrade the collector itself. For diagnosis run
`sudo -u smokemon-node smoke-node doctor`. The agent, configuration and data
are in `/usr/local/lib/smokemon-node.pyz`, `/etc/smokemon-node.env` and
`/var/lib/smokemon-node/`. A failed registration can be retried with the same
command. Keep the pending key in `/etc/.smokemon-node.pending` private.

Earlier enrollments retain the `smokemon-desk` service, account, paths and
`smoke-desk` command, even when resuming an interrupted registration.
The installer refuses to replace an enrollment for another hub or choose
between two existing enrollment layouts on one host.

On the hub, `sudo smoke-invite --list` shows remaining places and enrolled
names. `sudo smoke-invite --close` closes all outstanding codes and leaves
existing keys active. `sudo smoke-invite --revoke camera-07` disables that
node's individual key and reserves its name. Legacy shared credentials retain
their original permissions.

## Update all nodes from the dashboard

The button under **Sites & nodes** distributes the archive currently
installed on the hub. Build it with `bash scripts/build-pyz.sh` and deploy
that artifact to the hub first. Use the same root-owned, read-only-to-the-hub
file for the hub service and `SMOKEMON_ENROLL_ARCHIVE`. Restart the hub after
publishing it. A change to Git alone has no effect on a running fleet.

Enable the private dashboard installer and its exact origins above. Add the
Tailscale IPv4 addresses of trusted administrator devices to the hub environment
and restart the hub. Each listed device can authorize an update in one click
and edit site assignments, which affect alert routing.
Use direct connections. Keep proxies and shared devices off this list.

```text
SMOKEMON_UPDATE_ADMINS=100.80.90.11
SMOKEMON_UPDATE_LEGACY=old-node=100.80.90.12,openwrt=100.80.90.10
```

The second line is only for nodes still using the hub's shared key. Specify
the exact node name and the source IP the hub sees. An OpenWrt receiver on
the hub uses the receiver's local address. Individually enrolled Linux nodes
authenticate with their own key and need no entry. Revoked keys cannot poll.

New installations from **+ Add nodes** automatically enable the updater.
For an existing `smokemon-node` or `smokemon-desk` installation with a single hub, run the
interactive installer once more. It keeps the current node key and skips the
code prompt. Other layouts need to be migrated separately. For routers see
[OpenWrt fleet updates](docs/openwrt.md#optional-fleet-updates).

Select **Update all nodes** once. Expand **Node status** to compare installed
and target checksums. **No updater** means the node has yet to register a
compatible updater, lacks a matching package or no longer has access.
The hub queues changed packages only. Up to three jobs run at a time.
Offline updaters check back after reconnecting. A new archive needs a new
click. Repeating the action retries failures and skips current packages.

Linux checks about every 90 seconds over `tailscale0`. The timer replaces only
the node archive (`/usr/local/lib/smokemon-node.pyz` or the earlier
`/usr/local/lib/smokemon-desk.pyz`) after verifying SHA-256. It keeps one previous
archive, restarts the unprivileged collector and checks for a new local
heartbeat. Failed startup or a swap interrupted by a reboot triggers rollback.
Check fleet liveness separately for successful delivery. Monitor the helper
with `journalctl -u smokemon-update.service`. To opt out, disable and stop
`smokemon-update.timer`. Let any active update finish. The helper and units
are maintained by the installer, independently of collector updates.

## Adaptive Wi-Fi band selection

On an enrolled Linux node, an optional systemd worker can compare 2.4 and
5 GHz on the same store network. Each trial briefly interrupts Wi-Fi. Test
one node first. Ordinary collector installs and dashboard updates leave
radio control off. The worker uses a separately installed copy of the
archive, with access to the supplicant through the service's supplementary
`netdev` group. The collector keeps its existing permissions.

The worker expects `smokemon-node.service`, systemd, `ip`, `flock`, and
`wpa_cli` with control socket access for `netdev`. It needs two enabled
`wpa_supplicant` profiles for the same SSID with matching key management,
distinct priorities, no BSSID pin and a separate `freq_list` for each band.
It only tests from the preferred profile. If the link degrades on fallback,
the worker tries to return to the preferred band without swapping priorities.
For hidden networks, set `scan_ssid=1` on both profiles. The worker sends
directed probes through `/run/wpa_supplicant/<interface>`.
Single profiles, NetworkManager-managed links and OpenWrt are outside this
worker's scope. Use a numeric primary hub address with a reachable `/health`
endpoint, the gateway and an external ping target. A driver that omits failed
transmission counters cannot supply enough evidence for a trial.

1. Build a reviewed archive with `bash scripts/build-pyz.sh`. Update the
   worker, collector and hub to 0.24.1 or later for return status on **Wi-Fi**. Copy
   `dist/smokemon.pyz`, `scripts/install-band.sh` and the two
   `deploy/systemd/smokemon-band.*` files to the node, preserving the layout.
2. Preview the local measurements as the collector account. The following
   command uses the default enrolled node paths and intervals. The preview
   reads SQLite only, so it does not check radio availability or cooldown.

   ```bash
   sudo -u smokemon-node env SMOKEMON_DB=/var/lib/smokemon-node/node.db \
     SMOKEMON_NODE="$(sudo sed -n 's/^SMOKEMON_NODE=//p' /etc/smokemon-node.env)" \
     /usr/bin/python3 -IB /usr/local/lib/smokemon-node.pyz band plan
   ```

3. From the directory containing the copied files, install or refresh the
   worker. The timer evaluates local heartbeats approximately every two minutes.

   ```bash
   sudo bash scripts/install-band.sh dist/smokemon.pyz
   systemctl status smokemon-band.timer
   journalctl -u smokemon-band.service -n 25
   ```

Starting a trial requires at least 30 minutes of consecutive degraded
reports on the same active radio, AP and route. The aggregate and every
report must qualify. One good report resets the streak. At the default
interval this takes six five-minute reports. Custom heartbeat intervals
from 60 to 600 seconds use at least three reports.
Typical triggers are at least 1% Internet loss with local loss
or radio errors, or a median RTT of at least 80 ms with frequent late
gateway replies or radio errors. Filtered gateways provide no loss evidence.
Before switching, the node verifies hub contact and a fresh candidate with
at least −75 dBm. It never saves credentials or disables the other profile.

The worker allows 45 seconds for association and hub contact, excludes the
changeover interval and compares at least 15 minutes on the new band
(at least three full reports). It keeps a meaningful
improvement in Internet loss, RTT or failures per 100 TX packets only if
the other measurements remain within tolerance. A failed trial restores the
original priorities. Recovery also runs on service exit and before a new
check using a local ticket in `/var/lib/smokemon-band/`. If still on fallback,
the worker looks for a fresh preferred candidate and asks the supplicant
to reassociate once. Success requires the actual preferred profile and
frequency, original priorities, route and hub contact. If a return from
working fallback connects to the preferred radio but loses the hub, the
worker tries the previous link once. It temporarily swaps priorities for
that rescue and restores them even if the worker is interrupted.
If the hub is reachable only on fallback, **On fallback** preserves the verdict and
allows a retry on that pair after an hour, even if the link has improved.
A failed preflight waits one hour. A successful return or completed trial
waits six hours before another trial.

The Wi-Fi detail view shows the latest decision and comparison during the
cooldown. To stop new trials, run `sudo systemctl disable --now smokemon-band.timer`.
To interrupt an active trial and run its recovery, also stop
`smokemon-band.service`. A successful choice remains in memory until the
supplicant reloads its saved configuration or the node reboots.

## Fan-out to several hubs

Set `SMOKEMON_HUB_URLS` to a semicolon-separated list of `/ingest` URLs. For
different credentials, align `SMOKEMON_HUB_SECRETS` with that list. An empty
slot uses the shared `SMOKEMON_HUB_SECRET`. After editing the environment,
reload the node service. Delivery to each hub has an independent cursor.
An old local row can expire once **at least one** hub acknowledges it. A hub
offline longer than the retention window can therefore miss history.

# Configuration

Standard installations read `/etc/smokemon.env`. Nodes enrolled with the web
installer read `/etc/smokemon-node.env` (earlier installs use `/etc/smokemon-desk.env`).
Restart the corresponding service after changes.
A node reload also picks up changes to hub URLs and credentials. Where the
installer uses different values, defaults below refer to running the modules
directly from a checkout.

From 0.22, Linux nodes include extra sensor readings in heartbeats and
diagnostic snapshots in relevant incidents. Process snapshots include names,
PIDs, CPU use and resident memory. Command arguments and environment variables
stay on the node. To disable any category, set its switch below to `0` in
the node's environment file and restart `smokemon-node.service` for enrolled
nodes (`smokemon-desk.service` on earlier installs) or `smokemon.service` for
standard installations. Existing records follow
the [retention policy](docs/storage.md).

<details markdown="1">
<summary><b>All SMOKEMON_* environment variables</b> (click to expand)</summary>

```text
general
  SMOKEMON_DB              local SQLite DB        (default <home>/smokemon/data/smokemon.db)
  SMOKEMON_NODE            globally unique node name (default hostname)
  SMOKEMON_SITE            site label shared among related nodes (optional, 80 characters)
  SMOKEMON_APP_CHECKS_FILE optional path to the application checks JSON file
  SMOKEMON_APP_INTERVAL    seconds per application check (default 30, minimum 5)
  SMOKEMON_ENV_FILE        config file `smoke hub` reads/writes (default /etc/smokemon.env)

ping and network probes
  SMOKEMON_TARGETS         comma-sep ping targets (default 1.1.1.1,gw). the token gw
                           (or gateway/auto) follows the route on each probe cycle.
                           A missing requested gateway marks coverage incomplete.
                           the token hop (or isp) also measures the first router past
                           the gateway, usually the ISP's edge, found with one TTL-2
                           ping every 30 minutes (needs the system ping). It is
                           context only: it never opens incidents, a silent router is
                           not a coverage gap, and it lets the dashboard and diagnosis
                           tell "past your ISP" from "at your ISP's edge". IPv4 only.
  SMOKEMON_GATEWAY         explicit first hop for gw and incident evidence (optional)
  SMOKEMON_INTERVAL        seconds/cycle          (default 10)
  SMOKEMON_COUNT           pings/cycle/target     (default 20)
  SMOKEMON_PERIOD          ms between pings       (default 50)
  SMOKEMON_PING_TIMEOUT_MS reply deadline in ms   (default 500)
  SMOKEMON_PING_LATE_MS    late above this RTT    (default 50, below timeout)
  SMOKEMON_FPING           fping path             (fallback: PATH lookup)

Wi-Fi and host probes
  SMOKEMON_PROBE_INTERVAL  seconds/detector sweep (default 60)
  SMOKEMON_WIFI            1/0 enable WiFi probe  (default 1)
  SMOKEMON_WIFI_INTERVAL   seconds/radio sample   (default 10, minimum 1)
  SMOKEMON_HOST_INTERVAL   seconds/sample         (default 30)
  SMOKEMON_HARDWARE        extra sensors in heartbeats and host incidents (default 1)
  SMOKEMON_INCIDENT_PROCESSES  top processes during resource incidents    (default 1)
  SMOKEMON_INCIDENT_NETWORK    network and radio incident snapshots       (default 1)
  SMOKEMON_THROTTLE_TEMP   degC throttle ceiling; detect.RULES derives host.temp's trip/clear
                           from it, so a different SoC moves both by moving this one number
                           (default 80)

detection — signal registry, baseline, rules and incidents
  ** every var below is specified in full in docs/detector-spec.md — defaults only here **
  SMOKEMON_SIGNAL_MAX      max distinct signals held in memory            (default 48)
  SMOKEMON_SIGNAL_RING     samples kept per signal                        (default 64)
  SMOKEMON_SIGNAL_STALE_S  silent-signal timeout -> incident becomes unknown (default 600)
  SMOKEMON_BASELINE_TAU_S  EWMA decay, wall-clock seconds                 (default 86400)
  SMOKEMON_BASELINE_GATE_Z winsorising threshold                          (default 4.0)
  SMOKEMON_BASELINE_MAX_N  warmup counter saturation                      (default 100000)
  SMOKEMON_BASELINE_FLUSH_S  seconds between baseline flushes to disk     (default 900)
  SMOKEMON_RULES           sparse per-field rule overrides; example:
                             SMOKEMON_RULES='ping.loss:trip=15,for_s=30;host.temp:trip=75'
  SMOKEMON_INCIDENT_PRE    pre-incident evidence samples kept             (default 6)
  SMOKEMON_INCIDENT_POST   recovery-tail samples kept                     (default 3)
  SMOKEMON_INCIDENT_DURING_MAX       max mid-incident samples             (default 24)
  SMOKEMON_INCIDENT_DURING_HEAD      samples at native cadence first      (default 6)
  SMOKEMON_INCIDENT_DURING_STEP0     first back-off step, seconds         (default 60)
  SMOKEMON_INCIDENT_DURING_GROWTH    back-off growth factor               (default 2.0)
  SMOKEMON_INCIDENT_DURING_STEP_MAX  back-off ceiling, seconds            (default 3600)
  SMOKEMON_INCIDENT_MAX_OPEN         concurrent incidents kept in full    (default 16)
  SMOKEMON_INCIDENT_MAX_OPEN_S       persistent checkpoint or expiry     (default 86400)
  SMOKEMON_INCIDENT_REOPEN_WINDOW_S  re-trip continues the same uid       (default 900)
  SMOKEMON_DETECT_DRYRUN   1 = log proposed incidents without saving them (default 0).
                           Heartbeats and other working state still reach disk.
  SMOKEMON_HEARTBEAT_INTERVAL  seconds/row (default 300 -> 288 rows/day)

alerting
  SMOKEMON_NOTIFY_URL      ntfy / slack / discord / webhook URL (independent of dashboard rules)
  SMOKEMON_NOTIFY_KIND     ntfy|slack|discord|generic ("" = auto-detect from host)
  SMOKEMON_NOTIFY_MIN_SEVERITY  1 info, 2 warn (default), 3 error, 4 crit

ship (push to one or more hubs)
  SMOKEMON_HUB_URL         hub /ingest URL        (unset -> ship no-ops)
  SMOKEMON_HUB_URLS        ; separated list of /ingest URLs for fan-out (supersedes HUB_URL)
  SMOKEMON_HUB_SECRET      shared secret          (default changeme - CHANGE)
  SMOKEMON_HUB_SECRETS     ; separated per-hub secrets, positional; empty slot = HUB_SECRET
  SMOKEMON_HUB_INSECURE    1 = allow plaintext on a trusted network (default 0).
                           By default, use HTTPS, loopback or a literal Tailscale address.
  SMOKEMON_SHIP_BATCH      max rows/batch/table   (default 2000)
  SMOKEMON_SHIP_INTERVAL   normal shipping interval in seconds (default 60).
                           The agent checks for elevated events every 10 seconds.
                           In the standalone ship module, 0 means drain once.
  SMOKEMON_SHIP_EXCLUDE    comma-sep tables to NOT ship (still collected, kept node-local)
  SMOKEMON_SHIP_INCLUDE    comma-sep tables to force-ship even if excluded by default

retention
  SMOKEMON_RETENTION_DAYS      local node retention (default 14 days, 0 disables pruning)
  SMOKEMON_PRUNE_INTERVAL      node sweep interval (default 86400 seconds)
  SMOKEMON_PRUNE_VACUUM        standalone prune module only, 1 also runs VACUUM (default 0)
  SMOKEMON_HUB_RETENTION_DAYS  raw hub data (fresh install 90, unset or 0 disables raw pruning)
  SMOKEMON_HUB_PRUNE_BATCH     maximum rows inspected per table per pass (default 1000)
  SMOKEMON_HUB_PRUNE_INTERVAL  hub sweep interval in seconds (default 60, minimum 5)

footprint governor (node, opt-in)
  SMOKEMON_MAX_RSS_MB      this process's RSS ceiling in MB (0 = disabled, the default)
  SMOKEMON_MAX_DB_MB       node DB (+WAL) size ceiling in MB (0 = disabled)
                           over budget -> sheds logexcerpt, then inventory, for that cycle and
                           logs a throttled event. ping/net/host/heartbeat and the detector
                           sweep are never shed: a node under pressure is exactly when you
                           need it to still be watching.

inventory (device facts, auto, delta-coded; near-zero steady-state cost)
  SMOKEMON_INVENTORY       0 = disable (default on); emits a device_facts row only on change
  SMOKEMON_INVENTORY_INTERVAL  scan seconds (default 3600)

log excerpts (opt-in, OFF by default; capped+redacted tail, never a stream)
  SMOKEMON_LOGEXCERPT      1 = enable shipping a tail of LOGEXCERPT_PATHS on warn/error events
  SMOKEMON_LOGEXCERPT_PATHS  comma-sep files to tail
  SMOKEMON_LOGEXCERPT_INTERVAL  seconds/cycle     (default 60)
  SMOKEMON_LOGEXCERPT_MAX_BYTES  per-excerpt hard cap (default 16 KiB)
  SMOKEMON_LOGEXCERPT_ALWAYS  1 = capture every cycle regardless of events (testing)

hub (smokemon.hub)
  SMOKEMON_HUB_DB          hub DB path            (default <home>/smokemon/data/smokemon-hub.db)
  SMOKEMON_HUB_BIND        listen address (module default 0.0.0.0, set a private interface)
  SMOKEMON_PUBLIC_URL      base URL for incident links in alerts (optional)
  SMOKEMON_ENROLL_ARCHIVE  absolute .pyz path to enable group enrollment (off by default)
  SMOKEMON_WEB_INVITE_ORIGINS  exact HTTP origins for enrollment and device access, comma separated (default empty)
  SMOKEMON_INVITE_ADMINS   direct Tailscale IPv4 addresses for issuing codes, comma separated (unset allows all dashboard peers, empty means CLI only)
  SMOKEMON_UPDATE_ADMINS   direct Tailscale IPv4 addresses for fleet updates and site edits (default empty)
  SMOKEMON_UPDATE_LEGACY   shared-key node=source-ip pairs, comma separated (default empty)
  SMOKEMON_OPERATOR_TOKEN  optional operator credential managed outside the dashboard
  SMOKEMON_OPERATOR_ADMINS direct Tailscale IPv4 devices for dashboard token setup (default empty)
  SMOKEMON_OPERATOR_DIRECT admin device addresses allowed to operate without a token (default empty)
  SMOKEMON_HUB_PORT        port                   (default 8765)
  SMOKEMON_HUB_SECRET      shared secret          (must match the nodes)
  SMOKEMON_HUB_MAX_BODY    max POST bytes         (default 64 MiB)
  SMOKEMON_HUB_CACHE_TTL_S default aggregate response lifetime in seconds (20, 0 disables response and Wi-Fi ranking caches)

hub notification settings
  SMOKEMON_NOTIFY_PRIVATE_ORIGINS  comma-separated exact origins for private webhooks (default empty)
  SMOKEMON_SMTP_HOST       SMTP relay for email integrations
  SMOKEMON_SMTP_PORT       587 by default, 465 for implicit TLS
  SMOKEMON_SMTP_FROM       sender address
  SMOKEMON_SMTP_USER       optional SMTP login
  SMOKEMON_SMTP_PASSWORD   optional SMTP password

hub alert delivery
  SMOKEMON_ALERT_TRACK     0 = skip tracking when there are no active delivery routes
  SMOKEMON_ALERT_EVAL_INTERVAL  seconds between passes (default 60)
  SMOKEMON_ALERT_RENOTIFY_S  re-page a still-firing alert after this many seconds (default 1800)
  SMOKEMON_ALERT_NOTIFY_RESOLVED  1 = also page when an alert clears (default 1)
  SMOKEMON_ALERT_MUTE      semicolon-separated alert key globs (incident UID, silent:NODE,
                           coverage:NODE). Muting suppresses notification delivery.
```

</details>

---

# The CLI

Run as `smoke <sub>` (installed by `install.sh`) or `python -m smokemon.cli <sub>` with `PYTHONPATH` set to the repo. The default sub is `status`, so bare `smoke` works.

Incident views prefer a local hub database if one exists. Select a different
database with `--db` or read a running hub with `--hub-url`. The incident list
includes open and unknown incidents even if they started before the selected
history window.

```text
smoke doctor                check heartbeat, probe coverage and delivery
smoke storage               inspect database size, reusable pages and retention
smoke storage --tables      attribute disk use to local tables and indexes
smoke storage --check       run a local read-only SQLite quick check
```

See [Storage, upgrades and recovery](docs/storage.md) before running offline
compaction. It requires an explicit database path.

**Incidents — the primary surface**

```text
smoke incidents      what broke, where, when, and whether it is still broken
  --db PATH          default: the hub DB if present, else the node DB
  --hub-url URL      read /api over HTTP instead (e.g. http://HUB:8765)
  --hours N (24) · --node NAME · --no-color
  --scope active|history|all · --offset N (pages of 200)

smoke incident UID   one incident in full: its transitions, the pre/during/post
                     evidence samples, and any log excerpt linked to it
  --db PATH · --hub-url URL · --no-color
```

**Fleet views — every node at once (the terminal twin of `GET /`)**

```text
smoke fleet             worst-first, one line/node: state · liveness · open incidents
smoke fleet live        same, repainting in place;  --refresh N (5) · --bell
smoke fleet --heatmap   node × hour incident-density grid over --hours (default 168)
  --db PATH             hub DB (default SMOKEMON_HUB_DB) — no --node needed
  --hub-url URL         read the hub's /api over HTTP; no DB file access required
```

**Text summaries**

```text
smoke status      one-line health summary: what is open now + heartbeat age
smoke digest      window summary: counts by severity, longest incidents, slow trends
                  --notify -> push qualifying incidents to SMOKEMON_NOTIFY_URL
```

**Collector footprint**

```text
smoke footprint   rows produced, estimated rows/day, SQLite bytes/day, and the
                  current shipper JSON+gzip bytes/day estimate
  --db PATH · --hours N (24) · --limit N (8)
```

**Node config**

```text
smoke hub           show where this node ships + hub reachability
sudo smoke hub URL  write a destination to /etc/smokemon.env
sudo smoke hub A B  configure multiple destinations
sudo systemctl reload smokemon    apply the new destinations
```

Shared time/scope flags on `status` / `digest` / `footprint`: `--db PATH`, `--hours N` | `--minutes N` | `--since ISO --until ISO` (default last 6h), and `--node NAME` — **required** on a hub DB, where every node's rows are mixed.

**Daemons** (systemd, or by hand with `PYTHONPATH=repo`):

```text
python -m smokemon.collect   run the complete node agent
python -m smokemon.ship      ship deltas (set SMOKEMON_SHIP_INTERVAL=0 for one pass)
python -m smokemon.prune     delete shipped+expired rows, shrink the WAL
python -m smokemon.hub       ingest + read API + dashboard
python -m smokemon.notify    alert on the last hour's incidents (for a timer)
```

---

# Alert rules and integrations

Configure notifications on the hub. Nodes need no credentials or software changes.
Set `SMOKEMON_PUBLIC_URL` to the base address operators use for incident and node links.

## Direct operator access

To operate the dashboard without a token from a trusted Mac, put its
Tailscale IPv4 address in both `SMOKEMON_OPERATOR_ADMINS` and
`SMOKEMON_OPERATOR_DIRECT`. Add the exact HTTP origin
you open in the browser, including the port. This example uses a hub at
`100.80.90.10` and a Mac at `100.80.90.11`. Substitute your own addresses
in the hub service environment and restart `smokemon-hub.service`.

```text
SMOKEMON_WEB_INVITE_ORIGINS=http://monitor:8765,http://100.80.90.10:8765
SMOKEMON_INVITE_ADMINS=100.80.90.11
SMOKEMON_OPERATOR_ADMINS=100.80.90.11
SMOKEMON_OPERATOR_DIRECT=100.80.90.11
```

Connect directly over Tailscale using one of the listed origins. You can
manage integrations and rules, acknowledge incidents and schedule maintenance
even with the operator token disabled. To keep token management but require
a token for those actions, omit `SMOKEMON_OPERATOR_DIRECT`.

Only list dedicated single-user devices. Anyone using one inherits its
permissions. Never list a proxy. The example also limits [installation codes](#add-linux-nodes-using-a-group-code)
to this Mac. Set `SMOKEMON_INVITE_ADMINS=` to keep that action on the hub CLI.

## Optional operator token

For other devices or API clients, open **Integrations** or **Alerts** on
an administrator device. Select **API token → Create token**. Devices listed
only in `SMOKEMON_OPERATOR_ADMINS` show **Create operator token** or
**Manage token** instead. Choose **Copy token**, save it in a password
manager and select **Done**. The hub shows it once for up to one minute.

Replacing or disabling a token revokes it immediately. Direct device access
and existing notification delivery continue. To revoke a device's permissions,
remove its address from both lists and restart the hub.

Alternatively, set `SMOKEMON_OPERATOR_TOKEN` in the service environment and
restart the hub. This takes precedence over a dashboard token and locks
token management in the dashboard. Other devices need HTTPS or loopback
for token entry.

## Create an alert rule

1. Choose **Integrations → Add integration**. For Slack, create an
   [incoming webhook](https://docs.slack.dev/messaging/sending-messages-using-incoming-webhooks/)
   for the channel, give the destination a recognisable name and paste its URL.
   Use one integration per channel. The hub sends Slack Block Kit messages.
2. Select **Send test** and confirm. This sends a real
   test to the saved destination, even when disabled. It creates no Smokemon
   incident. Check **Delivery history** for acceptance or failure. Slack
   tests use a fictional store and node to demonstrate the alert layout.
3. Open **Alerts → Add rule**. Choose **Node offline** for missing heartbeats
   (`contact`) or **Site outage** for two or more nodes offline at the same
   site. Other presets include **Weak Wi-Fi**, **Unstable Wi-Fi**,
   **High packet loss** and **High latency**.
4. Choose the signal, site, node and minimum duration from the dropdowns.
   Selecting a site narrows the node list. Open **Advanced filters** to set
   severity, minimum nodes per site, target and recorded peak. Choose a
   target from recent incidents or use a custom pattern such as `store-*`.
5. In **Delivery hours**, choose all day, weekday office hours, daily store
   hours, nights or **Custom hours**. Check the time zone. If exactly
   one dashboard integration is enabled, new rules preselect it in **Send to**.
6. Choose **Preview 7 days** to check matches without saving or sending.
   Select **Create rule** to save. Leave **Rule enabled** unchecked for a draft.
   On devices that prompt for a token, enter it again after previewing.

Slack alerts from the hub use Swedish labels. The headline identifies the
problem and the first row shows the store (**Butik**) and node (**Nod**).
**Pågått i** shows the duration at delivery. **Varade i** shows how long
the problem lasted when recovery was confirmed. Measurements include the
recorded worst value and the detector threshold when available. Set
`SMOKEMON_PUBLIC_URL` to link directly to the incident or node. During a
shared outage, each affected node has its own duration and link.

| Service | Destination |
| --- | --- |
| Slack, Discord | Incoming webhook URL |
| Microsoft Teams | [Workflow webhook](https://learn.microsoft.com/en-us/connectors/teams#when-a-teams-webhook-request-is-received) accepting Adaptive Cards and URL-based access |
| ntfy | Topic URL |
| JSON webhook | URL that accepts a JSON POST with `source`, `title` and `body` |
| Telegram | [Bot token and chat ID or @channel](https://core.telegram.org/bots/api#sendmessage) |
| Email | One recipient address. Configure the hub SMTP relay and sender above. Port 465 uses implicit TLS and other ports require STARTTLS. |
| PagerDuty | [Events API v2 integration key](https://docs.pagerduty.com/developer/send-alert-event). Each alert has its own deduplication key. The test sends a resolve event with a separate test key. |

Dashboard webhooks use HTTPS and public addresses by default. For a private
receiver, allow its exact origin, including any explicit port, in
`SMOKEMON_NOTIFY_PRIVATE_ORIGINS`. For example, set it to
`https://notify.internal:8443`. Only ntfy and generic webhooks accept explicitly
allowed HTTP origins. Use HTTPS for secrets. Redirects are rejected.
Back up the private `<hub database>.secrets/` directory along with the hub
configuration. Never put secrets in names or rule fields, which are visible
to readers. Leave credential fields blank when editing to keep the current
destination. Replacing it resets delivery for that integration.

## How routing works

- Integrations created in the dashboard receive automatic notifications only
  through enabled rules. An existing `SMOKEMON_NOTIFY_URL` continues to run
  independently, with its own severity threshold. Avoid configuring the same
  URL twice when moving to rules. CLI digests keep using the environment URL.
- Blank filters match all. Site, node, signal and target use case-sensitive
  patterns such as `store-*` or `app.*`. The target is the measured entity,
  for example `wan` or a mount point. Use `contact` for a missing heartbeat
  and `coverage` for incomplete checks. Both use the site as their target.
- Rules filter existing incidents. A peak filter compares the worst recorded
  value in the signal's units. Minimum age measures time since opening,
  independent of how long the peak lasted. The node detector still determines
  when a fault exists. The site minimum counts distinct matching nodes with
  concurrent faults after muting, acknowledgement and maintenance. Nodes
  without a site label are counted separately.
- Times use the rule's IANA time zone. The end is exclusive. Equal times span
  24 hours. An overnight window starts on the selected weekday. An open fault
  can first notify when a window starts. Confirmed recoveries go only to
  destinations that accepted the opening and have an applicable enabled rule.
  A recovery outside delivery hours waits for the next window. Silence or an
  expired detector never confirms recovery.
- Matching rules share one delivery per alert and destination. The hub groups
  related symptoms and tracks retries separately for each destination.
  Failures back off from 30 seconds up to 30 minutes, checked on each alert
  pass. The environment route retries on the next pass. After a restart, the
  hub rechecks pending work against current conditions. A crash between remote
  acceptance and the local receipt can cause a repeat.
- Preview estimates which occurrences met the filters, including overlapping
  nodes, using retained incidents and heartbeat gaps, current site labels and
  recorded peaks. It excludes operational suppression, polling cadence and
  delivery attempts. The result shows the latest 50 matches, with a warning
  if the scan reaches 5,000 incidents or 100,000 in-window heartbeats.
- The hub supports 64 dashboard destinations and 128 rules. It keeps the last
  1,000 delivery attempts and displays the latest 100. Remove a destination
  from its rules before deleting it.

# The hub API

The hub listens on 8765/tcp. Writes go to `POST /ingest` with the `X-Smokemon-Key` header. Restrict read access at the network or proxy layer.

| Endpoint | What |
|---|---|
| `GET /` | fleet dashboard (a static HTML asset) |
| `GET /health` | `{"ok": true, ...}` |
| `GET /metrics` | prometheus / openmetrics |
| `GET /api/wifi` | Wi-Fi fleet and 24-hour site ranking. Add `?node=NAME&hours=168` for one node's history (24, 168 or 720 hours). |
| `GET /api/hardware` | Latest sensor readings, report time and available inventory per node |
| `POST /api/sites` | Save site assignments from an authorized dashboard. Send `changes` with `node`, `site` and the last seen `site_revision` as `revision`. A stale revision rejects the whole batch with 409. |
| `GET /api/alerts` | Tracked alerts, delivery status and maintenance windows |
| `GET /api/integrations` | Public destination metadata, rules and delivery history |
| `POST /api/operator-token` | Devices in `SMOKEMON_OPERATOR_ADMINS` can create, replace or disable the dashboard credential. |
| `POST /api/actions` | Incident notes, acknowledgement and maintenance windows |
| `POST /api/integrations` | Operator actions `save`, `enabled`, `delete`, `test` |
| `POST /api/alert-rules` | Operator actions `save`, `enabled`, `delete`, `preview` |
| `GET /api/*` | `overview` `storage` `trends` `nodes` `fleet` `incidents` `incident` `density` `logs` `inventory` `hub-health` `cost` `ingest-rate` |

Use `/api/incident?uid=UID` for detail including diagnostic snapshots and
`/api/trends?node=NAME&hours=8760` for up to a year of heartbeat summaries.
Both endpoints and `/api/hardware` accept `at=UNIX_SECONDS` for replay.
The incident feed accepts `scope=active`, `scope=history`
or `scope=all` and applies `limit` and `offset` within the chosen scope.

Use the same severity threshold on the hub and in digest notifications.
The digest formerly used 1 for warnings, 2 for errors and 3 for critical
incidents. To preserve those digest filters, choose 2, 3 or 4 respectively.
The hub's existing 1 to 4 scale is unchanged. Review this shared setting
before enabling either delivery path.

Operator actions are disabled by default. API clients use
`Authorization: Bearer TOKEN` with an [operator token](#optional-operator-token)
over a trusted encrypted connection. [Direct dashboard access](#direct-operator-access)
applies only to JSON posts to the exact paths `/api/actions`, `/api/integrations`
and `/api/alert-rules`. The hub checks the device, host and matching origin.
The dashboard sends `X-Smokemon-Action: operator` and omits `Authorization`.
The hub rejects requests that combine these methods.

An incident UID supports `ack`, `unack`, `comment`
and `cause` actions. A `maintenance` action takes a node name and up to 10,080
minutes, and optionally `starts_at` (unix seconds, up to 30 days ahead) to schedule
the window instead of starting it now. A window that starts now replaces the
node's running window. Zero minutes ends it. `maintenance_cancel` with a `window`
id removes a running or scheduled window. Running and scheduled windows are listed
by `GET /api/alerts`. Operator notes are visible to dashboard readers.
Acknowledgement and maintenance suppress paging while the original measurements
and incident history remain available. Paging resumes if a fault is still open
when the window ends.

`GET /api/overview?at=UNIX_SECONDS` returns the overview as the hub saw it at that
moment, rebuilt from the transition log and heartbeats (up to the longest history
window). The dashboard uses it for its replay strip.

`GET /api/replay-marks` returns the node, signal, opening time and severity
rank for the first 200 incidents in the 24-hour feed. Open an incident to
load its complete sequence of transitions and evidence.

The hub uses separate read-only SQLite connections for the live overview,
Wi-Fi ranking and other queries. It keeps live summaries for three seconds
and Wi-Fi responses for 30 seconds. On startup it builds the last day of
Wi-Fi totals in the background. Subsequent requests reuse complete half-hour
totals and recalculate changed intervals and the two edges of the window.
Set `SMOKEMON_HUB_CACHE_TTL_S=0` to disable those caches for troubleshooting.
Dashboard scripts and styles use content-versioned URLs. Restart the hub
after replacing them. Each request still checks operator permissions.

If the secret is still the default `changeme`, the hub logs a warning at startup and refuses ingest.

> [!NOTE]
> `/metrics` exports liveness, open-incident counts, heartbeat age and orphan-sample count — there are no per-signal gauges. The node no longer ships a time series, and synthesising one here from incident windows would export a chart made only of the bad moments.

---

# What reaches disk

Six tables travel from node to hub. The hub deduplicates each row by node,
database generation and source ID.

| Table | Contents |
| --- | --- |
| `incidents` | Append-only transitions, selected updates, thresholds, severity, baseline and optional diagnostic snapshots |
| `incident_samples` | Bounded before, during, recovery and same-cycle context samples |
| `heartbeats` | Agent liveness, site, coverage, slow trends and optional sensor readings |
| `ext_events` | Probe failures, recoveries and other changes |
| `device_facts` | Inventory changes |
| `log_excerpts` | Optional capped, redacted log tails |

The node also stores local detector state and delivery cursors. The hub maintains
a current-state index, KPI summaries, delivery receipts, ingest accounting and operator records.
SQLite reuses freed pages inside the file. The file can stay large after a sweep.
See [Storage, upgrades and recovery](docs/storage.md) for measurements and cleanup.

# Operating it

```text
systemctl status smokemon               node service
systemctl status smokemon-hub           hub service
journalctl -u smokemon -f               node logs
sudo systemctl reload smokemon          reread hub destinations and credentials
sudo systemctl restart smokemon         apply other node settings
sudo systemctl restart smokemon-hub     apply hub settings
```

| Symptom | First check |
| --- | --- |
| No ping observations | Check `fping` and the agent journal. The node service requests `CAP_NET_RAW`. |
| No Wi-Fi readings | Check that `iw dev` lists the interface and the service account can run `iw dev IFACE link`. Some drivers omit packet counters. Verify that `SMOKEMON_WIFI` is enabled. |
| No heartbeat | Run `sudo -u smokemon smoke doctor` on the node, then check its journal. |
| Unknown incident | Inspect the last heartbeat and probe faults. Recovery is unconfirmed. |
| No hub acknowledgement | Check the transport, destination, credentials and hub journal. |
| Database growth | Inspect `smoke storage`, delivery backlog, free space and the retention policy. |

# Uninstall

Disable the installed role and remove its generated files. Keep the database,
credentials and application configuration for recovery.

```bash
# Node
sudo systemctl disable --now smokemon.service
sudo unlink /etc/systemd/system/smokemon.service

# Hub
sudo systemctl disable --now smokemon-hub.service
sudo unlink /etc/systemd/system/smokemon-hub.service
sudo unlink /usr/local/bin/smokemon-fleet
sudo unlink /usr/local/lib/smokemon-install.sh

# After the last role on this machine has been removed
sudo unlink /usr/local/bin/smoke
sudo unlink /usr/local/lib/smokemon.pyz
sudo systemctl daemon-reload
```
