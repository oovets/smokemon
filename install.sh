#!/usr/bin/env bash
# smokemon installer. One command, either role:
#
#   hub:   curl -fsSL https://raw.githubusercontent.com/oovets/smokemon/main/install.sh | sudo bash -s -- --hub
#   node:  curl -fsSL .../install.sh | sudo bash -s -- --hub-url https://HUB/ingest --secret-file PATH
#
# The hub installs smokemon-fleet. Shared credentials stay in the private environment file.
#
# There is no checkout on the target. smokemon is stdlib-only, so it ships as a single zipapp
# built here and dropped at /usr/local/lib/smokemon.pyz. Nothing to pull, nothing to go stale,
# and no git history for a future rewrite to break: reinstalling is just overwriting one file.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive   # a debconf prompt would hang a piped `curl | bash`

MODE="node"
NODE_NAME=""
HUB_URL=""
SECRET=""
TARGETS=""
SITE=""
APP_CHECKS=""
BIND=""
BRANCH="${SMOKEMON_BRANCH:-main}"
REPO="${SMOKEMON_REPO:-oovets/smokemon}"

while [ $# -gt 0 ]; do
    case "$1" in
        --hub)      MODE="hub"; shift ;;
        --node)     NODE_NAME="$2"; shift 2 ;;
        --hub-url)  HUB_URL="$2"; shift 2 ;;
        --secret)   SECRET="$2"; shift 2 ;;
        --secret-file) SECRET="$(cat "$2")"; [ -n "$SECRET" ] || exit 1; shift 2 ;;
        --targets)  TARGETS="$2"; shift 2 ;;
        --site)     SITE="$2"; shift 2 ;;
        --app-checks) APP_CHECKS="$2"; shift 2 ;;
        --bind)     BIND="$2"; shift 2 ;;
        --branch)   BRANCH="$2"; shift 2 ;;
        *) echo "unknown argument: $1" >&2; exit 1 ;;
    esac
done
[ "$(id -u)" -eq 0 ] || { echo "run as root (sudo)." >&2; exit 1; }

AGENT=/usr/local/lib/smokemon.pyz
DATA_DIR=/var/lib/smokemon
ENV_FILE=/etc/smokemon.env
UNIT_DIR=/etc/systemd/system
SVC_USER="${SMOKEMON_USER:-smokemon}"

echo "==> deps"
# fping is the ping probe, iw reads wifi RSSI. That is the entire node dependency list.
if [ "$MODE" = "hub" ]; then NEED="python3 curl"; else NEED="python3 curl fping iw"; fi
MISSING=""
for c in $NEED; do command -v "$c" >/dev/null 2>&1 || MISSING="$MISSING $c"; done
if [ -n "$MISSING" ]; then
    echo "   installing:$MISSING"
    apt-get update -qq
    apt-get install -y --no-install-recommends $MISSING >/dev/null
else
    # `apt-get update` alone is 10-30 s and dominates a reinstall. Nothing here changes often
    # enough to pay that on every run; a deploy should be seconds, or it stops being rerun.
    echo "   already present"
fi
if [ "$MODE" != "hub" ]; then
    bin="$(command -v fping || true)"
    if [ -n "$bin" ] && ! getcap "$bin" 2>/dev/null | grep -q cap_net_raw; then
        setcap cap_net_raw+ep "$bin" 2>/dev/null && echo "    setcap $bin" || true
    fi
fi

echo "==> building agent from $REPO@$BRANCH"
# Source tarball rather than a clone: no git dependency, and nothing left behind to diverge.
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
curl -fsSL "https://codeload.github.com/$REPO/tar.gz/refs/heads/$BRANCH" | tar xz -C "$TMP"
SRC="$(find "$TMP" -maxdepth 1 -type d -name 'smokemon-*' | head -1)"
[ -d "$SRC/smokemon" ] || { echo "unexpected tarball layout" >&2; exit 1; }
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else "Python 3.10+ required")'
install -d /usr/local/lib
bash "$SRC/scripts/build-pyz.sh" "$AGENT.new"

echo "==> service user + data dir"
id -u "$SVC_USER" >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin "$SVC_USER"
# 755, not 750: the daemon writes as $SVC_USER but `smoke` is run by whoever is logged in, and
# a mode that stops an admin reading their own node's incidents just teaches them to use sudo
# for everything. Nothing secret lives here -- incidents and heartbeats. The shared secret is
# in $ENV_FILE at 640 root:$SVC_USER, which is where the restriction belongs.
install -d -o "$SVC_USER" -g "$SVC_USER" -m 755 "$DATA_DIR"

