#!/bin/sh
# Set the system clock and leave automatic time synchronization (NTP) enabled.
#
# timedated refuses set-time while NTP is active, so NTP is switched off only
# for the moment the clock is set. "set-ntp false" survives reboots: without the
# re-enable a Pi (no RTC) would never synchronize by itself again.
#
# Usage: set-system-time.sh "YYYY-MM-DD HH:MM:SS"   (local time of the device)
set -eu

LOCK_FILE="${PINS_TIME_LOCK_FILE:-/run/lock/pins-set-system-time.lock}"
CLOCK_FILE="${PINS_TIMESYNC_CLOCK_FILE:-/var/lib/systemd/timesync/clock}"

if [ "$#" -ne 1 ]; then
    echo "Usage: $0 \"YYYY-MM-DD HH:MM:SS\"" >&2
    exit 2
fi
case "$1" in
    [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]\ [0-9][0-9]:[0-9][0-9]:[0-9][0-9]) ;;
    *)
        echo "Invalid time: $1" >&2
        exit 2
        ;;
esac

# Centiseconds since boot: unaffected by changes to the system clock.
uptime_cs() {
    read -r seconds _ < /proc/uptime
    echo "${seconds%.*}${seconds#*.}"
}
started=$(uptime_cs)
target=$(date -d "$1" +%s)

# Add the time spent waiting (lock, NTP shutdown), or the clock would be late by
# that much until NTP is reachable.
set_clock() {
    now=$((target + ($(uptime_cs) - started) / 100))
    timedatectl set-time "$(date -d "@$now" '+%Y-%m-%d %H:%M:%S')"
}

# timedated stops/starts the NTP unit asynchronously and rejects requests until
# that is done, so give each call a few attempts.
retry() {
    attempt=1
    while ! "$@"; do
        [ "$attempt" -lt 10 ] || return 1
        attempt=$((attempt + 1))
        sleep 0.3
    done
}

enable_ntp() {
    retry timedatectl set-ntp true || echo "Warning: could not re-enable NTP." >&2
}

# The app may send two requests at once; one must not re-enable NTP while the
# other one is about to set the clock.
exec 9>"$LOCK_FILE"
flock -w 15 9 || { echo "Another time change is still running." >&2; exit 1; }

trap enable_ntp EXIT
trap 'exit 143' HUP INT TERM

# Without an NTP service this fails, but set-time works anyway.
timedatectl set-ntp false || echo "Warning: could not disable NTP." >&2
retry set_clock

# On start timesyncd moves the clock forward to this file's timestamp. Refresh
# it, or it would undo a correction to an earlier time.
if [ -e "$CLOCK_FILE" ]; then
    touch "$CLOCK_FILE" || true
fi
echo "System time set; re-enabling NTP."
