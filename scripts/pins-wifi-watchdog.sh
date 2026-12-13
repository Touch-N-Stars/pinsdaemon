#!/usr/bin/env bash
set -euo pipefail

# Active liveness check, independent of NetworkManager dispatcher events.
#
# scripts/90-pins-wifi-recovery only runs when NetworkManager itself decides
# to fire a dispatcher action (down/dhcp4-change/connectivity-change/reapply)
# for the client interface. If the Wi-Fi STA stays associated (nmcli reports
# "connected") while the router/AP behind it is actually dead, NetworkManager
# never fires such an action, so that script never runs and the fallback
# hotspot never comes up. This script is invoked on a fixed timer instead, so
# it does not depend on NetworkManager noticing anything.

# Path overrides exist for the isolated test harness only; systemd starts this
# script with a clean environment, so production always uses the defaults.
COORDINATION_LOCK_FILE="${PINS_WIFI_COORDINATION_LOCK_FILE:-/run/pins-wifi-coordination.lock}"
STATE_FILE="${PINS_WIFI_WATCHDOG_STATE_FILE:-/run/pins-wifi-watchdog.failures}"
STATUS_FILE="${PINS_WIFI_WATCHDOG_STATUS_FILE:-/run/pins-wifi-watchdog.status}"
PEER_STATE_FILE="${PINS_WIFI_PEER_STATE_FILE:-/run/pins-wifi-watchdog.peer.json}"
WIFI_CONFIG_FILE="${PINS_WIFI_WATCHDOG_CONFIG_FILE:-/opt/pinsdaemon/app/wifi_config.json}"
WIFI_CONNECT_SCRIPT="${PINS_WIFI_CONNECT_COMMAND:-/usr/local/bin/wifi-connect.sh}"
AUTOMANAGE_COMMAND="${PINS_WIFI_AUTOMANAGE_COMMAND:-/usr/local/bin/wifi-automanage.py}"
VIABILITY_COMMAND="${PINS_WIFI_VIABILITY_COMMAND:-/usr/local/bin/pins-wifi-viability.py}"
LOG_TAG="pins-wifi-watchdog"
DEFAULT_WIFI_INTERFACE="wlan0"
LOCAL_LOG_DIR="${PINSDAEMON_LOG_DIR:-/opt/pinsdaemon/logs}"
LOCAL_LOG_RETENTION_DAYS="${PINSDAEMON_LOG_RETENTION_DAYS:-5}"

# At the default 10s timer interval, 3 consecutive failures is ~30 seconds
# of sustained unreachability before falling back, absorbing transient blips.
# Only genuine failures count: a valid but unconfirmed PINS peer answer
# ("pending") and a confirmed peer whose link answers ARP while its /health
# is unavailable ("degraded", bounded by the helper's grace period) end a
# failure streak instead of extending it.
MAX_FAILURES="${PINS_WIFI_WATCHDOG_MAX_FAILURES:-3}"
if ! [[ "$MAX_FAILURES" =~ ^[1-9][0-9]?$ ]]; then
    MAX_FAILURES=3
fi
PING_TIMEOUT_SECONDS="${PINS_WIFI_WATCHDOG_PING_TIMEOUT:-2}"
PEER_HEALTH_TIMEOUT_SECONDS="${PINS_WIFI_PEER_HEALTH_TIMEOUT:-2}"
VIABILITY_OUTER_TIMEOUT_SECONDS="${PINS_WIFI_VIABILITY_OUTER_TIMEOUT:-15}"

prune_local_logs() {
    mkdir -p "$LOCAL_LOG_DIR" 2>/dev/null || return 0
    find "$LOCAL_LOG_DIR" -maxdepth 1 -type f -name 'wifi-watchdog-*.log' -mtime +"$((LOCAL_LOG_RETENTION_DAYS - 1))" -delete 2>/dev/null || true
}

