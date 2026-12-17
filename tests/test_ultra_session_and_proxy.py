"""End-to-end tests for UltraSession, ProxySession over ProjectUltra, and dual-transport Gateway."""

from __future__ import annotations

import asyncio
import contextlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from rmsgateway.config import (
    CmsConfig,
    Config,
    DirewolfConfig,
    GatewayConfig,
    UltraConfig,
    WebConfig,
)
from rmsgateway.main import Gateway
from rmsgateway.proxy.session import ProxySession, SessionStats
from rmsgateway.transport import RFSession
from rmsgateway.ultra.client import UltraClient
from rmsgateway.ultra.session import UltraSession
from tests.test_ultra_client import MockUltraTnc


class MockWinlinkCms:
    """Minimal loopback Winlink CMS server for end-to-end B2F proxy verification."""

    def __init__(self) -> None:
        self.server: asyncio.Server | None = None
        self.port: int = 0
        self.received_chunks: bytearray = bytearray()
        self.binary_payload_sent: bytes = b"\x01\x02\x00\xff\xfeB2F-BINARY-BLOCK\x04"

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        assert self.server.sockets
        self.port = int(self.server.sockets[0].getsockname()[1])

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            # 1. CMS login challenge
            writer.write(b"Callsign :\r")
            await writer.drain()
            call_line = await asyncio.wait_for(reader.readuntil(b"\r"), timeout=3.0)
            self.received_chunks.extend(call_line)

            writer.write(b"Password :\r")
            await writer.drain()
            pw_line = await asyncio.wait_for(reader.readuntil(b"\r"), timeout=3.0)
            self.received_chunks.extend(pw_line)

            # 2. Send CMS greeting + B2F SID + binary block once RF client says FF
            writer.write(b"[WL2K-5.0-B2FWIHJM$]\r;PQ: 12345678\rCMS >\r")
            await writer.drain()

            client_banner = await asyncio.wait_for(reader.readuntil(b"\r"), timeout=3.0)
            self.received_chunks.extend(client_banner)

            # Echo binary B2F block back to RF client and wait for FQ
            writer.write(self.binary_payload_sent)
            await writer.drain()

            fq = await asyncio.wait_for(reader.readuntil(b"\r"), timeout=3.0)
            self.received_chunks.extend(fq)
        except (asyncio.CancelledError, asyncio.IncompleteReadError, TimeoutError):
            pass
        finally:
            with contextlib.suppress(OSError):
                writer.close()
                await writer.wait_closed()


class TestUltraSessionUnit:
    @pytest.mark.asyncio
    async def test_protocol_conformance_and_fallback_buffer_poll(self) -> None:
        fake_client = MagicMock()
        fake_client.send_data = AsyncMock()
        fake_client.query_buffer = AsyncMock(return_value=0)
        fake_client.send_disconnect = AsyncMock(return_value=True)
        fake_client.send_abort = AsyncMock(return_value=True)
        fake_client.release_session = MagicMock()

        sess = UltraSession(
            ultra_client=fake_client,
            our_call="k7ngs-5",
            remote_call="w1aw-1",
            bandwidth_hz=2300,
            buffer_poll_delay_secs=0.05,
            disconnect_wait_secs=0.1,
        )
        assert isinstance(sess, RFSession)
        assert sess.transport_name == "projectultra"
        assert sess.our == "K7NGS-5"
        assert sess.remote == "W1AW-1"
        assert sess.remote_call == "W1AW"
        assert sess.coalesce_bytes == 4096

        # Send without any unsolicited BUFFER event -> drain polls BUFFER and returns True
        await sess.send(b"hello")
        assert await sess.drain(timeout=1.0) is True
        fake_client.query_buffer.assert_awaited()

        # Unsolicited BUFFER 0 (when non-zero BUFFER was rate-limited by ultra_tnc)
        # must also immediately unblock drain() without hanging.
        await sess.send(b"fast-burst")
        sess.on_buffer_level(0)
        assert await sess.drain(timeout=0.5) is True

        # Close when remote never sends DISCONNECTED -> falls back to ABORT
        await sess.close(drain=False)
        fake_client.send_disconnect.assert_awaited_once()
        fake_client.send_abort.assert_awaited_once()
        fake_client.release_session.assert_called_once_with(sess)
        assert sess.closed.is_set()

    @pytest.mark.asyncio
    async def test_drain_timeout_and_abort_close(self) -> None:
        fake_client = MagicMock()
        fake_client.send_data = AsyncMock()
        fake_client.query_buffer = AsyncMock(return_value=512)
        fake_client.send_abort = AsyncMock(return_value=True)
        fake_client.release_session = MagicMock()

        sess = UltraSession(
            ultra_client=fake_client,
            our_call="K7NGS-5",
            remote_call="W1AW",
            buffer_poll_delay_secs=0.03,
        )
        await sess.send(b"x" * 512)
        sess.on_buffer_level(512)
        assert await sess.drain(timeout=0.08) is False

        await sess.close(drain=False, abort=True)
        fake_client.send_abort.assert_awaited_once()
        assert sess.closed.is_set()


