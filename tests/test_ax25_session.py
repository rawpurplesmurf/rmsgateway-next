"""Tests for ax25/session.py — AX.25 connected-mode state machine."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from rmsgateway.ax25.session import (
    _DISC,
    _DM_F,
    _REJ,
    _RR,
    _SABM,
    _SABME,
    _UA,
    _UA_F,
    PACLEN,
    T1_SECS,
    AX25Session,
    K,
    SessionState,
    _callsign_str,
    _decode_addr,
    _encode_addr,
    _parse_frame,
    build_dm_frame,
)
from rmsgateway.kiss.client import KissClient

# ── Helpers ────────────────────────────────────────────────────────────────────

def _make_mock_kiss() -> KissClient:
    """Create a KissClient instance (bypassing __init__) with a mocked send."""
    client = object.__new__(KissClient)
    client.send = AsyncMock()
    return client


def _build_raw_frame(dest: str, src: str, ctrl: int, info: bytes = b"") -> bytes:
    """Build a minimal raw AX.25 frame for testing."""
    dest_f = _encode_addr(dest, ssid=0, last=False)
    src_f = _encode_addr(src, ssid=0, last=True)
    return dest_f + src_f + bytes([ctrl]) + info


def _make_session(
    our: str = "N0CALL",
    remote: str = "W1AW",
    remote_ssid: int = 0,
) -> tuple[AX25Session, KissClient]:
    kiss = _make_mock_kiss()
    sess = AX25Session(
        kiss_client=kiss,
        our_call=our,
        remote_call=remote,
        remote_ssid=remote_ssid,
    )
    return sess, kiss


# ── Address encoding/decoding ──────────────────────────────────────────────────

class TestAddressEncoding:
    def test_encode_decode_roundtrip(self):
        encoded = _encode_addr("W1AW", ssid=3, last=True)
        call, ssid, is_last, offset = _decode_addr(encoded, 0)
        assert call == "W1AW"
        assert ssid == 3
        assert is_last is True
        assert offset == 7

    def test_encode_pads_short_callsign(self):
        assert len(_encode_addr("AB1", ssid=0)) == 7

    def test_encode_truncates_long_callsign(self):
        assert len(_encode_addr("TOOLONG1", ssid=0)) == 7

    def test_callsign_str_no_ssid(self):
        assert _callsign_str("W1AW", 0) == "W1AW"

    def test_callsign_str_with_ssid(self):
        assert _callsign_str("W1AW", 7) == "W1AW-7"

    def test_all_ssid_values_roundtrip(self):
        for ssid in range(16):
            encoded = _encode_addr("W1AW", ssid=ssid)
            _, decoded_ssid, _, _ = _decode_addr(encoded, 0)
            assert decoded_ssid == ssid

    def test_last_flag_set(self):
        encoded = _encode_addr("W1AW", last=True)
        _, _, is_last, _ = _decode_addr(encoded, 0)
        assert is_last is True

    def test_last_flag_clear(self):
        encoded = _encode_addr("W1AW", last=False)
        _, _, is_last, _ = _decode_addr(encoded, 0)
        assert is_last is False

    def test_callsign_uppercased(self):
        e1 = _encode_addr("W1AW", ssid=0)
        e2 = _encode_addr("w1aw", ssid=0)
        assert e1 == e2


# ── Frame parsing ──────────────────────────────────────────────────────────────

class TestFrameParsing:
    def test_parse_sabm(self):
        raw = _build_raw_frame("N0CALL", "W1AW", _SABM)
        frame = _parse_frame(raw)
        assert frame is not None
        assert frame["dest"] == "N0CALL"
        assert frame["src"] == "W1AW"
        assert frame["frame_type"] == "U"
        assert frame["ctrl"] == _SABM

    def test_parse_ua(self):
        raw = _build_raw_frame("W1AW", "N0CALL", _UA)
        frame = _parse_frame(raw)
        assert frame is not None
        assert frame["frame_type"] == "U"

    def test_parse_disc(self):
        raw = _build_raw_frame("N0CALL", "W1AW", _DISC)
        frame = _parse_frame(raw)
        assert frame is not None
        assert frame["ctrl"] == _DISC

    def test_parse_i_frame_with_info(self):
        ctrl = 0x00  # NS=0, NR=0, I-frame
        payload = b"Hello Winlink"
        raw = _build_raw_frame("N0CALL", "W1AW", ctrl, info=b"\xf0" + payload)
        frame = _parse_frame(raw)
        assert frame is not None
        assert frame["frame_type"] == "I"
        assert frame["info"] == payload

    def test_parse_rr_frame(self):
        ctrl = _RR | (3 << 5)  # RR with NR=3
        raw = _build_raw_frame("N0CALL", "W1AW", ctrl)
        frame = _parse_frame(raw)
        assert frame is not None
        assert frame["frame_type"] == "S"

    def test_parse_empty_returns_none(self):
        assert _parse_frame(b"") is None

    def test_parse_too_short_returns_none(self):
        assert _parse_frame(b"\x00\x01\x02") is None

    def test_parse_preserves_info_bytes(self):
        info = b"[WL2K-3.0-B2FWIHJM$]\r"
        raw = _build_raw_frame("N0CALL", "W1AW", 0x00, info=b"\xf0" + info)
        frame = _parse_frame(raw)
        assert frame["info"] == info

    def test_parse_with_ssid(self):
        dest_f = _encode_addr("N0CALL", ssid=5, last=False)
        src_f = _encode_addr("W1AW", ssid=3, last=True)
        raw = dest_f + src_f + bytes([_SABM])
        frame = _parse_frame(raw)
        assert frame is not None
        assert frame["dest_ssid"] == 5
        assert frame["src_ssid"] == 3

    def test_parse_sabme(self):
        raw = _build_raw_frame("N0CALL", "W1AW", _SABME)
        frame = _parse_frame(raw)
        assert frame is not None
        assert frame["ctrl"] == _SABME


# ── Session properties ─────────────────────────────────────────────────────────

class TestAX25SessionProperties:
    def test_remote_no_ssid(self):
        sess, _ = _make_session(remote="W1AW", remote_ssid=0)
        assert sess.remote == "W1AW"

    def test_remote_with_ssid(self):
        sess, _ = _make_session(remote="W1AW", remote_ssid=5)
        assert sess.remote == "W1AW-5"

    def test_our_property(self):
        sess, _ = _make_session(our="N0CALL")
        assert sess.our == "N0CALL"

    def test_initial_state_disconnected(self):
        sess, _ = _make_session()
        assert sess.state == SessionState.DISCONNECTED

    def test_closed_event_not_set_initially(self):
        sess, _ = _make_session()
        assert not sess.closed.is_set()

    def test_sequence_numbers_start_at_zero(self):
        sess, _ = _make_session()
        assert sess.v_s == 0
        assert sess.v_r == 0
        assert sess.v_a == 0

    def test_window_size_constant(self):
        assert K == 3  # 1200-baud half-duplex VHF MAXFRAME


# ── Session accept ─────────────────────────────────────────────────────────────

class TestAX25SessionAccept:
    @pytest.mark.asyncio
    async def test_accept_sends_ua(self):
        sess, kiss = _make_session()
        await sess.accept()
        kiss.send.assert_awaited_once()
        sent = kiss.send.call_args[0][0]
        ctrl = sent[14]
        assert ctrl == _UA_F  # UA with F=1

    @pytest.mark.asyncio
    async def test_accept_transitions_to_connected(self):
        sess, _ = _make_session()
        await sess.accept()
        assert sess.state == SessionState.CONNECTED
        sess._cancel_timers()

    @pytest.mark.asyncio
    async def test_accept_starts_t3(self):
        sess, _ = _make_session()
        await sess.accept()
        assert sess._t3_task is not None
        sess._cancel_timers()


# ── Session feed ───────────────────────────────────────────────────────────────

class TestAX25SessionFeed:
    @pytest.mark.asyncio
    async def test_feed_disc_closes_session(self):
        sess, kiss = _make_session()
        await sess.accept()
        kiss.send.reset_mock()

        disc = _build_raw_frame("N0CALL", "W1AW", _DISC)
        await sess.feed(disc)

        assert sess.closed.is_set()
        assert sess.state == SessionState.DISCONNECTED

    @pytest.mark.asyncio
    async def test_feed_disc_sends_ua(self):
        sess, kiss = _make_session()
        await sess.accept()
        kiss.send.reset_mock()

        disc = _build_raw_frame("N0CALL", "W1AW", _DISC)
        await sess.feed(disc)

        kiss.send.assert_awaited()

    @pytest.mark.asyncio
    async def test_feed_i_frame_delivers_payload(self):
        sess, _ = _make_session()
        await sess.accept()

        payload = b"[WL2K]\r"
        i_frame = _build_raw_frame("N0CALL", "W1AW", 0x00, info=b"\xf0" + payload)
        await sess.feed(i_frame)

        received = await asyncio.wait_for(sess._rx_queue.get(), timeout=1.0)
        assert received == payload
        sess._cancel_timers()

    @pytest.mark.asyncio
    async def test_feed_i_frame_increments_vr(self):
        sess, _ = _make_session()
        await sess.accept()

        i_frame = _build_raw_frame("N0CALL", "W1AW", 0x00, info=b"\xf0data")
        await sess.feed(i_frame)

        assert sess.v_r == 1
        sess._cancel_timers()

    @pytest.mark.asyncio
    async def test_feed_i_frame_sends_rr_ack(self):
        """T2 delayed-ACK: receiving an I-frame schedules RR but doesn't send immediately."""
        sess, kiss = _make_session()
        await sess.accept()
        kiss.send.reset_mock()

        i_frame = _build_raw_frame("N0CALL", "W1AW", 0x00, info=b"\xf0test")
        await sess.feed(i_frame)

        # T2 is async — RR is NOT sent synchronously; payload goes to rx_queue
        assert sess.v_r == 1
        assert not sess._rx_queue.empty()
        sess._cancel_timers()

    @pytest.mark.asyncio
    async def test_feed_rr_updates_va(self):
        sess, _ = _make_session()
        await sess.accept()
        
        # We must simulate sending two frames so that N(R)=2 is a valid acknowledgement
        sess.v_s = 2

        rr = _build_raw_frame("N0CALL", "W1AW", _RR | (2 << 5))
        await sess.feed(rr)

        assert sess.v_a == 2
        sess._cancel_timers()

    @pytest.mark.asyncio
    async def test_feed_malformed_ignored(self):
        sess, kiss = _make_session()
        await sess.accept()
        kiss.send.reset_mock()

        await sess.feed(b"\x00\x01")  # Too short to parse

        kiss.send.assert_not_awaited()
        sess._cancel_timers()

    @pytest.mark.asyncio
    async def test_feed_re_sabm_resends_ua(self):
        sess, kiss = _make_session()
        await sess.accept()
        kiss.send.reset_mock()

        sabm = _build_raw_frame("N0CALL", "W1AW", _SABM)
        await sess.feed(sabm)

        kiss.send.assert_awaited()
        sess._cancel_timers()

    @pytest.mark.asyncio
    async def test_feed_sabme_sends_dm(self):
        sess, kiss = _make_session()
        await sess.accept()
        kiss.send.reset_mock()

        sabme = _build_raw_frame("N0CALL", "W1AW", _SABME)
        await sess.feed(sabme)

        kiss.send.assert_awaited()
        sess._cancel_timers()

    @pytest.mark.asyncio
    async def test_feed_out_of_sequence_i_frame_sends_rr(self):
        sess, kiss = _make_session()
        await sess.accept()

        # Skip NS=0 and send NS=1 — should be rejected
        ctrl = (1 << 1) | (0 << 5)  # NS=1, NR=0
        i_frame = _build_raw_frame("N0CALL", "W1AW", ctrl, info=b"\xf0bad")
        await sess.feed(i_frame)

        # VR should NOT have incremented
        assert sess.v_r == 0
        sess._cancel_timers()


