#!/usr/bin/env python3
"""FM and AM at fixed volts, read by the scope: is each frequency and level right? Stop the GUI's server first.
RF OUT -> scope CH1 (50 ohm); optional: T on the MXG's AM input -> CH2 (1 Mohm). Address as in scope_read.py.
    python tools/fm_am_check.py [--address TCPIP::<scope>::INSTR] [--level -10]
"""
import argparse
import sys
import time
import warnings
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mxg_driver import DARK_AM_V, MxgDriver, MxgError  # noqa: E402
from rf_calibration import FM_KHZ_PER_VOLT, load_calibration  # noqa: E402
from run_log import hold_fields, log_event, new_run_id  # noqa: E402
from tools.scope_read import Scope  # noqa: E402

POINTS = [(0.0, 0.0), (0.1, 0.0), (-0.1, 0.0), (0.0, -0.08), (0.0, -0.25), (0.0, -0.35), (0.0, -0.5),
          (0.0, DARK_AM_V), (0.0, 0.0)]  # FM V, AM V; the last repeats the first: drift
OK_KHZ, OK_DB = 5.0, 0.5
N = 1000  # samples per channel in the card's loop


# the card mixes old and new volts for a moment at each change; we wait 0.5 s before reading
warnings.filterwarnings("ignore", message=r"\s*Warning 200015")


def main():
    setup, cal = load_calibration()
    p = argparse.ArgumentParser(description="Fixed FM and AM volts against what the scope measures.")
    p.add_argument("--address", help="scope VISA address (default: SCOPE_ADDRESS in lab_settings.py)")
    p.add_argument("--level", type=float, default=-10.0, help="CW level, dBm (default -10)")
    a = p.parse_args()
    if a.level > setup.max_dbm:
        raise SystemExit(f"--level is above the {setup.max_dbm:g} dBm limit")
    peak_v = (2 * 50 * 1e-3 * 10 ** (a.level / 10)) ** 0.5
    scale = next((s for s in (0.01, 0.02, 0.05, 0.1, 0.2) if 3 * s >= peak_v), 0.5)
    scope = Scope(a.address, rf_volts_div=scale)
    run_id = new_run_id("check")
    fields = hold_fields(setup, cal, "fm_am_check", None, a.level)
    rows, logged = [], False
    try:
        with MxgDriver(setup) as mxg:
            mxg.configure_mxg(a.level, cal)
            try:
                for fm_v, am_v in POINTS:
                    if mxg.task is None:
                        mxg.hold(fm_v, am_v)
                        log_event("on", run_id, **fields)
                        logged = True
                    elif not mxg.update_waveforms(np.full(N, fm_v), np.full(N, am_v)):
                        raise RuntimeError("the card did not take the new volts")
                    time.sleep(0.5)
                    rows.append((fm_v, am_v, scope.read()))
                    print(f"{len(rows)} of {len(POINTS)}: FM {fm_v:+.2f} V, AM {am_v:+.2f} V read", flush=True)
            finally:
                mxg.stop()
                if logged:
                    log_event("off", run_id, **fields)
                print("RF off")
    except (MxgError, RuntimeError) as e:
        raise SystemExit(str(e))
    finally:
        scope.close()
    report(rows, setup, cal, a.level)


def report(rows, setup, cal, level):
    ref = rows[0][2]["rf_dbm"]
    print(f"\nlevels below are against the first row: {ref:.2f} dBm on the scope, {level:g} dBm set")
    print(f"{'FM V':>6} {'AM V':>6} | {'MHz asked':>9} {'measured':>9} {'kHz off':>8} | {'dB asked':>8} {'measured':>8} "
          f"{'dB off':>7} | {'CH2 V':>7}")
    bad = 0
    for fm_v, am_v, r in rows:
        mhz = setup.center_mhz + fm_v * FM_KHZ_PER_VOLT * cal.fm_gain / 1e3
        khz, db = (r["rf_mhz"] - mhz) * 1e3, r["rf_dbm"] - ref
        dark = am_v < cal.am_curve_volts[0]
        want = None if dark else float(np.interp(am_v, cal.am_curve_volts, cal.am_curve_db))
        good = abs(khz) <= OK_KHZ and (dark or abs(db - want) <= OK_DB)
        bad += not good
        asked, off = ("dark", "") if dark else (f"{want:.2f}", f"{db - want:+.2f}")
        print(f"{fm_v:+6.2f} {am_v:+6.2f} | {mhz:9.4f} {r['rf_mhz']:9.4f} {khz:+8.1f} | {asked:>8} {db:8.2f} {off:>7} | "
              f"{r['line_v']:+7.3f}{'' if good else '  <-- CHECK'}")
    print(f"\n{len(rows) - bad} of {len(rows)} within {OK_KHZ:g} kHz and {OK_DB:g} dB")


if __name__ == "__main__":
    main()
