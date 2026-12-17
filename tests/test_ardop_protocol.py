"""Unit tests for ARDOP (`ardopcf`) protocol framing, deframer, and command parsers."""

from __future__ import annotations

import struct

import pytest

from rmsgateway.ardop import (
    ARDOP_MAX_TX_CHUNK,
    ArdopDataDeframer,
    ArdopTelemetry,
    arq_bw_to_hz,
    command_reply_matches,
    encode_ardop_data_frames,
    is_ardop_unsolicited_line,
    is_valid_grid_square,
    is_valid_service_code,
    parse_ardop_buffer_line,
    parse_ardop_connected_line,
    parse_ardop_inputpeaks_line,
    parse_ardop_newstate_line,
    parse_ardop_target_line,
    parse_ardop_version_line,
    parse_aux_callsigns,
)


class TestArdopDataFraming:
    def test_encode_tx_frames_big_endian_length_and_chunking(self) -> None:
        assert encode_ardop_data_frames(b"") == []
        small = encode_ardop_data_frames(b"HELLO")
        assert small == [struct.pack(">H", 5) + b"HELLO"]

        big_payload = bytes(range(256)) * 10  # 2560 B -> 1024 + 1024 + 512
        frames = encode_ardop_data_frames(big_payload)
        assert len(frames) == 3
        assert len(frames[0]) == 2 + ARDOP_MAX_TX_CHUNK
        assert len(frames[1]) == 2 + ARDOP_MAX_TX_CHUNK
        assert len(frames[2]) == 2 + 512
        reconstructed = b"".join(f[2:] for f in frames)
        assert reconstructed == big_payload
        assert struct.unpack(">H", frames[0][:2])[0] == 1024
        assert struct.unpack(">H", frames[2][:2])[0] == 512

    def test_deframer_handles_split_reads_and_multiple_tags(self) -> None:
        def _pack(tag: bytes, payload: bytes) -> bytes:
            return struct.pack(">H", len(tag) + len(payload)) + tag + payload

        stream = (
            _pack(b"ARQ", b"[WL2K-5.0]\r")
            + _pack(b"IDF", b"W1AW:[FN31pr]")
            + _pack(b"FEC", b"broadcast")
            + _pack(b"ERR", b"crc fail")
        )
        deframer = ArdopDataDeframer()
        got: list[tuple[str, bytes]] = []
        # Feed 3 bytes at a time across frame boundaries
        for i in range(0, len(stream), 3):
            got.extend(deframer.feed(stream[i : i + 3]))

        assert got == [
            ("ARQ", b"[WL2K-5.0]\r"),
            ("IDF", b"W1AW:[FN31pr]"),
            ("FEC", b"broadcast"),
            ("ERR", b"crc fail"),
        ]

    def test_deframer_handles_zero_and_short_frames_and_clear(self) -> None:
        deframer = ArdopDataDeframer()
        raw = struct.pack(">H", 0) + struct.pack(">H", 2) + b"AB" + struct.pack(">H", 5) + b"ARQhi"
        assert deframer.feed(raw) == [("ARQ", b"hi")]
        deframer.feed(b"\x00\x10partial")
        deframer.clear()
        assert deframer.feed(b"") == []


class TestArdopCommandAndValidators:
    def test_command_reply_matches(self) -> None:
        assert command_reply_matches("INITIALIZE", "INITIALIZE")
        assert command_reply_matches("VERSION", "VERSION ARDOPCF_1.0.4.1.3")
        assert command_reply_matches("MYCALL K7NGS-5", "MYCALL now K7NGS-5")
        assert command_reply_matches("PROTOCOLMODE ARQ", "PROTOCOLMODE now ARQ")
        assert command_reply_matches("STATE", "STATE DISC")
        assert command_reply_matches("BUFFER", "BUFFER 0")
        assert command_reply_matches("DISCONNECT", "DISCONNECT NOW TRUE")
        assert command_reply_matches("SENDID", "SENDID")
        assert command_reply_matches("SENDID", "FAULT Cannot send ID when not DISC")
        assert not command_reply_matches("MYCALL K7NGS-5", "INPUTPEAKS -100 100")
        assert not command_reply_matches("STATE", "NEWSTATE IRS")

    def test_unsolicited_lines(self) -> None:
        for line in (
            "PTT TRUE",
            "PTT FALSE",
            "BUSY TRUE",
            "BUSY FALSE",
            "PENDING",
            "CANCELPENDING",
            "DISCONNECTED",
            "NEWSTATE IRS",
            "TARGET K7NGS-5",
            "CONNECTED W1AW 2000",
            "BUFFER 100",
            "INPUTPEAKS -12000 12000",
            "STATUS ARQ Call Received",
            "REJECTEDBUSY W1AW",
            "REJECTEDBW W1AW",
            "RDY",
        ):
            assert is_ardop_unsolicited_line(line)
        assert not is_ardop_unsolicited_line("MYCALL now K7NGS-5")

    def test_parsers_and_validators(self) -> None:
        assert parse_ardop_version_line("VERSION ARDOPCF_1.0.4.1.3") == "ARDOPCF_1.0.4.1.3"
        assert parse_ardop_connected_line("CONNECTED W1AW-1 500") == ("W1AW-1", 500)
        assert parse_ardop_connected_line("CONNECTED W1AW") == ("W1AW", 2000)
        assert parse_ardop_connected_line("CONNECTED") is None
        assert parse_ardop_target_line("TARGET K7NGS-5") == "K7NGS-5"
        assert parse_ardop_buffer_line("BUFFER 320") == 320
        assert parse_ardop_buffer_line("BUFFER x") is None
        assert parse_ardop_newstate_line("NEWSTATE ISS") == "ISS"
        assert parse_ardop_newstate_line("STATE DISC") == "DISC"
        assert parse_ardop_inputpeaks_line("INPUTPEAKS -2100 2200") == (-2100, 2200)
        assert parse_ardop_inputpeaks_line("INPUTPEAKS bad") is None

        assert arq_bw_to_hz("200MAX") == 200
        assert arq_bw_to_hz("500FORCED") == 500
        assert arq_bw_to_hz("1000MAX") == 1000
        assert arq_bw_to_hz("2000MAX") == 2000

        assert is_valid_grid_square("CN86")
        assert is_valid_grid_square("CN86rx")
        assert is_valid_grid_square("CN86rx42")
        assert not is_valid_grid_square("ZZ99")
        assert not is_valid_grid_square("CN86\r")

        assert is_valid_service_code("PUBLIC")
        assert not is_valid_service_code("BAD SPACE")

        assert parse_aux_callsigns("K7NGS-10, W1AW-1 K7NGS-10") == ("K7NGS-10", "W1AW-1")
        with pytest.raises(ValueError):
            parse_aux_callsigns("BAD CALL!")
        with pytest.raises(ValueError):
            parse_aux_callsigns([f"W1AW-{i}" for i in range(11)])

    def test_telemetry_reset_and_dict(self) -> None:
        t = ArdopTelemetry(local_call="K7NGS-5")
        t.state = "ISS"
        t.ptt = True
        t.remote_call = "W1AW"
        t.target_call = "K7NGS-5"
        t.tx_backlog_bytes = 200
        d = t.to_dict()
        assert d["state"] == "ISS"
        t.reset_for_disconnect()
        assert t.state == "DISC"
        assert t.remote_call == ""
        assert t.tx_backlog_bytes == 0
