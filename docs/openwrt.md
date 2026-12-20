# Lightweight OpenWrt node

The router samples every 60 seconds. Its procd service sends one compact JSON
line over the existing SSH service on the hub host. The router needs ucode
with fs and ubus, jsonfilter, BusyBox ping, awk, nslookup and Dropbear dbclient.
The tested device is a TP-Link Archer C7 v2 running OpenWrt 25.12.5.

The hub host runs a restricted submission program and a separate receiver.
The receiver uses the regular Smokemon detector, shipper and retention code.
Only the receiver and hub need SQLite. The global ingestion key stays on the
hub host. This setup handles **one router per receiver**.

## Measurements

- CPU and WAN/LAN bit rates come from successive samples on the same boot.
  The first report, a reset counter and long gaps leave the affected rate blank.
  WAN and LAN count traffic at different interfaces. Do not sum them.
- The Wi-Fi tab shows the router as an access point. Each sample counts
  associated stations across local hostapd interfaces (`wifi_clients`), those
  with a valid signal reading (`wifi_measured`) and the subset below −75 dBm
  (`wifi_weak`). The mean and weakest readings (`wifi_rssi_dbm` and
  `wifi_rssi_min_dbm`) describe reception at the router. Both are blank when
  no signal is available. If a hostapd query fails, all five fields stay blank.
  Older probes report only the associated count and mean. The station table
  stays on the router, so individual clients cannot be tracked across samples.
  WAN ping measurements describe the router's upstream link. The ath10k
  temperature is the radio temperature.
- Load, available memory, connection tracking, link state and a DNS A query
  to the local resolver for `example.org` complete the system checks.
- Each cycle reads the WAN layer-3 device and default IPv4 gateway from
  `network.interface.wan` via ubus. Three ICMP requests to the configured target
  and three to that gateway bind to the same device with `ping -I`. An offline
  WAN leaves those measurements blank. On links without an IPv4 next hop only
  the target is probed. There is no fallback to another interface.
- On the tested BusyBox build, `-W` accepts whole seconds. A separate
  `ping -c 1 -W 1` per request gives each request a 1,000 ms reply timeout.
  Loss counts unanswered requests. Late replies took over 50 ms and arrived
  before timeout. Both percentages use the number sent. A missing summary,
  failed bind or failed send leaves that path unmeasured. The heartbeat RTT
  is the median of received target replies. The mean is available in
  `router_json.ping_rtt_mean_ms`. Earlier senders reported only the mean.
- Heartbeats include `ping_iface`, `ping_gateway`, `ping_timeout_ms`,
  `ping_late_ms`, `ping_loss_pct`, `ping_late_pct`, `ping_gateway_loss_pct`
  and `ping_gateway_late_pct`. Gateway loss and late replies provide context
  for target incidents. A gateway that ignores ICMP does not increase external loss.
- The receiver checks WAN, LAN, DNS, connection tracking, memory, packet loss,
  late replies, median RTT and average Wi-Fi signal. Sustained failures use standard incident handling.
  The hub marks stale reporters from the last successful measurement.

The router holds the sample in RAM only during delivery. An unreachable receiver
leaves a gap. After acceptance the receiver stores it on the hub host and retries
delivery to the hub. An SSH acknowledgement confirms the receiver commit.
Use the fleet view to verify hub delivery.

## Prepare a new installation

These instructions assume a Linux systemd hub with Python 3.10 or later and
OpenSSH. The example uses a hub archive at `/usr/local/lib/smokemon-hub.pyz` and
the existing secret in `/etc/smokemon-hub.env`. Adapt both paths in the service if
the installation uses other names. Back up the hub first. Build the archive from
the same checkout with `bash scripts/build-pyz.sh`, install it on the hub and
restart the hub service before starting the receiver. Nullable heartbeat columns are
added on startup. Older nodes can continue sending data. Upgrade the receiver
before deploying the new router scripts, as it rejects unrecognized fields.

1. Reserve stable LAN addresses. Verify both SSH host identities. Generate a
   dedicated Ed25519 key on the router as root. Keep the private key there.

    ```sh
    umask 077
    mkdir -p /etc/smokemon
    test ! -e /etc/smokemon/id_dropbear && dropbearkey -t ed25519 -f /etc/smokemon/id_dropbear
    dropbearkey -y -f /etc/smokemon/id_dropbear
    ```

2. Copy the verified hub host public key entries into the router's
   `/root/.ssh/known_hosts`, using the hub LAN address as the host field.
   Preserve existing entries. Collect host keys through a trusted connection.
   The service explicitly sets `HOME=/root` and requires host key checking.
