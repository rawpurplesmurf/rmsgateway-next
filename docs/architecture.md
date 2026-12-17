# System Architecture

## Overview

`rmsgateway-next` is a transparent Layer-2 proxy that connects Winlink radio clients (via **AX.25/KISS** over Direwolf, **ProjectUltra `ultra_tnc`**, **Rhizomatica Mercury `mercuryv2`**, and/or **ARDOP `ardopcf`** over TCP) to the Winlink Common Message Server (CMS) over the internet. All transports implement the shared `RFSession` protocol (`src/rmsgateway/transport.py`), allowing `ProxySession` to pipe raw Winlink B2F bytes bidirectionally without duplicating CMS logic.

## Data Flow

```text
┌─────────────────────────────────────────────────────────────────────────────┐
│                         rmsgateway-next                                     │
│                                                                             │
│  ┌──────────────┐   KISS/TCP   ┌──────────────┐                             │
│  │ KissClient   │◄────────────►│ AX25Session  │───┐  RFSession   ┌────────┐ │
│  │ (TCP :8011)  │              │ (state mach.)│   ├─────────────►│ Proxy  │ │
│  └──────┬───────┘              └──────────────┘   │  raw bytes   │ Session│ │
│         │ on_frame                                │              └───┬────┘ │
│         ├──────────────────────┐                  │                  │      │
│         ▼                      ▼                  │              TCP:8772   │
│  ┌─────────────┐       ┌──────────────┐           │                  ▼      │
│  │ StationID   │       │  FrameLog    │           │         ┌──────────────┐│
│  │ (VHF AX.25  │       │  deque(200)  │           │         │cms.winlink.  ││
│  │  UI beacon) │       └──────────────┘           │         │org (CMS)     ││
│  └─────────────┘                                  │         └──────────────┘│
│                                                   │                         │
│  ┌──────────────┐  cmd + data  ┌──────────────┐   │                         │
│  │ UltraClient  │◄────────────►│ UltraSession │───┘                         │
│  │ (:8300/8301  │   TCP pair   │ (BUFFER 0    │                             │
│  │  or 8950/51) │              │  ARQ drain)  │                             │
│  └──────────────┘              └──────────────┘                             │
│                                                                             │
│  ┌─────────────────┐   HTTP GET   ┌───────────────────────────────────────┐ │
│  │ ChannelReporter │─────────────►│  api.winlink.org:80 /channel/add      │ │
│  └─────────────────┘              └───────────────────────────────────────┘ │
│  ┌─────────────────┐              ┌───────────────────────────────────────┐ │
│  │ EventLog (100)  │─────────────►│  WebApp :8080 (/, /api/ultra/*, SSE,  │ │
│  └─────────────────┘              │  /sessions, /frames, /metrics, /hz)   │ │
│                                   └───────────────────────────────────────┘ │
└─────────▲──────────────────────────────────────────▲────────────────────────┘
          │ KISS-over-TCP (8011)                     │ ProjectUltra TCP (cmd + data)
          ▼                                          ▼
┌────────────────────┐                     ┌───────────────────────┐
│  Direwolf TNC      │◄──VHF AX.25──       │ ProjectUltra ultra_tnc│◄──HF/VHF ARQ──
│  direwolf.local    │   Radio Client      │ shack.localdomain     │   Radio Client
└────────────────────┘                     └───────────────────────┘
```

## Component Responsibilities

### `kiss/` — KISS Protocol Layer

| Module | Role |
|---|---|
| `__init__.py` | Pure encode/decode functions: FEND/FESC byte stuffing, port/command nibble packing |
| `client.py` | `KissClient` — async TCP client to Direwolf; persistent connection with exponential back-off reconnection; concurrent RX/TX pumps coordinated via `asyncio.wait(..., FIRST_COMPLETED)` so Direwolf restarts (EOF) immediately cancel the idle TX pump and reconnect |

