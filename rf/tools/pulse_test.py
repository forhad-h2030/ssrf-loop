#!/usr/bin/env python3
"""The pulse input alone: CW on the MXG, switched on and off by the card's P0.0 (-> USER 1 -> PULSE). No FM or AM.
Stop the GUI's server first. Scope on the RF output (50 ohm).
    python tools/pulse_test.py --low-volts      # first test: ao0's cable on PULSE (not on FM), 0 to 2 V in steps
    python tools/pulse_test.py --low-volts --scope   # the same, read from the scope (tools/scope_read.py)
    python tools/pulse_test.py                  # by hand: Enter switches the line low / high
    python tools/pulse_test.py --clocked        # 1 ms on, 1 ms off, repeated until Enter
"""
import argparse
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mxg_driver import MxgDriver, MxgError  # noqa: E402
from rf_calibration import CENTER_MHZ, load_calibration  # noqa: E402
from run_log import log_event, new_run_id  # noqa: E402
from tools.scope_read import HEAD, Scope, row  # noqa: E402

LINE = "port0/line0"  # P0.0, on the card of the FM channel
LOW_VOLTS = (0.0, 0.5, 1.0, 1.5, 2.0)  # PULSE input: on at +1 V, damage at -0.3 and +5.3 V (data sheet)


def set_line(line, high):
    import nidaqmx
    with nidaqmx.Task() as t:
        t.do_channels.add_do_chan(line)
        t.write(bool(high), auto_start=True)


def set_ao(channel, volts):
    import nidaqmx
    with nidaqmx.Task() as t:
        t.ao_channels.add_ao_voltage_chan(channel, min_val=0.0, max_val=2.0)
        t.write(float(volts), auto_start=True)


def low_volts(channel, scope=None):
    if scope:
        print(f"{'ao0 V':>6} {HEAD}")
    for v in (*LOW_VOLTS, 0.0):
        set_ao(channel, v)
        if scope:
            time.sleep(0.2)
            print(f"{v:6.1f} {row(scope.read())}")
            continue
        if input(f"{channel} = {v:g} V: note the volts at PULSE and the RF. Enter: next, q: stop ").strip().lower() == "q":
            return


def by_hand(line, scope=None):
    high = False
    if scope:
        print(HEAD)
    while True:
        if scope:
            time.sleep(0.2)
            print(row(scope.read()))
        want = "RF off" if not high else "RF on"
        if input(f"P0.0 {'HIGH' if high else 'LOW '}: expect {want}. Enter: switch, q: stop ").strip().lower() == "q":
            return
        high = not high
        set_line(line, high)


def clocked(line, rate_hz, ms):
    import nidaqmx
    from nidaqmx.constants import AcquisitionType
    n = round(ms * 1e-3 * rate_hz)
    wave = np.concatenate([np.ones(n, dtype=bool), np.zeros(n, dtype=bool)])
    with nidaqmx.Task() as t:
        t.do_channels.add_do_chan(line)
        t.timing.cfg_samp_clk_timing(rate=rate_hz, sample_mode=AcquisitionType.CONTINUOUS, samps_per_chan=len(wave))
        t.write(wave.tolist(), auto_start=False)
        t.start()
        input(f"P0.0: {ms:g} ms high, {ms:g} ms low, repeating. Enter: stop ")
        t.stop()


def main():
    setup, _ = load_calibration()
    p = argparse.ArgumentParser(description="Switch the MXG's RF with the pulse input only.")
    p.add_argument("--power", type=float, default=-10.0, help="CW level, dBm (default -10)")
    p.add_argument("--clocked", action="store_true", help="square wave from the card's clock instead of by hand")
    p.add_argument("--low-volts", action="store_true", help="0 to 2 V from ao0, its cable moved from FM to PULSE")
    p.add_argument("--scope", nargs="?", const="", metavar="ADDRESS",
                   help="not with --clocked: read CH1 (RF) and CH2 (PULSE) from the scope")
    p.add_argument("--ms", type=float, default=1.0, help="--clocked: ms on and ms off (default 1)")
    a = p.parse_args()
    if a.power > setup.max_dbm + 1e-9:
        raise SystemExit(f"{a.power:g} dBm is above the limit of {setup.max_dbm:g} dBm (rf_calibration.py)")
    line = f"{setup.fm_channel.split('/')[0]}/{LINE}"
    if a.scope is not None and a.clocked:
        raise SystemExit("--scope does not go with --clocked: look at the screen")
    scope = Scope(a.scope) if a.scope is not None else None
    if a.low_volts:
        input(f"Is the {setup.fm_channel} cable on PULSE, not on FM? Enter: yes, Ctrl+C: stop ")
    run_id = new_run_id("pulse")
    fields = dict(mode="pulse_test", profile=f"CW {CENTER_MHZ:.6f} MHz", cw_dbm=a.power)
    try:
        with MxgDriver(setup) as mxg:
            g = mxg.gen
            set_line(line, False)
            for cmd in ("*CLS", "OUTPut:STATe OFF", "FM:STATe OFF", "AM:STATe OFF", f"FREQuency {CENTER_MHZ * 1e6:.1f} Hz",
                        f"POWer {a.power:.2f} dBm", "PULM:SOURce EXTernal", "PULM:STATe ON", "OUTPut:MODulation:STATe ON"):
                g.write(cmd)
            mxg.check_mxg_errors("CW, pulse from the PULSE input")
            print(f"pulse source {g.query('PULM:SOURce?').strip()}, state {g.query('PULM:STATe?').strip()}, line {line}")
            try:
                g.write("OUTPut:STATe ON")
                g.query("*OPC?")
                log_event("on", run_id, **fields)
                if a.low_volts:
                    low_volts(setup.fm_channel, scope)
                elif a.clocked:
                    clocked(line, setup.rate_hz, a.ms)
                else:
                    by_hand(line, scope)
            except (KeyboardInterrupt, EOFError):
                pass
            finally:
                mxg.stop()
                g.write("PULM:STATe OFF")
                set_line(line, False)
                if scope:
                    scope.close()
                if a.low_volts:
                    set_ao(setup.fm_channel, 0.0)
                log_event("off", run_id, **fields)
                print("RF off, pulse modulation off, P0.0 low" + (", ao0 0 V: move its cable back to FM" if a.low_volts else ""))
    except (MxgError, RuntimeError) as e:
        raise SystemExit(str(e))


if __name__ == "__main__":
    main()
