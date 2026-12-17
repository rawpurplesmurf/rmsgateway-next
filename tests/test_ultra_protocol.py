"""Unit tests for ProjectUltra (ultra_tnc) protocol parsers, validators, and telemetry."""

from __future__ import annotations

import pytest

from rmsgateway.ultra import (
    DEFAULT_ULTRA_PORT,
    VALID_BANDWIDTHS,
    UltraTelemetry,
    is_unsolicited_line,
    is_valid_callsign,
    is_valid_host,
    parse_bitrate_line,
    parse_buffer_line,
    parse_connected_line,
    parse_secondary_callsigns,
    parse_sn_line,
    parse_stats_line,
    parse_telemetry_line,
    parse_version_line,
    strip_ssid,
)


class TestValidators:
    def test_defaults_and_constants(self) -> None:
        assert DEFAULT_ULTRA_PORT == 8300
        assert frozenset({500, 2300, 2750}) == VALID_BANDWIDTHS

    @pytest.mark.parametrize(
        "callsign",
        ["K7NGS", "K7NGS-5", "W1AW-15", "VE7DIE-0", "N0CALL-10", "k7ngs-7"],
    )
    def test_valid_callsigns(self, callsign: str) -> None:
        assert is_valid_callsign(callsign) is True

    @pytest.mark.parametrize(
        "bad",
        ["", "AB", "K7NGS-16", "K7NGS-99", "BAD CALL", "K7NGS\r\n", "TOO_LONG_CALL"],
    )
    def test_invalid_callsigns(self, bad: str) -> None:
        assert is_valid_callsign(bad) is False

    @pytest.mark.parametrize(
        "host",
        ["shack.localdomain", "192.168.0.43", "127.0.0.1", "ultra-tnc.hamradio.svc", "::1"],
    )
    def test_valid_hosts(self, host: str) -> None:
        assert is_valid_host(host) is True

    @pytest.mark.parametrize("bad", ["", "   ", "host with space", "bad\r\nhost", "host;rm"])
    def test_invalid_hosts(self, bad: str) -> None:
        assert is_valid_host(bad) is False

    def test_strip_ssid(self) -> None:
        assert strip_ssid("k7ngs-5") == "K7NGS"
        assert strip_ssid("W1AW") == "W1AW"
        assert strip_ssid(" VE7DIE-10 ") == "VE7DIE"

    def test_parse_secondary_callsigns_string_and_list(self) -> None:
        assert parse_secondary_callsigns("") == ()
        assert parse_secondary_callsigns("k7ngs-10, w1aw-5  k7ngs-10") == (
            "K7NGS-10",
            "W1AW-5",
        )
        assert parse_secondary_callsigns(["N0CALL-1", "N0CALL-2"]) == ("N0CALL-1", "N0CALL-2")

    def test_parse_secondary_callsigns_errors(self) -> None:
        with pytest.raises(ValueError, match="At most 4"):
            parse_secondary_callsigns(["A1A-1", "A1A-2", "A1A-3", "A1A-4", "A1A-5"])
        with pytest.raises(ValueError, match="Invalid ProjectUltra secondary callsign"):
            parse_secondary_callsigns("K7NGS-10, BAD!CALL")


