# Operations Guide

## Running the Gateway

### Direct (development)

```bash
source .venv/bin/activate
python -m rmsgateway.main
```

### Installed entry point

```bash
pip install -e .
rmsgateway
```

### Docker

```bash
docker build -t rmsgateway-next .

docker run -d \
  --name rmsgateway \
  --env-file .env \
  --network host \
  -p 8080:8080 \
  --restart unless-stopped \
  rmsgateway-next
```

> **Note:** `--network host` is recommended so the container can resolve `direwolf.localdomain` using the host's DNS/mDNS and reach Direwolf directly. If Direwolf runs in a container on the same Docker network, use that network instead and set `DIREWOLF_HOST` to the container name.

### Kubernetes (MicroK8s `hamradio` namespace — Production)

`rmsgateway-next` runs as a single-replica Deployment (`strategy: { type: Recreate }`) in the `hamradio` namespace, connecting to `direwolf.localdomain:8011` and exposed at `https://rms.microk8s.internal`:

```bash
kubectl apply -f k8s/deployment.yaml
kubectl -n hamradio rollout restart deployment/rmsgateway-next
kubectl -n hamradio rollout status deployment/rmsgateway-next
```

> **Important:** Because Direwolf KISS port `8011` broadcasts received frames to all connected TCP clients, only **one** gateway instance (`replicas: 1`, `Recreate`) may connect at a time.

`k8s/deployment.yaml` also deploys `NetworkPolicy/rmsgateway-next-network-policy`, restricting:

- **Ingress (TCP `8080`)**: only the MicroK8s nginx ingress controller (`ingress` namespace, `name=nginx-ingress-microk8s`) and the cluster OpenTelemetry collector (`house` namespace, `app=otel-collector`).
- **Egress**: cluster DNS (`53/UDP+TCP`), Direwolf KISS on the shack LAN (`192.168.0.0/23`, `8011/TCP`), OTel (`4317/TCP`) & Pyroscope (`4040/TCP`), and public-internet Winlink CMS/API endpoints (`8772`, `80`, `443`, `8778/TCP`, excluding RFC1918 subnets).

### Container Build (`build_agent/build_containers.sh`)

Merges to `main` automatically trigger the cluster `container-builder` webhook job, which builds and pushes `nexus.microk8s.internal:7235/dk-docker/rmsgateway-next:latest`.

- **`Dockerfile` base image pinning**: Both stages pin `python:3.12-slim` to an immutable OCI index digest (`@sha256:...`). To refresh the digest after a Python security release, resolve the new `python:3.12-slim` OCI index digest from Nexus `docker-hub` (or `podman manifest inspect docker.io/library/python:3.12-slim`) and update both `FROM` lines together.
- **Build context hygiene (`.dockerignore`)**: `.dockerignore` excludes `.git/`, `.env`, `.venv/`, `tests/`, `docs/`, `pat-testing/`, `k8s/`, and scanner configs while retaining `certs/root_ca.crt`, `requirements.txt`, and `src/`.
- **Registry TLS policy**: `build_agent/build_containers.sh` does not hardcode `--tls-verify=false`; Podman enforces TLS verification by default and defers to host `/etc/containers/registries.conf.d/` for pre-authorized internal mirrors (`nexus.microk8s.internal:7235` on `container-builder`). Optional `REGISTRY_TLS_VERIFY=true|false` and `REGISTRY_CERT_DIR=/path` environment overrides are supported.

To test container builds locally without pushing:

```bash
./build_agent/build_containers.sh --test
```

---

## Startup Sequence

When the gateway starts, it:

1. Loads and validates all configuration from `.env`
2. Connects to Direwolf KISS at `DIREWOLF_HOST:DIREWOLF_PORT`
3. Immediately transmits a **FCC Part 97 station ID** UI beacon
4. Posts a **channel registration heartbeat** to `api.winlink.org`
5. Starts the **web dashboard** on `WEB_HOST:WEB_PORT`
6. Begins listening for incoming AX.25 SABM frames

If the KISS connection fails, the gateway retries with exponential back-off (1s → 2s → 4s → … → 30s max).

---

## Stopping the Gateway

Send SIGINT (`Ctrl+C`) or SIGTERM:

```bash
kill -TERM $(pgrep -f rmsgateway)
```

The gateway sends DISC to all active AX.25 sessions and waits for them to acknowledge before exiting.

---

## Web Dashboard

Access at `http://<host>:8080` (default).

| URL | Format | Description |
|---|---|---|
| `/` | HTML | Live dashboard with active/recent sessions, frame log, and gateway events |
| `/healthz` | JSON | Kubernetes liveness and readiness probe (`{"status": "ok", "version": ...}`) |
| `/sessions` | JSON | Last 50 sessions with byte counts and durations |
| `/events` | SSE | Server-Sent Events — active session count, updated every 5 s |
| `/frames` | JSON | Last N raw AX.25 frames received from Direwolf (default 50, max 200) |
| `/gateway-events` | JSON | Last N beacon transmissions and channel registrations (default 50, max 100) |
| `/metrics` | Prometheus | Plain-text metrics for scraping |

