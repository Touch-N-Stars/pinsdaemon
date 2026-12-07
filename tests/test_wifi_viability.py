import importlib.util
import ipaddress
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "pins-wifi-viability.py"
SPEC = importlib.util.spec_from_file_location("pins_wifi_viability", SCRIPT)
viability = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = viability
SPEC.loader.exec_module(viability)


class FakeProbe:
    def __init__(
        self,
        *,
        snapshot=True,
        gateway=None,
        gateway_reachable=True,
        arp_reachable=False,
        dhcp_server="10.42.0.1",
        peer_rig_id="pins-host",
        local_addresses=(),
    ):
        self.snapshot = (
            viability.ClientSnapshot(
                profile_uuid="client-profile",
                activation_timestamp="1234",
                addresses=(ipaddress.IPv4Interface("10.42.0.38/24"),),
                active_connection="/org/freedesktop/NetworkManager/ActiveConnection/7",
            )
            if snapshot
            else None
        )
        # None -> transport failure; "invalid" -> a non-pinsdaemon answer.
        self.health_kind = None
        self.gateway = ipaddress.IPv4Address(gateway) if gateway else None
        self.gateway_reachable = gateway_reachable
        self.arp_reachable = arp_reachable
        self.arp_requests = 0
        self.server = ipaddress.IPv4Address(dhcp_server) if dhcp_server else None
        self.peer_rig_id = peer_rig_id
        self.local_addresses = {
            ipaddress.IPv4Address(address) for address in local_addresses
        }
        self.gateway_pings = 0
        self.health_requests = 0

    def client_snapshot(self, _interface):
        return self.snapshot

    def default_gateway(self, _interface):
        return self.gateway

    def ping_gateway(self, _interface, _gateway, _timeout):
        self.gateway_pings += 1
        return self.gateway_reachable

    def dhcp_server(self, _interface):
        return self.server

    def arp_gateway(self, _interface, _gateway, _timeout):
        self.arp_requests += 1
        return self.arp_reachable

    def local_ipv4_addresses(self):
        return self.local_addresses

    def peer_health_check(self, _server, _interface, _timeout):
        self.health_requests += 1
        if self.health_kind == "invalid":
            return viability.HealthOutcome(viability.HEALTH_INVALID)
        if not self.peer_rig_id:
            return viability.HealthOutcome(viability.HEALTH_UNAVAILABLE)
        return viability.HealthOutcome(viability.HEALTH_OK, self.peer_rig_id)


class Clock:
    """Controllable CLOCK_MONOTONIC stand-in."""

    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class ScriptedSystemProbe(viability.SystemProbe):
    def __init__(
        self,
        *,
        mode="infrastructure",
        state="100 (connected)",
        device_uuid="client-profile",
        addresses=("10.42.0.38/24",),
        mode_query_ok=True,
        timestamp=("1234",),
        active_path=("/org/freedesktop/NetworkManager/ActiveConnection/7",),
    ):
        self.values = {
            "802-11-wireless.mode": [mode] if mode else [],
            "GENERAL.STATE": [state] if state else [],
            "GENERAL.CON-UUID": [device_uuid] if device_uuid else [],
            "GENERAL.CON-PATH": list(active_path),
            "IP4.ADDRESS": list(addresses),
            "connection.timestamp": list(timestamp),
        }
        self.mode_query_ok = mode_query_ok

    def _run(self, command, timeout=10):
        del timeout
        if command[:2] == ["nmcli", "-t"]:
            stdout = "client-profile:802-11-wireless:wlan0\n"
            return viability.subprocess.CompletedProcess(command, 0, stdout, "")
        if command[:2] == ["nmcli", "-g"]:
            if command[2] == "802-11-wireless.mode" and not self.mode_query_ok:
                return viability.subprocess.CompletedProcess(command, 10, "", "failed")
            stdout = "\n".join(self.values.get(command[2], []))
            if stdout:
                stdout += "\n"
            return viability.subprocess.CompletedProcess(command, 0, stdout, "")
        return viability.subprocess.CompletedProcess(command, 1, "", "unsupported")


