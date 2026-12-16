"""
Async KISS TCP client for Direwolf.

Maintains a persistent TCP connection to the Direwolf KISS port. Provides:
  - An asyncio.Queue of decoded AX.25 frames received from the TNC.
  - A send() coroutine to transmit frames.
  - Automatic reconnection with exponential back-off.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING

from . import CMD_DATA, decode, encode

if TYPE_CHECKING:
    pass

log = logging.getLogger(__name__)

# Reconnect delays: 1s, 2s, 4s, 8s, 16s, 30s (capped)
_BACKOFF_BASE = 1.0
_BACKOFF_MAX = 30.0


class KissClient:
    """
    Persistent async KISS-over-TCP client.

    Usage::

        client = KissClient("direwolf.localdomain", 8011)
        asyncio.create_task(client.run())

        # Send an AX.25 frame
        await client.send(ax25_bytes)

        # Receive decoded AX.25 frames
        async for frame in client:
            process(frame)

    The ``on_frame`` callback (if provided) is called with (port, data) for
    every received data frame. Alternatively, consume ``client.rx_queue``
    directly.
    """

    def __init__(
        self,
        host: str,
        port: int,
        on_frame: Callable[[int, bytes], None] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.on_frame = on_frame
        self.rx_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._tx_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._writer: asyncio.StreamWriter | None = None
        self._connected = asyncio.Event()
        self._stopping = False
        self._counter_lock: threading.Lock = threading.Lock()
        self.frames_rx_total: int = 0
        self.frames_tx_total: int = 0

    @property
    def is_connected(self) -> bool:
        """Return True when the TCP KISS link to Direwolf is currently connected."""
        return self._connected.is_set()

    def get_counters(self) -> dict[str, int]:
        """Return a thread-safe snapshot of KISS frame counters."""
        with self._counter_lock:
            return {
                "frames_rx_total": int(self.frames_rx_total),
                "frames_tx_total": int(self.frames_tx_total),
            }

    # ── Public API ─────────────────────────────────────────────────────────

    async def send(self, ax25_frame: bytes, port: int = 0) -> None:
        """Queue an AX.25 frame for transmission."""
        kiss_frame = encode(ax25_frame, port=port, command=CMD_DATA)
        with self._counter_lock:
            self.frames_tx_total += 1
        await self._tx_queue.put(kiss_frame)

    def flush_tx(self) -> int:
        """Discard all pending frames in the TX queue. Returns number flushed.
        
        Call this when tearing down a session to prevent stale frames from a
        dying session from being transmitted under the new session's address.
        """
        count = 0
        while not self._tx_queue.empty():
            try:
                self._tx_queue.get_nowait()
                count += 1
            except asyncio.QueueEmpty:
                break
        if count:
            log.debug("[KISS] Flushed %d stale frame(s) from TX queue", count)
        return count

    async def run(self) -> None:
        """Main loop — connect, pump I/O, reconnect on failure. Run as a task."""
        delay = _BACKOFF_BASE
        while not self._stopping:
            try:
                await self._connect_and_pump()
                delay = _BACKOFF_BASE  # Reset back-off on clean disconnect
                if not self._stopping:
                    log.warning(
                        "KISS connection closed (%s:%d) — reconnecting in %.0fs",
                        self.host, self.port, delay,
                    )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log.warning(
                    "KISS connection lost (%s:%d): %s — reconnecting in %.0fs",
                    self.host, self.port, exc, delay,
                )
                self._connected.clear()
            if not self._stopping:
                await asyncio.sleep(delay)
                delay = min(delay * 2, _BACKOFF_MAX)

    async def stop(self) -> None:
        """Signal the run loop to exit and close the connection."""
        self._stopping = True
        if self._writer:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except OSError as e:
                log.debug("[KISS] Error closing writer on stop: %s", e)

    async def wait_connected(self) -> None:
        """Block until the KISS connection is established."""
        await self._connected.wait()

    # ── Internal ───────────────────────────────────────────────────────────

    async def _connect_and_pump(self) -> None:
        log.info("Connecting to Direwolf KISS at %s:%d …", self.host, self.port)
        reader, writer = await asyncio.open_connection(self.host, self.port)
        self._writer = writer
        # Flush any frames queued while we were disconnected — they belong to
        # dead sessions and must not be transmitted under the new connection.
        flushed = self.flush_tx()
        if flushed:
            log.info("[KISS] Flushed %d stale frame(s) on reconnect", flushed)
        self._connected.set()
        log.info("KISS connection established to %s:%d", self.host, self.port)

        rx_task = asyncio.create_task(self._rx_pump(reader), name="kiss-rx")
        tx_task = asyncio.create_task(self._tx_pump(writer), name="kiss-tx")
        try:
            done, pending = await asyncio.wait(
                {rx_task, tx_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            for task in done:
                exc = task.exception()
                if exc is not None:
                    raise exc
        except BaseException:
            for task in (rx_task, tx_task):
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            raise
        finally:
            self._connected.clear()
            self._writer = None
            try:
                writer.close()
                await writer.wait_closed()
            except OSError as e:
                log.debug("[KISS] Error closing writer: %s", e)

    async def _rx_pump(self, reader: asyncio.StreamReader) -> None:
        """Read raw KISS bytes from the TCP stream and decode frames."""
        buf = bytearray()
        while True:
            chunk = await reader.read(4096)
            if not chunk:
                log.info("KISS TCP stream EOF")
                return
            buf.extend(chunk)

            # Process complete frames: split on FEND (0xC0)
            # We keep everything after the last FEND as a partial frame
            while b"\xC0" in buf:
                fend_idx = buf.rfind(b"\xC0")
                complete, buf = buf[:fend_idx + 1], buf[fend_idx + 1:]
                frames = decode(bytes(complete))
                for port, command, data in frames:
                    if command == CMD_DATA and data:
                        with self._counter_lock:
                            self.frames_rx_total += 1
                        if self.on_frame:
                            self.on_frame(port, data)
                        else:
                            await self.rx_queue.put(data)

    async def _tx_pump(self, writer: asyncio.StreamWriter) -> None:
        """Drain the TX queue and write KISS frames to the TCP stream."""
        while True:
            kiss_frame = await self._tx_queue.get()
            writer.write(kiss_frame)
            await writer.drain()
