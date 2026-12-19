"""Profile -> card samples (no hardware). frequency -> FM volts, power -> AM volts, time -> samples per bin.
    drive = profile_to_drive(read_profile("x.csv"), BinTiming(bin_us=15), setup, calibration)
    fm_wave, am_wave = build_waveforms(drive, calibration)
"""
from __future__ import annotations

import csv
import math
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from rf_calibration import STEP_US


PROFILES_DIR = Path(__file__).resolve().parent / "profiles"


def profile_path(name):
    """A bare name is looked up in profiles/."""
    p = Path(name)
    return PROFILES_DIR / p if p.parent == Path(".") else p


ROUNDING_DB = 1e-3  # mW arrive rounded to 6 digits


class DriveError(ValueError):
    """Cannot be driven; the message says what to change."""


def dbm_to_mw(dbm):
    return np.power(10.0, np.divide(dbm, 10))


def mw_to_dbm(mw):
    return 10 * np.log10(mw)


@dataclass
class Profile:
    """Driven bins (0 mW rows left out)."""
    path: str
    freq_mhz: np.ndarray
    power_dbm: np.ndarray
    time_weight: np.ndarray  # relative hold time, default 1


def read_profile(path) -> Profile:
    """CSV: freq_mhz, power_dbm or power_mw, optional time_weight; # comments."""
    path = profile_path(path)
    if not path.is_file():
        raise DriveError(f"no profile file '{path}'. Profiles in {PROFILES_DIR.name}/: "
                         + ", ".join(sorted(p.name for p in PROFILES_DIR.glob("*.csv"))))
    with open(path, newline="") as f:
        rows = [r for r in csv.reader(f) if r and not r[0].strip().startswith("#")]
    head = [h.strip().lower() for h in rows[0]]
    if head[:2] not in (["freq_mhz", "power_dbm"], ["freq_mhz", "power_mw"]):
        raise DriveError(f"{path}: the first line must be freq_mhz,power_dbm or freq_mhz,power_mw, not {','.join(rows[0])}")
    col = head.index("time_weight") if "time_weight" in head else None
    freq = np.array([float(r[0]) for r in rows[1:]])
    val = np.array([float(r[1]) for r in rows[1:]])
    weight = np.array([float(r[col]) if col is not None and len(r) > col and r[col].strip() else 1.0
                       for r in rows[1:]])
    if head[1] == "power_mw":
        keep = val > 0
        freq, weight, dbm = freq[keep], weight[keep], 10 * np.log10(val[keep])
    else:
        dbm = val
    if len(freq) == 0:
        raise DriveError(f"{path}: no bins")
    if np.any(weight <= 0):
        raise DriveError(f"{path}: time_weight must be above 0")
    return Profile(str(path), freq, dbm, weight)


@dataclass
class BinTiming:
    """Bin time and order, per run."""
    bin_us: float | None = None  # None: 1 / closest spacing
    pass_us: float | None = None  # overrides bin_us
    step_us: float = STEP_US  # added to every bin
    reverse: bool = False
    keep_average: bool = False  # power over a pass as with equal times


@dataclass
class DriveSignals:
    """Per bin (profile order): volts and card samples."""
    freq_mhz: np.ndarray
    power_dbm: np.ndarray
    time_weight: np.ndarray
    fm_volts: np.ndarray
    am_volts: np.ndarray
    samples_per_bin: np.ndarray
    step_samples: int
    cw_dbm: float  # strongest bin, AM 0 V
    rate_hz: float
    order: np.ndarray
    notes: list = field(default_factory=list)

    @property
    def pass_us(self):
        return self.samples_per_bin.sum() / self.rate_hz * 1e6

    @property
    def bin_us_each(self):
        return self.samples_per_bin / self.rate_hz * 1e6

    @property
    def power_over_pass_dbm(self):
        """Level x share of the pass."""
        return mw_to_dbm(dbm_to_mw(self.power_dbm) * self.samples_per_bin / self.samples_per_bin.sum())


def closest_spacing_hz(freq_mhz, span_khz):
    """Smallest gap between distinct bins (half the span if none)."""
    gaps = np.diff(np.sort(freq_mhz))
    gaps = gaps[gaps > 1e-9]
    return gaps.min() * 1e6 if len(gaps) else span_khz * 1e3 / 2


def fm_volts(freq_mhz, setup, calibration):
    """Band edges at +/- fm_volts_at_edge, divided by the measured FM gain."""
    half_hz = setup.span_khz * 1e3 / 2
    offset_hz = (np.asarray(freq_mhz) - setup.center_mhz) * 1e6
    if np.any(np.abs(offset_hz) > half_hz + 1):
        raise DriveError(f"a bin lies outside {setup.center_mhz:g} MHz +/- {setup.span_khz / 2:g} kHz")
    volts = offset_hz / half_hz * setup.fm_volts_at_edge / calibration.fm_gain
    if np.any(np.abs(volts) > 1.0):
        raise DriveError("FM volts above 1 V: lower the span or check the FM gain")
    return volts


