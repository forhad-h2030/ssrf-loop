#!/usr/bin/env python3
"""Read the Tektronix scope over LAN: CH1 = RF OUT (50 ohm input), CH2 = a control line (1 Mohm input).
Address: SCOPE_ADDRESS in lab_settings.py, or --address. Sets the scope's scales, CH2 DC coupling and auto trigger.
    python tools/scope_read.py [--address TCPIP::<scope>::INSTR] [--count 5]
"""
import argparse
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rf_calibration import CENTER_MHZ, lab  # noqa: E402

POINTS = 10000


class Scope:
    def __init__(self, address=None, rf_volts_div=0.05, line_volts_div=1.0):
        import pyvisa
        address = address or getattr(lab, "SCOPE_ADDRESS", None)
        if not address:
            raise SystemExit("no scope address: give --address, or SCOPE_ADDRESS in lab_settings.py")
        self.dev = pyvisa.ResourceManager().open_resource(address)
        self.dev.timeout = 20000
        for cmd in ("HEADER OFF", "SELECT:CH1 ON", "SELECT:CH2 ON", f"CH1:SCALE {rf_volts_div}", "CH1:BANDWIDTH FULL", "CH2:COUPLING DC",
                    f"CH2:SCALE {line_volts_div}", "ACQUIRE:MODE SAMPLE", f"HORIZONTAL:RECORDLENGTH {POINTS}",
                    "HORIZONTAL:SCALE 1.0E-6", "TRIGGER:A:MODE AUTO", "DATA:ENCDG RIBINARY", "DATA:WIDTH 2",
                    "DATA:START 1", f"DATA:STOP {POINTS}"):
            self.dev.write(cmd)
        time.sleep(0.5)
        self.name = self.dev.query("*IDN?").strip()

    def acquire(self, wait_s=10.0):
        """One new record; forced if no trigger comes within 0.5 s."""
        self.dev.write("ACQUIRE:STOPAFTER SEQUENCE")
        self.dev.write("ACQUIRE:STATE RUN")
        start = force_at = time.monotonic()
        while self.dev.query("ACQUIRE:STATE?").strip() != "0":
            now = time.monotonic()
            if now - start > wait_s:
                state = ", ".join(f"{q} {self.dev.query(q).strip()}" for q in
                                  ("ACQUIRE:STATE?", "TRIGGER:STATE?", "TRIGGER:A:MODE?", "HORIZONTAL:SCALE?", "*ESR?", "ALLEV?"))
                raise RuntimeError(f"the scope did not finish an acquisition: {state}")
            if now - force_at > 0.5:
                self.dev.write("TRIGGER FORCE")
                force_at = now
            time.sleep(0.05)

    def channel(self, n):
        """(sample spacing s, volts) of CHn."""
        self.dev.write(f"DATA:SOURCE CH{n}")
        dt, mult, off, zero = (float(self.dev.query(f"WFMPRE:{q}?")) for q in ("XINCR", "YMULT", "YOFF", "YZERO"))
        raw = np.asarray(self.dev.query_binary_values("CURVE?", datatype="h", is_big_endian=True), dtype=float)
        if np.abs(raw).max() >= 32000:
            print(f"  CH{n} goes off the screen: its reading is too low")
        return dt, (raw - off) * mult + zero

    def setup_single(self, s_per_div, level_v, before_percent):
        """One record around a rising edge of CH1; before_percent of it before the trigger."""
        for cmd in ("HORIZONTAL:DELAY:STATE OFF", "TRIGGER:B:STATE OFF",
                    "TRIGGER:A:HOLDOFF:VALUE 250E-9", f"HORIZONTAL:SCALE {s_per_div:.1E}",
                    f"HORIZONTAL:TRIGGER:POSITION {before_percent:.1f}", "TRIGGER:A:TYPE EDGE",
                    "TRIGGER:A:EDGE:SOURCE CH1", "TRIGGER:A:EDGE:COUPLING DC", "TRIGGER:A:EDGE:SLOPE RISE",
                    "TRIGGER:A:MODE NORMAL"):
            self.dev.write(cmd)
        self.level_v = level_v
        time.sleep(0.5)

    def trigger_settings(self):
        out = []
        for q in ("TRIGGER:STATE?", "TRIGGER:A?", "TRIGGER:B?", "HORIZONTAL?", "SELECT?", "CH1?", "*ESR?", "ALLEV?"):
            try:
                out.append(f"  {q} {self.dev.query(q).strip()}")
            except Exception as e:
                out.append(f"  {q} no answer ({type(e).__name__})")
        return "\n".join(out)

    def check_and_arm(self):
        """With RF (dark) on CH1: does the trigger work at all, at 0 V? Then arm at the real level."""
        self.dev.write("TRIGGER:A:LEVEL 0")
        self.dev.write("ACQUIRE:STOPAFTER SEQUENCE")
        self.dev.write("ACQUIRE:STATE RUN")
        end = time.monotonic() + 3
        while self.dev.query("ACQUIRE:STATE?").strip() != "0":
            if time.monotonic() > end:
                print("note: the scope does not trigger on the dark RF (too weak, or no RF on CH1); trying the pass anyway")
                self.dev.write("ACQUIRE:STATE STOP")
                break
            time.sleep(0.05)
        else:
            _, volts = self.channel(1)
            print(f"scope trigger works; dark RF on CH1: {np.ptp(volts) * 1e3:.0f} mVpp (noise included)")
        self.dev.write(f"TRIGGER:A:LEVEL {self.level_v:.4f}")
        time.sleep(0.2)
        self.arm()

    def arm(self, wait_s=5.0):
        """Start a single acquisition and wait until it is ready for the trigger."""
        self.dev.write("ACQUIRE:STOPAFTER SEQUENCE")
        self.dev.write("ACQUIRE:STATE RUN")
        start = time.monotonic()
        while True:
            state = self.dev.query("TRIGGER:STATE?").strip().upper()
            if state.startswith("REA"):
                return
            # SAVE and TRIGGER of the acquisition before can still show for a moment
            if state.startswith(("TRIG", "SAV")) and time.monotonic() - start > 1.5:
                raise RuntimeError("the scope triggered before the pass started: the dark level is above the trigger "
                                   "level. Its settings:\n" + self.trigger_settings())
            if time.monotonic() - start > wait_s:
                raise RuntimeError(f"the scope did not get ready (TRIGGER:STATE? {state}). Its settings:\n"
                                   + self.trigger_settings())
            time.sleep(0.02)

    def single_record(self, wait_s=5.0):
        """(s from the trigger, volts) of CH1 after the armed acquisition."""
        end = time.monotonic() + wait_s
        while self.dev.query("ACQUIRE:STATE?").strip() != "0":
            if time.monotonic() > end:
                raise RuntimeError(f"the pass did not reach the trigger level ({self.level_v * 1e3:.0f} mV) on CH1. Scope settings:\n"
                                   + self.trigger_settings())
            time.sleep(0.05)
        dt, volts = self.channel(1)
        zero, offset = (float(self.dev.query(f"WFMPRE:{q}?")) for q in ("XZERO", "PT_OFF"))
        return zero + (np.arange(len(volts)) - offset) * dt, volts

    def read(self):
        """{rf_vpp, rf_raw, rf_mhz, rf_dbm, line_v, line_vpp}: the sine near the band centre on CH1, the mean of CH2."""
        self.acquire()
        dt, rf = self.channel(1)
        _, line = self.channel(2)
        peak, freq = sine_fit(rf, dt)
        vpp = 2 * peak
        return dict(rf_vpp=vpp, rf_raw=np.ptp(rf), rf_mhz=freq / 1e6, rf_dbm=10 * np.log10(max(vpp, 1e-9) ** 2 / 8 / 50 * 1e3), line_v=line.mean(),
                    line_vpp=np.ptp(line))

    def close(self):
        self.dev.write("TRIGGER:A:MODE AUTO")
        self.dev.write("ACQUIRE:STOPAFTER RUNSTOP")
        self.dev.write("ACQUIRE:STATE RUN")
        self.dev.close()


