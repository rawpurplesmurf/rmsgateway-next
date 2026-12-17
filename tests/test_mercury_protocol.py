"""Unit tests for Rhizomatica Mercury protocol parsers and 14-byte STATION LAYOUT=2 beacon encoding."""

from __future__ import annotations

import pytest

from rmsgateway.mercury import (
    GW_BEACON_HEADER_BYTE,
    GW_BEACON_PAYLOAD_LEN,
    GW_BEACON_SVC_RMS,
    KISS_CMD_MODEM_FRAME,
    KISS_FEND,
    KISS_FESC,
    KISS_TFEND,
    KISS_TFESC,
    MercuryTelemetry,
    center_to_usb_dial_hz,
    decode_callsign_b40,
    decode_gateway_beacon_frame,
    decode_grid4_u16,
    encode_callsign_b40,
    encode_gateway_beacon_frame,
    encode_grid4_u16,
    encode_mercury_kiss_modem_frame,
    is_mercury_unsolicited_line,
    is_valid_service_code,
    kiss_escape,
    kiss_unescape,
    parse_mercury_bitrate_line,
    parse_mercury_buffer_line,
    parse_mercury_connected_line,
    parse_mercury_cwid_line,
    parse_mercury_sn_line,
    parse_mercury_version_line,
)