The KISS client calls an `on_frame` callback (or populates a queue) for each received AX.25 frame. It exposes an async `send(ax25_bytes)` method for transmitting frames.

### `ax25/` — AX.25 State Machine

`session.py` implements a modulo-8 AX.25 connected-mode session:

- Accepts incoming SABM → responds with UA
- Receives I-frames in order → delivers payloads to a queue
- Sends I-frames with windowed sequencing (`K = 3`, `PACLEN = 128` bytes) and air-time-compensated T1 timers tuned for 1200-baud half-duplex VHF packet, plus incoming `REJ` fast retransmission
- T1 timer: retransmit unacknowledged frames; send DM and close after N2=10 failures
- T3 timer: send RR poll to detect silent remote disconnects
- Handles DISC → responds with UA and closes
- Handles re-SABM while connected → re-confirms with UA

### `ultra/` — ProjectUltra (`ultra_tnc`) Network TNC Layer

| Module | Role |
|---|---|
| `__init__.py` | Callsign/host validators, `ultra_tnc` command-line parsers (`VERSION`, `CONNECTED`, `BUFFER`, `SN`, `BITRATE`, `TELEMETRY`, `STATS`), and `UltraTelemetry` state |
| `client.py` | `UltraClient` — persistent dual-socket TCP client connecting `cmd_port` **first** then `data_port` (matching `TNCServer::evictCmdClient()` semantics), deferring `LISTEN ON` until both sockets and `VERSION`/`MYCALL`/`BW<hz>`/`COMPRESSION` succeed, probing `TELEMETRY` JSON with automatic fallback to `STATS`, enforcing OS TCP keepalive + 95 s liveness timeout, and detecting rapid single-client eviction loops |
| `session.py` | `UltraSession` — `RFSession` adapter using `4096`-byte B2F burst coalescing, honest `BUFFER 0` ARQ drain confirmation (with `1.2 s` fallback `BUFFER\r` poll), and graceful `DISCONNECT` / `ABORT` teardown |

### `proxy/` — Transparent Winlink CMS Proxy

`ProxySession` accepts any `RFSession` (`AX25Session` or `UltraSession`), opens a TCP connection to `cms.winlink.org:8772`, completes the Winlink CMS Telnet login transparently on the radio client's behalf (`Callsign :` → client base callsign, `Password :` → `CMSTelnet`), coalesces the initial CMS B2F banner (`*** <gw> Connected to CMS`, `[WL2K-...]`, `;PQ:`, `CMS>`) into a single RF transmission, and runs two concurrent byte pumps:

- **RF→CMS**: reads payloads from the RF session, writes byte-for-byte to the CMS TCP socket, passively tracks `;FW:` for telemetry, and pauses AX.25 T1 during active client multi-frame uploads following CMS `FS +`
- **CMS→RF**: reads from the CMS TCP socket, coalesces adjacent tiny TCP segments (up to `session.coalesce_bytes`: `128 B` on AX.25, `4096 B` on ProjectUltra), filters standalone CMS keepalives (`;;;;;;`), resumes AX.25 T1, and writes payload bytes to the RF session

An inactivity timeout (300 seconds) protects against hung sessions. When CMS closes TCP cleanly (e.g. immediately after sending `FQ\r`), the proxy drains outbound RF buffers (`15 s` AX.25 / `90 s` ProjectUltra) and waits briefly for peer disconnect (`3 s` AX.25 / `10 s` ProjectUltra) before tearing down the link.

### `mercury/` — Rhizomatica Mercury (`mercuryv2`) Network TNC & RF Beacon Layer