def speed_test(scope, n=10):
    """How long one record takes: new acquisition, and transfer at 2 and 1 bytes per point."""
    dev = scope.dev
    print(f"ms per step, median (slowest) of {n}:")

    def timed(what, f):
        times = []
        for _ in range(n):
            t = time.perf_counter()
            f()
            times.append((time.perf_counter() - t) * 1e3)
        print(f"  {what:34} {np.median(times):7.1f} ({max(times):.1f})")

    def acquire():
        dev.write("ACQUIRE:STATE RUN")
        time.sleep(0.005)
        dev.write("TRIGGER FORCE")
        end = time.monotonic() + 3
        while dev.query("ACQUIRE:STATE?").strip() != "0":
            if time.monotonic() > end:
                raise RuntimeError("the scope did not finish an acquisition")
            dev.write("TRIGGER FORCE")

    timed("one short question", lambda: dev.query("ACQUIRE:STATE?"))
    dev.write("HORIZONTAL:SCALE 2.0E-4")
    dev.write("ACQUIRE:STOPAFTER SEQUENCE")
    time.sleep(0.5)
    timed("new 2 ms record (forced trigger)", acquire)
    dev.write("DATA:SOURCE CH1")
    for width, kind in ((2, "h"), (1, "b")):
        dev.write(f"DATA:WIDTH {width}")
        timed(f"{POINTS} points, {width} byte(s) each",
              lambda: dev.query_binary_values("CURVE?", datatype=kind, is_big_endian=True))
    dev.write("DATA:WIDTH 2")


