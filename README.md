# rmsgateway-next

A production-grade, Python `asyncio`-based **Winlink RMS gateway** that bridges radio clients over **AX.25/KISS** (Direwolf), **ProjectUltra (`ultra_tnc`)**, **Rhizomatica Mercury (`mercuryv2`)**, and **ARDOP (`ardopcf`)** over the network to the Winlink Common Message Server network.

```
VHF Radio Client ──RF/AX.25───► Direwolf TNC (KISS:8011) ──────────┐
HF/VHF Client    ──RF/Ultra───► ProjectUltra ultra_tnc (:8950/51) ─┤
HF Client        ──RF/Mercury─► Mercury mercuryv2 (:8750/51/52) ───┼──► rmsgateway-next ──TCP:8772──► Winlink CMS
HF Client        ──RF/ARDOP───► ARDOP ardopcf (:8535/8536) ────────┘
```

The gateway operates as a **transparent proxy**: it accepts connected-mode sessions from radio clients on AX.25, ProjectUltra, Mercury, or ARDOP and pipes raw B2F payload bytes directly to and from `cms.winlink.org:8772`. Transports can run concurrently in the same instance or be toggled independently at runtime.

---

## Features

- **AX.25 v2.2 compliant state machine** — SABM/UA/I-frames/DISC with correct C-bit Command/Response encoding, windowed sequencing (modulo-8), and mandatory T1 (retransmit) and T3 (keepalive) timers
- **KISS-over-TCP client** — persistent connection to Direwolf with exponential back-off reconnection (`KISS_ENABLED`)
- **ProjectUltra (`ultra_tnc`) network TNC client** — persistent dual-socket TCP client (`cmd_port` + `data_port`), automatic `VERSION`/`MYCALL`/`BW`/`COMPRESSION`/`LISTEN ON` bootstrap, `TELEMETRY` JSON + upstream `STATS` fallback, honest `BUFFER 0` HF ARQ drain confirmation, and runtime Web UI configuration & controls (`ULTRA_ENABLED`)
- **Rhizomatica Mercury (`mercuryv2`) network TNC client & RF beaconer** — dual-socket TCP client (`cmd_port` + `data_port`) + Broadcast KISS (`0x03`) 14-byte `STATION LAYOUT=2` (`SVC=RMS`) & `CQFRAME` RF beaconing, `CWID ON` plain-ASCII Station ID, 1.9.24 & 1.9.28+ `VERSION` compatibility, and online Winlink `ServiceCode=MERCURY` directory reporting (`MERCURY_ENABLED`)
- **ARDOP (`ardopcf`) network TNC client & `SENDID` beaconer** — dual-socket TCP client with binary uint16 big-endian TX chunking and `[len][tag][payload]` RX deframing (`ARQ`/`IDF`/`FEC`/`ERR`), `TARGET` + `CONNECTED` pairing, active `STATE` liveness polling, periodic `SENDID` RF beacons, and Winlink `ARDOP` directory reporting (`ARDOP_ENABLED`)
- **Multi-transport Winlink channel registration** — reports AX.25 (`Mode=0..5`), Mercury (`Mode=50/53/54`, `ServiceCode=MERCURY`), and ARDOP (`Mode=40..45`) to `api.winlink.org/channel/add?format=json` with `/channel/delete` support and API key redaction
- **Transparent B2F proxy** — transport-agnostic `RFSession` raw byte pump between RF clients and CMS; no B2F parsing required
- **FCC Part 97.119 station ID** — plaintext AX.25 UI beacon every 9 minutes on VHF, plus Mercury `CWID` / `STATION L2` and ARDOP `IDFrame` / `SENDID` on HF
- **Web status dashboard** — dark-mode live dashboard with ProjectUltra, Mercury, ARDOP, and Online Winlink Channels cards, Control Panel modal, Server-Sent Events, and Prometheus `/metrics`
- **Graceful shutdown** — SIGINT/SIGTERM drains and closes active AX.25, ProjectUltra, Mercury, and ARDOP sessions cleanly

---

## Requirements

