#!/bin/sh
# Separate from measurement delivery. Only the two collector scripts can change.
export LC_ALL=C HOME=/root
umask 077
cd /usr/lib/smokemon || exit 1
desk=$(uci -q get smokemon.main.desk)
case "$desk" in
    ''|-*|*[!0-9A-Za-z._-]*) echo "Invalid smokemon.main.desk" >&2; exit 2 ;;
esac
work=$(mktemp -d /tmp/smokemon-update.XXXXXX) || exit 1
trap 'rm -f "$work/reply" "$work/sender.sh" "$work/probe.uc"; rmdir "$work"' EXIT
trap 'if [ -n "$timer" ]; then kill "$timer" 2>/dev/null; fi; exit 0' TERM INT

bounded() {
    ucode -e '
        let ms = int(shift(ARGV));
        let rc = system(ARGV, ms);
        exit(rc == null || rc < 0 ? 124 : rc);
    ' -- "$@"
}

digest() {
    [ -s "$1/sender.sh" ] && [ -s "$1/probe.uc" ] || return 1
    cat "$1/sender.sh" "$1/probe.uc" | sha256sum | awk '{print $1}'
}

poll() {
    local current
    current=$(digest .) || return 1
    # dbclient stdout contains either OK or a size-bounded header and two scripts.
    printf 'UPDATE %s%s\n' "$current" "$1" | (
        ulimit -f 160 || exit 1
        bounded 12000 dbclient -T -I 8 \
            -o BatchMode=yes -o StrictHostKeyChecking=yes -o PasswordAuthentication=no \
            -i /etc/smokemon/id_dropbear "smoke-openwrt@$desk" submit 2>/dev/null
    ) > "$work/reply"
}

# Persist only an actual job, never a routine poll. A crash during replacement
# leaves the old pair and a pending marker so the next run restores both.
mark() {
    printf '%s %s\n' "$job" "$1" > .update-state.new &&
        mv -f .update-state.new .update-state && sync
}

replace_pair() {
    cp "$1/sender.sh" .sender.new && cp "$1/probe.uc" .probe.new &&
        chmod 755 .sender.new && chmod 644 .probe.new &&
        mv -f .sender.new sender.sh && mv -f .probe.new probe.uc
}

restart() {
    /etc/init.d/smokemon restart || return 1
    sleep 3
    /etc/init.d/smokemon status >/dev/null
}

restore() {
    replace_pair .previous && restart && mark rolled_back
}

report() {
    local result
    read -r job result < .update-state || return 1
    if [ "$result" = pending ]; then
        restore || return 1
        result=rolled_back
    fi
    poll " $job $result" && [ "$(cat "$work/reply")" = OK ] && rm -f .update-state
}

check_sample() {
    local sample
    sample=$(bounded "$@") || return 1
    printf '%s\n' "$sample" | jsonfilter -e '@.boot_id' | grep -q .
}

stage() {
    # Never extract remote filenames. The sender line count is bounded and
    # fixed by the hub's root-owned archive.
    sed -n "2,$((lines + 1))p" "$work/reply" > "$work/sender.sh" &&
        sed "1,$((lines + 1))d" "$work/reply" > "$work/probe.uc" &&
        [ "$(digest "$work")" = "$target" ] &&
        /bin/sh -n "$work/sender.sh" &&
        check_sample 6000 ucode "$work/probe.uc"
}

once() {
    if [ -f .update-state ]; then
        report
        return $?
    fi
    poll "" || return 1
    read -r kind job target lines < "$work/reply" || return 1
    [ "$kind" != OK ] || return 0
    printf '%s %s %s %s\n' "$kind" "$job" "$target" "$lines" |
        grep -Eq '^JOB [a-f0-9]{32} [a-f0-9]{64} [1-9][0-9]{0,4}$' || return 1
    if [ "$(digest .)" = "$target" ]; then
        mark updated || return 1
    elif ! stage || ! (mkdir -p .previous && cp sender.sh probe.uc .previous/); then
        mark failed || return 1
    else
        mark pending || return 1
        if replace_pair "$work" && [ "$(digest .)" = "$target" ] &&
            check_sample 35000 /bin/sh ./sender.sh --sample && restart
        then
            mark updated || return 1
        else
            restore || return 1
        fi
    fi
    report
}

case "${1:-}" in
    --once) once; exit $? ;;
    '') ;;
    *) echo "Usage: update.sh [--once]" >&2; exit 2 ;;
esac
failed=0
while :; do
    if once; then
        if [ "$failed" = 1 ]; then echo "Smokemon update poll recovered" >&2; fi
        failed=0
    else
        if [ "$failed" = 0 ]; then echo "Smokemon update poll failed" >&2; fi
        failed=1
    fi
    sleep 120 &
    timer=$!
    wait "$timer"
    timer=
done
