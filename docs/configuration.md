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
| `DIREWOLF_HOST` | | `direwolf.localdomain` | Hostname or IP of the Direwolf KISS TCP server. |
| `DIREWOLF_PORT` | | `8011` | TCP port for Direwolf KISS interface (set by `KISSPORT` in `direwolf.conf`). |

---

## Station Info (Channel Registration)

These values are reported to the Winlink station database every 30 minutes, equivalent to LinBPQ's `WL2KREPORT` statement.

| Variable | Required | Default | Description |
|---|---|---|---|
| `GATEWAY_GRID_SQUARE` | | `AA00` | 4 or 6 character Maidenhead grid locator (e.g. `CN86rx`). |
| `GATEWAY_FREQUENCY_HZ` | | `144900000` | Operating frequency in Hz (e.g. `144930000` for 144.930 MHz). |
| `GATEWAY_BAUD_RATE` | | `1200` | Baud rate. Used as both the `Mode` and `Baud` fields in the WL2K channel registration API. Valid values: `300`, `1200`, `2400`, `4800`, `9600`. |
| `GATEWAY_POWER_WATTS` | | `50` | Transmitter power in watts. |
| `GATEWAY_ANTENNA_HEIGHT_FT` | | `20` | Antenna height above average terrain in feet. |
| `GATEWAY_ANTENNA_GAIN_DB` | | `0` | Antenna gain in dBd. |
| `GATEWAY_ANTENNA_DIRECTION` | | `0` | Antenna direction in degrees (0 = omnidirectional). |

---

## CMS Connection

| Variable | Required | Default | Description |
|---|---|---|---|
| `CMS_HOST` | | `cms.winlink.org` | Winlink CMS hostname for B2F proxy sessions. |
| `CMS_PORT` | | `8772` | CMS TCP port. |
| `CMS_API_HOST` | | `api.winlink.org` | Winlink API host for channel registration heartbeats. Alternative: `www.winlink.org` (port 8778 may be blocked by some firewalls). |
| `CMS_API_PORT` | | `80` | Winlink API port. |
| `CMS_API_KEY` | ✅ | — | API key for `api.winlink.org/channel/add`. Required for channel registration. |

---

## Web Dashboard

| Variable | Required | Default | Description |
|---|---|---|---|
| `WEB_HOST` | | `0.0.0.0` | Interface to bind the web dashboard. Use `127.0.0.1` to restrict to localhost. |
| `WEB_PORT` | | `8080` | Web dashboard port. |

---

## Example `.env`

```ini
# Winlink Credentials
GATEWAY_CALLSIGN=K7NGS-5
CMS_PASSWORD=your-cms-password
CMS_CALLSIGN=K7NGS

# Direwolf
DIREWOLF_HOST=direwolf.localdomain
DIREWOLF_PORT=8011

# Station Info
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
CMS_API_KEY=your-api-key

# Web Dashboard
WEB_HOST=0.0.0.0
WEB_PORT=8080
```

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
