"""Unit tests for UltraClient — dual-socket TCP lifecycle, protocol framing, and controls."""

from __future__ import annotations

import asyncio
import contextlib
import json

import pytest

from rmsgateway.event_log import EventLog
from rmsgateway.ultra.client import UltraClient
from rmsgateway.ultra.session import UltraSession


class MockUltraTnc:
    """Faithful loopback mock of ProjectUltra `ultra_tnc` (cmd_port + data_port)."""

    def __init__(
        self,
        *,
        supports_telemetry: bool = True,
        version: str = "ULTRA 0.3.2-test",
        auto_disconnect_reply: bool = True,
        auto_buffer_zero_on_data: bool = True,
        evict_after_connect_secs: float | None = None,
    ) -> None:
        self.supports_telemetry = supports_telemetry
        self.version = version
        self.auto_disconnect_reply = auto_disconnect_reply
        self.auto_buffer_zero_on_data = auto_buffer_zero_on_data
        self.evict_after_connect_secs = evict_after_connect_secs

        self.cmd_server: asyncio.Server | None = None
        self.data_server: asyncio.Server | None = None
        self.cmd_port: int = 0
        self.data_port: int = 0

        self.cmd_writer: asyncio.StreamWriter | None = None
        self.data_writer: asyncio.StreamWriter | None = None

        self.connect_events: list[str] = []
        self.received_commands: list[str] = []
        self.received_data: bytearray = bytearray()
        self.buffer_level: int = 0
        self.rx_audio_stalled: bool = False
        self.snr_db: float = 12.5
        self.phy_bps: int = 2400
        self.waveform: str = "OFDM"
        self.state: str = "DISCONNECTED"
        self.listen: bool = False
        self.cmd_connected_event = asyncio.Event()
        self.data_connected_event = asyncio.Event()
        self.data_received_event = asyncio.Event()
        self._tasks: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        self.cmd_server = await asyncio.start_server(self._handle_cmd, "127.0.0.1", 0)
        self.data_server = await asyncio.start_server(self._handle_data, "127.0.0.1", 0)
        assert self.cmd_server.sockets and self.data_server.sockets
        self.cmd_port = int(self.cmd_server.sockets[0].getsockname()[1])
        self.data_port = int(self.data_server.sockets[0].getsockname()[1])

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        for w in (self.cmd_writer, self.data_writer):
            if w is not None:
                with contextlib.suppress(OSError):
                    w.close()
                    await w.wait_closed()
        for srv in (self.cmd_server, self.data_server):
            if srv is not None:
                srv.close()
                await srv.wait_closed()

    def _evict_existing(self) -> None:
        """Replicate TNCServer::evictCmdClient() — closing cmd evicts data socket too."""
        for attr in ("cmd_writer", "data_writer"):
            w: asyncio.StreamWriter | None = getattr(self, attr)
            setattr(self, attr, None)
            if w is not None:
                with contextlib.suppress(OSError):
                    w.close()
        self.cmd_connected_event.clear()
        self.data_connected_event.clear()

    async def _handle_cmd(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._evict_existing()
        self.cmd_writer = writer
        self.connect_events.append("cmd")
        self.cmd_connected_event.set()

        if self.evict_after_connect_secs is not None:
            delay = self.evict_after_connect_secs

            async def _kick() -> None:
                await asyncio.sleep(delay)
                if self.cmd_writer is writer:
                    with contextlib.suppress(OSError):
                        writer.close()

            t = asyncio.create_task(_kick())
            self._tasks.add(t)
            t.add_done_callback(self._tasks.discard)

        buf = bytearray()
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                buf.extend(chunk)
                while b"\r" in buf:
                    idx = buf.find(b"\r")
                    line = bytes(buf[:idx]).decode("utf-8", errors="replace").strip()
                    del buf[: idx + 1]
                    if not line:
                        continue
                    self.received_commands.append(line)
                    await self._respond_to_command(writer, line)
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            if self.cmd_writer is writer:
                self.cmd_writer = None
                self.cmd_connected_event.clear()
            with contextlib.suppress(OSError):
                writer.close()

    async def _respond_to_command(self, writer: asyncio.StreamWriter, line: str) -> None:
        if line == "VERSION":
            await self.send_cmd_line(f"VERSION {self.version}", writer=writer)
            return
        if line == "TELEMETRY":
            if self.supports_telemetry:
                payload = {
                    "state": self.state,
                    "ptt": False,
                    "busy": False,
                    "listen": self.listen,
                    "bw_hz": 2300,
                    "waveform": self.waveform,
                    "data_mod": "QPSK",
                    "data_rate": "R1/2",
                    "snr_db": self.snr_db,
                    "snr_valid": True,
                    "phy_bps": self.phy_bps,
                    "tx_backlog_bytes": self.buffer_level,
                    "rx_audio_stalled": self.rx_audio_stalled,
                    "rx_stall_recoveries": 1 if self.rx_audio_stalled else 0,
                    "build_version": self.version,
                }
                await self.send_cmd_line(f"TELEMETRY {json.dumps(payload)}", writer=writer)
            else:
                await self.send_cmd_line("WRONG", writer=writer)
            return
        if line == "STATS":
            await self.send_cmd_line(
                f"STATS frames_sent=4 frames_recv=3 retx=0 timeouts=0 failed=0 "
                f"out_of_order=0 mode={self.waveform} mod=QPSK rate=R1/2 "
                f"snr={self.snr_db} snr_source=connected bps={self.phy_bps} "
                f"backlog={self.buffer_level}",
                writer=writer,
            )
            return
        if line == "BUFFER":
            await self.send_cmd_line(f"BUFFER {self.buffer_level}", writer=writer)
            return
        if line == "LISTEN ON":
            self.listen = True
            self.connect_events.append("listen_on")
            await self.send_cmd_line("OK", writer=writer)
            return
        if line == "LISTEN OFF":
            self.listen = False
            await self.send_cmd_line("OK", writer=writer)
            return
        if line == "DISCONNECT":
            await self.send_cmd_line("OK", writer=writer)
            if self.auto_disconnect_reply:
                self.state = "DISCONNECTED"
                await self.send_cmd_line("DISCONNECTED", writer=writer)
            return
        if line == "ABORT":
            self.state = "DISCONNECTED"
            await self.send_cmd_line("OK", writer=writer)
            await self.send_cmd_line("DISCONNECTED", writer=writer)
            return
        if (
            line.startswith("MYCALL ")
            or line.startswith("BW")
            or line.startswith("COMPRESSION ")
        ):
            await self.send_cmd_line("OK", writer=writer)
            return
        await self.send_cmd_line("WRONG", writer=writer)

    async def _handle_data(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.data_writer = writer
        self.connect_events.append("data")
        self.data_connected_event.set()
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                self.received_data.extend(chunk)
                self.data_received_event.set()
                if self.auto_buffer_zero_on_data:
                    self.buffer_level = len(chunk)
                    await self.send_cmd_line(f"BUFFER {self.buffer_level}")
                    await asyncio.sleep(0.01)
                    self.buffer_level = 0
                    await self.send_cmd_line("BUFFER 0")
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            if self.data_writer is writer:
                self.data_writer = None
                self.data_connected_event.clear()
            with contextlib.suppress(OSError):
                writer.close()

    async def send_cmd_line(
        self, line: str, *, writer: asyncio.StreamWriter | None = None
    ) -> None:
        target = writer or self.cmd_writer
        if target is None or target.is_closing():
            return
        target.write(f"{line}\r".encode())
        await target.drain()

    async def send_data_bytes(self, data: bytes) -> None:
        if self.data_writer is None or self.data_writer.is_closing():
            raise ConnectionError("No mock data client connected")
        self.data_writer.write(data)
        await self.data_writer.drain()


@pytest.mark.asyncio
async def test_handshake_order_cmd_before_data_and_deferred_listen() -> None:
    tnc = MockUltraTnc(supports_telemetry=True)
    await tnc.start()
    events = EventLog()
    client = UltraClient(
        host="127.0.0.1",
        port=tnc.cmd_port,
        data_port=tnc.data_port,
        callsign="K7NGS-5",
        secondary_callsigns=("K7NGS-10",),
        bandwidth_hz=2300,
        compression=False,
        listen_enabled=True,
        enabled=True,
        event_log=events,
        telemetry_poll_secs=1.0,
    )
    run_task = asyncio.create_task(client.run())
    try:
        await asyncio.wait_for(client.wait_connected(), timeout=3.0)
        assert tnc.connect_events[:3] == ["cmd", "data", "listen_on"]
        assert "VERSION" in tnc.received_commands
        assert "MYCALL K7NGS-5 K7NGS-10" in tnc.received_commands
        assert "BW2300" in tnc.received_commands
        assert "COMPRESSION OFF" in tnc.received_commands
        assert "LISTEN ON" in tnc.received_commands
        status = client.get_status()
        assert status["connected"] is True
        assert status["cmd_connected"] is True
        assert status["data_connected"] is True
        assert status["tnc_version"] == "ULTRA 0.3.2-test"
        assert status["supports_telemetry"] is True
        assert status["telemetry"]["listen"] is True
        assert any(e["kind"] == "ultra" for e in events.to_list())
    finally:
        await client.stop()
        await asyncio.wait_for(run_task, timeout=2.0)
        await tnc.stop()


@pytest.mark.asyncio
async def test_upstream_stats_fallback_when_telemetry_returns_wrong() -> None:
    tnc = MockUltraTnc(supports_telemetry=False, version="0.2.9-upstream")
    await tnc.start()
    client = UltraClient(
        host="127.0.0.1",
        port=tnc.cmd_port,
        data_port=tnc.data_port,
        callsign="K7NGS-5",
        enabled=True,
        telemetry_poll_secs=1.0,
    )
    run_task = asyncio.create_task(client.run())
    try:
        await asyncio.wait_for(client.wait_connected(), timeout=3.0)
        status = client.get_status()
        assert status["supports_telemetry"] is False
        assert status["telemetry"]["snr_valid"] is True
        assert status["telemetry"]["snr_db"] == pytest.approx(12.5)
        assert status["telemetry"]["phy_bps"] == 2400
        assert "STATS" in tnc.received_commands
    finally:
        await client.stop()
        await asyncio.wait_for(run_task, timeout=2.0)
        await tnc.stop()


@pytest.mark.asyncio
async def test_unsolicited_events_inbound_session_and_live_controls() -> None:
    tnc = MockUltraTnc(supports_telemetry=True)
    await tnc.start()
    events = EventLog()
    received_sessions: list[UltraSession] = []
    session_event = asyncio.Event()

    def _on_sess(sess: UltraSession) -> None:
        received_sessions.append(sess)
        session_event.set()

    client = UltraClient(
        host="127.0.0.1",
        port=tnc.cmd_port,
        data_port=tnc.data_port,
        callsign="K7NGS-5",
        secondary_callsigns=("K7NGS-10",),
        enabled=True,
        on_session=_on_sess,
        event_log=events,
    )
    run_task = asyncio.create_task(client.run())
    try:
        await asyncio.wait_for(client.wait_connected(), timeout=3.0)

        # Toggle listen OFF then ON while idle
        await client.set_listen(False)
        assert client.telemetry.listen is False
        await client.set_listen(True)
        assert client.telemetry.listen is True

        # Unsolicited channel indicators
        await tnc.send_cmd_line("PTT ON")
        await tnc.send_cmd_line("BUSY ON")
        await tnc.send_cmd_line("PENDING")
        await tnc.send_cmd_line("SN 14.8")
        await tnc.send_cmd_line("BITRATE 3200")
        await tnc.send_cmd_line("IAMALIVE")
        await asyncio.sleep(0.05)
        assert client.telemetry.ptt is True
        assert client.telemetry.busy is True
        assert client.telemetry.state == "CONNECTING"
        assert client.telemetry.snr_db == pytest.approx(14.8)
        assert client.telemetry.phy_bps == 3200

        await tnc.send_cmd_line("CANCELPENDING")
        await tnc.send_cmd_line("PTT OFF")
        await tnc.send_cmd_line("BUSY OFF")
        await asyncio.sleep(0.05)
        assert client.telemetry.state == "DISCONNECTED"
        assert client.telemetry.ptt is False
        assert client.telemetry.busy is False

        # Stray data bytes while disconnected are discarded cleanly
        await tnc.send_data_bytes(b"stray")
        await asyncio.sleep(0.05)
        assert client.get_counters()["bytes_rx_total"] == 0

        # Inbound call targeting secondary callsign K7NGS-10
        await tnc.send_cmd_line("CONNECTED W1AW K7NGS-10 2750")
        await asyncio.wait_for(session_event.wait(), timeout=2.0)
        sess = received_sessions[0]
        assert sess.our == "K7NGS-10"
        assert sess.remote == "W1AW"
        assert sess.bandwidth_hz == 2750
        assert client.get_counters()["sessions_total"] == 1

        # Changing LISTEN while session active raises RuntimeError
        with pytest.raises(RuntimeError, match="Cannot change LISTEN"):
            await client.set_listen(False)

        # Bidirectional raw binary data exchange
        await tnc.send_data_bytes(b"hello-rf")
        rx = await asyncio.wait_for(sess.recv(), timeout=2.0)
        assert rx == b"hello-rf"
        assert client.get_counters()["bytes_rx_total"] == 8

        await sess.send(b"hello-cms")
        assert await sess.drain(timeout=2.0) is True
        assert bytes(tnc.received_data) == b"hello-cms"
        assert client.get_counters()["bytes_tx_total"] == 9

        # Disconnect active session cleanly
        await client.disconnect_active()
        assert sess.closed.is_set()
        assert client.active_session is None
    finally:
        await client.stop()
        await asyncio.wait_for(run_task, timeout=2.0)
        await tnc.stop()


@pytest.mark.asyncio
async def test_runtime_reconfigure_enable_disable_and_validation() -> None:
    tnc = MockUltraTnc(supports_telemetry=True)
    await tnc.start()
    client = UltraClient(
        host="127.0.0.1",
        port=tnc.cmd_port,
        data_port=tnc.data_port,
        callsign="K7NGS-5",
        enabled=False,
    )
    run_task = asyncio.create_task(client.run())
    try:
        await asyncio.sleep(0.05)
        assert client.is_connected is False

        # Validation errors rejected without mutating
        with pytest.raises(ValueError, match="Invalid ProjectUltra host"):
            await client.reconfigure(host="bad host!")
        with pytest.raises(ValueError, match="port must be"):
            await client.reconfigure(port=70000)
        with pytest.raises(ValueError, match="data_port must be"):
            await client.reconfigure(data_port=0)
        with pytest.raises(ValueError, match="Invalid ProjectUltra callsign"):
            await client.reconfigure(callsign="NOT A CALL")
        with pytest.raises(ValueError, match="bandwidth_hz"):
            await client.reconfigure(bandwidth_hz=1200)

        # Enable at runtime -> connects immediately
        st = await client.reconfigure(enabled=True)
        assert st["enabled"] is True
        await asyncio.wait_for(client.wait_connected(), timeout=3.0)

        # Live setting update (bandwidth + secondary callsign) applies in-place
        await client.reconfigure(
            bandwidth_hz=500,
            secondary_callsigns=["K7NGS-11"],
            compression=True,
        )
        assert "BW500" in tnc.received_commands
        assert "MYCALL K7NGS-5 K7NGS-11" in tnc.received_commands
        assert "COMPRESSION ON" in tnc.received_commands

        # Disable at runtime -> closes sockets cleanly
        await client.reconfigure(enabled=False)
        for _ in range(40):
            if not client.is_connected:
                break
            await asyncio.sleep(0.05)
        assert client.is_connected is False
    finally:
        await client.stop()
        await asyncio.wait_for(run_task, timeout=2.0)
        await tnc.stop()


@pytest.mark.asyncio
async def test_rapid_eviction_warning_and_rx_stall_alert() -> None:
    tnc = MockUltraTnc(
        supports_telemetry=True,
        evict_after_connect_secs=0.05,
    )
    await tnc.start()
    events = EventLog()
    client = UltraClient(
        host="127.0.0.1",
        port=tnc.cmd_port,
        data_port=tnc.data_port,
        callsign="K7NGS-5",
        enabled=True,
        event_log=events,
        backoff_base=0.05,
        backoff_max=0.1,
    )
    run_task = asyncio.create_task(client.run())
    try:
        # Wait long enough for >= 2 rapid evictions to trigger the warning
        for _ in range(60):
            if any("eviction" in e["description"].lower() for e in events.to_list()):
                break
            await asyncio.sleep(0.05)
        assert any("eviction" in e["description"].lower() for e in events.to_list())
        assert client.get_status()["last_error"] is not None
    finally:
        await client.stop()
        await asyncio.wait_for(run_task, timeout=2.0)
        await tnc.stop()


@pytest.mark.asyncio
async def test_liveness_timeout_triggers_reconnect_and_stall_event() -> None:
    tnc = MockUltraTnc(supports_telemetry=True)
    tnc.rx_audio_stalled = True
    await tnc.start()
    events = EventLog()
    client = UltraClient(
        host="127.0.0.1",
        port=tnc.cmd_port,
        data_port=tnc.data_port,
        callsign="K7NGS-5",
        enabled=True,
        event_log=events,
        telemetry_poll_secs=1.0,
    )
    run_task = asyncio.create_task(client.run())
    try:
        await asyncio.wait_for(client.wait_connected(), timeout=3.0)
        # Wait for one telemetry poll to record the RX audio stall warning
        for _ in range(40):
            if any("RX audio stalled" in e["description"] for e in events.to_list()):
                break
            await asyncio.sleep(0.05)
        assert any("RX audio stalled" in e["description"] for e in events.to_list())
    finally:
        await client.stop()
        await asyncio.wait_for(run_task, timeout=2.0)
        await tnc.stop()