| Module | Role |
|---|---|
| `__init__.py` | Exact 14-byte `STATION LAYOUT=2` (`SVC=RMS`) base-40 callsign + dial Hz + grid encoder/decoder, KISS `0x03` framing, Mercury BITRATE mode table, control-port line parsers, and `MercuryTelemetry` |
| `client.py` | `MercuryClient` — dual-socket TCP client (`cmd` + `data`) + Broadcast KISS RF beaconer supporting `station`, `cqframe`, `native`, and `off` modes, 1.9.24 & 1.9.28+ `VERSION` parsing, `CWID ON/OFF`, 95 s `IAMALIVE` watchdog, and `SharedRigInterlock` coordination |
| `session.py` | `MercurySession` — `RFSession` adapter with `4096`-byte coalescing, `120 s` slow-HF ARQ drain budget, `BUFFER 0` confirmation, and `DISCONNECT`/`ABORT` teardown |

### `ardop/` — ARDOP (`ardopcf`) Network TNC & `SENDID` Layer

| Module | Role |
|---|---|
| `__init__.py` | `uint16 BE` TX chunk framing (`<= 1024 B`), streaming `[uint16 BE len][3B tag][payload]` `ArdopDataDeframer` (`ARQ`/`IDF`/`FEC`/`ERR`), command reply matching + `FAULT` detection, and `ArdopTelemetry` |
| `client.py` | `ArdopClient` — dual-socket TCP client (`cmd` + `data`) bootstrapping `INITIALIZE`/`VERSION`/`PROTOCOLMODE ARQ`/`MYCALL`/`MYAUX`/`GRIDSQUARE`/`ARQBW`/`ARQTIMEOUT`/`CWID`/`BUSYDET`/`DRIVELEVEL`/`LISTEN`, pairing `TARGET` with 2-arg `CONNECTED`, active `STATE` liveness polling, and `SENDID` RF beaconing |
| `session.py` | `ArdopSession` — `RFSession` adapter with `2048`-byte coalescing, `90 s` drain budget with active `BUFFER` poll fallback, and `DISCONNECT`/`ABORT` teardown |

### `interlock.py` — Shared-Rig Interlock

`SharedRigInterlock` coordinates active session ownership and PTT across transports sharing a non-empty `rig_group` name (preventing idle RF beacons from transmitting while a sibling modem on the same transceiver is active).

### `cms/` — Multi-Transport CMS Channel Registration

`ChannelReporter` sends heartbeats every 30 minutes to `http://api.winlink.org/channel/add?format=json` using Winlink's official `ModeMappings` integer enum across all enabled transports: AX.25 Packet (`Mode=0..5`, `ServiceCode=PUBLIC`), Mercury (`Mode=50/53/54`, `ServiceCode=MERCURY`, `Baud=0`), and ARDOP (`Mode=40..45`, `ServiceCode=PUBLIC`, `Baud=0`). It also supports channel deregistration via `POST /channel/delete?format=json` and scrubs `CMS_API_KEY` from all logs.

### `station_id.py` — FCC Station Identification

Transmits a plaintext AX.25 UI frame every 9 minutes (under the 10-minute FCC Part 97.119 limit) and at the end of every proxy session. The UI frame destination is `ID`, PID is `0xF0` (no Layer 3), and the info field contains the callsign and a human-readable label.

### `web/` — Status Dashboard

An `aiohttp` web application providing:

| Route | Description |
|---|---|
| `GET /` | Live HTML dashboard (auto-refreshes via SSE; frame log polls every 2 s; gateway events poll every 5 s) |
| `GET /sessions` | JSON array of recent session stats |
| `GET /events` | Server-Sent Events stream (active session count) |
| `GET /frames` | JSON array of last N raw frames received from Direwolf (debug) |
| `GET /gateway-events` | JSON array of up to 100 recent beacons, channel registrations, and ProjectUltra events |
| `GET /api/ultra/status` | JSON live ProjectUltra TNC connection, telemetry, and counter snapshot |
| `POST /api/ultra/config` | Validate and apply runtime ProjectUltra endpoint, callsign, bandwidth, and enablement settings |
| `POST /api/ultra/action` | Trigger ProjectUltra control actions (`reconnect`, `listen_on`, `listen_off`, `disconnect`, `abort`) |
| `GET /metrics` | Prometheus plain-text exposition format |

