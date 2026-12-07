#!/usr/bin/env python3
"""Validate a PINS Wi-Fi client connection without weakening AP fallback.

Normal networks probe the default gateway with ICMP, then on-link ARP when
the router filters ICMP. No Internet access is required. A client
network without a default gateway is accepted only when NetworkManager shows
an active infrastructure profile with IPv4 configuration and the DHCP server
answers with a stable, valid pinsdaemon identity on the unauthenticated
``/health`` endpoint.

Result contract (one ``PINS_WIFI_VIABILITY`` line on stdout plus exit code):

====  ==========  ===========================================================
exit  status      meaning
====  ==========  ===========================================================
0     healthy     gateway reachable, or PINS peer identity confirmed
2     pending     a valid foreign PINS identity answered but is not (yet)
                  confirmed by a second fresh response on this association
3     degraded    a peer *previously confirmed on this same association*
                  did not answer ``/health`` but answered a fresh ARP
                  request; the link is up, the remote daemon is not.  This
                  is never a verified identity and never commits a
                  connection; it is bounded by the degraded grace period.
1     unhealthy   anything else, including grace/confirmation expiry
====  ==========  ===========================================================

Callers that commit a connection accept only exit 0 with ``status=healthy``.
"""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import os
import re
import socket
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


DEFAULT_PEER_STATE_FILE = "/run/pins-wifi-watchdog.peer.json"
DEFAULT_LOCAL_RIG_NAME_FILE = "/etc/pins/rig-name"
RIG_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
INTERFACE_RE = re.compile(r"^[A-Za-z0-9._-]+$")
ACTIVE_CONNECTION_PATH_RE = re.compile(
    r"^/org/freedesktop/NetworkManager/ActiveConnection/[0-9]{1,10}$"
)
MAX_HEALTH_RESPONSE_BYTES = 64 * 1024
PEER_CONFIRMATION_MAX_AGE_SECONDS = 30
PEER_STATE_SCHEMA = 2
# A peer confirmed on the current association keeps its Wi-Fi link while its
# /health endpoint is unavailable but a fresh ARP reply proves the link, for
# at most this long without a renewed confirmation. It covers a pinsdaemon
# restart (systemd RestartSec=5 plus uvicorn start-up) and a package upgrade
# restart with margin. After it expires the watchdog counts normal failures.
DEFAULT_DEGRADED_GRACE_SECONDS = 180
MAX_DEGRADED_GRACE_SECONDS = 1800
# An association that never confirmed a peer may answer "pending" (a valid
# but unconfirmed or changing identity) for at most this long before such
# answers count as failures again.  Pending answers no longer add failure
# strikes, so this bound keeps an invalid client from being kept forever.
PEER_PENDING_LIMIT_SECONDS = 60
ASSOCIATION_KEYS = ("interface", "profile_uuid", "active_connection", "dhcp_server")

HEALTH_OK = "ok"
HEALTH_UNAVAILABLE = "unavailable"
HEALTH_INVALID = "invalid"


@dataclass(frozen=True)
class HealthOutcome:
    """Result of one /health request.

    ``unavailable`` means no complete answer (timeout, refused, reset or a
    5xx server error); ``invalid`` means something answered with a response
    that is not a valid pinsdaemon identity.
    """

    kind: str
    rig_id: str = ""


@dataclass(frozen=True)
class ValidationResult:
    status: str
    mode: str
    reason: str
    rig_id: str = ""

    @property
    def healthy(self) -> bool:
        return self.status == "healthy"

    @property
    def pending(self) -> bool:
        return self.status == "pending"

    @property
    def degraded(self) -> bool:
        return self.status == "degraded"

    @property
    def exit_code(self) -> int:
        return {"healthy": 0, "pending": 2, "degraded": 3}.get(self.status, 1)

    def log_line(self) -> str:
        fields = [
            "PINS_WIFI_VIABILITY",
            f"status={self.status}",
            f"mode={self.mode}",
            f"reason={self.reason}",
        ]
        if self.rig_id:
            fields.append(f"rig_id={self.rig_id}")
        return " ".join(fields)


@dataclass(frozen=True)
class ClientSnapshot:
    profile_uuid: str
    activation_timestamp: str
    addresses: tuple[ipaddress.IPv4Interface, ...]
    # NetworkManager's D-Bus path of the active connection. Unlike
    # connection.timestamp, which NetworkManager refreshes periodically while
    # a connection stays active, it changes only when the profile is
    # (re)activated, so it identifies one association.
    active_connection: str = ""