def sine_fit(volts, dt, freq_hz=CENTER_MHZ * 1e6, search_hz=300e3):
    """(peak volts, Hz) of the strongest sine within search_hz of freq_hz (fit, so noise adds almost nothing)."""
    if dt > 0.4 / freq_hz:
        raise RuntimeError(f"the scope samples too slowly ({1e-6 / dt:.0f} MS/s) for {freq_hz / 1e6:.2f} MHz")
    t = dt * np.arange(len(volts))

    def peak(f):
        w = 2 * np.pi * f * t
        fit = np.linalg.lstsq(np.column_stack([np.sin(w), np.cos(w), np.ones_like(w)]), volts, rcond=None)[0]
        return float(np.hypot(fit[0], fit[1]))

    best, step = freq_hz, search_hz / 10
    for _ in range(3):  # 30, 3, 0.3 kHz steps
        best = max((best + k * step for k in range(-10, 11)), key=peak)
        step /= 10
    return peak(best), best


HEAD = f"{'CH1 RF mVpp':>12} {'raw mVpp':>9} {'MHz':>9} {'dBm':>7} {'CH2 mean V':>11} {'CH2 ripple mVpp':>16}"


def row(r):
    return f"{r['rf_vpp'] * 1e3:12.1f} {r['rf_raw'] * 1e3:9.0f} {r['rf_mhz']:9.4f} {r['rf_dbm']:7.1f} {r['line_v']:+11.3f} {r['line_vpp'] * 1e3:16.0f}"


def main():
    p = argparse.ArgumentParser(description="RF level on CH1 and the steady voltage on CH2.")
    p.add_argument("--address", help="VISA address (default: SCOPE_ADDRESS in lab_settings.py)")
    p.add_argument("--count", type=int, default=1, help="how many readings (default 1)")
    p.add_argument("--speed", action="store_true", help="time the scope instead: acquisition and transfer")
    a = p.parse_args()
    scope = Scope(a.address)
    try:
        print(scope.name)
        if a.speed:
            speed_test(scope)
            return
        print(HEAD)
        for _ in range(a.count):
            print(row(scope.read()))
    except RuntimeError as e:
        raise SystemExit(str(e))
    finally:
        scope.close()


if __name__ == "__main__":
    main()
