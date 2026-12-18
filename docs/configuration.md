# Configuration Reference

All configuration is via environment variables loaded from a `.env` file in the project root (using `python-dotenv`). Copy `.env.example` to `.env` and edit it before starting the gateway.

Required variables will cause an immediate `EnvironmentError` on startup if missing. Optional variables fall back to the documented defaults.

---

## Winlink Credentials

| Variable | Required | Default | Description |
|---|---|---|---|
| `GATEWAY_CALLSIGN` | ✅ | — | RF/AX.25 callsign including SSID (e.g. `K7NGS-5`). This is what radio clients connect to over the air and what appears in WL2KREPORT. |
| `CMS_PASSWORD` | ✅ | — | Winlink account password (same as used in Winlink Express). |
| `CMS_CALLSIGN` | | Stripped from `GATEWAY_CALLSIGN` | Winlink account callsign for `cms.winlink.org:8772` authentication. Typically your base callsign **without** an SSID (e.g. `K7NGS`). If omitted, the SSID is stripped from `GATEWAY_CALLSIGN` automatically. |

---

## Direwolf KISS Interface

| Variable | Required | Default | Description |
|---|---|---|---|
| `KISS_ENABLED` | | `true` | Enable or disable the Direwolf KISS / AX.25 VHF transport (`true`/`false`). |
| `DIREWOLF_HOST` | | `direwolf.localdomain` | Hostname or IP of the Direwolf KISS TCP server. |
| `DIREWOLF_PORT` | | `8011` | TCP port for Direwolf KISS interface (set by `KISSPORT` in `direwolf.conf`). |

---

## ProjectUltra Network Modem (`ultra_tnc`)

Connects `rmsgateway-next` over TCP to a remote or local ProjectUltra `ultra_tnc` instance (which must be started with `--bind 0.0.0.0` for LAN access). Because `ultra_tnc` enforces a single active TCP client per port, yield the port in Grid Buster (`POST /api/ultra/<port>/external-yield`) before enabling `ULTRA_ENABLED=true` against a Grid Buster-managed radio.

| Variable | Required | Default | Description |
|---|---|---|---|
| `ULTRA_ENABLED` | | `false` | Enable or disable the ProjectUltra `ultra_tnc` transport (`true`/`false`). |
| `ULTRA_HOST` | | `127.0.0.1` | Hostname or IP of the `ultra_tnc` server (e.g. `shack.localdomain`). |
| `ULTRA_PORT` | | `8300` | TCP command port of `ultra_tnc` (e.g. `8950` for FT-991 in Grid Buster, `8300` for standalone). |
| `ULTRA_DATA_PORT` | | `ULTRA_PORT + 1` | Optional override for the `ultra_tnc` TCP data port. |
| `ULTRA_CALLSIGN` | | `GATEWAY_CALLSIGN` | Primary `MYCALL` callsign advertised by `ultra_tnc` (e.g. `K7NGS-5`). |
| `ULTRA_SECONDARY_CALLSIGNS` | | *(empty)* | Up to 4 optional comma- or space-separated secondary callsigns appended to `MYCALL`. |
| `ULTRA_BANDWIDTH_HZ` | | `2300` | Operating bandwidth sent via `BW<hz>`: `500`, `2300`, or `2750`. |
| `ULTRA_COMPRESSION` | | `false` | Modem-level zlib compression (`COMPRESSION ON/OFF`). Keep `false` for Winlink B2F (already LZHUF-compressed). |
| `ULTRA_LISTEN` | | `true` | Automatically send `LISTEN ON` after both TCP sockets connect and bootstrap completes. |
| `ULTRA_TELEMETRY_POLL_SECS` | | `5.0` | Idle polling interval (seconds) for `TELEMETRY` JSON (or upstream `STATS` fallback). |

---

## Rhizomatica Mercury (`mercuryv2`) & ARDOP (`ardopcf`)

See `.env.example` and [`docs/mercury_and_ardop_guide.md`](mercury_and_ardop_guide.md) for full `MERCURY_*` and `ARDOP_*` configuration tables, Winlink `ModeMappings` enums, RF beacon modes (`station` / `cqframe` / `native` / `off`, ARDOP `SENDID`), and `MERCURY_RIG_GROUP` / `ARDOP_RIG_GROUP` interlock setup.

