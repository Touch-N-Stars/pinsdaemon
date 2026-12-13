# PINS-to-PINS Wi-Fi recovery: contract, policies and validation

Scope: the timer watchdog (`pins-wifi-watchdog.sh`), the viability helper
(`pins-wifi-viability.py`) and background saved-network retries
(`wifi-automanage.py --background`, `wifi-connect.sh --require-idle-ap`).
Introduced on `unstable` after the 2026-12 field reports (one client flapping
between its client link and its fallback hotspot; two client rigs repeatedly
dropping from one host rig).

## Confirmed failure mechanisms (reproduced against 3a620fa)

**A. A valid answer became a failure strike.** The helper deleted the peer
state on every failed `/health` request. The next valid answer therefore
looked new (`pending`), and the watchdog counted every non-zero exit code as
a failure. `timeout -> valid answer -> timeout` reached the 3-strike limit
and enabled the fallback hotspot although the peer had answered. The real
baseline watchdog reproduces the journal sequence
`pins_health_unavailable 1/3, peer_identity_pending 2/3, ... 3 consecutive
checks; enabling fallback hotspot`.

**B. The retry cooldown started at the wrong event.** While the fallback AP
is active the watchdog runs `wifi-automanage.py --background` every tick. Its
gate measured 120 s from the last saved-network *attempt*, not from the
fallback activation. After a long healthy period the gate was already open, so
the new single-radio AP could be torn down on the next tick (about 10 s later)
to reconnect to the same failing peer. Baseline output: retry allowed 10, 60
and 119 s after fallback.

**C. Application health was conflated with link reachability** on the peer
path; the gateway path already had an ARP fallback.

How these explain the multi-rig report (unconfirmed for Nico's rigs, see
"Open questions"): each client flapped independently through A+B. Before
c52c01e (2026-10-14) a fallback hotspot stayed up until reboot or a manual
change, so a client dropped once; since then the background retry turns every
fallback into a repeated reconnect/fallback cycle. On the host, a short
window with zero associated stations (both clients cycling) allowed its own
background retry to stop the AP whenever the host had an eligible saved
network, which knocks every client off at once.

## Viability helper contract

One line on stdout,
`PINS_WIFI_VIABILITY status=<s> mode=<gateway|pins-peer|none> reason=<r>[ rig_id=<id>]`,
and an exit code that must agree with it:

| exit | status | meaning |
| --- | --- | --- |
| 0 | `healthy` | gateway reachable (ICMP or fresh ARP), or PINS identity confirmed |
| 2 | `pending` | a valid foreign pinsdaemon identity answered; not yet confirmed (`peer_identity_pending`) |
| 3 | `degraded` | `pins_peer_arp_reachable_health_unavailable`: peer confirmed on *this* association, `/health` did not answer, fresh ARP to the DHCP server did |
| 1 | `unhealthy` | everything else |

Unhealthy peer reasons: `pins_health_unavailable` (no answer, no verified
peer, no ARP attempted), `pins_peer_unreachable` (verified peer, `/health`
and ARP failed), `pins_peer_health_grace_expired`, `pins_health_invalid`
(something answered that is not a valid pinsdaemon identity),
`peer_confirmation_timeout`, `peer_identity_matches_local_rig`, plus the
unchanged association/DHCP/local-address reasons.

Consumers:

- **Connection commit** (`pins-wifi-profile.py`, `wifi-connect.sh`) accepts
  only exit 0 with `status=healthy`. `degraded` and ARP evidence can never
  commit a connection or verify a new peer. Unchanged strict confirmation:
  two valid answers with the same identity on the same association within
  30 s (`--confirm-peer` re-probes after 1 s).
- **Watchdog** classifies strictly: `0:healthy:{gateway,pins-peer}`,
  `2:pending:pins-peer:peer_identity_pending`,
  `3:degraded:pins-peer:pins_peer_arp_reachable_health_unavailable`. Any other
  combination, malformed output, a crash or the outer timeout is a failure.
  `pending` and `degraded` reset the failure streak; failures add a strike.
- **`wifi-automanage.py`** (startup, interface changes, background) keeps an
  active client that is `healthy` or `degraded`, and resolves `pending` with
  `--confirm-peer` instead of tearing the link down.

