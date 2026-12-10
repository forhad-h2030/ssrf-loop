#!/usr/bin/env python3
"""Sinusoidal power profile in mW across the band, for run_power_profile.py:
    P(f) = P_max * (c + (1 - c) * (1 + sin(2 pi periods x + phase)) / 2),  x = 0..1 across the bins,
so the power swings between min_frac * P_max and P_max.
    python make_sine_profile.py --bins 17 --periods 2 --min-frac 0.1 --max-dbm -9 --out profile_sine.csv
Bins are spread evenly over center +/- (span/2 - half a spacing).
"""
import argparse

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent  # project folder: core modules, data/, profiles/
sys.path.insert(0, str(ROOT))

from rf_profile import profile_path  # noqa: E402

import numpy as np

CENTER_MHZ, SPAN_KHZ = 32.68, 400.0


def main():
    p = argparse.ArgumentParser(description="Sinusoidal mW profile.")
    p.add_argument("--bins", type=int, default=17)
    p.add_argument("--periods", type=float, default=2.0, help="full sine periods across the band")
    p.add_argument("--phase-deg", type=float, default=-90.0, help="-90: start at the minimum")
    p.add_argument("--min-frac", type=float, default=0.1, help="lowest power as a fraction of the peak (0.1 = -10 dB)")
    p.add_argument("--max-dbm", type=float, default=-9.0)
    p.add_argument("--span", type=float, default=SPAN_KHZ)
    p.add_argument("--out", default="profile_sine.csv", help="bare name: written into profiles/")
    a = p.parse_args()
    a.out = profile_path(a.out)  # bare name: written into profiles/

    step = a.span / a.bins  # kHz
    off = (np.arange(a.bins) - (a.bins - 1) / 2) * step
    x = np.arange(a.bins) / (a.bins - 1)
    s = (1 + np.sin(2 * np.pi * a.periods * x + np.radians(a.phase_deg))) / 2
    mw = 10 ** (a.max_dbm / 10) * (a.min_frac + (1 - a.min_frac) * s)
    with open(a.out, "w") as f:
        f.write("freq_mhz,power_mw\n")
        f.write(f"# sine: {a.periods:g} periods over {a.bins} bins {step:.2f} kHz apart, {a.min_frac:g}..1 of "
                f"{a.max_dbm:g} dBm\n")
        for o, w in zip(off, mw):
            f.write(f"{CENTER_MHZ + o / 1e3:.5f},{w:.5g}\n")
    print(f"{a.out}: {a.bins} bins {step:.2f} kHz apart, {mw.min():.4g}..{mw.max():.4g} mW "
          f"(range {10 * np.log10(mw.max() / mw.min()):.1f} dB)")


if __name__ == "__main__":
    main()