Key environment variables:

- **Mercury**: `MERCURY_ENABLED`, `MERCURY_HOST`, `MERCURY_PORT` (`8300` default / `8750` FT-991), `MERCURY_DATA_PORT`, `MERCURY_BCAST_PORT` (`8100` when port=8300 else `port+2`), `MERCURY_CALLSIGN`, `MERCURY_SECONDARY_CALLSIGNS`, `MERCURY_BANDWIDTH_HZ` (`500`/`2300`/`2750`), `MERCURY_LISTEN`, `MERCURY_CWID`, `MERCURY_BUSY_DETECT`, `MERCURY_FREQUENCY_HZ` (RF center Hz), `MERCURY_POWER_WATTS`, `MERCURY_SERVICE_CODE` (`MERCURY`), `MERCURY_CHANNEL_REPORT_ENABLED`, `MERCURY_BEACON_ENABLED`, `MERCURY_BEACON_MODE` (`station`), `MERCURY_BEACON_INTERVAL_SECS` (`900`, min `300`), `MERCURY_RIG_GROUP`.
- **ARDOP**: `ARDOP_ENABLED`, `ARDOP_HOST`, `ARDOP_PORT` (`8515` default / `8535` FT-991), `ARDOP_DATA_PORT`, `ARDOP_CALLSIGN`, `ARDOP_AUX_CALLSIGNS`, `ARDOP_GRID_SQUARE`, `ARDOP_ARQ_BW` (`2000MAX`, etc.), `ARDOP_ARQ_TIMEOUT_SECS` (`90`), `ARDOP_CWID` (`TRUE`/`ONOFF`/`FALSE`), `ARDOP_BUSYDET` (`0..10`), `ARDOP_DRIVELEVEL`, `ARDOP_LISTEN`, `ARDOP_FREQUENCY_HZ` (RF center Hz), `ARDOP_POWER_WATTS`, `ARDOP_SERVICE_CODE` (`PUBLIC`), `ARDOP_CHANNEL_REPORT_ENABLED`, `ARDOP_BEACON_ENABLED`, `ARDOP_BEACON_INTERVAL_SECS` (`900`, min `300`), `ARDOP_RIG_GROUP`.

---

## Station Info (Channel Registration)

These values are reported to the Winlink station database every 30 minutes, equivalent to LinBPQ's `WL2KREPORT` statement.

| Variable | Required | Default | Description |
|---|---|---|---|
| `GATEWAY_GRID_SQUARE` | | `AA00` | 4 or 6 character Maidenhead grid locator (e.g. `CN86rx`). |
| `GATEWAY_FREQUENCY_HZ` | | `144900000` | Operating frequency in Hz (e.g. `144930000` for 144.930 MHz). |
| `GATEWAY_BAUD_RATE` | | `1200` | Baud rate (`300`, `1200`, `2400`, `4800`, `9600`, `19200`, `38400`). Automatically mapped to Winlink's `ModeMappings` integer enum (`0..5`) while passing the baud rate in `Baud`. |
| `GATEWAY_POWER_WATTS` | | `50` | Transmitter power in watts. |
| `GATEWAY_ANTENNA_HEIGHT_FT` | | `20` | Antenna height above average terrain in feet. |
| `GATEWAY_ANTENNA_GAIN_DB` | | `0` | Antenna gain in dBd. |
| `GATEWAY_ANTENNA_DIRECTION` | | `0` | Antenna direction in degrees (0 = omnidirectional). |
| `BAND_PLAN_REGION` | | `US` | Band-plan compliance guardrail region: `US` (default, strictly enforces FCC 47 CFR § 97.221(b) ACDS subbands, `<= 2.8 kHz` HF cap, `<= 500 Hz` / `<= 200 W` on 30m, protected CW/FT8/IBP/APRS/Satellite/Simplex exclusions, and blocks 160m/60m automatic control across startup config, Web API, RF beacons, and `api.winlink.org` reporting) or `NONE` (opt-out for non-US operators). |

---

## CMS Connection

