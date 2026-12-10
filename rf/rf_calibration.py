"""The hardware setup and its measured calibration (edit the numbers below), plus today's FM offset from
data/fm_offset.json (written by tools/check_offset.py or the GUI's Save offset; data/ is not in git).

    setup, calibration = load_calibration()     # fresh copies: changing them does not change the values below
"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # the repository root: lab_settings
try:
    import lab_settings as lab  # this lab's addresses (not in git)
except ImportError:
    import lab_settings_example as lab

OFFSET_FILE = Path(__file__).resolve().parent / "data" / "fm_offset.json"
OFFSET_MAX_AGE_H = 12  # older than this: remind the user to check it again


@dataclass
class Setup:
    """Fixed choices of how the hardware is wired and set."""
    mxg_address: str
    fm_channel: str  # card output -> MXG rear FM input
    am_channel: str  # card output -> MXG rear AM input
    fm_input: str  # the MXG's name for its rear FM input
    am_input: str  # the MXG's name for its rear AM input
    rate_hz: float  # card samples per second, both channels
    center_mhz: float
    span_khz: float  # FM covers center +/- span/2
    fm_volts_at_edge: float  # FM volts at the band edges
    am_depth_db: float  # exponential AM depth set on the MXG
    am_volts_max: float  # largest AM volts allowed
    max_dbm: float  # no bin above this (tinySA and what follows)


@dataclass
class Calibration:
    """Measured on this MXG and card."""
    fm_gain: float  # measured / set FM deviation
    fm_offset_khz: float  # carrier offset at 0 V on FM; corrected by moving the CW frequency
    am_delay_us: float  # the AM is delayed this much against the FM
    am_curve_volts: list  # measured exponential-AM curve: level change (dB) at each AM voltage
    am_curve_db: list
    fm_offset_from: str = "default in rf_calibration.py"  # where the offset came from, for the user


SETUP = Setup(
    mxg_address=lab.MXG_ADDRESS,  # in lab_settings.py; if it changes: MXG Utility -> I/O Config -> LAN Setup
    fm_channel="Dev1/ao0",
    am_channel="Dev1/ao1",
    fm_input="EXT2",
    am_input="EXT1",
    rate_hz=800000,  # two channels: a little under the PCIe-6321's one-channel 900 kS/s
    center_mhz=32.68,
    span_khz=400.0,
    fm_volts_at_edge=0.2,  # 1000 kHz per volt on the MXG
    am_depth_db=40.0,
    am_volts_max=0.5,  # the AM curve below is measured down to -0.5 V
    max_dbm=0.0,  # above about -5 dBm put the 20 dB pad in front of the tinySA
)

CALIBRATION = Calibration(
    fm_gain=0.9755,  # 7 Dec: +/-0.2 V moved +194.7/-195.5 kHz, 975.5 kHz per volt of the 1000 set
    fm_offset_khz=-6.0,  # default only; tools/check_offset.py measures today's value. Seen: +2.1 (7 Dec), -7.3 and -6.0 (8 Dec)
    am_delay_us=40.0,  # 7 Dec; on 8 Dec zero span confirmed AM and FM in step with this delay applied
    # 7 Dec holds: level change in dB at each AM voltage. Above 0 V the level stops at about +3.5 dB, below -0.5 V at
    # about -18.5 dB, so the strongest bin sits at 0 V and the others go negative.
    am_curve_volts=[-0.5, -0.35, -0.25, -0.16, -0.08, 0.0],
    am_curve_db=[-18.65, -12.88, -9.09, -5.84, -2.65, 0.0],
)


def load_calibration(offset_path=OFFSET_FILE):
    """(Setup, Calibration) as copies of the values above; today's offset from offset_path, if there is one."""
    setup, cal = replace(SETUP), replace(CALIBRATION, am_curve_volts=list(CALIBRATION.am_curve_volts),
                                         am_curve_db=list(CALIBRATION.am_curve_db))
    offset_path = Path(offset_path)
    if offset_path.is_file():
        with open(offset_path) as f:
            o = json.load(f)
        age_h = (datetime.now() - datetime.fromisoformat(o["measured"])).total_seconds() / 3600
        cal.fm_offset_khz = o["fm_offset_khz"]
        cal.fm_offset_from = f"check_offset.py, {o['measured'][:16].replace('T', ' ')}" + (
            f" ({age_h:.0f} h ago: check it again)" if age_h > OFFSET_MAX_AGE_H else "")
    return setup, cal


def save_offset(fm_offset_khz, measured_mhz, offset_path=OFFSET_FILE):
    offset_path = Path(offset_path)
    offset_path.parent.mkdir(exist_ok=True)
    with open(offset_path, "w") as f:
        json.dump({"fm_offset_khz": round(fm_offset_khz, 2), "measured_mhz": measured_mhz,
                   "measured": datetime.now().isoformat(timespec="seconds")}, f, indent=1)
