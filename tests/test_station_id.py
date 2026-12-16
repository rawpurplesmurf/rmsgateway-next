"""Tests for station_id.py — FCC station identification frame builder."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from rmsgateway.station_id import ID_INTERVAL, StationID, _build_id_frame


class TestBuildIdFrame:
    def test_frame_is_bytes(self):
        assert isinstance(_build_id_frame("W1AW"), bytes)

    def test_frame_minimum_length(self):
        # 7 dest + 7 src + 1 ctrl + 1 PID + info > 16
        frame = _build_id_frame("W1AW")
        assert len(frame) > 16

    def test_ctrl_byte_is_ui(self):
        frame = _build_id_frame("W1AW")
        ctrl = frame[14]  # after dest(7) + src(7)
        assert ctrl == 0x03  # UI frame

    def test_pid_no_layer3(self):
        frame = _build_id_frame("W1AW")
        pid = frame[15]
        assert pid == 0xF0

    def test_info_contains_callsign(self):
        frame = _build_id_frame("W1AW")
        info = frame[16:].decode("ascii")
        assert "W1AW" in info

    def test_info_contains_gateway_label(self):
        frame = _build_id_frame("N0CALL")
        info = frame[16:].decode("ascii")
        assert "Winlink" in info
        assert "Gateway" in info

    def test_callsign_uppercased(self):
        frame_lower = _build_id_frame("w1aw")
        frame_upper = _build_id_frame("W1AW")
        assert frame_lower == frame_upper

    def test_dest_field_is_id(self):
        frame = _build_id_frame("W1AW")
        # dest field: first 6 bytes are ASCII callsign shifted left 1
        dest_chars = "".join(chr(b >> 1) for b in frame[:6])
        assert dest_chars.strip() == "ID"

    def test_short_callsign_ok(self):
        frame = _build_id_frame("KD9")
        assert len(frame) > 16

    def test_ssid_in_info(self):
        """The full callsign including SSID should appear in the info field."""
        frame = _build_id_frame("W1AW-5")
        info = frame[16:].decode("ascii")
        assert "W1AW-5" in info

    def test_deterministic(self):
        assert _build_id_frame("W1AW") == _build_id_frame("W1AW")


class TestStationID:
    def _make_kiss(self) -> MagicMock:
        kiss = MagicMock()
        kiss.send = AsyncMock()
        return kiss

    @pytest.mark.asyncio
    async def test_identify_now_sends_frame(self):
        kiss = self._make_kiss()
        sid = StationID(kiss, "W1AW")
        await sid.identify_now()
        kiss.send.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_identify_now_sends_correct_frame(self):
        kiss = self._make_kiss()
        sid = StationID(kiss, "W1AW")
        await sid.identify_now()
        sent = kiss.send.call_args[0][0]
        assert sent == _build_id_frame("W1AW")

    @pytest.mark.asyncio
    async def test_identify_now_handles_kiss_error(self):
        kiss = self._make_kiss()
        kiss.send = AsyncMock(side_effect=OSError("pipe broken"))
        sid = StationID(kiss, "W1AW")
        # Should not raise — logged as warning
        await sid.identify_now()

    @pytest.mark.asyncio
    async def test_stop_sets_flag(self):
        kiss = self._make_kiss()
        sid = StationID(kiss, "W1AW")
        assert sid._stopping is False
        await sid.stop()
        assert sid._stopping is True

    @pytest.mark.asyncio
    async def test_run_calls_identify_immediately(self):
        """run() must call identify_now before sleeping. Cancel after first call."""
        kiss = self._make_kiss()
        sid = StationID(kiss, "W1AW")

        task = asyncio.create_task(sid.run())
        # Give the event loop one tick so identify_now is awaited
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        # By now, identify_now has been called; cancel the long sleep
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

        assert kiss.send.await_count >= 1

    @pytest.mark.asyncio
    async def test_run_stops_when_cancelled(self):
        """Cancelling the task should break out of the sleep cleanly."""
        kiss = self._make_kiss()
        sid = StationID(kiss, "W1AW")

        task = asyncio.create_task(sid.run())
        await asyncio.sleep(0.02)
        task.cancel()
        # run() catches CancelledError on the sleep and breaks cleanly
        await asyncio.gather(task, return_exceptions=True)

    def test_id_interval_under_10_minutes(self):
        """FCC Part 97.119 compliance: must ID at least every 10 minutes."""
        assert ID_INTERVAL < 600

    def test_frame_cached_on_init(self):
        kiss = self._make_kiss()
        sid = StationID(kiss, "W1AW")
        assert sid._frame == _build_id_frame("W1AW")

    @pytest.mark.asyncio
    async def test_identify_now_skips_when_disabled(self):
        kiss = self._make_kiss()
        sid = StationID(kiss, "W1AW")
        sid.update_settings(enabled=False)
        sent = await sid.identify_now()
        assert sent is False
        kiss.send.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_identify_now_force_sends_when_disabled(self):
        kiss = self._make_kiss()
        sid = StationID(kiss, "W1AW")
        sid.update_settings(enabled=False)
        sent = await sid.identify_now(trigger="manual", force=True)
        assert sent is True
        kiss.send.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_identify_now_skips_session_end_when_disabled(self):
        kiss = self._make_kiss()
        sid = StationID(kiss, "W1AW")
        sid.update_settings(beacon_on_session_end=False)
        sent = await sid.identify_now(trigger="session-end")
        assert sent is False
        kiss.send.assert_not_awaited()

    def test_update_settings_clamps_interval_and_updates_message(self):
        from rmsgateway.event_log import EventLog
        kiss = self._make_kiss()
        el = EventLog()
        sid = StationID(kiss, "W1AW", event_log=el)
        sid.update_settings(
            enabled=False,
            interval_secs=10,
            beacon_on_session_end=False,
            message="W1AW Custom Gateway",
        )
        assert sid.enabled is False
        assert sid.interval_secs == 30
        assert sid.beacon_on_session_end is False
        assert sid.message == "W1AW Custom Gateway"
        assert b"W1AW Custom Gateway" in sid._frame
        assert len(el) == 1
        assert "stopped" in el.to_list()[0]["description"]


class TestStationIDEventLog:
    """Cover the event_log recording paths in identify_now()."""

    def _make_kiss(self):
        from unittest.mock import AsyncMock, MagicMock
        kiss = MagicMock()
        kiss.send = AsyncMock()
        return kiss

    @pytest.mark.asyncio
    async def test_identify_now_records_beacon_success(self):
        from rmsgateway.event_log import EventLog
        kiss = self._make_kiss()
        el = EventLog()
        sid = StationID(kiss, "W1AW", event_log=el)
        await sid.identify_now(trigger="startup")

        assert len(el) == 1
        entry = el.to_list()[0]
        assert entry["kind"] == "beacon"
        assert entry["status"] == "ok"
        assert "startup" in entry["description"]

    @pytest.mark.asyncio
    async def test_identify_now_records_beacon_failure(self):
        from unittest.mock import AsyncMock

        from rmsgateway.event_log import EventLog
        kiss = self._make_kiss()
        kiss.send = AsyncMock(side_effect=OSError("tx error"))
        el = EventLog()
        sid = StationID(kiss, "W1AW", event_log=el)
        await sid.identify_now(trigger="periodic")

        assert len(el) == 1
        entry = el.to_list()[0]
        assert entry["status"] == "error"
        assert "tx error" in entry["detail"]
