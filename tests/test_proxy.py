"""Tests for proxy/session.py — transparent Winlink CMS proxy session."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from rmsgateway.ax25.session import AX25Session
from rmsgateway.kiss.client import KissClient
from rmsgateway.proxy.session import (
    CMS_CONNECT_TIMEOUT,
    CMS_LOGIN_TIMEOUT,
    CMS_TELNET_PASSWORD,
    INACTIVITY_TIMEOUT,
    MAX_LOGIN_BUF,
    ProxySession,
    SessionStats,
    _b2f_crc,
    _cms_accepted_upload,
    _log_preview,
)

# ── Helpers ────────────────────────────────────────────────────────────────────


def _make_ax25_session(callsign: str = "W1AW") -> AX25Session:
    """Create a real AX25Session initialized via __init__ with mocked I/O methods."""
    kiss = KissClient(host="127.0.0.1", port=8011)
    kiss.send = AsyncMock()  # type: ignore[method-assign]

    parts = callsign.split("-")
    sess = AX25Session(
        kiss_client=kiss,
        our_call="N0CALL",
        our_ssid=0,
        remote_call=parts[0].upper(),
        remote_ssid=int(parts[1]) if len(parts) > 1 else 0,
    )
    sess.send = AsyncMock()  # type: ignore[method-assign]
    sess.drain = AsyncMock(return_value=True)  # type: ignore[method-assign]
    sess.pause_t1 = MagicMock()  # type: ignore[method-assign]
    sess.resume_t1 = MagicMock()  # type: ignore[method-assign]
    sess.close = AsyncMock(side_effect=lambda *a, **kw: sess.closed.set())  # type: ignore[method-assign]
    return sess


def _make_proxy(
    callsign: str = "W1AW",
    cms_host: str = "127.0.0.1",
    cms_port: int = 8772,
    gateway_callsign: str = "N0CALL-5",
) -> ProxySession:
    """Create a ProxySession wired to a test AX25Session."""
    ax25 = _make_ax25_session(callsign)
    return ProxySession(
        ax25_session=ax25,
        cms_host=cms_host,
        cms_port=cms_port,
        gateway_callsign=gateway_callsign,
    )


@contextlib.asynccontextmanager
async def _mock_cms_server(
    handler: Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]],
):
    """Start an ephemeral localhost TCP server simulating cms.winlink.org:8772."""
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield "127.0.0.1", port
    finally:
        server.close()
        await server.wait_closed()


# ── SessionStats ───────────────────────────────────────────────────────────────


class TestSessionStats:
    def test_initial_status_active(self):
        s = SessionStats(remote_callsign="W1AW")
        assert s.status == "active"

    def test_initial_bytes_zero(self):
        s = SessionStats(remote_callsign="W1AW")
        assert s.bytes_rf_to_cms == 0
        assert s.bytes_cms_to_rf == 0

    def test_duration_grows_over_time(self):
        s = SessionStats(remote_callsign="W1AW")
        time.sleep(0.01)
        assert s.duration_secs > 0

    def test_duration_fixed_with_ended_at(self):
        s = SessionStats(remote_callsign="W1AW")
        s.ended_at = s.started_at + 7.5
        assert abs(s.duration_secs - 7.5) < 0.01

    def test_callsign_stored(self):
        s = SessionStats(remote_callsign="K7NGS-5")
        assert s.remote_callsign == "K7NGS-5"

    def test_ended_at_none_initially(self):
        s = SessionStats(remote_callsign="W1AW")
        assert s.ended_at is None


# ── Constants & Helpers ────────────────────────────────────────────────────────


class TestConstantsAndHelpers:
    def test_timeouts_reasonable(self):
        assert 0 < CMS_CONNECT_TIMEOUT <= 60
        assert 0 < CMS_LOGIN_TIMEOUT <= 60
        assert 0 < INACTIVITY_TIMEOUT <= 600
        assert CMS_TELNET_PASSWORD == "CMSTelnet"

    def test_b2f_crc_calculation(self):
        # Two's complement mod 256 per wl2k-go/fbb/b2f.go and WoAD logs
        assert _b2f_crc("FC EM BML7MRDVDYD3 140 135 0\r") == "7B"

    def test_cms_accepted_upload_detection(self):
        assert _cms_accepted_upload(b"FS +\r") is True
        assert _cms_accepted_upload(b"FS -+\r") is True
        assert _cms_accepted_upload(b"FS Y\r") is True
        assert _cms_accepted_upload(b"FS -\r") is False
        assert _cms_accepted_upload(b"FQ\r") is False

    def test_log_preview_distinguishes_text_and_binary(self):
        assert "FQ\\r" in _log_preview(b"FQ\r")
        assert _log_preview(b"\x01\x07\x00\xff\xaa") == "<binary 5 B>"


# ── ProxySession.__init__ & _teardown ──────────────────────────────────────────


class TestProxyInit:
    def test_wrong_type_raises_type_error(self):
        """Passing a non-AX25Session should raise TypeError."""
        with pytest.raises(TypeError, match="AX25Session"):
            ProxySession(
                ax25_session="not-an-ax25-session",  # type: ignore[arg-type]
                cms_host="cms.winlink.org",
                cms_port=8772,
                gateway_callsign="N0CALL-5",
            )

    def test_init_populates_stats_registry(self):
        ax25 = _make_ax25_session("K7NGS-1")
        registry: list[SessionStats] = []
        proxy = ProxySession(
            ax25_session=ax25,
            cms_host="cms.winlink.org",
            cms_port=8772,
            gateway_callsign="K7NGS-5",
            stats_registry=registry,
        )
        assert proxy.gateway_callsign == "K7NGS-5"
        assert proxy.cms_host == "cms.winlink.org"
        assert len(registry) == 1
        assert registry[0].remote_callsign == "K7NGS-1"


class TestProxyTeardown:
    @pytest.mark.asyncio
    async def test_teardown_sets_ended_at_and_closed_status(self):
        proxy = _make_proxy()
        proxy.ax25.closed.set()
        await proxy._teardown()
        assert proxy.stats.ended_at is not None
        assert proxy.stats.status == "closed"

    @pytest.mark.asyncio
    async def test_teardown_preserves_error_status(self):
        proxy = _make_proxy()
        proxy.stats.status = "cms_error"
        proxy.ax25.closed.set()
        await proxy._teardown()
        assert proxy.stats.status == "cms_error"

    @pytest.mark.asyncio
    async def test_teardown_closes_ax25_if_open(self):
        proxy = _make_proxy()
        await proxy._teardown()
        proxy.ax25.close.assert_awaited()

    @pytest.mark.asyncio
    async def test_teardown_does_not_double_close(self):
        proxy = _make_proxy()
        proxy.ax25.closed.set()
        await proxy._teardown()
        proxy.ax25.close.assert_not_awaited()


class TestProxyRun:
    @pytest.mark.asyncio
    async def test_run_calls_teardown_on_success(self):
        proxy = _make_proxy()

        with (
            patch.object(proxy, "_run_proxy", new_callable=AsyncMock),
            patch.object(proxy, "_teardown", new_callable=AsyncMock) as mock_teardown,
        ):
            await proxy.run()

        mock_teardown.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_run_calls_teardown_on_exception(self):
        proxy = _make_proxy()

        with (
            patch.object(proxy, "_run_proxy", side_effect=RuntimeError("boom")),
            patch.object(proxy, "_teardown", new_callable=AsyncMock) as mock_teardown,
        ):
            await proxy.run()

        mock_teardown.assert_awaited_once()


# ── End-to-End Transparent CMS Relay (Mock Local TCP CMS) ──────────────────────


class TestTransparentCMSBridge:
    @pytest.mark.asyncio
    async def test_full_pat_session_login_banner_and_fq_close(self):
        """Real TCP CMS login, coalesced banner, Pat handshake, FQ drain & close."""
        cms_seen: dict[str, bytes] = {}

        async def _cms_handler(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            # Matches live cms.winlink.org:8772 wire bytes verbatim
            writer.write(b"\rCallsign :\r")
            await writer.drain()
            cms_seen["callsign"] = await reader.readuntil(b"\r")

            writer.write(b"Password :\r")
            await writer.drain()
            cms_seen["password"] = await reader.readuntil(b"\r")

            # CMS sends banner in 3 separate TCP writes (just like live CMS!)
            writer.write(b"[WL2K-5.0-B2FWIHJM$]\r")
            await writer.drain()
            await asyncio.sleep(0.01)
            writer.write(b";PQ: 81292003\r")
            await writer.drain()
            await asyncio.sleep(0.01)
            writer.write(b"CMS>\r")
            await writer.drain()

            # Read Pat's full handshake + FF\r
            received = b""
            while b"FF\r" not in received:
                chunk = await reader.read(1024)
                if not chunk:
                    break
                received += chunk
            cms_seen["rf_payload"] = received

            # Reply FQ\r and immediately close TCP (standard CMS behavior)
            writer.write(b"FQ\r")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        async with _mock_cms_server(_cms_handler) as (host, port):
            proxy = _make_proxy(
                callsign="K7NGS-1",
                cms_host=host,
                cms_port=port,
                gateway_callsign="K7NGS-5",
            )
            sent_to_rf: list[bytes] = []

            async def _capture_send(data: bytes) -> None:
                sent_to_rf.append(data)
                if b"CMS>\r" in data:
                    # Simulate Pat responding immediately after seeing banner + CMS>
                    await proxy.ax25._rx_queue.put(
                        b";FW: K7NGS\r[Pat-1.0.1-B2FHMG$]\r;PR: 35902787\r"
                        b"; K7NGS-5 DE K7NGS (CN86rx)\r"
                    )
                    await proxy.ax25._rx_queue.put(b"FF\r")

            proxy.ax25.send = AsyncMock(side_effect=_capture_send)
            proxy.ax25.drain = AsyncMock(
                side_effect=lambda **kw: proxy.ax25.closed.set() or True
            )

            await asyncio.wait_for(proxy.run(), timeout=3.0)

        # CMS login stripped SSID (-1) and used CMSTelnet
        assert cms_seen["callsign"] == b"K7NGS\r"
        assert cms_seen["password"] == b"CMSTelnet\r"

        # Entire greeting + SID + ;PQ + CMS> coalesced into first RF send
        assert sent_to_rf[0] == (
            b"*** K7NGS-5 Connected to CMS\r"
            b"[WL2K-5.0-B2FWIHJM$]\r"
            b";PQ: 81292003\r"
            b"CMS>\r"
        )
        assert sent_to_rf[1] == b"FQ\r"
        assert b";FW: K7NGS\r" in cms_seen["rf_payload"]
        assert b"FF\r" in cms_seen["rf_payload"]
        assert proxy._client_callsign == "K7NGS"
        assert proxy.stats.bytes_rf_to_cms == len(cms_seen["rf_payload"])
        assert proxy.stats.bytes_cms_to_rf == sum(len(x) for x in sent_to_rf)
        assert proxy.stats.status == "closed"
        proxy.ax25.drain.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_binary_upload_pauses_and_resumes_t1(self):
        """Multi-frame B2F binary upload pauses T1 after CMS FS + and resumes on CMS FF."""
        prop = b"FC EM MSG123456789 140 135 0\r"
        crc = _b2f_crc(prop.decode("ascii")).encode("ascii")
        binary_msg = (
            bytes([0x01, 7]) + b"Test\x000\x00"
            + bytes([0x02, 5]) + b"\x00\xff\xaa\x55\x01"
            + bytes([0x04, 0xAB])
        )
        received_binary = bytearray()

        async def _cms_handler(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            writer.write(b"Callsign : ")  # No trailing CR — also supported
            await writer.drain()
            await reader.readuntil(b"\r")
            writer.write(b"Password : ")
            await writer.drain()
            await reader.readuntil(b"\r")
            writer.write(b"[WL2K-5.0-B2FWIHJM$]\r;PQ: 12345678\rCMS>\r")
            await writer.drain()

            # Read client handshake + FC proposal block
            buf = b""
            while b"F> " not in buf or not buf.endswith(b"\r"):
                buf += await reader.read(1024)

            # Accept proposal
            writer.write(b"FS +\r")
            await writer.drain()

            # Read exact binary stream from radio client
            while len(received_binary) < len(binary_msg):
                chunk = await reader.read(1024)
                if not chunk:
                    break
                received_binary.extend(chunk)

            # Send keepalive (should be filtered!) then FF\r
            writer.write(b";;;;;;\r\n")
            await writer.drain()
            await asyncio.sleep(0.05)
            writer.write(b"FF\r")
            await writer.drain()

            # Wait for client FQ\r then close
            fq = await reader.readuntil(b"FQ\r")
            assert b"FQ\r" in fq
            writer.close()
            await writer.wait_closed()

        async with _mock_cms_server(_cms_handler) as (host, port):
            proxy = _make_proxy(
                callsign="W1AW",
                cms_host=host,
                cms_port=port,
                gateway_callsign="K7NGS-5",
            )
            sent_to_rf: list[bytes] = []

            async def _capture_send(data: bytes) -> None:
                sent_to_rf.append(data)
                if b"CMS>\r" in data:
                    await proxy.ax25._rx_queue.put(
                        b";FW: W1AW\r[Pat-1.0.1-B2FHMG$]\r;PR: 00001111\r"
                        + prop
                        + b"F> "
                        + crc
                        + b"\r"
                    )
                elif data.strip() == b"FS +":
                    # Stream binary message in two AX.25 I-frames
                    await proxy.ax25._rx_queue.put(binary_msg[:8])
                    await proxy.ax25._rx_queue.put(binary_msg[8:])
                elif data.strip() == b"FF":
                    await proxy.ax25._rx_queue.put(b"FQ\r")

            proxy.ax25.send = AsyncMock(side_effect=_capture_send)
            proxy.ax25.drain = AsyncMock(
                side_effect=lambda **kw: proxy.ax25.closed.set() or True
            )

            await asyncio.wait_for(proxy.run(), timeout=3.0)

        assert bytes(received_binary) == binary_msg
        assert b";;;;;;\r\n" not in sent_to_rf
        assert any(chunk.strip() == b"FS +" for chunk in sent_to_rf)
        assert any(chunk.strip() == b"FF" for chunk in sent_to_rf)
        proxy.ax25.pause_t1.assert_called_once()
        proxy.ax25.resume_t1.assert_called_once()

    @pytest.mark.asyncio
    async def test_cms_unreachable_notifies_client_and_sets_cms_error(self):
        proxy = _make_proxy(callsign="K7NGS", gateway_callsign="K7NGS-5")
        proxy.ax25.drain = AsyncMock(
            side_effect=lambda **kw: proxy.ax25.closed.set() or True
        )

        with patch(
            "rmsgateway.proxy.session.asyncio.open_connection",
            new_callable=AsyncMock,
            side_effect=OSError("connection refused"),
        ):
            await proxy.run()

        assert proxy.stats.status == "cms_error"
        sent = [c.args[0] for c in proxy.ax25.send.call_args_list]
        assert sent == [b"*** K7NGS-5 Unable to connect to CMS\r"]

    @pytest.mark.asyncio
    async def test_cms_eof_during_login_reports_login_failed(self):
        async def _drop_handler(
            _reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            writer.write(b"\rCallsign :\r")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        async with _mock_cms_server(_drop_handler) as (host, port):
            proxy = _make_proxy(
                callsign="K7NGS",
                cms_host=host,
                cms_port=port,
                gateway_callsign="K7NGS-5",
            )
            proxy.ax25.drain = AsyncMock(
                side_effect=lambda **kw: proxy.ax25.closed.set() or True
            )
            await asyncio.wait_for(proxy.run(), timeout=3.0)

        assert proxy.stats.status == "cms_login_failed"
        sent = [c.args[0] for c in proxy.ax25.send.call_args_list]
        assert sent == [b"*** K7NGS-5 CMS login failed\r"]

    @pytest.mark.asyncio
    async def test_cms_error_before_prompt_forwarded_and_closed(self):
        async def _reject_handler(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            writer.write(b"\rCallsign :\r")
            await writer.drain()
            await reader.readuntil(b"\r")
            writer.write(b"Password :\r")
            await writer.drain()
            await reader.readuntil(b"\r")
            writer.write(b"*** Account locked\r")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        async with _mock_cms_server(_reject_handler) as (host, port):
            proxy = _make_proxy(
                callsign="K7NGS",
                cms_host=host,
                cms_port=port,
                gateway_callsign="K7NGS-5",
            )
            proxy.ax25.drain = AsyncMock(
                side_effect=lambda **kw: proxy.ax25.closed.set() or True
            )
            await asyncio.wait_for(proxy.run(), timeout=3.0)

        sent = [c.args[0] for c in proxy.ax25.send.call_args_list]
        assert sent == [b"*** Account locked\r"]
        proxy.ax25.drain.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_inactivity_timeout_closes_idle_session(self):
        async def _silent_handler(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            writer.write(b"\rCallsign :\r")
            await writer.drain()
            await reader.readuntil(b"\r")
            writer.write(b"Password :\r")
            await writer.drain()
            await reader.readuntil(b"\r")
            writer.write(b"[WL2K-5.0-B2FWIHJM$]\r;PQ: 11223344\rCMS>\r")
            await writer.drain()
            # Keep socket open silently until gateway disconnects
            with contextlib.suppress(Exception):
                await reader.read(1024)
            writer.close()
            await writer.wait_closed()

        async with _mock_cms_server(_silent_handler) as (host, port):
            proxy = _make_proxy(
                callsign="K7NGS",
                cms_host=host,
                cms_port=port,
                gateway_callsign="K7NGS-5",
            )
            with patch("rmsgateway.proxy.session.INACTIVITY_TIMEOUT", 0.15):
                await asyncio.wait_for(proxy.run(), timeout=2.0)

        assert proxy.stats.status == "closed"
        proxy.ax25.close.assert_awaited()

    @pytest.mark.asyncio
    async def test_split_tcp_login_prompt_waits_for_delimiter(self):
        """A prompt split across TCP packets ('Callsign' then ' :\\r') must not desync."""
        async def _split_handler(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            writer.write(b"Callsign")
            await writer.drain()
            await asyncio.sleep(0.02)
            writer.write(b" :\r")
            await writer.drain()
            call_line = await reader.readuntil(b"\r")
            assert call_line == b"K7NGS\r"

            writer.write(b"Pass")
            await writer.drain()
            await asyncio.sleep(0.02)
            writer.write(b"word :\r")
            await writer.drain()
            pw_line = await reader.readuntil(b"\r")
            assert pw_line == b"CMSTelnet\r"

            writer.write(b"[WL2K-5.0-B2FWIHJM$]\r;PQ: 99887766\rCMS>\r")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        async with _mock_cms_server(_split_handler) as (host, port):
            proxy = _make_proxy(
                callsign="K7NGS",
                cms_host=host,
                cms_port=port,
                gateway_callsign="K7NGS-5",
            )
            proxy.ax25.drain = AsyncMock(
                side_effect=lambda **kw: proxy.ax25.closed.set() or True
            )
            await asyncio.wait_for(proxy.run(), timeout=3.0)

        sent = [c.args[0] for c in proxy.ax25.send.call_args_list]
        assert b"*** K7NGS-5 Connected to CMS\r" in sent[0]
        assert b";PQ: 99887766\r" in sent[0]

    @pytest.mark.asyncio
    async def test_oversized_non_cr_login_stream_fails_safely(self):
        """A misbehaving server sending unbounded non-CR bytes hits MAX_LOGIN_BUF cap."""
        async def _flood_handler(
            _reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            writer.write(b"X" * (MAX_LOGIN_BUF + 128))
            await writer.drain()
            await asyncio.sleep(0.2)
            writer.close()
            await writer.wait_closed()

        async with _mock_cms_server(_flood_handler) as (host, port):
            proxy = _make_proxy(
                callsign="K7NGS",
                cms_host=host,
                cms_port=port,
                gateway_callsign="K7NGS-5",
            )
            proxy.ax25.drain = AsyncMock(
                side_effect=lambda **kw: proxy.ax25.closed.set() or True
            )
            await asyncio.wait_for(proxy.run(), timeout=3.0)

        assert proxy.stats.status == "cms_login_failed"
        sent = [c.args[0] for c in proxy.ax25.send.call_args_list]
        assert sent == [b"*** K7NGS-5 CMS login failed\r"]

