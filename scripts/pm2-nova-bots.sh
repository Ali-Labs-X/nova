#!/usr/bin/env bash
#
# PM2 sidecar supervisor for Nova Bots.
#
# Nova Bots is a separate product (~/Desktop/Nova-Bots) that shares this
# host: its own compose project, its own container and its own *user* systemd
# units (nova-bots.service, cloudflared-bots.service). This wrapper is the
# same kind of observer scripts/pm2-cloudflared-nova.sh is, one privilege
# level down:
#   - it keeps the user units up (systemctl --user — never sudo, never root)
#   - it tails their journal into PM2-readable logs
#   - it emits a heartbeat every 30s with the state of both units
#
# What it deliberately does NOT do:
#   - start the tunnel connector when its token is not set: a connector with
#     an empty token can never come up, and restarting it anyway is how a
#     unit becomes a restart storm (the same failure mode that froze this
#     host on 2026-08-12)
#   - restart a unit systemd has already given up on (state=failed): the
#     start-limit is the brake there
#   - touch the Nova stack. Nova Bots is observed, never wired into it.
#
# The product's location is configuration (NOVA_BOTS_ROOT), not code, so this
# wrapper keeps working when the product moves — and when it is missing
# entirely it says so and waits instead of exiting, because an exit becomes
# a pm2 restart loop.
#
# Exit codes: 0 = clean shutdown.

set -euo pipefail

BOTS_ROOT="${NOVA_BOTS_ROOT:-$HOME/Desktop/Nova-Bots}"
STATE_DIR="${NOVA_BOTS_STATE_DIR:-$HOME/.nova/bots}"
TOKEN_FILE="${NOVA_BOTS_TUNNEL_TOKEN:-$HOME/.nova/cloudflared/token-bots}"
ENGINE_UNIT="nova-bots"
PORTAL_UNIT="nova-bots-portal"
TUNNEL_UNIT="cloudflared-bots"
UNITS=("$ENGINE_UNIT" "$PORTAL_UNIT" "$TUNNEL_UNIT")
HEARTBEAT_LOG="$STATE_DIR/nova-bots-ops-heartbeat.log"
JOURNAL_LOG="$STATE_DIR/nova-bots-ops-journal.log"

mkdir -p "$STATE_DIR"

# Lock to avoid double-supervising if PM2 ever restarts us quickly. Use
# $XDG_RUNTIME_DIR or $TMPDIR instead of /var/run — the user manager owns
# /run/user/<uid>, and a path the user cannot write turns a restart into a
# permanent failure.
LOCK_DIR="${XDG_RUNTIME_DIR:-/tmp}"
LOCK="$LOCK_DIR/nova-bots-pm2.lock"
exec 9>"$LOCK"
if ! flock -n 9; then
    echo "[pm2-wrapper] another instance holds $LOCK — exiting" >&2
    exit 0
fi

log() {
    echo "[pm2-wrapper] $*"
}

unit_active_state() {
    systemctl --user show -p ActiveState --value "$1" 2>/dev/null || echo unknown
}

unit_sub_state() {
    systemctl --user show -p SubState --value "$1" 2>/dev/null || echo unknown
}

# The product's own units, if they are installed at all. A unit that systemd
# does not know is reported as "missing" and never started.
unit_installed() {
    systemctl --user show -p LoadState --value "$1" 2>/dev/null | grep -q '^loaded$'
}

# Keep one unit alive. Only a unit that is merely inactive is started: a unit
# in the failed state has hit systemd's start limit, and hammering it is what
# turns a broken connector into a restart loop.
keep_alive() {
    local unit="$1"
    if ! unit_installed "$unit"; then
        return 0
    fi
    local active
    active="$(unit_active_state "$unit")"
    case "$active" in
        active|activating|reloading|deactivating)
            return 0
            ;;
        failed)
            log "$unit is failed — leaving it to systemd and the operator"
            return 0
            ;;
        inactive)
            if [ "$unit" = "$TUNNEL_UNIT" ] && [ ! -s "$TOKEN_FILE" ]; then
                log "$unit is inactive and $TOKEN_FILE is empty — not starting it. Set the token with: $BOTS_ROOT/nova-bots.sh tunnel-set-token"
                return 0
            fi
            log "starting $unit"
            systemctl --user start "$unit" >/dev/null 2>&1 || log "could not start $unit"
            return 0
            ;;
        *)
            log "$unit is in state '$active' — not touching it"
            return 0
            ;;
    esac
}

emit_heartbeat() {
    local ts
    ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    local line="$ts"
    for unit in "${UNITS[@]}"; do
        line="$line $unit=$(unit_active_state "$unit")/$(unit_sub_state "$unit")"
    done
    echo "$line pm2=$$" >> "$HEARTBEAT_LOG"
}

# The product must be on disk before anything is worth supervising.
if [ ! -d "$BOTS_ROOT" ]; then
    log "Nova Bots is not installed at $BOTS_ROOT — nothing to supervise. Waiting for it to appear."
    while [ ! -d "$BOTS_ROOT" ]; do
        sleep 60
    done
    log "Nova Bots appeared at $BOTS_ROOT — starting the supervisors"
fi

# Tail the user journal of both units into a PM2-readable file. Only units
# systemd actually knows are tailed — journalctl exits immediately on an
# unknown unit, which would kill the tail and take the heartbeat with it.
TAIL_UNITS=()
for unit in "${UNITS[@]}"; do
    if unit_installed "$unit"; then
        TAIL_UNITS+=("-u" "$unit")
    else
        log "$unit is not installed in the user manager — not supervising it"
    fi
done

TAIL_PID=""
if [ ${#TAIL_UNITS[@]} -gt 0 ]; then
    journalctl --user "${TAIL_UNITS[@]}" -n 0 -f -o cat -q >> "$JOURNAL_LOG" 2>/dev/null &
    TAIL_PID=$!
    log "tailing the user journal of ${TAIL_UNITS[*]} into $JOURNAL_LOG"
fi

log "heartbeat every 30s, press SIGTERM to stop"

# Heartbeat timer — 30s, in the background.
( while true; do
    emit_heartbeat
    sleep 30
done ) &
HB_PID=$!

cleanup() {
    echo "[pm2-wrapper] SIGTERM/SIGINT — stopping tail and heartbeat"
    [ -n "$TAIL_PID" ] && kill "$TAIL_PID" 2>/dev/null || true
    kill "$HB_PID" 2>/dev/null || true
    wait "$TAIL_PID" 2>/dev/null || true
    wait "$HB_PID" 2>/dev/null || true
    flock -u 9
    exit 0
}
trap cleanup TERM INT

# One pass now, so the heartbeat shows the state immediately.
keep_alive "$ENGINE_UNIT"
keep_alive "$TUNNEL_UNIT"

# Block forever (until SIGTERM). PM2 sends SIGTERM on stop/restart.
if [ -n "$TAIL_PID" ]; then
    wait "$TAIL_PID"
else
    while true; do
        sleep 30
        keep_alive "$ENGINE_UNIT"
        keep_alive "$TUNNEL_UNIT"
    done
fi
