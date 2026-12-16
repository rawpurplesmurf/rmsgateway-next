# System Architecture

## Overview

`rmsgateway-next` is a transparent Layer-2 proxy that connects Winlink radio clients (via AX.25/KISS over RF) to the Winlink Common Message Server (CMS) over the internet. The gateway does not parse or terminate the Winlink B2F application protocol — it pipes raw bytes in both directions.

## Data Flow

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                         rmsgateway-next                                     │
│                                                                             │
│  ┌──────────────┐   KISS/TCP   ┌──────────────┐   raw bytes   ┌──────────┐ │
│  │ KissClient   │◄────────────►│ AX25Session  │◄─────────────►│  Proxy   │ │
│  │ (TCP client) │              │ (state mach.)│               │ Session  │ │
│  └──────┬───────┘              └──────────────┘               └────┬─────┘ │
│         │ on_frame callback                                  TCP:8772       │
│         ├─────────────────────────────────┐                        ▼       │
│         │ raw AX.25 frames                ▼               ┌────────────────┐│
│  ┌──────┴──────┐                  ┌──────────────┐        │ cms.winlink.org││
│  │ StationID   │                  │  FrameLog    │        │ (CMS network)  ││
│  │ (FCC ID     │                  │  deque(200)  │        └────────────────┘│
│  │  beacon)    │                  │  (debug log) │                           │
│  └─────────────┘                  └──────┬───────┘                           │
│                                          │ /frames JSON                      │
│  ┌─────────────────┐   HTTP GET   ┌──────┴────────────────────────────────┐ │
│  │ ChannelReporter │─────────────►│  api.winlink.org:80 /channel/add      │ │
│  │ (30min heartbt) │              │  (Winlink station database)            │ │
│  └─────────────────┘              └───────────────────────────────────────┘ │
│                                                                             │  ┌─────────────────┐                                                        │
│  │   EventLog      │  → /gateway-events  (beacons + channel registrations)    │
│  │   deque(100)    │                                                        │
│  └─────────────────┘                                                        │
│                                                                             │
│  ┌─────────────────┐                                                        │
│  │   WebApp        │  → http://host:8080  (dashboard, /metrics, /frames,    │
│  │                 │                       /gateway-events, SSE)             │
│  └─────────────────┘                                                        │
└─────────────────────────────────────────────────────────────────────────────┘
         ▲
         │ KISS-over-TCP (port 8011)
         ▼
┌────────────────────┐         ┌──────────────────────────────────────┐
│  Direwolf TNC      │◄──RF────│  Radio Client (Winlink Express, etc) │
│  direwolf.local:   │         │  operating on 144.930 MHz / 1200 baud│
│  8011              │         └──────────────────────────────────────┘
└────────────────────┘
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

### `proxy/` — Transparent Winlink CMS Proxy

`ProxySession` opens a TCP connection to `cms.winlink.org:8772`, completes the Winlink CMS Telnet login transparently on the radio client's behalf (`Callsign :` → client base callsign, `Password :` → `CMSTelnet`), coalesces the initial CMS B2F banner (`*** <gw> Connected to CMS`, `[WL2K-...]`, `;PQ:`, `CMS>`) into a single RF transmission, and then runs two concurrent byte pumps:

- **RF→CMS**: reads I-frame payloads from the AX.25 session, writes byte-for-byte to the CMS TCP socket, passively tracks `;FW:` for telemetry, and pauses AX.25 T1 during active client multi-frame uploads following CMS `FS +`
- **CMS→RF**: reads from the CMS TCP socket, coalesces adjacent tiny TCP segments (up to `PACLEN`), filters standalone CMS keepalives (`;;;;;;`), resumes AX.25 T1, and queues bytes as `PACLEN`-segmented I-frames on the AX.25 session

An inactivity timeout (300 seconds) protects against hung sessions. When CMS closes TCP cleanly (e.g. immediately after sending `FQ\r`), the proxy drains outbound AX.25 frames and waits briefly for the radio client's `DISC` before tearing down the link.

### `cms/` — CMS Channel Registration

`ChannelReporter` POSTs a heartbeat to the Winlink channel database every 30 minutes using an HTTP GET request equivalent to LinBPQ's `WL2KREPORT` statement. This keeps the gateway visible on the Winlink RMS map.

The endpoint is `http://api.winlink.org/channel/add` with station parameters as query string values. The `Mode` field is the baud rate as a plain integer string (e.g. `1200`).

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
| `GET /gateway-events` | JSON array of up to 100 recent beacons and channel registrations |
| `GET /metrics` | Prometheus plain-text exposition format |

### `main.py` — Entry Point and Dispatcher

Startup sequence:
1. Load `Config.from_env()`
2. Start `KissClient.run()` as a task
3. Wait for KISS connection (`kiss.wait_connected()`)
4. Start `StationID.run()` — immediately transmits beacon
5. Start `ChannelReporter.run()` — immediately registers channel
6. Start `WebApp.run()`
7. Process received AX.25 frames — dispatch to existing `AX25Session` or create a new one on SABM
8. For each new session: spawn `ProxySession.run()` + `AX25Session.run()` in a `TaskGroup`
9. On session end: transmit FCC station ID; clean up session map

SIGINT and SIGTERM trigger graceful shutdown: all active sessions are disconnected cleanly before the event loop exits. If any top-level service task (`KissClient`, `_start_after_kiss`, or `WebApp`) exits with an unhandled exception, `Gateway.run()` logs all sub-exceptions and propagates the `ExceptionGroup` so `_async_main()` runs `gateway.stop()`, flushes telemetry, and exits non-zero rather than hanging on signal wait. Malformed AX.25 frames are logged with length and hex context in `_parse_frame()` and dropped without terminating active sessions.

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

- KISS RX/TX: two coroutines in a `TaskGroup`
- AX25 session management: one `run()` coroutine per session (drives TX queue)
- Proxy session: two coroutines per session in a `TaskGroup` (`rf→cms`, `cms→rf`)
- Timer callbacks: `asyncio.create_task()` for T1/T3
- Web server: `aiohttp` integrated into the same event loop

No threads, no locks, no shared mutable state between sessions.

## Deployment

See [`operations.md`](operations.md) for deployment and monitoring details.
