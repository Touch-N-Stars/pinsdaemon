#!/usr/bin/env python3
import json
import subprocess
import sys
import os
import re
import stat
import tempfile
import time
import argparse

# Configuration paths
# Assuming this script is in /usr/local/bin or similar in production,
# but for now we look for config relative to the app structure or in /etc/pins
CONFIG_PATHS = [
    "/opt/pinsdaemon/app/wifi_config.json",
    "/etc/pins/wifi_config.json",
    os.path.join(os.path.dirname(__file__), "../app/wifi_config.json"), # For development
    "wifi_config.json"
]

WIFI_CONNECT_SCRIPT = os.path.join(os.path.dirname(__file__), "wifi-connect.sh")
WIFI_PROFILE_SCRIPT = os.path.join(os.path.dirname(__file__), "pins-wifi-profile.py")
VIABILITY_SCRIPT = os.path.join(os.path.dirname(__file__), "pins-wifi-viability.py")
RETRY_STATE_FILE = "/run/pins-wifi-automanage.last-attempt"
# Background retry bookkeeping (CLOCK_MONOTONIC seconds; /run is cleared at
# boot): fallback activation time, consecutive unproductive retries, last
# time AP stations were seen and the last logged decision.
AUTOMANAGE_STATE_FILE = "/run/pins-wifi-automanage.state.json"
MAX_STATE_BYTES = 4096
# Base interval between background saved-network retries, and the minimum
# time a freshly activated watchdog fallback AP stays up before the first one.
RETRY_SECONDS = 120
# Unproductive retries (rollback to the AP, or a reconnect that failed again
# within SHORT_LIVED_CLIENT_SECONDS) double the interval up to this cap.
MAX_RETRY_SECONDS = 600
SHORT_LIVED_CLIENT_SECONDS = 600
# A single-radio AP that recently served stations is not torn down for a
# background retry: a client rig that is rebooting or recovering expects to
# find its host again. Explicit (non-background) requests are not affected.
STATION_DEPARTURE_GRACE_SECONDS = 300
# wifi-connect.sh exit code when --require-idle-ap found stations (or could
# not inspect them) right before the AP teardown; nothing was changed.
WIFI_CONNECT_DEFERRED = 3
DEFAULT_WIFI_INTERFACE = "wlan0"
NETWORK_MODE_AUTO = "auto"
NETWORK_MODE_HOTSPOT = "hotspot"
_IFACE_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _sanitize_interface(value, fallback):
    if not isinstance(value, str):
        return fallback
    candidate = value.strip()
    if not candidate or not _IFACE_RE.fullmatch(candidate):
        return fallback
    return candidate


def get_configured_interfaces(config):
    if not isinstance(config, dict):
        return DEFAULT_WIFI_INTERFACE, DEFAULT_WIFI_INTERFACE
    client_iface = _sanitize_interface(config.get("client_interface"), DEFAULT_WIFI_INTERFACE)
    hotspot_iface = _sanitize_interface(config.get("hotspot_interface"), client_iface)
    return client_iface, hotspot_iface


