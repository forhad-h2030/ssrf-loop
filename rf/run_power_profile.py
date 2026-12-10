#!/usr/bin/env python3
"""Put a power profile on the MXG's RF output: the NI card sets every bin's frequency (FM) and level (AM).
    card ao0 -> MXG rear FM input        card ao1 -> MXG rear AM input (exponential AM)

Start of each session: check the FM offset (it drifts by several kHz):
    python tools/check_offset.py
Run a profile (production: 51 us dwell + 15 us step per bin):
    python run_power_profile.py profile_target_mw_m9.csv --bin-us 51 --seconds 600
    python run_power_profile.py profile_target_mw_m9.csv --bin-us 51 --plan        # table only, no hardware
Hold some frequencies longer: a third profile column time_weight (1 normal, 2 twice as long); --pass-us fixes the
whole pass and shares it out by the weights; --keep-average keeps each bin's power over the pass as with equal times.
Manual checks: --hold FM_V AM_V holds both inputs at fixed volts (--fm-off / --am-off switch a modulation off).

Settings and calibration come from rf_calibration.py, today's FM offset from data/fm_offset.json (tools/check_offset.py).
RF never goes above max_dbm; the MXG is reset and set to a safe level before RF comes on. Every run is logged to
data/rf_events.jsonl.
"""
import argparse
import time

from mxg_driver import MxgDriver, MxgError
from rf_calibration import load_calibration
from rf_profile import BinTiming, DriveError, build_waveforms, print_drive_table, profile_to_drive, read_profile
from run_log import hold_fields, log_event, new_run_id, run_fields


def parse_args():
    p = argparse.ArgumentParser(description="Put a power profile on the MXG's RF output (card-driven FM + AM).")
    p.add_argument("profile", nargs="?", help="CSV freq_mhz,power_mw (or power_dbm), optional time_weight")
    p.add_argument("--plan", action="store_true", help="print the bin table only, no hardware")
    p.add_argument("--seconds", type=float, default=30.0, help="how long RF stays on (default 30)")
    t = p.add_argument_group("bin timing")
    t.add_argument("--bin-us", type=float, default=None, help="dwell per bin (default: 1 / closest bin spacing)")
    t.add_argument("--pass-us", type=float, default=None,
                   help="time for one pass over all bins (steps included), shared out by time_weight; overrides --bin-us")
    t.add_argument("--step-us", type=float, default=15.0, help="generator step time added to every bin (default 15)")
    t.add_argument("--reverse", action="store_true", help="drive the bins from the last row to the first")
    t.add_argument("--keep-average", action="store_true",
                   help="with time_weight: change each bin's level so its power over a pass stays as with equal times")
    m = p.add_argument_group("manual checks")
    m.add_argument("--hold", nargs=2, type=float, metavar=("FM_V", "AM_V"), help="hold both inputs at fixed volts")
    m.add_argument("--level", type=float, default=-10.0, help="CW level for --hold, dBm (default -10)")
    m.add_argument("--fm-off", action="store_true", help="FM switched off: the carrier sits at the CW frequency")
    m.add_argument("--am-off", action="store_true", help="AM switched off: the plain CW level")
    o = p.add_argument_group("overrides of rf_calibration.py (default: its value)")
    o.add_argument("--offset", type=float, help="FM offset at 0 V, kHz")
    o.add_argument("--fm-gain", type=float, help="measured / set FM deviation")
    o.add_argument("--am-delay-us", type=float, help="AM delay against the FM, us")
    o.add_argument("--vmax", type=float, help="FM volts at the band edges")
    o.add_argument("--am-vmax", type=float, help="largest AM volts")
    o.add_argument("--am-depth", type=float, help="exponential AM depth set on the MXG, dB")
    o.add_argument("--center", type=float, help="centre frequency, MHz")
    o.add_argument("--span", type=float, help="FM span, kHz")
    o.add_argument("--rate", type=float, help="card samples per second")
    o.add_argument("--max-dbm", type=float, help="highest level allowed, dBm")
    o.add_argument("--address", help="MXG VISA address")
    return p.parse_args()


def apply_overrides(a, setup, cal):
    for arg, obj, name in (("offset", cal, "fm_offset_khz"), ("fm_gain", cal, "fm_gain"),
                           ("am_delay_us", cal, "am_delay_us"), ("vmax", setup, "fm_volts_at_edge"),
                           ("am_vmax", setup, "am_volts_max"), ("am_depth", setup, "am_depth_db"),
                           ("center", setup, "center_mhz"), ("span", setup, "span_khz"), ("rate", setup, "rate_hz"),
                           ("max_dbm", setup, "max_dbm"), ("address", setup, "mxg_address")):
        if getattr(a, arg) is not None:
            setattr(obj, name, getattr(a, arg))
            if arg == "offset":
                cal.fm_offset_from = "--offset"


def main():
    a = parse_args()
    setup, cal = load_calibration()
    apply_overrides(a, setup, cal)

    if a.hold:
        fm_v, am_v = a.hold
        if abs(fm_v) > setup.fm_volts_at_edge or abs(am_v) > setup.am_volts_max:
            raise SystemExit(f"--hold volts: FM within +/-{setup.fm_volts_at_edge:g} V, AM within +/-{setup.am_volts_max:g} V")
        if a.level > setup.max_dbm:
            raise SystemExit(f"--level is above the {setup.max_dbm:g} dBm limit")
        cw_dbm, label = a.level, f"hold FM {fm_v:+g} V AM {am_v:+g} V"
        fields = hold_fields(setup, cal, label, a.seconds, cw_dbm, a.fm_off)
    else:
        if not a.profile:
            raise SystemExit("give a profile CSV, or --hold FM_V AM_V")
        timing = BinTiming(bin_us=a.bin_us, pass_us=a.pass_us, step_us=a.step_us, reverse=a.reverse,
                           keep_average=a.keep_average)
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
