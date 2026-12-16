# AX.25 Session State Machine

## Overview

`ax25/session.py` implements a subset of AX.25 version 2.2 connected mode sufficient for Winlink packet gateway operation. It uses **modulo-8** sequencing with `K = 3` (`MAXFRAME = 3`) and `PACLEN = 128` bytes tuned for half-duplex 1200-baud VHF operation.

## State Diagram

```
                    ┌─────────────┐
                    │ DISCONNECTED│◄──────────────────────────┐
                    └──────┬──────┘                           │
                           │ receive SABM                     │
                           │ send UA                          │
                           ▼                                  │
                    ┌─────────────┐  T1 expires N2 times      │
                    │  CONNECTED  │──────────────────────────►│
                    │             │  send DM                  │
                    │  T3 restart │                           │
                    │  on every   │  receive DISC             │
                    │  I-frame /  │──────────────────────────►│
                    │  RR recv    │  send UA                  │
                    └─────────────┘                           │
                           │                                  │
                           │ close() called externally        │
                           │ send DISC                        │
                           └─────────────────────────────────►┘
```

## Timer Design

### T1 — Retransmission Timer

| Parameter | Value |
|---|---|
| Timeout | `7.0` s base + estimated 1200-baud TX air time (`pending_bytes / 120.0`) |
| Max retries (N2) | 10 |
| Window size (K) | 3 (`MAXFRAME = 3`, ~3.5 s burst at 1200 baud) |
| Started | When an I-frame is sent |
| Restarted | When a new I-frame is sent while T1 is running |
| Cancelled | When an RR/RNR is received acknowledging all outstanding I-frames |

**On expiry:** All unacknowledged I-frames are retransmitted. `retry_count` is incremented. If `retry_count >= N2`, the session is torn down by sending DM and setting `closed`.

### T2 — Delayed ACK Timer

| Parameter | Value |
|---|---|
| Timeout | 0.5 seconds |
| Started | On receiving an in-sequence I-frame with `P=0` |
| Cancelled | When an outbound I-frame piggybacks `N(R)` or an immediate `RR (F=1)` is sent |

**On expiry:** Sends a standalone `RR` acknowledging `V(R)` once the remote's multi-frame burst finishes.

### Graceful Drain Before `DISC`

`AX25Session.close(drain=True)` calls `drain()` to wait until `_tx_queue` is empty and all `_pending` I-frames are acknowledged (or the remote sends `DISC`) before transmitting `DISC`, ensuring final B2F responses such as `FQ\r` are never dropped on teardown.

### Unknown-Station & `SABME` `DM (F=1)` Handling

Per AX.25 v2.2 §6.2.1, `Gateway._on_frame()` replies immediately with `DM (F=1)` (`build_dm_frame()`) when receiving `SABME` (modulo-128 unsupported), `DISC`, `I`, or command `S`-frames from a station with no active session, while ignoring `UI`, `DM`, `UA`, and response-only `S`-frames to prevent RF loops.

### T3 — Keepalive Timer

| Parameter | Value |
|---|---|
| Timeout | 30.0 seconds |
|  Started | When the session enters CONNECTED state |
| Restarted | On every received I-frame or supervisory frame |

**On expiry:** Sends an RR frame with P=1 (poll bit set) and starts T1 to wait for a response. If the remote doesn't respond within T1×N2, T1 tears down the session.

## Frame Types Handled

### Unnumbered (U) Frames

| Frame | Received | Sent |
|---|---|---|
| SABM | Accept → send UA; if already connected, re-send UA | On connect (future: outbound connect) |
| SABME | Reject (extended mode unsupported) → send DM | — |
| UA | — | In response to SABM and DISC |
| DM | — | On T1 exhaustion, on SABME rejection |
| DISC | Send UA, close session | On clean disconnect |

### Supervisory (S) Frames

| Frame | Received | Sent |
|---|---|---|
| RR | Update VA (acknowledged up to NR), cancel T1 | After each received I-frame (acknowledge VR) |
| REJ | Update VA (up to NR) and immediately retransmit remaining pending frames in mod-8 order | On skipped future I-frame (out-of-sequence `NS`) |
| RNR | Update VA (not yet implemented: flow control) | — |

### Information (I) Frames

On receipt:
1. Check `NS == V(R)` (in-sequence check). Even if out-of-sequence, update `V(A)` from `N(R)`. If `NS` is a duplicate of an already-received frame (`1 <= (V(R) - NS) % 8 <= 4`), reply `RR(V(R))`; if it is a skipped future frame, reply `REJ(V(R))`.
2. Increment `V(R)`.
3. Update `V(A)` from the `N(R)` field. Clear acknowledged frames from the `_pending` queue.
4. Deliver info payload to the RX queue.
5. Schedule T2 delayed `RR` (or immediate `RR(F=1)` if `P=1`).

On transmit:
1. Segment payloads into chunks of at most `PACLEN = 128` bytes (`AX25Session.send()`).
2. Check window: `(V(S) - V(A)) % 8 < K`. Block if window full.
3. Build control byte: `ctrl = (V(R) << 5) | (P_F << 4) | (V(S) << 1)`.
4. Store in `_pending[V(S)]` for potential retransmission.
5. Increment V(S).
6. Start T1 if not already running.

## Sequence Number Variables

| Variable | Meaning |
|---|---|
| V(S) | Send state: next NS to use when sending an I-frame (`self.v_s`) |
| V(R) | Receive state: next NS expected from the remote (`self.v_r`) |
| V(A) | Acknowledge state: last NS the remote has acknowledged (from NR field of received frames) (`self.v_a`) |

## Address Field Encoding

AX.25 addresses are 7 bytes: 6 bytes of ASCII callsign shifted left by 1 bit, followed by an SSID byte:

```
Byte 6 (SSID byte):
  Bit 7 (MSB): C/R bit — Command/Response indicator (see below)
  Bits 6-5:    Reserved — set to 1 per AX.25 v2.2 §6.1.2
  Bits 4-1:    SSID (0–15)
  Bit 0 (LSB): E-bit — "last address" flag (set on the final address in the header)
```

### Command/Response (C-bit) Encoding

Per **AX.25 v2.2 §6.1.2**, the C-bits in the destination and source SSID bytes are **logical complements** of each other. A TNC that receives a frame where both C-bits are the same value MUST discard it as protocol-invalid.

| Frame role | Destination C-bit | Source C-bit | Examples |
|---|---|---|---|
| **Command** | **1** | 0 | I-frames, SABM, DISC, RR (poll, P=1) |
| **Response** | 0 | **1** | UA, DM, RR (final, F=1) |

This gateway implements this correctly in `_build_header(command: bool)`:
- `command=True` → dest C=1, src C=0
- `command=False` → dest C=0, src C=1

## Session Lifecycle Example (typical Winlink client)

```
Radio Client                    Gateway (K7NGS-5)              CMS
     │                                │                          │
     │──── SABM ─────────────────────►│                          │
     │◄─── UA ────────────────────────│                          │
     │                                │────── TCP connect ───────►│
     │──── I(NS=0) [B2F HELLO] ──────►│────── raw bytes ─────────►│
     │◄─── RR(NR=1) ──────────────────│◄───── B2F challenge ──────│
     │◄─── I(NS=0) [B2F challenge] ───│                           │
     │──── RR(NR=1) ──────────────────►│                          │
     │     ... B2F session ...         │                          │
     │──── DISC ──────────────────────►│                          │
     │◄─── UA ────────────────────────│────── TCP close ──────────►│
     │                                │                            │
     │                    [FCC station ID UI frame]
```