echo "==> $ENV_FILE"
# Preserve the previous file until validation succeeds. Never source an operator file as root.
STAGE="$(mktemp -d /etc/.smokemon.XXXXXXXX)"
trap 'rm -rf "$TMP" "$STAGE"; rm -f "$AGENT.new"' EXIT
DEFAULT_BIND="$(tailscale ip -4 2>/dev/null | head -1 || true)"
SETUP_SMOKEMON_NODE="$NODE_NAME" SETUP_SMOKEMON_HUB_SECRET="$SECRET" \
SETUP_SMOKEMON_HUB_BIND="$BIND" SETUP_SMOKEMON_HUB_URL="$HUB_URL" \
SETUP_SMOKEMON_TARGETS="$TARGETS" SETUP_SMOKEMON_SITE="$SITE" \
SETUP_SMOKEMON_APP_CHECKS_FILE="$APP_CHECKS" PYTHONPATH="$SRC" \
python3 -B "$SRC/deploy/install_config.py" "$MODE" "$ENV_FILE" "$STAGE/env" \
    "$DATA_DIR" "$AGENT" "$STAGE/smoke" "${DEFAULT_BIND:-127.0.0.1}"
chmod 640 "$STAGE/env"; chown root:"$SVC_USER" "$STAGE/env"
mv "$STAGE/env" "$ENV_FILE"
mv "$AGENT.new" "$AGENT"
install -m 755 "$STAGE/smoke" /usr/local/bin/smoke

unit() {
    sed -e "s|__USER__|$SVC_USER|g" -e "s|__PYTHON__|$(command -v python3)|g" \
        -e "s|__ENV_FILE__|$ENV_FILE|g" -e "s|__AGENT__|$AGENT|g" \
        -e "s|__DATA_DIR__|$DATA_DIR|g" "$SRC/deploy/systemd/$1" > "$UNIT_DIR/$1"
}

echo "==> systemd"
# Retire the units this replaces. Leaving them enabled would run a second collector against
# the same database -- the write contention the single-process design exists to remove.
for old in smokemon-collect-fast.service smokemon-collect-slow.service \
           smokemon-shipper.service smokemon-shipper.timer \
           smokemon-prune.service smokemon-prune.timer \
           smokemon-iperf.service smokemon-iperf.timer smokemon-iperf-server.service; do
    systemctl disable --now "$old" >/dev/null 2>&1 || true
    rm -f "$UNIT_DIR/$old"
done
# A unit removed while it was in a failed state leaves a "not-found failed" entry behind that
# shows up in every `systemctl list-units` and in any health check that greps for failures.
systemctl reset-failed 'smokemon*' >/dev/null 2>&1 || true

if [ "$MODE" = "hub" ]; then
    unit smokemon-hub.service
    sed -e "s|__USER__|$SVC_USER|g" -e "s|__ENV_FILE__|$ENV_FILE|g" -e "s|__AGENT__|$AGENT|g" \
        "$SRC/deploy/smoke-invite" > "$TMP/smoke-invite"
    install -m 755 "$TMP/smoke-invite" /usr/local/bin/smoke-invite
    install -m 755 "$SRC/scripts/fleet-reprovision.sh" /usr/local/bin/smokemon-fleet
    # smokemon-fleet sends this installer to each node rather than having the node curl it,
    # so it needs a copy next to itself once there is no checkout to read from.
    install -m 755 "$SRC/install.sh" /usr/local/lib/smokemon-install.sh
    systemctl daemon-reload
    systemctl enable smokemon-hub.service
    # restart, not `enable --now`: on a box that already runs smokemon, --now sees an active
    # unit and does nothing, so a reinstall silently leaves the OLD agent running against the
    # new files. Every install must end with the code that was just written actually executing.
    systemctl restart smokemon-hub.service
    echo "==> hub running. Check the bind address above and restrict reads to your private network."
    echo "    Shared secret stored in $ENV_FILE. Use sudo smokemon-fleet --help for rollout options."
else
    unit smokemon.service
    systemctl daemon-reload
    systemctl enable smokemon.service
    systemctl restart smokemon.service   # see the hub branch: --now would not replace a running agent
    echo
    echo "==> node running.  journalctl -u smokemon -f   |   smoke doctor   |   smoke incidents"
fi