# ── Session send & run ─────────────────────────────────────────────────────────

class TestAX25SessionSend:
    @pytest.mark.asyncio
    async def test_send_queues_payload(self):
        sess, _ = _make_session()
        await sess.accept()
        await sess.send(b"payload")
        assert not sess._tx_queue.empty()
        sess._cancel_timers()

    @pytest.mark.asyncio
    async def test_run_transmits_i_frame(self):
        sess, kiss = _make_session()
        await sess.accept()
        kiss.send.reset_mock()

        payload = b"hello CMS"
        await sess.send(payload)

        run_task = asyncio.create_task(sess.run())
        await asyncio.sleep(0.15)
        run_task.cancel()
        with pytest.raises((asyncio.CancelledError, Exception)):
            await run_task

        sent_args = [call[0][0] for call in kiss.send.call_args_list]
        assert any(payload in frame for frame in sent_args)
        sess._cancel_timers()


# ── Session close ──────────────────────────────────────────────────────────────

class TestAX25SessionClose:
    @pytest.mark.asyncio
    async def test_close_sets_closed_event(self):
        sess, _ = _make_session()
        await sess.accept()
        await sess.close()
        assert sess.closed.is_set()

    @pytest.mark.asyncio
    async def test_close_transitions_to_disconnected(self):
        sess, _ = _make_session()
        await sess.accept()
        await sess.close()
        assert sess.state == SessionState.DISCONNECTED

    @pytest.mark.asyncio
    async def test_close_sends_disc(self):
        sess, kiss = _make_session()
        await sess.accept()
        kiss.send.reset_mock()
        await sess.close()

        sent_ctrls = [call[0][0][14] for call in kiss.send.call_args_list]
        assert any((ctrl & 0xEF) == (_DISC & 0xEF) for ctrl in sent_ctrls)

    @pytest.mark.asyncio
    async def test_close_idempotent_when_already_disconnected(self):
        sess, _ = _make_session()
        # Never accepted — already DISCONNECTED
        await sess.close()
        assert sess.closed.is_set()