def am_volts(power_dbm, calibration):
    """(volts, CW dBm, notes): strongest bin = CW at 0 V, the others down the measured curve."""
    curve_v, curve_db = calibration.am_curve_volts, calibration.am_curve_db
    cw_dbm = float(np.max(power_dbm))
    below = np.asarray(power_dbm) - cw_dbm
    notes = []
    if below.min() < curve_db[0] - 0.5:
        raise DriveError(f"the power range {-below.min():.1f} dB is deeper than the AM can go (about {-curve_db[0]:.1f} dB): "
                         "raise the weakest bins or lower the strongest")
    if below.min() < curve_db[0]:
        notes.append(f"bins within 0.5 dB beyond the AM floor ({curve_db[0]:.2f} dB) are driven at the floor")
    return np.interp(below, curve_db, curve_v), cw_dbm, notes


def samples_per_bin(freq_mhz, time_weight, timing, rate_hz, span_khz):
    """(step + weight x dwell per bin, step), in samples."""
    step = round(timing.step_us * 1e-6 * rate_hz)
    if timing.pass_us:
        total = round(timing.pass_us * 1e-6 * rate_hz)
        dwell = (total - len(freq_mhz) * step) / time_weight.sum()
        if dwell * time_weight.min() < 1:
            raise DriveError(f"a pass of {timing.pass_us:g} us leaves no time after the {len(freq_mhz)} steps of "
                             f"{timing.step_us:g} us")
    else:
        seconds = timing.bin_us * 1e-6 if timing.bin_us else 1.0 / closest_spacing_hz(freq_mhz, span_khz)
        dwell = math.ceil(seconds * rate_hz)
    return step + np.maximum(1, np.round(time_weight * dwell)).astype(int), step


def drive_order(n_bins, reverse=False):
    order = np.arange(n_bins)
    return order[::-1] if reverse else order


def profile_to_drive(profile, timing, setup, calibration):
    """Profile + timing -> DriveSignals."""
    freq, dbm, weight = profile.freq_mhz, profile.power_dbm.copy(), profile.time_weight
    counts, step = samples_per_bin(freq, weight, timing, setup.rate_hz, setup.span_khz)
    notes = []
    if timing.keep_average:
        dbm = dbm + 10 * np.log10(counts.sum() / len(freq) / counts)
        notes.append("keep average: levels set to " + ", ".join(f"{d:.2f}" for d in dbm) + " dBm")
    if dbm.max() > setup.max_dbm + ROUNDING_DB:
        raise DriveError(f"a bin ({dbm.max():.2f} dBm) is above the {setup.max_dbm:g} dBm limit")
    dbm = np.minimum(dbm, setup.max_dbm)
    fm = fm_volts(freq, setup, calibration)
    am, cw_dbm, am_notes = am_volts(dbm, calibration)
    notes += am_notes
    spacing_hz = closest_spacing_hz(freq, setup.span_khz)
    short = (counts - step) / setup.rate_hz < 0.9 / spacing_hz
    if short.any() and (timing.bin_us or timing.pass_us) and len(set(counts)) > 1:
        notes.append(f"{short.sum()} bins hold less than 1/spacing ({1e6 / spacing_hz:.0f} us): they spread into neighbours")
    return DriveSignals(freq, dbm, weight, fm, am, counts, step, cw_dbm, setup.rate_hz,
                        drive_order(len(freq), timing.reverse), notes)


def build_waveforms(drive, calibration):
    """One pass of FM and AM samples; AM shifted by am_delay_us."""
    fm = np.concatenate([np.full(drive.samples_per_bin[i], drive.fm_volts[i]) for i in drive.order])
    am = np.concatenate([np.full(drive.samples_per_bin[i], drive.am_volts[i]) for i in drive.order])
    shift = round(calibration.am_delay_us * 1e-6 * drive.rate_hz)
    return fm, np.roll(am, shift) if shift else am


def print_drive_table(drive, out=print):
    counts, us = drive.samples_per_bin, drive.bin_us_each
    same = len(set(counts)) == 1
    out(f"MXG: {len(counts)} bins, " + (f"each {counts[0]} samples = {us[0]:.1f} us" if same else
        f"{us.min():.1f} to {us.max():.1f} us each") + f" ({drive.step_samples} samples of each for the generator's "
        f"step), pass {drive.pass_us / 1e3:.3f} ms, CW level {drive.cw_dbm:.2f} dBm")
    out(f"{'MHz':>9} {'bin dBm':>8} {'weight':>7} {'us':>7} {'FM V':>8} {'AM V':>8} {'power over a pass dBm':>22}")
    for row in zip(drive.freq_mhz, drive.power_dbm, drive.time_weight, us, drive.fm_volts, drive.am_volts,
                   drive.power_over_pass_dbm):
        out("{:9.4f} {:8.2f} {:7.2f} {:7.1f} {:+8.4f} {:+8.4f} {:22.2f}".format(*row))