class TestLineParsers:
    def test_is_unsolicited_line(self) -> None:
        for line in (
            "IAMALIVE",
            "PTT ON",
            "PTT OFF",
            "BUSY ON",
            "BUSY OFF",
            "PENDING",
            "CANCELPENDING",
            "DISCONNECTED",
            "CONNECTED W1AW K7NGS-5 2300",
            "BUFFER 1024",
            "SN 11.5",
            "BITRATE 2400",
            "MONITOR 10.2 BPSK",
            "PONG W1AW 9.4",
            "PING W1AW",
        ):
            assert is_unsolicited_line(line) is True, f"Expected unsolicited: {line}"

        for sync_reply in ("OK", "WRONG", "VERSION ULTRA 0.3.2", "TELEMETRY {}", "STATS tx=1"):
            assert is_unsolicited_line(sync_reply) is False

    def test_parse_version_line(self) -> None:
        assert parse_version_line("VERSION ULTRA 0.3.1-gb") == "ULTRA 0.3.1-gb"
        assert parse_version_line("VERSION 1.0") == "1.0"
        assert parse_version_line("OK") is None

    def test_parse_connected_line(self) -> None:
        assert parse_connected_line("CONNECTED w1aw k7ngs-5 2300") == ("W1AW", "K7NGS-5", 2300)
        assert parse_connected_line("CONNECTED W1AW K7NGS-5") == ("W1AW", "K7NGS-5", 2300)
        assert parse_connected_line("CONNECTED W1AW K7NGS-5 bogus") == ("W1AW", "K7NGS-5", 2300)
        assert parse_connected_line("CONNECTED ONLYONE") is None
        assert parse_connected_line("DISCONNECTED") is None

    def test_parse_buffer_line(self) -> None:
        assert parse_buffer_line("BUFFER 0") == 0
        assert parse_buffer_line("BUFFER 4096") == 4096
        assert parse_buffer_line("BUFFER -5") == 0
        assert parse_buffer_line("BUFFER abc") is None
        assert parse_buffer_line("OK") is None

    def test_parse_sn_line(self) -> None:
        assert parse_sn_line("SN 12.5") == pytest.approx(12.5)
        assert parse_sn_line("SN -3.2") == pytest.approx(-3.2)
        assert parse_sn_line("SN nan") is None
        assert parse_sn_line("SN nope") is None
        assert parse_sn_line("OK") is None

    def test_parse_bitrate_line(self) -> None:
        assert parse_bitrate_line("BITRATE 3450") == 3450
        assert parse_bitrate_line("BITRATE (0) 2400 BPS") == 2400
        assert parse_bitrate_line("BITRATE -10") is None
        assert parse_bitrate_line("BITRATE bad") is None
        assert parse_bitrate_line("OK") is None

    def test_parse_stats_line(self) -> None:
        fields = parse_stats_line(
            "STATS frames_sent=9 frames_recv=4 retx=1 snr=14.2 bps=2400"
        )
        assert fields == {
            "frames_sent": "9",
            "frames_recv": "4",
            "retx": "1",
            "snr": "14.2",
            "bps": "2400",
        }
        assert parse_stats_line("OK") is None

    def test_parse_telemetry_line(self) -> None:
        obj = parse_telemetry_line('TELEMETRY {"state":"CONNECTED","snr_db":11.2,"ptt":true}')
        assert obj == {"state": "CONNECTED", "snr_db": 11.2, "ptt": True}
        assert parse_telemetry_line("TELEMETRY [1,2,3]") is None
        assert parse_telemetry_line("TELEMETRY {bad") is None
        assert parse_telemetry_line("WRONG") is None


class TestUltraTelemetry:
    def test_update_from_telemetry_json_and_reset(self) -> None:
        t = UltraTelemetry()
        t.update_from_telemetry_json(
            {
                "state": "connected",
                "ptt": True,
                "busy": True,
                "listen": True,
                "bw_hz": 2750,
                "local_call": "k7ngs-5",
                "remote_call": "w1aw",
                "waveform": "OFDM",
                "data_mod": "QPSK",
                "data_rate": "R1/2",
                "snr_db": 13.4,
                "snr_valid": True,
                "phy_bps": 2800,
                "tx_backlog_bytes": 512,
                "rx_audio_stalled": True,
                "rx_stall_recoveries": 2,
                "build_version": "0.3.2-gb",
                "arq": {
                    "frames_sent": 10,
                    "frames_received": 8,
                    "retx": 1,
                    "timeouts": 0,
                    "failed": 0,
                    "out_of_order": 0,
                },
            }
        )
        d = t.to_dict()
        assert d["state"] == "CONNECTED"
        assert d["ptt"] is True
        assert d["busy"] is True
        assert d["listen"] is True
        assert d["bw_hz"] == 2750
        assert d["local_call"] == "K7NGS-5"
        assert d["remote_call"] == "W1AW"
        assert d["waveform"] == "OFDM"
        assert d["modulation"] == "QPSK"
        assert d["code_rate"] == "R1/2"
        assert d["snr_db"] == pytest.approx(13.4)
        assert d["snr_valid"] is True
        assert d["phy_bps"] == 2800
        assert d["tx_backlog_bytes"] == 512
        assert d["rx_audio_stalled"] is True
        assert d["rx_stall_recoveries"] == 2
        assert d["build_version"] == "0.3.2-gb"
        assert d["arq"]["frames_sent"] == 10
        assert d["arq"]["frames_received"] == 8
        assert d["arq"]["retx"] == 1

        t.reset_for_disconnect()
        assert t.state == "DISCONNECTED"
        assert t.ptt is False
        assert t.busy is False
        assert t.remote_call == ""
        assert t.tx_backlog_bytes == 0

    def test_update_from_stats_fields(self) -> None:
        t = UltraTelemetry()
        t.update_from_stats_fields(
            {
                "snr": "8.5",
                "snr_source": "connected",
                "bps": "1200",
                "backlog": "128",
                "mode": "MC-DPSK",
                "mod": "DQPSK",
                "rate": "R1/2",
                "frames_sent": "12",
                "frames_recv": "11",
                "retx": "2",
                "timeouts": "1",
                "failed": "0",
                "out_of_order": "1",
            }
        )
        assert t.snr_db == pytest.approx(8.5)
        assert t.snr_valid is True
        assert t.snr_source == "connected"
        assert t.phy_bps == 1200
        assert t.tx_backlog_bytes == 128
        assert t.waveform == "MC-DPSK"
        assert t.modulation == "DQPSK"
        assert t.code_rate == "R1/2"
        assert t.arq.frames_sent == 12
        assert t.arq.frames_received == 11
        assert t.arq.retx == 2
        assert t.arq.out_of_order == 1
