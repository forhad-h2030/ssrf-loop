#!/usr/bin/env python3
"""Drive a power profile on the MXG (card ao0 -> FM, ao1 -> AM).
    python tools/check_offset.py                                       # each session
    python run_power_profile.py profile_target_mw_m9.csv --seconds 600
    python run_power_profile.py profile_two_groups.csv --passes 1     # one pass, then RF off
    python run_power_profile.py profile_target_mw_m9.csv --plan       # table only
    python run_power_profile.py --hold FM_V AM_V                       # fixed volts
"""
import argparse
import time

from mxg_driver import DARK_AM_V, MxgDriver, MxgError
from rf_calibration import BIN_US, STEP_US, load_calibration
from rf_profile import BinTiming, DriveError, build_waveforms, print_drive_table, profile_to_drive, read_profile
from run_log import hold_fields, log_event, new_run_id, run_fields


def parse_args():
    p = argparse.ArgumentParser(description="Put a power profile on the MXG's RF output (card-driven FM + AM).")
    p.add_argument("profile", nargs="?", help="CSV freq_mhz,power_mw (or power_dbm), optional time_weight")
    p.add_argument("--plan", action="store_true", help="print the bin table only, no hardware")
    p.add_argument("--seconds", type=float, default=30.0, help="how long RF stays on (default 30)")
    p.add_argument("--passes", type=int, help="drive this many passes once, then RF off (AM dark before and after)")
    p.add_argument("--bin-us", type=float, default=BIN_US,
                   help=f"dwell per bin, us; each bin also gets the {STEP_US:g} us step (default {BIN_US:g}, as the servers)")
    m = p.add_argument_group("manual checks")
    m.add_argument("--hold", nargs=2, type=float, metavar=("FM_V", "AM_V"), help="hold both inputs at fixed volts")
    m.add_argument("--level", type=float, default=-10.0, help="CW level for --hold, dBm (default -10)")
    m.add_argument("--fm-off", action="store_true", help="FM switched off: the carrier sits at the CW frequency")
    m.add_argument("--am-off", action="store_true", help="AM switched off: the plain CW level")
    o = p.add_argument_group("overrides of rf_calibration.py (default: its value)")
    o.add_argument("--offset", type=float, help="FM offset at 0 V, kHz")
    o.add_argument("--max-dbm", type=float, help="highest level allowed, dBm")
    return p.parse_args()


def apply_overrides(a, setup, cal):
    if a.offset is not None:
        cal.fm_offset_khz, cal.fm_offset_from = a.offset, "--offset"
    if a.max_dbm is not None:
        setup.max_dbm = a.max_dbm


def main():
    a = parse_args()
    setup, cal = load_calibration()
    apply_overrides(a, setup, cal)

    if a.hold:
        fm_v, am_v = a.hold
        if abs(fm_v) > setup.fm_volts_at_edge or not DARK_AM_V <= am_v <= setup.am_volts_max:
            raise SystemExit(f"--hold volts: FM within +/-{setup.fm_volts_at_edge:g} V, AM {DARK_AM_V:g} to {setup.am_volts_max:g} V")
        if a.level > setup.max_dbm:
            raise SystemExit(f"--level is above the {setup.max_dbm:g} dBm limit")
        cw_dbm, label = a.level, f"hold FM {fm_v:+g} V AM {am_v:+g} V"
        fields = hold_fields(setup, cal, label, a.seconds, cw_dbm, a.fm_off)
    else:
        if not a.profile:
            raise SystemExit("give a profile CSV, or --hold FM_V AM_V")
        timing = BinTiming(bin_us=a.bin_us)
        try:
            drive = profile_to_drive(read_profile(a.profile), timing, setup, cal)
        except DriveError as e:
            raise SystemExit(str(e))
        for note in drive.notes:
            print("note:", note)
        print_drive_table(drive)
        print(f"FM offset {cal.fm_offset_khz:+.2f} kHz ({cal.fm_offset_from})")
        if a.plan:
            return
        fm_wave, am_wave = build_waveforms(drive, cal)
        cw_dbm, label = drive.cw_dbm, a.profile
        fields = run_fields(drive, timing, setup, cal, label, a.seconds, a.fm_off)

    run_id = new_run_id("mxg")
    try:
        with MxgDriver(setup) as mxg:
            mxg.configure_mxg(cw_dbm, cal, fm_on=not a.fm_off, am_on=not a.am_off)
            try:
                if a.passes:
                    log_event("on", run_id, **fields)
                    played = mxg.play_once(fm_wave, am_wave, a.passes)
                    print(f"{label}: {a.passes} pass(es) driven, {played * 1e3:.3f} ms")
                    return
                if a.hold:
                    mxg.hold(*a.hold)
                else:
                    mxg.start(fm_wave, am_wave)
                log_event("on", run_id, **fields)
                print(f"{label}: RF on for {a.seconds:g} s (Ctrl+C stops early)")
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
