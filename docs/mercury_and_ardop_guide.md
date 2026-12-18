# Rhizomatica Mercury & ARDOP (`ardopcf`) Operator Guide

This guide covers configuring, operating, beaconing (both online in Winlink's public RMS directory and on RF), and troubleshooting **Rhizomatica Mercury** (`mercuryv2`) and **ARDOP** (`ardopcf`) transports in `rmsgateway-next`.

---

## 1. Overview & Architecture

Both transports implement the shared `RFSession` protocol (`src/rmsgateway/transport.py`), allowing `ProxySession` to pipe raw Winlink B2F sessions directly to `cms.winlink.org:8772`:

| Transport | Modem Binary | TCP Ports (Default / FT-991 Shack) | Data Framing | Heartbeat / Liveness |
|---|---|---|---|---|
| **Mercury** | `mercury` (`mercuryv2` 1.9.28+ recommended; 1.9.24 compatible) | Control `:8300`, Data `:8301`, Broadcast KISS `:8100` / FT-991 `:8750`, `:8751`, `:8752` | Raw binary stream on data port; KISS `0x03` on broadcast port | OS TCP keepalive + 95 s watchdog backed by Mercury's 60 s `IAMALIVE` |
| **ARDOP** | `ardopcf` (`1.0.4.1.3+`) | Command `:8515`, Data `:8516` / FT-991 `:8535`, `:8536` | TX: `[uint16 BE len][payload]` (`<= 1024 B`); RX: `[uint16 BE total_len][3-byte tag ARQ/IDF/FEC/ERR][payload]` | OS TCP keepalive + active `STATE\r` polling (10 s idle / 5 s active, 35 s timeout) |

### Mercury Version Compatibility (`1.9.24` vs `1.9.28+`)

- `rmsgateway-next` handles both **Mercury 1.9.28+** (2-line `VERSION` reply: `VARA version 4.9.0 registered` + `VERSION MERCURY HF v4.9.0 (Mercury v1.9.28)`, `CWID ON/OFF`, `STATION LAYOUT=2` gateway beacons, `STATION LAYOUT=3` plain-ASCII Station ID, `IDSENT`/`IDHEARD`) and older `1.9.24` builds.
- For public over-the-air interoperability with `1.9.28+` Winlink clients and plain-ASCII FCC Station ID (`CWID ON`), upgrading `/usr/local/bin/mercury` to `1.9.28+` across shack hosts is strongly recommended (`1.9.28` is wire-incompatible with `1.9.24` connect frames).

---

## 2. Online Winlink Public Directory Beaconing (`ChannelReporter`)

Winlink's `/channel/add` API uses the official integer `ModeMappings` enum and always expects **RF Center Frequency in Hz** (for HF USB, `center = USB_dial_hz + 1500`; e.g., `7.1020 MHz` USB dial = `7103500 Hz` center, keeping a `2300 Hz` emission strictly inside the US FCC 47 CFR § 97.221(b) 40m ACDS subband `7.100–7.105 MHz`).

| Transport | Config Bandwidth / Baud | Winlink `Mode` Enum | Winlink `Baud` | Default `ServiceCode` |
|---|---|---|---|---|
| **Packet (AX.25)** | `300` / `1200` / `2400` / `4800` / `9600` | `0` / `0` / `1` / `2` / `3` | `300`..`9600` | `PUBLIC` |
| **Mercury** | `500` / `2300` / `2750` Hz | `53` (`VARA500`) / `50` (`VARA`) / `54` (`VARA2750`) | `0` | `MERCURY` |
| **ARDOP** | `200*` / `500*` / `1000*` / `2000*` | `40` / `41` / `42` / `43` | `0` | `PUBLIC` |

> **Why `ServiceCode=MERCURY`?** Winlink has not yet allocated a dedicated Mercury mode integer. Live Mercury gateways on the Winlink network advertise using VARA HF bandwidth codes (`50`, `53`, `54`) with `ServiceCode=MERCURY`, which Winlink Express / Pat Mercury users filter on cleanly.

- Requests include `format=json` and redact `CMS_API_KEY` from all log messages.
- Use `GET /api/channels` to inspect active channel specs and registration status, `POST /api/channel/report` (with optional `{"transport": "mercury"}`) to force an immediate update, and `POST /api/channel/delete` (`{"callsign": "...", "frequency_hz": ..., "mode_code": ...}`) to deregister stale or temporary test channels via `POST /channel/delete?format=json`.

---

## 3. On-RF Beaconing & FCC Part 97.119 Station ID

### Mercury RF Beacons

- **Host-Driven `STATION LAYOUT=2` (`MERCURY_BEACON_MODE=station`, recommended)**:
  - Encodes Mercury's exact 14-byte `STATION LAYOUT=2` (`SVC=RMS`) binary frame (`0xE2` + 6-byte LE right-to-left base-40 callsign + uint32 LE USB dial Hz + uint16 LE 4-char Maidenhead grid + `(bw_token | (5 << 2))`), wraps it in KISS command `0x03` (`CMD_MODEM_FRAME`), and sends it to `MERCURY_BCAST_PORT`.
  - Keep `[beacon] enable = false` in `mercury.ini` when using `station` mode so host and modem do not double-beacon.
  - Supports Web UI toggles, interval control (`>= 300 s` floor, default `900 s`, `±10%` jitter), **Beacon Now** button, and Prometheus counters (`rmsgateway_mercury_beacons_tx_total`).
- **`CQFRAME` (`MERCURY_BEACON_MODE=cqframe`)**: Sends `CQFRAME <callsign> <bw_hz>` on the control port.
- **`native` / `off`**: Delegates beaconing to `mercury.ini [beacon]` or disables host RF beacons.
- **Plain-ASCII Station ID (`MERCURY_CWID=true`)**: Sends `CWID ON` at connect so Mercury transmits `STATION LAYOUT=3` plain-ASCII ID frames (`IDSENT`) at the end of ARQ sessions.

### ARDOP RF Beacons

- **In-Session & End-of-Session ID**: `ardopcf` automatically transmits 4FSK `IDFrame` (and Morse CWID when `ARDOP_CWID=TRUE` or `ONOFF`) every 9 minutes during connected sessions and at session end.
- **Periodic Idle `SENDID` (`ARDOP_BEACON_ENABLED=true`)**: `ArdopClient` periodically sends `SENDID\r` (minimum `300 s` interval, default `900 s`, `±10%` jitter) **only** when `state == "DISC"`, PTT is off, channel is clear (`not busy`), no session is active, and any shared `rig_group` is idle.

---

## 4. Configuration Recipes

### Mercury on FT-991 (`shack.localdomain:8750/8751/8752`, 40m 7.1020 MHz USB Dial)

```ini
MERCURY_ENABLED=true
MERCURY_HOST=shack.localdomain
MERCURY_PORT=8750
MERCURY_BCAST_PORT=8752
MERCURY_CALLSIGN=K7NGS-5
MERCURY_BANDWIDTH_HZ=2300
MERCURY_LISTEN=true
MERCURY_CWID=true
MERCURY_BUSY_DETECT=false
MERCURY_FREQUENCY_HZ=7103500
MERCURY_POWER_WATTS=25
MERCURY_SERVICE_CODE=MERCURY
MERCURY_CHANNEL_REPORT_ENABLED=true
MERCURY_BEACON_ENABLED=true
MERCURY_BEACON_MODE=station
MERCURY_BEACON_INTERVAL_SECS=900
MERCURY_RIG_GROUP=ft991
```

### ARDOP on FT-991 (`shack.localdomain:8535/8536`, 40m 7.1020 MHz USB Dial)

```ini
ARDOP_ENABLED=true
ARDOP_HOST=shack.localdomain
ARDOP_PORT=8535
ARDOP_CALLSIGN=K7NGS-5
ARDOP_GRID_SQUARE=CN86rx
ARDOP_ARQ_BW=2000MAX
ARDOP_ARQ_TIMEOUT_SECS=90
ARDOP_CWID=TRUE
ARDOP_BUSYDET=5
ARDOP_LISTEN=true
ARDOP_FREQUENCY_HZ=7103500
ARDOP_POWER_WATTS=25
ARDOP_SERVICE_CODE=PUBLIC
ARDOP_CHANNEL_REPORT_ENABLED=true
ARDOP_BEACON_ENABLED=true
ARDOP_BEACON_INTERVAL_SECS=900
ARDOP_RIG_GROUP=ft991
```

---

## 5. REST API Quick Reference

```bash
# Inspect status
curl -s https://rms.microk8s.internal/api/mercury/status | jq
curl -s https://rms.microk8s.internal/api/ardop/status | jq
curl -s https://rms.microk8s.internal/api/channels | jq

# Trigger on-demand RF beacons
curl -s -X POST https://rms.microk8s.internal/api/mercury/action \
  -H 'Content-Type: application/json' -d '{"action":"beacon_now"}'
curl -s -X POST https://rms.microk8s.internal/api/ardop/action \
  -H 'Content-Type: application/json' -d '{"action":"send_id"}'

# Trigger online Winlink channel report for one transport
curl -s -X POST https://rms.microk8s.internal/api/channel/report \
  -H 'Content-Type: application/json' -d '{"transport":"mercury"}'

# Delete a stale or test Winlink channel listing
curl -s -X POST https://rms.microk8s.internal/api/channel/delete \
  -H 'Content-Type: application/json' \
  -d '{"callsign":"K7NGS-5","frequency_hz":7103500,"mode_code":50}'
```

---

## 6. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Mercury control port disconnects immediately after connect | Single-client refusal (`1.9.26+`): another client (e.g., Grid Buster) is connected to `:8750` | Disconnect the other client or yield the radio in Grid Buster, then click **Reconnect**. |
| `ARDOP` drops unexpectedly on connect | `ardopcf` overwrites `TCPControlSock` without closing the previous client when two clients compete | Ensure only `rmsgateway-next` connects to `:8535/:8536`. |
| Mercury `Beacon Now` returns HTTP `409` | Channel is busy, PTT is keyed, session active, `beacon_mode` is `native`/`off`, or `rig_group` is held by sibling modem | Wait for channel clear or switch `beacon_mode` to `station`. |
| ARDOP `Send ID Now` returns HTTP `409` | ARDOP is not in `DISC` state, channel is busy, or `rig_group` is busy | Wait for session disconnect / channel clear. |
| Winlink listing shows `"SupportedModes": "Unknown"` | Stale entry registered with legacy baud rate (`Mode=1200`) instead of Winlink enum (`Mode=0`) | Call `POST /api/channel/delete` with `mode_code: 1200`, then `POST /api/channel/report`. |