## Peer state (`/run/pins-wifi-watchdog.peer.json`, schema 2)

All times are `CLOCK_MONOTONIC` seconds; `/run` does not survive a reboot.

- **Association**: interface, profile UUID, NetworkManager active-connection
  D-Bus path, DHCP server. Any change discards the file. The active-connection
  path replaces `connection.timestamp`, which NetworkManager documents as
  refreshed periodically while a connection is active (on the test Pi it did
  not change during a 20-minute observation, so this is defensive). The
  timestamp is still recorded for diagnostics.
- **Identity**: `rig_id`, `confirmed`, `observed_at`. Only a valid answer
  advances `observed_at`; a failed request or an ARP reply never does.
- **`verified_rig_id`**: the identity once confirmed on this association.
  It enables ARP retention and is revoked by an invalid answer, a different
  rig ID, the local rig ID or an association change.
- **`unverified_since`**: start of the current period without a confirmed
  answer. Pending answers do not reset it, so alternating or changing
  identities cannot extend it.

Policies:

1. Same identity within 30 s of its last valid answer: `healthy`, clears
   `unverified_since`. After a longer outage the first valid answer is
   `pending` (no strike) and the next one confirms.
2. `pending` lasts at most 60 s (`PEER_PENDING_LIMIT_SECONDS`) for an
   association that never confirmed this peer, or the degraded grace for a
   re-confirmation of the verified peer. After that it becomes
   `peer_confirmation_timeout` (a strike).
3. `degraded` requires a verified peer, the unchanged association, the
   existing on-link/non-local DHCP-server checks and a fresh interface-bound
   `arping` (no cached neighbour entries). It lasts at most the grace period
   (default 180 s; `PINS_WIFI_PEER_DEGRADED_GRACE`, 0–1800, 0 disables it),
   measured from the first failed check. Afterwards the watchdog counts
   `pins_peer_health_grace_expired` strikes and falls back after 3 of them.
4. `/health` and ARP both failing is a strike from the first check: a dead
   peer still falls back after the normal 3 checks; history never delays it.

Grace default: a pinsdaemon restart is systemd `RestartSec=5` plus uvicorn
start-up, and a package upgrade restarts it once. 180 s covers both with
margin while bounding how long a client whose host daemon is really dead
stays attached (about 180 s + 3 checks ≈ 4 min before fallback).

Time budget per watchdog run: `/health` (2 s connect plus 2 s read
timeouts) plus `arping -w 2` (subprocess limit 4 s) plus a few `nmcli`
calls stays below the 15 s outer timeout. The timer starts a new run only
after the previous one finished, and the shared `flock` skips overlapping
runs.

## Background retries and the fallback AP

| Rule | Value |
| --- | --- |
| Fallback dwell | 120 s after the watchdog's fallback AP came up (`--record-fallback`, only after a successful activation) |
| Retry interval | 120 s, doubled after each unproductive retry (ended back on the AP, or a reconnect that failed again within 10 min), capped at 600 s; reset by a connection that lasts |
| Single-radio stations | stations are checked every tick; no retry while any are associated or inspection fails |
| Station departure grace | no retry until 300 s after the last station was seen (client rigs that reboot or recover find their host) |
| Last-moment check | `wifi-connect.sh --require-idle-ap` re-checks stations right before stopping the AP and exits 3 without changes if any appeared |

Explicit UI/API requests and `auto` re-selection are not gated by any of these.
Persistent `hotspot` mode never retries. Separate adapters skip the station
rules. Missing or corrupt state means "no dwell, no backoff, no departure
grace", which is the previous behavior; markers from the future are ignored.
State lives in `/run/pins-wifi-automanage.state.json` (atomic replace,
4 KiB limit) beside the unchanged `/run/pins-wifi-automanage.last-attempt`.

### Trade-offs

- **Prolonged host daemon outage, link up**: clients stay attached for the
  grace period (Touch-N-Stars on the host network keeps reaching them), then
  fall back. Re-attaching requires a confirmed identity, so while the host
  daemon stays down each retry ends back on the AP and the interval grows to
  10 minutes instead of cycling every 2 minutes.
