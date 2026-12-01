# Peplink Router HACS Integration — Technical Specification

## 1. Purpose and Scope

`ha_peplink` integrates Peplink/Pepwave routers via local REST API, exposing WAN, cellular, usage, diagnostics, VPN, and optional GPS telemetry with selected control actions.

## 2. Integration Snapshot

- **Domain:** `ha_peplink`
- **Primary runtime component:** `PeplinkCoordinator`
- **API client:** `PeplinkApiClient` (`aiohttp`)
- **Platforms:** `binary_sensor`, `button`, `device_tracker`, `select`, `sensor`
- **Transport:** HTTP REST
- **Coordinator mode:** multi-cadence polling aggregated into one dataset

## 3. Configuration and Entry Setup

- config flow collects base URL, auth mode, credentials, and instance name
- options flow controls poll intervals and optional VPN/GPS features
- setup sequence:
	1. hardware discovery
	2. first refresh
	3. platform forwarding
	4. update listener registration

## 4. Runtime Lifecycle

1. Coordinator starts with status interval as fastest cadence.
2. WAN status poll runs every coordinator update tick.
3. Usage/diagnostics/VPN/GPS polls execute conditionally by interval.
4. Cached slow-poll data is merged with fresh status data.
5. Unload closes API session and releases resources.

## 5. Protocol and Transport Model

### 5.1 Authentication model

- user/pass mode: login endpoint with managed cookie
- token mode: token grant with refresh window
- auto re-auth on HTTP 401 and API-level auth failure responses

Auth implementation specifics:

- userpass login path: `/api/login` (expects `pauth` cookie)
- token grant path: `/api/auth.token.grant`
- token validity window: `46h` (`TOKEN_REFRESH_SECS`)
- aiohttp timeouts: connect `10s`, read `30s`

### 5.2 Request behavior

- thread-safe auth locking
- typed exception classes (auth/connection/API)

Primary API endpoints used by integration:

- `/api/status.wan.connection`
- `/api/status.wan.connection.allowance`
- `/api/config.wan.connection.priority`
- `/api/cmd.cellularModule.reset`
- `/api/info.firmware`
- `/api/status.client`
- `/api/status.pepvpn`
- `/api/info.location`
- `/cgi-bin/MANGA/api.cgi?func=status.system.info&infoType=thermalSensor%20fanSpeed`
- `/cgi-bin/MANGA/api.cgi?func=status.system.info&infoType=device`
- `/cgi-bin/MANGA/api.cgi?func=status.traffic`
- parsed response mapping into dataclasses

## 6. State and Entity Model

- coordinator publishes `PeplinkData` with WAN, usage, diagnostics, traffic, VPN, and location state
- WAN/cellular entities are created from discovered topology
- optional VPN and GPS entities are enabled by options
- health entities expose API/auth/data status for automation resilience

## 7. Command and Control Surface

- WAN priority updates (including disable path)
- cellular modem reset operations
- hardware rediscovery trigger
- cellular band selection per SIM (actions `set_cellular_bands` / `get_cellular_bands`)

Control writes route through authenticated API methods with response validation.

### 7.1 Cellular band selection

All calls use the REST API and work with token auth alone.

- **Read:** `GET /api/config.wan.connection?id=<ids>&infoType=cellular&configType=active`.
  `cellular.sim.<key>.bandSelection` is a list of band tokens, absent or `null` for Auto.
  SIM keys: `1`, `2`, `remoteSim`, `fusionSim`, `speedfusionConnect5gLte`. Polled with diagnostics.
- **Write:** `POST /api/config.wan.connection`
  `{"action":"update","instantActive":true,"list":[{"id":<conn>,"cellular":{"sim":[{"id":<1|2|key>,"bandSelection":[...]|null}]}}]}`.
  The router merges the update, so APN and other SIM settings are untouched. `carrierSelection` is
  deliberately omitted: sending `null` would clear a manual carrier choice. `instantActive` applies it at
  once and restarts the modem. Every write is read back and compared.
- **Supported bands:** `GET /api/config.wan.connection?id=<conn>&infoType=cellular&reference=yes` returns
  `reference.bandInfo`: `capability[]` rows `{mode, type, freq, list}` for every modem the firmware supports
  (~350 KB, fetched once at setup) and `description[]` display names. `mode` is matched against the port's modem
  profile, `reference.port[<portId>].cellular.moduleModel` upper-cased (what the web UI uses; status `cellular.model`
  can be less specific: Transit Duo `EM7511` → profile `em7511u`, 24 LTE bands incl. B42/B43/B48 vs 21), falling back
  to `status.wan.connection` `cellular.model` when the router gives no profile. Request the reference for **all**
  cellular ids at once: `port` only covers the requested connections' ports; `type` the network-mode carrier (`*`, `ATT`, `TMO`, `Verizon`, ...;
  Auto modes use `*`); `freq` the SIM's `mobileType` (`*`, `LTE`, `3G`, ...). Fallback order:
  (type, freq) → (type, *) → (*, freq) → (*, *). A model listed only as variants (`EM9190_S1F1`) gets the
  union of its variants, flagged inexact. Without the table, `band_capabilities.json` (from 8.6.1) is used.