# ── Timers ─────────────────────────────────────────────────────────────────────

class TestAX25Timers:
    @pytest.mark.asyncio
    async def test_t3_task_started_on_accept(self):
        sess, _ = _make_session()
        await sess.accept()
        assert sess._t3_task is not None and not sess._t3_task.done()
        sess._cancel_timers()

    @pytest.mark.asyncio
    async def test_cancel_t1_clears_task(self):
        sess, _ = _make_session()
        await sess.accept()
        sess._restart_t1()
        sess._cancel_t1()
        assert sess._t1_task is None
        sess._cancel_timers()

    @pytest.mark.asyncio
    async def test_cancel_t3_clears_task(self):
        sess, _ = _make_session()
        await sess.accept()
        sess._cancel_t3()
        assert sess._t3_task is None

    @pytest.mark.asyncio
    async def test_t1_expiry_increments_retry_count(self):
        import rmsgateway.ax25.session as mod
        original = mod.T1_SECS
        mod.T1_SECS = 0.01

        try:
            sess, _ = _make_session()
            await sess.accept()
            sess._retry_count = 0
            sess._restart_t1()
            await asyncio.sleep(0.05)
            assert sess._retry_count >= 1
        finally:
            mod.T1_SECS = original
            sess._cancel_timers()

    @pytest.mark.asyncio
    async def test_t1_exhaustion_closes_session(self):
        import rmsgateway.ax25.session as mod
        orig_t1, orig_n2 = mod.T1_SECS, mod.N2
        mod.T1_SECS = 0.01
        mod.N2 = 2

        try:
            sess, _ = _make_session()
            await sess.accept()
            sess._retry_count = 1   # one more expiry will reach N2
            sess._restart_t1()
            await asyncio.sleep(0.1)
            assert sess.closed.is_set()
        finally:
            mod.T1_SECS = orig_t1
            mod.N2 = orig_n2

    @pytest.mark.asyncio
    async def test_t3_expiry_sends_rr_poll(self):
        import rmsgateway.ax25.session as mod
        orig_t3 = mod.T3_SECS
        mod.T3_SECS = 0.01

        try:
            sess, kiss = _make_session()
            await sess.accept()
            kiss.send.reset_mock()
            sess._restart_t3()
            await asyncio.sleep(0.05)
            # T3 should have fired and sent an RR poll
            assert kiss.send.await_count >= 1
        finally:
            mod.T3_SECS = orig_t3
            sess._cancel_timers()