- Python 3.11+
- At least one supported RF modem reachable over TCP (or both concurrently):
  - [Direwolf](https://github.com/wb2osz/direwolf) running with `KISSPORT` configured (`KISS_ENABLED=true`)
  - [ProjectUltra](https://github.com/d0wnl0ader/ProjectUltra) (`ultra_tnc`) running with TCP command/data ports enabled (`ULTRA_ENABLED=true`, `--bind 0.0.0.0` for remote LAN access)
- A Winlink account registered as a Gateway Sysop at [winlink.org](https://winlink.org)
- A radio tuned to your operating frequency

---

## Quick Start

### 1. Clone and install

```bash
git clone https://github.com/youruser/rmsgateway-next
cd rmsgateway-next
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Configure

```bash
cp .env.example .env
$EDITOR .env
```

Required variables:

| Variable | Example | Description |
|---|---|---|
| `GATEWAY_CALLSIGN` | `K7NGS-5` | RF callsign (with SSID) |
| `CMS_PASSWORD` | `hunter2` | Winlink account password |
| `CMS_API_KEY` | `0D0C7...` | Winlink channel registration API key (optional when `CHANNEL_REPORT_ENABLED=false`) |
| `GATEWAY_GRID_SQUARE` | `CN86rx` | 6-char Maidenhead grid locator |
| `GATEWAY_FREQUENCY_HZ` | `144930000` | Operating frequency in Hz (for VHF channel reporting) |

See `.env.example` and [`docs/configuration.md`](docs/configuration.md) for all Direwolf KISS and ProjectUltra options.

### 2b. Connecting to a ProjectUltra (`ultra_tnc`) Instance

To run with a ProjectUltra modem on your network (either **alongside Direwolf** or **ProjectUltra-only** with `KISS_ENABLED=false` and `CHANNEL_REPORT_ENABLED=false`):

```ini
ULTRA_ENABLED=true
ULTRA_HOST=shack.localdomain   # host running ultra_tnc with --bind 0.0.0.0
ULTRA_PORT=8950                # data port defaults to ULTRA_PORT + 1 (8951)
ULTRA_CALLSIGN=K7NGS-5
ULTRA_BANDWIDTH_HZ=2300        # 500, 2300, or 2750
ULTRA_COMPRESSION=false        # recommended for Winlink B2F
ULTRA_LISTEN=true
```

For full radio conditioning, single-client / Grid Buster yield handoff, REST API examples, and troubleshooting, see **[`docs/projectultra_guide.md`](docs/projectultra_guide.md)** and **[`docs/mercury_and_ardop_guide.md`](docs/mercury_and_ardop_guide.md)**.

### 3. Run

```bash
python -m rmsgateway.main
# or, after pip install -e .
rmsgateway
```

Dashboard: `http://localhost:8080`

### 4. Kubernetes Deployment (MicroK8s `hamradio` namespace)

`rmsgateway-next` is deployed in the MicroK8s `hamradio` namespace behind an HTTPS Ingress (`https://rms.microk8s.internal`):

```bash
# 1. Create the rmsgateway-secrets Secret (once)
kubectl -n hamradio create secret generic rmsgateway-secrets \
  --from-literal=CMS_PASSWORD='<your-winlink-password>' \
  --from-literal=CMS_API_KEY='<optional-winlink-api-key>'

# 2. Apply ConfigMap, Deployment (replicas: 1, Recreate), Service, Ingress, and NetworkPolicy
kubectl apply -f k8s/deployment.yaml
kubectl -n hamradio rollout status deployment/rmsgateway-next
```

### 5. Run Unified QA Suite

```bash
./run_qa.sh
```

### 6. RF End-to-End Debug Harness (`pat-testing/`)

To test AX.25 and Winlink B2F sessions over RF against `K7NGS-5` using a local **Pat** client and a **Mobilinkd Bluetooth KISS TNC** (`tncd` AGWPE-to-KISS bridge + dual-sided capture), see [`pat-testing/README.md`](pat-testing/README.md).

---

## Project Structure

```
rmsgateway-next/
├── src/rmsgateway/
│   ├── __init__.py         # Version
│   ├── config.py           # Typed config loaded from .env (Gateway, Direwolf, Ultra, CMS, Web)
│   ├── main.py             # Entry point — dual-transport dispatcher & graceful shutdown
│   ├── transport.py        # RFSession protocol shared by AX25Session & UltraSession
│   ├── station_id.py       # FCC Part 97.119 station identification (AX.25 UI beacon)
│   ├── kiss/
│   │   ├── __init__.py     # KISS frame encode/decode
│   │   └── client.py       # Async TCP client → Direwolf with reconnect
│   ├── ax25/
│   │   └── session.py      # AX.25 connected-mode state machine (T1/T3)
│   ├── ultra/
│   │   ├── __init__.py     # ProjectUltra line parsers, validators & telemetry state
│   │   ├── client.py       # Dual-socket TCP client → ultra_tnc (cmd + data)
│   │   └── session.py      # ProjectUltra RFSession (honest BUFFER 0 drain & teardown)
│   ├── proxy/
│   │   └── session.py      # Transparent byte pump: RFSession ↔ CMS TCP
│   ├── cms/
│   │   └── channel.py      # Channel registration heartbeat → api.winlink.org
│   └── web/
│       └── app.py          # aiohttp status dashboard
├── tests/
│   ├── test_kiss.py                      # KISS encode/decode unit tests
│   ├── test_ax25.py                      # AX.25 frame parsing unit tests
│   ├── test_ultra_protocol.py            # ProjectUltra parsers, validators & telemetry tests
│   ├── test_ultra_client.py              # Dual-socket UltraClient loopback tests
│   └── test_ultra_session_and_proxy.py   # End-to-end ProjectUltra B2F proxy & Gateway tests
├── docs/
│   ├── architecture.md                   # System architecture and data flow
│   ├── ax25_state_machine.md             # AX.25 session lifecycle and timer design
│   ├── projectultra_guide.md             # Complete ProjectUltra (ultra_tnc) setup & operator guide
│   ├── configuration.md                  # Full configuration reference
│   └── operations.md                     # Running, monitoring, and troubleshooting
├── pat-testing/
│   ├── README.md           # PAT + Mobilinkd RF debug harness runbook
│   ├── config.json.example # Sanitized Pat config (ax25+agwpe -> K7NGS-5)
│   ├── tncd.ini.example    # tncd AGWPE-to-KISS config (/dev/rfcomm0)
│   ├── setup.sh            # Clone & build upstream pat, wl2k-go, tncd
│   ├── run-tncd.sh         # Launch tncd with verbose AX.25/KISS logging
│   └── run-pat-session.sh  # Isolated Pat runner with synchronized capture
├── .dockerignore           # Build context exclusions (keeps certs/root_ca.crt, requirements.txt, src/)
├── .env.example            # Configuration template
├── Dockerfile              # Multi-stage digest-pinned Python 3.12-slim container build
├── Makefile
├── pyproject.toml
├── requirements.txt
└── requirements-dev.txt
```

---

## Development

```bash
pip install -r requirements-dev.txt

make test       # pytest
make lint       # ruff check + format check
make fmt        # auto-format
make typecheck  # mypy strict
make check      # all three
```

---

## Documentation

- [`docs/projectultra_guide.md`](docs/projectultra_guide.md) — Step-by-step ProjectUltra (`ultra_tnc`) setup, standalone & dual-transport `.env` recipes, Grid Buster yield handoff, REST API, and troubleshooting
- [`docs/configuration.md`](docs/configuration.md) — Full environment variable reference
- [`docs/architecture.md`](docs/architecture.md) — System diagram, dual-transport `RFSession` design, and concurrency model
- [`docs/operations.md`](docs/operations.md) — Running, Kubernetes deployment, Prometheus/OTel metrics, and troubleshooting
- [`docs/ax25_state_machine.md`](docs/ax25_state_machine.md) — AX.25 v2.2 session lifecycle and timer design

---

## Future: Hybrid Node (Store-and-Forward)

The current transparent-proxy architecture requires a live internet connection to the CMS. A future "Hybrid Node" milestone will add:

- Local SQLite message store
- B2F session termination at the gateway
- LZHUF compression via C extension
- Store-and-forward when the CMS is unreachable

---

## License

MIT