def list_wifi_interfaces():
    try:
        result = subprocess.run(
            ["nmcli", "-t", "-f", "DEVICE,TYPE", "device", "status"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"Could not enumerate Wi-Fi adapters: {exc}")
        return []

    interfaces = []
    for line in result.stdout.splitlines():
        device, separator, device_type = line.partition(":")
        if separator and device and device_type == "wifi":
            interfaces.append(device)
    return interfaces


def resolve_wifi_interfaces(config):
    configured_client, configured_hotspot = get_configured_interfaces(config)
    available = list_wifi_interfaces()
    if not available:
        # Keep the historic fallback so wifi-connect.sh can provide its own
        # diagnostic if NetworkManager temporarily cannot enumerate adapters.
        return configured_client, configured_hotspot

    default_interface = DEFAULT_WIFI_INTERFACE if DEFAULT_WIFI_INTERFACE in available else available[0]
    client_iface = configured_client if configured_client in available else default_interface
    hotspot_iface = configured_hotspot if configured_hotspot in available else client_iface
    if hotspot_iface == client_iface and len(available) > 1:
        hotspot_iface = next(interface for interface in available if interface != client_iface)
    if (client_iface, hotspot_iface) != (configured_client, configured_hotspot):
        print(
            "Configured Wi-Fi adapter is unavailable; using "
            f"client={client_iface}, hotspot={hotspot_iface}."
        )
    return client_iface, hotspot_iface


def wifi_connect_cmd(*args):
    if os.geteuid() == 0:
        return [WIFI_CONNECT_SCRIPT, *args]
    return ["sudo", "-n", WIFI_CONNECT_SCRIPT, *args]


def run_command(command, **kwargs):
    # wifi-connect.sh validates inherited descriptor 9 against the shared lock.
    if os.name == "posix" and os.environ.get("PINS_WIFI_COORDINATION_LOCK_HELD") == "1":
        kwargs["pass_fds"] = (9,)
    return subprocess.run(command, **kwargs)


def _viability_line(stdout):
    line = ""
    for candidate in (stdout or "").splitlines():
        if candidate.startswith("PINS_WIFI_VIABILITY "):
            line = candidate.strip()
    return line


def client_is_healthy(interface):
    """Return True when the active client connection must be kept.

    That is a healthy result, or a degraded one: a PINS peer confirmed on this
    association whose link answers ARP while its /health is briefly down.
    The watchdog owns recovery from that state; tearing the link down here
    (for example when pinsdaemon restarts) would only interrupt it. A pending
    identity gets the helper's built-in second probe instead of a failure.
    """
    try:
        probe = run_command([VIABILITY_SCRIPT, "--interface", interface, "--confirm-peer"],
                            capture_output=True, text=True, timeout=25)
        line = _viability_line(probe.stdout)
        if probe.returncode == 0 and line.startswith("PINS_WIFI_VIABILITY status=healthy "):
            return True
        if probe.returncode == 3 and line.startswith(
            "PINS_WIFI_VIABILITY status=degraded mode=pins-peer "
            "reason=pins_peer_arp_reachable_health_unavailable"
        ):
            print("Keeping the client Wi-Fi link to the verified PINS peer; "
                  "its /health is temporarily unavailable but the link answers ARP.")
            return True
        return False
    except (OSError, subprocess.TimeoutExpired):
        # Keep the same ordinary-router compatibility path as the watchdog.
        active = run_command(["nmcli", "-t", "-f", "UUID,TYPE,DEVICE", "connection", "show", "--active"],
                             capture_output=True, text=True, timeout=10)
        for line in active.stdout.splitlines():
            fields = line.split(":")
            if len(fields) != 3 or fields[1:] != ["802-11-wireless", interface]:
                continue
            mode = run_command(["nmcli", "-g", "802-11-wireless.mode", "connection", "show", "uuid", fields[0]],
                               capture_output=True, text=True, timeout=10)
            if mode.returncode == 0 and mode.stdout.strip() == "infrastructure":
                route = run_command(["ip", "-4", "route", "show", "default", "dev", interface],
                                    capture_output=True, text=True, timeout=10)
                return route.returncode == 0 and " via " in route.stdout
        return False


def saved_client_networks(interface):
    result = run_command([WIFI_PROFILE_SCRIPT, "--action", "list", "--client-iface", interface],
                         capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise RuntimeError("Could not read saved Wi-Fi networks")
    return [n for n in json.loads(result.stdout)["networks"] if n["compatible"] and n["auto_connect"]]


def _timestamp(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _age(now, value):
    """Seconds since a monotonic timestamp; None if missing or in the future."""
    stamp = _timestamp(value)
    if stamp is None or stamp > now:
        return None
    return now - stamp


def load_state():
    """Read the bounded background-retry state; anything invalid is empty."""
    try:
        metadata = os.lstat(AUTOMANAGE_STATE_FILE)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > MAX_STATE_BYTES:
            return {}
        with open(AUTOMANAGE_STATE_FILE, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def save_state(state):
    """Atomically replace the state file; failures only lose bookkeeping."""
    directory = os.path.dirname(AUTOMANAGE_STATE_FILE) or "."
    try:
        descriptor, temporary = tempfile.mkstemp(
            prefix=".pins-wifi-automanage.", dir=directory
        )
    except OSError:
        return
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(state, handle, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, AUTOMANAGE_STATE_FILE)
    except OSError:
        pass
    finally:
        try:
            os.unlink(temporary)
        except OSError:
            pass


def retry_failures(state):
    value = state.get("retry_failures")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return min(value, 16)


def retry_interval(state):
    return min(RETRY_SECONDS * (2 ** retry_failures(state)), MAX_RETRY_SECONDS)


def ap_station_count(hotspot):
    """Stations associated with the AP, or None if inspection failed."""
    try:
        stations = run_command(["iw", "dev", hotspot, "station", "dump"],
                               capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if stations.returncode:
        return None
    output = stations.stdout or ""
    count = sum(1 for line in output.splitlines() if line.startswith("Station "))
    if count == 0 and output.strip():
        return 1  # Unrecognized non-empty output means "in use" (fail closed).
    return count


def background_retry_decision(client, hotspot, now):
    """Decide whether a background saved-network retry may run now.

    Returns (allowed, reason, detail). The single-radio station check runs
    on every tick, before the time gates, so a host serving client rigs keeps
    an up-to-date "stations last seen" time even while retries are not due.
    """
    state = load_state()
    if client == hotspot and hotspot_is_ready(hotspot):
        # Single-radio retries interrupt AP access. Fail closed if station
        # inspection is unavailable; explicit UI retries remain possible.
        stations = ap_station_count(hotspot)
        if stations is None:
            return False, "station_inspection_failed", f"cannot inspect stations on {hotspot}"
        changed = stations != state.get("last_station_count")
        if changed:
            print(f"Hotspot on {hotspot} serves {stations} station(s).")
            state["last_station_count"] = stations
        if stations:
            state["stations_seen_at"] = now
        if changed or stations:
            save_state(state)
        if stations:
            return False, "stations_connected", f"{stations} station(s) connected to the hotspot on {hotspot}"
        seen_age = _age(now, state.get("stations_seen_at"))
        if seen_age is not None and seen_age < STATION_DEPARTURE_GRACE_SECONDS:
            left = int(STATION_DEPARTURE_GRACE_SECONDS - seen_age)
            return False, "stations_left_recently", f"a station left the hotspot recently; {left} s until retries resume"
    fallback_age = _age(now, state.get("fallback_activated_at"))
    if fallback_age is not None and fallback_age < RETRY_SECONDS:
        left = int(RETRY_SECONDS - fallback_age)
        return False, "fallback_dwell", f"fallback hotspot was enabled recently; first retry in {left} s"
    try:
        with open(RETRY_STATE_FILE, encoding="utf-8") as handle:
            previous = float(handle.read())
    except (OSError, ValueError):
        previous = 0
    interval = retry_interval(state)
    if 0 <= now - previous < interval:
        return False, "retry_interval", f"next retry within {int(interval - (now - previous))} s (interval {interval} s)"
    return True, "eligible", f"retry interval {interval} s"


def background_retry_allowed(client, hotspot, now):
    return background_retry_decision(client, hotspot, now)[0]


def note_decision(reason, detail):
    """Print a background decision only when it changes (one line per state)."""
    state = load_state()
    if state.get("last_decision") == reason:
        return
    state["last_decision"] = reason
    save_state(state)
    print(f"Background Wi-Fi retry deferred: {detail}.")


def record_fallback(now):
    """Called by the watchdog after it enabled the fallback AP successfully."""
    state = load_state()
    success_age = _age(now, state.get("last_success_at"))
    if success_age is not None and success_age < SHORT_LIVED_CLIENT_SECONDS:
        # The last background reconnect did not last: keep backing off.
        state["retry_failures"] = retry_failures(state) + 1
    else:
        state["retry_failures"] = 0
    state["fallback_activated_at"] = now
    state["last_success_at"] = None
    state["last_decision"] = None
    save_state(state)
    print(f"Fallback hotspot activation recorded; next background retry in at least "
          f"{max(RETRY_SECONDS, retry_interval(state))} s.")


def record_retry_result(now, succeeded):
    state = load_state()
    if succeeded:
        state["retry_failures"] = 0
        state["last_success_at"] = now
    else:
        state["retry_failures"] = retry_failures(state) + 1
    state["last_decision"] = None
    save_state(state)


def remember_attempt(now):
    with open(RETRY_STATE_FILE, "w", encoding="utf-8") as handle:
        handle.write(str(now))


def connect_saved_networks(client, hotspot):
    return run_command(wifi_connect_cmd("--saved-networks", "--client-iface", client,
                                       "--hotspot-iface", hotspot)).returncode == 0


def background_saved_network_transition(client, hotspot):
    """Background variant: wifi-connect.sh re-checks AP stations right before
    it tears the AP down and returns WIFI_CONNECT_DEFERRED if any appeared."""
    return run_command(wifi_connect_cmd("--saved-networks", "--require-idle-ap",
                                        "--client-iface", client,
                                        "--hotspot-iface", hotspot)).returncode

def load_config():
    for path in CONFIG_PATHS:
        if os.path.exists(path):
            try:
                with open(path, 'r') as f:
                    return json.load(f)
            except Exception as e:
                print(f"Error loading config from {path}: {e}")
    return None

def normalize_band(band):
    if not isinstance(band, str):
        return ""
    candidate = band.strip().lower()
    if candidate in {"2.4ghz", "bg"}:
        return "bg"
    if candidate in {"5ghz", "a"}:
        return "a"
    return ""

def connect_to_wifi(ssid, band=None, client_interface=DEFAULT_WIFI_INTERFACE, hotspot_interface=DEFAULT_WIFI_INTERFACE):
    print(f"Attempting to connect to {ssid} (Band: {band}, client={client_interface}, hotspot={hotspot_interface})...")
    try:
        normalized_band = normalize_band(band)
        args = wifi_connect_cmd(
            "--password-stdin",
            "--client-iface", client_interface,
            "--hotspot-iface", hotspot_interface,
            "--auto-connect", "yes",
            "--band", normalized_band,
            ssid,
        )

        result = subprocess.run(args, input="\n", text=True)
        return result.returncode == 0
            
    except Exception as e:
        print(f"Exception during connection: {e}")
        return False

def hotspot_is_ready(interface):
    try:
        active = subprocess.run(
            ["nmcli", "-t", "-f", "UUID,TYPE,DEVICE", "connection", "show", "--active"],
            capture_output=True,
            text=True,
            check=True,
        )
        for line in active.stdout.splitlines():
            fields = line.split(":", 2)
            if len(fields) != 3 or fields[1] != "802-11-wireless" or fields[2] != interface:
                continue
            mode = subprocess.run(
                ["nmcli", "-g", "802-11-wireless.mode", "connection", "show", "uuid", fields[0]],
                capture_output=True,
                text=True,
                check=False,
            )
            if mode.returncode != 0 or mode.stdout.strip() != "ap":
                continue
            addresses = subprocess.run(
                ["nmcli", "-g", "IP4.ADDRESS", "device", "show", interface],
                capture_output=True,
                text=True,
                check=False,
            )
            return addresses.returncode == 0 and any(
                address.strip().startswith("10.42.0.1/")
                for address in addresses.stdout.splitlines()
            )
    except (OSError, subprocess.CalledProcessError):
        return False
    return False

def start_hotspot(client_interface=DEFAULT_WIFI_INTERFACE, hotspot_interface=DEFAULT_WIFI_INTERFACE):
    if hotspot_is_ready(hotspot_interface):
        print(f"Fallback hotspot is already active on {hotspot_interface}.")
        return
    print(f"Starting hotspot on {hotspot_interface} (client iface: {client_interface})...")
    try:
        run_command(
            wifi_connect_cmd(
                "--hotspot",
                "--client-iface", client_interface,
                "--hotspot-iface", hotspot_interface,
            ),
            check=True,
        )
    except subprocess.CalledProcessError as e:
        print(f"Failed to start hotspot: {e}")
        sys.exit(1)

def main(background=False):
    config = load_config() or {}
    client_interface, hotspot_interface = resolve_wifi_interfaces(config)
    
    desired_mode = str(config.get("desired_mode", NETWORK_MODE_AUTO)).strip().lower()
    if desired_mode == NETWORK_MODE_HOTSPOT:
        print("Persistent hotspot mode is selected; skipping client Wi-Fi.")
        start_hotspot(client_interface, hotspot_interface)
        return

    now = time.monotonic()
    if background:
        allowed, reason, detail = background_retry_decision(client_interface, hotspot_interface, now)
        if not allowed:
            note_decision(reason, detail)
            return
    if client_is_healthy(client_interface):
        print("Keeping the healthy active client Wi-Fi connection.")
        return
    try:
        networks = saved_client_networks(client_interface)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        print("Saved Wi-Fi networks are unavailable; keeping hotspot fallback.")
        if not background:
            start_hotspot(client_interface, hotspot_interface)
        return
    if not networks and background:
        note_decision("no_saved_networks", "no eligible saved auto-connect network")
        return
    remember_attempt(now)
    if networks:
        print("Trying saved auto-connect networks in NetworkManager priority order.")
        # One coordinated transition releases the radio, scans, tries candidates,
        # and rolls back to the AP only after all eligible networks fail.
        if background:
            result = background_saved_network_transition(client_interface, hotspot_interface)
            if result == 0:
                record_retry_result(time.monotonic(), True)
                return
            if result == WIFI_CONNECT_DEFERRED:
                # Stations appeared between the gate and the AP teardown; the
                # AP was left untouched and the attempt is not a failure.
                note_decision("stations_connected", "a station joined the hotspot just before the retry")
                return
            record_retry_result(time.monotonic(), False)
            state = load_state()
            print(f"Saved network connection attempts failed; next background retry in "
                  f"{retry_interval(state)} s.")
        else:
            if connect_saved_networks(client_interface, hotspot_interface):
                record_retry_result(time.monotonic(), True)
                return
            print("Saved network connection attempts failed.")

    # Fallback to hotspot
    start_hotspot(client_interface, hotspot_interface)

if __name__ == "__main__":
    import fcntl
    parser = argparse.ArgumentParser()
    parser.add_argument("--background", action="store_true")
    parser.add_argument("--record-fallback", action="store_true",
                        help="Record a successful watchdog fallback AP activation.")
    args = parser.parse_args()
    if args.record_fallback:
        # Bookkeeping only; the watchdog calls this while it holds the lock.
        try:
            record_fallback(time.monotonic())
        except Exception as exc:
            print(f"Could not record fallback activation: {type(exc).__name__}")
            raise SystemExit(1)
        raise SystemExit(0)
    lock_path = "/run/pins-wifi-coordination.lock"
    inherited = False
    if os.environ.get("PINS_WIFI_COORDINATION_LOCK_HELD") == "1":
        try:
            inherited = os.path.samefile("/proc/self/fd/9", lock_path)
        except OSError:
            pass
    try:
        if inherited:
            main(args.background)
        else:
            with open(lock_path, "a") as lock:
                deadline = time.monotonic() + 30
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if args.background:
                            raise SystemExit(0)
                        if time.monotonic() >= deadline:
                            raise RuntimeError("Another Wi-Fi operation is in progress")
                        time.sleep(0.1)
                os.dup2(lock.fileno(), 9)
                os.environ["PINS_WIFI_COORDINATION_LOCK_HELD"] = "1"
                main(args.background)
    except Exception as exc:
        # Avoid subprocess details/credentials in job logs.
        print(f"Wi-Fi auto-management failed: {type(exc).__name__}")
        raise SystemExit(1)