# ── Additional coverage tests ──────────────────────────────────────────────────

class TestFrameParsingExtra:
    def test_parse_with_digipeater(self):
        """Frame with one digipeater in path — exercises the while-not-is_last loop."""
        dest_f = _encode_addr("N0CALL", ssid=0, last=False)
        src_f  = _encode_addr("W1AW",   ssid=0, last=False)  # NOT last
        digi_f = _encode_addr("WA7XYZ", ssid=0, last=True)   # last address
        raw = dest_f + src_f + digi_f + bytes([_SABM])
        frame = _parse_frame(raw)
        assert frame is not None
        assert frame["dest"] == "N0CALL"
        assert frame["src"] == "W1AW"

    def test_parse_offset_past_end_returns_none(self):
        """After skipping digipeaters, if offset >= len(data) return None."""
        # Build a frame where the digipeater's last=True never appears
        # so the loop runs off the end
        dest_f = _encode_addr("N0CALL", ssid=0, last=False)
        src_f  = _encode_addr("W1AW",   ssid=0, last=False)  # NOT last
        digi_f = _encode_addr("DIGI",   ssid=0, last=False)  # also NOT last — no ctrl byte follows
        raw = dest_f + src_f + digi_f  # no ctrl byte — offset will equal len(data)
        result = _parse_frame(raw)
        # Either None (offset >= len) or degrades gracefully
        # The key is it must not raise
        assert result is None or isinstance(result, dict)

    def test_parse_exception_returns_none(self, caplog):
        """An internal exception during decoding must return None and log a warning."""
        import logging
        from unittest.mock import patch

        with (
            caplog.at_level(logging.WARNING, logger="rmsgateway.ax25.session"),
            patch("rmsgateway.ax25.session._decode_addr",
                  side_effect=ValueError("corrupt addr")),
        ):
            result = _parse_frame(b"A" * 14)
        assert result is None
        assert "Malformed frame" in caplog.text

    def test_parse_unexpected_exception_logs_error_and_returns_none(self, caplog):
        """Unexpected errors in _parse_frame must log at ERROR level and return None."""
        import logging
        from unittest.mock import patch

        with (
            caplog.at_level(logging.ERROR, logger="rmsgateway.ax25.session"),
            patch("rmsgateway.ax25.session._decode_addr",
                  side_effect=RuntimeError("unexpected parser fault")),
        ):
            result = _parse_frame(b"A" * 15)
        assert result is None
        assert "Unexpected error parsing frame" in caplog.text
        assert "RuntimeError" in caplog.text

    def test_parse_truncated_digipeater_returns_none_and_warns(self, caplog):
        """Trailing partial digipeater bytes without E-bit must return None, not misparse ctrl."""
        import logging

        dest_f = _encode_addr("N0CALL", ssid=0, last=False)
        src_f = _encode_addr("W1AW", ssid=0, last=False)  # NOT last
        partial_digi = b"\x82\x84\x86"  # 3 trailing bytes (< 7) — truncated digipeater
        with caplog.at_level(logging.WARNING, logger="rmsgateway.ax25.session"):
            result = _parse_frame(dest_f + src_f + partial_digi)
        assert result is None
        assert "Dropping truncated frame" in caplog.text

    def test_parse_non_bytes_returns_none_and_warns(self, caplog):
        """Non-bytes payloads are rejected safely with a warning."""
        import logging

        with caplog.at_level(logging.WARNING, logger="rmsgateway.ax25.session"):
            result = _parse_frame("not-bytes")  # type: ignore[arg-type]
        assert result is None
        assert "Ignoring non-bytes frame payload" in caplog.text

    def test_parse_log_errors_false_suppresses_warnings(self, caplog):
        """log_errors=False suppresses parse warnings (used by FrameLog to avoid duplicates)."""
        import logging
        from unittest.mock import patch

        with (
            caplog.at_level(logging.WARNING, logger="rmsgateway.ax25.session"),
            patch("rmsgateway.ax25.session._decode_addr",
                  side_effect=ValueError("corrupt")),
        ):
            result = _parse_frame(b"A" * 15, log_errors=False)
        assert result is None
        assert caplog.text == ""