class TestBase40CallsignAndGrid:
    @pytest.mark.parametrize(
        "callsign",
        ["K7NGS-5", "W1AW", "VE7/K7NGS", "A1", "N0CALL-15", "K7.TEST"],
    )
    def test_base40_callsign_roundtrip(self, callsign: str) -> None:
        raw = encode_callsign_b40(callsign)
        assert len(raw) == 6
        assert decode_callsign_b40(raw) == callsign.upper()

    def test_base40_right_to_left_lsb_is_first_char(self) -> None:
        # Alphabet: 'A'=1 .. 'K'=11 -> value % 40 == 11 for K7NGS-5
        raw = encode_callsign_b40("K7NGS-5")
        val = int.from_bytes(raw, "little")
        assert val % 40 == 11  # 'K'
        assert (val // 40) % 40 == 34  # '7'

    def test_base40_rejects_empty_too_long_or_invalid_chars(self) -> None:
        with pytest.raises(ValueError):
            encode_callsign_b40("")
        with pytest.raises(ValueError):
            encode_callsign_b40("ABCDEFGHIJ")
        with pytest.raises(ValueError):
            encode_callsign_b40("K7NGS$5")
        with pytest.raises(ValueError):
            decode_callsign_b40(b"\x01\x02")

    @pytest.mark.parametrize("grid,expected", [("CN86rx", "CN86"), ("aa00", "AA00"), ("RR99", "RR99")])
    def test_grid4_u16_roundtrip(self, grid: str, expected: str) -> None:
        encoded = encode_grid4_u16(grid)
        assert 1 <= encoded <= 32400
        assert decode_grid4_u16(encoded) == expected

    def test_grid4_cn86_exact_value(self) -> None:
        # C=2, N=13, 8, 6 => ((2*18 + 13)*10 + 8)*10 + 6 + 1 = 4987
        assert encode_grid4_u16("CN86rx") == 4987
        assert decode_grid4_u16(4987) == "CN86"
        assert encode_grid4_u16("") == 0
        assert encode_grid4_u16("ZZ99") == 0
        assert decode_grid4_u16(0) == ""
        assert decode_grid4_u16(99999) == ""

    def test_center_to_usb_dial_hz(self) -> None:
        assert center_to_usb_dial_hz(7_106_500) == 7_105_000
        assert center_to_usb_dial_hz(14_106_500) == 14_105_000
        assert center_to_usb_dial_hz(144_930_000) == 144_930_000  # VHF FM unchanged
        assert center_to_usb_dial_hz(0) == 0


class TestStationLayout2BeaconAndKiss:
    def test_station_layout2_exact_14_bytes_roundtrip(self) -> None:
        frame = encode_gateway_beacon_frame(
            "K7NGS-5",
            dial_freq_hz=7_105_000,
            grid_square="CN86rx",
            bandwidth_hz=2300,
            service_code=GW_BEACON_SVC_RMS,
        )
        assert len(frame) == GW_BEACON_PAYLOAD_LEN
        assert frame[0] == GW_BEACON_HEADER_BYTE  # 0xE2
        # bw=2300 -> token 2; svc=RMS(5) -> (5<<2)|2 = 22 = 0x16
        assert frame[13] == 0x16

        decoded = decode_gateway_beacon_frame(frame)
        assert decoded == {
            "callsign": "K7NGS-5",
            "dial_freq_hz": 7_105_000,
            "grid_square": "CN86",
            "bandwidth_hz": 2300,
            "service_code": GW_BEACON_SVC_RMS,
        }

    def test_decode_rejects_bad_len_or_header(self) -> None:
        with pytest.raises(ValueError):
            decode_gateway_beacon_frame(b"\xe2\x00")
        with pytest.raises(ValueError):
            decode_gateway_beacon_frame(b"\xe1" + b"\x00" * 13)

    def test_kiss_escape_unescape_and_modem_frame(self) -> None:
        payload = bytes([0xE2, KISS_FEND, 0x11, KISS_FESC, 0x22, KISS_TFEND, KISS_TFESC])
        escaped = kiss_escape(payload)
        assert KISS_FEND not in escaped
        assert bytes([KISS_FESC, KISS_TFEND]) in escaped
        assert bytes([KISS_FESC, KISS_TFESC]) in escaped
        assert kiss_unescape(escaped) == payload

        kiss_frame = encode_mercury_kiss_modem_frame(payload)
        assert kiss_frame[0] == KISS_FEND
        assert kiss_frame[1] == KISS_CMD_MODEM_FRAME  # 0x03
        assert kiss_frame[-1] == KISS_FEND
        assert kiss_unescape(kiss_frame[2:-1]) == payload


class TestMercuryLineParsers:
    def test_unsolicited_lines(self) -> None:
        for line in (
            "PTT ON",
            "PTT OFF",
            "BUSY ON",
            "BUSY OFF",
            "PENDING",
            "CANCELPENDING",
            "DISCONNECTED",
            "IAMALIVE",
            "ENCRYPTED LINK",
            "UNENCRYPTED LINK",
            "CONNECTED W1AW K7NGS-5 2300",
            "BUFFER 128",
            "SN 12.5",
            "BITRATE (16) 450 BPS",
            "REGISTERED K7NGS-5",
            "CQFRAME W1AW 2300",
            "IDSENT K7NGS-5",
            "IDHEARD W1AW 9.2",
            "MONITOR test",
        ):
            assert is_mercury_unsolicited_line(line)
        assert not is_mercury_unsolicited_line("OK")
        assert not is_mercury_unsolicited_line("WRONG")
        assert not is_mercury_unsolicited_line("VERSION MERCURY HF v4.9.0")

    def test_parsers(self) -> None:
        assert (
            parse_mercury_version_line("VERSION MERCURY HF v4.9.0 (Mercury v1.9.28)")
            == "MERCURY HF v4.9.0 (Mercury v1.9.28)"
        )
        assert (
            parse_mercury_version_line("VARA version 4.9.0 registered")
            == "VARA version 4.9.0 registered"
        )
        assert parse_mercury_version_line("OK") is None

        assert parse_mercury_connected_line("CONNECTED W1AW K7NGS-5 500") == ("W1AW", "K7NGS-5", 500)
        assert parse_mercury_connected_line("CONNECTED W1AW K7NGS-5") == ("W1AW", "K7NGS-5", 2300)
        assert parse_mercury_connected_line("CONNECTED W1AW") is None

        assert parse_mercury_buffer_line("BUFFER 256") == 256
        assert parse_mercury_buffer_line("BUFFER bad") is None

        assert parse_mercury_sn_line("SN -3.5") == pytest.approx(-3.5)
        assert parse_mercury_sn_line("SN nan") is None

        assert parse_mercury_bitrate_line("BITRATE (16) 450 BPS") == (16, "DATAC16", 450)
        assert parse_mercury_bitrate_line("BITRATE (103) 50 BPS") == (103, "MFSK500", 50)
        assert parse_mercury_bitrate_line("BITRATE 1200") == (None, "", 1200)
        assert parse_mercury_bitrate_line("NOPE") is None

        assert parse_mercury_cwid_line("CWID ON") is True
        assert parse_mercury_cwid_line("CWID OFF") is False
        assert parse_mercury_cwid_line("WRONG") is None

        assert is_valid_service_code("MERCURY")
        assert is_valid_service_code("PUBLIC")
        assert not is_valid_service_code("BAD SPACE")
        assert not is_valid_service_code("BAD\r\n")

    def test_telemetry_reset_and_dict(self) -> None:
        t = MercuryTelemetry(local_call="K7NGS-5")
        t.state = "CONNECTED"
        t.ptt = True
        t.remote_call = "W1AW"
        t.tx_backlog_bytes = 512
        t.mode_code = 16
        t.waveform = "DATAC16"
        t.bitrate_bps = 450
        t.encrypted = True
        d = t.to_dict()
        assert d["waveform"] == "DATAC16"
        assert d["encrypted"] is True
        t.reset_for_disconnect()
        assert t.state == "DISCONNECTED"
        assert t.remote_call == ""
        assert t.tx_backlog_bytes == 0
        assert t.encrypted is False
