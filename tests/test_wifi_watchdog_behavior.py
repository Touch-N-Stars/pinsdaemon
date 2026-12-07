"""Behavioral tests for the Wi-Fi watchdog and the idle-AP transition guard.

The real shell scripts run against stub commands in a temporary directory:
no NetworkManager, radio, /run state or root privileges are touched.
"""

import os
import shutil
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
WATCHDOG = REPO_ROOT / "scripts" / "pins-wifi-watchdog.sh"
WIFI_CONNECT = REPO_ROOT / "scripts" / "wifi-connect.sh"

HEALTHY = (0, "PINS_WIFI_VIABILITY status=healthy mode=pins-peer reason=peer_identity_confirmed rig_id=pins-host")
PENDING = (2, "PINS_WIFI_VIABILITY status=pending mode=pins-peer reason=peer_identity_pending rig_id=pins-host")
DEGRADED = (3, "PINS_WIFI_VIABILITY status=degraded mode=pins-peer reason=pins_peer_arp_reachable_health_unavailable rig_id=pins-host")
UNAVAILABLE = (1, "PINS_WIFI_VIABILITY status=unhealthy mode=pins-peer reason=pins_health_unavailable")
UNREACHABLE = (1, "PINS_WIFI_VIABILITY status=unhealthy mode=pins-peer reason=pins_peer_unreachable rig_id=pins-host")
GRACE_EXPIRED = (1, "PINS_WIFI_VIABILITY status=unhealthy mode=pins-peer reason=pins_peer_health_grace_expired rig_id=pins-host")
GATEWAY_OK = (0, "PINS_WIFI_VIABILITY status=healthy mode=gateway reason=gateway_arp_reachable")


def _tools_available():
    return os.name == "posix" and all(shutil.which(tool) for tool in ("bash", "flock", "timeout"))


