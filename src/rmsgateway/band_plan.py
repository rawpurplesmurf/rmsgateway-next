"""
US FCC Part 97 Automatically Controlled Digital Station (ACDS) Band-Plan Guardrails.

Enforces 47 CFR § 97.221(b), § 97.305, and § 97.307(f)(3) across all amateur bands
(`160m` through `70cm`) so an unattended Winlink RMS gateway cannot be configured,
beaconed on RF, or advertised on `api.winlink.org` outside legal segments or inside
protected allocations (60m, 160m, CW-only, FT8/FT4/JS8/WSPR, 14.100 MHz IBP beacons,
Phone, 144.390 MHz APRS, Amateur Satellites, and FM simplex calling channels).

Set `BAND_PLAN_REGION=NONE` for non-US operators who follow another administration's
band plan. Defaults to `US`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

VALID_BAND_PLAN_REGIONS: frozenset[str] = frozenset({"US", "NONE"})
MAX_HF_LEGAL_BW_HZ: int = 2800
MAX_30M_POWER_WATTS: int = 200
USB_CENTER_OFFSET_HZ: int = 1500


@dataclass(frozen=True)
class ExclusionZone:
    low_hz: int
    high_hz: int
    reason: str


@dataclass(frozen=True)
class LegalSegment:
    segment_id: str
    label: str
    low_hz: int
    high_hz: int
    max_bw_hz: int
    is_fm: bool = False


@dataclass(frozen=True)
class BandRule:
    band: str
    label: str
    band_low_hz: int
    band_high_hz: int
    max_bw_hz: int
    max_power_watts: int | None
    suggested_center_hz: int
    suggested_bw_hz: int
    exclusions: tuple[ExclusionZone, ...]
    segments: tuple[LegalSegment, ...]
    summary: str


@dataclass(frozen=True)
class BandPlanResult:
    valid: bool
    region: str
    band: str
    center_freq_hz: int
    occupied_bw_hz: int
    low_edge_hz: int
    high_edge_hz: int
    segment_id: str | None = None
    segment_label: str | None = None
    rule_ref: str = "47 CFR § 97.221(b)"
    error: str | None = None
    suggested_center_hz: int | None = None
    suggested_bw_hz: int | None = None
    legal_dial_range: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "region": self.region,
            "band": self.band,
            "center_freq_hz": self.center_freq_hz,
            "occupied_bw_hz": self.occupied_bw_hz,
            "low_edge_hz": self.low_edge_hz,
            "high_edge_hz": self.high_edge_hz,
            "segment_id": self.segment_id,
            "segment_label": self.segment_label,
            "rule_ref": self.rule_ref,
            "error": self.error,
            "suggested_center_hz": self.suggested_center_hz,
            "suggested_bw_hz": self.suggested_bw_hz,
            "legal_dial_range": self.legal_dial_range,
        }


class BandPlanViolationError(ValueError):
    """Raised when a configured frequency, bandwidth, or power violates the active band plan."""

    def __init__(self, result: BandPlanResult) -> None:
        super().__init__(result.error or "Frequency violates active band plan")
        self.result = result


US_ACDS_BAND_RULES: dict[str, BandRule] = {
    "80m": BandRule(
        band="80m",
        label="80 Meters (3.500–4.000 MHz)",
        band_low_hz=3_500_000,
        band_high_hz=4_000_000,
        max_bw_hz=2750,
        max_power_watts=1500,
        suggested_center_hz=3_596_500,
        suggested_bw_hz=2300,
        exclusions=(
            ExclusionZone(3_500_000, 3_525_000, "80m CW-only DX window (3.500–3.525 MHz)"),
            ExclusionZone(3_525_000, 3_572_000, "80m CW telegraphy subband (3.525–3.572 MHz)"),
            ExclusionZone(
                3_572_000, 3_581_000, "80m FT8/FT4/JS8Call watering hole (3.572–3.581 MHz)"
            ),
            ExclusionZone(3_600_000, 4_000_000, "80m Phone/SSB allocation (3.600–4.000 MHz)"),
        ),
        segments=(
            LegalSegment(
                "80m-acds",
                "80m ACDS (3.585–3.600 MHz, 47 CFR § 97.221(b))",
                3_585_000,
                3_600_000,
                2750,
            ),
        ),
        summary="3.5850–3.6000 MHz (USB dial 3.5850–3.5973 MHz @ 2300 Hz)",
    ),
    "40m": BandRule(
        band="40m",
        label="40 Meters (7.000–7.300 MHz)",
        band_low_hz=7_000_000,
        band_high_hz=7_300_000,
        max_bw_hz=2750,
        max_power_watts=1500,
        suggested_center_hz=7_103_500,
        suggested_bw_hz=2300,
        exclusions=(
            ExclusionZone(7_000_000, 7_040_000, "40m CW-only allocation (7.000–7.040 MHz)"),
            ExclusionZone(7_046_500, 7_050_000, "40m FT4 watering hole (7.0475 MHz)"),
            ExclusionZone(
                7_073_000, 7_081_000, "40m FT8 (7.074) & JS8Call (7.078 MHz) watering holes"
            ),
            ExclusionZone(7_125_000, 7_300_000, "40m Phone/SSB allocation (7.125–7.300 MHz)"),
        ),
        segments=(
            LegalSegment(
                "40m-acds",
                "40m ACDS (7.100–7.105 MHz, 47 CFR § 97.221(b))",
                7_100_000,
                7_105_000,
                2750,
            ),
        ),
        summary="7.1000–7.1050 MHz (USB dial 7.1000–7.1023 MHz @ 2300 Hz)",
    ),
    "30m": BandRule(
        band="30m",
        label="30 Meters (10.100–10.150 MHz)",
        band_low_hz=10_100_000,
        band_high_hz=10_150_000,
        max_bw_hz=500,
        max_power_watts=MAX_30M_POWER_WATTS,
        suggested_center_hz=10_143_500,
        suggested_bw_hz=500,
        exclusions=(
            ExclusionZone(10_100_000, 10_130_000, "30m CW-only subband (10.100–10.130 MHz)"),
            ExclusionZone(10_130_000, 10_133_000, "30m JS8Call watering hole (10.130–10.133 MHz)"),
            ExclusionZone(
                10_135_000, 10_142_000, "30m FT8/WSPR/FT4 watering holes (10.135–10.142 MHz)"
            ),
        ),
        segments=(
            LegalSegment(
                "30m-acds-narrow",
                "30m ACDS Narrowband <=500 Hz (10.142–10.150 MHz, 47 CFR § 97.221(b))",
                10_142_000,
                10_150_000,
                500,
            ),
        ),
        summary=(
            "10.1420–10.1500 MHz, <=500 Hz max, <=200 W PEP "
            "(USB dial 10.1408–10.1482 MHz @ 500 Hz)"
        ),
    ),
    "20m": BandRule(
        band="20m",
        label="20 Meters (14.000–14.350 MHz)",
        band_low_hz=14_000_000,
        band_high_hz=14_350_000,
        max_bw_hz=2750,
        max_power_watts=1500,
        suggested_center_hz=14_106_500,
        suggested_bw_hz=2300,
        exclusions=(
            ExclusionZone(14_000_000, 14_070_000, "20m CW-only allocation (14.000–14.070 MHz)"),
            ExclusionZone(
                14_073_000, 14_083_000, "20m FT8/JS8Call/FT4 watering holes (14.073–14.083 MHz)"
            ),
            ExclusionZone(14_095_000, 14_097_200, "20m WSPR watering hole (14.0956 MHz)"),
            ExclusionZone(
                14_099_500, 14_100_500, "20m NCDXF/IARU International Beacon Project (14.100 MHz)"
            ),
            ExclusionZone(
                14_112_000, 14_350_000, "20m Phone/SSB & non-ACDS allocation (14.112–14.350 MHz)"
            ),
        ),
        segments=(
            LegalSegment(
                "20m-acds-upper",
                "20m ACDS Upper (14.1005–14.112 MHz, 47 CFR § 97.221(b))",
                14_100_500,
                14_112_000,
                2750,
            ),
            LegalSegment(
                "20m-acds-lower",
                "20m ACDS Lower (14.0972–14.0995 MHz, 47 CFR § 97.221(b))",
                14_097_200,
                14_099_500,
                2300,
            ),
        ),
        summary=(
            "14.1005–14.1120 MHz (USB dial 14.1005–14.1093 MHz @ 2300 Hz; "
            "guards 14.100 MHz IBP)"
        ),
    ),
    "17m": BandRule(
        band="17m",
        label="17 Meters (18.068–18.168 MHz)",
        band_low_hz=18_068_000,
        band_high_hz=18_168_000,
        max_bw_hz=2750,
        max_power_watts=1500,
        suggested_center_hz=18_107_500,
        suggested_bw_hz=2300,
        exclusions=(
            ExclusionZone(18_068_000, 18_100_000, "17m CW-only allocation (18.068–18.100 MHz)"),
            ExclusionZone(
                18_100_000, 18_105_000, "17m FT8/FT4/JS8Call watering holes (18.100–18.105 MHz)"
            ),
            ExclusionZone(18_110_000, 18_168_000, "17m Phone/SSB allocation (18.110–18.168 MHz)"),
        ),
        segments=(
            LegalSegment(
                "17m-acds",
                "17m ACDS (18.105–18.110 MHz, 47 CFR § 97.221(b))",
                18_105_000,
                18_110_000,
                2750,
            ),
        ),
        summary="18.1050–18.1100 MHz (USB dial 18.1050–18.1073 MHz @ 2300 Hz)",
    ),
    "15m": BandRule(
        band="15m",
        label="15 Meters (21.000–21.450 MHz)",
        band_low_hz=21_000_000,
        band_high_hz=21_450_000,
        max_bw_hz=2750,
        max_power_watts=1500,
        suggested_center_hz=21_096_500,
        suggested_bw_hz=2300,
        exclusions=(
            ExclusionZone(21_000_000, 21_070_000, "15m CW-only allocation (21.000–21.070 MHz)"),
            ExclusionZone(
                21_073_000, 21_081_000, "15m FT8/JS8Call watering holes (21.073–21.081 MHz)"
            ),
            ExclusionZone(21_139_000, 21_142_000, "15m FT4 watering hole (21.140 MHz)"),
            ExclusionZone(21_200_000, 21_450_000, "15m Phone/SSB allocation (21.200–21.450 MHz)"),
        ),
        segments=(
            LegalSegment(
                "15m-acds",
                "15m ACDS (21.090–21.100 MHz, 47 CFR § 97.221(b))",
                21_090_000,
                21_100_000,
                2750,
            ),
        ),
        summary="21.0900–21.1000 MHz (USB dial 21.0900–21.0973 MHz @ 2300 Hz)",
    ),
    "12m": BandRule(
        band="12m",
        label="12 Meters (24.890–24.990 MHz)",
        band_low_hz=24_890_000,
        band_high_hz=24_990_000,
        max_bw_hz=2750,
        max_power_watts=1500,
        suggested_center_hz=24_927_500,
        suggested_bw_hz=2300,
        exclusions=(
            ExclusionZone(24_890_000, 24_914_000, "12m CW-only allocation (24.890–24.914 MHz)"),
            ExclusionZone(
                24_914_000, 24_923_000, "12m FT8/FT4/JS8Call watering holes (24.914–24.923 MHz)"
            ),
            ExclusionZone(24_940_000, 24_990_000, "12m Phone/SSB allocation (24.940–24.990 MHz)"),
        ),
        segments=(
            LegalSegment(
                "12m-acds",
                "12m ACDS (24.925–24.930 MHz, 47 CFR § 97.221(b))",
                24_925_000,
                24_930_000,
                2750,
            ),
        ),
        summary="24.9250–24.9300 MHz (USB dial 24.9250–24.9273 MHz @ 2300 Hz)",
    ),
    "10m": BandRule(
        band="10m",
        label="10 Meters (28.000–29.700 MHz)",
        band_low_hz=28_000_000,
        band_high_hz=29_700_000,
        max_bw_hz=2750,
        max_power_watts=1500,
        suggested_center_hz=28_131_500,
        suggested_bw_hz=2300,
        exclusions=(
            ExclusionZone(28_000_000, 28_070_000, "10m CW-only allocation (28.000–28.070 MHz)"),
            ExclusionZone(
                28_073_000, 28_082_000, "10m FT8/JS8Call watering holes (28.073–28.082 MHz)"
            ),
            ExclusionZone(28_179_000, 28_183_000, "10m FT4 watering hole (28.180 MHz)"),
            ExclusionZone(28_190_000, 28_300_000, "10m Propagation Beacons (28.190–28.300 MHz)"),
            ExclusionZone(
                28_300_000, 29_700_000, "10m Phone/Satellite/FM allocation (28.300–29.700 MHz)"
            ),
        ),
        segments=(
            LegalSegment(
                "10m-acds",
                "10m ACDS (28.120–28.189 MHz, 47 CFR § 97.221(b))",
                28_120_000,
                28_189_000,
                2750,
            ),
        ),
        summary="28.1200–28.1890 MHz (USB dial 28.1200–28.1863 MHz @ 2300 Hz; excludes FT4 28.180)",
    ),
    "6m": BandRule(
        band="6m",
        label="6 Meters (50.000–54.000 MHz)",
        band_low_hz=50_000_000,
        band_high_hz=54_000_000,
        max_bw_hz=25000,
        max_power_watts=1500,
        suggested_center_hz=50_335_000,
        suggested_bw_hz=2300,
        exclusions=(
            ExclusionZone(
                50_000_000, 50_300_000, "6m CW, Beacons & Weak-Signal SSB (50.000–50.300 MHz)"
            ),
            ExclusionZone(
                50_300_000, 50_325_000, "6m FT8 (50.313) & FT4 (50.318 MHz) watering holes"
            ),
            ExclusionZone(52_510_000, 52_540_000, "6m National FM Simplex Calling (52.525 MHz)"),
        ),
        segments=(
            LegalSegment(
                "6m-ssb",
                "6m SSB Digital (50.325–50.600 MHz)",
                50_325_000,
                50_600_000,
                2750,
                is_fm=False,
            ),
            LegalSegment(
                "6m-fm",
                "6m FM Packet/Data (50.600–54.000 MHz)",
                50_600_000,
                54_000_000,
                25000,
                is_fm=True,
            ),
        ),
        summary="50.325–50.600 MHz SSB or 50.600–54.000 MHz FM (excludes 52.525 simplex)",
    ),
    "2m": BandRule(
        band="2m",
        label="2 Meters (144.000–148.000 MHz)",
        band_low_hz=144_000_000,
        band_high_hz=148_000_000,
        max_bw_hz=25000,
        max_power_watts=1500,
        suggested_center_hz=144_930_000,
        suggested_bw_hz=12500,
        exclusions=(
            ExclusionZone(
                144_000_000, 144_230_000, "2m CW/EME & Weak-Signal SSB (144.000–144.230 MHz)"
            ),
            ExclusionZone(144_380_000, 144_400_000, "2m North American APRS (144.390 MHz)"),
            ExclusionZone(
                145_800_000, 146_000_000, "2m Amateur Satellite Subband (145.800–146.000 MHz)"
            ),
            ExclusionZone(
                146_505_000, 146_535_000, "2m National FM Voice Simplex Calling (146.520 MHz)"
            ),
        ),
        segments=(
            LegalSegment(
                "2m-ssb",
                "2m Linear SSB Data (144.230–144.275 MHz)",
                144_230_000,
                144_275_000,
                2750,
                is_fm=False,
            ),
            LegalSegment(
                "2m-fm-winlink",
                "2m VHF Packet & FM Data (144.900–145.100 MHz)",
                144_900_000,
                145_100_000,
                25000,
                is_fm=True,
            ),
            LegalSegment(
                "2m-fm-aux",
                "2m Auxiliary FM Data (145.500–145.790 MHz)",
                145_500_000,
                145_790_000,
                25000,
                is_fm=True,
            ),
            LegalSegment(
                "2m-fm-upper",
                "2m Coordinated FM Simplex/Data (146.400–147.590 MHz)",
                146_400_000,
                147_590_000,
                25000,
                is_fm=True,
            ),
        ),
        summary="144.900–145.100, 145.500–145.790, 146.400–147.590 MHz FM; 144.230–144.275 MHz SSB",
    ),
    "1.25m": BandRule(
        band="1.25m",
        label="1.25 Meters (222.000–225.000 MHz)",
        band_low_hz=222_000_000,
        band_high_hz=225_000_000,
        max_bw_hz=25000,
        max_power_watts=1500,
        suggested_center_hz=223_540_000,
        suggested_bw_hz=12500,
        exclusions=(
            ExclusionZone(
                222_000_000, 222_250_000, "1.25m Weak-Signal CW/SSB (222.000–222.250 MHz)"
            ),
            ExclusionZone(
                223_485_000, 223_515_000, "1.25m National FM Simplex Calling (223.500 MHz)"
            ),
        ),
        segments=(
            LegalSegment(
                "1.25m-fm",
                "1.25m FM Packet/Data (222.250–225.000 MHz)",
                222_250_000,
                225_000_000,
                25000,
                is_fm=True,
            ),
        ),
        summary="222.250–225.000 MHz FM (excludes 223.500 MHz simplex calling)",
    ),
    "70cm": BandRule(
        band="70cm",
        label="70 Centimeters (420.000–450.000 MHz)",
        band_low_hz=420_000_000,
        band_high_hz=450_000_000,
        max_bw_hz=25000,
        max_power_watts=1500,
        suggested_center_hz=441_050_000,
        suggested_bw_hz=12500,
        exclusions=(
            ExclusionZone(
                432_000_000, 432_200_000, "70cm EME & Weak-Signal CW/SSB (432.000–432.200 MHz)"
            ),
            ExclusionZone(
                435_000_000, 438_000_000, "70cm Amateur Satellite Subband (435.000–438.000 MHz)"
            ),
            ExclusionZone(
                445_985_000, 446_015_000, "70cm National FM Voice Simplex Calling (446.000 MHz)"
            ),
        ),
        segments=(
            LegalSegment(
                "70cm-ssb",
                "70cm Linear SSB Data (432.220–432.400 MHz)",
                432_220_000,
                432_400_000,
                2750,
                is_fm=False,
            ),
            LegalSegment(
                "70cm-fm-lower",
                "70cm UHF Packet & FM Data (430.000–434.980 MHz)",
                430_000_000,
                434_980_000,
                25000,
                is_fm=True,
            ),
            LegalSegment(
                "70cm-fm-upper",
                "70cm UHF Auxiliary FM Data (438.020–445.975 MHz)",
                438_020_000,
                445_975_000,
                25000,
                is_fm=True,
            ),
        ),
        summary="430.000–434.980 & 438.020–445.975 MHz FM; 432.220–432.400 MHz SSB",
    ),
}


def frequency_to_band(freq_hz: int) -> str:
    """Map an RF frequency in Hz to a standard US amateur band name or 'out-of-band'."""
    if 1_800_000 <= freq_hz <= 2_000_000:
        return "160m"
    if 3_500_000 <= freq_hz <= 4_000_000:
        return "80m"
    if 5_300_000 <= freq_hz <= 5_410_000:
        return "60m"
    if 7_000_000 <= freq_hz <= 7_300_000:
        return "40m"
    if 10_100_000 <= freq_hz <= 10_150_000:
        return "30m"
    if 14_000_000 <= freq_hz <= 14_350_000:
        return "20m"
    if 18_068_000 <= freq_hz <= 18_168_000:
        return "17m"
    if 21_000_000 <= freq_hz <= 21_450_000:
        return "15m"
    if 24_890_000 <= freq_hz <= 24_990_000:
        return "12m"
    if 28_000_000 <= freq_hz <= 29_700_000:
        return "10m"
    if 50_000_000 <= freq_hz <= 54_000_000:
        return "6m"
    if 144_000_000 <= freq_hz <= 148_000_000:
        return "2m"
    if 222_000_000 <= freq_hz <= 225_000_000:
        return "1.25m"
    if 420_000_000 <= freq_hz <= 450_000_000:
        return "70cm"
    return "out-of-band"


def resolve_occupied_bandwidth_hz(
    *,
    transport: str,
    bandwidth_hz: int | None = None,
    arq_bw: str | None = None,
    baud_rate: int | None = None,
    frequency_hz: int = 0,
) -> tuple[int, bool]:
    """Return `(occupied_bw_hz, is_fm)` for the transport and bandwidth configuration."""
    tr = transport.strip().lower()
    if tr == "ax25":
        baud = int(baud_rate or 1200)
        if baud <= 300:
            return 500, False
        if 0 < frequency_hz < 50_000_000:
            return (20_000 if baud >= 9600 else 2300), False
        return (20_000 if baud >= 9600 else 12_500), True
    if tr == "ardop":
        raw = str(arq_bw or "2000MAX").strip().upper()
        if raw.startswith("2000FM") or raw.startswith("FMWIDE"):
            return 12_500, True
        for prefix, bw in (("2000", 2000), ("1000", 1000), ("500", 500), ("200", 200)):
            if raw.startswith(prefix):
                return bw, False
        return 2000, False
    # Mercury & ProjectUltra (SSB OFDM/DPSK)
    bw = int(bandwidth_hz or 2300)
    return bw, False


def _format_legal_dial_range(rule: BandRule, bw_hz: int) -> str | None:
    parts: list[str] = []
    half_bw = bw_hz // 2
    for seg in rule.segments:
        if bw_hz > seg.max_bw_hz:
            continue
        if seg.is_fm:
            parts.append(f"{seg.low_hz / 1e6:.4f}–{seg.high_hz / 1e6:.4f} MHz FM")
        else:
            min_dial = seg.low_hz + half_bw - USB_CENTER_OFFSET_HZ
            max_dial = seg.high_hz - half_bw - USB_CENTER_OFFSET_HZ
            if min_dial <= max_dial:
                parts.append(f"{min_dial / 1e6:.4f}–{max_dial / 1e6:.4f} MHz USB dial")
    return ", ".join(parts) if parts else None


def validate_gateway_frequency(
    frequency_hz: int,
    *,
    transport: str,
    bandwidth_hz: int | None = None,
    arq_bw: str | None = None,
    baud_rate: int | None = None,
    power_watts: int | None = None,
    region: str = "US",
    require_frequency: bool = True,
) -> BandPlanResult:
    """Validate a Winlink RMS gateway center frequency & bandwidth against FCC Part 97.

    Parameters
    ----------
    frequency_hz:
        RF center frequency in Hz (for HF USB, `USB_dial_hz + 1500`).
    transport:
        One of ``"ax25"``, ``"mercury"``, ``"ardop"``, ``"ultra"``.
    region:
        ``"US"`` (default, enforces FCC 47 CFR § 97.221(b) + § 97.305 + § 97.307(f))
        or ``"NONE"`` (international opt-out; only enforces basic physical sanity bounds).
    require_frequency:
        If True, ``frequency_hz <= 0`` is rejected. If False (e.g., disabled transport
        with unset frequency 0), ``frequency_hz == 0`` passes.
    """
    norm_region = str(region or "US").strip().upper()
    if norm_region not in VALID_BAND_PLAN_REGIONS:
        norm_region = "US"

    occ_bw, is_fm = resolve_occupied_bandwidth_hz(
        transport=transport,
        bandwidth_hz=bandwidth_hz,
        arq_bw=arq_bw,
        baud_rate=baud_rate,
        frequency_hz=frequency_hz,
    )
    half_bw = 6000 if is_fm else (occ_bw // 2)
    low_edge = frequency_hz - half_bw if frequency_hz > 0 else 0
    high_edge = frequency_hz + half_bw if frequency_hz > 0 else 0

    if frequency_hz <= 0:
        if not require_frequency:
            return BandPlanResult(
                valid=True,
                region=norm_region,
                band="unset",
                center_freq_hz=0,
                occupied_bw_hz=occ_bw,
                low_edge_hz=0,
                high_edge_hz=0,
            )
        return BandPlanResult(
            valid=False,
            region=norm_region,
            band="unset",
            center_freq_hz=frequency_hz,
            occupied_bw_hz=occ_bw,
            low_edge_hz=0,
            high_edge_hz=0,
            error=(
                "A valid RF center frequency (> 0 Hz) is required before enabling "
                "Winlink channel reporting or RF beaconing."
            ),
            suggested_center_hz=7_103_500,
            suggested_bw_hz=2300,
        )

    band = frequency_to_band(frequency_hz)
    if norm_region == "NONE":
        if not (1_800_000 <= frequency_hz <= 1_300_000_000):
            return BandPlanResult(
                valid=False,
                region=norm_region,
                band=band,
                center_freq_hz=frequency_hz,
                occupied_bw_hz=occ_bw,
                low_edge_hz=low_edge,
                high_edge_hz=high_edge,
                error="frequency_hz must be between 1.8000 MHz and 1300.0000 MHz",
            )
        return BandPlanResult(
            valid=True,
            region=norm_region,
            band=band,
            center_freq_hz=frequency_hz,
            occupied_bw_hz=occ_bw,
            low_edge_hz=low_edge,
            high_edge_hz=high_edge,
            rule_ref="NONE (band plan checks disabled)",
        )

    # Strict US FCC 47 CFR § 97.221(b) enforcement
    if band == "60m":
        return BandPlanResult(
            valid=False,
            region=norm_region,
            band="60m",
            center_freq_hz=frequency_hz,
            occupied_bw_hz=occ_bw,
            low_edge_hz=low_edge,
            high_edge_hz=high_edge,
            rule_ref="47 CFR § 97.221(c) & § 97.303(h)",
            error=(
                "FCC Part 97 prohibits automatically controlled digital stations on 60m "
                "(47 CFR § 97.221 excludes § 97.303(h) channels). Move to a legal ACDS band "
                "such as 80m (3.585–3.600 MHz) or 40m (7.100–7.105 MHz)."
            ),
            suggested_center_hz=7_103_500,
            suggested_bw_hz=2300,
        )

    if band == "160m":
        return BandPlanResult(
            valid=False,
            region=norm_region,
            band="160m",
            center_freq_hz=frequency_hz,
            occupied_bw_hz=occ_bw,
            low_edge_hz=low_edge,
            high_edge_hz=high_edge,
            rule_ref="47 CFR § 97.221(b)",
            error=(
                "160m has no FCC 47 CFR § 97.221(b) automatically controlled digital station "
                "segment. Use 80m (3.585–3.600 MHz) or 40m (7.100–7.105 MHz) instead."
            ),
            suggested_center_hz=3_596_500,
            suggested_bw_hz=2300,
        )

    rule = US_ACDS_BAND_RULES.get(band)
    if rule is None:
        return BandPlanResult(
            valid=False,
            region=norm_region,
            band=band,
            center_freq_hz=frequency_hz,
            occupied_bw_hz=occ_bw,
            low_edge_hz=low_edge,
            high_edge_hz=high_edge,
            error=(
                f"Frequency {frequency_hz / 1e6:.4f} MHz is outside US FCC amateur radio "
                "automatically controlled digital allocations (80m–70cm)."
            ),
            suggested_center_hz=7_103_500,
            suggested_bw_hz=2300,
        )

    # HF maximum legal bandwidth under 47 CFR § 97.307(f)(3)
    if frequency_hz < 50_000_000 and occ_bw > MAX_HF_LEGAL_BW_HZ:
        return BandPlanResult(
            valid=False,
            region=norm_region,
            band=band,
            center_freq_hz=frequency_hz,
            occupied_bw_hz=occ_bw,
            low_edge_hz=low_edge,
            high_edge_hz=high_edge,
            rule_ref="47 CFR § 97.307(f)(3)",
            error=(
                f"Occupied bandwidth {occ_bw} Hz exceeds the FCC 2.8 kHz HF data limit "
                f"on {band} (47 CFR § 97.307(f)(3))."
            ),
            suggested_center_hz=rule.suggested_center_hz,
            suggested_bw_hz=rule.suggested_bw_hz,
        )

    # 30m 200 W PEP statutory power cap
    if (
        rule.max_power_watts is not None
        and power_watts is not None
        and power_watts > rule.max_power_watts
    ):
        return BandPlanResult(
            valid=False,
            region=norm_region,
            band=band,
            center_freq_hz=frequency_hz,
            occupied_bw_hz=occ_bw,
            low_edge_hz=low_edge,
            high_edge_hz=high_edge,
            rule_ref="47 CFR § 97.313(c)(1)",
            error=(
                f"Advertised power {power_watts} W exceeds the FCC {rule.max_power_watts} W PEP "
                f"limit on {band}."
            ),
            suggested_center_hz=rule.suggested_center_hz,
            suggested_bw_hz=rule.suggested_bw_hz,
        )

    # 1. Protected exclusion zones (CW, FT8/FT4/JS8/WSPR, 14.100 IBP, Phone, APRS, Sats, Simplex)
    for excl in rule.exclusions:
        if low_edge < excl.high_hz and high_edge > excl.low_hz:
            return BandPlanResult(
                valid=False,
                region=norm_region,
                band=band,
                center_freq_hz=frequency_hz,
                occupied_bw_hz=occ_bw,
                low_edge_hz=low_edge,
                high_edge_hz=high_edge,
                error=(
                    f"{band} band-plan violation: {frequency_hz / 1e6:.4f} MHz center "
                    f"(occupying {low_edge / 1e6:.4f}–{high_edge / 1e6:.4f} MHz, {occ_bw} Hz BW) "
                    f"overlaps {excl.reason}. Legal {band} ACDS: {rule.summary}."
                ),
                suggested_center_hz=rule.suggested_center_hz,
                suggested_bw_hz=rule.suggested_bw_hz,
                legal_dial_range=_format_legal_dial_range(rule, min(occ_bw, rule.max_bw_hz)),
            )

    # 2. Check legal ACDS segments (full occupied bandwidth must fit inside segment)
    for seg in rule.segments:
        if occ_bw > seg.max_bw_hz:
            continue
        if seg.is_fm:
            if not is_fm:
                continue
            if seg.low_hz <= frequency_hz <= seg.high_hz:
                return BandPlanResult(
                    valid=True,
                    region=norm_region,
                    band=band,
                    center_freq_hz=frequency_hz,
                    occupied_bw_hz=occ_bw,
                    low_edge_hz=low_edge,
                    high_edge_hz=high_edge,
                    segment_id=seg.segment_id,
                    segment_label=seg.label,
                    legal_dial_range=_format_legal_dial_range(rule, occ_bw),
                )
        else:
            if is_fm:
                continue
            if low_edge >= seg.low_hz and high_edge <= seg.high_hz:
                return BandPlanResult(
                    valid=True,
                    region=norm_region,
                    band=band,
                    center_freq_hz=frequency_hz,
                    occupied_bw_hz=occ_bw,
                    low_edge_hz=low_edge,
                    high_edge_hz=high_edge,
                    segment_id=seg.segment_id,
                    segment_label=seg.label,
                    legal_dial_range=_format_legal_dial_range(rule, occ_bw),
                )

    # Specific clear message for 30m wideband violation
    if band == "30m" and occ_bw > rule.max_bw_hz:
        return BandPlanResult(
            valid=False,
            region=norm_region,
            band=band,
            center_freq_hz=frequency_hz,
            occupied_bw_hz=occ_bw,
            low_edge_hz=low_edge,
            high_edge_hz=high_edge,
            rule_ref="US 30m Band Plan & 47 CFR § 97.221(b)",
            error=(
                f"30m Winlink ACDS requires <= {rule.max_bw_hz} Hz bandwidth "
                f"(got {occ_bw} Hz). Switch to 500 Hz bandwidth at "
                f"{rule.suggested_center_hz / 1e6:.4f} MHz center "
                f"({(rule.suggested_center_hz - USB_CENTER_OFFSET_HZ) / 1e6:.4f} MHz USB dial)."
            ),
            suggested_center_hz=rule.suggested_center_hz,
            suggested_bw_hz=rule.suggested_bw_hz,
            legal_dial_range=_format_legal_dial_range(rule, rule.max_bw_hz),
        )

    legal_range = _format_legal_dial_range(rule, min(occ_bw, rule.max_bw_hz))
    return BandPlanResult(
        valid=False,
        region=norm_region,
        band=band,
        center_freq_hz=frequency_hz,
        occupied_bw_hz=occ_bw,
        low_edge_hz=low_edge,
        high_edge_hz=high_edge,
        error=(
            f"FCC 47 CFR § 97.221(b) violation on {band}: {frequency_hz / 1e6:.4f} MHz center "
            f"(occupying {low_edge / 1e6:.4f}–{high_edge / 1e6:.4f} MHz, {occ_bw} Hz BW) "
            f"falls outside the legal {band} ACDS subband ({rule.summary})."
        ),
        suggested_center_hz=rule.suggested_center_hz,
        suggested_bw_hz=rule.suggested_bw_hz,
        legal_dial_range=legal_range,
    )


__all__ = [
    "BandPlanResult",
    "BandPlanViolationError",
    "BandRule",
    "ExclusionZone",
    "LegalSegment",
    "MAX_30M_POWER_WATTS",
    "MAX_HF_LEGAL_BW_HZ",
    "US_ACDS_BAND_RULES",
    "USB_CENTER_OFFSET_HZ",
    "VALID_BAND_PLAN_REGIONS",
    "frequency_to_band",
    "resolve_occupied_bandwidth_hz",
    "validate_gateway_frequency",
]