| Variable | Required | Default | Description |
|---|---|---|---|
| `CMS_HOST` | | `cms.winlink.org` | Winlink CMS hostname for B2F proxy sessions. |
| `CMS_PORT` | | `8772` | CMS TCP port. |
| `CMS_API_HOST` | | `api.winlink.org` | Winlink API host for channel registration heartbeats. Alternative: `www.winlink.org` (port 8778 may be blocked by some firewalls). |
| `CMS_API_PORT` | | `80` | Winlink API port. |
| `CHANNEL_REPORT_ENABLED` | | `true` | Enable periodic Winlink public directory heartbeats (`true`/`false`). When `false`, `CMS_API_KEY` is optional. |
| `CMS_API_KEY` | ✅ (when `CHANNEL_REPORT_ENABLED=true`) | — | API key for `api.winlink.org/channel/add`. |

---

## Web Dashboard

| Variable | Required | Default | Description |
|---|---|---|---|
| `WEB_HOST` | | `0.0.0.0` | Interface to bind the web dashboard. Use `127.0.0.1` to restrict to localhost. |
| `WEB_PORT` | | `8080` | Web dashboard port. |

---

## Example `.env` Configurations

### Dual-Transport (Direwolf VHF AX.25 + ProjectUltra HF/VHF)

```ini
# Winlink Credentials
GATEWAY_CALLSIGN=K7NGS-5
CMS_PASSWORD=your-cms-password
CMS_CALLSIGN=K7NGS

# Direwolf (VHF AX.25)
KISS_ENABLED=true
DIREWOLF_HOST=direwolf.localdomain
DIREWOLF_PORT=8011

# ProjectUltra Network Modem (ultra_tnc)
ULTRA_ENABLED=true
ULTRA_HOST=shack.localdomain
ULTRA_PORT=8950
ULTRA_CALLSIGN=K7NGS-5
ULTRA_BANDWIDTH_HZ=2300
ULTRA_COMPRESSION=false
ULTRA_LISTEN=true

# Station Info (VHF channel registration)
GATEWAY_GRID_SQUARE=CN86rx
GATEWAY_FREQUENCY_HZ=144930000
GATEWAY_BAUD_RATE=1200
GATEWAY_POWER_WATTS=10
GATEWAY_ANTENNA_HEIGHT_FT=20
GATEWAY_ANTENNA_GAIN_DB=5
GATEWAY_ANTENNA_DIRECTION=0

# CMS
CMS_HOST=cms.winlink.org
CMS_PORT=8772
CMS_API_HOST=api.winlink.org
CMS_API_PORT=80
CHANNEL_REPORT_ENABLED=true
CMS_API_KEY=your-api-key

# Web Dashboard
WEB_HOST=0.0.0.0
WEB_PORT=8080
```

### ProjectUltra-Only (No Direwolf or `CMS_API_KEY` Required)

```ini
GATEWAY_CALLSIGN=N0CALL-5
CMS_CALLSIGN=N0CALL
CMS_PASSWORD=your-cms-password

KISS_ENABLED=false
CHANNEL_REPORT_ENABLED=false

ULTRA_ENABLED=true
ULTRA_HOST=192.168.1.50
ULTRA_PORT=8300
ULTRA_CALLSIGN=N0CALL-5
ULTRA_BANDWIDTH_HZ=2300
ULTRA_COMPRESSION=false
ULTRA_LISTEN=true

WEB_HOST=0.0.0.0
WEB_PORT=8080
```

See [`docs/projectultra_guide.md`](projectultra_guide.md) for complete `ultra_tnc` setup instructions, radio conditioning, and Grid Buster handoff steps.

---

## Equivalent LinBPQ Configuration

For reference, the equivalent LinBPQ settings for this gateway are:

```
CMS=1
CMSCALL=K7NGS
CMSPASS=your-cms-password

PORT
  PORTNUM=3
  ID=144.930 MHz 1200 bps
  TYPE=ASYNC
  PROTOCOL=KISS
  IPADDR=192.168.0.222
  TCPPORT=8011
  WL2KREPORT PUBLIC, www.winlink.org, 8778, K7NGS-5, CN86rx, 00-23, 144930000, PKT1200, 10, 20, 5, 0
ENDPORT
```