class WifiViabilityTests(unittest.TestCase):
    def test_icmp_filtered_router_with_fresh_arp_reply_stays_healthy(self):
        with tempfile.TemporaryDirectory() as directory:
            probe = FakeProbe(gateway="10.42.0.1", gateway_reachable=False, arp_reachable=True)
            result = self.evaluate(probe, Path(directory) / "peer", Path(directory) / "rig")
        self.assertTrue(result.healthy)
        self.assertEqual(result.reason, "gateway_arp_reachable")
        self.assertEqual(probe.arp_requests, 1)
        self.assertEqual(probe.health_requests, 0)

    def test_arp_cannot_accept_inactive_offlink_or_local_gateway(self):
        for options in (
            {"snapshot": False, "gateway": "10.42.0.1"},
            {"gateway": "192.168.1.1"},
            {"gateway": "10.42.0.38"},
            {"gateway": "10.42.0.1", "local_addresses": ("10.42.0.1",)},
        ):
            with self.subTest(options=options), tempfile.TemporaryDirectory() as directory:
                probe = FakeProbe(**options, gateway_reachable=False, arp_reachable=True)
                result = self.evaluate(probe, Path(directory) / "peer", Path(directory) / "rig")
                self.assertFalse(result.healthy)
                self.assertEqual(probe.arp_requests, 0)

    def test_dead_onlink_gateway_still_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            probe = FakeProbe(gateway="10.42.0.1", gateway_reachable=False)
            result = self.evaluate(probe, Path(directory) / "peer", Path(directory) / "rig")
        self.assertFalse(result.healthy)
        self.assertEqual(probe.arp_requests, 1)

    def test_arp_probe_is_interface_bound_and_bounded_and_fails_closed(self):
        probe = viability.SystemProbe()
        for code in (0, 1, 124):
            with self.subTest(code=code), patch.object(probe, "_run", return_value=viability.subprocess.CompletedProcess([], code)) as run:
                self.assertEqual(probe.arp_gateway("wlan0", ipaddress.IPv4Address("192.168.1.1"), 2), code == 0)
                run.assert_called_once_with(
                    ["arping", "-q", "-f", "-I", "wlan0", "-c", "1", "-w", "2", "192.168.1.1"], timeout=4,
                )

    def evaluate(self, probe, state, local_rig):
        return viability.validate_once(
            probe,
            interface="wlan0",
            peer_state_file=state,
            local_rig_name_file=local_rig,
            ping_timeout=2,
            health_timeout=1.0,
            probe_gateway=True,
        )

    def test_home_wifi_keeps_existing_gateway_probe_and_never_uses_peer_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "peer.json"
            local = Path(directory) / "rig-name"
            probe = FakeProbe(
                gateway="192.168.1.1",
                gateway_reachable=True,
                dhcp_server="192.168.1.1",
            )

            result = self.evaluate(probe, state, local)

        self.assertTrue(result.healthy)
        self.assertEqual(result.mode, "gateway")
        self.assertEqual(probe.gateway_pings, 1)
        self.assertEqual(probe.health_requests, 0)

    def test_gateway_path_does_not_add_networkmanager_profile_requirements(self):
        with tempfile.TemporaryDirectory() as directory:
            probe = FakeProbe(
                snapshot=False,
                gateway="192.168.1.1",
                gateway_reachable=True,
            )
            result = self.evaluate(
                probe,
                Path(directory) / "peer.json",
                Path(directory) / "rig-name",
            )

        self.assertTrue(result.healthy)
        self.assertEqual(result.mode, "gateway")
        self.assertEqual(probe.gateway_pings, 1)
        self.assertEqual(probe.health_requests, 0)

    def test_connection_commit_accepts_gateway_without_changing_initial_probe(self):
        with tempfile.TemporaryDirectory() as directory:
            probe = FakeProbe(
                snapshot=False,
                gateway="192.168.1.1",
                gateway_reachable=False,
            )
            result = viability.validate_once(
                probe,
                interface="wlan0",
                peer_state_file=Path(directory) / "peer.json",
                local_rig_name_file=Path(directory) / "rig-name",
                ping_timeout=2,
                health_timeout=1.0,
                probe_gateway=False,
            )

        self.assertTrue(result.healthy)
        self.assertEqual(result.reason, "gateway_present")
        self.assertEqual(probe.gateway_pings, 0)
        self.assertEqual(probe.health_requests, 0)

    def test_unreachable_advertised_gateway_is_not_reclassified_as_pins_peer(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "peer.json"
            state.write_text('{"rig_id":"stale"}', encoding="utf-8")
            probe = FakeProbe(gateway="192.168.1.1", gateway_reachable=False)

            result = self.evaluate(probe, state, Path(directory) / "rig-name")

            self.assertFalse(state.exists())
        self.assertFalse(result.healthy)
        self.assertEqual(result.mode, "gateway")
        self.assertEqual(result.reason, "gateway_unreachable")
        self.assertEqual(probe.health_requests, 0)

    def test_failed_route_probe_cannot_fall_through_to_peer_validation(self):
        class FailedRouteProbe(FakeProbe):
            def default_gateway(self, _interface):
                raise viability.ProbeFailure("failed")

        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "peer.json"
            state.write_text('{"confirmed":true}', encoding="utf-8")
            probe = FailedRouteProbe()
            result = self.evaluate(probe, state, Path(directory) / "rig-name")

            self.assertFalse(state.exists())
        self.assertFalse(result.healthy)
        self.assertEqual(result.reason, "default_route_probe_failed")
        self.assertEqual(probe.health_requests, 0)

    def test_local_only_pins_peer_requires_same_identity_across_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "peer.json"
            local = Path(directory) / "rig-name"
            local.write_text("pins-client\n", encoding="utf-8")
            probe = FakeProbe(peer_rig_id="pins-host")

            first = self.evaluate(probe, state, local)
            second = self.evaluate(probe, state, local)
            persisted = json.loads(state.read_text(encoding="utf-8"))

        self.assertTrue(first.pending)
        self.assertEqual(first.reason, "peer_identity_pending")
        self.assertTrue(second.healthy)
        self.assertEqual(second.mode, "pins-peer")
        self.assertEqual(second.rig_id, "pins-host")
        self.assertTrue(persisted["confirmed"])
        self.assertEqual(probe.health_requests, 2)

    def test_changed_peer_identity_needs_fresh_confirmation(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "peer.json"
            local = Path(directory) / "rig-name"
            probe = FakeProbe(peer_rig_id="pins-one")
            self.evaluate(probe, state, local)
            self.assertTrue(self.evaluate(probe, state, local).healthy)

            probe.peer_rig_id = "pins-two"
            changed = self.evaluate(probe, state, local)
            confirmed = self.evaluate(probe, state, local)

        self.assertTrue(changed.pending)
        self.assertTrue(confirmed.healthy)
        self.assertEqual(confirmed.rig_id, "pins-two")

    def test_stale_matching_identity_does_not_skip_a_fresh_confirmation(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "peer.json"
            state.write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "interface": "wlan0",
                        "profile_uuid": "client-profile",
                        "activation_timestamp": "1234",
                        "dhcp_server": "10.42.0.1",
                        "rig_id": "pins-host",
                        "confirmed": True,
                        "observed_at": 1,
                    }
                ),
                encoding="utf-8",
            )
            with patch.object(viability.time, "time", return_value=100):
                result = self.evaluate(
                    FakeProbe(peer_rig_id="pins-host"),
                    state,
                    Path(directory) / "rig-name",
                )

        self.assertTrue(result.pending)
        self.assertEqual(result.reason, "peer_identity_pending")

    def test_missing_active_infrastructure_client_cannot_be_accepted(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "peer.json"
            probe = FakeProbe(snapshot=False)
            result = self.evaluate(probe, state, Path(directory) / "rig-name")

        self.assertFalse(result.healthy)
        self.assertEqual(result.reason, "active_infrastructure_client_required")
        self.assertEqual(probe.health_requests, 0)

    def test_dhcp_server_must_be_known_and_on_link(self):
        for server, reason in (
            (None, "dhcp_server_unknown"),
            ("192.168.50.1", "dhcp_server_not_on_link"),
            ("10.42.0.38", "dhcp_server_is_local_address:10.42.0.38"),
        ):
            with self.subTest(server=server), tempfile.TemporaryDirectory() as directory:
                probe = FakeProbe(dhcp_server=server)
                result = self.evaluate(
                    probe,
                    Path(directory) / "peer.json",
                    Path(directory) / "rig-name",
                )
                self.assertFalse(result.healthy)
                self.assertEqual(result.reason, reason)
                self.assertEqual(probe.health_requests, 0)

    # The original policy deleted the peer state on any failed /health
    # request, so "timeout -> valid answer -> timeout" produced
    # unhealthy/pending/unhealthy: three watchdog strikes although the peer
    # answered. The tests below replace that assertion with the retention
    # and invalidation rules.

    def confirmed_peer(self, directory, clock, **probe_options):
        state = Path(directory) / "peer.json"
        local = Path(directory) / "rig-name"
        local.write_text("pins-client\n", encoding="utf-8")
        probe = FakeProbe(peer_rig_id="pins-host", **probe_options)
        self.assertTrue(self.evaluate(probe, state, local).pending)
        clock.advance(10)
        self.assertTrue(self.evaluate(probe, state, local).healthy)
        return probe, state, local

    def test_transient_health_failure_keeps_confirmed_identity_without_refreshing_it(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as directory, patch.object(viability.time, "monotonic", clock):
            probe, state, local = self.confirmed_peer(directory, clock)
            confirmed_at = json.loads(state.read_text(encoding="utf-8"))["observed_at"]

            clock.advance(10)
            probe.peer_rig_id = None
            failed = self.evaluate(probe, state, local)
            kept = json.loads(state.read_text(encoding="utf-8"))

            clock.advance(10)
            probe.peer_rig_id = "pins-host"
            restored = self.evaluate(probe, state, local)

        self.assertFalse(failed.healthy)
        self.assertEqual(failed.reason, "pins_peer_unreachable")  # ARP also failed
        self.assertEqual(kept["observed_at"], confirmed_at)
        self.assertEqual(kept["verified_rig_id"], "pins-host")
        self.assertTrue(restored.healthy, "same peer within 30 s needs no new confirmation")
        self.assertEqual(restored.reason, "peer_identity_confirmed")

    def test_timeout_then_valid_answer_is_pending_not_a_failure(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as directory, patch.object(viability.time, "monotonic", clock):
            state = Path(directory) / "peer.json"
            local = Path(directory) / "rig-name"
            probe = FakeProbe(peer_rig_id=None)
            first = self.evaluate(probe, state, local)
            clock.advance(15)
            probe.peer_rig_id = "pins-host"
            second = self.evaluate(probe, state, local)
            clock.advance(15)
            probe.peer_rig_id = None
            third = self.evaluate(probe, state, local)
            clock.advance(15)
            probe.peer_rig_id = "pins-host"
            fourth = self.evaluate(probe, state, local)

        self.assertEqual(
            [r.status for r in (first, second, third, fourth)],
            ["unhealthy", "pending", "unhealthy", "healthy"],
        )
        self.assertEqual(second.exit_code, 2)
        self.assertEqual(probe.arp_requests, 0, "an unconfirmed peer never gets ARP retention")

    def test_confirmed_peer_with_arp_reachable_link_is_degraded_within_grace(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as directory, patch.object(viability.time, "monotonic", clock):
            probe, state, local = self.confirmed_peer(directory, clock, arp_reachable=True)
            confirmed_at = json.loads(state.read_text(encoding="utf-8"))["observed_at"]
            probe.peer_rig_id = None
            results = []
            for _ in range(12):  # 12 x 15 s = 180 s, the default grace
                clock.advance(15)
                results.append(self.evaluate(probe, state, local))
            persisted = json.loads(state.read_text(encoding="utf-8"))
            clock.advance(15)
            expired = self.evaluate(probe, state, local)

        for result in results:
            self.assertEqual(result.status, "degraded")
            self.assertEqual(result.reason, "pins_peer_arp_reachable_health_unavailable")
            self.assertEqual(result.rig_id, "pins-host")
            self.assertEqual(result.exit_code, 3)
            self.assertFalse(result.healthy)
        self.assertEqual(persisted["observed_at"], confirmed_at, "ARP never refreshes identity")
        self.assertEqual(expired.status, "unhealthy")
        self.assertEqual(expired.reason, "pins_peer_health_grace_expired")
        self.assertEqual(probe.arp_requests, 13)

    def test_health_returning_after_long_outage_needs_fresh_confirmation_without_failure(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as directory, patch.object(viability.time, "monotonic", clock):
            probe, state, local = self.confirmed_peer(directory, clock, arp_reachable=True)
            probe.peer_rig_id = None
            for _ in range(4):
                clock.advance(15)
                self.assertTrue(self.evaluate(probe, state, local).degraded)
            clock.advance(15)
            probe.peer_rig_id = "pins-host"
            back = self.evaluate(probe, state, local)
            clock.advance(15)
            confirmed = self.evaluate(probe, state, local)

        self.assertTrue(back.pending, "stale identity needs a second answer")
        self.assertTrue(confirmed.healthy)

    def test_grace_cannot_be_extended_by_interleaved_pending_answers(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as directory, patch.object(viability.time, "monotonic", clock):
            probe, state, local = self.confirmed_peer(directory, clock, arp_reachable=True)
            statuses = []
            # Valid answers every 45 s are never fresh enough to confirm.
            for step in range(16):
                clock.advance(15)
                probe.peer_rig_id = "pins-host" if step % 3 == 2 else None
                statuses.append(self.evaluate(probe, state, local))

        reasons = [r.reason for r in statuses]
        self.assertFalse(any(r.healthy for r in statuses))
        self.assertIn("pins_peer_health_grace_expired", reasons[12:])
        self.assertTrue(
            any(r in ("pins_peer_health_grace_expired", "peer_confirmation_timeout") for r in reasons[-3:])
        )

    def test_changing_identities_are_bounded_and_never_healthy(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as directory, patch.object(viability.time, "monotonic", clock):
            state = Path(directory) / "peer.json"
            local = Path(directory) / "rig-name"
            probe = FakeProbe()
            results = []
            for step in range(8):
                probe.peer_rig_id = "pins-a" if step % 2 == 0 else "pins-b"
                results.append(self.evaluate(probe, state, local))
                clock.advance(15)

        self.assertFalse(any(r.healthy for r in results))
        self.assertEqual({r.status for r in results[:5]}, {"pending"})  # within 60 s
        self.assertEqual(results[-1].reason, "peer_confirmation_timeout")
        self.assertEqual(results[-1].exit_code, 1)

    def test_invalid_payload_interleaved_with_pending_is_still_bounded(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as directory, patch.object(viability.time, "monotonic", clock):
            state = Path(directory) / "peer.json"
            local = Path(directory) / "rig-name"
            probe = FakeProbe(peer_rig_id="pins-a")
            results = []
            for step in range(8):
                probe.health_kind = "invalid" if step % 2 == 0 else None
                results.append(self.evaluate(probe, state, local))
                clock.advance(40)  # answers too far apart to confirm

        self.assertFalse(any(r.healthy for r in results))
        self.assertEqual(results[0].reason, "pins_health_invalid")
        self.assertEqual(results[-1].reason, "peer_confirmation_timeout")

    def test_invalid_payload_revokes_verification_and_arp_retention(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as directory, patch.object(viability.time, "monotonic", clock):
            probe, state, local = self.confirmed_peer(directory, clock, arp_reachable=True)
            clock.advance(10)
            probe.health_kind = "invalid"
            invalid = self.evaluate(probe, state, local)
            clock.advance(10)
            probe.health_kind = None
            probe.peer_rig_id = None
            after = self.evaluate(probe, state, local)

        self.assertEqual(invalid.reason, "pins_health_invalid")
        self.assertEqual(after.reason, "pins_health_unavailable")
        self.assertEqual(probe.arp_requests, 0)

    def test_new_or_unconfirmed_peer_never_gets_arp_retention(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as directory, patch.object(viability.time, "monotonic", clock):
            state = Path(directory) / "peer.json"
            local = Path(directory) / "rig-name"
            probe = FakeProbe(arp_reachable=True)
            self.assertTrue(self.evaluate(probe, state, local).pending)
            clock.advance(10)
            probe.peer_rig_id = None
            result = self.evaluate(probe, state, local)

        self.assertEqual(result.reason, "pins_health_unavailable")
        self.assertEqual(probe.arp_requests, 0)

    def test_association_or_dhcp_server_change_discards_verified_peer(self):
        for change in ("active_connection", "profile", "dhcp_server"):
            clock = Clock()
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory, patch.object(
                viability.time, "monotonic", clock
            ):
                probe, state, local = self.confirmed_peer(directory, clock, arp_reachable=True)
                if change == "active_connection":
                    probe.snapshot = viability.ClientSnapshot(
                        "client-profile", "1234", probe.snapshot.addresses,
                        "/org/freedesktop/NetworkManager/ActiveConnection/8",
                    )
                elif change == "profile":
                    probe.snapshot = viability.ClientSnapshot(
                        "other-profile", "1234", probe.snapshot.addresses,
                        probe.snapshot.active_connection,
                    )
                else:
                    probe.server = ipaddress.IPv4Address("10.42.0.2")
                clock.advance(10)
                probe.peer_rig_id = None
                result = self.evaluate(probe, state, local)
                self.assertEqual(result.reason, "pins_health_unavailable")
                self.assertEqual(probe.arp_requests, 0)

    def test_periodic_connection_timestamp_refresh_does_not_reset_confirmation(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as directory, patch.object(viability.time, "monotonic", clock):
            probe, state, local = self.confirmed_peer(directory, clock)
            probe.snapshot = viability.ClientSnapshot(
                "client-profile", "1534", probe.snapshot.addresses, probe.snapshot.active_connection
            )
            clock.advance(10)
            result = self.evaluate(probe, state, local)

        self.assertTrue(result.healthy)

    def test_peer_and_link_loss_still_fail_for_a_confirmed_peer(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as directory, patch.object(viability.time, "monotonic", clock):
            probe, state, local = self.confirmed_peer(directory, clock, arp_reachable=False)
            probe.peer_rig_id = None
            results = []
            for _ in range(3):
                clock.advance(10)
                results.append(self.evaluate(probe, state, local))
            probe.snapshot = None
            clock.advance(10)
            association_lost = self.evaluate(probe, state, local)
            state_after_loss = state.exists()

        self.assertEqual([r.reason for r in results], ["pins_peer_unreachable"] * 3)
        self.assertEqual({r.exit_code for r in results}, {1})
        self.assertEqual(association_lost.reason, "active_infrastructure_client_required")
        self.assertFalse(state_after_loss)

    def test_own_identity_after_confirmation_revokes_retention(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as directory, patch.object(viability.time, "monotonic", clock):
            probe, state, local = self.confirmed_peer(directory, clock, arp_reachable=True)
            clock.advance(10)
            probe.peer_rig_id = "pins-client"
            own = self.evaluate(probe, state, local)
            clock.advance(10)
            probe.peer_rig_id = None
            after = self.evaluate(probe, state, local)

        self.assertEqual(own.reason, "peer_identity_matches_local_rig")
        self.assertEqual(after.reason, "pins_health_unavailable")
        self.assertEqual(probe.arp_requests, 0)

    def test_stale_schema_two_identity_needs_fresh_confirmation(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as directory, patch.object(viability.time, "monotonic", clock):
            probe, state, local = self.confirmed_peer(directory, clock)
            clock.advance(31)
            result = self.evaluate(probe, state, local)
        self.assertTrue(result.pending)

    def test_corrupt_or_foreign_state_files_fail_safe(self):
        clock = Clock()
        for content in ("{not json", "[]", json.dumps({"schema": 2, "verified_rig_id": "pins-host"}), "x" * 5000):
            with self.subTest(content=content[:20]), tempfile.TemporaryDirectory() as directory, patch.object(
                viability.time, "monotonic", clock
            ):
                state = Path(directory) / "peer.json"
                state.write_text(content, encoding="utf-8")
                probe = FakeProbe(peer_rig_id=None, arp_reachable=True)
                result = self.evaluate(probe, state, Path(directory) / "rig-name")
                self.assertEqual(result.reason, "pins_health_unavailable")
                self.assertEqual(probe.arp_requests, 0)

    def test_degraded_grace_zero_disables_retention(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as directory, patch.object(viability.time, "monotonic", clock):
            probe, state, local = self.confirmed_peer(directory, clock, arp_reachable=True)
            probe.peer_rig_id = None
            clock.advance(10)
            result = viability.validate_once(
                probe, interface="wlan0", peer_state_file=state, local_rig_name_file=local,
                ping_timeout=2, health_timeout=1.0, probe_gateway=True, degraded_grace=0,
            )
        self.assertEqual(result.reason, "pins_peer_health_grace_expired")

    def test_exit_codes_follow_documented_contract(self):
        cases = {
            "healthy": 0, "unhealthy": 1, "pending": 2, "degraded": 3, "unexpected": 1,
        }
        for status, code in cases.items():
            self.assertEqual(viability.ValidationResult(status, "pins-peer", "x").exit_code, code)
        for status, code in cases.items():
            with self.subTest(status=status), patch.object(
                viability, "validate_once",
                return_value=viability.ValidationResult(status, "pins-peer", "reason", "pins-host"),
            ), patch.object(sys, "argv", ["viability", "--interface", "wlan0"]), patch(
                "builtins.print"
            ) as printed:
                self.assertEqual(viability.main(), code)
                printed.assert_called_once_with(
                    f"PINS_WIFI_VIABILITY status={status} mode=pins-peer reason=reason rig_id=pins-host"
                )

    def test_degraded_grace_configuration_is_bounded(self):
        for raw, expected in (("", 180), ("60", 60), ("0", 0), ("-1", 180), ("99999", 180), ("abc", 180)):
            with self.subTest(raw=raw), patch.dict(viability.os.environ, {"PINS_WIFI_PEER_DEGRADED_GRACE": raw}):
                self.assertEqual(viability._env_degraded_grace(), expected)
        with patch.object(sys, "argv", ["v", "--interface", "wlan0", "--degraded-grace", "5000"]), patch(
            "sys.stderr"
        ), self.assertRaises(SystemExit):
            viability.parse_args()

    def test_peer_health_check_separates_transport_failures_from_invalid_answers(self):
        class Response:
            def __init__(self, status, body, content_type="application/json"):
                self.status = status
                self.body = body
                self.content_type = content_type

            def read(self, _limit):
                return self.body

            def getheader(self, _name, default=""):
                return self.content_type

        valid = json.dumps(
            {"status": "ok", "service": "pinsdaemon", "rigId": "pins-host", "apiVersion": 2}
        ).encode()
        cases = [
            (TimeoutError("timed out"), viability.HEALTH_UNAVAILABLE),
            (ConnectionRefusedError(), viability.HEALTH_UNAVAILABLE),
            (viability.http.client.RemoteDisconnected("closed"), viability.HEALTH_UNAVAILABLE),
            (Response(503, b""), viability.HEALTH_UNAVAILABLE),
            (Response(404, b""), viability.HEALTH_INVALID),
            (Response(200, b"<html>", "text/html"), viability.HEALTH_INVALID),
            (Response(200, b"{bad"), viability.HEALTH_INVALID),
            (Response(200, json.dumps({"status": "ok"}).encode()), viability.HEALTH_INVALID),
            (Response(200, b"x" * (viability.MAX_HEALTH_RESPONSE_BYTES + 1)), viability.HEALTH_INVALID),
            (Response(200, valid), viability.HEALTH_OK),
        ]
        for outcome, expected in cases:
            with self.subTest(outcome=outcome), patch.object(
                viability.http.client.HTTPConnection, "request"
            ), patch.object(
                viability.http.client.HTTPConnection,
                "getresponse",
                side_effect=outcome if isinstance(outcome, BaseException) else None,
                return_value=None if isinstance(outcome, BaseException) else outcome,
            ):
                result = viability.SystemProbe().peer_health_check(
                    ipaddress.IPv4Address("10.42.0.1"), "wlan0", 1.0
                )
                self.assertEqual(result.kind, expected)
                if expected == viability.HEALTH_OK:
                    self.assertEqual(result.rig_id, "pins-host")

    def test_own_rig_identity_is_never_accepted_as_peer(self):
        with tempfile.TemporaryDirectory() as directory:
            local = Path(directory) / "rig-name"
            local.write_text("pins-same\n", encoding="utf-8")
            probe = FakeProbe(peer_rig_id="pins-same")
            result = self.evaluate(probe, Path(directory) / "peer.json", local)

        self.assertFalse(result.healthy)
        self.assertEqual(result.reason, "peer_identity_matches_local_rig")

    def test_active_local_hotspot_address_is_never_probed_as_a_remote_peer(self):
        with tempfile.TemporaryDirectory() as directory:
            probe = FakeProbe(local_addresses=("10.42.0.1",))
            result = self.evaluate(
                probe,
                Path(directory) / "peer.json",
                Path(directory) / "rig-name",
            )

        self.assertFalse(result.healthy)
        self.assertEqual(result.reason, "dhcp_server_is_local_address:10.42.0.1")
        self.assertEqual(probe.health_requests, 0)

    def test_failed_local_address_inventory_cannot_probe_a_possible_own_ap(self):
        class FailedAddressProbe(FakeProbe):
            def local_ipv4_addresses(self):
                raise viability.ProbeFailure("failed")

        with tempfile.TemporaryDirectory() as directory:
            probe = FailedAddressProbe()
            result = self.evaluate(
                probe,
                Path(directory) / "peer.json",
                Path(directory) / "rig-name",
            )

        self.assertFalse(result.healthy)
        self.assertEqual(result.reason, "local_address_probe_failed")
        self.assertEqual(probe.health_requests, 0)

    def test_health_payload_requires_exact_pinsdaemon_identity_contract(self):
        valid = {
            "status": "ok",
            "service": "pinsdaemon",
            "rigId": "pins-host",
            "apiVersion": 2,
        }
        self.assertEqual(viability._valid_health_identity(valid), "pins-host")
        for update in (
            {"status": "error"},
            {"service": "other"},
            {"rigId": "bad identity"},
            {"apiVersion": 1},
            {"apiVersion": True},
        ):
            payload = dict(valid)
            payload.update(update)
            self.assertIsNone(viability._valid_health_identity(payload))

    def test_dhcp_server_parser_accepts_networkmanager_option_format(self):
        server = viability._parse_dhcp_server(
            ["dhcp_lease_time = 3600", "dhcp_server_identifier = 10.42.0.1"]
        )
        self.assertEqual(str(server), "10.42.0.1")

    def test_system_probe_requires_infrastructure_connected_uuid_and_ipv4(self):
        valid = ScriptedSystemProbe().client_snapshot("wlan0")
        self.assertIsNotNone(valid)
        self.assertEqual(valid.profile_uuid, "client-profile")
        self.assertIsNotNone(
            ScriptedSystemProbe(mode="").client_snapshot("wlan0"),
            "NetworkManager defines blank mode as infrastructure",
        )

        for probe in (
            ScriptedSystemProbe(mode="ap"),
            ScriptedSystemProbe(mode="", mode_query_ok=False),
            ScriptedSystemProbe(state="30 (disconnected)"),
            ScriptedSystemProbe(device_uuid="different-profile"),
            ScriptedSystemProbe(addresses=()),
            ScriptedSystemProbe(timestamp=()),
            ScriptedSystemProbe(timestamp=("unknown",)),
            ScriptedSystemProbe(timestamp=("0",)),
            ScriptedSystemProbe(active_path=()),
            ScriptedSystemProbe(active_path=("/org/freedesktop/NetworkManager/Settings/3",)),
        ):
            with self.subTest(values=probe.values):
                self.assertIsNone(probe.client_snapshot("wlan0"))


if __name__ == "__main__":
    unittest.main()
