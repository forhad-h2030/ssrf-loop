#!/usr/bin/env python3
"""Turn a target shape (read off the LabVIEW plot, x in its own units, y "Amplitude") into a bin profile CSV for
run_power_profile.py: bins every --step-khz where the shape is non-zero, the strongest bin at --max-dbm.
    python make_profile.py                         # writes profile_target.csv
    python make_profile.py --khz-per-unit 33.33 --step-khz 5 --amplitude
y is power in dB (the plot's 0 floor = no power, no bin); --linear takes y as linear power instead.
"""
import argparse

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent  # project folder: core modules, data/, profiles/
sys.path.insert(0, str(ROOT))

from rf_profile import profile_path  # noqa: E402

import numpy as np

CENTER_MHZ = 32.68
# (x, y) read off the plot (screenshot 2026-11-02): small bump near -1..-0.55, ramp 1.15..2.0, flat top 2.0..2.42
SHAPE = [(-1.05, 0.0), (-1.0, 1.0), (-0.9, 1.3), (-0.75, 1.3), (-0.6, 0.9), (-0.55, 0.0),
         (1.15, 0.0), (1.2, 5.5), (1.25, 6.3), (1.35, 7.2), (1.5, 8.2), (1.65, 9.2), (1.8, 10.3), (1.9, 11.2),
         (1.99, 12.0), (2.0, 20.0), (2.42, 20.0), (2.43, 0.0)]


def main():
    p = argparse.ArgumentParser(description="Bin profile from the target shape.")
    p.add_argument("--khz-per-unit", type=float, default=400 / 12, help="kHz per plot unit (default: -6..6 = 400 kHz)")
    p.add_argument("--step-khz", type=float, default=5.0, help="bin spacing (default 5 kHz)")
    p.add_argument("--bins", type=int, help="pick the spacing that gives about this many bins (overrides --step-khz)")
    p.add_argument("--max-dbm", type=float, default=1.0, help="power of the strongest bin (default 1 dBm)")
    p.add_argument("--linear", action="store_true", help="y is linear power (default: y is power in dB)")
    p.add_argument("--amplitude", action="store_true", help="with --linear: y is amplitude, power goes as y squared")
    p.add_argument("--min-frac", type=float, default=0.02, help="no bin where y is below this fraction of the peak y (the floor)")
    p.add_argument("--mw", action="store_true", help="write the profile in mW (freq_mhz,power_mw) instead of dBm")
    p.add_argument("--out", default="profile_target.csv", help="bare name: written into profiles/")
    a = p.parse_args()
    a.out = profile_path(a.out)  # bare name: written into profiles/

    x, y = np.array(SHAPE).T
    x_lo, x_hi = x.min(), x.max()

    def bins(step_khz):
        step_u = step_khz / a.khz_per_unit
        grid = np.arange(np.ceil(x_lo / step_u) * step_u, x_hi + 1e-9, step_u)
        yg = np.interp(grid, x, y)
        return grid, yg, yg > a.min_frac * y.max()

    if a.bins:  # the spacing that gives this many non-zero bins
        steps = np.arange(0.5, 50, 0.05)
        counts = np.array([bins(s)[2].sum() for s in steps])
        a.step_khz = round(float(steps[np.argmin(np.abs(counts - a.bins))]), 2)
    grid, yg, keep = bins(a.step_khz)
    if a.linear:
        power = yg[keep] ** 2 if a.amplitude else yg[keep]
        dbm = a.max_dbm + 10 * np.log10(power / power.max())
    else:  # y is power in dB: shift so the peak is --max-dbm; the zero floor is "off" (no bin)
        dbm = yg[keep] - yg[keep].max() + a.max_dbm
    mhz = CENTER_MHZ + grid[keep] * a.khz_per_unit / 1e3
    if a.mw:  # write linear power: the strongest bin at --max-dbm, the rest in proportion
        mw = 10 ** (dbm / 10)
        with open(a.out, "w") as f:
            f.write("freq_mhz,power_mw\n")
            f.write(f"# target shape, {a.khz_per_unit:g} kHz per plot unit, bins every {a.step_khz:g} kHz, "
                    f"y as {'linear ' + ('amplitude' if a.amplitude else 'power') if a.linear else 'power in dB'}, "
                    f"peak {mw.max():.4g} mW ({a.max_dbm:g} dBm)\n")
            for m, w in zip(mhz, mw):
                f.write(f"{m:.4f},{w:.5g}\n")
        print(f"{a.out}: {keep.sum()} bins, {mhz.min():.4f}..{mhz.max():.4f} MHz, {mw.min():.4g}..{mw.max():.4g} mW "
              f"(range {dbm.max() - dbm.min():.1f} dB)")
        return
    with open(a.out, "w") as f:
        f.write("freq_mhz,power_dbm\n")
        f.write(f"# target shape, {a.khz_per_unit:g} kHz per plot unit, bins every {a.step_khz:g} kHz, "
                f"y as {'linear ' + ('amplitude' if a.amplitude else 'power') if a.linear else 'power in dB'}, peak {a.max_dbm:g} dBm\n")
        for m, d in zip(mhz, dbm):
            f.write(f"{m:.4f},{d:.2f}\n")
    print(f"{a.out}: {keep.sum()} bins, {mhz.min():.4f}..{mhz.max():.4f} MHz, {dbm.min():.1f}..{dbm.max():.1f} dBm "
          f"(range {dbm.max() - dbm.min():.1f} dB)")


if __name__ == "__main__":
    main()
