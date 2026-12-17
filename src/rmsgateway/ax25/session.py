"""
AX.25 connected-mode session state machine.

Implements enough of AX.25 v2.2 to support Winlink packet client connections:
  - Accepts incoming SABM → responds with UA
  - Receives I-frames → acknowledges with RR
  - Sends I-frames with windowed sequencing
  - T1 timer: retransmit / tear down on N2 failures
  - T3 timer: keepalive poll to detect silent disconnects
  - Responds to DISC with UA, cleans up

AX.25 frame parsing/building uses the stdlib only (no pyham-ax25 dependency
at this layer — we hand-roll the required subset for direct control over
timing and error handling).

Frame format (simplified for modulo-8):
  ┌──────────────────┬──────────────────┬─────────────────────┬─────────┬────────┐
  │  Dest addr (7B)  │  Src addr (7B)   │  Digis (7B × 0..8) │  Ctrl   │  Info  │
  └──────────────────┴──────────────────┴─────────────────────┴─────────┴────────┘

Control byte values (modulo-8):
  SABM  = 0x2F  (P/F bit in bit 4 → 0x3F with P=1)
  UA    = 0x63  (0x73 with F=1)
  DM    = 0x0F  (0x1F with F=1)
  DISC  = 0x43  (0x53 with P=1)
  RR    = 0x01 | (NR << 5)
  I     = (NS << 1) | (NR << 5) | P/F_bit
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from enum import Enum, auto
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from rmsgateway.kiss.client import KissClient

log = logging.getLogger(__name__)

# ── AX.25 constants ────────────────────────────────────────────────────────

SSID_LAST = 0x01        # Last address flag in SSID byte (E-bit)
SSID_C_BIT = 0x80       # Command/Response bit in SSID byte

# Control field values (modulo-8, no P/F bit set unless noted)
_SABM = 0x2F
_SABME = 0x6F           # SABM extended (modulo-128) — we send DM in response
_UA = 0x63
_UA_F = 0x73            # UA with F=1
_DM = 0x0F
_DM_F = 0x1F
_DISC = 0x43
_RR  = 0x01             # Base RR; NR goes in bits 7-5
_REJ = 0x09             # REJ (Reject); NR goes in bits 7-5 — causes retransmit
_I   = 0x00             # Base I-frame; NS in bits 3-1, NR in bits 7-5

# Modulo-8 sequence number mask
_MOD8 = 0x07

# Timers & retry counts (AX.25 defaults for 1200-baud VHF packet)
# T1=7s: base quiet RX wait after TX air time for remote turnaround + RR ACK.
# K=3 (MAXFRAME=3) with PACLEN=128 keeps each RF burst to ~3.5s at 1200 baud so
# Direwolf always unkeys and listens for ACKs well before T1 expires.
T1_SECS = 7.0           # Base retransmission timeout (quiet RX wait after TX)
T1_WIRE_BYTES_PER_SEC = 120.0  # Effective 1200-baud throughput (~20% HDLC overhead)
_FRAME_OVERHEAD_BYTES = 24     # Per-frame flags, FCS, and TXDELAY allowance
T3_SECS = 30.0          # Keepalive poll interval
N2 = 10                 # Maximum retransmissions before giving up (~70s+ at T1=7s)
K = 3                   # Window size (MAXFRAME=3 for 1200-baud half-duplex VHF)
PACLEN = 128            # Max I-frame info payload bytes (matches Direwolf PACLEN 128)


class SessionState(Enum):
    DISCONNECTED = auto()
    AWAITING_UA = auto()   # Sent UA to SABM, waiting for first I-frame traffic
    CONNECTED = auto()
    AWAITING_DISC = auto() # Sent UA to DISC, draining


# ── Address encoding/decoding ──────────────────────────────────────────────

def _encode_addr(callsign: str, ssid: int = 0, last: bool = False, c_bit: bool = False) -> bytes:
    """Encode a callsign + SSID into a 7-byte AX.25 address field.
    
    Per AX.25 v2.2 §6.1.2:
      - C-bit (bit 7) in SSID byte is the Command/Response indicator.
      - R-bits (bits 6-5) are reserved; set to 1 per spec.
      - Command frame:  C=1 in dest, C=0 in src.
      - Response frame: C=0 in dest, C=1 in src.
    """
    call = callsign.upper().split("-")[0][:6].ljust(6)
    encoded = bytes(ord(c) << 1 for c in call)
    # R-bits (6-5) set to 1, SSID in bits 4-1, E-bit (0) handled by last flag
    ssid_byte = 0x60 | ((ssid & 0x0F) << 1)
    if last:
        ssid_byte |= SSID_LAST
    if c_bit:
        ssid_byte |= SSID_C_BIT
    return encoded + bytes([ssid_byte])


def _decode_addr(data: bytes, offset: int) -> tuple[str, int, bool, int]:
    """
    Decode a 7-byte AX.25 address field at *offset*.

    Returns (callsign, ssid, is_last, next_offset).
    """
    raw = data[offset:offset + 7]
    call = "".join(chr(b >> 1) for b in raw[:6]).rstrip()
    ssid = (raw[6] >> 1) & 0x0F
    is_last = bool(raw[6] & SSID_LAST)
    return call, ssid, is_last, offset + 7


def _callsign_str(call: str, ssid: int) -> str:
    return f"{call}-{ssid}" if ssid else call


def build_dm_frame(
    our_call: str,
    our_ssid: int,
    remote_call: str,
    remote_ssid: int,
    final: bool = True,
) -> bytes:
    """Build an AX.25 v2.2 Disconnected Mode (DM) response frame.

    Response frames MUST set dest C=0, src C=1, and reserved R-bits (0x60).
    """
    dest = _encode_addr(remote_call, remote_ssid, last=False, c_bit=False)
    src = _encode_addr(our_call, our_ssid, last=True, c_bit=True)
    ctrl = _DM_F if final else _DM
    return dest + src + bytes([ctrl])


def _parse_frame(data: bytes, *, log_errors: bool = True) -> dict[str, Any] | None:
    """
    Parse a raw AX.25 frame into a dict with keys:
      dest, dest_ssid, src, src_ssid, ctrl, info, frame_type, is_command
    Returns None if the frame is too short or malformed.
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        if log_errors:
            log.warning("[AX.25] Ignoring non-bytes frame payload: %s", type(data).__name__)
        return None
    if len(data) < 14:
        if log_errors:
            log.debug("[AX.25] Dropping short frame (len=%d)", len(data))
        return None
    try:
        dest, dest_ssid, _, offset = _decode_addr(data, 0)
        src, src_ssid, is_last, offset = _decode_addr(data, offset)
        # C-bit: in AX.25 v2.2, dest byte bit 7 = H-bit used for command/response
        # Command frame: dest C=1, src C=0 (from remote's perspective: dest=us, C=1)
        dest_c = bool(data[6] & 0x80)  # C-bit in dest SSID byte
        is_command = dest_c
        # Skip any digipeaters
        while not is_last and offset + 7 <= len(data):
            _, _, is_last, offset = _decode_addr(data, offset)
        if not is_last or offset >= len(data):
            if log_errors:
                log.warning(
                    "[AX.25] Dropping truncated frame "
                    "(len=%d, offset=%d, addr_terminated=%s, hex=%s)",
                    len(data),
                    offset,
                    is_last,
                    bytes(data[:20]).hex(),
                )
            return None
        ctrl = data[offset]
        info = data[offset + 1:]

        # Classify frame type
        if ctrl & 0x01 == 0:
            ftype = "I"
            if info:
                info = info[1:]  # Strip PID byte
        elif ctrl & 0x03 == 0x01:
            ftype = "S"
        else:
            ftype = "U"
            if ctrl & 0xEF == 0x03 and info:
                info = info[1:]  # Strip PID byte for UI frames

        return {
            "dest": dest,
            "dest_ssid": dest_ssid,
            "src": src,
            "src_ssid": src_ssid,
            "ctrl": ctrl,
            "info": info,
            "frame_type": ftype,
            "is_command": is_command,
        }
    except (IndexError, ValueError, TypeError) as exc:
        if log_errors:
            log.warning(
                "[AX.25] Malformed frame (len=%d, hex=%s): %s",
                len(data),
                bytes(data[:20]).hex(),
                exc,
            )
        return None
    except Exception as exc:
        if log_errors:
            log.error(
                "[AX.25] Unexpected error parsing frame (len=%d): %s: %s",
                len(data),
                type(exc).__name__,
                exc,
                exc_info=True,
            )
        return None


