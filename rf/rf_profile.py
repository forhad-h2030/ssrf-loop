"""Power profile -> what the NI card sends to the MXG. Only numpy: no hardware, so the command line, the GUI and the
analysis scripts can all use it (also on the Mac).

    profile = read_profile("profile_target_mw_m9.csv")       # bare name: looked up in profiles/
    drive = profile_to_drive(profile, BinTiming(bin_us=51), setup, calibration)
    print_drive_table(drive)
    fm_wave, am_wave = build_waveforms(drive, calibration)

How a profile becomes a drive:
    frequency -> FM volts (card ao0 -> MXG rear FM input)    fm_volts()
    power     -> AM volts (card ao1 -> MXG rear AM input)    am_volts(): the strongest bin is the MXG's CW level at
                 0 V, every other bin is lowered from it along the measured exponential-AM curve
    time      -> card samples per bin (step + dwell)         samples_per_bin()
Problems the user can fix (profile outside the band, power range too deep, ...) raise DriveError with a plain message.
"""
from __future__ import annotations

import csv
import math
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np


PROFILES_DIR = Path(__file__).resolve().parent / "profiles"


def profile_path(name):
    """Where a profile is: a bare file name means profiles/<name>; a path with a folder is used as given."""
    p = Path(name)
    return PROFILES_DIR / p if p.parent == Path(".") else p


ROUNDING_DB = 1e-3  # allowance at the power limits: powers come as text in mW, rounded to 6 digits


class DriveError(ValueError):
    """A profile or setting that cannot be driven; the message says why and what to change."""


def dbm_to_mw(dbm):
    return np.power(10.0, np.divide(dbm, 10))


def mw_to_dbm(mw):
    return 10 * np.log10(mw)


@dataclass
class Profile:
    """One row per bin that is driven (0 mW rows are left out)."""
    path: str
    freq_mhz: np.ndarray
    power_dbm: np.ndarray
    time_weight: np.ndarray  # third column, 1 if absent: how long this bin is held compared with the others


def read_profile(path) -> Profile:
    """Profile CSV: header freq_mhz,power_dbm or freq_mhz,power_mw, optional third column time_weight. Lines starting
    with # are comments."""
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
    if head[1] == "power_mw":  # linear power: a bin of 0 mW is not driven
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
    """How long each bin lasts and in which order the bins are driven: chosen per run (command line or GUI)."""
    bin_us: float | None = None  # dwell per bin (weight 1); None: 1 / closest bin spacing
    pass_us: float | None = None  # the whole pass, steps included, shared out by time_weight; overrides bin_us
    step_us: float = 15.0  # added to every bin for the MXG to reach the new frequency and level
    reverse: bool = False  # drive the bins from the last row to the first
    keep_average: bool = False  # with time weights: change each level so its power over a pass stays as with equal times


@dataclass
class DriveSignals:
    """Everything needed to drive one profile: per bin (profile order) its volts and its number of card samples."""
    freq_mhz: np.ndarray
    power_dbm: np.ndarray  # level while on the bin (after keep_average)
    time_weight: np.ndarray
    fm_volts: np.ndarray
    am_volts: np.ndarray
    samples_per_bin: np.ndarray  # step included
    step_samples: int
    cw_dbm: float  # MXG level, the strongest bin (AM at 0 V)
    rate_hz: float
    order: np.ndarray  # bin indices in the order they are driven
    notes: list = field(default_factory=list)  # warnings worth showing the user

    @property
    def pass_us(self):
        return self.samples_per_bin.sum() / self.rate_hz * 1e6

    @property
    def bin_us_each(self):
        return self.samples_per_bin / self.rate_hz * 1e6

    @property
    def power_over_pass_dbm(self):
        """Each bin's power averaged over a whole pass: its level x its share of the pass time."""
        return mw_to_dbm(dbm_to_mw(self.power_dbm) * self.samples_per_bin / self.samples_per_bin.sum())


def closest_spacing_hz(freq_mhz, span_khz):
    """The smallest gap between bins; bins at the same frequency (a single frequency profile) have no gap between them,
    and a profile without any gap counts as one bin."""
    gaps = np.diff(np.sort(freq_mhz))
    gaps = gaps[gaps > 1e-9]
    return gaps.min() * 1e6 if len(gaps) else span_khz * 1e3 / 2


def fm_volts(freq_mhz, setup, calibration):
    """Bin frequencies -> FM input volts: the band edges (center +/- span/2) at +/- fm_volts_at_edge, divided by the
    measured FM gain (the MXG moves that fraction of the deviation it is set to)."""
    half_hz = setup.span_khz * 1e3 / 2
    offset_hz = (np.asarray(freq_mhz) - setup.center_mhz) * 1e6
    if np.any(np.abs(offset_hz) > half_hz + 1):
        raise DriveError(f"a bin lies outside {setup.center_mhz:g} MHz +/- {setup.span_khz / 2:g} kHz")
    volts = offset_hz / half_hz * setup.fm_volts_at_edge / calibration.fm_gain
    if np.any(np.abs(volts) > 1.0):
        raise DriveError("FM volts above 1 V: lower the span or check the FM gain")
    return volts


def am_volts(power_dbm, calibration):
    """Bin powers -> (AM input volts, CW level dBm, notes). The strongest bin is the CW level at 0 V (the MXG's
    exponential AM cannot raise the level more than about 3.5 dB); the others follow the measured curve, which ends
    at its floor (about -18.65 dB)."""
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
    """Card samples per bin, step included: step + weight x dwell. The dwell is timing.bin_us, or 1 / closest spacing,
    or with timing.pass_us whatever makes the bins add up to that pass. Returns (samples per bin, step samples)."""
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
    """Profile + timing + hardware -> DriveSignals. Raises DriveError for anything the user has to change."""
    freq, dbm, weight = profile.freq_mhz, profile.power_dbm.copy(), profile.time_weight
    counts, step = samples_per_bin(freq, weight, timing, setup.rate_hz, setup.span_khz)
    notes = []
    if timing.keep_average:  # level x own share of the pass = profile power x 1/N
        dbm = dbm + 10 * np.log10(counts.sum() / len(freq) / counts)
        notes.append("keep average: levels set to " + ", ".join(f"{d:.2f}" for d in dbm) + " dBm")
    if dbm.max() > setup.max_dbm + ROUNDING_DB:
        raise DriveError(f"a bin ({dbm.max():.2f} dBm) is above the {setup.max_dbm:g} dBm limit")
    dbm = np.minimum(dbm, setup.max_dbm)  # a bin at the limit (only rounded above it) plays at the limit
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
    """FM and AM samples for one pass, bin after bin in drive order, each held for its samples (the first step samples
    are the MXG moving, at the bin's own setting). The AM is delayed by the measured AM delay against the FM."""
    fm = np.concatenate([np.full(drive.samples_per_bin[i], drive.fm_volts[i]) for i in drive.order])
    am = np.concatenate([np.full(drive.samples_per_bin[i], drive.am_volts[i]) for i in drive.order])
    shift = round(calibration.am_delay_us * 1e-6 * drive.rate_hz)
    return fm, np.roll(am, shift) if shift else am  # positive: level changes later than frequency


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