- **A user who wants the client's local fallback AP** waits up to about 4
  minutes when the host daemon died but its AP stays up. Selecting persistent
  hotspot mode is immediate.
- **A host at home** whose router comes back after an outage may wait up to
  5 minutes after its last AP station left, plus the backoff, before it
  rejoins. An explicit connect is immediate.

## Logs (journal tag `pins-wifi-watchdog`; the hostname is the rig name)

State changes are logged once, not on every tick:

- `PINS peer <rig> answered on wlan0 after N failed check(s); failure streak reset, identity confirmation pending`
- `PINS peer <rig> on wlan0: /health unavailable but link answers ARP; keeping association (degraded, bounded grace)`
- `PINS peer <rig> confirmed again on wlan0 (was degraded); association kept`
- `Wi-Fi viability failed on wlan0 (pins-peer/<reason>, check N/3; <detail>)`, for example `/health and ARP both failed` or `... beyond the grace period`
- `Fallback hotspot enabled successfully on wlan0`
- From the background helper (same unit): `Hotspot on wlan0 serves N station(s).`,
  `Background Wi-Fi retry deferred: <why>.`, `Saved network connection attempts failed; next background retry in N s.`

The diagnostics bundle adds `/run/pins-wifi-watchdog.status`, the automanage
state and the uptime to `recovery-state.txt`.

## Live single-rig results (2026-11-18, Pi clock)

The test rig was a Raspberry Pi running PINS (single radio), with management
over eth0 and the patched scripts installed in `/usr/local/bin`. The peer was
a controllable fake pinsdaemon `/health` (`rigId` `pins-testpeer`) running in
a network namespace on the LAN. nft DNAT redirected wlan0's
`192.168.178.1:8000` to it. Its modes were `ok`, `hang` (8 s without an
answer), `500`, `invalid` (no rigId) and stopped (connection refused).
wlan0 joined the real FRITZ!Box over the air, using a gatewayless clone of
the saved profile so that the PINS-peer path was taken. The watchdog ran on
its normal 15 s timer.

| Phase | Injected fault | Observed | Result |
|---|---|---|---|
| H1 | none, 4 min | healthy on every check, peer state schema 2 written | pass |
| H2 | `/health` hangs 40 s | degraded → pending → healthy, failure count stayed 0 | pass (baseline falls back) |
| M3 | daemon stopped 15 s (refused) | degraded → pending → healthy, 0 strikes | pass |
| 5xx | HTTP 500 for 30 s | degraded (classified as unavailable) → healthy, 0 strikes | pass |
| invalid | 200 without rigId for 15 s | 1 strike (`pins_health_invalid`), reset on next answer | pass |
| H4 | `/health` hangs, link up | degraded at 01:52:03, `grace_expired` at 01:55:18, 3 strikes, hotspot up at 01:55:52 (about 4 min) | pass, bounded |
| H6 | peer back after H4 | no retry during the dwell; client again at 01:58:09 (about 130 s after fallback), confirmed at 01:58:19 | pass (baseline retried after 10 s) |
| H5 | all wlan0 egress dropped (`tc netem loss 100%`) | `pins_peer_unreachable` at 3 consecutive checks; hotspot 51 s after the cut; client again 128 s after fallback | pass |
| H7 | PC USB adapter joined the fallback AP before the dwell ended | retry deferred (`stations_connected`) for about 4 min past the dwell; station left at 03:23:52, client again at 03:29:00 (308 s) | pass |
| H8 | ordinary gateway profile (FRITZ!Box) | `healthy gateway_reachable` | pass |
| H9 | `systemctl restart pins-wifi-watchdog.service` and `sysupdate-api` (pinsdaemon), on the gateway link and on the peer link | startup automanage logged `Keeping the healthy active client Wi-Fi connection.`; no profile change | pass |

Caveats:

- **H3 (interleaved 12 s timeouts) was not exercised.** The phase runner
  switched modes on the same 30 s grid as the timer ticks, so the checks ran
  just before each hang began and just after it ended. The status stayed
  healthy, but that proves nothing. Interleaving is covered by unit tests,
  and H2/M3/5xx show that consecutive unavailable checks do not strike.
