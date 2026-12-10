#!/usr/bin/env python3
"""Time-averaged spectrum with the tinySA, for fast repeating profiles (run_power_profile.py passes of about 1 ms).

The GUI's swept mode listens at each frequency for only part of a pass, and its timing can stay in step with the
pass: then every sweep catches the same part and the averaged spectrum shows holes and spikes that change from run
to run. Here the script steps the frequency itself and at each one records a zero-span trace (several ms, several
whole passes) and keeps its mean power. Every point is then a true time average, whatever the timing.

Writes the same CSV as the GUI (time,sweep,freq_mhz,dbm,mw), so analyze_spectrum.py and plot_overlay.py read it.
Close the GUI first: only one program can use the tinySA port. Ctrl+C stops cleanly after the current frequency
(the file holds every finished sweep); --seconds stops on its own.
    python tinySA_avg_spectrum.py COM3                                   # 32.635..32.775 MHz, 0.9 kHz steps, RBW 3
    python tinySA_avg_spectrum.py COM3 --start 32.47 --stop 32.89 --step-khz 3 --rbw 10
Start it, then start run_power_profile.py: the run log picks the sweeps that lie inside the run.
"""
import argparse
import csv
import math
import re
import signal
import time
from datetime import datetime
from pathlib import Path

import serial

DATA_DIR = Path(__file__).resolve().parent.parent / "data"  # project data/
MAX_FAILURES = 5  # failed sweeps in a row before giving up (as the GUI)


def number(token):
    """The firmware prints exact powers of ten with ':' as the leading digit (':.0e-01' is 1.0)."""
    try:
        return float(token)
    except ValueError:
        return float(re.sub(r"^([+-]?):\.", r"\g<1>10.", token))


class TinySA:
    """Serial link to the tinySA, opened the way the GUI's tinySA_IO.py does (it runs for hours without trouble):
    wait after opening, read out anything left from an interrupted scan, force dBm, pause. reopen() after a failure."""

    def __init__(self, port, rbw_khz):
        self.port, self.rbw_khz, self.ser = port, rbw_khz, None
        self.open()

    def open(self, wait_s=90.0):
        try:
            self.ser = serial.Serial(self.port, 115200, timeout=0.5, write_timeout=2)  # a blocked write raises
        except serial.SerialException as e:
            raise RuntimeError(f"could not open {self.port}: {e} (is the GUI still open?)")
        time.sleep(1.0)  # it can hang when written to at once
        # a tinySA left sweeping its screen at a narrow RBW reads no commands until that sweep ends: keep trying
        end = time.monotonic() + wait_s
        while True:
            t_drain = time.monotonic() + 10
            while time.monotonic() < t_drain and self.ser.read(max(1, self.ser.in_waiting)):
                pass  # the rest of an interrupted scan would be read as the answer to the next command
            try:
                self.cmd("version", 3)
                break
            except (serial.SerialTimeoutException, TimeoutError) as e:
                if time.monotonic() > end:
                    self.ser.close()
                    raise RuntimeError(f"the tinySA took no commands for {wait_s:g} s ({e})")
                print(f"tinySA busy ({type(e).__name__}), waiting for it...")
                self.ser.reset_output_buffer()
                time.sleep(3.0)
        self.cmd("trace dBm", 3)  # scan values follow the display unit
        self.cmd("pause")
        self.cmd(f"rbw {self.rbw_khz}")

    def cmd(self, text, timeout=15.0):
        """Send a command, return its answer lines (without the echo and the ch> prompt)."""
        self.ser.reset_input_buffer()
        self.ser.write(text.encode() + b"\r")
        buf, end = b"", time.monotonic() + timeout
        while not buf.rstrip().endswith(b"ch>"):
            if time.monotonic() > end:
                raise TimeoutError(f"tinySA did not answer {text!r} within {timeout:g} s")
            buf += self.ser.read(max(1, self.ser.in_waiting))
        lines = buf.decode(errors="replace").splitlines()[1:]
        return [x.strip() for x in lines if x.strip() and not x.startswith("ch>")]

    def mean_mw(self, hz, points):
        """Mean power (mW) of one zero-span trace at hz."""
        mw = [10 ** (number(x.split()[0]) / 10) for x in self.cmd(f"scan {hz} {hz} {points} 2")]
        if not mw:
            raise RuntimeError(f"no levels came back at {hz / 1e6:.4f} MHz")
        return sum(mw) / len(mw)

    def close(self):
        try:
            self.cmd("rbw auto", 3)  # leave it at a normal RBW: at 3 kHz its own screen sweep takes minutes and it
            self.cmd("resume", 2)    # reads no commands meanwhile (the next run then gets a write timeout)
        except Exception:
            pass  # a tinySA that does not answer must not keep the port open
        finally:
            self.ser.close()

    def reopen(self):
        try:
            self.ser.close()
        except Exception:
            pass
        time.sleep(3.0)
        self.open()


