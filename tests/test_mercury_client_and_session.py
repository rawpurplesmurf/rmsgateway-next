"""Integration tests for MercuryClient, MercurySession, RF beaconing, and ProxySession E2E."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

import pytest

from rmsgateway.event_log import EventLog
from rmsgateway.interlock import SharedRigInterlock
from rmsgateway.mercury import (
    GW_BEACON_SVC_RMS,
    KISS_CMD_MODEM_FRAME,
    KISS_FEND,
    decode_gateway_beacon_frame,
    kiss_unescape,
)
from rmsgateway.mercury.client import MercuryClient
from rmsgateway.mercury.session import MercurySession
from rmsgateway.proxy.session import ProxySession, SessionStats


class FakeMercuryServer:
    """Offline mock Rhizomatica Mercury server (control + data + broadcast KISS TCP)."""

    def __init__(self, *, two_line_version: bool = True, support_cwid: bool = True) -> None:
        self.two_line_version = two_line_version
        self.support_cwid = support_cwid
        self.cmd_port = 0
        self.data_port = 0
        self.bcast_port = 0
        self._cmd_server: asyncio.AbstractServer | None = None
        self._data_server: asyncio.AbstractServer | None = None
        self._bcast_server: asyncio.AbstractServer | None = None

        self.cmd_writer: asyncio.StreamWriter | None = None
        self.data_writer: asyncio.StreamWriter | None = None
        self.received_cmds: list[str] = []
        self.received_data: bytearray = bytearray()
        self.received_bcast_frames: list[bytes] = []
        self.bcast_event = asyncio.Event()
        self.data_event = asyncio.Event()
        self.disconnect_event = asyncio.Event()
        self.abort_event = asyncio.Event()

    async def start(self) -> None:
        self._cmd_server = await asyncio.start_server(self._on_cmd, "127.0.0.1", 0)
        self._data_server = await asyncio.start_server(self._on_data, "127.0.0.1", 0)
        self._bcast_server = await asyncio.start_server(self._on_bcast, "127.0.0.1", 0)
        self.cmd_port = self._cmd_server.sockets[0].getsockname()[1]
        self.data_port = self._data_server.sockets[0].getsockname()[1]
        self.bcast_port = self._bcast_server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        for w in (self.cmd_writer, self.data_writer):
            if w is not None:
                with contextlib.suppress(OSError):
                    w.close()
                    await w.wait_closed()
        for srv in (self._cmd_server, self._data_server, self._bcast_server):
            if srv is not None:
                srv.close()
                await srv.wait_closed()

    async def send_cmd_line(self, line: str) -> None:
        assert self.cmd_writer is not None
        self.cmd_writer.write(f"{line}\r".encode("ascii"))
        await self.cmd_writer.drain()

    async def send_data_bytes(self, payload: bytes) -> None:
        assert self.data_writer is not None
        self.data_writer.write(payload)
        await self.data_writer.drain()

    async def _on_cmd(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.cmd_writer = writer
        buf = bytearray()
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    return
                buf.extend(chunk)
                while b"\r" in buf:
                    idx = buf.find(b"\r")
                    line = bytes(buf[:idx]).decode("ascii", errors="replace").strip()
                    del buf[: idx + 1]
                    if not line:
                        continue
                    self.received_cmds.append(line)
                    await self._reply(writer, line)
        except (ConnectionError, asyncio.CancelledError):
            pass

    async def _reply(self, writer: asyncio.StreamWriter, cmd: str) -> None:
        upper = cmd.upper()
        if upper == "VERSION":
            if self.two_line_version:
                writer.write(
                    b"VARA version 4.9.0 registered\r"
                    b"VERSION MERCURY HF v4.9.0 (Mercury v1.9.28)\r"
                )
            else:
                writer.write(b"VARA version 4.8.0 registered\r")
        elif upper.startswith("MYCALL "):
            calls = cmd.split()[1:]
            writer.write(b"OK\r")
            for c in calls:
                writer.write(f"REGISTERED {c}\r".encode("ascii"))
        elif upper.startswith("CWID"):
            if self.support_cwid:
                writer.write(b"OK\r")
            else:
                writer.write(b"WRONG\r")
        elif upper == "DISCONNECT":
            self.disconnect_event.set()
            writer.write(b"OK\r")
            writer.write(b"DISCONNECTED\r")
        elif upper == "ABORT":
            self.abort_event.set()
            writer.write(b"OK\r")
            writer.write(b"DISCONNECTED\r")
        else:
            writer.write(b"OK\r")
        await writer.drain()

    async def _on_data(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.data_writer = writer
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    return
                self.received_data.extend(chunk)
                self.data_event.set()
                # Simulate honest ARQ transmit & ACK drain
                if self.cmd_writer is not None:
                    self.cmd_writer.write(f"BUFFER {len(chunk)}\rBUFFER 0\r".encode("ascii"))
                    await self.cmd_writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass

    async def _on_bcast(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        buf = bytearray()
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                buf.extend(chunk)
        finally:
            if buf:
                self.received_bcast_frames.append(bytes(buf))
                self.bcast_event.set()
            with contextlib.suppress(OSError):
                writer.close()
                await writer.wait_closed()


class FakeCmsServer:
    """Minimal Winlink CMS Telnet mock for E2E Mercury/ARDOP ProxySession testing."""

    def __init__(self) -> None:
        self.port = 0
        self._server: asyncio.AbstractServer | None = None
        self.received: bytearray = bytearray()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            writer.write(b"Callsign : ")
            await writer.drain()
            call_line = await reader.readuntil(b"\r")
            self.received.extend(call_line)
            writer.write(b"Password : ")
            await writer.drain()
            pw_line = await reader.readuntil(b"\r")
            self.received.extend(pw_line)
            writer.write(b"[WL2K-5.0-B2FWIHJM$]\r;PQ: 12345678\rCMS via K7NGS-5 >\r")
            await writer.drain()
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    return
                self.received.extend(chunk)
                if b"FQ" in chunk:
                    writer.write(b"FQ\r")
                    await writer.drain()
                    return
        finally:
            with contextlib.suppress(OSError):
                writer.close()
                await writer.wait_closed()


@pytest.mark.asyncio
async def test_mercury_bootstrap_beacons_and_controls() -> None:
    srv = FakeMercuryServer(two_line_version=True, support_cwid=True)
    await srv.start()
    el = EventLog()
    interlock = SharedRigInterlock()
    client = MercuryClient(
        host="127.0.0.1",
        port=srv.cmd_port,
        data_port=srv.data_port,
        bcast_port=srv.bcast_port,
        callsign="K7NGS-5",
        secondary_callsigns=("K7NGS-10",),
        bandwidth_hz=2300,
        cwid=True,
        busy_detect=True,
        frequency_hz=7_103_500,
        grid_square="CN86rx",
        beacon_enabled=True,
        beacon_mode="station",
        rig_group="ft991",
        enabled=True,
        interlock=interlock,
        event_log=el,
    )
    run_task = asyncio.create_task(client.run())
    try:
        await asyncio.wait_for(client.wait_connected(), timeout=3.0)
        assert "1.9.28" in client.telemetry.tnc_version
        assert "VARA version 4.9.0" in client.telemetry.vara_compat_version
        assert "MYCALL K7NGS-5 K7NGS-10" in srv.received_cmds
        assert "BW2300" in srv.received_cmds
        assert "CWID ON" in srv.received_cmds
        assert "BUSYDETECT ON" in srv.received_cmds
        assert "LISTEN ON" in srv.received_cmds
        assert client._supports_cwid is True

        # 1. Host-driven STATION LAYOUT=2 RF beacon over Broadcast KISS
        ok, detail = await client.send_beacon_now(trigger="manual")
        assert ok is True
        assert "STATION L2" in detail
        await asyncio.wait_for(srv.bcast_event.wait(), timeout=2.0)
        kiss_raw = srv.received_bcast_frames[0]
        assert kiss_raw[0] == KISS_FEND
        assert kiss_raw[1] == KISS_CMD_MODEM_FRAME
        assert kiss_raw[-1] == KISS_FEND
        decoded = decode_gateway_beacon_frame(kiss_unescape(kiss_raw[2:-1]))
        assert decoded["callsign"] == "K7NGS-5"
        assert decoded["dial_freq_hz"] == 7_102_000
        assert decoded["grid_square"] == "CN86"
        assert decoded["bandwidth_hz"] == 2300
        assert decoded["service_code"] == GW_BEACON_SVC_RMS
        assert client.get_counters()["beacons_tx_total"] == 1

        # 2. CQFRAME beacon mode override
        ok_cq, _ = await client.send_beacon_now(trigger="manual", mode_override="cqframe")
        assert ok_cq is True
        assert "CQFRAME K7NGS-5 2300" in srv.received_cmds
        assert client.get_counters()["beacons_tx_total"] == 2

        # 3. Native and off modes skip host transmission cleanly
        ok_nat, msg_nat = await client.send_beacon_now(mode_override="native")
        assert ok_nat is False
        assert "native" in msg_nat.lower()
        ok_off, _ = await client.send_beacon_now(mode_override="off")
        assert ok_off is False

        # 4. Channel busy / PTT / SharedRigInterlock gate RF beacons
        await srv.send_cmd_line("BUSY ON")
        await asyncio.sleep(0.05)
        ok_busy, reason = await client.send_beacon_now()
        assert ok_busy is False
        assert "busy" in reason.lower()
        await srv.send_cmd_line("BUSY OFF")
        await asyncio.sleep(0.05)

        interlock.acquire_session("ft991", "ardop")
        ok_il, reason_il = await client.send_beacon_now()
        assert ok_il is False
        assert "ft991" in reason_il
        interlock.release_session("ft991", "ardop")

        # 5. Live LISTEN toggle, IDSENT/IDHEARD, PTT, SN, BITRATE, ENCRYPTED
        await client.set_listen(False)
        assert "LISTEN OFF" in srv.received_cmds
        await srv.send_cmd_line("PTT ON")
        await srv.send_cmd_line("IDSENT K7NGS-5")
        await srv.send_cmd_line("IDHEARD W1AW 7.5")
        await srv.send_cmd_line("SN 11.4")
        await srv.send_cmd_line("BITRATE (16) 450 BPS")
        await srv.send_cmd_line("ENCRYPTED LINK")
        await asyncio.sleep(0.05)
        st = client.get_status()
        assert st["telemetry"]["ptt"] is True
        assert st["telemetry"]["last_id_sent"] == "K7NGS-5"
        assert st["telemetry"]["last_id_heard"] == "W1AW 7.5"
        assert st["telemetry"]["snr_db"] == pytest.approx(11.4)
        assert st["telemetry"]["waveform"] == "DATAC16"
        assert st["telemetry"]["bitrate_bps"] == 450
        assert st["telemetry"]["encrypted"] is True
        await srv.send_cmd_line("PTT OFF")
        await srv.send_cmd_line("UNENCRYPTED LINK")

        # 6. Live reconfigure without endpoint change applies TNC settings live
        updated = await client.reconfigure(bandwidth_hz=500, listen_enabled=True, cwid=False)
        assert updated["bandwidth_hz"] == 500
        assert "BW500" in srv.received_cmds
        assert "CWID OFF" in srv.received_cmds
        assert "LISTEN ON" in srv.received_cmds

        # 7. Validation errors
        with pytest.raises(ValueError):
            await client.reconfigure(bandwidth_hz=999)
        with pytest.raises(ValueError):
            await client.reconfigure(beacon_mode="bogus")
        with pytest.raises(ValueError):
            await client.reconfigure(callsign="BAD CALL!")
        with pytest.raises(ValueError):
            await client.reconfigure(service_code="BAD CODE!")
    finally:
        await client.stop()
        await asyncio.wait_for(run_task, timeout=3.0)
        await srv.stop()


@pytest.mark.asyncio
async def test_mercury_proxy_session_e2e_and_legacy_1_line_version() -> None:
    srv = FakeMercuryServer(two_line_version=False, support_cwid=False)
    cms = FakeCmsServer()
    await srv.start()
    await cms.start()

    sessions_seen: list[MercurySession] = []
    stats_list: list[SessionStats] = []
    proxy_done = asyncio.Event()
    tasks: list[asyncio.Task[Any]] = []

    def _on_sess(sess: MercurySession) -> None:
        sess._peer_disc_wait_secs = 0.2
        sessions_seen.append(sess)
        proxy = ProxySession(
            ax25_session=sess,
            cms_host="127.0.0.1",
            cms_port=cms.port,
            gateway_callsign=sess.our,
            stats_registry=stats_list,
        )

        async def _drive() -> None:
            await proxy.run()
            proxy_done.set()

        tasks.append(asyncio.create_task(_drive()))

    client = MercuryClient(
        host="127.0.0.1",
        port=srv.cmd_port,
        data_port=srv.data_port,
        bcast_port=srv.bcast_port,
        callsign="K7NGS-5",
        enabled=True,
        on_session=_on_sess,
    )
    run_task = asyncio.create_task(client.run())
    try:
        await asyncio.wait_for(client.wait_connected(), timeout=4.0)
        assert client._supports_cwid is False
        assert "VARA version 4.8.0" in client.telemetry.tnc_version

        await srv.send_cmd_line("PENDING")
        await srv.send_cmd_line("CONNECTED W1AW-1 K7NGS-5 2300")
        await asyncio.wait_for(srv.data_event.wait(), timeout=3.0)
        assert len(sessions_seen) == 1
        assert b"Connected to CMS" in srv.received_data
        assert b"[WL2K-5.0-B2FWIHJM$]" in srv.received_data

        # Simulate B2F exchange + clean disconnect
        await srv.send_data_bytes(b";FW: W1AW\rFQ\r")
        await asyncio.wait_for(proxy_done.wait(), timeout=5.0)
        await asyncio.gather(*tasks)

        assert len(stats_list) == 1
        assert stats_list[0].transport == "mercury"
        assert stats_list[0].remote_callsign == "W1AW-1"
        assert stats_list[0].status == "closed"
        assert b"W1AW\r" in cms.received
        assert b"CMSTelnet\r" in cms.received
    finally:
        await client.stop()
        await asyncio.wait_for(run_task, timeout=3.0)
        await cms.stop()
        await srv.stop()


@pytest.mark.asyncio
async def test_mercury_session_drain_and_abort() -> None:
    srv = FakeMercuryServer()
    await srv.start()
    client = MercuryClient(
        host="127.0.0.1",
        port=srv.cmd_port,
        data_port=srv.data_port,
        bcast_port=srv.bcast_port,
        callsign="K7NGS-5",
        enabled=True,
    )
    run_task = asyncio.create_task(client.run())
    try:
        await asyncio.wait_for(client.wait_connected(), timeout=3.0)
        sess = MercurySession(client, "K7NGS-5", "W1AW", bandwidth_hz=500, disconnect_wait_secs=0.5)
        client._active_session = sess
        assert sess.transport_name == "mercury"
        assert sess.coalesce_bytes == 4096
        assert sess.drain_timeout_secs == 120.0
        assert sess.peer_disc_wait_secs == 10.0

        await sess.send(b"hello")
        drained = await sess.drain(timeout=2.0)
        assert drained is True

        await client.abort_active()
        assert srv.abort_event.is_set()
        assert sess.closed.is_set()
    finally:
        await client.stop()
        await asyncio.wait_for(run_task, timeout=3.0)
        await srv.stop()