@pytest.mark.asyncio
async def test_end_to_end_b2f_proxy_over_projectultra() -> None:
    tnc = MockUltraTnc(supports_telemetry=True, auto_buffer_zero_on_data=True)
    cms = MockWinlinkCms()
    await tnc.start()
    await cms.start()

    stats_list: list[SessionStats] = []
    proxy_done = asyncio.Event()
    active_tasks: list[asyncio.Task[None]] = []

    def _on_session(sess: UltraSession) -> None:
        # Shorten peer-disconnect wait in unit test so gateway-initiated DISCONNECT runs fast
        sess._peer_disc_wait_secs = 0.25

        async def _drive() -> None:
            proxy = ProxySession(
                ax25_session=sess,
                cms_host="127.0.0.1",
                cms_port=cms.port,
                gateway_callsign=sess.our,
                stats_registry=stats_list,
            )
            async with asyncio.TaskGroup() as tg:
                tg.create_task(sess.run())
                tg.create_task(proxy.run())
            proxy_done.set()

        active_tasks.append(asyncio.create_task(_drive()))

    client = UltraClient(
        host="127.0.0.1",
        port=tnc.cmd_port,
        data_port=tnc.data_port,
        callsign="K7NGS-5",
        enabled=True,
        on_session=_on_session,
    )
    client_task = asyncio.create_task(client.run())
    try:
        await asyncio.wait_for(client.wait_connected(), timeout=3.0)

        # Simulate inbound RF peer connecting over ProjectUltra
        await tnc.send_cmd_line("CONNECTED W1AW K7NGS-5 2300")
        await tnc.send_cmd_line("SN 11.4")
        await tnc.send_cmd_line("BITRATE 2600")

        # Wait for CMS greeting to arrive on ultra_tnc data socket
        for _ in range(60):
            if b"CMS >\r" in tnc.received_data:
                break
            await asyncio.sleep(0.05)
        assert b"[WL2K-5.0-B2FWIHJM$]" in tnc.received_data
        assert b"CMS >\r" in tnc.received_data

        # RF client sends B2F proposal line and receives raw binary block untouched
        await tnc.send_data_bytes(b"[Pat-0.16.0-B2FHM$]\r")
        for _ in range(60):
            if cms.binary_payload_sent in tnc.received_data:
                break
            await asyncio.sleep(0.05)
        assert cms.binary_payload_sent in tnc.received_data

        # RF client finishes with FQ\r; CMS closes -> ProxySession drains and disconnects cleanly
        await tnc.send_data_bytes(b"FQ\r")
        await asyncio.wait_for(proxy_done.wait(), timeout=5.0)
        await asyncio.gather(*active_tasks)

        assert len(stats_list) == 1
        st = stats_list[0]
        assert st.remote_callsign == "W1AW"
        assert st.transport == "projectultra"
        assert st.bandwidth_hz == 2300
        assert st.status == "closed"
        assert st.bytes_rf_to_cms > 0
        assert st.bytes_cms_to_rf >= len(cms.binary_payload_sent)
        assert b"W1AW\r" in cms.received_chunks
        assert b"CMSTelnet\r" in cms.received_chunks
    finally:
        await client.stop()
        await asyncio.wait_for(client_task, timeout=2.0)
        await cms.stop()
        await tnc.stop()


