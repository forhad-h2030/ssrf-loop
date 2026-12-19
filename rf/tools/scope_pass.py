#!/usr/bin/env python3
"""One pass of a profile, measured bin by bin on the scope: asked against measured. Stop the GUI's server first.
RF OUT -> scope CH1 (50 ohm). Plot and table go to data/scope_pass/.
    python tools/scope_pass.py profile_two_groups.csv [--bin-us 35] [--address TCPIP::<scope>::INSTR]
The scope keeps 10000 points, so it samples below 32.68 MHz; the known band (undersampling) gives the frequency back.
"""
import argparse
import csv
import sys
from datetime import datetime
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mxg_driver import MxgDriver, MxgError  # noqa: E402
from rf_calibration import BIN_US, load_calibration  # noqa: E402
from rf_profile import BinTiming, DriveError, build_waveforms, profile_to_drive, read_profile  # noqa: E402
from run_log import DATA_DIR, log_event, new_run_id, run_fields  # noqa: E402
from tools.scope_read import Scope  # noqa: E402

OUT_DIR = DATA_DIR / "scope_pass"
SCOPE_LOSS_DB = 2.5  # 18 Dec: the scope reads this much below the MXG's setting (cause not known yet)
DARK_DB = -18.6  # 18 Dec: AM at -1 V
DIVS = (100e-6, 200e-6, 400e-6, 1e-3)  # s per division, 10 divisions
MARGIN_S = 200e-6  # dark shown before and after the pass
MIRROR_HZ = 15e3  # too close to a multiple of half the sample rate: not measurable
OK_KHZ, OK_DB = 5.0, 1.0


def peak_volts(dbm):
    return np.sqrt(2 * 50 * 1e-3 * 10 ** (np.asarray(dbm) / 10))


def bin_edges(drive):
    """Start and end of each bin, s from the pass start, in drive order."""
    ends = np.cumsum(drive.samples_per_bin[drive.order]) / drive.rate_hz
    return np.concatenate([[0.0], ends[:-1]]), ends


def trigger_point(volts, dark):
    """(bin index, level): the largest rise above everything before it."""
    before = np.maximum.accumulate(np.concatenate([[dark], volts[:-1]]))
    k = int(np.argmax(volts / before))
    return k, float(np.sqrt(volts[k] * before[k])), 20 * np.log10(volts[k] / before[k])


def tone(t, v, f):
    """Complex amplitude of a sine of f Hz in v."""
    w = 2 * np.pi * f * t
    a, b, _ = np.linalg.lstsq(np.column_stack([np.cos(w), np.sin(w), np.ones_like(w)]), v, rcond=None)[0]
    return a - 1j * b


def find_tone(t, v, lo, hi):
    """(peak volts, Hz) of the strongest sine between lo and hi."""
    v = v - v.mean()
    step = 1 / (4 * (t[-1] - t[0]))
    grid = np.arange(lo, hi + step, step)
    best = grid[np.argmax(np.abs(np.exp(-2j * np.pi * np.outer(grid, t)) @ (v * np.hanning(len(v)))))]
    for _ in range(5):
        step /= 3
        near = np.clip(best + step * np.arange(-3, 4), lo, hi)
        best = max(near, key=lambda f: fit_power(t, v, f))
    return abs(tone(t, v, best)), float(best)


def fit_power(t, v, f):
    """How much of v a sine of f Hz explains."""
    w = 2 * np.pi * f * t
    m = np.column_stack([np.cos(w), np.sin(w)])
    return float(((m @ np.linalg.lstsq(m, v, rcond=None)[0]) ** 2).sum())


def align(t, v, starts, ends, freqs, volts, reach_s=60e-6):
    """Shift of the pass against the trigger, from the asked bins. (s, quality 0 to 1)"""
    mixed = [v * np.exp(-2j * np.pi * f * t) for f in freqs]
    sums = [np.concatenate([[0], np.cumsum(m)]) for m in mixed]
    best = (-1.0, 0.0)
    for shift in np.arange(-reach_s, reach_s, 1e-6):
        i0, i1 = np.searchsorted(t, starts + shift), np.searchsorted(t, ends + shift)
        score = sum(a * abs(s[j1] - s[j0]) for a, s, j0, j1 in zip(volts, sums, i0, i1))
        best = max(best, (score, shift))
    i0, i1 = np.searchsorted(t, starts + best[1]), np.searchsorted(t, ends + best[1])
    inside = v[i0[0]:i1[-1]]
    norm = np.sqrt((inside ** 2).sum() / 2 * (volts ** 2 * (i1 - i0)).sum())
    return best[1], best[0] / norm if norm else 0.0


