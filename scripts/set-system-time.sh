#!/bin/sh
# Set timezone and system clock and leave automatic time sync (NTP) enabled.
#
# timedated refuses set-time while NTP is active, so NTP is switched off only
# for the moment the clock is set. "set-ntp false" survives reboots: without the
# re-enable a Pi (no RTC) would never synchronize by itself again. If NTP cannot
# be enabled again, this script therefore fails even when the clock was set.
#
# The time is a Unix timestamp: a local time string is ambiguous for one hour
# when daylight saving time ends.
#
# Usage: set-system-time.sh UNIX_SECONDS TIMEZONE
set -eu

LOCK_FILE="${PINS_TIME_LOCK_FILE:-/run/lock/pins-set-system-time.lock}"
CLOCK_FILE="${PINS_TIMESYNC_CLOCK_FILE:-/var/lib/systemd/timesync/clock}"

if [ "$#" -ne 2 ]; then
    echo "Usage: $0 UNIX_SECONDS TIMEZONE" >&2
    exit 2
fi
case "$1" in
    ''|0*|*[!0-9]*)
        echo "Invalid Unix timestamp: $1" >&2
        exit 2
        ;;
esac
case "$2" in
    ''|-*|*[!A-Za-z0-9_+/-]*)
        echo "Invalid timezone: $2" >&2
        exit 2
        ;;
esac
target=$1
timezone=$2

# Centiseconds since boot: unaffected by changes to the system clock.
uptime_cs() {
    read -r seconds _ < /proc/uptime
    echo "${seconds%.*}${seconds#*.}"
}
started=$(uptime_cs)

# Add the time spent waiting (lock, NTP shutdown), or the clock would be late by
# that much until NTP is reachable.
set_clock() {
    timedatectl set-time "@$((target + ($(uptime_cs) - started) / 100))"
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

finish() {
    status=$?
    trap - EXIT
    trap '' HUP INT TERM
    if ! retry timedatectl set-ntp true; then
        echo "Could not re-enable automatic time synchronization (NTP)." >&2
        [ "$status" -ne 0 ] || status=3
    fi
    exit "$status"
}

# The app may send two requests at once; one must not change the timezone or
# re-enable NTP while the other one is about to set the clock.
exec 9>"$LOCK_FILE"
flock -w 15 9 || { echo "Another time change is still running." >&2; exit 1; }

# Systems without an NTP service have nothing to pause or to enable again.
if [ "$(timedatectl show --property=CanNTP --value)" = no ]; then
    echo "No NTP service is installed."
    timedatectl set-timezone "$timezone"
else
    trap finish EXIT
    trap 'exit 143' HUP INT TERM
    timedatectl set-timezone "$timezone"
    retry timedatectl set-ntp false
fi
retry set_clock

# On start timesyncd moves the clock forward to this file's timestamp. Refresh
# it, or it would undo a correction to an earlier time.
if [ -e "$CLOCK_FILE" ]; then
    touch "$CLOCK_FILE" || true
fi
echo "System time and timezone set."