### Available Prometheus & OpenTelemetry Metrics

| Metric | Type | Description |
|---|---|---|
| `rmsgateway_up` | Gauge | `1` when the RMS Gateway Next service is online |
| `rmsgateway_uptime_seconds` | Gauge | Seconds since process start |
| `rmsgateway_kiss_connected` | Gauge | `1` when Direwolf KISS TCP link is connected |
| `rmsgateway_active_sessions` | Gauge | Currently active proxy sessions |
| `rmsgateway_total_sessions_total` | Counter | All sessions since start |
| `rmsgateway_bytes_rf_to_cms_total` | Counter | Total bytes forwarded RF → CMS |
| `rmsgateway_bytes_cms_to_rf_total` | Counter | Total bytes forwarded CMS → RF |
| `rmsgateway_frames_rx_total` | Counter | Total KISS AX.25 frames received from Direwolf |
| `rmsgateway_frames_tx_total` | Counter | Total KISS AX.25 frames transmitted to Direwolf |
| `rmsgateway_beacons_tx_total` | Counter | Total FCC station ID UI frames transmitted |
| `rmsgateway_channel_reports_total` | Counter | Total successful Winlink CMS channel registration heartbeats |
| `rmsgateway_channel_report_failures_total` | Counter | Total failed Winlink CMS channel registration attempts |

---

## Frame Log

The dashboard footer shows a **Frame Log** panel that automatically updates every 2 seconds. It displays the last 50 AX.25 frames received from Direwolf, decoded into:

| Column | Description |
|---|---|
| Time | Local `HH:MM:SS` at time of receipt |
| From | Source callsign (e.g. `W1AW-5`) |
| To | Destination callsign |
| Type | Frame type badge: `SABM`, `UA`, `DISC`, `DM`, `I`, `RR`, `RNR`, `REJ`, `UI` |
| Len | Raw frame length in bytes |
| Info (hex) | First 40 bytes of the info field as hex, or `—` for control frames |

The frame log keeps a rolling buffer of the last **200** frames in memory. It has no disk persistence and resets on container restart.

**Direct API access:**

```bash
# Last 50 frames (default)
curl http://shack.localdomain:8080/frames | python3 -m json.tool

# Last 200 frames
curl 'http://shack.localdomain:8080/frames?limit=200'
```

---

## Gateway Events Log

The dashboard shows a **Gateway Events** panel that polls `/gateway-events` every 5 seconds. It records:

| Event type | When |
|---|---|
| 📡 `beacon` | Each FCC station ID UI frame transmitted (startup, periodic every 9 min, session-end) |
| 🌐 `chan_reg` | Each Winlink channel registration attempt (success or failure) |

Each event carries a colour-coded status badge:

| Badge | Meaning |
|---|---|
| `ok` | Transmitted/registered successfully |
| `warning` | HTTP error from Winlink API (non-200 response) |
| `error` | Transmission failed or network error |

The event log holds the last **100** entries in a rolling in-memory buffer. It resets on container restart.

**Direct API access:**

```bash
# Last 50 events (default)
curl http://shack.localdomain:8080/gateway-events | python3 -m json.tool

# Last 100 events
curl 'http://shack.localdomain:8080/gateway-events?limit=100'
```

---

## Log Output

The gateway logs to stdout in a structured format:

```
2026-05-05T13:01:47 INFO     __main__ — rmsgateway-next starting | callsign=K7NGS-5 | direwolf=direwolf.localdomain:8011 | cms=cms.winlink.org:8772
2026-05-05T13:01:47 INFO     rmsgateway.kiss.client — KISS connection established to direwolf.localdomain:8011
2026-05-05T13:01:47 INFO     rmsgateway.station_id — [StationID] Transmitted ID for K7NGS-5
2026-05-05T13:01:47 INFO     rmsgateway.cms.channel — [Channel] Registered K7NGS-5 on 144930000 Hz → api.winlink.org
2026-05-05T13:01:48 INFO     __main__ — [Gateway] Incoming SABM from W1AW
2026-05-05T13:01:48 INFO     rmsgateway.ax25.session — [AX.25] Session CONNECTED: K7NGS-5 ← W1AW
2026-05-05T13:01:48 INFO     rmsgateway.proxy.session — [Proxy] Session start: W1AW → CMS cms.winlink.org:8772
2026-05-05T13:01:55 INFO     rmsgateway.proxy.session — [Proxy] Session end: W1AW | RF→CMS 1842 B | CMS→RF 3201 B | 6.9s
2026-05-05T13:01:55 INFO     rmsgateway.station_id — [StationID] Transmitted ID for K7NGS-5
```

### Log Levels

Set the `LOG_LEVEL` environment variable to change verbosity (default: `INFO`):

```ini
LOG_LEVEL=DEBUG   # Shows per-frame byte counts, timer events
LOG_LEVEL=INFO    # Session start/stop, registrations (default)
LOG_LEVEL=WARNING # Only problems
```

> `LOG_LEVEL` is not yet wired into config — add it to `main.py` `_setup_logging()` if needed.