log() {
    local message="$*"
    logger -t "$LOG_TAG" "$message"
    prune_local_logs
    local log_file="$LOCAL_LOG_DIR/wifi-watchdog-$(date +%F).log"
    printf "%s %s\n" "$(date --iso-8601=seconds)" "$message" >>"$log_file" 2>/dev/null || true
    # This script runs as root; keep the log readable/owned by the daemon user
    # that packages diagnostics.
    chown sysupdate-api:sysupdate-api "$log_file" 2>/dev/null || true
    chmod 644 "$log_file" 2>/dev/null || true
}

read_configured_interfaces() {
    python3 - "$WIFI_CONFIG_FILE" "$DEFAULT_WIFI_INTERFACE" <<'PY'
import json
import os
import re
import sys

path = sys.argv[1]
default_iface = sys.argv[2]
valid = re.compile(r"^[A-Za-z0-9._-]+$")

client = default_iface
hotspot = None
desired_mode = "auto"

if os.path.exists(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            candidate_client = data.get("client_interface")
            candidate_hotspot = data.get("hotspot_interface")
            candidate_mode = data.get("desired_mode")
            if isinstance(candidate_client, str):
                candidate_client = candidate_client.strip()
                if valid.fullmatch(candidate_client):
                    client = candidate_client
            if isinstance(candidate_hotspot, str):
                candidate_hotspot = candidate_hotspot.strip()
                if valid.fullmatch(candidate_hotspot):
                    hotspot = candidate_hotspot
            if isinstance(candidate_mode, str) and candidate_mode.strip().lower() in {"auto", "hotspot"}:
                desired_mode = candidate_mode.strip().lower()
    except Exception:
        pass

if not hotspot:
    hotspot = client

print(client)
print(hotspot)
print(desired_mode)
PY
}

mapfile -t IFACES < <(read_configured_interfaces)
CLIENT_IFACE="${IFACES[0]:-$DEFAULT_WIFI_INTERFACE}"
HOTSPOT_IFACE="${IFACES[1]:-$CLIENT_IFACE}"
DESIRED_MODE="${IFACES[2]:-auto}"

if ! command -v flock >/dev/null 2>&1; then
    log "Cannot run Wi-Fi watchdog safely: flock is unavailable"
    exit 0
fi

# The dispatcher and manual/API Wi-Fi path use this same kernel-managed lock.
# Holding it for the entire check and recovery operation prevents a client
# activation from racing an AP activation on a single Wi-Fi radio. The lock is
# automatically released if this process exits or is killed.
exec 9>"$COORDINATION_LOCK_FILE"
if ! flock -n 9; then
    exit 0
fi

get_failures() {
    if [[ -f "$STATE_FILE" ]]; then
        cat "$STATE_FILE" 2>/dev/null || echo "0"
    else
        echo "0"
    fi
}

set_failures() {
    printf "%s\n" "$1" > "$STATE_FILE"
}

clear_peer_state() {
    rm -f -- "$PEER_STATE_FILE" 2>/dev/null || true
}

# Remember the last classification so state changes are logged once instead
# of on every 10-second tick.
get_last_status() {
    if [[ -f "$STATUS_FILE" ]]; then
        head -c 256 "$STATUS_FILE" 2>/dev/null | head -n1 || true
    fi
}

set_last_status() {
    printf "%s\n" "$1" > "$STATUS_FILE" 2>/dev/null || true
}

# Start the fallback AP dwell used by background saved-network retries.
record_fallback_activation() {
    if ! PINS_WIFI_COORDINATION_LOCK_HELD=1 "$AUTOMANAGE_COMMAND" --record-fallback >/dev/null 2>&1; then
        log "Could not record fallback hotspot activation; background retries use their previous schedule"
    fi
}

# Keep ordinary router Wi-Fi operational across a temporarily mixed package
# installation where the profile/watchdog scripts have been upgraded but the
# separately packaged viability helper is absent. Gatewayless PINS-to-PINS
# links still require the helper and therefore fail closed.
legacy_gateway_reachable() {
    local gateway
    gateway="$(ip -4 route show default dev "$CLIENT_IFACE" 2>/dev/null \
        | awk '$1 == "default" && $2 == "via" { print $3; exit }')"
    [[ -n "$gateway" ]] || return 1
    ping -I "$CLIENT_IFACE" -c 1 -W "$PING_TIMEOUT_SECONDS" "$gateway" >/dev/null 2>&1
}

is_hotspot_active() {
    while IFS=: read -r profile_uuid profile_type profile_iface; do
        [[ "$profile_type" == "802-11-wireless" && "$profile_iface" == "$HOTSPOT_IFACE" ]] || continue
        if [[ "$(nmcli -g 802-11-wireless.mode connection show uuid "$profile_uuid" 2>/dev/null || true)" == "ap" ]]; then
            return 0
        fi
    done < <(nmcli -t -f UUID,TYPE,DEVICE connection show --active 2>/dev/null)
    return 1
}

is_wifi_client_active() {
    while IFS=: read -r profile_uuid profile_type profile_iface; do
        [[ "$profile_type" == "802-11-wireless" && "$profile_iface" == "$CLIENT_IFACE" ]] || continue
        if [[ "$(nmcli -g 802-11-wireless.mode connection show uuid "$profile_uuid" 2>/dev/null || true)" != "ap" ]]; then
            return 0
        fi
    done < <(nmcli -t -f UUID,TYPE,DEVICE connection show --active 2>/dev/null)
    return 1
}

if is_hotspot_active; then
    # Retry saved networks after a cooldown. The helper keeps healthy clients
    # and skips single-radio retries while stations are connected to the AP.
    if [[ "$DESIRED_MODE" == "auto" ]]; then
        PINS_WIFI_COORDINATION_LOCK_HELD=1 "$AUTOMANAGE_COMMAND" --background || true
        if ! is_hotspot_active; then
            set_failures 0
            set_last_status ""
            exit 0
        fi
    fi
    FAILURES="$(get_failures)"
    if [[ "$FAILURES" =~ ^[1-9][0-9]*$ ]]; then
        log "Fallback hotspot is active on ${HOTSPOT_IFACE}; recovery confirmed"
    fi
    clear_peer_state
    set_failures 0
    set_last_status ""
    exit 0
fi

# NetworkManager's dispatcher normally persists this manual override. This
# independent guard ensures a desktop/VNC client activation is not torn down
# even if that dispatcher event is delayed or unavailable.
if [[ "$DESIRED_MODE" == "hotspot" && "$CLIENT_IFACE" == "$HOTSPOT_IFACE" ]] \
    && is_wifi_client_active; then
    clear_peer_state
    set_failures 0
    exit 0
fi

if [[ "$DESIRED_MODE" == "hotspot" ]]; then
    log "Persistent hotspot mode requested; enabling hotspot on ${HOTSPOT_IFACE}"
    if PINS_WIFI_COORDINATION_LOCK_HELD=1 "$WIFI_CONNECT_SCRIPT" --hotspot --client-iface "$CLIENT_IFACE" --hotspot-iface "$HOTSPOT_IFACE" >/dev/null 2>&1; then
        log "Persistent hotspot enabled successfully on ${HOTSPOT_IFACE}"
        clear_peer_state
        set_failures 0
    else
        log "Failed to enable persistent hotspot on ${HOTSPOT_IFACE}; will retry"
        set_failures "$MAX_FAILURES"
    fi
    exit 0
fi

VIABILITY_OUTPUT=""
VIABILITY_STATUS=""
VIABILITY_MODE="unknown"
VIABILITY_REASON="checker_unavailable"
VIABILITY_RIG=""
VIABILITY_RC=124
if command -v timeout >/dev/null 2>&1 && VIABILITY_OUTPUT="$(
    timeout --kill-after=1s "${VIABILITY_OUTER_TIMEOUT_SECONDS}s" \
        "$VIABILITY_COMMAND" \
            --interface "$CLIENT_IFACE" \
            --peer-state-file "$PEER_STATE_FILE" \
            --ping-timeout "$PING_TIMEOUT_SECONDS" \
            --health-timeout "$PEER_HEALTH_TIMEOUT_SECONDS" \
            2>/dev/null
)"; then
    VIABILITY_RC=0
