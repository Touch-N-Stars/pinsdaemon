# PINS Daemon (System Management API)

A lightweight, secure, Python-based daemon designed for the Raspberry Pi to expose system management capabilities via a REST API. It handles system updates, firmware installation, Samba share management, PHD2 service control, Wi-Fi configuration, system localization, and system telemetry/time operations.

## Features

For planned hotspot work, see the [hotspot improvement agent guide](docs/HOTSPOT_IMPROVEMENT_AGENT_GUIDE.md), including shared-radio constraints, implementation phases, and verification requirements.

- **System Updates**: Trigger the packaged, systemd-backed PINS upgrade workflow remotely.
- **Firmware Management**: Upload versioned firmware archives and install contained `.deb` packages asynchronously.
- **ASTAP Star Database Management**: List and install supported ASTAP star databases (D50, D05, G05, W08) for Raspberry Pi 64-bit.
- **Samba Management**: Enable or disable SMB shares for file access.
- **PHD2 Management**: Check and control `phd2` service state.
- **Wi-Fi Management**: Scan for available networks, connect securely, configure auto-connect, and inspect current connection status.
- **Wi-Fi Runtime Recovery**: Retries the configured client interface when connectivity
  is lost and falls back to the device hotspot after repeated failures.
- **System Utilities**: Read Pi temperature, read system time, and set system time.
- **System Localization**: Read and configure the locale, Wi-Fi regulatory country,
  timezone, and X11 keyboard layout using the choices supported by the host.
- **Secure Architecture**:
  - Runs as a restricted user (`sysupdate-api`).
  - No shell injection: Commands are hard-coded or strictly parameterized.
  - Privileges delegated via `sudoers` (no root API access).
  - Bearer Token authentication.
