#!/usr/bin/env bash
# Explicit opt-in. The netdev worker runs a reviewed, pinned archive, separate
# from the collector that the hub updates. Never execute that archive as root.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin

fail() { echo "$*" >&2; exit 1; }
[[ $# == 1 && -f $1 ]] || fail 'Usage: sudo bash scripts/install-band.sh /path/to/reviewed/smokemon.pyz'
[[ $EUID == 0 && -d /run/systemd/system ]] || fail 'Run as root on a Linux system with systemd.'
[[ -f /etc/smokemon-node.env && -f /var/lib/smokemon-node/node.db ]] || fail 'An enrolled smokemon-node is required.'
systemctl is-active --quiet smokemon-node.service || fail 'Start smokemon-node.service first.'
[[ $(id -u smokemon-node) -gt 0 ]] || fail 'Missing unprivileged smokemon-node account.'
getent group netdev >/dev/null || fail 'Missing netdev group for the wpa_supplicant control socket.'
for tool in wpa_cli ip flock; do
    command -v "$tool" >/dev/null || fail "Missing dependency: $tool"
done

src=$(cd "$(dirname "$0")/../deploy/systemd" && pwd)
units=/etc/systemd/system
target=/usr/local/lib/smokemon-band.pyz
exec 9>/run/smokemon-band-install.lock
flock -n 9 || fail 'Another band installation is running.'
tmp=$(mktemp "$target.XXXXXXXX")
resume=no
cleanup() {
    rm -f -- "$tmp"
    if [[ $resume == yes ]]; then systemctl start smokemon-band.timer; fi
}
trap cleanup EXIT
install -o root -g root -m 755 -- "$1" "$tmp"
/usr/bin/python3 -IB - "$tmp" <<'PY'
import sys
import zipfile

required = {"__main__.py", "smokemon/__main__.py", "smokemon/band.py",
            "smokemon/band_wpa.py", "smokemon/band_status.py", "smokemon/band_policy.py"}
try:
    with zipfile.ZipFile(sys.argv[1]) as app:
        if not required.issubset(app.namelist()) or app.testzip():
            sys.exit("A complete Smokemon archive with adaptive Wi-Fi is required.")
except zipfile.BadZipFile:
    sys.exit("Invalid Smokemon archive.")
PY

# Stop only the timer. A running oneshot remains 'activating' during a trial.
# Let the original worker finish any pending recovery before replacing it.
if systemctl is-active --quiet smokemon-band.timer; then
    systemctl stop smokemon-band.timer
    resume=yes
fi
if [[ -f $units/smokemon-band.service ]]; then
    state=$(systemctl show -p ActiveState --value smokemon-band.service)
    [[ $state == inactive || $state == failed ]] || fail 'Smokemon band check in progress. Retry when idle.'
fi
[[ ! -e /var/lib/smokemon-band/pending.json ]] || fail 'Resolve pending Wi-Fi recovery before upgrading.'
install -o root -g root -m 644 "$src"/smokemon-band.{service,timer} "$units/"
mv -fT -- "$tmp" "$target"
systemctl daemon-reload
systemctl enable --now smokemon-band.timer
resume=no