else
    VIABILITY_RC=$?
fi

# Classify strictly. Exit code, status, mode and reason must agree with the
# helper's documented contract; anything else (timeout, crash, argparse
# error, malformed or mismatched output) is a failure, never healthy/pending.
VIABILITY_CLASS="failure"
VIABILITY_OUTPUT="${VIABILITY_OUTPUT##*$'\n'}"
VIABILITY_LINE_RE='^PINS_WIFI_VIABILITY status=([a-z]+) mode=([a-z-]+) reason=([A-Za-z0-9_.:-]+)( rig_id=([A-Za-z0-9._-]+))?$'
if [[ "$VIABILITY_OUTPUT" =~ $VIABILITY_LINE_RE ]]; then
    VIABILITY_STATUS="${BASH_REMATCH[1]}"
    VIABILITY_MODE="${BASH_REMATCH[2]}"
    VIABILITY_REASON="${BASH_REMATCH[3]}"
    VIABILITY_RIG="${BASH_REMATCH[5]:-}"
    case "${VIABILITY_RC}:${VIABILITY_STATUS}:${VIABILITY_MODE}:${VIABILITY_REASON}" in
        0:healthy:gateway:*|0:healthy:pins-peer:*)
            VIABILITY_CLASS="healthy"
            ;;
        2:pending:pins-peer:peer_identity_pending)
            VIABILITY_CLASS="pending"
            ;;
        3:degraded:pins-peer:pins_peer_arp_reachable_health_unavailable)
            VIABILITY_CLASS="degraded"
            ;;
        1:unhealthy:*)
            ;;
        *)
            VIABILITY_REASON="checker_inconsistent_result_rc${VIABILITY_RC}"
            ;;
    esac
