#!/bin/sh
# One sample per minute. All work in progress stays in RAM, even during outages.
export LC_ALL=C
umask 077
desk=${SMOKEMON_DESK:-$(uci -q get smokemon.main.desk)}
target=${SMOKEMON_TARGET:-$(uci -q get smokemon.main.target)}
target=${target:-1.1.1.1}
if [ -z "$desk" ] && [ "${1:-}" != --sample ]; then
    echo "Missing smokemon.main.desk" >&2
    exit 2
fi
for host in "$desk" "$target"; do
    case "$host" in
        -*|*[!0-9A-Za-z._-]*) echo "Invalid host" >&2; exit 2 ;;
    esac
done

# OpenWrt's BusyBox may omit timeout. ucode's system() accepts a millisecond
# watchdog and an argv array, so it bounds even a stalled SSH handshake.
bounded() {
    ucode -e '
        let ms = int(shift(ARGV));
        let rc = system(ARGV, ms);
        exit(rc == null || rc < 0 ? 124 : rc);
    ' -- "$@"
}

# BusyBox -W only accepts whole seconds and applies after the last send.
# Use one request per process to give *each* request the reported timeout.
# A missing summary (bad bind, send error or watchdog) is a coverage gap.
ping_fields() {
    local iface dest prefix i reply rc
    iface=$1 dest=$2 prefix=$3
    {
        if [ -n "$iface" ] && [ -n "$dest" ]; then
            for i in 1 2 3; do
                reply=$(bounded 2500 ping -4 -I "$iface" -c 1 -W "$timeout_s" "$dest" 2>&1)
                rc=$?
                [ "$rc" -le 1 ] || continue
                case "$reply" in
                    *"ping: "*|*"Unreachable"*|*"unreachable"*|*"Time to live exceeded"*) continue ;;
                esac
                printf '%s\n' "$reply"
            done
        fi
    } | awk -v prefix="$prefix" -v late_ms="$late_ms" '
        /1 packets? transmitted, [01] packets? received,/ {
            sent++
            received += $4
        }
        /bytes from/ && !/DUP!/ {
            for (i = 1; i <= NF; i++) {
                if ($i !~ /^time=[0-9]+([.][0-9]+)?$/) continue
                sub(/^time=/, "", $i)
                ms = $i + 0
                total += ms
                if (ms > late_ms) late++
                # Insertion sort at most three timings to get the median.
                for (j = ++n; j > 1 && rtt[j-1] > ms; j--) rtt[j] = rtt[j-1]
                rtt[j] = ms
            }
        }
        END {
            loss = delayed = median = mean = "null"
            if (sent == 3) {
                loss = sprintf("%.4f", 100 * (sent - received) / sent)
                if (n + 0 == received + 0) {
                    delayed = sprintf("%.4f", 100 * late / sent)
                    if (n) {
                        median = n == 2 ? (rtt[1] + rtt[2]) / 2 : rtt[int((n + 1) / 2)]
                        mean = total / n
                    }
                }
            }
            printf "\"%sloss_pct\":%s,\"%slate_pct\":%s", prefix, loss, prefix, delayed
            if (prefix == "ping_")
                printf ",\"ping_rtt_ms\":%s,\"ping_rtt_mean_ms\":%s", median, mean
        }
    '
}

sample() {
    body=$(bounded 6000 ucode /usr/lib/smokemon/probe.uc) || return 1
    case "$body" in
        '{'*'}') ;;
        *) return 1 ;;
    esac
    iface=$(printf '%s\n' "$body" | jsonfilter -e '@.ping_iface')
    gateway=$(printf '%s\n' "$body" | jsonfilter -e '@.ping_gateway')
    timeout_s=1
    late_ms=50
    metrics=$(ping_fields "$iface" "$target" ping_) || return 1
    gateway_metrics=$(ping_fields "$iface" "$gateway" ping_gateway_) || return 1
    dns=null
    if command -v nslookup >/dev/null; then
        dns=false
        # Skip the DNS server address at the head of nslookup's output.
        if bounded 5000 nslookup -type=A example.org 127.0.0.1 2>/dev/null |
            awk '/^Name:/ { answer=1 } answer && /^Address/ { ok=1 } END { exit !ok }'
        then
            dns=true
        fi
    fi
    printf '%s,%s,%s,"ping_timeout_ms":%s,"ping_late_ms":%s,"dns_ok":%s}\n' \
        "${body%\}}" "$metrics" "$gateway_metrics" "$((timeout_s * 1000))" "$late_ms" "$dns"
}

submit() {
    reply=$(printf '%s\n' "$1" | bounded 10000 dbclient -T -I 8 \
        -o BatchMode=yes -o StrictHostKeyChecking=yes -o PasswordAuthentication=no \
        -i /etc/smokemon/id_dropbear "smoke-openwrt@$desk" submit 2>/dev/null) || return 1
    [ "$reply" = OK ]
}

case "${1:-}" in
    --sample) sample; exit $? ;;
    --once) payload=$(sample) && submit "$payload" && echo OK; exit $? ;;
    '') ;;
    *) echo "Usage: sender.sh [--sample | --once]" >&2; exit 2 ;;
esac

trap 'if [ -n "$timer" ]; then kill "$timer" 2>/dev/null; fi; exit 0' TERM INT
failed=0
while :; do
    read -r start _ < /proc/uptime
    if payload=$(sample) && submit "$payload"; then
        if [ "$failed" = 1 ]; then echo "Smokemon delivery recovered" >&2; fi
        failed=0
    else
        if [ "$failed" = 0 ]; then echo "Smokemon sample or delivery failed" >&2; fi
        failed=1
    fi
    # A missing minute is preferable to presenting old data as current.
    read -r now _ < /proc/uptime
    delay=$((60 - (${now%.*} - ${start%.*})))
    [ "$delay" -gt 0 ] || delay=1
    sleep "$delay" &
    timer=$!
    wait "$timer"
    timer=
done