---

## systemd Service

Create `/etc/systemd/system/rmsgateway.service`:

```ini
[Unit]
Description=Winlink RMS Packet Gateway
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=rmsgateway
WorkingDirectory=/opt/rmsgateway-next
EnvironmentFile=/opt/rmsgateway-next/.env
ExecStart=/opt/rmsgateway-next/.venv/bin/python -m rmsgateway.main
Restart=on-failure
RestartSec=10
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now rmsgateway
sudo journalctl -u rmsgateway -f
```

---

## Troubleshooting

### KISS connection fails or keeps reconnecting

- Verify Direwolf is running: `ping direwolf.localdomain`
- Verify the KISS port: `nc -zv direwolf.localdomain 8011`
- Check `KISSPORT` in `direwolf.conf` matches `DIREWOLF_PORT`
- Direwolf must be started before the gateway (or the gateway will retry automatically)

### Channel registration fails

- Check `CMS_API_KEY` is set correctly in `.env`
- Test connectivity: `curl -v http://api.winlink.org/channel/add?format=json`
- If `api.winlink.org:80` is blocked, try `www.winlink.org:8778` by setting `CMS_API_HOST` and `CMS_API_PORT`

### Radio clients connect but get disconnected immediately

- Check `CMS_HOST` and `CMS_PORT` (default: `cms.winlink.org:8772`)
- Test connectivity: `nc -zv cms.winlink.org 8772`
- Check that `CMS_CALLSIGN` and `CMS_PASSWORD` are your Winlink account credentials (not the RF callsign)

### Sessions drop mid-transfer

- Increase T1 timeout in `ax25/session.py` (`T1_SECS`) if the RF path is noisy
- Check for RF interference (monitor Direwolf logs for CRC errors)
- The inactivity timeout (`INACTIVITY_TIMEOUT = 300s` in `proxy/session.py`) will close sessions with no data flow

### FCC station ID not transmitting

- The KISS connection must be established first — ID is deferred until Direwolf is reachable
- Check the log for `[StationID] Transmitted ID for K7NGS-5`
- ID transmits every 9 minutes automatically and at the end of every session

---

## RF End-to-End Debugging with Pat + Mobilinkd (`pat-testing/`)

For side-by-side AX.25 v2.2 and Winlink B2F debugging over RF without relying on a phone client, use the isolated **Pat + `tncd` + Mobilinkd** harness in [`pat-testing/`](../pat-testing/README.md):

```bash
# 1. Clone official upstream la5nta/pat, la5nta/wl2k-go, and ben-kuhn/tncd and build locally
./pat-testing/setup.sh

# 2. Terminal 1: start the userspace AGWPE-to-KISS bridge on /dev/rfcomm0
./pat-testing/run-tncd.sh

# 3. Terminal 2: run an isolated RF connect to K7NGS-5 with synchronized gateway log + /frames capture
./pat-testing/run-pat-session.sh connect
```

Each run writes both client logs (`pat-stdout.log`, `pat-events.json`, `tncd-session.log`) and gateway snapshots (`gateway.log`, `gateway-frames.json`, `gateway-sessions.json`) into a git-ignored folder under `pat-testing/captures/<timestamp>/`.

---

## Direwolf & RF Audio Calibration (`direwolf.localdomain`)

Validated live settings for `direwolf-rmsgateway.service` (`K7NGS-5` on `144.930 MHz`, 1200-baud AFSK via SignaLink USB `card 4` / `plughw:4,0`):

```ini
ADEVICE  plughw:4,0
MYCALL   K7NGS
MODEM    1200
AGWPORT  0
KISSPORT 8011
PACLEN   128
DWAIT    50
TXDELAY  50
TXTAIL   15
```

- **ALSA Playback Level (`card 4`):** `amixer -c 4 sset PCM 100%` (`0.00 dB`, persisted via `sudo alsactl store`), matching APRS `card 1`. Levels below ~75% (`-15 dB`) fail to trigger SignaLink USB VOX PTT reliably.
- **`DWAIT 50` (500 ms) & `TXDELAY 50` (500 ms):** Gives half-duplex HT/Mobilinkd clients clean TX-to-RX turnaround after transmitting `RR`/`REJ` frames and enough preamble for SignaLink VOX key-up.
- **Automatic KISS Reconnect:** Restarting `direwolf-rmsgateway.service` triggers immediate EOF detection in `KissClient` and automatic reconnection within ~1 second without restarting the `rmsgateway-next` Kubernetes pod.
- **Client RX Calibration (`pat-testing/monitor-tnc3.py`):** Use `python3 ./pat-testing/monitor-tnc3.py` over `/dev/rfcomm0` (with HT Battery Save OFF) to verify TNC3 RX levels stay out of clipping (`raw < 245`, target `~66–69%` during live `K7NGS-5` beacons, `input_gain = 0` saved to EEPROM). With these settings, live Winlink CMS checks complete in ~12 seconds with 0 retries, and multi-kilobyte (18 KB) Winlink emails transfer cleanly end-to-end.
