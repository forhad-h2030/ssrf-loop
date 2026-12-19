#!/usr/bin/env python3
"""The driven RF as the scope sees it (CH1, 50 ohm), for the GUI's scope panel; a program of its own, so it never
delays the server. One line per measured pass: DATA {json}. Closing the input stops it.
    python tools/scope_live.py --level -2 --bin-us 35 [--address TCPIP::<scope>::INSTR]   # single pass
    python tools/scope_live.py --level -2 --repeat [--server infer]                       # pass after pass
Single pass: the scope triggers on the RF rise. --repeat: a record of two passes at any moment, then the next when
ready; one whole pass is found in it. The applied profile is the one the server saved that fits the record.
"""
import argparse
import json
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rf_calibration import BIN_US, PEAK_DBM, load_calibration  # noqa: E402
from rf_profile import BinTiming, DriveError, profile_to_drive  # noqa: E402
from tcp_run_power_profile import RECEIVED_DIR, Refused, to_profile  # noqa: E402
from tools.scope_pass import DIVS, MARGIN_S, SCOPE_LOSS_DB, align, bin_edges, measure, peak_volts  # noqa: E402
from tools.scope_read import Scope  # noqa: E402
from tools.tinysa_sweeps import lower_priority  # noqa: E402

TRIGGER_DB = -12.0  # against the strongest bin; the dark level is near -19
BEFORE = 0.2  # part of the record before the trigger
MIN_FIT = 0.7  # of 1
NEWEST, MAX_AGE_S = 8, 20.0  # saved profiles that can belong to a record
SAVED = {"drive": "list_*.csv", "infer": "*_mxg*.csv"}  # the servers' files in data/from_nmr
JUST_CHANGED_S = 0.3  # --repeat: a profile this new may have come after the record
FORCE_AFTER_S = 0.1  # --repeat: no trigger (weak profile, or RF off): record anyway


class Reader:
    """Arms the scope and reads CH1; the scaling is asked once per time scale (each question takes 9 ms)."""

    def __init__(self, scope, level_dbm, repeat=False):
        self.scope, self.dev, self.repeat = scope, scope.dev, repeat
        self.level_v = float(peak_volts(level_dbm - SCOPE_LOSS_DB + TRIGGER_DB))

    def set_div(self, div):
        self.div = div
        self.scope.setup_single(div, self.level_v, 2.0 if self.repeat else 100 * BEFORE)
        self.dev.write(f"TRIGGER:A:LEVEL {self.level_v:.4f}")
        self.dev.write("ACQUIRE:STOPAFTER SEQUENCE")
        self.dev.write("DATA:SOURCE CH1")
        self.scaling = None

    def wait(self, stop):
        """Arm, then wait for a record. True when there is one."""
        self.dev.write("ACQUIRE:STATE RUN")
        t0, ready, self.forced = time.monotonic(), None, False
        while not stop.is_set():
            if self.dev.query("ACQUIRE:STATE?").strip() == "0":
                return True
            if ready is None and self.dev.query("TRIGGER:STATE?").strip().upper().startswith("REA"):
                ready = time.monotonic()
                if not self.repeat:
                    print(f"ready for the next pass ({(time.monotonic() - t0) * 1e3:.0f} ms after arming)", flush=True)
            if self.repeat and ready is not None and time.monotonic() - ready > FORCE_AFTER_S:
                self.dev.write("TRIGGER FORCE")
                ready, self.forced = time.monotonic(), True
            stop.wait(0.02)
        return False

    def record(self):
        """(s from the trigger, volts, off the screen?)"""
        if self.scaling is None:
            self.scaling = [float(self.dev.query(f"WFMPRE:{q}?")) for q in
                            ("XINCR", "XZERO", "PT_OFF", "YMULT", "YOFF", "YZERO")]
        dt, x0, offset, mult, off, zero = self.scaling
        raw = np.asarray(self.dev.query_binary_values("CURVE?", datatype="h", is_big_endian=True), dtype=float)
        return x0 + (np.arange(len(raw)) - offset) * dt, (raw - off) * mult + zero, bool(np.abs(raw).max() >= 32000)