- **Reconnect event:** after every applied change a background task (shielded, so a cancelled call doesn't stop
  it) runs the reconnect wait and fires `ha_peplink_cellular_reconnected` with `entity_id` (the Band Selection
  sensor, via the entity registry), `entry_id, wan, conn_id, sim, applied` plus the link result (`connected, status, seconds, restart_seen, bands`). It uses the action's
  `wait_for_connection` as its timeout, or 300 s when the action didn't wait; the action awaits the same task.
- **No-op requests:** a request equal to the current setting skips the write (`changed: false`), so it
  doesn't restart the modem.
- **Link up:** status message starting with "connected" (8.5.1 says "Connected to AT&T") or "standby", or
  `statusLed` green, and carrier components present. Bands in the wait are named like the sensors ("Unknown" → channel).
- **Reconnect wait:** the modem restarts ~25–30 s after the write (BR1 Pro, 8.6.1: "Connecting..." for
  ~15 s, new IP). After a write, status is polled every 2 s; the link counts as up when it reports
  Connected or Standby with carrier data, after having been seen down. If no drop is seen within 60 s,
  it is taken as up.
- **Carrier data:** `status.wan.connection` `cellular.rat[].band[]`: the first component is the primary
  carrier; secondary components often omit `channelWidth`, `sinr` and `rsrq`, and some report `name: "Unknown"`
  (seen on 8.5.1 for an AT&T Band 30 secondary, EARFCN 9820).
- **Band names from channels:** `reference.bandInfo.description[]` carries each band's downlink channel range
  (LTE EARFCN; 5G NR-ARFCN). An "Unknown" carrier is named from its channel: LTE ranges are disjoint; 5G only
  when exactly one band matches (n77/n78, n38/n41, n2/n25 overlap). Marked `band_from_channel`.
- **16-bit EARFCNs:** the EM7511 reports EARFCNs above 65535 modulo 65536 (Band 66 at 67086 arrives as 1550;
  the EM7690 reports 67036 in full). For a named carrier, the reported value is corrected when only
  value + 65536 lies in the named band. Per modem, the coordinator learns whether it truncates (a corrected value)
  or not (a named carrier above 65535); for "Unknown" carriers on a modem that may truncate, both readings are
  tried and the band is named only when they agree.

## 8. Reliability and Recovery

- auth/transport/API failures are handled as distinct categories
- non-critical slow poll failures do not drop all coordinator state
- re-auth retry logic handles session/token expiration
- integration reload on options change keeps topology and cadence consistent

Default cadence constants:

- status: `10s`
- usage: `60s`
- diagnostics: `30s`
- VPN: `60s`
- GPS: `120s`

Allowed interval range: `5..3600s`.

On partial failures, coordinator intentionally retains last successful slow-poll caches (usage/diag/vpn/gps) while continuing status polls.

## 9. Diagnostics and Observability

- global health flags: `api_connected`, `authenticated`, `data_healthy`
- diagnostics include firmware/device info/fans/temperature/client count
- per-WAN traffic and usage telemetry are retained for troubleshooting

Traffic normalization detail: bandwidth API values are interpreted as kbps and converted to Mbps (`/1000`) before entity publication.

## 10. Security and Safety Notes

- supports credentialed local API auth modes with scoped handling
- no cloud dependency required by integration runtime
- optional GPS is explicit opt-in via options flow

## 11. Evolution Notes (Commit History)

Recent trajectory includes:

- initial HA-native API polling implementation
- setup/reload hardening
- migration to `ha_peplink` domain naming
- HACS/CI and repository metadata improvements
- 1.2.0: cellular engineering data and band selection (issue #1)
- 1.2.1: name "Unknown" carriers from their channel; correct 16-bit-truncated EARFCNs
- 1.2.2: match the band table on the port's modem profile (reference.port[].cellular.moduleModel), as the web UI does;
  `ha_peplink_cellular_reconnected` event after band changes
- 1.2.3: link-up accepts "Connected to <carrier>"; event bands named; event carries `entity_id`

## 12. Known Constraints

- endpoint shape/availability can vary by model and firmware
- optional VPN/GPS entities require both feature toggle and device support
- interval tuning is a freshness vs API-load tradeoff

## 13. Extension Guidelines

1. Add new endpoints in API client first with typed parse paths.
2. Integrate new signals into existing cadence buckets when possible.
3. Keep coordinator output strongly typed through dataclass models.
4. Preserve auth-expiry handling as cross-cutting request behavior.
5. Prefer additive optional entities for model-specific feature sets.