3. On the hub host, run the following once as root from `deploy/openwrt`.
   Confirm both service account names are unused. The SSH login shell accepts
   only `submit` and forwards one line of at most 4096 bytes to a local socket.

    ```sh
    install -m 755 submit.py /usr/local/lib/smokemon-openwrt-submit
    useradd --system --user-group --home-dir /var/lib/smoke-openwrt --no-create-home --shell /usr/local/lib/smokemon-openwrt-submit smoke-openwrt
    useradd --system --user-group --home-dir /var/lib/smokemon-openwrt --no-create-home --shell /usr/sbin/nologin smokemon-openwrt
    install -d -o root -g smoke-openwrt -m 750 /var/lib/smoke-openwrt /var/lib/smoke-openwrt/.ssh
    install -m 600 receiver.env.example /etc/smokemon-openwrt.env
    install -m 644 smokemon-openwrt.service /etc/systemd/system/
    ```

4. Install a **single** entry in `/var/lib/smoke-openwrt/.ssh/authorized_keys`,
   owned by root, group `smoke-openwrt`, mode 0640. Substitute the router's
   LAN source IP and the public key from step 1.

    ```text
    restrict,from="ROUTER_LAN_IP",command="submit" ssh-ed25519 ROUTER_PUBLIC_KEY smokemon-openwrt
    ```

5. Edit `/etc/smokemon-openwrt.env`. Set a unique node name, the site and
   the actual hub ingestion URL including `/ingest`. A hub bound only to its
   Tailscale address needs that address in the URL. Keep the key in the hub's
   existing environment file. Run `systemctl daemon-reload` and
   `systemctl enable --now smokemon-openwrt.service`.
6. Copy `probe.uc` and `sender.sh` to `/usr/lib/smokemon/` on the router and
   `smokemon.init` to `/etc/init.d/smokemon`. Set both shell scripts to mode
   0755. Configure the destination and an ICMP target on the router.

    ```sh
    test -e /etc/config/smokemon || touch /etc/config/smokemon
    uci set smokemon.main=smokemon
    uci set smokemon.main.desk='HUB_LAN_IP'
    uci set smokemon.main.target='1.1.1.1'
    uci commit smokemon
    /usr/lib/smokemon/sender.sh --sample
    /etc/init.d/smokemon enable
    /etc/init.d/smokemon start
    ```

    Keep the router key, configuration, pinned host keys and
    custom service files in the device's protected backup for firmware upgrades.

## Optional fleet updates

The **Update all nodes** button can also update the router's `sender.sh`
and `probe.uc`. The update service polls every two minutes over the same
outbound SSH connection settings as the sender. No inbound service is
required on the router. Enable this only if the pinned hub host is trusted
to supply code that will run as root on the router.

1. On the hub host, install the current `submit.py` as shown above. Build
   the hub with `scripts/build-pyz.sh` and install the archive as
   `/usr/local/lib/smokemon-hub.pyz` owned by root, mode 0755. Configure
   the hub's fleet updates and include the receiver's node name and
   **receiver source IP** in `SMOKEMON_UPDATE_LEGACY`. The receiver
   posts to the hub on the same host, so this is usually the hub's own
   Tailscale address. Use a literal Tailscale or loopback IPv4 address
   for `SMOKEMON_HUB_URL`. Restart the hub and receiver.
2. On the router, copy `deploy/openwrt/update.sh` to
   `/usr/lib/smokemon/update.sh` and `deploy/openwrt/update.init` to
   `/etc/init.d/smokemon-update`. Keep both files owned by root. Run

    ```sh
    chmod 755 /usr/lib/smokemon/update.sh /etc/init.d/smokemon-update
    /etc/init.d/smokemon-update enable
    /etc/init.d/smokemon-update start
    ```

3. Check **Sites & nodes** for the router's update status. The target
   digest is SHA-256 over `sender.sh` followed by `probe.uc`. Changes
   to Linux code alone leave the router current.

The receiver accepts a bounded update poll separately from a sample.
It supplies the configured node identity and never advances the heartbeat
on a poll. For a queued job, the restricted SSH program returns only the
two fixed files from the installed archive after checking the digest.
The updater checks the digest and tests the scripts before restarting
`smokemon`. A failed startup or an interrupted replacement restores the
previous pair. Pending results survive reboots and are retried after loss
of connectivity. Idle checks use RAM. The updater, procd services, SSH
configuration and router firmware remain outside this update process.

To opt out, stop and disable `smokemon-update` on the router. The original
sender can continue reporting independently.

## Verify and maintain

On the router, use `/etc/init.d/smokemon status` and `logread | grep -i smokemon`.
The sender logs delivery failures and recovery once per change. On the hub host,
check `systemctl status smokemon-openwrt` and `journalctl -u smokemon-openwrt`.
In the dashboard open **Sites & nodes**. Verify that at least two reports
arrive and that the WAN and LAN rates change. The router tile links to trends.

To remove the integration, stop and disable `smokemon` on the router, revoke
the dedicated SSH key on the hub host and disable the receiver with
`systemctl disable --now smokemon-openwrt`. Keep unrelated SSH host keys intact.
The hub retains existing history under its normal retention policy.