def probe(sa, a):
    """Time one zero-span scan at a few point counts, to choose --points and see how long a sweep takes."""
    hz = round((a.start + a.stop) / 2 * 1e6)
    print(f"timing zero-span scans at {hz / 1e6:.4f} MHz, RBW {a.rbw} kHz:")
    for pts in (2, 10, 50):
        t0 = time.perf_counter()
        sa.mean_mw(hz, pts)
        print(f"  {pts:4d} points: {(time.perf_counter() - t0) * 1e3:8.0f} ms")


def main():
    p = argparse.ArgumentParser(description="tinySA: time-averaged power at each frequency (stepped zero span).")
    p.add_argument("port", nargs="?", default="COM3")
    p.add_argument("--start", type=float, default=32.635, help="MHz (default 32.635, below the target shape)")
    p.add_argument("--stop", type=float, default=32.775, help="MHz (default 32.775)")
    p.add_argument("--step-khz", type=float, default=0.9, help="frequency step (default 0.9 kHz: 3 per 2.7 kHz bin)")
    p.add_argument("--rbw", type=int, default=3, help="kHz (default 3, narrower than the 2.7 kHz bins' spread)")
    p.add_argument("--points", type=int, default=100, help="zero-span points per frequency, averaged (default 100)")
    p.add_argument("--sweeps", type=int, default=0, help="stop after this many sweeps (default: until Ctrl+C)")
    p.add_argument("--seconds", type=float, default=0, help="stop after this long (default: until Ctrl+C)")
    p.add_argument("--probe", action="store_true", help="only time a few scans (RF can be off), then stop")
    a = p.parse_args()

    n = int(math.floor((a.stop - a.start) * 1e3 / a.step_khz + 1e-9)) + 1
    freqs = [a.start + i * a.step_khz / 1e3 for i in range(n)]
    DATA_DIR.mkdir(exist_ok=True)
    out = DATA_DIR / f"spectrum_avg_{datetime.now():%Y%m%d_%H%M%S}.csv"
    try:
        sa = TinySA(a.port, a.rbw)
    except Exception as e:
        raise SystemExit(f"{e}\nIf it keeps failing: unplug the tinySA's USB, switch it off and on, plug it back in.")
    if a.probe:
        try:
            probe(sa, a)
        finally:
            sa.close()
        return
    print(f"{n} frequencies {a.start:.4f}..{freqs[-1]:.4f} MHz every {a.step_khz:g} kHz, RBW {a.rbw} kHz, "
          f"{a.points} zero-span points each -> {out}")
    sweep, failures = 0, 0
    stop = []  # Ctrl+C only asks to stop: the scan under way is read to the end, so the tinySA is never left
    signal.signal(signal.SIGINT, lambda *_: (stop.append(1), print("\nstopping after this frequency...")))
    t_start = time.monotonic()
    try:
        with open(out, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["time", "sweep", "freq_mhz", "dbm", "mw"])
            while (not a.sweeps or sweep < a.sweeps) and not stop:
                if a.seconds and time.monotonic() - t_start > a.seconds:
                    break
                t0 = time.perf_counter()
                rows = []
                try:
                    for fm in freqs:
                        if stop:
                            break
                        rows.append((fm, sa.mean_mw(round(fm * 1e6), a.points)))
                except Exception as e:  # like the GUI: reopen and redo the sweep, give up after 5 in a row
                    failures += 1
                    if failures >= MAX_FAILURES:
                        print(f"{type(e).__name__}: {e}. Gave up after {MAX_FAILURES} tries in a row.")
                        break
                    print(f"{type(e).__name__}: {e} (reopening, try {failures + 1} of {MAX_FAILURES}; "
                          "this sweep is measured again)")
                    try:
                        sa.reopen()
                    except Exception as e2:
                        print(f"reopen failed: {e2}")
                    continue
                if stop:  # an unfinished sweep is not saved
                    break
                failures = 0
                sweep += 1
                stamp = datetime.now().isoformat(timespec="milliseconds")  # like the GUI: one stamp, the sweep's end
                for fm, m in rows:
                    w.writerow([stamp, sweep, f"{fm:.6f}", f"{10 * math.log10(m):.3f}", f"{m:.6g}"])
                f.flush()
                peak = max(rows, key=lambda r: r[1])
                print(f"sweep {sweep}: {time.perf_counter() - t0:.1f} s, peak {10 * math.log10(peak[1]):.1f} dBm "
                      f"at {peak[0]:.4f} MHz")
    finally:
        sa.close()
    print(f"saved {out} ({sweep} sweeps)")


if __name__ == "__main__":
    main()