elif [[ "$VIABILITY_RC" -eq 124 || "$VIABILITY_RC" -eq 137 ]]; then
    VIABILITY_REASON="checker_timeout"
elif [[ "$VIABILITY_RC" -ne 126 && "$VIABILITY_RC" -ne 127 ]] && command -v timeout >/dev/null 2>&1; then
    VIABILITY_REASON="checker_malformed_output_rc${VIABILITY_RC}"
fi

if [[ "$VIABILITY_CLASS" == "failure" ]] && legacy_gateway_reachable; then
    VIABILITY_CLASS="healthy"
    VIABILITY_MODE="gateway"
    VIABILITY_REASON="compatibility_fallback"
    clear_peer_state
fi

LAST_STATUS="$(get_last_status)"
CURRENT_STATUS="${VIABILITY_CLASS} ${VIABILITY_REASON} ${VIABILITY_RIG}"
PEER_LABEL="${VIABILITY_RIG:-unknown}"

if [[ "$VIABILITY_CLASS" == "healthy" ]]; then
    FAILURES="$(get_failures)"
    if [[ "$FAILURES" =~ ^[1-9][0-9]*$ ]]; then
        if [[ "$VIABILITY_MODE" == "gateway" ]]; then
            log "Gateway connectivity restored on ${CLIENT_IFACE} after ${FAILURES} failed check(s)"
        elif [[ "$VIABILITY_MODE" == "pins-peer" ]]; then
            log "Verified PINS peer connectivity restored on ${CLIENT_IFACE} after ${FAILURES} failed check(s)"
        else
            log "Wi-Fi connectivity restored on ${CLIENT_IFACE} after ${FAILURES} failed check(s)"
        fi
    elif [[ "$VIABILITY_MODE" == "pins-peer" && "$LAST_STATUS" =~ ^(pending|degraded)\  ]]; then
        log "PINS peer ${PEER_LABEL} confirmed again on ${CLIENT_IFACE} (was ${LAST_STATUS%% *}); association kept"
    fi
    set_failures 0
    set_last_status "$CURRENT_STATUS"
    exit 0