class ProbeFailure(RuntimeError):
    """A required local networking probe could not be completed."""


def _split_terse(line: str) -> list[str]:
    fields: list[str] = []
    current: list[str] = []
    escaped = False
    for character in line:
        if escaped:
            current.append(character)
            escaped = False
        elif character == "\\":
            escaped = True
        elif character == ":":
            fields.append("".join(current))
            current = []
        else:
            current.append(character)
    if escaped:
        current.append("\\")
    fields.append("".join(current))
    return fields


def _valid_client_address(value: str) -> ipaddress.IPv4Interface | None:
    try:
        address = ipaddress.IPv4Interface(value)
    except ValueError:
        return None
    ip = address.ip
    if ip.is_unspecified or ip.is_loopback or ip.is_link_local or ip.is_multicast:
        return None
    return address


def _parse_dhcp_server(options: Iterable[str]) -> ipaddress.IPv4Address | None:
    pattern = re.compile(
        r"(?:^|\s)(?:dhcp_)?server_identifier\s*(?:=|:)\s*"
        r"([0-9]{1,3}(?:\.[0-9]{1,3}){3})(?:\s|$)",
        re.IGNORECASE,
    )
    for option in options:
        match = pattern.search(option.strip())
        if not match:
            continue
        try:
            server = ipaddress.IPv4Address(match.group(1))
        except ValueError:
            continue
        if not (
            server.is_unspecified
            or server.is_loopback
            or server.is_link_local
            or server.is_multicast
        ):
            return server
    return None