def envelope(t, v, starts, ends, freqs, smooth_s=4e-6):
    """Peak volts against time: mixed down with each bin's measured frequency, short average."""
    out = np.full(len(t), np.nan)
    n = max(1, round(smooth_s / (t[1] - t[0])))
    for k, f in enumerate(freqs):
        lo = -np.inf if k == 0 else starts[k]
        hi = np.inf if k == len(freqs) - 1 else ends[k]
        smooth = 2 * np.abs(np.convolve(v * np.exp(-2j * np.pi * f * t), np.ones(n) / n, "same"))
        m = (t >= lo) & (t < hi)
        out[m] = smooth[m]
    return out


def measure(t, v, drive, setup):
    """Table of the bins and the dark before and after."""
    fs = 1 / (t[1] - t[0])
    asked_hz, asked_dbm = drive.freq_mhz[drive.order] * 1e6, drive.power_dbm[drive.order]
    starts, ends = bin_edges(drive)
    shift, quality = align(t, v, starts, ends, asked_hz, peak_volts(asked_dbm))
    starts, ends = starts + shift, ends + shift
    step = drive.step_samples / drive.rate_hz
    band = setup.center_mhz * 1e6 + np.array([-1, 1]) * setup.span_khz * 1e3 / 2
    got_v, got_hz, unclear = [], [], []
    for f, s, e in zip(asked_hz, starts, ends):
        zone = np.floor(f / (fs / 2)) * fs / 2  # frequencies mirror at multiples of fs/2
        lo, hi = max(band[0] - 20e3, zone + MIRROR_HZ), min(band[1] + 20e3, zone + fs / 2 - MIRROR_HZ)
        m = (t >= s + step) & (t < e - 2e-6)
        a, g = find_tone(t[m], v[m], lo, hi)
        got_v.append(a)
        got_hz.append(g)
        unclear.append(min(f - zone, zone + fs / 2 - f) < MIRROR_HZ)
    dark = []
    for f, m in ((got_hz[0], t < starts[0] - 20e-6), (got_hz[-1], t > ends[-1] + 80e-6)):
        dark.append(20 * np.log10(abs(tone(t[m], v[m], f)) / max(got_v)) if m.sum() > 50 else np.nan)
    got_v, got_hz = np.array(got_v), np.array(got_hz)
    return dict(shift=shift, quality=quality, starts=starts, ends=ends, asked_hz=asked_hz, asked_dbm=asked_dbm,
                got_hz=got_hz, got_dbm=10 * np.log10(got_v ** 2 / 100 * 1e3), unclear=unclear, dark=dark,
                env=envelope(t, v, starts, ends, got_hz))


def report(r):
    common = float(np.median(r["got_dbm"] - r["asked_dbm"]))
    khz, db = (r["got_hz"] - r["asked_hz"]) / 1e3, r["got_dbm"] - r["asked_dbm"] - common
    print(f"\nscope against asked, all bins together: {common:+.2f} dB (taken out of 'dB off' below)")
    print(f"{'bin':>3} {'from us':>8} | {'MHz asked':>9} {'measured':>9} {'kHz off':>8} | {'dBm asked':>9} {'scope':>7} {'dB off':>7}")
    bad = 0
    for k in range(len(khz)):
        wrong = abs(khz[k]) > OK_KHZ or abs(db[k]) > OK_DB
        bad += wrong
        note = ("  <-- CHECK" if wrong else "") + ("  (near the scope's mirror frequency)" if r["unclear"][k] else "")
        print(f"{k + 1:3d} {(r['starts'][k] - r['starts'][0]) * 1e6:8.1f} | {r['asked_hz'][k] / 1e6:9.4f} {r['got_hz'][k] / 1e6:9.4f} "
              f"{khz[k]:+8.1f} | {r['asked_dbm'][k]:9.2f} {r['got_dbm'][k]:7.2f} {db[k]:+7.2f}{note}")
    print(f"\n{len(khz) - bad} of {len(khz)} bins within {OK_KHZ:g} kHz and {OK_DB:g} dB (each read after its step)")
    print(f"dark before / after the pass: {r['dark'][0]:.1f} / {r['dark'][1]:.1f} dB against the strongest bin")
    if r["quality"] < 0.7:
        print(f"WARNING: the record fits the asked pass poorly ({r['quality']:.2f} of 1): wrong trigger, or FM or AM not working")
    return common