def candidates(level_dbm, bin_us, setup, cal, saved=SAVED["drive"], at=None):
    """(file, its age in s, drive) of the newest profiles the server saved. at: time of a --repeat record; then only
    the one driven at that time, and those before it when it was new (any age: it is driven until the next)."""
    for path in sorted(RECEIVED_DIR.glob(saved), reverse=True)[:NEWEST]:
        try:
            age = (at or time.time()) - path.stat().st_mtime
            if at is not None and age < 0:
                continue
            if at is None and age > MAX_AGE_S:
                return
            rows = np.loadtxt(path, delimiter=",", comments="#", skiprows=1, ndmin=2)
            profile, _ = to_profile(list(rows[:, 0]), list(rows[:, 1]), path.name, True)
            yield path, age, profile_to_drive(profile, BinTiming(bin_us=bin_us), replace(setup, max_dbm=level_dbm), cal)
            if at is not None and age > JUST_CHANGED_S:
                return
        except (OSError, ValueError, DriveError, Refused):
            continue


def best_match(t, v, found, level_v):
    """(fit 0 to 1, file, age, drive, time axis from the pass start) of the profile that fits the record best."""
    best = None
    for path, age, drive in found:
        starts, ends = bin_edges(drive)
        volts = peak_volts(drive.power_dbm[drive.order])
        above = np.flatnonzero(peak_volts(drive.power_dbm[drive.order] - SCOPE_LOSS_DB) > level_v)
        if not len(above):
            continue
        from_start = t + starts[above[0]]  # the trigger is the first bin above the level
        _, fit = align(from_start, v, starts, ends, drive.freq_mhz[drive.order] * 1e6, volts)
        if best is None or fit > best[0] + 0.02:  # equal: the newest
            best = (fit, path, age, drive, from_start)
    return best


def whole_pass(t, v, found):
    """As best_match, for passes one after the other: the whole pass in the record that fits best."""
    dt, best = t[1] - t[0], None
    for path, age, drive in found:
        starts, ends = bin_edges(drive)
        volts = peak_volts(drive.power_dbm[drive.order])
        last = min(drive.pass_us * 1e-6, t[-1] - t[0] - ends[-1])  # later starts are the next pass
        if last < 0:
            continue
        shifts = np.arange(0.0, last + 1e-6, 1e-6)[:, None]
        i0, i1 = (np.clip(np.rint((edge + shifts) / dt).astype(int), 0, len(v)) for edge in (starts, ends))
        score = np.zeros(len(shifts))
        for k, f in enumerate(drive.freq_mhz[drive.order] * 1e6):
            total = np.concatenate([[0], np.cumsum(v * np.exp(-2j * np.pi * f * t))])
            score += volts[k] * np.abs(total[i1[:, k]] - total[i0[:, k]])
        power = np.concatenate([[0], np.cumsum(v ** 2)])
        s = int(np.argmax(score))
        norm = np.sqrt((power[i1[s, -1]] - power[i0[s, 0]]) / 2 * (volts ** 2 * (i1[s] - i0[s])).sum())
        fit = score[s] / norm if norm else 0.0
        if best is None or fit > best[0]:
            best = (fit, path, age, drive, t - t[0] - shifts[s, 0])
    return best


def level_over_time(t, v, freqs, room_hz=150e3):
    """Peak volts against time: only the (folded) band of the bins, one-sided, so no ripple from the mirror image."""
    fs = 1 / (t[1] - t[0])
    folded = np.abs(freqs - np.round(freqs / fs) * fs)
    lo, hi = max(folded.min() - room_hz, 0.0), folded.max() + room_hz
    f = np.fft.fftfreq(len(v), 1 / fs)
    edge = 50e3
    keep = np.clip((f - lo) / min(edge, max(folded.min() - lo, 1.0)), 0, 1) * np.clip((hi - f) / edge, 0, 1)
    return np.abs(np.fft.ifft(2 * keep * np.fft.fft(v - v.mean())))


