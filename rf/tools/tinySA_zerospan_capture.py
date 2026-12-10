#!/usr/bin/env python3
"""Power against time at one frequency (tinySA zero span), to see how fast the RF really switches while
a profile runs. Measures how long the level stays high and low, and saves the trace to data/.
Close gui_live_spectrum.py first: only one program can use the tinySA port.
    python tinySA_zerospan_capture.py COM3                 # 32.78 MHz, RBW 100 kHz, 3 ms
    python tinySA_zerospan_capture.py COM3 --sweeptime 0.01
Same serial commands as tinySA_zerospan_test.py: 'scan f f points 2' with start = stop is zero span.
"""
import argparse
import csv
import time
from datetime import datetime
from pathlib import Path

import serial

DATA_DIR = Path(__file__).resolve().parent.parent / "data"  # project data/


def command(ser, cmd):
    """Send one command, return the answer lines (without the echo and the ch> prompt)."""
    ser.reset_input_buffer()
    ser.write(cmd.encode() + b"\r")
    data = b""
    t_end = time.monotonic() + 10
    while not data.rstrip().endswith(b"ch>"):
        if time.monotonic() > t_end:
            raise SystemExit(f"no answer to '{cmd}'")
        data += ser.read(max(1, ser.in_waiting))
    return data.decode(errors="replace").splitlines()[1:-1]


def runs(levels, threshold):
    """Lengths (in points) of the stretches above and below threshold, leaving out the first and last (cut off)."""
    high, low, start = [], [], 0
    for i in range(1, len(levels) + 1):
        if i == len(levels) or (levels[i] > threshold) != (levels[start] > threshold):
            if start > 0 and i < len(levels):
                (high if levels[start] > threshold else low).append(i - start)
            start = i
    return high, low


def main():
    p = argparse.ArgumentParser(description="tinySA zero span: power against time at one frequency.")
    p.add_argument("port", nargs="?", default="COM3")
    p.add_argument("--freq", type=float, default=32.78, help="MHz (default 32.78)")
    p.add_argument("--rbw", type=int, default=100, help="kHz (default 100)")
    p.add_argument("--sweeptime", type=float, default=0.003, help="s for the whole trace (default 0.003)")
    p.add_argument("--points", type=int, default=290)
    p.add_argument("--hold-us", type=float,
                   help="speed_test.py's --hold-us, if it is running: the tinySA may not keep --sweeptime, so the known "
                        "hold is used to find the real time per point")
    a = p.parse_args()

    try:
        ser = serial.Serial(a.port, 115200, timeout=0.5, write_timeout=2)
    except serial.SerialException as e:
        raise SystemExit(f"could not open {a.port}: {e} (is the GUI still open?)")
    time.sleep(1.0)
    while ser.read(4096):
        pass
    f_hz = round(a.freq * 1e6)
    try:
        command(ser, "pause")
        command(ser, f"rbw {a.rbw}")
        command(ser, f"sweeptime {a.sweeptime}")
        t0 = time.perf_counter()
        lines = command(ser, f"scan {f_hz} {f_hz} {a.points} 2")
        took = time.perf_counter() - t0
    finally:
        command(ser, "resume")
        ser.close()
    levels = [float(line.split()[0]) for line in lines if line.strip()]
    if not levels:
        raise SystemExit("no levels came back")

    us_per_point = a.sweeptime / len(levels) * 1e6
    lo, hi = min(levels), max(levels)
    threshold = (lo + hi) / 2
    DATA_DIR.mkdir(exist_ok=True)
    out = DATA_DIR / f"zerospan_{datetime.now():%Y%m%d_%H%M%S}.csv"
    with open(out, "w", newline="") as f:  # saved first, whatever the trace looks like
        w = csv.writer(f)
        w.writerow(["t_us", "level_dbm"])
        w.writerows([f"{i * us_per_point:.2f}", v] for i, v in enumerate(levels))
    print("saved", out)
    if hi < -60:
        print(f"levels only {lo:.1f} to {hi:.1f} dBm: noise only. Is RF on and the carrier reaching {a.freq} MHz?")
        return
    if hi - lo < 20:
        print(f"levels {lo:.1f} to {hi:.1f} dBm: a signal that steps between levels (no on/off switching to time)")
    if a.hold_us:
        high, low = runs(levels, threshold)
        if high and low:
            us_per_point = a.hold_us / ((sum(high) + sum(low)) / (len(high) + len(low)))
            print(f"timed by the {a.hold_us:g} us hold: {us_per_point:.1f} us per point, so the trace really took "
                  f"{us_per_point * len(levels) / 1e3:.2f} ms (asked {a.sweeptime * 1e3:g} ms)")
        else:
            print("no complete high and low stretch, so the hold cannot time the trace: --sweeptime is used")
    print(f"{len(levels)} points over {us_per_point * len(levels) / 1e3:.2f} ms ({us_per_point:.1f} us each), RBW {a.rbw} kHz, "
          f"scan took {took * 1e3:.0f} ms. Levels {lo:.1f} to {hi:.1f} dBm, threshold {threshold:.1f}")
    for i in range(0, len(levels), 2):  # a picture in text: one row per 2 points
        bar = int(max(0, levels[i] - lo) / max(hi - lo, 1e-9) * 50)
        print(f"{i * us_per_point:8.1f} us {levels[i]:7.1f} dBm |{'#' * bar}")
    high, low = runs(levels, threshold)
    if high and low:
        mean = lambda r: sum(r) / len(r) * us_per_point
        print(f"high stretches: {len(high)}, mean {mean(high):.1f} us. low stretches: {len(low)}, mean {mean(low):.1f} us")
        print("compare with speed_test.py's --hold-us. Steps of one point or less are below what the tinySA can show.")
    else:
        print("no complete high and low stretch: the level does not switch in this window (or the hold is longer)")



if __name__ == "__main__":
    main()
