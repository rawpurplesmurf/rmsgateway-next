"""Integration tests for ArdopClient, ArdopSession, SENDID beaconing, and ProxySession E2E."""

from __future__ import annotations

import asyncio
import contextlib
import struct
from typing import Any

import pytest

from rmsgateway.ardop.client import ArdopClient
from rmsgateway.ardop.session import ArdopSession
from rmsgateway.event_log import EventLog
from rmsgateway.interlock import SharedRigInterlock
from rmsgateway.proxy.session import ProxySession, SessionStats


class FakeArdopServer:
    """Offline mock `ardopcf` server (command + length/tag-framed data TCP)."""

    def __init__(self) -> None:
        self.cmd_port = 0
        self.data_port = 0
        self._cmd_server: asyncio.AbstractServer | None = None
        self._data_server: asyncio.AbstractServer | None = None
        self.cmd_writer: asyncio.StreamWriter | None = None
        self.data_writer: asyncio.StreamWriter | None = None

        self.state: str = "DISC"
        self.received_cmds: list[str] = []
        self.received_tx_payloads: list[bytes] = []
        self.tx_event = asyncio.Event()
        self.disconnect_event = asyncio.Event()
        self.abort_event = asyncio.Event()

    async def start(self) -> None:
        self._cmd_server = await asyncio.start_server(self._on_cmd, "127.0.0.1", 0)
        self._data_server = await asyncio.start_server(self._on_data, "127.0.0.1", 0)
        self.cmd_port = self._cmd_server.sockets[0].getsockname()[1]
        self.data_port = self._data_server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        for w in (self.cmd_writer, self.data_writer):
            if w is not None:
                with contextlib.suppress(OSError):
                    w.close()
                    await w.wait_closed()
        for srv in (self._cmd_server, self._data_server):
            if srv is not None:
                srv.close()
                await srv.wait_closed()

    async def send_cmd_line(self, line: str) -> None:
        assert self.cmd_writer is not None
        self.cmd_writer.write(f"{line}\r".encode("ascii"))
        await self.cmd_writer.drain()

    async def send_data_frame(self, tag: bytes, payload: bytes) -> None:
        assert self.data_writer is not None
        body = tag + payload
        self.data_writer.write(struct.pack(">H", len(body)) + body)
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
        parts = cmd.split(None, 1)
        verb = parts[0].upper()
        arg = parts[1] if len(parts) > 1 else ""
        if verb == "INITIALIZE":
            writer.write(b"INITIALIZE\r")
        elif verb == "VERSION":
            writer.write(b"VERSION ARDOPCF_1.0.4.1.3\r")
        elif verb == "STATE":
            writer.write(f"STATE {self.state}\r".encode("ascii"))
        elif verb == "BUFFER":
            writer.write(b"BUFFER 0\r")
        elif verb == "SENDID":
            if self.state != "DISC":
                writer.write(b"FAULT Cannot send ID when not DISC\r")
            else:
                writer.write(b"SENDID\r")
        elif verb == "DISCONNECT":
            self.disconnect_event.set()
            self.state = "DISC"
            writer.write(b"DISCONNECT NOW TRUE\rDISCONNECTED\rNEWSTATE DISC\r")
        elif verb == "ABORT":
            self.abort_event.set()
            self.state = "DISC"
            writer.write(b"ABORT\rDISCONNECTED\rNEWSTATE DISC\r")
        elif arg:
            writer.write(f"{verb} now {arg}\r".encode("ascii"))
        else:
            writer.write(f"{verb}\r".encode("ascii"))
        await writer.drain()

    async def _on_data(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.data_writer = writer
        buf = bytearray()
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    return
                buf.extend(chunk)
                while len(buf) >= 2:
                    length = (buf[0] << 8) | buf[1]
                    if len(buf) < 2 + length:
                        break
                    payload = bytes(buf[2 : 2 + length])
                    del buf[: 2 + length]
                    self.received_tx_payloads.append(payload)
                    self.tx_event.set()
                    if self.cmd_writer is not None:
                        self.cmd_writer.write(
                            f"BUFFER {len(payload)}\rBUFFER 0\r".encode("ascii")
                        )
                        await self.cmd_writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass


class FakeCmsServer:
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
            self.received.extend(await reader.readuntil(b"\r"))
            writer.write(b"Password : ")
            await writer.drain()
            self.received.extend(await reader.readuntil(b"\r"))
            writer.write(b"[WL2K-5.0-B2FWIHJM$]\r;PQ: 87654321\rCMS via K7NGS-5 >\r")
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
async def test_ardop_bootstrap_sendid_and_controls() -> None:
    srv = FakeArdopServer()
    await srv.start()
    el = EventLog()
    interlock = SharedRigInterlock()
    client = ArdopClient(
        host="127.0.0.1",
        port=srv.cmd_port,
        data_port=srv.data_port,
        callsign="K7NGS-5",
        aux_callsigns=("K7NGS-10",),
        grid_square="CN86rx",
        arq_bw="2000MAX",
        arq_timeout_secs=90,
        cwid="TRUE",
        busydet=5,
        drivelevel=90,
        frequency_hz=7_106_500,
        beacon_enabled=True,
        rig_group="ft991",
        enabled=True,
        interlock=interlock,
        event_log=el,
        liveness_poll_secs=1.0,
    )
    run_task = asyncio.create_task(client.run())
    try:
        await asyncio.wait_for(client.wait_connected(), timeout=3.0)
        assert client.telemetry.tnc_version == "ARDOPCF_1.0.4.1.3"
        assert "INITIALIZE" in srv.received_cmds
        assert "PROTOCOLMODE ARQ" in srv.received_cmds
        assert "MYCALL K7NGS-5" in srv.received_cmds
        assert "MYAUX K7NGS-10" in srv.received_cmds
        assert "GRIDSQUARE CN86RX" in srv.received_cmds
        assert "ARQBW 2000MAX" in srv.received_cmds
        assert "ARQTIMEOUT 90" in srv.received_cmds
        assert "CWID TRUE" in srv.received_cmds
        assert "BUSYDET 5" in srv.received_cmds
        assert "DRIVELEVEL 90" in srv.received_cmds
        assert "LISTEN TRUE" in srv.received_cmds

        # 1. Manual SENDID when DISC and clear
        ok, detail = await client.send_id_now(trigger="manual")
        assert ok is True
        assert "SENDID K7NGS-5" in detail
        assert "SENDID" in srv.received_cmds
        assert client.get_counters()["beacons_tx_total"] == 1

        # 2. SENDID gated by BUSY, non-DISC state, and SharedRigInterlock
        await srv.send_cmd_line("BUSY TRUE")
        await asyncio.sleep(0.05)
        ok_busy, reason = await client.send_id_now()
        assert ok_busy is False
        assert "busy" in reason.lower()
        await srv.send_cmd_line("BUSY FALSE")
        await asyncio.sleep(0.05)

        await srv.send_cmd_line("NEWSTATE ISS")
        await asyncio.sleep(0.05)
        ok_st, reason_st = await client.send_id_now()
        assert ok_st is False
        assert "DISC" in reason_st
        await srv.send_cmd_line("NEWSTATE DISC")
        await asyncio.sleep(0.05)

        interlock.acquire_session("ft991", "mercury")
        ok_il, reason_il = await client.send_id_now()
        assert ok_il is False
        assert "ft991" in reason_il
        interlock.release_session("ft991", "mercury")

        # 3. Unsolicited IDF data frame, INPUTPEAKS, STATUS, REJECTEDBUSY, PTT
        await srv.send_data_frame(b"IDF", b"W1AW:[FN31pr]")
        await srv.send_cmd_line("INPUTPEAKS -12000 12500")
        await srv.send_cmd_line("STATUS Connected to W1AW")
        await srv.send_cmd_line("REJECTEDBUSY W1AW")
        await srv.send_cmd_line("PTT TRUE")
        await asyncio.sleep(0.05)
        st = client.get_status()
        assert st["telemetry"]["last_id_frame"] == "W1AW:[FN31pr]"
        assert st["telemetry"]["input_peak_min"] == -12000
        assert st["telemetry"]["input_peak_max"] == 12500
        assert st["telemetry"]["last_status"] == "Connected to W1AW"
        assert st["telemetry"]["ptt"] is True
        await srv.send_cmd_line("PTT FALSE")

        # 4. Live LISTEN toggle and reconfigure
        await client.set_listen(False)
        assert "LISTEN FALSE" in srv.received_cmds
        updated = await client.reconfigure(
            arq_bw="500MAX", cwid="ONOFF", busydet=3, listen_enabled=True, clear_drivelevel=True
        )
        assert updated["arq_bw"] == "500MAX"
        assert updated["drivelevel"] is None
        assert "ARQBW 500MAX" in srv.received_cmds
        assert "CWID ONOFF" in srv.received_cmds
        assert "BUSYDET 3" in srv.received_cmds

        # 5. Validation errors
        with pytest.raises(ValueError):
            await client.reconfigure(arq_bw="999MAX")
        with pytest.raises(ValueError):
            await client.reconfigure(cwid="BAD")
        with pytest.raises(ValueError):
            await client.reconfigure(busydet=99)
        with pytest.raises(ValueError):
            await client.reconfigure(grid_square="ZZ99")
    finally:
        await client.stop()
        await asyncio.wait_for(run_task, timeout=3.0)
        await srv.stop()


@pytest.mark.asyncio
async def test_ardop_proxy_session_e2e_target_pairing_and_disconnect() -> None:
    srv = FakeArdopServer()
    cms = FakeCmsServer()
    await srv.start()
    await cms.start()

    sessions_seen: list[ArdopSession] = []
    stats_list: list[SessionStats] = []
    proxy_done = asyncio.Event()
    tasks: list[asyncio.Task[Any]] = []

    def _on_sess(sess: ArdopSession) -> None:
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

    client = ArdopClient(
        host="127.0.0.1",
        port=srv.cmd_port,
        data_port=srv.data_port,
        callsign="K7NGS-5",
        aux_callsigns=("K7NGS-10",),
        enabled=True,
        on_session=_on_sess,
    )
    run_task = asyncio.create_task(client.run())
    try:
        await asyncio.wait_for(client.wait_connected(), timeout=3.0)
        # ARDOP emits TARGET <our_call> followed by 2-arg CONNECTED <remote> <bw>
        await srv.send_cmd_line("PENDING")
        await srv.send_cmd_line("TARGET K7NGS-10")
        await srv.send_cmd_line("CONNECTED W1AW-2 500")

        await asyncio.wait_for(srv.tx_event.wait(), timeout=3.0)
        assert len(sessions_seen) == 1
        assert sessions_seen[0].our == "K7NGS-10"
        assert sessions_seen[0].remote == "W1AW-2"
        assert sessions_seen[0].remote_call == "W1AW"
        assert sessions_seen[0].bandwidth_hz == 500
        tx_all = b"".join(srv.received_tx_payloads)
        assert b"*** K7NGS-10 Connected to CMS" in tx_all

        await srv.send_data_frame(b"ARQ", b";FW: W1AW\rFQ\r")
        await asyncio.wait_for(proxy_done.wait(), timeout=5.0)
        await asyncio.gather(*tasks)

        assert len(stats_list) == 1
        assert stats_list[0].transport == "ardop"
        assert stats_list[0].bandwidth_hz == 500
        assert stats_list[0].status == "closed"
        assert b"W1AW\r" in cms.received
        assert b"CMSTelnet\r" in cms.received
    finally:
        await client.stop()
        await asyncio.wait_for(run_task, timeout=3.0)
        await cms.stop()
        await srv.stop()


@pytest.mark.asyncio
async def test_ardop_session_buffer_poll_and_abort() -> None:
    srv = FakeArdopServer()
    await srv.start()
    client = ArdopClient(
        host="127.0.0.1",
        port=srv.cmd_port,
        data_port=srv.data_port,
        callsign="K7NGS-5",
        enabled=True,
    )
    run_task = asyncio.create_task(client.run())
    try:
        await asyncio.wait_for(client.wait_connected(), timeout=3.0)
        sess = ArdopSession(
            client,
            "K7NGS-5",
            "W1AW",
            bandwidth_hz=2000,
            buffer_poll_delay_secs=0.1,
            disconnect_wait_secs=0.5,
        )
        client._active_session = sess
        assert sess.transport_name == "ardop"
        assert sess.coalesce_bytes == 2048

        # Simulate send where BUFFER poll resolves drain
        sess._has_unconfirmed_tx = True
        sess._tx_drained.clear()
        assert await sess.drain(timeout=1.5) is True
        assert "BUFFER" in srv.received_cmds

        await client.abort_active()
        assert srv.abort_event.is_set()
        assert sess.closed.is_set()
    finally:
        await client.stop()
        await asyncio.wait_for(run_task, timeout=3.0)
        await srv.stop()