# ── Session ────────────────────────────────────────────────────────────────

class AX25Session:
    """
    One AX.25 connected-mode session.

    Created when a SABM frame is received. The caller:
      1. Instantiates AX25Session(kiss_client, our_callsign, remote_callsign)
      2. Awaits session.accept() — sends UA to the remote
      3. Reads data via ``async for chunk in session`` or ``await session.recv()``
      4. Writes data via ``await session.send(data)``
      5. Awaits session.run() as an asyncio.Task — this drives timers & state

    The session closes itself (and signals via ``closed`` event) when:
      - Remote sends DISC
      - T1 retries are exhausted (N2 exceeded)
      - T3 keepalive gets no response
      - ``session.close()`` is called externally
    """

    def __init__(
        self,
        kiss_client: KissClient,  # noqa: F821  (avoid circular import at type level)
        our_call: str,
        remote_call: str,
        remote_ssid: int = 0,
        our_ssid: int = 0,
    ) -> None:
        from rmsgateway.kiss.client import KissClient  # local import avoids circular
        if not isinstance(kiss_client, KissClient):
            raise TypeError(f"kiss_client must be KissClient, got {type(kiss_client).__name__}")

        self.kiss = kiss_client
        self.our_call = our_call.upper()
        self.our_ssid = our_ssid
        self.remote_call = remote_call.upper()
        self.remote_ssid = remote_ssid

        self.state = SessionState.DISCONNECTED
        self.closed = asyncio.Event()

        # Sequence number state
        self.v_s = 0   # Send state variable (next NS to use)
        self.v_r = 0   # Receive state variable (next expected NR from peer)
        self.v_a = 0   # Acknowledge state variable (last acked NS)

        # I-frame TX queue and outstanding unacked frames
        self._tx_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._pending: dict[int, bytes] = {}  # NS -> frame bytes (for retransmit)
        self._tx_event = asyncio.Event()
        self._tx_drained = asyncio.Event()
        self._tx_drained.set()

        # Inbound data queue (reassembled payloads in order)
        self._rx_queue: asyncio.Queue[bytes] = asyncio.Queue()

        # Timer handles
        self._t1_task: asyncio.Task[None] | None = None
        self._t2_task: asyncio.Task[None] | None = None  # Delayed ACK timer
        self._t3_task: asyncio.Task[None] | None = None
        self._retry_count = 0
        self._suppress_t1 = False  # Set to pause retransmits during body receive
        self.suppress_end_id = False  # Set by Gateway when torn down by re-SABM

    # ── Public API ──────────────────────────────────────────────────────────

    @property
    def remote(self) -> str:
        return _callsign_str(self.remote_call, self.remote_ssid)

    @property
    def our(self) -> str:
        return _callsign_str(self.our_call, self.our_ssid)

    @property
    def transport_name(self) -> str:
        return "ax25"

    @property
    def coalesce_bytes(self) -> int:
        return PACLEN

    @property
    def drain_timeout_secs(self) -> float:
        return 15.0

    @property
    def peer_disc_wait_secs(self) -> float:
        return 3.0

    async def accept(self) -> None:
        """Send UA in response to a received SABM. Transitions to CONNECTED.
        
        Safe to call on a re-SABM — it will reset sequence state and re-send UA
        without creating a double-UA if already CONNECTED.
        """
        # Reset sequence state (required by AX.25 spec when SABM received)
        self.v_s = 0
        self.v_r = 0
        self.v_a = 0
        self._pending.clear()
        self._retry_count = 0
        self._cancel_timers()

        # Clear any queued outbound data — stale CMS data is no longer valid
        while not self._tx_queue.empty():
            self._tx_queue.get_nowait()
        self._tx_event.clear()
        self._tx_drained.set()

        await self._send_ua(final=True)
        self.state = SessionState.CONNECTED
        log.info("[AX.25] Session CONNECTED: %s ← %s", self.our, self.remote)
        self._restart_t3()

    def _update_drain_state(self) -> None:
        """Keep _tx_drained synchronized with _tx_queue and _pending."""
        if self.closed.is_set() or (self._tx_queue.empty() and not self._pending):
            self._tx_drained.set()
        else:
            self._tx_drained.clear()

    async def send(self, data: bytes) -> None:
        """Queue payload bytes for transmission as I-frames (segmented to PACLEN)."""
        if not data:
            return
        self._tx_drained.clear()
        for offset in range(0, len(data), PACLEN):
            await self._tx_queue.put(data[offset : offset + PACLEN])
        self._tx_event.set()

    async def drain(self, timeout: float = 15.0) -> bool:
        """Wait until all queued I-frames are transmitted and acknowledged (or closed).

        Returns True if the outbound queue and pending window drained cleanly or
        the remote closed the session; False if the timeout expired.
        """
        if self.closed.is_set() or (self._tx_queue.empty() and not self._pending):
            return True

        self._tx_event.set()
        drained_task = asyncio.create_task(self._tx_drained.wait())
        closed_task = asyncio.create_task(self.closed.wait())
        try:
            done, pending = await asyncio.wait(
                {drained_task, closed_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            return bool(done)
        except BaseException:
            for task in (drained_task, closed_task):
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            raise

    async def recv(self) -> bytes:
        """Block until an I-frame payload arrives from the remote."""
        return await self._rx_queue.get()

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._aiter()

    async def _aiter(self) -> AsyncIterator[bytes]:
        while not self.closed.is_set() or not self._rx_queue.empty():
            if not self._rx_queue.empty():
                yield self._rx_queue.get_nowait()
                continue
            try:
                chunk = await asyncio.wait_for(self._rx_queue.get(), timeout=0.2)
                yield chunk
            except TimeoutError:
                continue

    async def close(self, drain: bool = True, drain_timeout: float = 15.0) -> None:
        """Initiate a clean disconnect by draining pending TX frames, then sending DISC."""
        if (
            drain
            and self.state == SessionState.CONNECTED
            and not self.closed.is_set()
            and (not self._tx_queue.empty() or self._pending)
        ):
            drained = await self.drain(timeout=drain_timeout)
            if not drained:
                log.warning(
                    "[AX.25] TX drain timed out for %s (queued=%d, pending=%d) before DISC",
                    self.remote,
                    self._tx_queue.qsize(),
                    len(self._pending),
                )

        if self.state == SessionState.CONNECTED and not self.closed.is_set():
            self.state = SessionState.AWAITING_DISC
            await self._send_disc()
        self._cancel_timers()
        self.state = SessionState.DISCONNECTED
        self.closed.set()
        self._tx_drained.set()
        self._tx_event.set()
        log.info("[AX.25] Session closed: %s ↔ %s", self.our, self.remote)

    async def feed(self, raw_frame: bytes) -> None:
        """
        Feed a raw AX.25 frame (received from KISS) into this session.
        Called by the main loop when a frame addressed to our callsign arrives.
        """
        frame = _parse_frame(raw_frame)
        if frame is None:
            return

        ctrl = frame["ctrl"]
        ftype = frame["frame_type"]

        if ftype == "U":
            await self._handle_unnumbered(ctrl, frame["info"])
        elif ftype == "S":
            await self._handle_supervisory(ctrl, is_command=frame.get("is_command", False))
        elif ftype == "I":
            await self._handle_information(ctrl, frame["info"])

    async def run(self) -> None:
        """Drive the TX queue. Run as an asyncio.Task alongside the proxy."""
        while not self.closed.is_set():
            if self.state != SessionState.CONNECTED:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._tx_event.wait(), timeout=0.05)
                self._tx_event.clear()
                continue

            # Transmit immediately while the modulo-8 window is open
            while (
                self.state == SessionState.CONNECTED
                and not self.closed.is_set()
                and (self.v_s - self.v_a) % 8 < K
                and not self._tx_queue.empty()
            ):
                payload = self._tx_queue.get_nowait()
                await self._send_i_frame(payload)

            self._update_drain_state()
            self._tx_event.clear()
            if (
                self.closed.is_set()
                or ((self.v_s - self.v_a) % 8 < K and not self._tx_queue.empty())
            ):
                continue
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._tx_event.wait(), timeout=0.05)

    # ── Frame handlers ──────────────────────────────────────────────────────

    async def _handle_unnumbered(self, ctrl: int, info: bytes) -> None:
        base = ctrl & 0xEF  # Mask out P/F bit (bit 4)
        if base == (_SABM & 0xEF):
            # Re-SABM while connected — reset state and re-confirm connection
            log.info("[AX.25] Re-SABM from %s — resetting state and re-sending UA", self.remote)
            await self.accept()
        elif base == (_SABME & 0xEF):
            # We don't support extended mode — send DM
            await self._send_dm(final=True)
        elif base == (_DISC & 0xEF):
            log.info("[AX.25] DISC from %s — sending UA and closing", self.remote)
            await self._send_ua(final=True)
            self._cancel_timers()
            self.state = SessionState.DISCONNECTED
            self.closed.set()
            self._tx_drained.set()
            self._tx_event.set()

    def _update_v_a(self, nr: int) -> None:
        """Update V(A) based on received N(R) and clear acknowledged frames."""
        if self.v_a == nr:
            return
        
        window_used = (self.v_s - self.v_a) % 8
        acked = (nr - self.v_a) % 8
        if acked > window_used:
            return  # Invalid N(R) - acknowledges un-sent frame

        if acked > 0:
            while self.v_a != nr:
                self._pending.pop(self.v_a, None)
                self.v_a = (self.v_a + 1) % 8
            self._retry_count = 0  # Reset retries upon successful forward progress
            self._tx_event.set()
            self._update_drain_state()

    async def _retransmit_pending(self) -> None:
        """Retransmit unacknowledged I-frames strictly within [V(A), V(S)) modulo-8."""
        outstanding = min((self.v_s - self.v_a) % 8, K)
        for offset in range(outstanding):
            seq = (self.v_a + offset) % 8
            frame = self._pending.get(seq)
            if frame is not None:
                await self.kiss.send(frame)

    async def _handle_supervisory(self, ctrl: int, is_command: bool) -> None:
        nr = (ctrl >> 5) & _MOD8
        p_f = bool(ctrl & 0x10)
        s_type = ctrl & 0x0F
        # RR / RNR / REJ — update acknowledged sequence
        self._update_v_a(nr)
        self._cancel_t1()
        self._restart_t3()
        # AX.25 §4.3.2: if P=1 on a received command S-frame, we MUST respond with F=1
        if is_command and p_f:
            await self._send_rr(final=True)
        # AX.25 §4.4.5: incoming REJ(N(R)) requests immediate retransmission from N(R)
        if s_type == _REJ and self._pending and not self.closed.is_set():
            self._retry_count = 0
            log.debug(
                "[AX.25] REJ(N(R)=%d) from %s — retransmitting %d frame(s)",
                nr,
                self.remote,
                len(self._pending),
            )
            await self._retransmit_pending()
            self._restart_t1()
        elif self._pending:
            self._restart_t1()

    async def _handle_information(self, ctrl: int, info: bytes) -> None:
        ns = (ctrl >> 1) & _MOD8
        nr = (ctrl >> 5) & _MOD8
        p_bit = bool(ctrl & 0x10)

        if ns != self.v_r:
            # Even on duplicate or out-of-seq I-frames, N(R) carries a valid ACK
            self._update_v_a(nr)
            self._cancel_t1()
            if self._pending:
                self._restart_t1()
            self._restart_t3()

            behind = (self.v_r - ns) % 8
            if 1 <= behind <= 4:
                # Duplicate of an already-received I-frame — ACK with RR(V(R))
                log.debug(
                    "[AX.25] Duplicate I-frame NS=%d (expected %d) — sending RR(%d)",
                    ns,
                    self.v_r,
                    self.v_r,
                )
                self._cancel_t2()
                await self._send_rr(final=p_bit)
            else:
                # AX.25 §4.4.5: skipped future I-frame — send REJ(V(R)) to force retransmit
                log.debug(
                    "[AX.25] Out-of-seq I-frame NS=%d, expected %d — sending REJ",
                    ns,
                    self.v_r,
                )
                await self._send_rej()
            return

        self.v_r = (self.v_r + 1) % 8
        self._update_v_a(nr)
        self._cancel_t1()
        if self._pending:
            self._restart_t1()
        self._restart_t3()

        if info:
            await self._rx_queue.put(info)

        # AX.25 T2: delayed ACK — if P=1 we must respond immediately (F=1),
        # otherwise schedule a deferred RR so the run() loop can piggyback
        # the ACK in the next outgoing I-frame instead of sending a burst.
        if p_bit:
            self._cancel_t2()
            await self._send_rr(final=True)
        else:
            self._restart_t2()

    # ── Frame builders ──────────────────────────────────────────────────────

    def _build_header(self, command: bool = True) -> bytes:
        """Build dest + src address fields (no digipeaters).
        
        AX.25 v2.2 C-bit convention:
          Command frame (I-frame, SABM, DISC, RR poll): C=1 in dest, C=0 in src.
          Response frame (UA, DM, RR final):            C=0 in dest, C=1 in src.
        """
        dest = _encode_addr(self.remote_call, self.remote_ssid, last=False, c_bit=command)
        src  = _encode_addr(self.our_call,   self.our_ssid,    last=True,  c_bit=not command)
        return dest + src

    async def _send_ua(self, final: bool = True) -> None:
        if self.closed.is_set():
            return
        ctrl = _UA_F if final else _UA
        frame = self._build_header(command=False) + bytes([ctrl])
        await self.kiss.send(frame)

    async def _send_dm(self, final: bool = True) -> None:
        if self.closed.is_set():
            return
        ctrl = _DM_F if final else _DM
        frame = self._build_header(command=False) + bytes([ctrl])
        await self.kiss.send(frame)

    async def _send_disc(self) -> None:
        if self.closed.is_set():
            return
        frame = self._build_header(command=True) + bytes([_DISC | 0x10])  # P=1
        await self.kiss.send(frame)

    async def _send_rr(self, final: bool = False) -> None:
        if self.closed.is_set():
            return
        ctrl = _RR | (self.v_r << 5) | (0x10 if final else 0x00)
        frame = self._build_header(command=False) + bytes([ctrl])
        await self.kiss.send(frame)

    async def _send_rej(self) -> None:
        """Send REJ(V(R)) — tells sender to retransmit all frames from V(R)."""
        if self.closed.is_set():
            return
        ctrl = _REJ | (self.v_r << 5)
        frame = self._build_header(command=False) + bytes([ctrl])
        await self.kiss.send(frame)

    def build_iframe_control_byte(self, p_f_bit: int = 0) -> int:
        """Builds the control byte for an outgoing I-frame and increments V(S)."""
        # Pack the bits: N(R) at bits 5-7, P/F at bit 4, N(S) at bits 1-3, bit 0 is 0.
        control_byte = (self.v_r << 5) | (p_f_bit << 4) | (self.v_s << 1)
        
        log.info("[AX.25] Built I-frame Control Byte: 0x%02X (N(S)=%d, N(R)=%d, P/F=%d)", 
                  control_byte, self.v_s, self.v_r, p_f_bit)
        
        # Increment V(S) modulo 8 for the next frame
        self.v_s = (self.v_s + 1) % 8
        
        return control_byte

    async def _send_i_frame(self, payload: bytes) -> None:
        if self.closed.is_set():
            return
        # Cancel any pending T2 ACK — the I-frame's n(r) will carry the ACK
        self._cancel_t2()
        ns = self.v_s
        ctrl = self.build_iframe_control_byte()
        frame = self._build_header(command=True) + bytes([ctrl]) + bytes([0xF0]) + payload

        log.info(
            "[AX.25] Queuing I-frame for TX. payload_len=%d, NS=%d, Control=0x%02X",
            len(payload),
            ns,
            ctrl,
        )

        self._pending[ns] = frame
        self._tx_drained.clear()
        await self.kiss.send(frame)
        self._restart_t1()

    # ── Timers ──────────────────────────────────────────────────────────────

    def _restart_t1(self) -> None:
        if self._suppress_t1:
            return
        self._cancel_t1()
        self._t1_task = asyncio.create_task(self._t1_expired())

    def _cancel_t1(self) -> None:
        if self._t1_task and not self._t1_task.done():
            self._t1_task.cancel()
        self._t1_task = None

    def pause_t1(self) -> None:
        """Suppress T1 retransmits (call before awaiting remote data)."""
        self._suppress_t1 = True
        self._cancel_t1()

    def resume_t1(self) -> None:
        """Re-enable T1 retransmits and restart if frames are outstanding."""
        self._suppress_t1 = False
        if self._pending:
            self._restart_t1()

    def _restart_t2(self, delay: float = 0.5) -> None:
        """Start/restart the T2 delayed-ACK timer."""
        self._cancel_t2()
        self._t2_task = asyncio.create_task(self._t2_expired(delay))

    def _cancel_t2(self) -> None:
        if self._t2_task and not self._t2_task.done():
            self._t2_task.cancel()
        self._t2_task = None

    def _restart_t3(self) -> None:
        self._cancel_t3()
        self._t3_task = asyncio.create_task(self._t3_expired())

    def _cancel_t3(self) -> None:
        if self._t3_task and not self._t3_task.done():
            self._t3_task.cancel()
        self._t3_task = None

    def _cancel_timers(self) -> None:
        self._cancel_t1()
        self._cancel_t2()
        self._cancel_t3()

    def _t1_timeout_secs(self) -> float:
        """Compute T1 timeout including estimated 1200-baud TX air time for pending frames."""
        if not self._pending or T1_WIRE_BYTES_PER_SEC <= 0:
            return T1_SECS
        pending_bytes = sum(
            len(frame) + _FRAME_OVERHEAD_BYTES for frame in self._pending.values()
        )
        return T1_SECS + (pending_bytes / T1_WIRE_BYTES_PER_SEC)

    async def _t1_expired(self) -> None:
        """T1: retransmit unacknowledged I-frames, or give up after N2 retries."""
        await asyncio.sleep(self._t1_timeout_secs())
        if self.closed.is_set():
            return
        self._retry_count += 1
        if self._retry_count >= N2:
            log.warning(
                "[AX.25] T1 expired %d times for %s — giving up, sending DM",
                N2, self.remote,
            )
            await self._send_dm()
            self.state = SessionState.DISCONNECTED
            self.closed.set()
            self._tx_drained.set()
            self._tx_event.set()
            return
        log.debug("[AX.25] T1 expired (retry %d/%d) for %s", self._retry_count, N2, self.remote)
        await self._retransmit_pending()
        self._restart_t1()

    async def _t2_expired(self, delay: float) -> None:
        """T2: send delayed standalone RR ACK if no I-frame was sent first."""
        await asyncio.sleep(delay)
        if self.closed.is_set() or self.state != SessionState.CONNECTED:
            return
        log.debug("[AX.25] T2 expired — sending deferred RR ACK n(r)=%d", self.v_r)
        await self._send_rr(final=False)

    async def _t3_expired(self) -> None:
        """T3: send RR poll to check if the remote is still alive."""
        await asyncio.sleep(T3_SECS)
        if self.closed.is_set():
            return
        if self.state == SessionState.CONNECTED:
            log.debug("[AX.25] T3 keepalive poll → %s", self.remote)
            ctrl = _RR | (self.v_r << 5) | 0x10
            frame = self._build_header(command=True) + bytes([ctrl])
            await self.kiss.send(frame)
            self._restart_t1()  # Expect a response within T1