def slices(t, r, width_s=10e-6):
    """Level every 10 us inside each bin: how fast it settles after each jump."""
    top = r["got_dbm"].max() - r["asked_dbm"].max()
    n = round(float((r["ends"] - r["starts"]).max()) / width_s)
    if n > 12:
        return
    print("\nscope dBm every 10 us inside each bin ('asked' is set so that the strongest bin agrees)")
    print(f"{'bin':>3} {'jump':>6} {'asked':>6} | " + " ".join(f"{(k + 1) * 10:>6d}" for k in range(n)) + "  us")
    asked = r["asked_dbm"] + top
    for k, (s, e) in enumerate(zip(r["starts"], r["ends"])):
        jump = f"{asked[k] - asked[k - 1]:+.1f}" if k else "dark"
        row = []
        for j in range(n):
            m = (t >= s + j * width_s) & (t < min(s + (j + 1) * width_s, e))
            row.append(f"{10 * np.log10(np.mean(r['env'][m] ** 2) / 100 * 1e3):6.1f}" if m.sum() else " " * 6)
        print(f"{k + 1:3d} {jump:>6} {asked[k]:6.1f} | " + " ".join(row))


def save(t, r, common, name):
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    base = OUT_DIR / f"{datetime.now():%Y%m%d_%H%M%S}_{Path(name).stem}"
    with open(f"{base}.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["bin", "start_us", "mhz_asked", "mhz_scope", "dbm_asked", "dbm_scope"])
        for k in range(len(r["starts"])):
            w.writerow([k + 1, f"{(r['starts'][k] - r['starts'][0]) * 1e6:.2f}", f"{r['asked_hz'][k] / 1e6:.5f}",
                        f"{r['got_hz'][k] / 1e6:.5f}", f"{r['asked_dbm'][k]:.2f}", f"{r['got_dbm'][k]:.2f}"])
    print(f"saved {base}.csv")
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("no plot: matplotlib is not installed")
        return
    t0 = r["starts"][0]
    x = np.column_stack([r["starts"], r["ends"]]).ravel()
    fig, (a, b) = plt.subplots(2, 1, figsize=(10, 7), sharex=True, constrained_layout=True)
    a.plot((t - t0) * 1e6, 20 * np.log10(np.maximum(r["env"], 1e-5)) + 10, color="#d04040", lw=1.2, label="scope")
    a.plot((x - t0) * 1e6, np.repeat(r["asked_dbm"] + common, 2), "--", color="#222222", lw=1.2,
           label=f"asked ({common:+.1f} dB)")
    a.set(ylabel="RF level (dBm)", title=f"{Path(name).name}: one pass")
    a.legend()
    b.plot((x - t0) * 1e6, np.repeat(r["asked_hz"], 2) / 1e6, "--", color="#222222", lw=1.2, label="asked")
    b.plot(((r["starts"] + r["ends"]) / 2 - t0) * 1e6, r["got_hz"] / 1e6, "o", color="#2a78d6", label="scope")
    b.set(ylabel="frequency (MHz)", xlabel="time from the pass start (us)")
    b.legend()
    for p in (a, b):
        p.grid(True, alpha=0.3)
    fig.savefig(f"{base}.png", dpi=130)
    print(f"saved {base}.png")


def level_control_off(mxg):
    """ALC off; its power search is done once at full level (modulation off), not again with the AM dark."""
    for cmd in ("OUTPut:MODulation:STATe OFF", "POWer:ALC:SEARch OFF", "POWer:ALC:STATe OFF", "OUTPut:STATe ON",
                "POWer:ALC:SEARch ONCE"):
        mxg.gen.write(cmd)
    mxg.gen.query("*OPC?")
    for cmd in ("OUTPut:STATe OFF", "OUTPut:MODulation:STATe ON"):
        mxg.gen.write(cmd)
    mxg.gen.query("*OPC?")
    mxg.check_mxg_errors(f"level control off (ALC {mxg.gen.query('POWer:ALC:STATe?').strip()}), power search at full level")


def main():
    p = argparse.ArgumentParser(description="One pass of a profile, measured bin by bin on the scope.")
    p.add_argument("profile", help="CSV, as for run_power_profile.py")
    p.add_argument("--bin-us", type=float, default=BIN_US, help=f"dwell per bin, us (default {BIN_US:g})")
    p.add_argument("--shift-db", type=float, default=0.0, help="whole profile up or down, dB (does the level matter?)")
    p.add_argument("--alc-off", action="store_true", help="MXG's automatic level control off (it undershoots after big "
                   "drops); this run only, levels may differ")
    p.add_argument("--address", help="scope VISA address (default: SCOPE_ADDRESS in lab_settings.py)")
    a = p.parse_args()
    setup, cal = load_calibration()
    timing = BinTiming(bin_us=a.bin_us)
    try:
        profile = read_profile(a.profile)
        profile.power_dbm = profile.power_dbm + a.shift_db
        drive = profile_to_drive(profile, timing, setup, cal)
    except DriveError as e:
        raise SystemExit(str(e))
    fm, am = build_waveforms(drive, cal)
    pass_s = drive.pass_us * 1e-6
    div = next((d for d in DIVS if 10 * d >= pass_s + 2 * MARGIN_S), None)
    if div is None:
        raise SystemExit(f"a pass of {pass_s * 1e3:.1f} ms is too long for this test (at most {(10 * DIVS[-1] - 2 * MARGIN_S) * 1e3:.1f} ms)")
    volts = peak_volts(drive.power_dbm[drive.order] - SCOPE_LOSS_DB)
    k, level, rise_db = trigger_point(volts, volts.max() * 10 ** (DARK_DB / 20))
    if rise_db < 2:
        raise SystemExit("no step of 2 dB or more to trigger on: this profile rises too smoothly")
    before = (10 * div - pass_s) / 2 + bin_edges(drive)[0][k]
    scale = next((s for s in (0.01, 0.02, 0.05, 0.1, 0.2) if 3.8 * s >= peak_volts(drive.cw_dbm)), 0.5)
    print(f"{len(volts)} bins, pass {pass_s * 1e3:.3f} ms; scope {div * 1e6:g} us/div, trigger on the rise into bin {k + 1} at "
          f"{level * 1e3:.0f} mV; FM offset {cal.fm_offset_khz:+.2f} kHz ({cal.fm_offset_from})")

    scope = Scope(a.address, rf_volts_div=scale)
    run_id = new_run_id("scope")
    fields = run_fields(drive, timing, setup, cal, a.profile, None)
    logged = False
    try:
        scope.setup_single(div, level, 100 * before / (10 * div))
        with MxgDriver(setup) as mxg:
            mxg.configure_mxg(drive.cw_dbm, cal)
            if a.alc_off:
                level_control_off(mxg)
            try:
                log_event("on", run_id, **fields)
                logged = True
                mxg.play_once(fm, am, before_start=scope.check_and_arm)
            finally:
                mxg.stop()
                if logged:
                    log_event("off", run_id, **fields)
                print("RF off")
        t, v = scope.single_record()
    except (MxgError, RuntimeError) as e:
        raise SystemExit(str(e))
    finally:
        scope.close()
    t = t + bin_edges(drive)[0][k]  # 0 = pass start, as far as the trigger tells
    r = measure(t, v, drive, setup)
    common = report(r)
    slices(t, r)
    save(t, r, common, a.profile)


if __name__ == "__main__":
    main()
