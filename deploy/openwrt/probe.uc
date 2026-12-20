// One read-only sample. The receiver computes rates from successive counters.
import { dirname, glob, readfile } from 'fs';
import { connect } from 'ubus';

function text(path) {
    let value = readfile(path, 256);
    return value == null ? null : trim(value);
}

function counter(path) {
    let value = text(path);
    return value && match(value, /^[0-9]+$/) ? int(value, 10) : null;
}

function cpu(sample) {
    let line = split(text('/proc/stat') || '', '\n')[0];
    let fields = split(line, /\s+/);
    if (fields[0] != 'cpu' || length(fields) < 9)
        return;

    // guest and guest_nice are already included in user and nice.
    let total = 0, busy = 0;
    for (let i = 1; i <= 8; i++) {
        let n = int(fields[i], 10);
        total += n;
        if (i != 4 && i != 5) // idle, iowait
            busy += n;
    }
    sample.cpu_total_ticks = total;
    sample.cpu_busy_ticks = busy;
}

function network(bus, sample, name) {
    let iface = bus?.call('network.interface.' + name, 'status', {});
    let stats = iface?.l3_device
        ? bus.call('network.device', 'status', { name: iface.l3_device })?.statistics
        : null;
    sample[name + '_up'] = iface?.up;
    sample[name + '_rx_bytes'] = stats?.rx_bytes;
    sample[name + '_tx_bytes'] = stats?.tx_bytes;
    if (name != 'wan' || !iface?.up ||
        !match(iface.l3_device || '', /^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}$/))
        return;

    // Read the active layer-3 device on every cycle, including after DHCP
    // renewals. A point-to-point WAN may have no IPv4 next hop to ping.
    sample.ping_iface = iface.l3_device;
    let metric = null;
    for (let route in (iface.route || [])) {
        let next = route.nexthop;
        if (route.target != '0.0.0.0' || route.mask != 0 ||
            !next || next == '0.0.0.0' || length(iptoarr(next)) != 4)
            continue;
        let cost = route.metric || 0;
        if (metric == null || cost < metric) {
            metric = cost;
            sample.ping_gateway = next;
        }
    }
}

function wireless(bus, sample) {
    // Only export aggregates. The hostapd client table itself stays on the AP.
    let radios = 0, count = 0, signals = 0, sum = 0, weakest = null, weak = 0;
    for (let name in (bus?.list() || [])) {
        if (index(name, 'hostapd.') != 0)
            continue;
        let clients = bus.call(name, 'get_clients', {})?.clients;
        if (clients == null)
            return; // A partial count can look like clients disconnected.
        radios++;
        for (let client in values(clients)) {
            if (!client.assoc)
                continue;
            count++;
            if (client.signal < 0 && client.signal > -128) {
                sum += client.signal;
                signals++;
                if (weakest == null || client.signal < weakest)
                    weakest = client.signal;
                if (client.signal < -75)
                    weak++;
            }
        }
    }
    if (radios) {
        sample.wifi_clients = count;
        sample.wifi_measured = signals;
        sample.wifi_weak = weak;
        sample.wifi_rssi_min_dbm = weakest;
        sample.wifi_rssi_dbm = signals ? (1.0 * sum) / signals : null;
    }
}

function radio_temp() {
    let peak = null;
    for (let path in (glob('/sys/class/hwmon/*/temp*_input') || [])) {
        if (text(dirname(path) + '/name') != 'ath10k_hwmon')
            continue;
        let value = text(path);
        if (value && match(value, /^-?[0-9]+$/)) {
            let c = int(value, 10) / 1000.0;
            if (peak == null || c > peak)
                peak = c;
        }
    }
    return peak;
}

let bus = connect();
let board = bus?.call('system', 'board', {});
let release = board?.release;
let mem = readfile('/proc/meminfo', 1024) || '';
let available = match(mem, /MemAvailable:\s+([0-9]+)/);
let total = match(mem, /MemTotal:\s+([0-9]+)/);
let uptime = match(text('/proc/uptime') || '', /^([0-9]+)/);
let load = match(text('/proc/loadavg') || '', /^([0-9.]+)/);
let sample = {
    model: board?.model || text('/tmp/sysinfo/model'),
    os_release: release?.version ? (release.distribution || 'OpenWrt') + ' ' + release.version : null,
    boot_id: text('/proc/sys/kernel/random/boot_id'),
    uptime_s: uptime ? int(uptime[1], 10) : null,
    cpu_total_ticks: null,
    cpu_busy_ticks: null,
    ping_iface: null,
    ping_gateway: null,
    load1: load ? +load[1] : null,
    mem_available_kb: available ? int(available[1], 10) : null,
    mem_total_kb: total ? int(total[1], 10) : null,
    conntrack_count: counter('/proc/sys/net/netfilter/nf_conntrack_count'),
    conntrack_max: counter('/proc/sys/net/netfilter/nf_conntrack_max'),
    radio_temp_c: radio_temp(),
    wifi_clients: null,
    wifi_measured: null,
    wifi_weak: null,
    wifi_rssi_min_dbm: null,
    wifi_rssi_dbm: null
};
cpu(sample);
network(bus, sample, 'wan');
network(bus, sample, 'lan');
wireless(bus, sample);
printf("%J\n", sample);