### `main.py` — Entry Point and Dispatcher

Startup sequence:
1. Load `Config.from_env()` (`GatewayConfig`, `DirewolfConfig`, `UltraConfig`, `CmsConfig`, `WebConfig`)
2. If `KISS_ENABLED=true`: start `KissClient.run()` and wait for KISS connection before starting `StationID.run()` and `ChannelReporter.run()`
3. If `KISS_ENABLED=false` and `CHANNEL_REPORT_ENABLED=true`: start `ChannelReporter.run()` directly
4. Always start `UltraClient.run()` (connects immediately when `ULTRA_ENABLED=true`, or idles quietly on `_config_event` when `false` so runtime Web UI enablement wakes immediately without a pod restart)
5. Start `WebApp.run()`
6. Dispatch incoming AX.25 `SABM` frames to `AX25Session` and incoming ProjectUltra `CONNECTED` events to `UltraSession`, spawning `ProxySession.run()` + `<session>.run()` in a per-session `TaskGroup`
7. On AX.25 session end: transmit FCC station ID (suppressed on re-`SABM`); ProjectUltra sessions do not trigger the VHF AX.25 beacon

SIGINT and SIGTERM trigger graceful shutdown: all active AX.25 and ProjectUltra sessions are drained and disconnected cleanly before `UltraClient`, `KissClient`, `ChannelReporter`, and `StationID` stop. If any top-level service task (`KissClient`, `UltraClient`, `_start_after_kiss`, or `WebApp`) exits with an unhandled exception, `Gateway.run()` logs all sub-exceptions and propagates the `ExceptionGroup` so `_async_main()` runs `gateway.stop()`, flushes telemetry, and exits non-zero rather than hanging on signal wait. Malformed AX.25 frames are logged with length and hex context in `_parse_frame()` and dropped without terminating active sessions.

## Key Design Decisions

| Decision | Rationale |
|---|---|
| Single asyncio thread | No locks needed; all I/O is non-blocking; sessions are isolated coroutines |
| Transparent byte-pipe proxy | Gateway never needs to understand B2F protocol — keeps it simple and future-proof |
| AX.25 state machine in Python | LinBPQ handles the TNC side; gateway only needs connected-mode responder |
| `FrameLog` as pure data | Logging every frame has zero affect on routing — it records silently via the existing `on_frame` callback |
| Rolling deque(200) for FrameLog | Bounded memory footprint regardless of traffic volume; old entries evict automatically |
| Rolling deque(100) for EventLog | Beacons and channel-reg events are low-frequency; 100 entries covers many hours of operation |
| JS polling on `/frames` | Simpler than SSE for tabular data that changes on every poll; 2 s interval is responsive without hammering the server |
| JS polling on `/gateway-events` | 5 s interval is sufficient — beacons fire every 9 min and channel regs every 30 min |
| `EventLog.__bool__` always True | Python's default `__bool__` delegates to `__len__`; an empty log must not evaluate as falsy or the first beacon/channel-reg is silently lost |

## Threading and Concurrency Model

The entire gateway runs in a single OS thread using `asyncio`. All I/O is non-blocking:

- KISS RX/TX: two coroutines coordinated via `asyncio.wait(..., FIRST_COMPLETED)`
- ProjectUltra cmd/data/telemetry: concurrent RX pumps + telemetry/liveness watchdog coordinated via `asyncio.wait(..., FIRST_COMPLETED)` with serialized command lock
- RF session management: one `run()` coroutine per `AX25Session` or `UltraSession`
- Proxy session: two coroutines per session in a `TaskGroup` (`rf→cms`, `cms→rf`)
- Timer callbacks: `asyncio.create_task()` for AX.25 T1/T3
- Web server: `aiohttp` integrated into the same event loop

See [`projectultra_guide.md`](projectultra_guide.md) for the full ProjectUltra protocol and operator guide, and [`operations.md`](operations.md) for deployment and monitoring details.