fi

if [[ "$VIABILITY_CLASS" == "pending" ]]; then
    # A valid foreign pinsdaemon identity answered: the peer and the link are
    # reachable, so this ends any failure streak. It is not a verified peer;
    # the helper bounds how long an association may stay unconfirmed.
    FAILURES="$(get_failures)"
    if [[ "$FAILURES" =~ ^[1-9][0-9]*$ ]]; then
        log "PINS peer ${PEER_LABEL} answered on ${CLIENT_IFACE} after ${FAILURES} failed check(s); failure streak reset, identity confirmation pending"
    elif [[ "$LAST_STATUS" != "$CURRENT_STATUS" ]]; then
        log "PINS peer ${PEER_LABEL} answered on ${CLIENT_IFACE}; identity confirmation pending"
    fi
    set_failures 0
    set_last_status "$CURRENT_STATUS"
    exit 0
fi

if [[ "$VIABILITY_CLASS" == "degraded" ]]; then
    # The confirmed peer's link answers fresh ARP but its /health does not.
    # Keep the association inside the helper's bounded grace period.
    FAILURES="$(get_failures)"
    if [[ "$LAST_STATUS" != "$CURRENT_STATUS" || "$FAILURES" =~ ^[1-9][0-9]*$ ]]; then
        log "PINS peer ${PEER_LABEL} on ${CLIENT_IFACE}: /health unavailable but link answers ARP; keeping association (degraded, bounded grace)"
    fi
    set_failures 0
    set_last_status "$CURRENT_STATUS"
    exit 0
fi

FAILURES="$(get_failures)"
if ! [[ "$FAILURES" =~ ^[0-9]+$ ]]; then
    FAILURES=0
fi
FAILURES=$((FAILURES + 1))
set_failures "$FAILURES"
set_last_status "$CURRENT_STATUS"

case "$VIABILITY_REASON" in
    pins_peer_health_grace_expired)
        FAILURE_DETAIL="link answers ARP but /health stayed unavailable beyond the grace period"
        ;;
    pins_peer_unreachable)
        FAILURE_DETAIL="/health and ARP both failed"
        ;;
    peer_confirmation_timeout)
        FAILURE_DETAIL="peer identity was not confirmed within the confirmation limit"
        ;;
    *)
        FAILURE_DETAIL=""
        ;;
esac
if [[ -n "$FAILURE_DETAIL" ]]; then
    FAILURE_DETAIL="; ${FAILURE_DETAIL}"
fi

if [[ "$FAILURES" -lt "$MAX_FAILURES" ]]; then
    log "Wi-Fi viability failed on ${CLIENT_IFACE} (${VIABILITY_MODE}/${VIABILITY_REASON}, check ${FAILURES}/${MAX_FAILURES}${FAILURE_DETAIL}); waiting"
    exit 0
fi

log "Wi-Fi viability failed on ${CLIENT_IFACE} after ${MAX_FAILURES} consecutive checks (${VIABILITY_MODE}/${VIABILITY_REASON}${FAILURE_DETAIL}); enabling fallback hotspot on ${HOTSPOT_IFACE}"
if PINS_WIFI_COORDINATION_LOCK_HELD=1 "$WIFI_CONNECT_SCRIPT" --hotspot --client-iface "$CLIENT_IFACE" --hotspot-iface "$HOTSPOT_IFACE" >/dev/null 2>&1; then
    log "Fallback hotspot enabled successfully on ${HOTSPOT_IFACE}"
    record_fallback_activation
    clear_peer_state
    set_failures 0
    set_last_status ""
else
    log "Failed to enable fallback hotspot on ${HOTSPOT_IFACE}; backing off before retry"
    # A failed NetworkManager activation can emit several device events and
    # may leave dnsmasq/device teardown in progress. Rebuild the full failure
    # window instead of hammering the radio on every timer tick.
    set_failures 0
fi
exit 0