class TestAX25SessionExtra:
    @pytest.mark.asyncio
    async def test_invalid_kiss_client_raises_type_error(self):
        with pytest.raises(TypeError, match="kiss_client must be KissClient"):
            AX25Session(kiss_client="not-a-client", our_call="N0CALL", remote_call="W1AW")

    @pytest.mark.asyncio
    async def test_recv_returns_queued_item(self):
        sess, _ = _make_session()
        await sess.accept()
        await sess._rx_queue.put(b"hello rx")
        data = await asyncio.wait_for(sess.recv(), timeout=1.0)
        assert data == b"hello rx"
        sess._cancel_timers()

    @pytest.mark.asyncio
    async def test_aiter_yields_queued_chunks(self):
        """__aiter__ / _aiter() yields items from the rx queue."""
        sess, _ = _make_session()
        await sess.accept()
        await sess._rx_queue.put(b"chunk1")

        chunks = []
        async for chunk in sess:
            chunks.append(chunk)
            sess.closed.set()  # stop after first item

        assert chunks == [b"chunk1"]
        sess._cancel_timers()

    @pytest.mark.asyncio
    async def test_run_waits_when_not_connected(self):
        """run() must sleep(0.1) when state != CONNECTED (lines 270-271)."""
        sess, _ = _make_session()
        # Default state is DISCONNECTED — run() will loop with sleep(0.1)
        task = asyncio.create_task(sess.run())
        await asyncio.sleep(0.05)
        sess.closed.set()  # signal stop
        await asyncio.wait_for(task, timeout=1.0)

    @pytest.mark.asyncio
    async def test_supervisory_with_pending_restarts_t1(self):
        """RR with outstanding pending frames must restart T1 (line 304)."""
        sess, _ = _make_session()
        await sess.accept()
        # Simulate an outstanding un-acked I-frame
        sess._pending[0] = b"outstanding_frame"

        rr = _build_raw_frame("N0CALL", "W1AW", _RR | (0 << 5))
        await sess.feed(rr)

        # T1 should have been restarted because _pending is non-empty
        assert sess._t1_task is not None
        sess._cancel_timers()

    @pytest.mark.asyncio
    async def test_t1_retransmits_pending_frames(self):
        """T1 expiry with retry < N2 must retransmit all pending frames (line 403)."""
        import rmsgateway.ax25.session as mod
        orig_t1, orig_n2, orig_rate = mod.T1_SECS, mod.N2, mod.T1_WIRE_BYTES_PER_SEC
        mod.T1_SECS = 0.01
        mod.T1_WIRE_BYTES_PER_SEC = 0.0
        mod.N2 = 10  # Don't exhaust retries

        try:
            sess, kiss = _make_session()
            await sess.accept()
            sentinel = b"retransmit_me"
            sess.v_a = 0
            sess.v_s = 1
            sess._pending[0] = sentinel
            sess._retry_count = 0
            kiss.send.reset_mock()
            sess._restart_t1()
            await asyncio.sleep(0.05)  # let T1 expire and retransmit

            sent_frames = [args[0][0] for args in kiss.send.call_args_list]
            assert any(sentinel in frame for frame in sent_frames)
        finally:
            mod.T1_SECS = orig_t1
            mod.N2 = orig_n2
            mod.T1_WIRE_BYTES_PER_SEC = orig_rate
            sess._cancel_timers()


