# rmsgateway-next

A production-grade, Python `asyncio`-based **Winlink RMS packet gateway** that bridges radio clients over AX.25/KISS to the Winlink Common Message Server network.

```
Radio Client ──RF/AX.25──► Direwolf TNC (KISS:8011) ──TCP──► rmsgateway-next ──TCP:8772──► Winlink CMS
```

The gateway operates as a **transparent proxy**: it accepts AX.25 connected-mode sessions from radio clients and pipes the raw B2F payload bytes directly to and from `cms.winlink.org:8772`. The gateway has no B2F awareness — the client and CMS negotiate the protocol directly.

---

## Features

- **AX.25 v2.2 compliant state machine** — SABM/UA/I-frames/DISC with correct C-bit Command/Response encoding, windowed sequencing (modulo-8), and mandatory T1 (retransmit) and T3 (keepalive) timers
- **KISS-over-TCP client** — persistent connection to Direwolf with exponential back-off reconnection
- **Transparent B2F proxy** — raw byte pump between RF client and CMS; no B2F parsing required
- **FCC Part 97.119 station ID** — plaintext UI beacon every 9 minutes
- **Winlink channel registration** — heartbeat to `api.winlink.org` every 30 minutes
- **Web status dashboard** — dark-mode live dashboard with Server-Sent Events and Prometheus `/metrics`
- **Graceful shutdown** — SIGINT/SIGTERM closes active AX.25 sessions cleanly

---

## Requirements

- Python 3.11+
- [Direwolf](https://github.com/wb2osz/direwolf) running with `KISSPORT` configured
- A Winlink account registered as a Gateway Sysop at [winlink.org](https://winlink.org)
- A radio tuned to the gateway frequency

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
| `GATEWAY_CALLSIGN` | `K7NGS-5` | RF/AX.25 callsign (with SSID) |
| `CMS_PASSWORD` | `hunter2` | Winlink account password |
| `CMS_API_KEY` | `0D0C7...` | Winlink channel registration API key |
| `GATEWAY_GRID_SQUARE` | `CN86rx` | 6-char Maidenhead grid locator |
| `GATEWAY_FREQUENCY_HZ` | `144930000` | Operating frequency in Hz |

See `.env.example` for the full list of all optional parameters.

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
│   ├── config.py           # Typed config loaded from .env
│   ├── main.py             # Entry point — event loop, dispatcher, graceful shutdown
│   ├── station_id.py       # FCC Part 97.119 station identification
│   ├── kiss/
│   │   ├── __init__.py     # KISS frame encode/decode
│   │   └── client.py       # Async TCP client → Direwolf with reconnect
│   ├── ax25/
│   │   └── session.py      # AX.25 connected-mode state machine (T1/T3)
│   ├── proxy/
│   │   └── session.py      # Transparent byte pump: AX.25 ↔ CMS TCP
│   ├── cms/
│   │   └── channel.py      # Channel registration heartbeat → api.winlink.org
│   └── web/
│       └── app.py          # aiohttp status dashboard
├── tests/
│   ├── test_kiss.py        # KISS encode/decode unit tests
│   └── test_ax25.py        # AX.25 frame parsing unit tests
├── docs/
│   ├── architecture.md     # System architecture and data flow
│   ├── ax25_state_machine.md  # AX.25 session lifecycle and timer design
│   ├── configuration.md    # Full configuration reference
│   └── operations.md       # Running, monitoring, and troubleshooting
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

## Configuration Reference

See [`docs/configuration.md`](docs/configuration.md) for the full reference.

---

## Architecture

See [`docs/architecture.md`](docs/architecture.md) for a full system diagram and data flow description.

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
