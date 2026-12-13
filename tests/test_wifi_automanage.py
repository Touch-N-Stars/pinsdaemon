import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "scripts" / "wifi-automanage.py"
SPEC = importlib.util.spec_from_file_location("wifi_automanage", MODULE_PATH)
wifi_automanage = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(wifi_automanage)


class WifiAutomanageTests(unittest.TestCase):
    def test_normalize_band_accepts_api_and_nmcli_values(self):
        self.assertEqual(wifi_automanage.normalize_band("2.4GHz"), "bg")
        self.assertEqual(wifi_automanage.normalize_band("5GHz"), "a")
        self.assertEqual(wifi_automanage.normalize_band("bg"), "bg")
        self.assertEqual(wifi_automanage.normalize_band("a"), "a")
        self.assertEqual(wifi_automanage.normalize_band(None), "")
        self.assertEqual(wifi_automanage.normalize_band("auto"), "")

    def test_auto_mode_attempts_saved_profile_without_ap_mode_prescan(self):
        config = {
            "desired_mode": "auto",
            "ssid": "Home WiFi",
            "auto_connect": True,
            "band": "5GHz",
            "client_interface": "wlan0",
            "hotspot_interface": "wlan0",
        }

        with patch.object(wifi_automanage, "load_config", return_value=config), patch.object(
            wifi_automanage, "resolve_wifi_interfaces", return_value=("wlan0", "wlan0")
        ), patch.object(wifi_automanage, "connect_to_wifi", return_value=True) as connect, patch.object(
            wifi_automanage, "start_hotspot"
        ) as start_hotspot:
            with patch.object(wifi_automanage, "client_is_healthy", return_value=False), patch.object(
                wifi_automanage, "saved_client_networks", return_value=[{"uuid": "saved"}]
            ), patch.object(wifi_automanage, "remember_attempt"), patch.object(
                wifi_automanage, "connect_saved_networks", return_value=True
            ) as saved_connect:
                wifi_automanage.main()
        saved_connect.assert_called_once_with("wlan0", "wlan0")
        connect.assert_not_called()
        start_hotspot.assert_not_called()

    def test_failed_saved_profile_activation_falls_back_to_hotspot(self):
        config = {
            "desired_mode": "auto",
            "ssid": "Unavailable WiFi",
            "auto_connect": True,
            "band": None,
        }

        with patch.object(wifi_automanage, "load_config", return_value=config), patch.object(
            wifi_automanage, "resolve_wifi_interfaces", return_value=("wlan0", "wlan0")
        ), patch.object(wifi_automanage, "connect_to_wifi", return_value=False) as connect, patch.object(
            wifi_automanage, "start_hotspot"
        ) as start_hotspot:
            with patch.object(wifi_automanage, "client_is_healthy", return_value=False), patch.object(
                wifi_automanage, "saved_client_networks", return_value=[{"uuid": "saved"}]
            ), patch.object(wifi_automanage, "remember_attempt"), patch.object(
                wifi_automanage, "connect_saved_networks", return_value=False
            ) as saved_connect:
                wifi_automanage.main()

        saved_connect.assert_called_once_with("wlan0", "wlan0")
        connect.assert_not_called()
        start_hotspot.assert_called_once_with("wlan0", "wlan0")

    def test_existing_verified_hotspot_is_not_recreated(self):
        with patch.object(wifi_automanage, "hotspot_is_ready", return_value=True), patch.object(
            wifi_automanage.subprocess, "run"
        ) as run:
            wifi_automanage.start_hotspot("wlan0", "wlan0")

        run.assert_not_called()