def _valid_health_identity(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    rig_id = payload.get("rigId")
    api_version = payload.get("apiVersion")
    if payload.get("status") != "ok" or payload.get("service") != "pinsdaemon":
        return None
    if not isinstance(rig_id, str) or not RIG_ID_RE.fullmatch(rig_id):
        return None
    if isinstance(api_version, bool) or not isinstance(api_version, int) or api_version < 2:
        return None
    return rig_id


class SystemProbe:
    def _run(self, command: list[str], timeout: float = 10) -> subprocess.CompletedProcess[str]:
        environment = dict(os.environ)
        environment["LC_ALL"] = "C"
        try:
            return subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                env=environment,
            )
        except (OSError, subprocess.TimeoutExpired):
            return subprocess.CompletedProcess(command, 124, "", "command_failed")

    def _nmcli_values(self, field: str, *args: str) -> list[str]:
        result = self._run(["nmcli", "-g", field, *args])
        if result.returncode != 0:
            return []
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def client_snapshot(self, interface: str) -> ClientSnapshot | None:
        active = self._run(
            [
                "nmcli",
                "-t",
                "--escape",
                "yes",
                "-f",
                "UUID,TYPE,DEVICE",
                "connection",
                "show",
                "--active",
            ]
        )
        if active.returncode != 0:
            return None

        active_uuid = ""
        for line in active.stdout.splitlines():
            fields = _split_terse(line)
            if len(fields) != 3:
                continue
            if fields[1] in {"802-11-wireless", "wifi"} and fields[2] == interface:
                active_uuid = fields[0]
                break
        if not active_uuid:
            return None

        mode_result = self._run(
            [
                "nmcli",
                "-g",
                "802-11-wireless.mode",
                "connection",
                "show",
                "uuid",
                active_uuid,
            ]
        )
        if mode_result.returncode != 0:
            return None
        mode = [
            line.strip()
            for line in mode_result.stdout.splitlines()
            if line.strip()
        ]
        # NetworkManager documents a blank wireless mode as infrastructure.
        # Accept that default representation as well as the explicit value,
        # but never accept AP, mesh, or ad-hoc profiles here.
        if mode not in ([], ["infrastructure"]):
            return None

        state = self._nmcli_values("GENERAL.STATE", "device", "show", interface)
        if not state or not re.match(r"^100(?:\s|$)", state[0]):
            return None
        device_uuid = self._nmcli_values("GENERAL.CON-UUID", "device", "show", interface)
        if device_uuid != [active_uuid]:
            return None
        active_path = self._nmcli_values("GENERAL.CON-PATH", "device", "show", interface)
        if len(active_path) != 1 or not ACTIVE_CONNECTION_PATH_RE.fullmatch(active_path[0]):
            return None

        addresses = tuple(
            address
            for value in self._nmcli_values("IP4.ADDRESS", "device", "show", interface)
            if (address := _valid_client_address(value)) is not None
        )
        if not addresses:
            return None

        timestamp = self._nmcli_values(
            "connection.timestamp", "connection", "show", "uuid", active_uuid
        )
        if len(timestamp) != 1 or not re.fullmatch(r"[1-9][0-9]*", timestamp[0]):
            return None
        return ClientSnapshot(
            profile_uuid=active_uuid,
            activation_timestamp=timestamp[0],
            addresses=addresses,
            active_connection=active_path[0],
        )

    def default_gateway(self, interface: str) -> ipaddress.IPv4Address | None:
        result = self._run(["ip", "-4", "route", "show", "dev", interface, "default"])
        if result.returncode != 0:
            raise ProbeFailure("default_route_probe_failed")
        for line in result.stdout.splitlines():
            fields = line.split()
            if not fields or fields[0] != "default" or "via" not in fields:
                continue
            try:
                return ipaddress.IPv4Address(fields[fields.index("via") + 1])
            except (ValueError, IndexError):
                continue
        return None

    def ping_gateway(self, interface: str, gateway: ipaddress.IPv4Address, timeout: int) -> bool:
        return (
            self._run(
                [
                    "ping",
                    "-I",
                    interface,
                    "-c",
                    "1",
                    "-W",
                    str(timeout),
                    str(gateway),
                ],
                timeout=timeout + 2,
            ).returncode
            == 0
        )

    def dhcp_server(self, interface: str) -> ipaddress.IPv4Address | None:
        return _parse_dhcp_server(
            self._nmcli_values("DHCP4.OPTION", "device", "show", interface)
        )

    def arp_gateway(self, interface: str, gateway: ipaddress.IPv4Address, timeout: int) -> bool:
        # Use a fresh reply, not a cached neighbour entry which may outlive a
        # dead AP. iputils-arping is packaged explicitly; missing permissions,
        # tools and timeouts all fail closed through _run.
        return self._run(
            ["arping", "-q", "-f", "-I", interface, "-c", "1", "-w", str(timeout), str(gateway)],
            timeout=timeout + 2,
        ).returncode == 0

    def local_ipv4_addresses(self) -> set[ipaddress.IPv4Address]:
        result = self._run(["ip", "-4", "-o", "address", "show"])
        if result.returncode != 0:
            raise ProbeFailure("local_address_probe_failed")
        addresses: set[ipaddress.IPv4Address] = set()
        for line in result.stdout.splitlines():
            fields = line.split()
            for index, field in enumerate(fields[:-1]):
                if field != "inet":
                    continue
                try:
                    addresses.add(ipaddress.IPv4Interface(fields[index + 1]).ip)
                except ValueError:
                    pass
        return addresses

    def peer_health(
        self, server: ipaddress.IPv4Address, interface: str, timeout: float
    ) -> str | None:
        outcome = self.peer_health_check(server, interface, timeout)
        return outcome.rig_id if outcome.kind == HEALTH_OK else None

    def peer_health_check(
        self, server: ipaddress.IPv4Address, interface: str, timeout: float
    ) -> HealthOutcome:
        class BoundHTTPConnection(http.client.HTTPConnection):
            def connect(bound_self) -> None:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    sock.settimeout(timeout)
                    if hasattr(socket, "SO_BINDTODEVICE"):
                        sock.setsockopt(
                            socket.SOL_SOCKET,
                            socket.SO_BINDTODEVICE,
                            interface.encode("ascii") + b"\0",
                        )
                    sock.connect((str(server), 8000))
                    bound_self.sock = sock
                except Exception:
                    sock.close()
                    raise

        connection = BoundHTTPConnection(str(server), 8000, timeout=timeout)
        try:
            connection.request(
                "GET",
                "/health",
                headers={"Accept": "application/json", "Connection": "close"},
            )
            response = connection.getresponse()
            body = response.read(MAX_HEALTH_RESPONSE_BYTES + 1)
        except (OSError, http.client.HTTPException):
            # Timeout, refused, reset or a truncated answer: no evidence about
            # the identity, only that the daemon did not answer in time.
            return HealthOutcome(HEALTH_UNAVAILABLE)
        finally:
            connection.close()
        if 500 <= response.status <= 599:
            return HealthOutcome(HEALTH_UNAVAILABLE)
        if response.status != 200 or len(body) > MAX_HEALTH_RESPONSE_BYTES:
            return HealthOutcome(HEALTH_INVALID)
        content_type = (response.getheader("Content-Type", "") or "").lower()
        if "application/json" not in content_type:
            return HealthOutcome(HEALTH_INVALID)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return HealthOutcome(HEALTH_INVALID)
        rig_id = _valid_health_identity(payload)
        if rig_id is None:
            return HealthOutcome(HEALTH_INVALID)
        return HealthOutcome(HEALTH_OK, rig_id)