def result(t, v, drive, setup):
    """Lists for the GUI: the bins and the level over time, 0 us = pass start."""
    r = measure(t, v, drive, setup)
    t0 = r["starts"][0]
    m = np.flatnonzero((t > t0 - 100e-6) & (t < r["ends"][-1] + 100e-6))
    m = m[::max(1, len(m) // 600)]
    level = level_over_time(t, v, r["asked_hz"])[m]
    return dict(start_us=((r["starts"] - t0) * 1e6).round(2).tolist(), end_us=((r["ends"] - t0) * 1e6).round(2).tolist(),
                mhz=(r["asked_hz"] / 1e6).round(5).tolist(), dbm=r["asked_dbm"].round(3).tolist(),
                got_mhz=(r["got_hz"] / 1e6).round(5).tolist(), got_dbm=r["got_dbm"].round(3).tolist(),
                unclear=[bool(x) for x in r["unclear"]], t_us=((t[m] - t0) * 1e6).round(1).tolist(),
                level_dbm=(20 * np.log10(np.maximum(level, 1e-5)) + 10).round(2).tolist())


def main():
    p = argparse.ArgumentParser(description="The driven RF measured on the scope, for the GUI.")
    p.add_argument("--address", help="VISA address (default: SCOPE_ADDRESS in lab_settings.py)")
    p.add_argument("--level", type=float, default=PEAK_DBM, help=f"the server's level, dBm (default {PEAK_DBM:g})")
    p.add_argument("--bin-us", type=float, default=BIN_US, help=f"dwell per bin, us (default {BIN_US:g})")
    p.add_argument("--repeat", action="store_true", help="the server drives each profile pass after pass")
    p.add_argument("--server", choices=list(SAVED), default="drive", help="whose profiles: drive, or infer (NMR events)")
    a = p.parse_args()
    lower_priority()
    stop = threading.Event()
    threading.Thread(target=lambda: (sys.stdin.read(), stop.set()), daemon=True).start()
    setup, cal = load_calibration()
    scale = next((s for s in (0.01, 0.02, 0.05, 0.1, 0.2) if 3.8 * s >= peak_volts(a.level)), 0.5)
    try:
        scope = Scope(a.address, rf_volts_div=scale)
    except Exception as e:
        raise SystemExit(f"scope: {type(e).__name__}: {e}")
    try:
        reader = Reader(scope, a.level, a.repeat)
        reader.set_div(DIVS[1])
        print(f"scope open: {scope.name}", flush=True)
        misses = 0
        while reader.wait(stop):
            at = time.time()
            t, v, clipped = reader.record()
            found = list(candidates(a.level, a.bin_us, setup, cal, SAVED[a.server], at if a.repeat else None))
            if a.repeat:
                need = 2 * found[0][2].pass_us * 1e-6 if found else 0.0
                div = next((d for d in DIVS if 10 * d * 1.001 >= need), DIVS[-1])
            else:
                best = best_match(t, v, found, reader.level_v)
                need = best[3].pass_us * 1e-6 + MARGIN_S if best else 0.0
                div = next((d for d in DIVS if 10 * d * (1 - BEFORE) >= need), DIVS[-1])
            if need and div != reader.div:
                print(f"time scale now {div * 1e6:g} us/div for a pass of {(found[0][2] if a.repeat else best[3]).pass_us / 1e3:.2f} ms"
                      + ("" if a.repeat else ": send it again"), flush=True)
                reader.set_div(div)
                continue
            if a.repeat:
                best = whole_pass(t, v, found)
            if best is None or best[0] < MIN_FIT:
                misses += 1
                if not a.repeat:
                    print("a record that fits no profile" + (f" (best {best[0]:.2f} of 1)" if best else "")
                          + ": triggered too early, or FM or AM not working", flush=True)
                elif reader.forced:
                    print("no RF on the scope: waiting for the next profile", flush=True)
                    stop.wait(0.3)
                elif misses >= 3:  # one or two: the profile changed during the record
                    print(f"a record that fits no profile, {misses} in a row" + (f" (best {best[0]:.2f} of 1)" if best else ""),
                          flush=True)
                continue
            misses = 0
            fit, path, _, drive, t = best
            out = result(t, v, drive, setup)
            since = at if a.repeat else path.stat().st_mtime
            out.update(run=path.stem, fit=round(fit, 3), clipped=clipped, repeat=a.repeat,
                       seconds=round(time.time() - since, 3))
            print("DATA " + json.dumps(out, separators=(",", ":")), flush=True)
    except Exception as e:
        raise SystemExit(f"scope: {type(e).__name__}: {e}")
    finally:
        try:
            scope.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