def _write_executable(path, content):
    path.write_text(textwrap.dedent(content).lstrip(), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class Rig:
    """One isolated watchdog instance (its own /run-equivalent directory)."""

    def __init__(self, root, name="rig"):
        self.root = Path(root) / name
        self.bin = self.root / "bin"
        self.bin.mkdir(parents=True)
        (self.root / "logs").mkdir()
        self.script = self.root / "pins-wifi-watchdog.sh"
        self.script.write_text(WATCHDOG.read_text(encoding="utf-8").replace("\r\n", "\n"), encoding="utf-8")
        (self.root / "wifi_config.json").write_text('{"desired_mode": "auto"}', encoding="utf-8")
        self.set_role("client")
        (self.root / "results").write_text("", encoding="utf-8")
        _write_executable(self.bin / "nmcli", f"""
            #!/bin/bash
            role="$(cat {self.root}/role)"
            if [[ "$*" == "-t -f UUID,TYPE,DEVICE connection show --active" ]]; then
                echo "profile-$role:802-11-wireless:wlan0"
            elif [[ "$1 $2" == "-g 802-11-wireless.mode" ]]; then
                [[ "$role" == "hotspot" ]] && echo ap || echo infrastructure
            fi
        """)
        _write_executable(self.bin / "logger", f"""
            #!/bin/bash
            shift 2
            printf '%s\\n' "$*" >> {self.root}/journal
        """)
        _write_executable(self.bin / "ip", "#!/bin/bash\nexit 0\n")  # no default route
        _write_executable(self.bin / "ping", "#!/bin/bash\nexit 1\n")
        _write_executable(self.bin / "chown", "#!/bin/bash\nexit 0\n")
        # Viability stub: pops "<rc>\t<output>" lines; "hang" simulates a stuck helper.
        _write_executable(self.root / "viability", f"""
            #!/bin/bash
            line="$(head -n1 {self.root}/results)"
            tail -n +2 {self.root}/results > {self.root}/results.next
            mv {self.root}/results.next {self.root}/results
            echo "$*" >> {self.root}/viability.calls
            if [[ "$line" == hang ]]; then exec sleep 30; fi
            printf '%s\\n' "${{line#*$'\\t'}}"
            exit "${{line%%$'\\t'*}}"
        """)
        _write_executable(self.root / "wifi-connect", f"""
            #!/bin/bash
            echo "$*" >> {self.root}/wifi-connect.calls
            rc="$(cat {self.root}/wifi-connect.rc 2>/dev/null || echo 0)"
            if [[ "$rc" == 0 && " $* " == *" --hotspot "* ]]; then echo hotspot > {self.root}/role; fi
            exit "$rc"
        """)
        _write_executable(self.root / "automanage", f"""
            #!/bin/bash
            echo "$* lock=$PINS_WIFI_COORDINATION_LOCK_HELD" >> {self.root}/automanage.calls
        """)

    def set_role(self, role):
        (self.root / "role").write_text(role, encoding="utf-8")

    def queue(self, *results):
        with open(self.root / "results", "a", encoding="utf-8") as handle:
            for result in results:
                handle.write(result if isinstance(result, str) else f"{result[0]}\t{result[1]}")
                handle.write("\n")

    def env(self, **extra):
        env = dict(os.environ)
        env.update(
            PATH=f"{self.bin}:{env.get('PATH', '/usr/bin:/bin')}",
            PINS_WIFI_COORDINATION_LOCK_FILE=str(self.root / "lock"),
            PINS_WIFI_WATCHDOG_STATE_FILE=str(self.root / "failures"),
            PINS_WIFI_WATCHDOG_STATUS_FILE=str(self.root / "status"),
            PINS_WIFI_PEER_STATE_FILE=str(self.root / "peer.json"),
            PINS_WIFI_WATCHDOG_CONFIG_FILE=str(self.root / "wifi_config.json"),
            PINS_WIFI_CONNECT_COMMAND=str(self.root / "wifi-connect"),
            PINS_WIFI_AUTOMANAGE_COMMAND=str(self.root / "automanage"),
            PINS_WIFI_VIABILITY_COMMAND=str(self.root / "viability"),
            PINSDAEMON_LOG_DIR=str(self.root / "logs"),
        )
        env.update(extra)
        return env

    def tick(self, **extra):
        result = subprocess.run(["bash", str(self.script)], env=self.env(**extra),
                                capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            raise AssertionError(f"watchdog exited {result.returncode}: {result.stderr}")
        return result

    def read(self, name):
        path = self.root / name
        return path.read_text(encoding="utf-8") if path.exists() else ""

    @property
    def failures(self):
        return int(self.read("failures").strip() or 0)

    @property
    def fallbacks(self):
        return [line for line in self.read("wifi-connect.calls").splitlines() if "--hotspot" in line]


@unittest.skipUnless(_tools_available(), "requires bash, flock and timeout (Linux)")
class WatchdogCountingTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.rig = Rig(self.directory.name)

    def run_sequence(self, *results, rig=None):
        rig = rig or self.rig
        rig.queue(*results)
        for _ in results:
            rig.tick()
        return rig

    def test_incident_sequence_timeout_pending_timeout_does_not_fall_back(self):
        # 20:09:42 unavailable, 20:09:56 pending, 20:10:12 unavailable.
        self.run_sequence(UNAVAILABLE, PENDING, UNAVAILABLE)
        self.assertEqual(self.rig.fallbacks, [])
        self.assertEqual(self.rig.failures, 1)
        self.assertIn("failure streak reset, identity confirmation pending", self.rig.read("journal"))

    def test_degraded_link_keeps_association_and_resets_streak(self):
        self.run_sequence(UNREACHABLE, UNREACHABLE, DEGRADED, DEGRADED, DEGRADED, UNREACHABLE)
        self.assertEqual(self.rig.fallbacks, [])
        self.assertEqual(self.rig.failures, 1)
        journal = self.rig.read("journal")
        self.assertEqual(journal.count("keeping association (degraded, bounded grace)"), 1,
                         "degraded is logged on entry, not on every tick")
        self.assertNotIn("restored", journal)

    def test_genuine_peer_loss_falls_back_after_threshold_and_records_dwell(self):
        self.run_sequence(UNREACHABLE, UNREACHABLE)
        self.assertEqual(self.rig.fallbacks, [])
        self.run_sequence(UNREACHABLE)
        self.assertEqual(len(self.rig.fallbacks), 1)
        self.assertIn("--hotspot --client-iface wlan0 --hotspot-iface wlan0", self.rig.fallbacks[0])
        self.assertEqual(self.rig.read("automanage.calls").strip(), "--record-fallback lock=1")
        self.assertEqual(self.rig.failures, 0)
        self.assertIn("/health and ARP both failed", self.rig.read("journal"))

    def test_grace_expiry_counts_as_failure_and_falls_back(self):
        self.run_sequence(DEGRADED, GRACE_EXPIRED, GRACE_EXPIRED, GRACE_EXPIRED)
        self.assertEqual(len(self.rig.fallbacks), 1)
        self.assertIn("beyond the grace period", self.rig.read("journal"))

    def test_failed_fallback_is_not_recorded_as_activation(self):
        (self.rig.root / "wifi-connect.rc").write_text("1", encoding="utf-8")
        self.run_sequence(UNREACHABLE, UNREACHABLE, UNREACHABLE)
        self.assertEqual(len(self.rig.fallbacks), 1)
        self.assertEqual(self.rig.read("automanage.calls"), "")
        self.assertIn("Failed to enable fallback hotspot", self.rig.read("journal"))

    def test_malformed_inconsistent_or_stuck_helper_fails_closed(self):
        cases = [
            (0, "garbage"),
            (0, "PINS_WIFI_VIABILITY status=pending mode=pins-peer reason=peer_identity_pending"),
            (2, "PINS_WIFI_VIABILITY status=healthy mode=pins-peer reason=peer_identity_confirmed"),
            (2, "PINS_WIFI_VIABILITY status=pending mode=pins-peer reason=pins_health_unavailable"),
            (3, "PINS_WIFI_VIABILITY status=degraded mode=gateway reason=pins_peer_arp_reachable_health_unavailable"),
            (2, ""),  # argparse error: usage on stderr, rc 2, no result line
            (0, "PINS_WIFI_VIABILITY status=healthy mode=pins-peer reason=x extra=field"),
            (5, "PINS_WIFI_VIABILITY status=unknown mode=pins-peer reason=x"),
        ]
        for result in cases:
            with self.subTest(result=result):
                rig = Rig(self.directory.name, name=f"case{cases.index(result)}")
                self.run_sequence(result, rig=rig)
                self.assertEqual(rig.failures, 1)
        rig = Rig(self.directory.name, name="stuck")
        rig.queue("hang")
        rig.tick(PINS_WIFI_VIABILITY_OUTER_TIMEOUT="1")
        self.assertEqual(rig.failures, 1)
        self.assertIn("checker_timeout", rig.read("journal"))

    def test_gateway_networks_keep_existing_behavior(self):
        self.run_sequence(UNAVAILABLE, GATEWAY_OK)
        self.assertEqual(self.rig.failures, 0)
        self.assertIn("Gateway connectivity restored on wlan0 after 1 failed check(s)", self.rig.read("journal"))

    def test_active_fallback_hotspot_runs_background_retry_under_lock(self):
        self.rig.set_role("hotspot")
        self.rig.tick()
        self.assertEqual(self.rig.read("automanage.calls").strip(), "--background lock=1")
        self.assertEqual(self.rig.read("viability.calls"), "")

    def test_forced_hotspot_mode_does_not_run_background_retry(self):
        (self.rig.root / "wifi_config.json").write_text('{"desired_mode": "hotspot"}', encoding="utf-8")
        self.rig.set_role("hotspot")
        self.rig.tick()
        self.assertEqual(self.rig.read("automanage.calls"), "")

    def test_two_clients_keep_independent_counters(self):
        rig2 = Rig(self.directory.name, name="rig2")
        rig3 = Rig(self.directory.name, name="rig3")
        # rig2 has interleaved /health blips; rig3 genuinely loses its link.
        rig2.queue(UNAVAILABLE, PENDING, DEGRADED, UNAVAILABLE, HEALTHY, UNAVAILABLE)
        rig3.queue(HEALTHY, UNREACHABLE, UNREACHABLE, UNREACHABLE, HEALTHY, HEALTHY)
        for _ in range(6):
            rig2.tick()
            rig3.tick()
        self.assertEqual(rig2.fallbacks, [])
        self.assertEqual(rig2.failures, 1)
        self.assertEqual(len(rig3.fallbacks), 1)
        self.assertEqual(rig2.read("automanage.calls"), "")

    def test_lock_contention_skips_tick_without_side_effects(self):
        self.rig.queue(UNREACHABLE)
        with open(self.rig.root / "lock", "w") as lock:
            holder = subprocess.Popen(["flock", "-x", str(self.rig.root / "lock"), "sleep", "5"])
            try:
                import time
                time.sleep(0.5)
                self.rig.tick()
            finally:
                holder.kill()
                holder.wait()
        self.assertEqual(self.rig.read("viability.calls"), "")
        self.assertEqual(self.rig.failures, 0)


@unittest.skipUnless(_tools_available(), "requires bash, flock and timeout (Linux)")
class IdleApTransitionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.script = self.root / "wifi-connect.sh"
        self.script.write_text(WIFI_CONNECT.read_text(encoding="utf-8").replace("\r\n", "\n"), encoding="utf-8")
        _write_executable(self.bin / "nmcli", f"""
            #!/bin/bash
            echo "$*" >> {self.root}/nmcli.calls
            case "$*" in
                "device status") echo "wlan0  wifi  connected  Hotspot" ;;
                "-t -f DEVICE,TYPE device status") echo "wlan0:wifi" ;;
                "-t -f UUID,TYPE,DEVICE connection show --active") echo "ap-uuid:802-11-wireless:wlan0" ;;
                "-t -f UUID,TYPE connection show") echo "ap-uuid:802-11-wireless" ;;
                "-g 802-11-wireless.mode connection show uuid ap-uuid") echo ap ;;
            esac
            exit 0
        """)
        _write_executable(self.root / "profile", f"#!/bin/bash\necho profile >> {self.root}/profile.calls\nexit 0\n")

    def run_connect(self, iw_script, *extra_args):
        if iw_script is not None:
            _write_executable(self.bin / "iw", iw_script)
        env = dict(os.environ)
        env.update(
            PATH=f"{self.bin}:/usr/bin:/bin",
            PINS_WIFI_COORDINATION_LOCK_FILE=str(self.root / "lock"),
            PINS_WIFI_PROFILE_COMMAND=str(self.root / "profile"),
            PINS_WIFI_VIABILITY_COMMAND=str(self.root / "missing-viability"),
            WIFI_CONFIG_FILE=str(self.root / "wifi_config.json"),
            HOTSPOT_CONFIG_FILE=str(self.root / "hotspot_config.json"),
            PINS_RIG_NAME_COMMAND=str(self.root / "missing-rig-name"),
        )
        return subprocess.run(
            ["bash", str(self.script), "--saved-networks", *extra_args,
             "--client-iface", "wlan0", "--hotspot-iface", "wlan0"],
            env=env, capture_output=True, text=True, timeout=30,
        )

    def ap_torn_down(self):
        calls = (self.root / "nmcli.calls").read_text(encoding="utf-8")
        return "connection down uuid ap-uuid" in calls or "connection delete uuid ap-uuid" in calls

    def test_station_present_at_teardown_defers_background_retry(self):
        result = self.run_connect("#!/bin/bash\necho 'Station 02:00:00:00:00:01 (on wlan0)'\n", "--require-idle-ap")
        self.assertEqual(result.returncode, 3)
        self.assertFalse(self.ap_torn_down())
        self.assertFalse((self.root / "profile.calls").exists())

    def test_station_inspection_failure_defers_background_retry(self):
        result = self.run_connect("#!/bin/bash\nexit 1\n", "--require-idle-ap")
        self.assertEqual(result.returncode, 3)
        self.assertFalse(self.ap_torn_down())

    def test_idle_ap_proceeds_with_coordinated_transition(self):
        result = self.run_connect("#!/bin/bash\nexit 0\n", "--require-idle-ap")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.ap_torn_down())
        self.assertTrue((self.root / "profile.calls").exists())

    def test_explicit_request_keeps_documented_behavior_with_stations(self):
        result = self.run_connect("#!/bin/bash\necho 'Station 02:00:00:00:00:01 (on wlan0)'\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.ap_torn_down())


if __name__ == "__main__":
    unittest.main()