- **Real-time Feedback**: WebSocket endpoint for streaming command execution logs.
- **Session Notifications**: Buffers PINS notifications and host alerts (under-voltage, CPU temperature, low disk space) so Touch-N-Stars can show them as phone notifications while the app is in the background, and optionally forwards them to an [ntfy](https://ntfy.sh) topic when the Pi has internet.

## High-Level Design

```mermaid
graph TD
  Client[API Client] -->|HTTP + Bearer Token| API[FastAPI Daemon]
  Client -->|WebSocket logs| WS[WebSocket logs endpoint]
  WS --> API

  subgraph "System Service (sysupdate-api)"
    API
    Startup[Startup Task]
    JobMgr[Job Manager]
  end

  API -->|On startup| Startup
  Startup -->|sudo -n| EnsureReq[ensure-required-packages.sh]

  API -->|Async jobs| JobMgr

  subgraph "Privileged Operations (sudo -n)"
    Upgrade[system-upgrade.sh]
    Firmware[install-firmware.sh]
    Indi[install-indi-package.sh]
    Astap[install-astap-star-database.sh]
    Plugin[manage-plugin.sh]
    Samba[manage-samba.sh]
    WifiConnect[wifi-connect.sh]
    SysCtl[systemctl / timedatectl / cat leases]
  end

  JobMgr --> Upgrade
  JobMgr --> Firmware
  JobMgr --> Indi
  JobMgr --> Astap
  JobMgr --> Plugin
  JobMgr --> Samba
  JobMgr --> WifiConnect
  JobMgr --> SysCtl

  API -->|python3| WifiScan[wifi-scan.py]
  WifiScan -->|sudo iwlist| Radio[iwlist / nmcli]

  API -->|Repo metadata| Repo[(APT Packages index)]
  API -->|Release metadata| GitHub[(GitHub Releases API)]

  NM[NetworkManager Dispatcher] --> WifiObserver[90-pins-wifi-recovery]
  WifiObserver -->|Persist manual client hand-off only| WifiConfig[(wifi_config.json)]

  Timer[pins-wifi-watchdog.timer, every 10s] --> Watchdog[pins-wifi-watchdog.sh]
  Watchdog -->|Validate gateway or local PINS peer; fallback after N genuine failures| WifiConnect
```

The daemon provides a facade over system shell scripts. Long-running tasks (like upgrades or Wi-Fi connections) are executed asynchronously as "Jobs". Clients receive a `Job ID` immediately and can use it to poll status or stream logs via WebSockets.

`GET /health` is an unauthenticated, read-only discovery endpoint. It returns a
stable `rigId`, service name, and API version without exposing configuration or
credentials. Debian installations also advertise `_pinsdaemon._tcp` through
Avahi/mDNS on port 8000. Avahi remains the owner of the stable PINS hostname.
The Linux Touch-N-Stars plugin advertises its separate `_touchnstars._tcp`
service and active HTTP port as a shared mDNS profile, so both discovery
records resolve to the same hostname without creating `-2`/`-3` aliases.

`pins-rig-name` uses `PINS_RIG_ID` first, then the first line of
`/etc/pins/rig-name`, then a hardware-derived `pins-<serial5>` fallback.
`PINS_RIG_NAME_FILE` overrides the file path. Names are normalized to lowercase
and limited to 63 characters. The package installer calls `pins-rig-name --ensure`
to persist this name and align the OS/mDNS hostname with it; an existing valid
saved name survives upgrades. Wi-Fi setup also uses it as the default hotspot
SSID. To preserve a chosen name on upgrade, save it in `/etc/pins/rig-name`;
changing only the OS hostname does not update this file.

## API Endpoints

All HTTP endpoints except `GET /health` require the
`Authorization: Bearer <token>` header. The job-log WebSocket authenticates with
the same token in its `?token=` query parameter.

### Rig Health and Discovery

- **URL**: `GET /health`
- **Authentication**: none
- **Response**:
  ```json
  {
    "status": "ok",
    "service": "pinsdaemon",
    "rigId": "pins-a1b2c3",
    "apiVersion": 2
  }
  ```

This endpoint deliberately exposes only stable rig identity and compatibility
information. Touch-N-Stars uses it to reject a reachable endpoint belonging to a
different rig while recovering from Wi-Fi changes, and the Wi-Fi validator uses
the same identity contract for local-only PINS-to-PINS connections.

### PINS package repository

`GET /repository` returns the selected channel (`trixie` or `unstable`), active
APT suites, and repository URL. `POST /repository` with
`{"channel": "unstable"}` or `{"channel": "trixie"}` starts an authenticated job.
Poll `/jobs/{jobId}` until it succeeds before installing or updating packages.

The root-owned `manage-repository.py` helper preserves the existing signed PINS
source settings and all Debian/Raspberry Pi sources. Switching replaces the PINS
suite so only the selected channel is active, and removes any legacy experimental
overlay. APT pins prefer the selected channel and reject the other PINS channel for
`pins`, `pinsdaemon`, and `pins-plugin-*`, including lower versions when returning
to stable. Switching refreshes APT and rolls back its source and preference
changes if downloading or verifying an index fails; it does not install packages.

Plugin installation and system upgrades permit the channel's selected downgrades.
Repository switches, plugin actions, and upgrades share a lock so their APT
operations cannot overlap. The existing system upgrade endpoint installs updates
from the configured sources. Update checks and plugin metadata use the same
selected channel exclusively. Existing installations need an updated
pinsdaemon package to expose the repository endpoints.

### 1. System Upgrade

Triggers a system package upgrade.

- **URL**: `POST /upgrade`
- **Body**:
  ```json
  {
    "dryRun": false
  }
  ```
- **Response**: `JobResponse` object.
- **409 Conflict**: an upgrade is already running (this daemon's job, or a detached
  `pins-sysupgrade-<jobId>` unit that is still active after a daemon restart). The
  body names the running job so a client can follow it instead of starting another:
  `{"detail": {"message": "A system upgrade is already running.", "jobId": "<uuid>"}}`

The upgrade detaches into a transient systemd unit and records its own state in
`UPGRADE_LAST_JOB_FILE` (default `/opt/pinsdaemon/last-upgrade-job.json`), because
it often restarts pinsdaemon itself. After a restart, `GET /jobs/{jobId}` answers
from that record. A record still marked `started`/`running` whose unit is no
longer active is settled from systemd: `failed` with the unit's exit status when
the unit failed, `success` when it exited 0, otherwise `unknown` with
`errorCode: "UPGRADE_OUTCOME_UNKNOWN"` (unit gone without a result, e.g. after a
reboot or power loss). The settled record is persisted.

The final record also carries the script's `upgradeReport` and, for a failed
outcome, its `errorCode`/`errorMessage` (see "Upgrade outcome reporting"). That
record wins over the daemon's own evaluation of the unit.

### 2. Firmware Upload

Upload a firmware archive and trigger background installation if it is newer than installed firmware.

- **URL**: `POST /firmware/upload`
- **Body**: `multipart/form-data` with file field `file`.
- **Filename format**: `firmware_DDMMYYYY_HHMMSS.zip`
- **Response**: `FirmwareUploadResponse` object.
  Example (installation started):
  ```json
  {
    "status": "started",
    "message": "Firmware upload complete. Installation started.",
    "firmwareTag": "firmware_17032026_153000",
    "currentFirmwareTag": "firmware_16032026_101500",
    "job": {
      "jobId": "uuid-string",
      "status": "started",
      "exitCode": null,
      "startedAt": 1710689400.0,
      "finishedAt": null,
      "command": "sudo -n /usr/local/bin/install-firmware.sh ..."
    }
  }
  ```
  Example (already up to date):
  ```json
  {
    "status": "up_to_date",
    "message": "Firmware is already up to date",
    "firmwareTag": "firmware_17032026_153000",
    "currentFirmwareTag": "firmware_17032026_153000",
    "job": null
  }
  ```

### 3. Samba Management

Check or toggle the file sharing service.

- **URL**: `GET /samba`
- **Response**:
  ```json
  {
    "enabled": true
  }
  ```

Enable or disable the file sharing service.

- **URL**: `POST /samba`
- **Body**:
  ```json
  {
    "enable": true
  }
  ```
- **Response**: `JobResponse` object.

### 4. PHD2 Service Management

Check or toggle `phd2` state.

- **URL**: `GET /phd2`
- **Response**: `{ "enabled": true|false, "running": true|false }`

- **URL**: `POST /phd2`
- **Body**:
  ```json
  {
    "enable": true
  }
  ```
- **Response**: `JobResponse` object.

### 5. Wi-Fi Scan

Get a list of available Wi-Fi networks.

Adapter inventory and role selection are available before scanning:

- `GET /wifi/adapters` returns detected Wi-Fi interfaces, state, current
  connection, inferred role, MAC address, driver, and MTU.
- `GET /wifi/interfaces` returns the effective `client_interface` and
  `hotspot_interface`.
- `POST /wifi/interfaces` accepts those two optional snake-case fields, validates
  them against the detected adapters, persists the resolved roles, and schedules
  one reconciliation pass when the roles changed.

- **URL**: `GET /wifi/scan`
- **Response**: List of network objects.
  ```json
  [
    {
      "ssid": "MyWiFi",
      "signal_strength": -55,
      "quality": "60/70",
      "encrypted": true,
      "channel": 6,
      "frequency": 2.437,
      "mac": "00:11:22:33:44:55"
    }
  ]
  ```

### 6. Wi-Fi Connect

Connect to a specific Wi-Fi network. If connection fails, it automatically reverts to Hotspot mode.

Runtime behavior:
- The timer watchdog is the single owner of automatic recovery and fallback decisions. The NetworkManager dispatcher hook (`90-pins-wifi-recovery`) only persists a successful manual/VNC client activation that leaves single-radio hotspot-only mode; it never launches reconnect or hotspot commands from a NetworkManager callback.
- New PINS-managed client Wi-Fi profiles default to NetworkManager autoconnect priority `100`; the fallback hotspot defaults to `0`. Existing priorities are preserved during reconnection and package upgrades. Startup keeps a healthy active client connection; otherwise it tries enabled saved client profiles on the selected adapter in descending priority and last-used order before activating hotspot fallback. Hidden profiles remain eligible even when absent from scans.
- NetworkManager is the only durable owner of client credentials. The password is transported to the privileged connection job over stdin, is never written to `wifi_config.json`, and is not included in job commands or logs.
- New client profiles use deterministic PINS connection IDs and UUIDs. Automatic recovery activates the saved UUID only; it never retries a secured network without a stored NetworkManager secret.
- `wifi_config.json` is updated atomically only after the requested profile is active on the selected client interface and has an IPv4 address. A failed request keeps the previous desired network and rolls back to the hotspot.
- New client profiles require IPv4 for NetworkManager activation. Existing profiles that activate with IPv6 first get up to 45 additional seconds for IPv4 to become ready before rollback; the requested profile must remain active on the selected interface throughout that wait.
- With two Wi-Fi adapters, the internal adapter remains the default client and the optional second adapter hosts the hotspot while using ordinary gateway-based home Wi-Fi. With one adapter, the hotspot is stopped before the client attempt and restored on failure. When one PINS rig joins another PINS hotspot, its own managed AP is temporarily suspended because both field hotspots use `10.42.0.1/24`.
- `pins-wifi-watchdog.timer` runs `pins-wifi-watchdog.sh` every 10s. Networks advertising a default gateway first use an interface-bound gateway ping. If ICMP is filtered, a fresh interface-bound ARP reply from the on-link gateway also counts as healthy, provided NetworkManager confirms an active infrastructure client with IPv4. This requires `iputils-arping`; cached neighbours, association alone, and Internet connectivity are not liveness evidence. A gatewayless network is healthy only when NetworkManager reports an active infrastructure profile with IPv4, identifies an on-link DHCP server, and `http://<DHCP-server>:8000/health` returns the same valid, non-local PINS identity on consecutive checks. The short probe never uses the API secret. After 3 consecutive failed checks (~30 seconds), including loss of a verified peer, it forces the fallback hotspot. A failed hotspot activation rebuilds the complete failure window before retrying, preventing NetworkManager event storms. Only genuine failures count: a valid but not yet confirmed PINS answer (`pending`) ends a failure streak, and a peer confirmed on the same association whose `/health` is briefly unavailable while a fresh ARP reply proves the link is reported `degraded` and kept for a bounded grace period (default 180 s, `PINS_WIFI_PEER_DEGRADED_GRACE`, 0–1800). See [docs/WIFI_PEER_RECOVERY.md](docs/WIFI_PEER_RECOVERY.md) for the status/exit-code contract and policies.
- Newly created hotspot profiles use WPA2/RSN with CCMP for both pairwise and group encryption. With no configured band/channel, the effective default is 2.4 GHz channel 6; explicit settings (including 5 GHz) remain supported and the configured regulatory domain still applies. A null band/channel in the settings API means these defaults apply. Radio and security settings are included in the initial profile creation, so an invalid setting fails creation rather than silently starting an unintended profile. Existing active hotspots adopt these settings on their next recreation; package upgrades do not interrupt observing sessions to restart Wi-Fi.
- As a mixed-package compatibility safeguard, a missing or invalid viability helper cannot reject ordinary router Wi-Fi: profile activation accepts a valid interface-specific default route and the watchdog keeps using its interface-bound gateway ping. Gatewayless networks still fail closed and require the complete verified-PINS-peer path.
- The dispatcher, watchdog, and manual/API Wi-Fi connection path share `/run/pins-wifi-coordination.lock`. The dispatcher only serializes its atomic mode-file hand-off; all NetworkManager mutations are owned by the watchdog or the manual/API path.
- Hotspot profiles are fully configured before their first activation, avoiding a dnsmasq teardown/reactivation race. The local-only hotspot's dnsmasq is DHCP-only (`port=0`), so an existing DNS listener on port 53 cannot prevent AP activation; mDNS remains available through Avahi.
- Wi-Fi roles are determined from the active NetworkManager profile's `802-11-wireless.mode`, never from an SSID or profile-name prefix such as `pins-`.
- Recovery state transitions are written to the daily on-disk Wi-Fi logs, including restored client connectivity, confirmed hotspot activation, and failed hotspot attempts.
- The Debian package enables persistent systemd journal storage through `/etc/systemd/journald.conf.d/90-pins-persistent.conf`, so NetworkManager and service logs remain available after reboot.

- **URL**: `POST /wifi/connect`
- **Body**:
  ```json
  {
    "ssid": "MyWiFi",
    "password": "secretpassword",
    "auto_connect": true,
    "band": "2.4GHz"
  }
  ```
- **Response**: `JobResponse` object. Completed failed jobs may additionally contain `errorCode` and `errorMessage`; Wi-Fi codes include `MISSING_CREDENTIALS`, `INVALID_CREDENTIALS`, `NETWORK_NOT_FOUND`, `PROFILE_NOT_FOUND`, `ASSOCIATION_FAILED`, `IP_CONFIGURATION_FAILED`, `GATEWAY_UNREACHABLE`, `INTERFACE_UNAVAILABLE`, `HOTSPOT_SWITCH_FAILED`, and `UNKNOWN`.

### 7. Wi-Fi Disable (Force Hotspot)

Disable Wi-Fi client mode and force hotspot mode.

The fallback hotspot is configured as a local-only NetworkManager shared
connection. It provides DHCP addressing for access to the device, but suppresses
DHCP router and DNS options so connected phones keep using LTE/5G for Internet.
Mobile OSes may show the hotspot Wi-Fi as having no Internet; that is expected.
The hotspot uses the fixed management address `10.42.0.1/24`. Activation is not
reported as successful until NetworkManager reports an active AP on the selected
interface with that IPv4 address.

- **URL**: `POST /wifi/disable`
- **Response**: `JobResponse` object.

For backward compatibility this endpoint now selects persistent `hotspot` mode.
The rig remains in hotspot mode after reboot until a client connection is requested
or `PUT /wifi/mode` selects `auto`.

### 8. Network Mode

Network intent is persisted separately from observed NetworkManager state.

- **URL**: `GET /wifi/mode`
- **Response**:
  ```json
  {
    "desiredMode": "hotspot",
    "observedMode": "hotspot",
    "availableModes": ["auto", "hotspot"]
  }
  ```

- **URL**: `PUT /wifi/mode`
- **Body**:
  ```json
  {
    "desiredMode": "auto"
  }
  ```
- **Response**:
  ```json
  {
    "desiredMode": "auto",
    "job": {
      "jobId": "...",
      "status": "pending",
      "exitCode": null,
      "startedAt": 0,
      "finishedAt": null,
      "command": "..."
    }
  }
  ```

`auto` uses NetworkManager's saved profiles and their `connection.autoconnect`
and `connection.autoconnect-priority` settings, rather than one JSON SSID. The
legacy SSID/profile fields remain for older clients. A healthy active client is
kept even if a different saved network has a higher priority. Unavailable visible
networks are skipped after scanning; hidden profiles can still be attempted.

The watchdog retries saved networks with a 120-second cooldown after hotspot
fallback; the cooldown starts when the watchdog's fallback AP comes up, not at
the previous retry. Retries that end back on the AP double the interval up to
10 minutes; a connection that lasts resets it. On a single adapter it only
retries when station inspection succeeds, no devices are associated with the AP,
and none left it in the last 5 minutes; the station check is repeated
immediately before the AP is stopped. With separate client/hotspot adapters
it can retry without disconnecting AP clients. Explicitly selecting `auto` also
retries saved networks, including while AP clients are connected, so manual
retries may interrupt access on a single adapter. `hotspot` skips client retries.

### Saved Wi-Fi networks

- `GET /wifi/networks`: authenticated list of saved infrastructure profiles with
  `uuid`, `name`, `ssid`, `interface`, `compatible`, `auto_connect`, `priority`,
  `last_connected`, `hidden`, `band`, and `connected`. No credentials are returned.
- `PUT /wifi/networks/{uuid}`: accepts `priority` (integer, -999 through 999)
  and/or `auto_connect` (boolean). Returns a `JobResponse`; settings apply to
  future selection without interrupting an active connection.
- `POST /wifi/networks/{uuid}/connect`: activates that saved profile using its
  existing credentials, band, and preferences. Returns a `JobResponse` and rolls
  back to hotspot on failure. Disabled auto-connect remains disabled.
- `DELETE /wifi/networks/{uuid}`: forgets a saved client profile and its credentials
  through a job. Active client profiles return `409`; AP profiles are excluded.

Profiles are identified by UUID, so duplicate SSIDs and desktop-created networks
can be managed independently. The privileged `pins-wifi-networks.py` facade only
permits listing/editing/forgetting client profiles and cannot provision secrets
or write arbitrary configuration paths. Mutations share the Wi-Fi coordination
lock. `POST /wifi/connect` additionally accepts an optional `priority`; omitted
priorities preserve existing preferences or use the new-profile default.

### 9. Wi-Fi Auto-Connect

- **URL**: `GET /wifi/auto-connect`
- **Response**:
  ```json
  {
    "ssid": "MyWiFi",
    "auto_connect": true,
    "band": "2.4GHz"
  }
  ```

- **URL**: `POST /wifi/auto-connect`
- **Body**:
  ```json
  {
    "ssid": "MyWiFi",
    "auto_connect": true,
    "band": "2.4GHz"
  }
  ```

### 10. Wi-Fi Status

Return whether device is connected to Wi-Fi and detect active band, signal metrics, and active client/hotspot roles.
The response also includes `desiredMode` and `observedMode`. Observed mode is one
of `disconnected`, `client`, `hotspot`, `dual`, or `unknown`.

- **URL**: `GET /wifi/status`
- **Response**:
  ```json
  {
    "connected": true,
    "ssid": "MyWiFi",
    "band": "5GHz",
    "interface": "wlan0",
    "ipAddress": "192.168.1.42",
    "connectionName": "MyWiFi",
    "signalStrength": 67,
    "quality": "67/100",
    "channel": 36,
    "frequency": 5180.0,
    "connections": [
      {
        "role": "client",
        "connected": true,
        "ssid": "MyWiFi",
        "band": "5GHz",
        "interface": "wlan0",
        "ipAddress": "192.168.1.42",
        "connectionName": "MyWiFi",
        "signalStrength": 67,
        "quality": "67/100",
        "channel": 36,
        "frequency": 5180.0
      },
      {
        "role": "hotspot",
        "connected": true,
        "ssid": "pins-123",
        "band": null,
        "interface": "wlan1",
        "ipAddress": "10.42.0.1",
        "connectionName": "pins-123",
        "signalStrength": null,
        "quality": null,
        "channel": null,
        "frequency": null
      }
    ]
  }
  ```

Connected hotspot clients can be read from `GET /wifi/clients`. It returns a
`clients` array containing the IP address, MAC address, optional hostname, and
lease-expiry timestamp parsed from the first readable dnsmasq lease file.

### 11. Hotspot Password

Get hotspot configuration status without exposing the password value.

- **URL**: `GET /wifi/hotspot/password`
- **Response**:
  ```json
  {
    "configured": true,
    "source": "configured",
    "band": "2.4GHz",
    "channel": 6,
    "hotspotInterface": "wlan1",
    "supportedChannels": {
      "2.4GHz": [1, 6, 11],
      "5GHz": [36, 40, 44, 48]
    }
  }
  ```

Alias endpoint for the same payload:

- **URL**: `GET /wifi/hotspot/settings`

Update hotspot settings used by hotspot mode.

- **URL**: `POST /wifi/hotspot/password`
- **Body**:
  ```json
  {
    "password": "newstrongpass",
    "band": "5GHz",
    "channel": 44
  }
  ```
- **Response**:
  ```json
  {
    "status": "success",
    "message": "Hotspot default password updated",
    "configured": true,
    "appliedToActiveHotspot": false,
    "band": "5GHz",
    "channel": 44
  }
  ```
- **Validation**: password must be 8-63 characters. `band` accepts `2.4GHz` or `5GHz` (also aliases `bg`/`a`). `channel` accepts any positive integer and is checked against adapter-reported supported channels when available.

Alias endpoint for the same update behavior:

- **URL**: `POST /wifi/hotspot/settings`

### 12. System Temperature

- **URL**: `GET /system/temperature`
- **Response**:
  ```json
  {
    "celsius": 48.7,
    "fahrenheit": 119.66,
    "source": "vcgencmd"
  }
  ```

### 13. System Power Status

- **URL**: `GET /system/power-status`
- **Behavior**: Reads `vcgencmd get_throttled` and caches the result for five minutes. On Raspberry Pi 5, `supplyVoltage` contains the measured 5V input rail; it is `null` on models without the `EXT5V_V` PMIC ADC.
- **Response**:
  ```json
  {
    "supplyVoltage": 5.09,
    "underVoltage": false,
    "underVoltageOccurred": false,
    "throttled": false,
    "throttlingOccurred": false,
    "armFrequencyCapped": false,
    "armFrequencyCappingOccurred": false,
    "softTemperatureLimit": false,
    "softTemperatureLimitOccurred": false,
    "rawValue": "0x0",
    "source": "vcgencmd"
  }
  ```

### 14. System Time

- **URL**: `GET /system/time`
- **Response**:
  ```json
  {
    "timestamp": 1710000000.0,
    "iso": "2026-03-17T12:00:00"
  }
  ```

- **URL**: `POST /system/time`
- **Body**:
  ```json
  {
    "dateTime": "2026-05-06T21:30:00+02:00",
    "timezone": "Europe/Berlin"
  }
  ```
- **Response**: `JobResponse` object.

### Swap file size

- **URL**: `GET /system/swap`
- **Auth**: Bearer token required.
- Returns `supported`, `backend`, `mechanism`, `configuredSizeMb`,
  `activeFileSizeMb`, `activeSwapSizeMb`, `availableBytes`, `pendingReboot`, `optionsGb: [2, 4, 8]`,
  `defaultSizeGb: 2`, and `unsupportedReason`.
- **URL**: `PUT /system/swap`
- **Body**: `{ "sizeGb": 4 }`; only integer values `2`, `4`, and `8` are accepted.
- Returns the standard job response. Follow `/jobs/{jobId}` for completion.

The image defaults to 2 GiB compressed zram with a disk-backed writeback file.
Saving a size through this endpoint selects **traditional disk swap**, replacing
zram after the next reboot. The UI calls these sizes GB; 2/4/8 GB correspond to
2048/4096/8192 MiB. `activeSwapSizeMb` reports Linux's active total swap capacity
from `/proc/swaps` (rounded up to MiB to account for the swap header), matching
`free` and htop. `activeFileSizeMb` remains the on-disk file size for compatibility;
a zram writeback file alone does not increase active swap capacity.

The root-owned `manage-swap.py` helper writes an atomic
`/etc/rpi/swap.conf.d/99-pinsdaemon-swap.conf` override for `[Main] Mechanism=swapfile`
and `[File] FixedSizeMiB` and `MaxSizeMiB`, preserving the file path.
For older `dphys-swapfile` images it updates both `CONF_SWAPSIZE` and
`CONF_MAXSWAP` in `/etc/dphys-swapfile`. It checks storage for growth plus
256 MiB headroom, serializes operations, and rolls back if another drop-in
overrides the selected size or mechanism. Systems with no supported manager,
zram-only swap or disabled `rpi-swap` are reported as unsupported.

**Reboot is required to apply a changed size or mechanism.** The helper never
calls swapoff, resizes an active file, restarts swap services or reboots automatically.
Reboot after the observing session, then refresh status to verify active system
swap. The same size remains pending when an existing file has the requested size
but is still only backing zram. Returning to 2 GB uses the same endpoint and keeps
traditional disk swap. Updating the daemon package alone does not change swap.
Clients require the active-capacity field and request a daemon update if absent.
No additional package is installed by the swap endpoint.

References: [Raspberry Pi swap configuration](https://github.com/raspberrypi/rpi-swap/blob/main/man/man5/swap.conf.5),
[reboot requirement](https://github.com/raspberrypi/rpi-swap#making-configuration-changes),
[dphys-swapfile size cap](https://manpages.debian.org/unstable/dphys-swapfile/dphys-swapfile.8.en.html).

### 15. System Localization

Read the values currently configured on the host:

- **URL**: `GET /system/localization`
- **Response**:
  ```json
  {
    "locale": "en_GB.UTF-8",
    "wifiCountry": "DE",
    "wifiCountryPersistent": "DE",
    "wifiCountryBoot": "DE",
    "wifiCountryRuntime": "DE",
    "wifiCountryConsistent": true,
    "timezone": "Europe/Berlin",
    "keyboardLayout": "de"
  }
  ```

Read the valid choices discovered from the installed operating system:

- **URL**: `GET /system/localization/options`
- **Response**: `locales`, `wifiCountries`, `timezones`, `keyboardLayouts`, and
  `keyboardLayoutOptions` arrays. Wi-Fi countries and named keyboard layouts
  contain `{ "code", "name" }` objects. Keyboard names come from the host XKB
  rules, so clients can find codes such as `us` and `gb` by searching for
  `English`.

Apply one or more settings asynchronously:

- **URL**: `PUT /system/localization`
- **Body**: Any non-empty subset of the four fields returned by the status endpoint.
- **Response**: `JobResponse` object. Poll `GET /jobs/{jobId}` for completion.

The daemon validates every requested value against the host-provided option lists
before starting the privileged job. The installer grants only the packaged
`manage-localization.sh` command. Wi-Fi country updates use the selected country
as the source of truth, reconcile the Raspberry Pi kernel command-line regdom,
apply the runtime regulatory domain, and report success only after all three
states agree. The additional Wi-Fi country fields expose stale boot/runtime
configuration without changing the backwards-compatible `wifiCountry` field.

### Diagnostics Archive

Expose selectable troubleshooting bundles for GUI checkboxes and support team debugging.

- **URL**: `GET /diagnostics/options`
- **Response**:
  ```json
  {
    "sections": [
      {
        "key": "includePinsJournal",
        "label": "PINS journal",
        "description": "Collects journalctl logs from pins service units",
        "defaultEnabled": true
      },
      {
        "key": "includeUsb",
        "label": "USB device inventory",
        "description": "Collects lsusb and usb topology information",
        "defaultEnabled": true
      }
    ],
    "journalLinesDefault": 2000,
    "dmesgLinesDefault": 4000
  }
  ```

- **URL**: `POST /diagnostics/archive/start`
- **Body**:
  ```json
  {
    "includePinsJournal": true,
    "includeApiJournal": true,
    "includeUsb": true,
    "includeDmesg": true,
    "includeSystemInfo": true,
    "includeNetworkInfo": true,
    "includeKernelModules": true,
    "journalLines": 2000,
    "dmesgLines": 4000
  }
  ```
- **Response** (`202 Accepted`):
  ```json
  {
    "archiveId": "e6f96b6d-6f45-4c38-81c4-f778d2af8d83",
    "status": "queued",
    "pollUrl": "/diagnostics/archive/e6f96b6d-6f45-4c38-81c4-f778d2af8d83",
    "downloadUrl": "/diagnostics/archive/e6f96b6d-6f45-4c38-81c4-f778d2af8d83/download"
  }
  ```

Backward-compatible alias (same start behavior):

- **URL**: `POST /diagnostics/archive`

Poll status:

- **URL**: `GET /diagnostics/archive/{archiveId}`
- **Response**:
  ```json
  {
    "archiveId": "e6f96b6d-6f45-4c38-81c4-f778d2af8d83",
    "status": "running",
    "startedAt": 1760000000.0,
    "finishedAt": null,
    "expiresAt": null,
    "error": null,
    "downloadUrl": null
  }
  ```

Download archive when status is `success`:

- **URL**: `GET /diagnostics/archive/{archiveId}/download`
- **Response**: `application/zip` file download (`pins-diagnostics-YYYYMMDD_HHMMSS.zip`)

The ZIP contains selected troubleshooting data such as:

- a versioned manifest with boot ID, collection timestamps, and duration
- current and historical `pins`, `sysupdate-api`, NetworkManager, watchdog, dispatcher, Avahi, and kernel journals
- local pinsdaemon daily log files from `/opt/pinsdaemon/logs` retained for 5 days, including daemon output, job output, and Wi-Fi recovery decisions
- `lsusb`, `lsusb -t`, `usb-devices`
- `dmesg` tail plus USB- and network-focused driver filters
- NetworkManager device/profile state without connection secrets
- IPv4/IPv6 addresses, every routing table and rule, neighbors, DNS state, firewall rules, listening socket owners, recovery-lock state, and the sanitized PINS-peer confirmation state
- per-interface carrier/operational state, driver identity, counters, `ethtool` statistics, and Wi-Fi link information
- process/resource summaries without command-line arguments, failed units, timers, package versions, and installed network-script hashes
- basic system details (`uname`, `os-release`, `timedatectl`, service status)

The collector deliberately excludes NetworkManager secrets, hotspot passwords,
process command-line arguments, and the daemon API token.

### 16. Check Updates

Check whether updates are available for a whitelist of relevant packages.
The daemon reads installed versions locally and compares them against the configured APT Packages index.

- **URL**: `GET /updates/check`
- **Response**:
  ```json
  {
    "hasUpdates": true,
    "checkedAt": "2026-03-21T21:40:00Z",
    "packages": [
      {
        "name": "pins",
        "installedVersion": "3.3.0.1019-nightly+173",
        "latestVersion": "3.3.0.1020-nightly+174",
        "updateAvailable": true
      },
      {
        "name": "pinsdaemon",
        "installedVersion": "1.0.0-173",
        "latestVersion": "1.0.1-174",
        "updateAvailable": true
      }
    ]
  }
  ```

- **Environment variables**:
  - `UPDATES_PACKAGES_URL` (default: `https://repo.touch-n-stars.eu/reprepro/dists/trixie/main/binary-arm64/Packages`)
  - `UPDATES_PACKAGE_PATTERNS` (default: `pins,pinsdaemon,pins-plugin-*`)

### PINS Plugin Packages

`GET /plugins` lists the daemon's allowlisted PINS plugin packages with installed
and repository versions. `POST /plugins/install` and `POST /plugins/uninstall`
accept:

```json
{
  "packageName": "pins-plugin-example"
}
```

Mutating operations return a `JobResponse`. Protected core packages and names
outside the daemon allowlist cannot be removed through these endpoints.

### 17. Indi3rdparty Packages

List available packages from the latest GitHub release of:
`https://github.com/acocalypso/indi3rdparty/releases/latest`

- Debug packages are excluded (`dbg`/`dbgsym` variants).
- Supports filtering to only packages not currently installed.
- `installed` is `true` only when dpkg reports the package fully configured.
  A package left unpacked or half-configured (for example by a failed
  dependency resolution) has `installed: false`, `needsRepair: true` and its
  dpkg state in `installState`; it stays in the `onlyNotInstalled` list so that
  installing it again repairs it.

- **URL**: `GET /packages/indi3rdparty`
- **Query params**:
  - `onlyNotInstalled` (optional bool, default `false`)
  - `q` (optional string filter by package/asset name)
- **Response**:
  ```json
  {
    "checkedAt": "2026-03-24T20:10:00Z",
    "onlyNotInstalled": true,
    "packages": [
      {
        "name": "indi-some-driver",
        "assetName": "indi-some-driver_1.2.3_arm64.deb",
        "version": "1.2.3",
        "architecture": "arm64",
        "downloadUrl": "https://github.com/acocalypso/indi3rdparty/releases/download/indi3rdparty-v2.1.9-14/indi-some-driver_1.2.3_arm64.deb",
        "installed": false,
        "installedVersion": null,
        "installState": null,
        "needsRepair": false
      }
    ]
  }
  ```

Install a selected package from the same release.

- **URL**: `POST /packages/indi3rdparty/install`
- **Body**:
  ```json
  {
    "assetName": "indi-some-driver_1.2.3_arm64.deb"
  }
  ```
- **Response**: `JobResponse` object.

The job (`install-indi-package.sh`, which runs `pins-indi-install.py` under the
PINS package lock) changes nothing before every check has passed:

1. The download URL must be `https://github.com/acocalypso/indi3rdparty/releases/download/<tag>/<file>`
   with `<file>` decoding to the asset name; `%2B` (GitHub's escape for `+`) is the only escape allowed.
2. The package and every dependency are downloaded from the same release and checked against the
   release's size and SHA-256 digest, their file name, and the system architecture.
3. `Depends`/`Pre-Depends` are resolved transitively (alternatives, versions, `Provides`): relations
   that installed packages or the configured APT repositories satisfy are left to APT; others are
   taken from assets of the same release.
4. One `apt-get install` of all files is simulated. Removals, downgrades and changes to kernel,
   firmware or PINS packages are refused, and so is any package that would overwrite a file of an
   installed package it does not `Replace` (dpkg would stop half-way).
5. The transaction runs once (`--no-remove`, no `-f` retry) and every package is verified to be
   fully configured. Release dependencies are marked automatically installed.

When dpkg already reports unconfigured packages, the same transaction is run with `--fix-broken`,
still under every check above, so reinstalling a half-installed driver completes it.
Diagnostics of the last run: `/var/log/pins-indi-install/report.json`.
The last output line is `PINS_INDI_INSTALL_RESULT outcome=<installed|failed|blocked> code=<code>`.

| Exit | Code | Meaning |
| --- | --- | --- |
| 0 | — | installed and configured |
| 1 | `INDI_INSTALL_INVALID_REQUEST` | URL or asset name refused |
| 30 | `INDI_INSTALL_DOWNLOAD_FAILED` | release metadata or download failed, or digest mismatch |
| 31 | `INDI_INSTALL_INVALID_PACKAGE` | control data does not match the file name or architecture |
| 32 | `INDI_INSTALL_DEPENDENCY_PROBLEM` | dependencies unavailable or conflicting (APT simulation failed) |
| 33 | `INDI_INSTALL_UNSAFE_PLAN` | the plan removes, downgrades or changes protected packages |
| 34 | `INDI_INSTALL_APT_FAILED` | `apt-get install` failed (not retried) |
| 35 | `INDI_INSTALL_NOT_CONFIGURED` | finished, but a package is not fully configured |
| 36 | `INDI_INSTALL_BUSY` | another PINS package operation holds the lock |
| 37 | `INDI_INSTALL_FILE_CONFLICT` | a package would overwrite files of an installed package |

Read current INDI 3rdparty registry (`3rdparty.json`) including all entries grouped by type.
The registry `Name` is the INDI driver executable/selection identifier used by
the equipment setup flow. Use `Label` for the human-readable display name.
During package installation, XML driver aliases are resolved to installed driver
binary names when possible so multi-device drivers remain connectable.

- **URL**: `GET /packages/indi3rdparty/registry`
- **Response**:
  ```json
  {
    "updatedAt": "2026-06-12T10:30:00Z",
    "totalEntries": 4,
    "entriesByType": {
      "camera": [
        {"Name": "indi_asi_ccd", "Label": "ASI CCD", "Type": "camera"}
      ],
      "filterwheel": [],
      "flatpanel": [],
      "focuser": [],
      "rotator": [],
      "switches": [
        {"Name": "indi_something_switch", "Label": "SOMETHING SWITCH", "Type": "switches"}
      ],
      "telescope": [],
      "weather": []
    }
  }
  ```

Edit one registry entry by driver name. You can rename it (`Name`), relabel (`Label`), and/or move it to another type bucket (`Type`). Prefer changing `Label` for user-facing names; changing `Name` should only be done when correcting the actual INDI driver identifier.

- **URL**: `PATCH /packages/indi3rdparty/registry/{entryName}`
- **Body** (all fields optional):
  ```json
  {
    "Name": "indi_asi_ccd",
    "Label": "ASI Camera",
    "Type": "camera"
  }
  ```
- **Response**: full `Indi3rdpartyRegistryResponse` object after the update.

- **Environment variables**:
  - `INDI_RELEASE_API_URL` (default: `https://api.github.com/repos/acocalypso/indi3rdparty/releases/latest`)
  - `INDI_INSTALL_SCRIPT_PATH` (default: `/usr/local/bin/install-indi-package.sh`)
  - `INDI_3RDPARTY_JSON_PATH` (default: `/home/pi/Documents/INDI/3rdparty.json`)

### 18. ASTAP Star Databases

List installable ASTAP star databases for Raspberry Pi 64-bit.
Supported selections: `D50`, `D05`, `G05`, `W08`.

- **URL**: `GET /packages/astap/stardatabases`
- **Query params**:
  - `onlyNotInstalled` (optional bool, default `true`)
  - `q` (optional string filter by database id/label)
- **Response**:
  ```json
  {
    "checkedAt": "2026-06-09T12:00:00Z",
    "onlyNotInstalled": true,
    "packages": [
      {
        "databaseId": "D50",
        "label": "D50",
        "description": "Large star database",
        "downloadUrl": "https://sourceforge.net/projects/astap-program/files/star_databases/d50_star_database.deb/download",
        "installed": false,
        "installedPackage": null,
        "installedVersion": null
      }
    ]
  }
  ```

Install one ASTAP star database.

- **URL**: `POST /packages/astap/stardatabases/install`
- **Body**:
  ```json
  {
    "databaseId": "D50"
  }
  ```
- **Response**: `JobResponse` object.

If an ASTAP database install is already active, this endpoint returns that
active job instead of starting a second large download. Poll the job response
for `progressPhase`, byte counts, percentage, and the last progress timestamp.

- **Environment variables**:
  - `ASTAP_STAR_DATABASE_INSTALL_SCRIPT_PATH` (default: `/usr/local/bin/install-astap-star-database.sh`)
  - `ASTAP_STAR_DATABASE_STATE_FILE` (default: `/opt/pinsdaemon/astap-star-databases.json`)

### 19. Job Status

Check the status of a background job.

- **URL**: `GET /jobs/{jobId}`
- **Response**: `JobResponse` object.

`GET /jobs/latest` returns the newest runtime job or the persisted last-upgrade
job, whichever started later. General runtime jobs and their captured logs are
held in memory and do not survive a daemon restart; the last upgrade job is the
documented persistence exception.

### 20. Job Logs (WebSocket)

Stream live logs from a running job.

- **URL**: `ws://<host>:8000/logs/{jobId}?token=<token>`
- **Output**: Real-time text stream of stdout/stderr.

---

### 21. Session Notifications

The daemon keeps a connection to the PINS notification hub
(`ws://127.0.0.1:4782/hubs/notifications`) and buffers the last 500 events together with
host alerts it detects itself. PINS broadcasts its notifications only to clients connected at
that moment; the buffer lets Touch-N-Stars catch up after the phone slept or the app was in
the background, and feeds its background listener.

Every event carries a `seq` that grows by one per event and a `bootId` that changes when the
daemon restarts. Clients store both and ask for `since=<last seq>`; when `bootId` differs they
start again at `since=0`.

Event:

```json
{
  "seq": 42,
  "severity": "error",
  "source": "nina",
  "title": "Mount",
  "message": "Park failed",
  "timestamp": 1762380000.12,
  "code": null
}
```

`severity` is `info`, `success`, `warning` or `error`. `source` is `nina` (from the PINS hub) or
`system` (from the daemon). System events carry a `code`: `system.underVoltage`,
`system.underVoltageCleared`, `system.overTemperature`, `system.lowDisk`, `system.test`.
Host checks run every 60 s and alert once per incident (temperature with a 5 °C hysteresis).

- **List**: `GET /notifications?since=<seq>&limit=<1-500>`
  - **Response**: `{ "bootId", "lastSeq", "oldestSeq", "hubConnected", "truncated", "events": [...] }`.
    `truncated` is `true` when events after `since` already left the buffer.
- **Stream**: `ws://<host>:8000/notifications/stream?token=<token>&since=<seq>&bootId=<bootId>`
  - Sends `{"kind": "hello", "bootId", "lastSeq", ...}`, then every buffered event after
    `since` and every new one as `{"kind": "event", "event": {...}}`, and
    `{"kind": "ping"}` every 25 s.
- **Settings**: `GET /notifications/settings`, `PUT /notifications/settings` (partial update)

  ```json
  {
    "enabled": true,
    "includeNina": true,
    "includeSystem": true,
    "temperatureThresholdC": 80,
    "diskFreeThresholdGb": 2,
    "diskPath": "/",
    "ntfy": {
      "enabled": false,
      "url": "https://ntfy.sh/my-rig-topic",
      "minSeverity": "warning",
      "hasToken": false
    }
  }
  ```

  `ntfy.token` is write-only: send it in `PUT` to set it, `""` to clear it, or omit it to keep
  the stored one. `GET` only reports `hasToken`. Settings are stored in
  `app/notify_config.json` (mode `0600`).
- **Test**: `POST /notifications/test` with `{ "severity": "warning", "message": "...", "delaySeconds": 10 }`
  publishes a test event to every listener and, if enabled, to ntfy. `delaySeconds` (0-60)
  gives the user time to put the app in the background, where the phone shows it.
  Response: `{ "delaySeconds": 10, "event": null }` (`event` is set when published at once).

ntfy delivery is best effort: it only works while the Pi has internet (client Wi-Fi mode).
Failures are not retried; the last error is kept internally for diagnostics.

---

## Data Models

**JobResponse**
```json
{
  "jobId": "uuid-string",
  "status": "started|running|success|failed|unknown",
  "exitCode": null,
  "startedAt": 1678900000.0,
  "finishedAt": null,
  "command": "sudo ...",
  "progressPhase": "downloading",
  "progressPercent": 42,
  "progressBytes": 275251200,
  "progressTotalBytes": 655360000,
  "progressUpdatedAt": 1678900012.0
}
```

Progress fields are optional and remain `null` for jobs whose scripts do not
emit structured progress. `unknown` is final and only occurs for a persisted
upgrade whose outcome could not be established (see System Upgrade).

**FirmwareUploadResponse**
```json
{
  "status": "started|up_to_date",
  "message": "string",
  "firmwareTag": "firmware_DDMMYYYY_HHMMSS",
  "currentFirmwareTag": "firmware_DDMMYYYY_HHMMSS|null",
  "job": "JobResponse|null"
}
```

**SambaStatus**
```json
{
  "enabled": true
}
```

**Phd2Status**
```json
{
  "enabled": true,
  "running": true
}
```

**WifiStatusResponse**
```json
{
  "connected": true,
  "ssid": "MyWiFi",
  "band": "2.4GHz|5GHz|null",
  "interface": "wlan0",
  "ipAddress": "192.168.1.42",
  "connectionName": "MyWiFi",
  "signalStrength": 67,
  "quality": "67/100",
  "channel": 36,
  "frequency": 5180.0,
  "connections": [
    {
      "role": "client|hotspot",
      "connected": true,
      "ssid": "MyWiFi",
      "band": "2.4GHz|5GHz|null",
      "interface": "wlan0",
      "ipAddress": "192.168.1.42",
      "connectionName": "MyWiFi",
      "signalStrength": 67,
      "quality": "67/100",
      "channel": 36,
      "frequency": 5180.0
    }
  ]
}
```

**SystemTimeResponse**
```json
{
  "timestamp": 1710000000.0,
  "iso": "2026-03-17T12:00:00"
}
```

**PiTemperatureResponse**
```json
{
  "celsius": 48.7,
  "fahrenheit": 119.66,
  "source": "vcgencmd|thermal_zone0"
}
```

## Installation

### From Debian Package (Recommended on Pi)

1.  Download the latest `.deb` release.
2.  Install:
    ```bash
    sudo apt update
    sudo apt install ./pinsdaemon_*_arm64.deb
    ```
3.  The service `sysupdate-api` starts automatically.

### Upgrade Behavior (Debian Package)

When installing a newer `pinsdaemon` `.deb`, package hooks perform the following service sequence automatically:

1. Stop `pins` (if running).
2. Stop `gvfs-gphoto2-volume-monitor.service`.
3. Start `pins` again after installation finishes.

System upgrades run `apt-get upgrade --with-new-pkgs --allow-downgrades --no-remove`,
so a package version that adds a dependency is upgraded and the dependency installed,
instead of being kept back. The upgrade never runs `full-upgrade`/`dist-upgrade`,
never removes packages and never changes held packages.

### Upgrade outcome reporting

`system-upgrade.sh` first simulates the upgrade (`apt-get -s`), then runs it, then
verifies the result: it re-simulates the upgrade and compares each installed PINS
package (`pins`, `pinsdaemon`, `pins-*`) with its APT candidate. If a PINS package
is still pending, it tries exactly that package once with
`apt-get install --only-upgrade --no-remove`, but only if the simulation shows no
removals and no kernel changes. The raw APT state and `report.json` of the last run
are kept in `/var/log/pins-upgrade` (included in diagnostics archives). The
report is attached to the final job record as `upgradeReport`.

| Outcome | Job status | Exit | `errorCode` |
| --- | --- | --- | --- |
| `up_to_date`: nothing to install | success | 0 | — |
| `upgraded`: everything planned installed; only approved kernel holds left | success | 0 | — |
| `partial`: upgraded, but non-PINS packages kept back (listed) | success | 0 | — |
| `incomplete`: a PINS package is still pending (reason in `diagnostics`) | failed | 20 | `UPGRADE_PINS_PACKAGE_PENDING` |
| `blocked`: APT cannot resolve the upgrade; nothing changed | failed | 21 | `UPGRADE_DEPENDENCY_PROBLEM` |
| `blocked`: the upgrade would remove packages; nothing changed | failed | 22 | `UPGRADE_REMOVAL_REQUIRED` |
| `failed`: the APT transaction failed (log kept) | failed | 23 | `UPGRADE_APT_FAILED` |
| `interrupted`: dpkg state could not be repaired | failed | 24 | `UPGRADE_DPKG_INTERRUPTED` |
| `blocked`: the upgrade would change a pinned kernel package | failed | 25 | `UPGRADE_PROTECTED_PACKAGE_CHANGE` |

"System is already up to date." is printed only for `up_to_date`, and
"System upgrade completed successfully." only for `up_to_date` and `upgraded`.
A known non-zero exit status always makes the job fail, whatever the log says.
An interrupted earlier installation (`dpkg --audit` not empty) is completed
with `dpkg --configure -a` before the upgrade. Nothing is retried automatically.

If a package stays unconfigured because a dependency was never installed (an
INDI driver whose library is not in the configured repositories), the upgrade
lets APT install the missing dependencies with `install -f --no-remove`, but
only when the simulation removes nothing, changes no kernel package and no new
package would overwrite another package's files. Drivers are never removed.
Otherwise it stops with `UPGRADE_DEPENDENCY_PROBLEM`; the report's
`brokenPackages` names each unconfigured package and its unmet dependency, and
`message` says why it could not be completed automatically.

Recovery for a rig blocked this way: reinstall the driver from the INDI driver
list (the installer adds the dependency from the driver's release; the list
shows the driver with `needsRepair: true`), or remove it
(`sudo apt-get remove <driver>`), then upgrade again. A pinsdaemon older than
this fix cannot repair it itself; on such a rig check over SSH with
`sudo apt-get -s install ./<library>.deb` (the library asset of the same
release) and install it only if that shows no removals and dpkg reports no
file conflict, or remove the driver. indi-libcamera 1.2-34 cannot be completed
this way on Raspberry Pi OS: its librpicam-app ships files owned by
rpicam-apps-core and librpicam-app1, so remove that driver.

### Dependency policy (legacy updaters)

Rigs whose installed `system-upgrade.sh` predates `--with-new-pkgs` (every
pinsdaemon release before the avahi-utils change) run a plain `apt-get upgrade`.
That keeps back any package version that adds a **Depends or Recommends**
(verified against real APT in `tests/test_system_upgrade_apt.py`), and the fixed
updater ships inside that held-back package. So pinsdaemon must not gain new
`Depends`/`Recommends`; `tests/test_upgrade_report.py` enforces this. Packages
the daemon needs at runtime are installed by `ensure-required-packages.sh`
instead: right after installation (postinst starts
`pins-ensure-required-packages.service` without blocking) and again on every
daemon start. That script waits for a running upgrade and the PINS
package lock, then installs missing packages one at a time with `--no-remove`.

### Touch-N-Stars discovery integration

The Linux Touch-N-Stars plugin registers `_touchnstars._tcp` with the system
Avahi daemon using `avahi-publish-service`. pinsdaemon installs `avahi-utils`,
which provides this client, at daemon start (`ensure-required-packages.sh`); the
package only lists it under `Suggests` (see the dependency policy above). The
`_pinsdaemon._tcp` service file stays separate.

### Recovering a rig whose pinsdaemon is kept back

Symptom: the upgrade log lists `pinsdaemon` under "The following packages have
been kept back" and ends with "System is already up to date.", while
`/updates/check` still reports a newer pinsdaemon. The installed updater is a
legacy one (no `--with-new-pkgs`), and the available pinsdaemon added
`avahi-utils` to `Depends` (builds from 197c493 up to the transitional release).

- **Automatic:** once a pinsdaemon built from this repository state (no new
  Depends/Recommends) is published to the rig's channel, a normal upgrade from
  Touch-N-Stars installs it with the legacy updater. Its postinst immediately
  starts `pins-ensure-required-packages.service` (`--no-block`, its own unit, so
  a daemon restart cannot interrupt it). That job waits until the running
  upgrade has ended and released the APT/PINS locks, then installs
  `avahi-utils`, normally within a minute of the upgrade finishing. Each rig
  recovers on its own first upgrade; nothing waits for the rest of the fleet.
  The daemon also runs the same check on every start, which retries if the
  rig was offline. Every later upgrade runs the new updater.
- **Immediately (one-time, via SSH):** `sudo apt-get update && sudo apt-get install --only-upgrade pinsdaemon`
  installs pinsdaemon together with `avahi-utils`. Do not use `full-upgrade`: it
  is not needed and may remove packages.

### Manual / Development Setup

1.  **Prerequisites**: Python 3.10+ (`3.12` is used in CI), `venv`.
2.  **User Setup**:
    ```bash
    sudo useradd -r -s /bin/false sysupdate-api
    ```
3.  **Deploy Code**: Copy `app/` and `scripts/` to `/opt/pinsdaemon`.
4.  **Install Deps**:
    ```bash
    python3 -m venv venv
    ./venv/bin/pip install -r requirements.txt
    ```
5.  **Configure Sudoers**: Copy `packaging/sudoers` content to `/etc/sudoers.d/sysupdate-api`.
6.  **Run**:
    ```bash
    sudo /opt/pinsdaemon/venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
    ```