@pytest.mark.asyncio
async def test_gateway_dual_transport_ultra_session_skips_vhf_beacon() -> None:
    cfg = Config(
        gateway=GatewayConfig(
            callsign="K7NGS-5",
            cms_password="secret",
            grid_square="CN86RX",
            frequency_hz=144_930_000,
            baud_rate=1200,
            power_watts=10,
            antenna_height_ft=20,
            antenna_gain_db=5,
            antenna_direction=0,
        ),
        direwolf=DirewolfConfig(host="127.0.0.1", port=8011, enabled=False),
        cms=CmsConfig(
            host="127.0.0.1",
            port=8772,
            api_host="api.winlink.org",
            api_port=80,
            api_key="",
            cms_callsign="K7NGS",
            channel_report_enabled=False,
        ),
        web=WebConfig(host="127.0.0.1", port=0),
        ultra=UltraConfig(
            enabled=True,
            host="127.0.0.1",
            port=8950,
            callsign="K7NGS-5",
            bandwidth_hz=2300,
        ),
    )
    gw = Gateway(cfg)
    gw.station_id.identify_now = AsyncMock()
    gw.kiss.run = AsyncMock()
    gw.kiss.stop = AsyncMock()
    gw.ultra.stop = AsyncMock()
    gw.channel_reporter.stop = AsyncMock()
    gw.station_id.stop = AsyncMock()

    sess = UltraSession(ultra_client=gw.ultra, our_call="K7NGS-5", remote_call="W1AW")
    sess.run = AsyncMock()  # type: ignore[method-assign]

    with patch("rmsgateway.main.ProxySession") as mock_proxy_cls:
        mock_proxy = MagicMock()
        mock_proxy.run = AsyncMock()
        mock_proxy_cls.return_value = mock_proxy
        await gw._run_ultra_session("ultra:W1AW", sess)

    # ProjectUltra sessions must NOT fire the Direwolf VHF AX.25 station ID beacon
    gw.station_id.identify_now.assert_not_awaited()
    assert "ultra:W1AW" not in gw._ultra_sessions

    # Gateway.stop() closes active ultra sessions and stops ultra client
    mock_ultra_sess = MagicMock()
    mock_ultra_sess.close = AsyncMock()
    gw._ultra_sessions["ultra:W1AW"] = mock_ultra_sess
    await gw.stop()
    mock_ultra_sess.close.assert_awaited_once()
    gw.ultra.stop.assert_awaited_once()


def test_on_ultra_session_sync_handles_closed_or_missing_loop() -> None:
    cfg = Config(
        gateway=GatewayConfig(
            callsign="K7NGS-5",
            cms_password="secret",
            grid_square="CN86RX",
            frequency_hz=144_930_000,
            baud_rate=1200,
            power_watts=10,
            antenna_height_ft=20,
            antenna_gain_db=5,
            antenna_direction=0,
        ),
        direwolf=DirewolfConfig(host="127.0.0.1", port=8011, enabled=False),
        cms=CmsConfig(
            host="127.0.0.1",
            port=8772,
            api_host="api.winlink.org",
            api_port=80,
            api_key="",
            cms_callsign="K7NGS",
            channel_report_enabled=False,
        ),
        web=WebConfig(host="127.0.0.1", port=0),
        ultra=UltraConfig(enabled=True, host="127.0.0.1", port=8950, callsign="K7NGS-5"),
    )
    gw = Gateway(cfg)

    # No running loop -> disconnects session safely without raising
    s1 = UltraSession(ultra_client=gw.ultra, our_call="K7NGS-5", remote_call="W1AW")
    gw._on_ultra_session_sync(s1)
    assert s1.closed.is_set()

    # Closed loop -> disconnects session safely without raising
    closed_loop = MagicMock()
    closed_loop.is_closed.return_value = True
    gw._loop = closed_loop
    s2 = UltraSession(ultra_client=gw.ultra, our_call="K7NGS-5", remote_call="K1ABC")
    gw._on_ultra_session_sync(s2)
    assert s2.closed.is_set()

    # call_soon_threadsafe raises RuntimeError -> disconnects session safely
    broken_loop = MagicMock()
    broken_loop.is_closed.return_value = False
    broken_loop.call_soon_threadsafe.side_effect = RuntimeError("loop shutting down")
    gw._loop = broken_loop
    s3 = UltraSession(ultra_client=gw.ultra, our_call="K7NGS-5", remote_call="VE7DIE")
    gw._on_ultra_session_sync(s3)
    assert s3.closed.is_set()
