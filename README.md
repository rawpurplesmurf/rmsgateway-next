# rmsgateway-next

A modern, Python `asyncio`-based **Winlink RMS gateway** that bridges radio clients over **AX.25/KISS** (Direwolf), **ProjectUltra (`ultra_tnc`)**, **Rhizomatica Mercury (`mercuryv2`)**, and **ARDOP (`ardopcf`)** to the Winlink Common Message Server (CMS) network.

```text
VHF/UHF Radio Client ──RF/AX.25───► Direwolf TNC (KISS :8011) ────────┐
HF/VHF Radio Client  ──RF/Ultra───► ProjectUltra ultra_tnc (:8950/51) ┤
HF Radio Client      ──RF/Mercury─► Mercury mercuryv2 (:8750/51/52) ──┼──► rmsgateway-next ──TCP:8772──► Winlink CMS
HF Radio Client      ──RF/ARDOP───► ARDOP ardopcf (:8515/8516) ───────┘
```

The gateway operates as a **transparent B2F proxy**: it accepts connected-mode sessions from radio clients on AX.25, ProjectUltra, Mercury, or ARDOP and pipes raw Winlink B2F payload bytes directly to and from `cms.winlink.org:8772`. Transports can run standalone, concurrently on separate radios, or share a transceiver via `SharedRigInterlock`, and can be reconfigured or toggled live from the Web UI and REST API.

---

## Features

- **AX.25 v2.2 connected-mode state machine** — SABM/UA/I-frames/DISC with compliant C-bit Command/Response encoding, modulo-8 windowed sequencing, T1 retransmit / T2 delayed-ACK / T3 keepalive timers, and persistent KISS-over-TCP reconnection to Direwolf (`KISS_ENABLED`)
- **ProjectUltra (`ultra_tnc`) network TNC client** — dual-socket TCP client (`cmd_port` + `data_port`), automatic `VERSION`/`MYCALL`/`BW`/`COMPRESSION`/`LISTEN ON` bootstrap, `TELEMETRY` JSON + upstream `STATS` fallback, honest `BUFFER 0` HF ARQ drain confirmation, and live Web UI controls (`ULTRA_ENABLED`)
- **Rhizomatica Mercury (`mercuryv2`) network TNC client & RF beaconer** — dual-socket TCP client (`cmd_port` + `data_port`) + Broadcast KISS (`0x03`) 14-byte `STATION LAYOUT=2` (`SVC=RMS`) and `CQFRAME` RF beaconing, `CWID ON` plain-ASCII Station ID, `1.9.24` and `1.9.28+` `VERSION` compatibility, and online Winlink `ServiceCode=MERCURY` directory reporting (`MERCURY_ENABLED`)
- **ARDOP (`ardopcf`) network TNC client & `SENDID` beaconer** — dual-socket TCP client with binary `uint16` big-endian TX chunking and `[len][tag][payload]` RX deframing (`ARQ`/`IDF`/`FEC`/`ERR`), `TARGET` + `CONNECTED` pairing, active `STATE` liveness polling, periodic `SENDID` RF beacons, and online Winlink `ARDOP` directory reporting (`ARDOP_ENABLED`)
- **Multi-transport Winlink channel directory reporting** — reports active AX.25 (`Mode=0..5`), Mercury (`Mode=50/53/54`, `ServiceCode=MERCURY`), and ARDOP (`Mode=40..45`) channels to `api.winlink.org/channel/add?format=json`, supports clean deregistration via `/channel/delete?format=json`, and scrubs `CMS_API_KEY` from all logs
- **Shared-rig TX coordination (`SharedRigInterlock`)** — optional `*_RIG_GROUP` arbitration preventing overlapping beacons or transmissions when multiple modems share a single transceiver
- **Transport-agnostic B2F proxy** — unified `RFSession` abstraction pumping raw bytes between any RF transport and Winlink CMS without B2F re-parsing
- **Station identification & FCC Part 97 § 97.221(b) cross-band guardrails** — FCC Part 97.119 plaintext AX.25 UI beacon on VHF/UHF, Mercury `CWID` + `STATION LAYOUT=2` on HF, ARDOP `IDFrame` / `SENDID` + `CWID` on HF, and strict US FCC Part 97 ACDS frequency/bandwidth/power validation across every amateur band (`160m`–`70cm`, `BAND_PLAN_REGION=US` default, `NONE` opt-out for non-US operators) enforced at startup, REST API reconfiguration, RF beacon transmit, and Winlink directory registration
- **Live web dashboard & observability** — dark-mode `aiohttp` dashboard with AX.25, ProjectUltra, Mercury, ARDOP, and Online Winlink Channels cards, live Control Panel modal, Server-Sent Events (SSE), Prometheus `/metrics`, and optional OpenTelemetry + Pyroscope instrumentation
- **Graceful shutdown** — `SIGINT`/`SIGTERM` drains and closes active AX.25, ProjectUltra, Mercury, and ARDOP sessions cleanly