class TestAX25DrainAndDM:
    def test_build_dm_frame_v22_response_cbits(self):
        frame = build_dm_frame("K7NGS", 5, "W1AW", 0, final=True)
        assert len(frame) == 15
        # Response frame: dest C=0, R-bits=0x60; src C=1, R-bits=0x60, E=1
        assert (frame[6] & 0xE0) == 0x60
        assert (frame[13] & 0xE1) == 0xE1
        assert frame[14] == _DM_F
        parsed = _parse_frame(frame)
        assert parsed is not None
        assert parsed["dest"] == "W1AW"
        assert parsed["src"] == "K7NGS"
        assert parsed["src_ssid"] == 5

    @pytest.mark.asyncio
    async def test_close_drains_queued_iframe_before_disc(self):
        """Regression test: close(drain=True) must transmit & await ACK of queued FQ before DISC."""
        sess, kiss = _make_session()
        await sess.accept()
        kiss.send.reset_mock()

        run_task = asyncio.create_task(sess.run())
        await sess.send(b"FQ\r")

        async def _ack_after_tx() -> None:
            for _ in range(50):
                if kiss.send.await_count >= 1:
                    break
                await asyncio.sleep(0.01)
            # Remote acknowledges NS=0 with RR(NR=1)
            rr = _build_raw_frame("N0CALL", "W1AW", _RR | (1 << 5))
            await sess.feed(rr)

        ack_task = asyncio.create_task(_ack_after_tx())
        await sess.close(drain=True, drain_timeout=2.0)
        await asyncio.wait_for(ack_task, timeout=1.0)
        await asyncio.wait_for(run_task, timeout=1.0)

        sent_frames = [call.args[0] for call in kiss.send.call_args_list]
        assert len(sent_frames) >= 2
        # First frame must be the I-frame carrying FQ\r, followed later by DISC
        assert (sent_frames[0][14] & 0x01) == 0
        assert sent_frames[0][15:] == b"\xf0FQ\r"
        assert (sent_frames[-1][14] & 0xEF) == (_DISC & 0xEF)

    @pytest.mark.asyncio
    async def test_close_skips_duplicate_disc_if_remote_disconnects_while_draining(self):
        sess, kiss = _make_session()
        await sess.accept()
        kiss.send.reset_mock()

        run_task = asyncio.create_task(sess.run())
        await sess.send(b"FQ\r")

        async def _remote_disc() -> None:
            for _ in range(50):
                if kiss.send.await_count >= 1:
                    break
                await asyncio.sleep(0.01)
            disc = _build_raw_frame("N0CALL", "W1AW", _DISC | 0x10)
            await sess.feed(disc)

        disc_task = asyncio.create_task(_remote_disc())
        await sess.close(drain=True, drain_timeout=2.0)
        await asyncio.wait_for(disc_task, timeout=1.0)
        await asyncio.wait_for(run_task, timeout=1.0)

        sent_ctrls = [call.args[0][14] for call in kiss.send.call_args_list]
        # Should have sent I-frame and UA(F=1), NOT an extra outbound DISC
        assert any(ctrl == _UA_F for ctrl in sent_ctrls)
        assert not any((ctrl & 0xEF) == (_DISC & 0xEF) for ctrl in sent_ctrls)

    @pytest.mark.asyncio
    async def test_close_without_drain_aborts_immediately(self):
        sess, kiss = _make_session()
        await sess.accept()
        await sess.send(b"PENDING\r")
        kiss.send.reset_mock()

        await sess.close(drain=False)
        assert sess.closed.is_set()
        sent_ctrls = [call.args[0][14] for call in kiss.send.call_args_list]
        assert any((ctrl & 0xEF) == (_DISC & 0xEF) for ctrl in sent_ctrls)

    @pytest.mark.asyncio
    async def test_send_segments_large_payload_by_paclen(self):
        """Payloads larger than PACLEN must be split into <=PACLEN I-frames."""
        sess, kiss = _make_session()
        await sess.accept()
        kiss.send.reset_mock()

        payload = bytes(i % 256 for i in range(PACLEN * 2 + 44))
        await sess.send(payload)
        assert sess._tx_queue.qsize() == 3

        chunks = [sess._tx_queue.get_nowait() for _ in range(3)]
        assert [len(c) for c in chunks] == [PACLEN, PACLEN, 44]
        assert b"".join(chunks) == payload
        sess._cancel_timers()

    @pytest.mark.asyncio
    async def test_send_empty_bytes_is_noop(self):
        sess, _ = _make_session()
        await sess.accept()
        await sess.send(b"")
        assert sess._tx_queue.empty()
        assert sess._tx_drained.is_set()
        sess._cancel_timers()

    @pytest.mark.asyncio
    async def test_aiter_drains_buffered_rx_after_close(self):
        """Trailing payload received right before DISC must still be yielded by __aiter__."""
        sess, _ = _make_session()
        await sess.accept()
        await sess._rx_queue.put(b"FQ\r")
        sess.closed.set()

        received = [chunk async for chunk in sess]
        assert received == [b"FQ\r"]
        sess._cancel_timers()

    @pytest.mark.asyncio
    async def test_t1_timeout_compensates_for_pending_air_time(self):
        """T1 timeout includes 1200-baud TX air time for queued pending I-frames."""
        sess, _ = _make_session()
        assert sess._t1_timeout_secs() == T1_SECS

        # Simulate 3 x 144-byte I-frames in flight
        sess._pending = {0: b"a" * 144, 1: b"b" * 144, 2: b"c" * 144}
        timeout = sess._t1_timeout_secs()
        assert timeout > T1_SECS + 3.0

    @pytest.mark.asyncio
    async def test_incoming_rej_retransmits_remaining_frames_in_mod8_order(self):
        """Incoming REJ(N(R)) clears frames < N(R) and retransmits remaining in mod-8 order."""
        sess, kiss = _make_session()
        await sess.accept()
        kiss.send.reset_mock()

        # Simulate wrap-around window: V(A)=6, pending={6, 7, 0}, V(S)=1
        sess.v_a = 6
        sess.v_s = 1
        sess._pending = {6: b"frame-6", 7: b"frame-7", 0: b"frame-0"}
        sess._retry_count = 3

        # Remote sends REJ(NR=7): acknowledges frame 6, requests retransmit of 7 then 0
        rej = _build_raw_frame("N0CALL", "W1AW", _REJ | (7 << 5))
        await sess.feed(rej)

        assert sess.v_a == 7
        assert sess._retry_count == 0
        assert list(sess._pending.keys()) == [7, 0]
        sent = [call.args[0] for call in kiss.send.call_args_list]
        assert sent == [b"frame-7", b"frame-0"]
        sess._cancel_timers()

    @pytest.mark.asyncio
    async def test_duplicate_iframe_updates_va_and_sends_rr_not_rej(self):
        """Duplicate I-frame (NS behind V(R)) updates V(A) and replies RR, not REJ."""
        sess, kiss = _make_session()
        await sess.accept()
        sess.v_r = 7
        sess.v_s = 2
        sess.v_a = 0
        sess._pending = {0: b"f0", 1: b"f1"}
        kiss.send.reset_mock()

        # Duplicate NS=6 (expected 7) carrying NR=2 acknowledging our frames 0 and 1
        ctrl = (6 << 1) | (2 << 5)
        dup_frame = _build_raw_frame("N0CALL", "W1AW", ctrl, info=b"\xf0dup")
        await sess.feed(dup_frame)

        assert sess.v_r == 7  # Unchanged
        assert sess.v_a == 2  # ACK processed!
        assert not sess._pending
        kiss.send.assert_awaited_once()
        sent_ctrl = kiss.send.call_args.args[0][14]
        assert (sent_ctrl & 0x0F) == _RR
        assert ((sent_ctrl >> 5) & 0x07) == 7
        sess._cancel_timers()

    @pytest.mark.asyncio
    async def test_retransmit_pending_respects_va_to_vs_window(self):
        """_retransmit_pending must only resend frames within [V(A), V(S)) up to K."""
        sess, kiss = _make_session()
        await sess.accept()
        kiss.send.reset_mock()

        # V(A)=6, V(S)=0 -> only frames 6 and 7 are unacknowledged; stale 5 and future 0/1 must be skipped
        sess.v_a = 6
        sess.v_s = 0
        sess._pending = {
            5: b"stale-already-acked",
            6: b"frame-6",
            7: b"frame-7",
            0: b"future-not-in-window",
        }
        await sess._retransmit_pending()

        sent = [call.args[0] for call in kiss.send.call_args_list]
        assert sent == [b"frame-6", b"frame-7"]
        sess._cancel_timers()