def _read_local_rig_id(path: Path) -> str:
    configured = os.environ.get("PINS_RIG_ID", "").strip()
    if configured:
        candidate = re.sub(r"[^A-Za-z0-9._-]+", "-", configured).strip("-").lower()
        if candidate and RIG_ID_RE.fullmatch(candidate):
            return candidate
    try:
        raw = path.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError):
        return ""
    candidate = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-").lower()[:63]
    return candidate if RIG_ID_RE.fullmatch(candidate) else ""


def _read_peer_state(path: Path) -> dict:
    try:
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 4096:
            return {}
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_peer_state(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary_path = Path(temporary_name)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(descriptor, 0o600)
        else:
            os.chmod(temporary_path, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            descriptor = -1
            json.dump(payload, handle, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
        os.chmod(path, 0o600)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            temporary_path.unlink()
        except FileNotFoundError:
            pass


def _clear_peer_state(path: Path) -> None:
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
    except OSError:
        pass


def validate_once(
    probe: SystemProbe,
    *,
    interface: str,
    peer_state_file: Path,
    local_rig_name_file: Path,
    ping_timeout: int,
    health_timeout: float,
    probe_gateway: bool,
    degraded_grace: float = DEFAULT_DEGRADED_GRACE_SECONDS,
) -> ValidationResult:
    try:
        gateway = probe.default_gateway(interface)
    except ProbeFailure:
        _clear_peer_state(peer_state_file)
        return ValidationResult("unhealthy", "none", "default_route_probe_failed")
    if gateway is not None:
        _clear_peer_state(peer_state_file)
        if not probe_gateway:
            return ValidationResult("healthy", "gateway", "gateway_present")
        if probe.ping_gateway(interface, gateway, ping_timeout):
            return ValidationResult("healthy", "gateway", "gateway_reachable")
        snapshot = probe.client_snapshot(interface)
        if snapshot is not None and any(
            gateway in address.network and gateway != address.ip
            for address in snapshot.addresses
        ):
            try:
                local_addresses = probe.local_ipv4_addresses()
            except ProbeFailure:
                local_addresses = {gateway}  # Cannot exclude a local/self reply.
            if gateway not in local_addresses and probe.arp_gateway(interface, gateway, ping_timeout):
                return ValidationResult("healthy", "gateway", "gateway_arp_reachable")
        return ValidationResult("unhealthy", "gateway", "gateway_unreachable")

    snapshot = probe.client_snapshot(interface)
    if snapshot is None:
        _clear_peer_state(peer_state_file)
        return ValidationResult("unhealthy", "none", "active_infrastructure_client_required")

    dhcp_server = probe.dhcp_server(interface)
    if dhcp_server is None:
        _clear_peer_state(peer_state_file)
        return ValidationResult("unhealthy", "pins-peer", "dhcp_server_unknown")
    if not any(dhcp_server in address.network for address in snapshot.addresses):
        _clear_peer_state(peer_state_file)
        return ValidationResult("unhealthy", "pins-peer", "dhcp_server_not_on_link")
    if any(dhcp_server == address.ip for address in snapshot.addresses):
        _clear_peer_state(peer_state_file)
        return ValidationResult(
            "unhealthy",
            "pins-peer",
            f"dhcp_server_is_local_address:{dhcp_server}",
        )
    try:
        local_addresses = probe.local_ipv4_addresses()
    except ProbeFailure:
        _clear_peer_state(peer_state_file)
        return ValidationResult("unhealthy", "pins-peer", "local_address_probe_failed")
    if dhcp_server in local_addresses:
        _clear_peer_state(peer_state_file)
        return ValidationResult(
            "unhealthy",
            "pins-peer",
            f"dhcp_server_is_local_address:{dhcp_server}",
        )

    return _validate_peer(
        probe,
        interface=interface,
        snapshot=snapshot,
        dhcp_server=dhcp_server,
        peer_state_file=peer_state_file,
        local_rig_id=_read_local_rig_id(local_rig_name_file),
        ping_timeout=ping_timeout,
        health_timeout=health_timeout,
        degraded_grace=degraded_grace,
    )


def _timestamp(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _age(now: float, value: object) -> float | None:
    """Seconds since a monotonic timestamp, or None if absent/in the future."""
    stamp = _timestamp(value)
    if stamp is None or stamp > now:
        return None
    return now - stamp


def _validate_peer(
    probe: SystemProbe,
    *,
    interface: str,
    snapshot: ClientSnapshot,
    dhcp_server: ipaddress.IPv4Address,
    peer_state_file: Path,
    local_rig_id: str,
    ping_timeout: int,
    health_timeout: float,
    degraded_grace: float,
) -> ValidationResult:
    """Validate a gatewayless PINS peer, keeping per-association state.

    The state file holds two layers. The association (interface, profile,
    active connection, DHCP server) owns ``unverified_since`` and
    ``verified_rig_id``; any change of association discards the whole file.
    The identity layer (``rig_id``, ``confirmed``, ``observed_at``) is only
    advanced by a valid /health answer, never by a failed request or ARP.
    All times are CLOCK_MONOTONIC seconds (the file lives in /run, which does
    not survive a reboot).
    """
    now = time.monotonic()
    association = {
        "interface": interface,
        "profile_uuid": snapshot.profile_uuid,
        "active_connection": snapshot.active_connection,
        "dhcp_server": str(dhcp_server),
    }
    previous = _read_peer_state(peer_state_file)
    if previous.get("schema") == PEER_STATE_SCHEMA and all(
        previous.get(key) == value for key, value in association.items()
    ):
        state = dict(previous)
    else:
        state = {"schema": PEER_STATE_SCHEMA, **association}
    state["activation_timestamp"] = snapshot.activation_timestamp  # diagnostics only

    def verified_rig() -> str:
        value = state.get("verified_rig_id")
        if isinstance(value, str) and RIG_ID_RE.fullmatch(value) and value != local_rig_id:
            return value
        return ""

    def unverified_age() -> float:
        age = _age(now, state.get("unverified_since"))
        if age is None:
            state["unverified_since"] = now
            return 0.0
        return age

    def forget_identity() -> None:
        state.update(rig_id="", confirmed=False, observed_at=None, verified_rig_id="")

    def finish(result: ValidationResult) -> ValidationResult:
        state["last_status"] = result.status
        state["last_reason"] = result.reason
        state["updated_at"] = now
        _write_peer_state(peer_state_file, state)
        return result

    outcome = probe.peer_health_check(dhcp_server, interface, health_timeout)

    if outcome.kind == HEALTH_OK and outcome.rig_id:
        rig_id = outcome.rig_id
        if local_rig_id and rig_id == local_rig_id:
            forget_identity()
            unverified_age()
            return finish(
                ValidationResult("unhealthy", "pins-peer", "peer_identity_matches_local_rig")
            )
        observed_age = _age(now, state.get("observed_at"))
        if (
            state.get("rig_id") == rig_id
            and observed_age is not None
            and observed_age <= PEER_CONFIRMATION_MAX_AGE_SECONDS
        ):
            state.update(
                rig_id=rig_id,
                confirmed=True,
                observed_at=now,
                verified_rig_id=rig_id,
                unverified_since=None,
            )
            return finish(
                ValidationResult("healthy", "pins-peer", "peer_identity_confirmed", rig_id)
            )
        # First, changed or stale identity: needs a second fresh answer.
        if verified_rig() and verified_rig() != rig_id:
            state["verified_rig_id"] = ""
        limit = PEER_PENDING_LIMIT_SECONDS
        if verified_rig() == rig_id:
            limit = max(limit, degraded_grace)
        state.update(rig_id=rig_id, confirmed=False, observed_at=now)
        if unverified_age() > limit:
            return finish(
                ValidationResult("unhealthy", "pins-peer", "peer_confirmation_timeout", rig_id)
            )
        return finish(
            ValidationResult("pending", "pins-peer", "peer_identity_pending", rig_id)
        )

    if outcome.kind != HEALTH_UNAVAILABLE:
        # Something answered, but not with a valid pinsdaemon identity.
        forget_identity()
        unverified_age()
        return finish(ValidationResult("unhealthy", "pins-peer", "pins_health_invalid"))

    # /health did not answer. Only a peer confirmed on this very association
    # may be kept on link evidence; the identity timestamp is not refreshed.
    age = unverified_age()
    known_peer = verified_rig()
    if not known_peer:
        return finish(ValidationResult("unhealthy", "pins-peer", "pins_health_unavailable"))
    if not probe.arp_gateway(interface, dhcp_server, ping_timeout):
        return finish(
            ValidationResult("unhealthy", "pins-peer", "pins_peer_unreachable", known_peer)
        )
    if age >= degraded_grace:
        return finish(
            ValidationResult(
                "unhealthy", "pins-peer", "pins_peer_health_grace_expired", known_peer
            )
        )
    return finish(
        ValidationResult(
            "degraded",
            "pins-peer",
            "pins_peer_arp_reachable_health_unavailable",
            known_peer,
        )
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--interface", required=True)
    parser.add_argument(
        "--peer-state-file",
        default=os.environ.get("PINS_WIFI_PEER_STATE_FILE", DEFAULT_PEER_STATE_FILE),
    )
    parser.add_argument(
        "--local-rig-name-file",
        default=os.environ.get("PINS_RIG_NAME_FILE", DEFAULT_LOCAL_RIG_NAME_FILE),
    )
    parser.add_argument("--ping-timeout", type=int, default=2)
    parser.add_argument("--health-timeout", type=float, default=2.0)
    parser.add_argument("--confirm-peer", action="store_true")
    parser.add_argument("--confirmation-delay", type=float, default=1.0)
    parser.add_argument(
        "--connection-commit",
        action="store_true",
        help="Keep historic initial handling for networks that advertise a gateway.",
    )
    parser.add_argument(
        "--degraded-grace",
        type=float,
        default=_env_degraded_grace(),
        help="Seconds a confirmed peer may stay degraded (link up, /health down).",
    )
    args = parser.parse_args()
    if not INTERFACE_RE.fullmatch(args.interface):
        parser.error("invalid interface")
    if not 1 <= args.ping_timeout <= 10:
        parser.error("ping timeout must be between 1 and 10 seconds")
    if not 0.1 <= args.health_timeout <= 10:
        parser.error("health timeout must be between 0.1 and 10 seconds")
    if not 0 <= args.confirmation_delay <= 5:
        parser.error("confirmation delay must be between 0 and 5 seconds")
    if not 0 <= args.degraded_grace <= MAX_DEGRADED_GRACE_SECONDS:
        parser.error(
            f"degraded grace must be between 0 and {MAX_DEGRADED_GRACE_SECONDS} seconds"
        )
    return args


def _env_degraded_grace() -> float:
    """PINS_WIFI_PEER_DEGRADED_GRACE, falling back to the default if invalid."""
    raw = os.environ.get("PINS_WIFI_PEER_DEGRADED_GRACE", "").strip()
    try:
        value = float(raw) if raw else DEFAULT_DEGRADED_GRACE_SECONDS
    except ValueError:
        return DEFAULT_DEGRADED_GRACE_SECONDS
    if not 0 <= value <= MAX_DEGRADED_GRACE_SECONDS:
        return DEFAULT_DEGRADED_GRACE_SECONDS
    return value


def main() -> int:
    args = parse_args()
    kwargs = {
        "interface": args.interface,
        "peer_state_file": Path(args.peer_state_file),
        "local_rig_name_file": Path(args.local_rig_name_file),
        "ping_timeout": args.ping_timeout,
        "health_timeout": args.health_timeout,
        "probe_gateway": not args.connection_commit,
        "degraded_grace": args.degraded_grace,
    }
    probe = SystemProbe()
    result = validate_once(probe, **kwargs)
    if args.confirm_peer and result.pending:
        time.sleep(args.confirmation_delay)
        result = validate_once(probe, **kwargs)
    print(result.log_line())
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
