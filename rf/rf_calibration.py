"""Hardware setup and measured calibration; today's FM offset from data/fm_offset.json (tools/check_offset.py)."""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    import lab_settings as lab  # not in git
except ImportError:
    import lab_settings_example as lab

OFFSET_FILE = Path(__file__).resolve().parent / "data" / "fm_offset.json"
OFFSET_MAX_AGE_H = 12

CENTER_MHZ = 32.68  # band centre; every script takes it from here
SPAN_KHZ = 400.0  # band: CENTER_MHZ +/- SPAN_KHZ/2
FM_KHZ_PER_VOLT = 1000.0  # MXG FM deviation, kept whatever the span (fm_gain was measured at it)

# Run defaults: the servers, run_power_profile.py and the GUI (its saved settings win) start with these
BIN_US = 35.0  # dwell per bin, us
STEP_US = 15.0  # added to every bin: 50 us bins
PEAK_DBM = 1.0  # strongest bin
MAX_DBM = 1.0  # nothing above; above -5 dBm: 20 dB pad before the tinySA
DRIVE_MODE = "single"  # list server: production, test, once, single
PASSES = 1  # single: passes per profile


@dataclass
class Setup:
    """Wiring and fixed settings."""
    mxg_address: str
    fm_channel: str
    am_channel: str
    fm_input: str  # MXG rear input, e.g. EXT2
    am_input: str
    rate_hz: float  # card samples/s per channel
    center_mhz: float
    span_khz: float  # band: center +/- span/2
    fm_volts_at_edge: float
    am_depth_db: float
    am_volts_max: float
    max_dbm: float


@dataclass
class Calibration:
    """Measured on this MXG and card."""
    fm_gain: float  # measured / set FM deviation
    fm_offset_khz: float  # carrier offset at 0 V; corrected on the CW frequency
    am_delay_us: float  # AM against FM
    am_curve_volts: list  # measured AM curve: dB at each volt
    am_curve_db: list
    fm_offset_from: str = "default in rf_calibration.py"


SETUP = Setup(
    mxg_address=lab.MXG_ADDRESS,  # lab_settings.py
    fm_channel="Dev1/ao0",
    am_channel="Dev1/ao1",
    fm_input="EXT2",
    am_input="EXT1",
    rate_hz=800000,  # PCIe-6321, two channels
    center_mhz=CENTER_MHZ,
    span_khz=SPAN_KHZ,
    fm_volts_at_edge=SPAN_KHZ / 2 / FM_KHZ_PER_VOLT,
    am_depth_db=40.0,
    am_volts_max=0.5,  # end of the measured AM curve
    max_dbm=MAX_DBM,
)

CALIBRATION = Calibration(
    fm_gain=0.9755,  # 7 Dec: 975.5 kHz/V
    fm_offset_khz=-6.0,  # default; tools/check_offset.py measures it
    am_delay_us=0.0,  # 16 Dec
    # 7 Dec; flat above 0 V (+3.5 dB) and below -0.5 V
    am_curve_volts=[-0.5, -0.35, -0.25, -0.16, -0.08, 0.0],
    am_curve_db=[-18.65, -12.88, -9.09, -5.84, -2.65, 0.0],
)


def load_calibration(offset_path=OFFSET_FILE):
    """Copies of SETUP and CALIBRATION, with today's FM offset if saved."""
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