---

## Requirements

- **Python 3.11+**
- **At least one supported RF TNC/modem reachable over TCP** (or multiple concurrently):
  - [Direwolf](https://github.com/wb2osz/direwolf) with `KISSPORT` enabled (`KISS_ENABLED=true`)
  - [ProjectUltra](https://github.com/d0wnl0ader/ProjectUltra) (`ultra_tnc`) with TCP command/data ports enabled (`ULTRA_ENABLED=true`, `--bind 0.0.0.0` for remote LAN access)
  - [Rhizomatica Mercury](https://github.com/Rhizomatica/mercury) (`mercuryv2` `1.9.24` or `1.9.28+`) with TCP control/data/broadcast ports enabled (`MERCURY_ENABLED=true`)
  - [ARDOP (`ardopcf`)](https://github.com/pflarue/ardop) with TCP command/data ports enabled (`ARDOP_ENABLED=true`)
- A **Winlink account** (registered as a Gateway Sysop at [winlink.org](https://winlink.org) if advertising channels publicly via `api.winlink.org`)
- A radio tuned to your operating frequency

---

## Quick Start

### 1. Clone and install

```bash
git clone https://github.com/rawpurplesmurf/rmsgateway-next.git
cd rmsgateway-next
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Configure

```bash
cp .env.example .env
$EDITOR .env
```

Core gateway variables:

| Variable | Example | Description |
| --- | --- | --- |
| `GATEWAY_CALLSIGN` | `N0CALL-10` | Default RF callsign (with SSID) |
| `CMS_PASSWORD` | `your-password` | Winlink account password |
| `CMS_API_KEY` | `your-api-key` | Winlink API key (required only when any `*_CHANNEL_REPORT_ENABLED=true`) |
| `GATEWAY_GRID_SQUARE` | `DN70aa` | 6-char Maidenhead grid square |
| `GATEWAY_FREQUENCY_HZ` | `144930000` | VHF/UHF operating frequency in Hz (for AX.25 channel reporting) |
| `BAND_PLAN_REGION` | `US` | Band-plan guardrail region (`US` enforces FCC 47 CFR § 97.221(b) ACDS limits across `160m`–`70cm`; set `NONE` outside the US) |

See [`.env.example`](.env.example) and [`docs/configuration.md`](docs/configuration.md) for the complete reference.

#### 2a. Direwolf AX.25 / KISS (VHF/UHF Packet)

```ini
KISS_ENABLED=true
DIREWOLF_HOST=127.0.0.1
DIREWOLF_PORT=8011
CHANNEL_REPORT_ENABLED=true
```

#### 2b. ProjectUltra (`ultra_tnc`)

Run alongside Direwolf, or standalone with `KISS_ENABLED=false`:

```ini
ULTRA_ENABLED=true
ULTRA_HOST=radio-host.local      # host running ultra_tnc with --bind 0.0.0.0
ULTRA_PORT=8950                  # data port defaults to ULTRA_PORT + 1 (8951)
ULTRA_CALLSIGN=N0CALL-10
ULTRA_BANDWIDTH_HZ=2300          # 500, 2300, or 2750
ULTRA_COMPRESSION=false          # recommended for Winlink B2F
ULTRA_LISTEN=true
```

See **[`docs/projectultra_guide.md`](docs/projectultra_guide.md)** for full radio conditioning, single-client handoff, and REST API details.

#### 2c. Rhizomatica Mercury (`mercuryv2`)

> **Note:** Winlink reports **center frequency** (`USB dial + 1500 Hz`), while Mercury `STATION LAYOUT=2` RF beacons encode **USB dial frequency** (`MERCURY_FREQUENCY_HZ - 1500`, automatically derived).

```ini
MERCURY_ENABLED=true
MERCURY_HOST=radio-host.local    # host running mercury (1.9.24 or 1.9.28+)
MERCURY_PORT=8750                # data=8751, broadcast KISS=8752 (all configurable)
MERCURY_CALLSIGN=N0CALL-10
MERCURY_BANDWIDTH_HZ=2300        # 500, 2300, or 2750
MERCURY_CWID=true                # plain-ASCII Station ID on Mercury 1.9.28+
MERCURY_LISTEN=true
MERCURY_FREQUENCY_HZ=7103500     # Winlink center freq (7.1020 MHz USB dial + 1.5 kHz; FCC § 97.221(b) ACDS)
MERCURY_POWER_WATTS=25
MERCURY_SERVICE_CODE=MERCURY
MERCURY_CHANNEL_REPORT_ENABLED=true
MERCURY_BEACON_ENABLED=true
MERCURY_BEACON_MODE=station      # station (14-byte LAYOUT=2 via KISS :8752), cqframe, or off
MERCURY_BEACON_INTERVAL_SECS=900
MERCURY_RIG_GROUP=hf-rig         # optional SharedRigInterlock group name
```

#### 2d. ARDOP (`ardopcf`)

```ini
ARDOP_ENABLED=true
ARDOP_HOST=radio-host.local      # host running ardopcf
ARDOP_PORT=8515                  # data port defaults to ARDOP_PORT + 1 (8516)
ARDOP_CALLSIGN=N0CALL-10
ARDOP_GRID_SQUARE=DN70aa
ARDOP_ARQ_BW=2000MAX             # 200MAX, 500MAX, 1000MAX, 2000MAX, or *FORCED
ARDOP_CWID=TRUE                  # TRUE, ONOFF, or FALSE
ARDOP_BUSYDET=5
ARDOP_LISTEN=true
ARDOP_FREQUENCY_HZ=7103500       # Winlink center freq (7.1020 MHz USB dial + 1.5 kHz; FCC § 97.221(b) ACDS)
ARDOP_POWER_WATTS=25
ARDOP_SERVICE_CODE=PUBLIC
ARDOP_CHANNEL_REPORT_ENABLED=true
ARDOP_BEACON_ENABLED=true        # periodic SENDID frames on RF
ARDOP_BEACON_INTERVAL_SECS=900
ARDOP_RIG_GROUP=hf-rig           # optional SharedRigInterlock group name
```

See **[`docs/mercury_and_ardop_guide.md`](docs/mercury_and_ardop_guide.md)** for full Mercury & ARDOP protocol notes, Winlink `ModeMappings`, RF beacon modes, and live API examples.

### 3. Run

```bash
python -m rmsgateway.main
# or, after pip install -e .
rmsgateway
```

Open the web dashboard at `http://localhost:8080`.

---

## Web Dashboard & HTTP API

| Endpoint | Method | Description |
| --- | --- | --- |
| `/` | `GET` | Live dark-mode gateway dashboard & transport Control Panel |
| `/healthz` | `GET` | Liveness/health probe (`{"status": "ok"}`) |
| `/metrics` | `GET` | Prometheus metrics (AX.25, ProjectUltra, Mercury, ARDOP, channel reports) |
| `/sessions` | `GET` | Active and recent Winlink B2F sessions across all transports |
| `/frames` | `GET` | Recent AX.25/KISS frames (`?limit=N`) |
| `/gateway-events` | `GET` | Gateway lifecycle, modem, beacon, and channel-report event stream |
| `/api/ultra/{status,config,action}` | `GET`/`POST` | Inspect, reconfigure, or control ProjectUltra at runtime |
| `/api/mercury/{status,config,action}` | `GET`/`POST` | Inspect, reconfigure, or trigger `beacon_now` / `cwid` / `disconnect` / `abort` on Mercury |
| `/api/ardop/{status,config,action}` | `GET`/`POST` | Inspect, reconfigure, or trigger `send_id` / `disconnect` / `abort` on ARDOP |
| `/api/channels` | `GET` | Status of all configured Winlink online channel listings |
| `/api/channel/report` | `POST` | Trigger an immediate Winlink `/channel/add` report |
| `/api/channel/delete` | `POST` | Deregister a channel via Winlink `/channel/delete` |

---

## Project Structure

```text
rmsgateway-next/
├── src/rmsgateway/
│   ├── __init__.py         # Package version
│   ├── band_plan.py        # Cross-band US FCC Part 97 § 97.221(b) ACDS frequency/bandwidth/power validator
│   ├── config.py           # Typed config loaded from .env (Gateway, Direwolf, Ultra, Mercury, ARDOP, CMS, Web)
│   ├── main.py             # Entry point — multi-transport dispatcher & graceful shutdown
│   ├── transport.py        # Transport-agnostic RFSession protocol (AX.25, Ultra, Mercury, ARDOP)
│   ├── interlock.py        # SharedRigInterlock for multi-modem single-rig TX arbitration
│   ├── station_id.py       # FCC Part 97.119 AX.25 UI station identification
│   ├── event_log.py        # Structured gateway event ring buffer + SSE fan-out
│   ├── frame_log.py        # AX.25/KISS frame capture ring buffer
│   ├── telemetry.py        # Prometheus metrics, OpenTelemetry traces/logs & Pyroscope profiling
│   ├── kiss/
│   │   ├── __init__.py     # KISS frame encode/decode
│   │   └── client.py       # Async TCP client → Direwolf with reconnect
│   ├── ax25/
│   │   └── session.py      # AX.25 v2.2 connected-mode state machine (T1/T2/T3)
│   ├── ultra/
│   │   ├── __init__.py     # ProjectUltra line parsers, validators & telemetry state
│   │   ├── client.py       # Dual-socket TCP client → ultra_tnc (cmd + data)
│   │   └── session.py      # ProjectUltra RFSession (honest BUFFER 0 drain & teardown)
│   ├── mercury/
│   │   ├── __init__.py     # Mercury protocol parsers, STATION LAYOUT=2 (14-byte) KISS codec & telemetry
│   │   ├── client.py       # Dual-socket + Broadcast KISS client → mercuryv2 + RF beaconing
│   │   └── session.py      # Mercury RFSession (ARQ drain & graceful disconnect)
│   ├── ardop/
│   │   ├── __init__.py     # ARDOP command parsers, uint16/tag binary data deframer & validators
│   │   ├── client.py       # Dual-socket TCP client → ardopcf + STATE polling + SENDID beaconing
│   │   └── session.py      # ARDOP RFSession (ARQ drain & graceful disconnect)
│   ├── proxy/
│   │   └── session.py      # Transparent byte pump: RFSession ↔ Winlink CMS TCP
│   ├── cms/
│   │   └── channel.py      # Multi-transport Winlink ModeMappings channel reporter & deregistration
│   └── web/
│       └── app.py          # aiohttp dashboard, SSE endpoints, REST APIs & Prometheus /metrics
├── tests/                  # Unit & loopback E2E suites (AX.25, KISS, Ultra, Mercury, ARDOP, CMS, interlock, Web)
├── docs/
│   ├── architecture.md               # Multi-transport architecture, RFSession abstraction & data flow
│   ├── ax25_state_machine.md         # AX.25 v2.2 session lifecycle and timer design
│   ├── projectultra_guide.md         # ProjectUltra (ultra_tnc) setup & operator guide
│   ├── mercury_and_ardop_guide.md    # Rhizomatica Mercury & ARDOP (ardopcf) setup, beaconing & API guide
│   ├── configuration.md              # Full environment variable reference
│   └── operations.md                 # Running, monitoring, metrics, and troubleshooting
├── .env.example            # Configuration template covering all 4 transports
├── Dockerfile              # Multi-stage Python 3.12-slim container image
├── Makefile                # Dev tasks (test, lint, fmt, typecheck, check)
├── pyproject.toml
├── requirements.txt
└── requirements-dev.txt
```

---

## Development

```bash
pip install -r requirements-dev.txt

ruff check src/ tests/
mypy src/
bandit -r src/
PYTHONPATH=src pytest --cov=rmsgateway --cov-fail-under=80 -q
```

Convenience targets are also provided in [`Makefile`](Makefile) (`make lint`, `make fmt`, `make typecheck`, `make test`, `make check`).

---

## Documentation

- **[`docs/mercury_and_ardop_guide.md`](docs/mercury_and_ardop_guide.md)** — Rhizomatica Mercury (`1.9.24`/`1.9.28+`) & ARDOP (`ardopcf`) setup, `STATION LAYOUT=2` & `SENDID` RF beaconing, Winlink `ModeMappings`, shared-rig interlock, and REST API
- **[`docs/projectultra_guide.md`](docs/projectultra_guide.md)** — ProjectUltra (`ultra_tnc`) setup, standalone & multi-transport `.env` recipes, single-client handoff, REST API, and troubleshooting
- **[`docs/configuration.md`](docs/configuration.md)** — Full environment variable reference for all transports
- **[`docs/architecture.md`](docs/architecture.md)** — System diagram, multi-transport `RFSession` design, and concurrency model
- **[`docs/operations.md`](docs/operations.md)** — Running, monitoring, Prometheus/OTel metrics, and troubleshooting
- **[`docs/ax25_state_machine.md`](docs/ax25_state_machine.md)** — AX.25 v2.2 session lifecycle and timer design

---

## Future: Hybrid Node (Store-and-Forward)

The current transparent-proxy architecture requires an active internet connection to the Winlink CMS network. A future "Hybrid Node" milestone will add:

- Local SQLite message store
- B2F session termination at the gateway
- LZHUF compression
- Store-and-forward queuing when CMS is unreachable

---

## License

MIT