class IsolatedState(unittest.TestCase):
    """Runs every test against temporary state files, never /run."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.retry_file = root / "last-attempt"
        self.state_file = root / "state.json"
        for name, value in (("RETRY_STATE_FILE", str(self.retry_file)),
                            ("AUTOMANAGE_STATE_FILE", str(self.state_file))):
            patcher = patch.object(wifi_automanage, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        printer = patch("builtins.print")
        self.printed = printer.start()
        self.addCleanup(printer.stop)

    def stations(self, output="", returncode=0):
        return patch.object(
            wifi_automanage, "run_command",
            return_value=subprocess.CompletedProcess([], returncode, output, ""),
        )

    def decision(self, now, client="wlan0", hotspot="wlan0"):
        return wifi_automanage.background_retry_decision(client, hotspot, now)


class FallbackDwellTests(IsolatedState):
    def test_new_fallback_blocks_retry_although_last_attempt_is_old(self):
        wifi_automanage.remember_attempt(100.0)
        wifi_automanage.record_fallback(1000.0)
        with patch.object(wifi_automanage, "hotspot_is_ready", return_value=True), self.stations():
            self.assertEqual(self.decision(1010.0)[:2], (False, "fallback_dwell"))
            self.assertEqual(self.decision(1119.0)[:2], (False, "fallback_dwell"))
            self.assertTrue(self.decision(1120.0)[0])

    def test_recurring_watchdog_ticks_do_not_extend_the_dwell(self):
        wifi_automanage.record_fallback(1000.0)
        with patch.object(wifi_automanage, "hotspot_is_ready", return_value=True), self.stations():
            for tick in range(1000, 1120, 10):
                self.assertFalse(self.decision(float(tick))[0])
            self.assertTrue(self.decision(1121.0)[0])
        self.assertEqual(json.loads(self.state_file.read_text())["fallback_activated_at"], 1000.0)

    def test_missing_or_corrupt_state_keeps_the_previous_retry_schedule(self):
        for content in (None, "{broken", "[]", json.dumps({"fallback_activated_at": "soon", "retry_failures": -4})):
            with self.subTest(content=content):
                if content is None:
                    self.state_file.unlink(missing_ok=True)
                else:
                    self.state_file.write_text(content)
                self.retry_file.unlink(missing_ok=True)
                with patch.object(wifi_automanage, "hotspot_is_ready", return_value=False):
                    self.assertFalse(self.decision(100.0)[0], "first 120 s after boot as before")
                    self.assertTrue(self.decision(500.0)[0])

    def test_marker_from_the_future_is_ignored(self):
        self.state_file.write_text(json.dumps({"fallback_activated_at": 99999.0}))
        with patch.object(wifi_automanage, "hotspot_is_ready", return_value=False):
            self.assertTrue(self.decision(500.0)[0])

    def test_record_fallback_writes_marker_and_resets_logging(self):
        self.state_file.write_text(json.dumps({"last_decision": "retry_interval"}))
        wifi_automanage.record_fallback(4321.0)
        state = json.loads(self.state_file.read_text())
        self.assertEqual(state["fallback_activated_at"], 4321.0)
        self.assertIsNone(state["last_decision"])
        self.assertEqual(self.state_file.stat().st_size < wifi_automanage.MAX_STATE_BYTES, True)

    def test_cli_exposes_record_fallback_before_taking_the_lock(self):
        source = MODULE_PATH.read_text(encoding="utf-8")
        cli = source.split('if __name__ == "__main__":', 1)[1]
        self.assertLess(cli.index("args.record_fallback"), cli.index("lock_path ="))


class RetryBackoffTests(IsolatedState):
    def test_unproductive_retries_back_off_to_a_cap_and_success_resets(self):
        intervals = []
        for _ in range(6):
            intervals.append(wifi_automanage.retry_interval(wifi_automanage.load_state()))
            wifi_automanage.record_retry_result(0.0, False)
        self.assertEqual(intervals, [120, 240, 480, 600, 600, 600])
        wifi_automanage.record_retry_result(10.0, True)
        self.assertEqual(wifi_automanage.retry_interval(wifi_automanage.load_state()), 120)

    def test_reconnect_that_fails_again_quickly_keeps_backing_off(self):
        wifi_automanage.record_retry_result(1000.0, True)
        wifi_automanage.record_fallback(1100.0)  # failed again after 100 s
        self.assertEqual(wifi_automanage.retry_interval(wifi_automanage.load_state()), 240)
        wifi_automanage.record_retry_result(1400.0, True)
        wifi_automanage.record_fallback(1400.0 + 3600)  # lasted an hour
        self.assertEqual(wifi_automanage.retry_interval(wifi_automanage.load_state()), 120)

    def test_backoff_interval_gates_background_retry(self):
        wifi_automanage.record_retry_result(0.0, False)
        wifi_automanage.remember_attempt(1000.0)
        with patch.object(wifi_automanage, "hotspot_is_ready", return_value=False):
            self.assertEqual(self.decision(1200.0)[:2], (False, "retry_interval"))
            self.assertTrue(self.decision(1240.0)[0])


class StationGuardTests(IsolatedState):
    def test_stations_or_failed_inspection_block_single_radio_retry(self):
        with patch.object(wifi_automanage, "hotspot_is_ready", return_value=True):
            with self.stations("Station 02:00:00:00:00:01 (on wlan0)\n\tinactive time: 10 ms\n"):
                self.assertEqual(self.decision(1000.0)[:2], (False, "stations_connected"))
            with self.stations("", returncode=1):
                self.assertEqual(self.decision(2000.0)[:2], (False, "station_inspection_failed"))
            with patch.object(wifi_automanage, "run_command", side_effect=OSError("iw missing")):
                self.assertEqual(self.decision(2000.0)[:2], (False, "station_inspection_failed"))
            with self.stations("garbage the parser does not know"):
                self.assertEqual(self.decision(2000.0)[:2], (False, "stations_connected"))

    def test_host_waits_after_last_station_left(self):
        with patch.object(wifi_automanage, "hotspot_is_ready", return_value=True):
            with self.stations("Station 02:00:00:00:00:01 (on wlan0)\nStation 02:00:00:00:00:02 (on wlan0)\n"):
                self.assertFalse(self.decision(1000.0)[0])
            with self.stations("Station 02:00:00:00:00:02 (on wlan0)\n"):
                self.assertEqual(self.decision(1100.0)[:2], (False, "stations_connected"))
            with self.stations(""):
                self.assertEqual(self.decision(1200.0)[:2], (False, "stations_left_recently"))
                self.assertEqual(self.decision(1399.0)[:2], (False, "stations_left_recently"))
                self.assertTrue(self.decision(1400.0)[0])

    def test_station_count_changes_are_logged_once(self):
        with patch.object(wifi_automanage, "hotspot_is_ready", return_value=True):
            with self.stations("Station 02:00:00:00:00:01 (on wlan0)\n"):
                self.decision(1000.0)
                self.decision(1010.0)
        messages = [call.args[0] for call in self.printed.call_args_list]
        self.assertEqual(messages.count("Hotspot on wlan0 serves 1 station(s)."), 1)

    def background_main(self, transition_result, now=5000.0):
        config = {"desired_mode": "auto"}
        with patch.object(wifi_automanage, "load_config", return_value=config), patch.object(
            wifi_automanage, "resolve_wifi_interfaces", return_value=("wlan0", "wlan0")
        ), patch.object(wifi_automanage, "hotspot_is_ready", return_value=True), self.stations(""), patch.object(
            wifi_automanage, "client_is_healthy", return_value=False
        ), patch.object(
            wifi_automanage, "saved_client_networks", return_value=[{"uuid": "saved"}]
        ), patch.object(
            wifi_automanage, "background_saved_network_transition", return_value=transition_result
        ) as transition, patch.object(wifi_automanage, "start_hotspot") as hotspot, patch.object(
            wifi_automanage.time, "monotonic", return_value=now
        ):
            wifi_automanage.main(background=True)
        return transition, hotspot

    def test_station_arriving_before_teardown_defers_without_penalty(self):
        transition, hotspot = self.background_main(wifi_automanage.WIFI_CONNECT_DEFERRED)
        transition.assert_called_once_with("wlan0", "wlan0")
        hotspot.assert_not_called()
        self.assertEqual(wifi_automanage.retry_failures(wifi_automanage.load_state()), 0)

    def test_failed_background_retry_restores_hotspot_and_backs_off(self):
        _transition, hotspot = self.background_main(1)
        hotspot.assert_called_once_with("wlan0", "wlan0")
        self.assertEqual(wifi_automanage.retry_interval(wifi_automanage.load_state()), 240)

    def test_successful_background_retry_resets_backoff(self):
        wifi_automanage.record_retry_result(0.0, False)
        _transition, hotspot = self.background_main(0)
        hotspot.assert_not_called()
        self.assertEqual(wifi_automanage.retry_interval(wifi_automanage.load_state()), 120)

    def test_background_transition_requests_idle_ap_recheck(self):
        with patch.object(wifi_automanage, "run_command",
                          return_value=subprocess.CompletedProcess([], 3)) as run, patch.object(
            wifi_automanage.os, "geteuid", return_value=0, create=True
        ):
            self.assertEqual(wifi_automanage.background_saved_network_transition("wlan0", "wlan0"), 3)
        self.assertIn("--require-idle-ap", run.call_args.args[0])

    def test_manual_request_ignores_background_dwell_and_station_gates(self):
        wifi_automanage.record_fallback(4990.0)
        config = {"desired_mode": "auto"}
        with patch.object(wifi_automanage, "load_config", return_value=config), patch.object(
            wifi_automanage, "resolve_wifi_interfaces", return_value=("wlan0", "wlan0")
        ), patch.object(wifi_automanage, "client_is_healthy", return_value=False), patch.object(
            wifi_automanage, "saved_client_networks", return_value=[{"uuid": "saved"}]
        ), patch.object(wifi_automanage, "connect_saved_networks", return_value=True) as connect, patch.object(
            wifi_automanage, "background_retry_decision"
        ) as gate, patch.object(wifi_automanage.time, "monotonic", return_value=5000.0):
            wifi_automanage.main(background=False)
        connect.assert_called_once_with("wlan0", "wlan0")
        gate.assert_not_called()

    def test_forced_hotspot_mode_never_retries_clients(self):
        with patch.object(wifi_automanage, "load_config", return_value={"desired_mode": "hotspot"}), patch.object(
            wifi_automanage, "resolve_wifi_interfaces", return_value=("wlan0", "wlan0")
        ), patch.object(wifi_automanage, "start_hotspot") as hotspot, patch.object(
            wifi_automanage, "background_retry_decision"
        ) as gate, patch.object(wifi_automanage, "client_is_healthy") as health:
            wifi_automanage.main(background=True)
        hotspot.assert_called_once_with("wlan0", "wlan0")
        gate.assert_not_called()
        health.assert_not_called()


class ClientHealthTests(unittest.TestCase):
    def probe(self, returncode, stdout):
        return patch.object(
            wifi_automanage, "run_command",
            return_value=subprocess.CompletedProcess([], returncode, stdout, ""),
        )

    def test_healthy_and_degraded_verified_peer_are_kept(self):
        with patch("builtins.print"):
            for code, line, expected in (
                (0, "PINS_WIFI_VIABILITY status=healthy mode=pins-peer reason=peer_identity_confirmed rig_id=pins-a", True),
                (0, "PINS_WIFI_VIABILITY status=healthy mode=gateway reason=gateway_reachable", True),
                (3, "PINS_WIFI_VIABILITY status=degraded mode=pins-peer reason=pins_peer_arp_reachable_health_unavailable rig_id=pins-a", True),
                (2, "PINS_WIFI_VIABILITY status=pending mode=pins-peer reason=peer_identity_pending rig_id=pins-a", False),
                (1, "PINS_WIFI_VIABILITY status=unhealthy mode=pins-peer reason=pins_peer_health_grace_expired rig_id=pins-a", False),
                (0, "PINS_WIFI_VIABILITY status=degraded mode=pins-peer reason=pins_peer_arp_reachable_health_unavailable", False),
                (3, "PINS_WIFI_VIABILITY status=healthy mode=pins-peer reason=x", False),
                (0, "", False),
            ):
                with self.subTest(code=code, line=line), self.probe(code, line + "\n") as run:
                    self.assertEqual(wifi_automanage.client_is_healthy("wlan0"), expected)
                    self.assertIn("--confirm-peer", run.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
