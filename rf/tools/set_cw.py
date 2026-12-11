#!/usr/bin/env python3
"""Quick check: the MXG on one plain CW frequency and power (no FM, no AM, no card) until Enter, then RF off.
    python tools/set_cw.py                              # FREQ_MHZ at POWER_DBM (set below)
    python tools/set_cw.py --freq 32.70 --power -5      # frequency in MHz, power in dBm
    python tools/set_cw.py --seconds 60                 # off by itself after 60 s
The same generator, address and power limit as the GUI and the server (lab_settings.py, rf_calibration.py): stop the
GUI's Trigger server (or Stop in the GUI) first, so only one program drives the MXG. With FM off the frequency is
exact: the FM offset does not apply. Each on and off is logged to data/rf_events.jsonl.
"""
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # the core modules live one folder up

from mxg_driver import MxgDriver, MxgError  # noqa: E402
from rf_calibration import load_calibration  # noqa: E402
from run_log import log_event, new_run_id  # noqa: E402

FREQ_MHZ = 32.68  # default frequency, MHz
POWER_DBM = 0.0  # default power, dBm (never above max_dbm in rf_calibration.py)


def main():
    setup, _ = load_calibration()
    p = argparse.ArgumentParser(description="The MXG on one CW frequency and power, then RF off.")
    p.add_argument("--freq", type=float, default=FREQ_MHZ, help=f"frequency, MHz (default {FREQ_MHZ:g})")
    p.add_argument("--power", type=float, default=POWER_DBM,
                   help=f"power, dBm (default {POWER_DBM:g}, at most {setup.max_dbm:g})")
    p.add_argument("--seconds", type=float, help="RF off after this long (default: when you press Enter)")
    a = p.parse_args()
    if a.power > setup.max_dbm + 1e-9:
        raise SystemExit(f"{a.power:g} dBm is above the limit of {setup.max_dbm:g} dBm (rf_calibration.py)")
    half = setup.span_khz / 2e3
    if abs(a.freq - setup.center_mhz) > half:
        raise SystemExit(f"{a.freq} MHz is outside {setup.center_mhz - half:.3f} to {setup.center_mhz + half:.3f} MHz")

    run_id = new_run_id("cw")
    fields = dict(mode="cw", profile=f"CW {a.freq:.6f} MHz", cw_dbm=a.power, seconds=a.seconds)
    try:
        with MxgDriver(setup) as mxg:  # leaving it: RF off, connection closed
            g = mxg.gen
            for cmd in ("*CLS", "OUTPut:STATe OFF", "OUTPut:MODulation:STATe OFF", "FM:STATe OFF", "AM:STATe OFF",
                        f"FREQuency {a.freq * 1e6:.1f} Hz", f"POWer {a.power:.2f} dBm"):
                g.write(cmd)
            mxg.check_mxg_errors("CW settings")
            g.write("OUTPut:STATe ON")
            g.query("*OPC?")
            log_event("on", run_id, **fields)
            f_hz, p_dbm = float(g.query("FREQuency?")), float(g.query("POWer?"))
            print(f"RF ON: {f_hz / 1e6:.6f} MHz at {p_dbm:.2f} dBm (read back from the MXG), FM and AM off")
            try:
                if a.seconds:
                    time.sleep(a.seconds)
                else:
                    input("press Enter for RF off ")
            except (KeyboardInterrupt, EOFError):
                pass
            finally:
                mxg.stop()
                log_event("off", run_id, **fields)
                print("RF off")
    except MxgError as e:
        raise SystemExit(str(e))


if __name__ == "__main__":
    main()