- A first H5 attempt dropped ARP with nft. `arping` uses a packet socket and
  bypasses the nft ARP hooks, so that run measured the grace path (fallback
  after about 4 min), not link loss. The netem run above is the valid one.
- The fake peer is not pinsdaemon. Real pinsdaemon `/health` latency under
  imaging load was not measured.

## Multi-rig validation procedure (release gate, needs three rigs)

One Raspberry Pi cannot validate this. The gate is: rig #1 hosts the AP in
`auto` mode, rigs #2 and #3 are single-radio clients of it, all three run
this build, and a tablet uses Touch-N-Stars through rig #1's network.

1. Record on every rig: `hostname; dpkg-query -W pinsdaemon;
   sha256sum /usr/local/bin/{pins-wifi-viability.py,pins-wifi-watchdog.sh,wifi-automanage.py,wifi-connect.sh}`;
   `timedatectl` (clock offsets matter for correlation); `iw dev`.
2. Start a logger on each rig (keeps running over SSH disconnects):

   ```bash
   sudo nohup bash -c 'while true; do
     printf "%s %s conn=%s ip=%s fail=%s status=[%s] sta=%s\n" "$(date -Is)" "$(hostname)" \
       "$(nmcli -t -f GENERAL.CONNECTION device show wlan0 | cut -d: -f2-)" \
       "$(nmcli -g IP4.ADDRESS device show wlan0 | head -n1)" \
       "$(cat /run/pins-wifi-watchdog.failures 2>/dev/null)" \
       "$(cat /run/pins-wifi-watchdog.status 2>/dev/null)" \
       "$(iw dev wlan0 station dump | grep -c ^Station)"
     sleep 5; done' >> /var/tmp/pins-wifi-soak.log 2>&1 &
   ```

   On rig #1 additionally time `/health` as seen locally:
   `while true; do curl -s -o /dev/null -w "%{time_total}\n" http://127.0.0.1:8000/health; sleep 10; done`.
3. Scenarios (M1–M9 of the task), each with start/end time noted:
   connect #2 then #3, #3 then #2, both at once; restart pinsdaemon on #1
   (`sudo systemctl restart sysupdate-api`, expected: clients log `degraded`
   then `confirmed again`, no fallback); stop it for 5 minutes (expected:
   fallback after about 4 minutes, then retries every 2, 4, 8, 10 minutes, no faster);
   reboot #2 while #3 stays (expected: #3 and #1 unaffected, #1 never stops
   its AP within 5 minutes of the last station leaving); power off #1 and
   restore it (expected: both clients fall back within about 45 s and
   reconnect after the dwell/backoff once #1 is back).
4. Overnight soak (at least 9 h, ideally 12–24 h) with imaging and
   Touch-N-Stars traffic. Afterwards collect on each rig:

   ```bash
   journalctl -u pins-wifi-watchdog.service --since "<start>" -o short-iso > watchdog.log
   journalctl -u NetworkManager --since "<start>" -o short-iso > nm.log
   grep -c "enabling fallback hotspot" watchdog.log      # must be 0 on #2/#3 outside injected faults
   grep -c "keeping association (degraded"  watchdog.log # /health blips absorbed
   grep -E "Background Wi-Fi retry|serves [0-9]+ station" watchdog.log   # host decisions
   ```

   Pass: zero unintended fallbacks or AP restarts on any rig, zero
   Touch-N-Stars disconnects not explained by an injected fault, and every
   degraded episode either reconfirmed or ended in a logged grace expiry.

## Open questions

- The cause of the original frequent `/health` timeouts is not established.
  The code audit found no multi-second loop blocking in routes Touch-N-Stars
  polls. The candidates are an unbounded `sudo cat` in the INDI registry
  route, synchronous 1 MB writes during firmware upload, and a synchronous
  file append (plus a directory listing) for every printed log line. None was
  correlated with the incident. Next step: log event-loop lag and `/health`
  latency on the host during a soak.
- Nico's rigs, versions, timing (simultaneous or not) and host mode are
  unknown; the mechanisms above are confirmed in code, not on those rigs.
