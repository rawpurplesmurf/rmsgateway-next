"""Tests for kiss/client.py — async KISS TCP client."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from rmsgateway.kiss import CMD_DATA, FEND, decode, encode
from rmsgateway.kiss.client import _BACKOFF_BASE, _BACKOFF_MAX, KissClient

# ── Helpers ────────────────────────────────────────────────────────────────────

def _make_client(
    host: str = "direwolf.localdomain",
    port: int = 8011,
    on_frame=None,
) -> KissClient:
    return KissClient(host=host, port=port, on_frame=on_frame)


def _make_mock_reader(frames: list[bytes] = (), eof_after: bool = True) -> AsyncMock:
    """Create a mock StreamReader that returns the provided raw bytes then EOF."""
    reads = list(frames) + ([b""] if eof_after else [])
    reader = AsyncMock()
    reader.read = AsyncMock(side_effect=reads)
    return reader


def _make_mock_writer() -> MagicMock:
    writer = MagicMock()
    writer.write = MagicMock()
    writer.drain = AsyncMock()
    writer.close = MagicMock()
    writer.wait_closed = AsyncMock()
    return writer


# ── Constructor ────────────────────────────────────────────────────────────────

class TestKissClientInit:
    def test_host_stored(self):
        c = _make_client(host="192.168.1.5")
        assert c.host == "192.168.1.5"

    def test_port_stored(self):
        c = _make_client(port=9999)
        assert c.port == 9999

    def test_on_frame_stored(self):
        def _cb(p: int, d: bytes) -> None:
            pass

        c = KissClient(host="h", port=8011, on_frame=_cb)
        assert c.on_frame is _cb

    def test_connected_event_not_set(self):
        c = _make_client()
        assert not c._connected.is_set()

    def test_stopping_false(self):
        c = _make_client()
        assert c._stopping is False

    def test_no_writer_initially(self):
        c = _make_client()
        assert c._writer is None


# ── send() ─────────────────────────────────────────────────────────────────────

class TestKissClientSend:
    @pytest.mark.asyncio
    async def test_send_queues_kiss_frame(self):
        c = _make_client()
        ax25 = b"\x00" * 14  # Minimal AX.25 frame
        await c.send(ax25)
        assert not c._tx_queue.empty()

    @pytest.mark.asyncio
    async def test_send_encodes_as_kiss(self):
        c = _make_client()
        ax25 = b"\xAA\xBB\xCC"
        await c.send(ax25, port=0)
        raw_kiss = await asyncio.wait_for(c._tx_queue.get(), timeout=1.0)
        # Should start with FEND and be a valid KISS frame
        assert raw_kiss[0] == FEND
        # Decode should give back original ax25
        decoded = list(decode(raw_kiss))
        assert len(decoded) == 1
        port, command, data = decoded[0]
        assert data == ax25

    @pytest.mark.asyncio
    async def test_send_multiple_frames(self):
        c = _make_client()
        for i in range(5):
            await c.send(bytes([i] * 14))
        assert c._tx_queue.qsize() == 5


# ── wait_connected() ───────────────────────────────────────────────────────────

class TestWaitConnected:
    @pytest.mark.asyncio
    async def test_wait_connected_returns_after_set(self):
        c = _make_client()

        async def _set_after():
            await asyncio.sleep(0.01)
            c._connected.set()

        await asyncio.gather(c.wait_connected(), _set_after())

    @pytest.mark.asyncio
    async def test_wait_connected_immediate_if_already_set(self):
        c = _make_client()
        c._connected.set()
        await asyncio.wait_for(c.wait_connected(), timeout=0.1)


# ── stop() ─────────────────────────────────────────────────────────────────────

class TestKissClientStop:
    @pytest.mark.asyncio
    async def test_stop_sets_stopping_flag(self):
        c = _make_client()
        await c.stop()
        assert c._stopping is True

    @pytest.mark.asyncio
    async def test_stop_closes_writer_if_present(self):
        c = _make_client()
        writer = _make_mock_writer()
        c._writer = writer
        await c.stop()
        writer.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_stop_handles_oserror_on_close(self):
        c = _make_client()
        writer = _make_mock_writer()
        writer.wait_closed = AsyncMock(side_effect=OSError("broken pipe"))
        c._writer = writer
        await c.stop()  # Should not raise

    @pytest.mark.asyncio
    async def test_stop_with_no_writer(self):
        c = _make_client()
        assert c._writer is None
        await c.stop()  # Should not raise


# ── _rx_pump() ─────────────────────────────────────────────────────────────────

class TestRxPump:
    @pytest.mark.asyncio
    async def test_eof_returns_cleanly(self):
        c = _make_client()
        reader = AsyncMock()
        reader.read = AsyncMock(return_value=b"")  # EOF immediately
        await c._rx_pump(reader)

    @pytest.mark.asyncio
    async def test_data_frame_dispatched_to_on_frame(self):
        received = []
        c = _make_client(on_frame=lambda p, d: received.append((p, d)))

        # Build a KISS-encoded AX.25 frame
        ax25 = bytes(range(14))
        kiss_frame = encode(ax25, port=0, command=CMD_DATA)

        reader = AsyncMock()
        reader.read = AsyncMock(side_effect=[kiss_frame, b""])
        await c._rx_pump(reader)

        assert len(received) == 1
        assert received[0][1] == ax25

    @pytest.mark.asyncio
    async def test_data_frame_queued_when_no_on_frame(self):
        c = _make_client(on_frame=None)

        ax25 = bytes(range(14))
        kiss_frame = encode(ax25, port=0, command=CMD_DATA)

        reader = AsyncMock()
        reader.read = AsyncMock(side_effect=[kiss_frame, b""])
        await c._rx_pump(reader)

        item = await asyncio.wait_for(c.rx_queue.get(), timeout=1.0)
        assert item == ax25


# ── _tx_pump() ─────────────────────────────────────────────────────────────────

class TestTxPump:
    @pytest.mark.asyncio
    async def test_tx_pump_writes_frame(self):
        c = _make_client()
        writer = _make_mock_writer()

        kiss_frame = encode(b"\x00" * 14, port=0, command=CMD_DATA)
        await c._tx_queue.put(kiss_frame)

        # Run TX pump for one iteration then cancel
        task = asyncio.create_task(c._tx_pump(writer))
        await asyncio.sleep(0.02)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

        writer.write.assert_called_once_with(kiss_frame)

    @pytest.mark.asyncio
    async def test_tx_pump_drains_after_write(self):
        c = _make_client()
        writer = _make_mock_writer()

        await c._tx_queue.put(b"\xC0\x00\xC0")
        task = asyncio.create_task(c._tx_pump(writer))
        await asyncio.sleep(0.02)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

        writer.drain.assert_awaited()


# ── _connect_and_pump() ────────────────────────────────────────────────────────

class TestConnectAndPump:
    @pytest.mark.asyncio
    async def test_sets_connected_event_during_connection(self):
        """_connected must be set while the connection is active and cleared on EOF."""
        c = _make_client()
        connected_states: list[bool] = []

        async def _read_once(_n: int) -> bytes:
            connected_states.append(c.is_connected)
            return b""  # Immediate EOF while _tx_pump is idle

        reader = AsyncMock()
        reader.read = AsyncMock(side_effect=_read_once)
        writer = _make_mock_writer()

        with patch(
            "rmsgateway.kiss.client.asyncio.open_connection",
            new_callable=AsyncMock,
            return_value=(reader, writer),
        ):
            await asyncio.wait_for(c._connect_and_pump(), timeout=1.0)

        assert connected_states == [True]
        assert not c.is_connected

    @pytest.mark.asyncio
    async def test_clears_writer_after_disconnect(self):
        c = _make_client()
        reader = AsyncMock()
        reader.read = AsyncMock(return_value=b"")
        writer = _make_mock_writer()

        with patch(
            "rmsgateway.kiss.client.asyncio.open_connection",
            new_callable=AsyncMock,
            return_value=(reader, writer),
        ):
            await asyncio.wait_for(c._connect_and_pump(), timeout=1.0)

        assert c._writer is None
        writer.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_eof_cancels_idle_tx_pump_and_run_reconnects(self):
        """Server EOF while TX queue is idle must not deadlock; run() must reconnect."""
        c = _make_client()
        attempts = 0

        async def _fake_open(_host: str, _port: int):
            nonlocal attempts
            attempts += 1
            reader = AsyncMock()
            writer = _make_mock_writer()
            if attempts == 1:
                # First connection hits EOF immediately (simulating Direwolf restart)
                reader.read = AsyncMock(return_value=b"")
            else:
                # Second connection stops the client and exits cleanly
                async def _stop_then_eof(_n: int) -> bytes:
                    c._stopping = True
                    return b""

                reader.read = AsyncMock(side_effect=_stop_then_eof)
            return reader, writer

        with (
            patch("rmsgateway.kiss.client.asyncio.open_connection", side_effect=_fake_open),
            patch("rmsgateway.kiss.client.asyncio.sleep", new_callable=AsyncMock),
        ):
            await asyncio.wait_for(c.run(), timeout=1.0)

        assert attempts == 2
        assert not c.is_connected

    @pytest.mark.asyncio
    async def test_tx_pump_error_cancels_rx_pump_and_reraises(self):
        """An OSError in _tx_pump cancels blocked _rx_pump and propagates out."""
        c = _make_client()
        rx_cancelled = False

        async def _blocked_read(_n: int) -> bytes:
            nonlocal rx_cancelled
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                rx_cancelled = True
                raise
            return b""  # pragma: no cover

        reader = AsyncMock()
        reader.read = AsyncMock(side_effect=_blocked_read)
        writer = _make_mock_writer()
        writer.drain = AsyncMock(side_effect=ConnectionResetError("broken pipe"))

        with (
            patch(
                "rmsgateway.kiss.client.asyncio.open_connection",
                new_callable=AsyncMock,
                return_value=(reader, writer),
            ),
            patch.object(c, "flush_tx", return_value=0),
        ):
            await c._tx_queue.put(b"\xc0\x00\x01\xc0")
            with pytest.raises(ConnectionResetError):
                await asyncio.wait_for(c._connect_and_pump(), timeout=1.0)

        assert rx_cancelled is True
        assert not c.is_connected
        assert c._writer is None


# ── Integration: run() with mock connection ────────────────────────────────────

class TestKissClientRun:
    @pytest.mark.asyncio
    async def test_run_reconnects_on_failure(self):
        c = _make_client()
        call_count = 0

        async def _fail_twice():
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise OSError("connection refused")
            c._stopping = True  # Stop after third attempt

        with (
            patch.object(c, "_connect_and_pump", side_effect=_fail_twice),
            patch("rmsgateway.kiss.client.asyncio.sleep", new_callable=AsyncMock),
        ):
            await c.run()

        assert call_count == 3

    @pytest.mark.asyncio
    async def test_run_stops_on_cancellation(self):
        c = _make_client()
        with patch.object(c, "_connect_and_pump", side_effect=asyncio.CancelledError):
            await c.run()  # Should break cleanly

    def test_backoff_constants_sane(self):
        assert _BACKOFF_BASE >= 1.0
        assert _BACKOFF_MAX >= 10.0
        assert _BACKOFF_MAX > _BACKOFF_BASE


# ── KISS __init__.py: malformed escape sequence ────────────────────────────────

class TestKissUnescapeExtra:
    def test_malformed_fesc_not_followed_by_tfend_or_tfesc(self):
        """FESC followed by an unrecognised byte: both bytes pass through (line 86)."""
        from rmsgateway.kiss import FESC, _unescape
        # FESC followed by 0x00 (not TFEND or TFESC) → pass the 0x00 through
        result = _unescape(bytes([FESC, 0x00]))
        assert result == bytes([0x00])

    def test_malformed_fesc_at_various_positions(self):
        from rmsgateway.kiss import FEND, FESC, TFEND, _unescape
        # Normal escape followed by malformed escape
        result = _unescape(bytes([FESC, TFEND, FESC, 0xAB]))
        assert result == bytes([FEND, 0xAB])


# ── KissClient: OSError on writer.close() ─────────────────────────────────────

class TestKissClientCloseError:
    @pytest.mark.asyncio
    async def test_oserror_on_close_is_swallowed(self):
        """writer.wait_closed() raising OSError must be caught silently (lines 125-126)."""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock, patch


        c = _make_client()

        reader = MagicMock(spec=asyncio.StreamReader)
        writer = MagicMock(spec=asyncio.StreamWriter)
        writer.close = MagicMock()
        writer.wait_closed = AsyncMock(side_effect=OSError("already closed"))

        async def _fake_open(*a, **kw):
            return reader, writer

        # Both pumps must exit quickly so gather() completes and we reach finally
        async def _noop_pump(*a, **kw):
            return

        with (
            patch("rmsgateway.kiss.client.asyncio.open_connection", _fake_open),
            patch.object(c, "_rx_pump", side_effect=_noop_pump),
            patch.object(c, "_tx_pump", side_effect=_noop_pump),
        ):
            # After gather() completes, finally block calls writer.close() then
            # wait_closed() which raises OSError — must be swallowed silently
            await c._connect_and_pump()
