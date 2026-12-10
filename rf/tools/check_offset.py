#!/usr/bin/env python3
"""Start of each session: measure the FM offset (it drifts by several kHz) and save it for run_power_profile.py.

Step 1: hold 0 V on both inputs; read where the line sits on the tinySA (or the GUI's peak readout):
    python tools/check_offset.py
Step 2: give the frequency you read; the new offset goes to data/fm_offset.json:
    python tools/check_offset.py --measured 32.6813
With the right offset the line sits at the centre, 32.680 MHz. RF level -9 dBm (no pad needed in front of the tinySA).
"""
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # the core modules live one folder up

from mxg_driver import MxgDriver, MxgError
from rf_calibration import OFFSET_FILE, load_calibration, save_offset
from run_log import log_event, new_run_id


def main():
    p = argparse.ArgumentParser(description="Measure and save the FM offset.")
    p.add_argument("--measured", type=float, metavar="MHZ", help="frequency of the held line you read (step 2)")
    p.add_argument("--seconds", type=float, default=30.0, help="how long the line is held (default 30)")
    p.add_argument("--level", type=float, default=-9.0, help="CW level, dBm (default -9)")
    a = p.parse_args()
    setup, cal = load_calibration()

    if a.measured is not None:
        error_khz = (a.measured - setup.center_mhz) * 1e3
        if abs(error_khz) > 30:
            raise SystemExit(f"{a.measured} MHz is {error_khz:+.1f} kHz from the centre: check you read the held line "
                             f"(it should be within a few kHz of {setup.center_mhz} MHz)")
        new = cal.fm_offset_khz + error_khz  # the line moves with the real offset minus the one corrected for
        save_offset(new, a.measured)
        print(f"line at {a.measured:.4f} MHz = {error_khz:+.2f} kHz from the centre with offset "
              f"{cal.fm_offset_khz:+.2f} kHz ({cal.fm_offset_from})")
        print(f"new FM offset {new:+.2f} kHz, saved to {OFFSET_FILE}; run_power_profile.py uses it from now on")
        return

    run_id = new_run_id("mxg")
    fields = dict(mode="mxg", profile="check_offset hold FM +0 V AM +0 V", seconds=a.seconds,
                  offset_khz=cal.fm_offset_khz, cw_dbm=a.level)
    try:
        with MxgDriver(setup) as mxg:
            mxg.configure_mxg(a.level, cal)
            try:
                mxg.hold(0.0, 0.0)
                log_event("on", run_id, **fields)
                print(f"holding 0 V on FM and AM for {a.seconds:g} s, offset {cal.fm_offset_khz:+.2f} kHz "
                      f"({cal.fm_offset_from})")
                print(f"read the line on the tinySA: right offset = {setup.center_mhz:.4f} MHz. Then:")
                print("    python tools/check_offset.py --measured <MHz you read>")
                time.sleep(a.seconds)
            except KeyboardInterrupt:
                print("stopped early")
            finally:
                mxg.stop()
                log_event("off", run_id, **fields)
                print("RF off")
    except MxgError as e:
        raise SystemExit(str(e))


if __name__ == "__main__":
    main()
