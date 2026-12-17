# ProjectUltra (`ultra_tnc`) Integration Guide

`rmsgateway-next` natively supports **[ProjectUltra](https://github.com/d0wnl0ader/ProjectUltra)** (`ultra_tnc`) as a network-connected HF/VHF adaptive ARQ modem for Winlink RMS gateway operation.

You can run `rmsgateway-next` in either of two modes:

- **ProjectUltra-Only Gateway**: Disable Direwolf KISS (`KISS_ENABLED=false`) and bridge Winlink clients over ProjectUltra HF/VHF alone — no Direwolf installation or `CMS_API_KEY` required.
- **Dual-Transport Gateway**: Run Direwolf VHF AX.25 (`KISS_ENABLED=true`) and ProjectUltra (`ULTRA_ENABLED=true`) side-by-side inside the same `rmsgateway-next` process, sharing the same Web Dashboard, session log, and Prometheus/OpenTelemetry metrics.

---

## 1. Architecture & Data Flow

```text
                                     ┌──────────────────────┐
RF Winlink Client ──RF (OFDM/DPSK)──►│  ProjectUltra        │
(Pat / Winlink Express + ultra_tnc)  │  ultra_tnc           │
                                     │  cmd  :8300 (or 8950)│
                                     │  data :8301 (or 8951)│
                                     └──────────┬───────────┘
                                                │ Dual TCP sockets (LAN / localhost)
                                                ▼
                                     ┌──────────────────────┐
                                     │  rmsgateway-next     │
                                     │  UltraClient         │
                                     │   └─ UltraSession    │
                                     │       └─ ProxySession│
                                     └──────────┬───────────┘
                                                │ TCP :8772 (Winlink CMS Telnet/B2F)
                                                ▼
                                     ┌──────────────────────┐
                                     │  cms.winlink.org     │
                                     └──────────────────────┘
```

When a remote station connects over RF to your gateway callsign:

1. `ultra_tnc` negotiates the ARQ link and emits `CONNECTED <remote> <local> <bw>` on the command socket.
2. `UltraClient` creates an `UltraSession` implementing the shared `RFSession` protocol and hands it to `ProxySession`.
3. `ProxySession` connects to `cms.winlink.org:8772`, logs in transparently on the client's behalf (`<remote_base_callsign>` / `CMSTelnet`), coalesces the initial CMS B2F banner into a single burst, and pipes raw B2F text and binary LZHUF frames untouched in both directions.
4. When the session completes (`FQ\r` / CMS EOF), `UltraSession.drain()` waits for honest `BUFFER 0` confirmation from `ultra_tnc` (guaranteeing the final B2F bytes were acknowledged over RF ARQ) before waiting briefly for peer disconnect or issuing `DISCONNECT`.

---

## 2. Preparing ProjectUltra (`ultra_tnc`)

`rmsgateway-next` works with both **stock upstream ProjectUltra** (`STATS` telemetry) and **ProjectUltra-fork** (extended JSON `TELEMETRY`).

### Radio & Audio Conditioning Checklist

- **Mode**: `USB-D` / `PKTUSB` (or `DATA-U`) on HF/6m/2m SSB.
- **Filter Width**: `2.4–3.0 kHz` for `BW2300` / `BW2750` (`500 Hz` or wider for `BW500` on 30m).
- **Radio DSP**: Turn **OFF** Noise Blanker (`NB`), Noise Reduction (`NR`), Auto Notch (`ANF`), Speech Compressor (`COMP`), VOX, and RIT/XIT.
- **Audio Levels**: Keep transmitter **ALC at or near zero** (linear OFDM/DPSK waveform; avoid overdriving the sound card).
- **PTT**: CAT PTT via Hamlib `rigctld` is strongly recommended over VOX for fast HF ARQ turnaround.

### Network Binding (`--bind 0.0.0.0`)

By default, many `ultra_tnc` setups bind only to `127.0.0.1`.

- If `rmsgateway-next` runs on the **same machine** as `ultra_tnc`, `127.0.0.1` works out of the box.
- If `rmsgateway-next` runs on a **different LAN host, Docker container, or Kubernetes pod**, you **must** bind `ultra_tnc` to `0.0.0.0` (or the host's LAN IP) and allow inbound TCP on both the command port and data port (`port` and `port + 1`).

Example `ultra_tnc` configuration file (`/etc/ultra-tnc/ultra-tnc.conf` or `~/.config/ultra-tnc.conf`):

```ini
# Network TCP TNC interface (command port = port, data port = port + 1)
bind = 0.0.0.0
port = 8300

# Default callsign (rmsgateway-next overrides this via MYCALL on connect)
callsign = N0CALL-5

# Audio device (ALSA / PipeWire / PulseAudio device name)
audio_input = default
audio_output = default

# Hamlib rigctld CAT PTT
ptt_cat = true
rigctld_host = 127.0.0.1
rigctld_port = 4532
```

Or directly via CLI flags:

```bash
ultra_tnc --bind 0.0.0.0 --port 8300 --callsign N0CALL-5
```

Verify both sockets are listening on the radio host before starting `rmsgateway-next`:

```bash
ss -tnlp | grep -E ':8300|:8301'
# Expected:
# LISTEN 0 4 0.0.0.0:8300 0.0.0.0:* users:(("ultra_tnc",...))
# LISTEN 0 4 0.0.0.0:8301 0.0.0.0:* users:(("ultra_tnc",...))
```

> **Important — Single-Client TNC Limit**: `ultra_tnc` accepts **only one active TCP client** per port pair. If a second client connects to the command port, `ultra_tnc`'s `TNCServer::evictCmdClient()` immediately closes **both** sockets of the previous client. Never point two gateways, or both Grid Buster and `rmsgateway-next`, at the same `ultra_tnc` port at the same time.

---

## 3. Configuring `rmsgateway-next`

### Mode A: ProjectUltra-Only RMS Gateway (No Direwolf Needed)

Copy `.env.example` to `.env` and configure:

```ini
# Winlink identity
GATEWAY_CALLSIGN=N0CALL-5
CMS_CALLSIGN=N0CALL
CMS_PASSWORD=your-winlink-password

# Disable VHF Direwolf KISS and Winlink VHF directory heartbeat
KISS_ENABLED=false
CHANNEL_REPORT_ENABLED=false

# Enable ProjectUltra network modem
ULTRA_ENABLED=true
ULTRA_HOST=radio-host.localdomain    # or 127.0.0.1 / 192.168.x.y
ULTRA_PORT=8300                      # data port defaults to ULTRA_PORT + 1 (8301)
ULTRA_CALLSIGN=N0CALL-5              # defaults to GATEWAY_CALLSIGN if omitted
# Optional: answer up to 4 additional callsigns/SSIDs
# ULTRA_SECONDARY_CALLSIGNS=N0CALL-10,N0CALL-7
ULTRA_BANDWIDTH_HZ=2300              # 500, 2300, or 2750
ULTRA_COMPRESSION=false              # Keep false for Winlink B2F (already LZHUF-compressed)
ULTRA_LISTEN=true                    # Auto-send LISTEN ON after handshake
ULTRA_TELEMETRY_POLL_SECS=5.0

# Winlink CMS
CMS_HOST=cms.winlink.org
CMS_PORT=8772

# Web Dashboard
WEB_HOST=0.0.0.0
WEB_PORT=8080
```

When `CHANNEL_REPORT_ENABLED=false`, `CMS_API_KEY` is optional and can be left blank.

### Mode B: Dual-Transport Gateway (VHF AX.25 + HF ProjectUltra)

Run your existing Direwolf VHF packet gateway and ProjectUltra concurrently in one instance:

```ini
GATEWAY_CALLSIGN=K7NGS-5
CMS_CALLSIGN=K7NGS
CMS_PASSWORD=your-winlink-password
CMS_API_KEY=your-winlink-api-key

# VHF AX.25 via Direwolf
KISS_ENABLED=true
DIREWOLF_HOST=direwolf.localdomain
DIREWOLF_PORT=8011
CHANNEL_REPORT_ENABLED=true

# HF/VHF ProjectUltra via remote ultra_tnc
ULTRA_ENABLED=true
ULTRA_HOST=shack.localdomain
ULTRA_PORT=8950
ULTRA_CALLSIGN=K7NGS-5
ULTRA_BANDWIDTH_HZ=2300
ULTRA_COMPRESSION=false
ULTRA_LISTEN=true
```

In dual-transport mode:

- VHF AX.25 sessions and ProjectUltra sessions operate completely independently and show distinct **AX.25** vs **ProjectUltra** transport badges in the Web Dashboard and `/sessions` API.
- `StationID` (AX.25 UI beacon) stays strictly scoped to Direwolf/KISS and is **never** triggered by ProjectUltra sessions.

### Mode C: Docker & Kubernetes (`k8s/deployment.yaml`)

When deploying in Docker:

```bash
docker run -d \
  --name rmsgateway \
  --env-file .env \
  --network host \
  --restart unless-stopped \
  rmsgateway-next
```

When deploying in Kubernetes (`k8s/deployment.yaml`):

1. Keep `replicas: 1` and `strategy: { type: Recreate }` so two pods never fight over `ultra_tnc`'s single TCP client slot (or Direwolf KISS).
2. Set `ULTRA_ENABLED`, `ULTRA_HOST`, `ULTRA_PORT`, `ULTRA_CALLSIGN`, and `ULTRA_BANDWIDTH_HZ` in `ConfigMap/rmsgateway-config`.
3. Ensure `NetworkPolicy/rmsgateway-next-network-policy` allows egress TCP to your `ultra_tnc` host CIDR on both `ULTRA_PORT` and `ULTRA_DATA_PORT` (the included manifest allows `192.168.0.0/23` on `8011`, `8300–8301`, and `8910–8961`).

---

## 4. Grid Buster Coexistence (Yield / Reclaim Handoff)

If your `ultra_tnc` instance is managed by **Grid Buster** (for example `ultra-tnc-ft991` on `shack.localdomain:8950/8951` for radio port `2237`), Grid Buster normally holds the single TCP client connection open.

Grid Buster provides a persisted **External Client Yield** toggle so you can hand a radio's `ultra_tnc` port over to `rmsgateway-next` without stopping PM2 or causing TCP eviction loops:

### Handing the TNC Over to `rmsgateway-next`

1. **In Grid Buster UI**: Open the radio's **ProjectUltra** panel and click **Yield to RMS Gateway** (or via API):
   ```bash
   curl -X POST https://grid-buster.microk8s.internal/api/ultra/2237/external-yield \
     -H 'Content-Type: application/json' \
     -d '{"yielded": true, "owner": "RMS Gateway"}'
   ```
   Grid Buster disconnects its TCP sockets cleanly (refusing with `409 Conflict` if PTT is actively keyed) while leaving `ultra-tnc-<rig>` running and displaying a live yielded banner.
2. **Optional socket check on the radio host**:
   ```bash
   ss -tnap | grep -E ':8950|:8951'
   # Confirm LISTEN on 0.0.0.0:8950 & 8951 with 0 ESTAB clients
   ```
3. **Enable ProjectUltra in `rmsgateway-next`**: Either via `ULTRA_ENABLED=true` in `.env` / `ConfigMap` or live in the `rmsgateway-next` dashboard **Control Panel** -> **ProjectUltra Network Modem**.

### Returning the TNC to Grid Buster

1. In `rmsgateway-next` **Control Panel**, uncheck **Enable ProjectUltra network TNC transport** and click **Save Changes** (or `POST /api/ultra/config` with `{"enabled": false}`).
2. In Grid Buster's **ProjectUltra** panel, click **Reclaim TNC** (or `POST /api/ultra/2237/external-yield` with `{"yielded": false}`).

---

## 5. Web Dashboard & REST API Controls

The dashboard (`http://<host>:8080` or `https://rms.microk8s.internal`) includes a live **⚡ ProjectUltra Network Modem** status card showing:

- Connection badge (`CONNECTED`, `DISCONNECTED`, `DISABLED`), `host:port/data_port`, and live `ultra_tnc` version.
- Status pills: RF `STATE`, `LISTEN: ON/OFF`, `PTT: RX/TX`, `CHANNEL: CLEAR/BUSY`, and `MYCALL · BW`.
- Live telemetry tiles: Remote Peer, Waveform / Modulation / Code Rate, Link SNR (dB), PHY Bitrate (bps), TX Backlog (bytes), and total Ultra sessions.
- Quick action buttons: **Listen ON/OFF**, **Reconnect**, **Disconnect**, and **Abort**.
- **⚙️ Control Panel** modal: Live-edit `enabled`, `host`, `port`, optional `data_port`, `callsign`, `secondary_callsigns`, `bandwidth_hz`, `listen_enabled`, and `compression` without restarting the gateway.

### REST Endpoints

#### `GET /api/ultra/status`

Returns live connection state, active configuration, telemetry, and byte/session counters:

```bash
curl -s http://localhost:8080/api/ultra/status | python3 -m json.tool
```

```json
{
  "enabled": true,
  "connected": true,
  "cmd_connected": true,
  "data_connected": true,
  "host": "shack.localdomain",
  "port": 8950,
  "data_port": 8951,
  "explicit_data_port": null,
  "callsign": "K7NGS-5",
  "secondary_callsigns": [],
  "bandwidth_hz": 2300,
  "compression": false,
  "listen_enabled": true,
  "tnc_version": "0.6.4.5",
  "supports_telemetry": true,
  "last_error": null,
  "active_remote": null,
  "telemetry": {
    "state": "DISCONNECTED",
    "mode_label": "RX",
    "ptt": false,
    "busy": false,
    "listen": true,
    "local_call": "K7NGS-5",
    "remote_call": "",
    "bw_hz": 2300,
    "tx_backlog_bytes": 0,
    "waveform": "OFDM-CHIRP",
    "modulation": "DQPSK",
    "code_rate": "R1/4",
    "snr_valid": false,
    "snr_db": null,
    "phy_bps": 0,
    "rx_audio_stalled": false,
    "build_version": "0.6.4.5"
  },
  "counters": {
    "sessions_total": 0,
    "bytes_rx_total": 0,
    "bytes_tx_total": 0
  }
}
```

#### `POST /api/ultra/config`

Validate and apply runtime ProjectUltra configuration changes. Endpoint changes (`enabled`, `host`, `port`, `data_port`) cycle the TCP connection cleanly; in-place TNC settings (`callsign`, `secondary_callsigns`, `bandwidth_hz`, `compression`, `listen_enabled`) apply live when idle. Set `"data_port": null` to automatically track `port + 1`.

```bash
curl -s -X POST http://localhost:8080/api/ultra/config \
  -H 'Content-Type: application/json' \
  -d '{
    "enabled": true,
    "host": "shack.localdomain",
    "port": 8950,
    "data_port": null,
    "callsign": "K7NGS-5",
    "secondary_callsigns": ["K7NGS-10"],
    "bandwidth_hz": 2300,
    "compression": false,
    "listen_enabled": true
  }'
```

Returns `200 OK` on success, `400 Bad Request` on invalid fields (e.g., invalid callsign, host, port, >4 secondaries, or bandwidth not in `500|2300|2750`), or `503 Service Unavailable` if no `UltraClient` is attached.

#### `POST /api/ultra/action`

Execute an operator action (`reconnect`, `listen_on`, `listen_off`, `disconnect`, or `abort`):

```bash
# Pause accepting incoming RF calls without dropping TCP
curl -s -X POST http://localhost:8080/api/ultra/action \
  -H 'Content-Type: application/json' \
  -d '{"action": "listen_off"}'

# Immediately abort an active TX / RF link
curl -s -X POST http://localhost:8080/api/ultra/action \
  -H 'Content-Type: application/json' \
  -d '{"action": "abort"}'
```

Returns `200 OK`, `400 Bad Request` (unknown action), `409 Conflict` (`listen_on`/`listen_off` rejected while an RF session is active), or `502 Bad Gateway` (TNC command failed or timed out).

---

## 6. Connecting a Remote Winlink Client Over RF

Because `ultra_tnc` speaks a VARA-compatible TCP command/data interface, remote Winlink operators can connect to your ProjectUltra RMS gateway using any Winlink client that supports a VARA HF TCP TNC (such as **Pat** or **Winlink Express**) pointed at their own local `ultra_tnc`:

1. Tune both transceivers to the same dial frequency in `USB-D` / `PKTUSB` (for example, an HF digital subband frequency such as `7.102 MHz`, `14.108 MHz`, or `10.145 MHz` with `BW500`).
2. On the client station, start `ultra_tnc` (default `127.0.0.1:8300` / `8301`).
3. Configure the Winlink client's VARA HF transport to connect to `127.0.0.1:8300` (data `8301`), matching bandwidth (`2300` Hz or `500` Hz), and dial your gateway's `ULTRA_CALLSIGN` (e.g., `K7NGS-5`).
4. When the over-the-air link establishes, `rmsgateway-next` logs:
   ```text
   [Ultra] Inbound session CONNECTED: K7NGS-5 <- W1AW (BW2300)
   [Proxy] Session start (projectultra): K7NGS-5 <- W1AW -> cms.winlink.org:8772
   ```
   and the session appears live in the **Active Sessions** table with a **`ProjectUltra BW2300`** badge.

> **Why `ULTRA_COMPRESSION=false`?** Winlink's B2F protocol already compresses every message with LZHUF before framing. Enabling modem-level zlib compression on top of LZHUF adds CPU/header overhead without reducing air time.

---

## 7. Wire Protocol & Operational Notes

For contributors and sysops inspecting logs or packet captures, `UltraClient` and `UltraSession` implement the following `ultra_tnc` invariants:

- **Strict Socket Order**: Command port (`ULTRA_PORT`) is connected **first**, followed by data port (`ULTRA_DATA_PORT`). `LISTEN ON` is never sent until both sockets are open and `VERSION`, `MYCALL`, `BW<hz>`, and `COMPRESSION` all succeed.
- **Line Framing**: Commands are sent terminated with bare carriage return (`\r`, no `\n`), serialized via an async lock while unsolicited lines (`PTT`, `BUSY`, `PENDING`, `CANCELPENDING`, `CONNECTED`, `DISCONNECTED`, `BUFFER`, `SN`, `BITRATE`, `IAMALIVE`, etc.) are routed asynchronously without corrupting in-flight command replies.
- **Fork vs. Upstream Auto-Detection**: On connect, `UltraClient` probes `TELEMETRY\r` (ProjectUltra-fork JSON). If the TNC returns `WRONG`, `UltraClient` switches permanently for that connection to upstream `STATS\r`.
- **Honest HF ARQ Drain (`BUFFER 0`)**: `ProxySession` coalesces CMS→RF writes up to `4096 B` (`UltraSession.coalesce_bytes`, matching `ultra_tnc`'s `kInteractiveMaxBytes`). On CMS EOF, `UltraSession.drain()` waits up to `90 s` for `BUFFER 0` (actively polling `BUFFER\r` after `1.2 s` if no unsolicited `BUFFER` arrives past `ultra_tnc`'s `1000 ms` non-zero rate limit), then waits up to `10 s` for peer disconnect before issuing `DISCONNECT` (falling back to `ABORT` if needed).
- **Liveness & Keepalive**: Both TCP sockets enable `TCP_NODELAY` and OS `SO_KEEPALIVE` (`15s` idle / `5s` interval / `3` probes), backed by a `95 s` command-port liveness watchdog aligned with `ultra_tnc`'s `60 s` `IAMALIVE` heartbeat.
- **FCC Part 97.119 Station Identification**: `ultra_tnc` embeds callsigns in its over-the-air `CONNECT`, `CONNECT_ACK`, and `DISCONNECT` frames (`CWID` is a no-op in `ultra_tnc`). `rmsgateway-next` keeps `StationID` AX.25 UI beacons strictly on the Direwolf KISS transport.

---

## 8. Observability (Metrics, Traces & Events)

- **Prometheus `/metrics` & OpenTelemetry OTLP**:
  - `rmsgateway_ultra_enabled`, `rmsgateway_ultra_connected`, `rmsgateway_ultra_listening`, `rmsgateway_ultra_ptt`
  - `rmsgateway_ultra_snr_db`, `rmsgateway_ultra_bitrate_bps`, `rmsgateway_ultra_tx_backlog_bytes`
  - `rmsgateway_ultra_sessions_total`, `rmsgateway_ultra_bytes_rx_total`, `rmsgateway_ultra_bytes_tx_total`
- **Distributed Tracing (`rmsgateway.b2f.session` span)**: Records `rf.transport="projectultra"`, `ultra.bandwidth_hz`, `ultra.snr_db`, `ultra.bitrate_bps`, and `ultra.waveform`.
- **Gateway Events (`/gateway-events`)**: Records `kind="ultra"` entries for TNC connect/disconnect, `LISTEN` toggles, inbound calls, RX audio stalls, and rapid client eviction warnings.

---

## 9. Troubleshooting

| Symptom | Likely Cause | Fix |
|---|---|---|
| **Rapid disconnect / "Possible ultra_tnc client eviction loop"** warning in UI & logs | Another TCP client (Grid Buster, Pat, or a second `rmsgateway-next` replica) is connecting to the same `ultra_tnc` command port and evicting this client. | Yield the port in Grid Buster (`POST /api/ultra/<port>/external-yield`), stop any competing client, and verify `replicas: 1` in Kubernetes. Check active peers on the radio host with `ss -tnap \| grep :8950`. |
| **`Connection refused` on `ULTRA_HOST:ULTRA_PORT`** | `ultra_tnc` is stopped, bound to `127.0.0.1` instead of `0.0.0.0`, or listening on a different port. | Confirm `ultra_tnc` is running with `--bind 0.0.0.0` (or `bind = 0.0.0.0`) and verify with `nc -zv <host> <port>` and `nc -zv <host> <data_port>`. |
| **Connect hangs / times out from Kubernetes pod** | `NetworkPolicy` is blocking the chosen port or host subnet. | Update the shack-LAN `egress` rule in `k8s/deployment.yaml` (`NetworkPolicy/rmsgateway-next-network-policy`) to permit your `ultra_tnc` host CIDR and both `ULTRA_PORT` + `ULTRA_DATA_PORT`. |
| **`HTTP 409 Conflict` on `POST /api/ultra/action` (`listen_on` / `listen_off`)** | An RF session is currently connected on ProjectUltra. | Wait for the session to finish or issue `disconnect` / `abort` before changing `LISTEN` state. |
| **`ProjectUltra RX audio stalled` warning in Gateway Events** | Sound card capture on the `ultra_tnc` host stopped delivering audio frames (e.g., USB audio glitch or PipeWire restart). | Check the `ultra_tnc` host logs and audio interface (`arecord -l` / `wpctl status`), and restart `ultra_tnc` if auto-recovery does not clear the stall. |
| **Remote station connects over RF, then immediately drops** | Winlink CMS (`cms.winlink.org:8772`) unreachable from `rmsgateway-next` or invalid gateway DNS/egress. | Verify `nc -zv cms.winlink.org 8772` from the `rmsgateway-next` host/pod and inspect gateway logs (`[Proxy]`). |
