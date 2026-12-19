"""The power profiles made without a model: random, single frequency, sinusoidal. Each event gets one; used by the RF
trigger server (rf/tcp_run_power_profile.py). Every function returns (freq_mhz, power_mw)."""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent / "rf"))
from rf_calibration import CENTER_MHZ, SPAN_KHZ  # noqa: E402

BAND_HALF_KHZ = SPAN_KHZ / 2  # lines: may use the whole band, edges included
HALF_SPAN_KHZ = BAND_HALF_KHZ - 10.0  # random, sine: stay a little inside
SPACING_KHZ = 2.7  # random: bin spacing, as in the target profile
BINS = 20
DEPTH_DB = 15.0  # random: bins from the top - DEPTH_DB up to the top (the AM reaches about 18 dB below the strongest)
MODES = ("random", "single", "sine")
NAMES = {"model": "AI-inferred", "random": "random", "single": "single frequency", "sine": "sinusoidal",
         "lines": "equal lines", "baseline": "baseline (RF off)"}  # as shown (lines, baseline: RF side only)
# baseline: no profile at all, RF off: the events only pass through, to measure the noise
ORDERS = ("forward", "reverse")  # the order the card drives the bins: low to high frequency, or high to low


def random_profile(rng, bins=BINS, top_dbm=1.0, depth_db=DEPTH_DB):
    """bins bins, SPACING_KHZ apart, in 1 to 3 blocks with gaps between; random power per bin."""
    grid = np.arange(-HALF_SPAN_KHZ, HALF_SPAN_KHZ + 1e-9, SPACING_KHZ)  # every frequency a bin may use, kHz
    n_blocks = int(rng.integers(1, min(3, bins // 4) + 1)) if bins >= 4 else 1
    cuts = np.sort(rng.choice(np.arange(1, bins), n_blocks - 1, replace=False)) if n_blocks > 1 else []
    sizes = np.diff(np.concatenate([[0], cuts, [bins]])).astype(int)
    free = np.ones(len(grid), bool)
    freq = []
    for size in sizes:
        starts = [i for i in range(len(grid) - size + 1) if free[max(i - 5, 0):i + size + 5].all()]  # 5-bin gaps
        i0 = int(rng.choice(starts))
        free[i0:i0 + size] = False
        freq += list(CENTER_MHZ + grid[i0:i0 + size] / 1e3)
    freq = np.sort(np.array(freq))
    dbm = rng.uniform(top_dbm - depth_db, top_dbm, len(freq))
    return freq, 10 ** (dbm / 10)


def single_profile(freq_mhz, top_dbm, bins=BINS):
    """Every bin at the same frequency: all the power there."""
    return np.full(bins, float(freq_mhz)), np.full(bins, 10 ** (top_dbm / 10))


def sine_profile(freq_mhz, top_dbm, span_khz, periods, bins=BINS):
    """Power in mW as a sine across the band, from 10% of the peak up to the peak; it starts at the low point."""
    step = span_khz / bins
    freq = freq_mhz + (np.arange(bins) - (bins - 1) / 2) * step / 1e3
    x = np.arange(bins) / (bins - 1)
    s = (1 + np.sin(2 * np.pi * periods * x - np.pi / 2)) / 2
    return freq, 10 ** (top_dbm / 10) * (0.1 + 0.9 * s)


def lines_profile(freq_mhz, top_dbm, span_khz, bins=BINS):
    """bins lines of equal power, evenly spaced from freq - span/2 to freq + span/2 (both ends included)."""
    return freq_mhz + np.linspace(-span_khz / 2, span_khz / 2, bins) / 1e3, np.full(bins, 10 ** (top_dbm / 10))


def band_problem(mode, freq_mhz, span_khz, periods):
    """Why these settings cannot be driven (None if they can): inside the band, span and periods above 0."""
    if mode == "sine" and (span_khz <= 0 or periods <= 0):
        return "span and periods must be above 0"
    if mode == "lines" and span_khz <= 0:
        return "span must be above 0"
    if mode not in ("single", "sine", "lines"):
        return None
    edge = BAND_HALF_KHZ if mode == "lines" else HALF_SPAN_KHZ
    lo, hi = CENTER_MHZ - edge / 1e3, CENTER_MHZ + edge / 1e3
    half = span_khz / 2e3 if mode in ("sine", "lines") else 0.0
    if not (lo - 1e-9 <= freq_mhz - half and freq_mhz + half <= hi + 1e-9):
        return f"{freq_mhz - half:.4f} to {freq_mhz + half:.4f} MHz is outside {lo:.3f} to {hi:.3f} MHz"
    return None


def describe(mode, freq_mhz, top_dbm, span_khz, periods, depth_db=DEPTH_DB):
    if mode == "single":
        return f"single frequency {freq_mhz:.4f} MHz at {top_dbm:g} dBm"
    if mode == "sine":
        return f"sinusoidal: {freq_mhz:.4f} MHz +/- {span_khz / 2:g} kHz, {periods:g} periods, peak {top_dbm:g} dBm"
    if mode == "random":
        return f"random (blocks of bins, {top_dbm - depth_db:g} to {top_dbm:g} dBm)"
    if mode == "lines":
        return (f"{BINS} equal lines, {freq_mhz - span_khz / 2e3:.4f} to {freq_mhz + span_khz / 2e3:.4f} MHz, "
                f"{span_khz / (BINS - 1):.2f} kHz apart, each {top_dbm:g} dBm")
    return f"{mode}, up to {top_dbm:g} dBm"
