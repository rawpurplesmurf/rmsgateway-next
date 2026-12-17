"""
ProjectUltra connected RF session (implements RFSession for ProxySession).

Bridges raw binary bytes over ultra_tnc's data port while using command-port
events (`BUFFER <N>`, `DISCONNECTED`, `SN`, `BITRATE`) for honest HF ARQ drain
confirmation and graceful link teardown.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

from rmsgateway.ultra import strip_ssid

if TYPE_CHECKING:
    from rmsgateway.ultra.client import UltraClient

log = logging.getLogger(__name__)

# Matches ultra_tnc TNCSession::kInteractiveMaxBytes / kBurstFlushTargetBytes
ULTRA_COALESCE_BYTES = 4096
# HF low-SNR (MC-DPSK / 16-FSK) drain and remote DISCONNECT turnaround budgets
ULTRA_DRAIN_TIMEOUT_SECS = 90.0
ULTRA_PEER_DISC_WAIT_SECS = 10.0
# Just past ultra_tnc's 1000 ms non-zero BUFFER rate limit (kBufferEmitIntervalMs)
ULTRA_BUFFER_POLL_DELAY_SECS = 1.2
ULTRA_DISCONNECT_WAIT_SECS = 15.0


class UltraSession:
    """One connected ProjectUltra RF session over a persistent UltraClient."""

    def __init__(
        self,
        ultra_client: UltraClient,
        our_call: str,
        remote_call: str,
        bandwidth_hz: int = 2300,
        *,
        drain_timeout_secs: float = ULTRA_DRAIN_TIMEOUT_SECS,
        peer_disc_wait_secs: float = ULTRA_PEER_DISC_WAIT_SECS,
        buffer_poll_delay_secs: float = ULTRA_BUFFER_POLL_DELAY_SECS,
        disconnect_wait_secs: float = ULTRA_DISCONNECT_WAIT_SECS,
    ) -> None:
        self.client = ultra_client
        self.our_call = our_call.strip().upper()
        self._remote_full = remote_call.strip().upper()
        self.remote_call = strip_ssid(self._remote_full)
        self.bandwidth_hz = int(bandwidth_hz)

        self._drain_timeout_secs = drain_timeout_secs
        self._peer_disc_wait_secs = peer_disc_wait_secs
        self._buffer_poll_delay_secs = buffer_poll_delay_secs
        self._disconnect_wait_secs = disconnect_wait_secs

        self.closed = asyncio.Event()
        self._rx_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._tx_drained = asyncio.Event()
        self._tx_drained.set()

        self._has_unconfirmed_tx: bool = False
        self._saw_nonzero_buffer: bool = False
        self.tx_backlog_bytes: int = 0
        self.snr_db: float | None = None
        self.bitrate_bps: int | None = None
        self.waveform: str | None = None

    # ── RFSession properties ──────────────────────────────────────────────────

    @property
    def remote(self) -> str:
        return self._remote_full

    @property
    def our(self) -> str:
        return self.our_call

    @property
    def transport_name(self) -> str:
        return "projectultra"

    @property
    def coalesce_bytes(self) -> int:
        return ULTRA_COALESCE_BYTES

    @property
    def drain_timeout_secs(self) -> float:
        return self._drain_timeout_secs

    @property
    def peer_disc_wait_secs(self) -> float:
        return self._peer_disc_wait_secs

    # ── Inbound hooks from UltraClient ────────────────────────────────────────

    def feed_data(self, data: bytes) -> None:
        """Enqueue raw binary payload bytes received from ultra_tnc's data port."""
        if not data or self.closed.is_set():
            return
        self._rx_queue.put_nowait(data)

    def on_buffer_level(self, level: int, *, from_query: bool = False) -> None:
        """Handle an honest ``BUFFER <bytes>`` report from ultra_tnc."""
        _ = from_query
        clamped = max(0, int(level))
        self.tx_backlog_bytes = clamped
        if clamped > 0:
            self._saw_nonzero_buffer = True
            self._has_unconfirmed_tx = True
            self._tx_drained.clear()
        else:
            # BUFFER 0 bypasses ultra_tnc's 1000 ms non-zero rate limit and confirms
            # all queued TX bytes have been acknowledged over ARQ.
            self._has_unconfirmed_tx = False
            self._saw_nonzero_buffer = False
            self._tx_drained.set()

    def on_link_metrics(
        self,
        *,
        snr_db: float | None = None,
        bitrate_bps: int | None = None,
        waveform: str | None = None,
    ) -> None:
        """Record latest RF link quality telemetry for dashboard & OTel spans."""
        if snr_db is not None:
            self.snr_db = snr_db
        if bitrate_bps is not None and bitrate_bps > 0:
            self.bitrate_bps = bitrate_bps
        if waveform:
            self.waveform = waveform

    def on_remote_disconnect(self) -> None:
        """Mark the session closed after ultra_tnc reports DISCONNECTED or TCP drops."""
        if not self.closed.is_set():
            log.info("[Ultra] Session disconnected: %s <-> %s", self.our, self.remote)
        self.closed.set()
        self._has_unconfirmed_tx = False
        self._saw_nonzero_buffer = False
        self._tx_drained.set()

    # ── RFSession I/O & lifecycle ─────────────────────────────────────────────

    async def send(self, data: bytes) -> None:
        """Write raw binary payload bytes to ultra_tnc's data socket."""
        if not data or self.closed.is_set():
            return
        self._has_unconfirmed_tx = True
        self._saw_nonzero_buffer = False
        self._tx_drained.clear()
        await self.client.send_data(data)

    async def drain(self, timeout: float | None = None) -> bool:
        """Wait until ultra_tnc confirms ``BUFFER 0`` (all bytes ACKed) or link closes."""
        effective_timeout = self._drain_timeout_secs if timeout is None else timeout
        if self.closed.is_set() or self._tx_drained.is_set():
            return True

        deadline = time.monotonic() + max(0.0, effective_timeout)
        while not self.closed.is_set() and not self._tx_drained.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False

            wait_slice = (
                remaining
                if self._saw_nonzero_buffer
                else min(remaining, self._buffer_poll_delay_secs)
            )
            drained_task = asyncio.create_task(self._tx_drained.wait())
            closed_task = asyncio.create_task(self.closed.wait())
            try:
                done, pending = await asyncio.wait(
                    {drained_task, closed_task},
                    timeout=wait_slice,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                if done:
                    return True
            except BaseException:
                for task in (drained_task, closed_task):
                    if not task.done():
                        task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await task
                raise

            # No BUFFER event arrived within the rate-limit window: actively poll BUFFER
            # so a fast-ACKed write or rate-limited zero transition cannot stall drain().
            if not self._saw_nonzero_buffer and not self.closed.is_set():
                level = await self.client.query_buffer()
                if level is not None:
                    self.on_buffer_level(level, from_query=True)

        return True

    async def recv(self) -> bytes:
        """Block until the next raw binary chunk arrives from ultra_tnc."""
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

    async def run(self) -> None:
        """Hold open until the RF session disconnects."""
        await self.closed.wait()

    async def close(
        self,
        drain: bool = True,
        drain_timeout: float | None = None,
        *,
        abort: bool = False,
    ) -> None:
        """Gracefully drain pending TX, send DISCONNECT (or ABORT), and close session."""
        effective_drain = self._drain_timeout_secs if drain_timeout is None else drain_timeout
        if drain and not abort and not self.closed.is_set() and not self._tx_drained.is_set():
            drained = await self.drain(timeout=effective_drain)
            if not drained:
                log.warning(
                    "[Ultra] TX drain timed out for %s (backlog=%d B) before disconnect",
                    self.remote,
                    self.tx_backlog_bytes,
                )

        if not self.closed.is_set():
            if abort:
                await self.client.send_abort()
            else:
                sent_disc = await self.client.send_disconnect()
                if sent_disc:
                    wait_secs = min(self._disconnect_wait_secs, max(1.0, effective_drain))
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self.closed.wait(), timeout=wait_secs)
                if not self.closed.is_set():
                    log.warning(
                        "[Ultra] DISCONNECT timed out for %s — issuing ABORT",
                        self.remote,
                    )
                    await self.client.send_abort()

        self.closed.set()
        self._has_unconfirmed_tx = False
        self._saw_nonzero_buffer = False
        self._tx_drained.set()
        self.client.release_session(self)
        log.info("[Ultra] Session closed: %s <-> %s", self.our, self.remote)
