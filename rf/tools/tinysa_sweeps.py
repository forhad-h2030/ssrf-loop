#!/usr/bin/env python3
"""tinySA sweeps to the GUI's tinySA panel (UDP), in its own low-priority process so it never delays the server.
    python tools/tinysa_sweeps.py --center 32.68 --span 400 --points 500 --rbw 10 [--fake] [--csv data/x.csv]
Input line {"csv": path or null} starts or stops saving; closing the input stops it.
"""
import argparse
import csv
import json
import os
import socket
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from rf_calibration import CENTER_MHZ, SPAN_KHZ  # noqa: E402

SWEEP_PORT = 11115
MAX_FAILURES = 5  # in a row
RETRY_S = 3.0


def lower_priority():
    """Below normal priority."""
    try:
        if os.name == "nt":
            import ctypes
            ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x4000)  # BELOW_NORMAL
        else:
            os.nice(10)
    except Exception as e:
        print(f"priority not lowered: {e}", flush=True)


class Saver:
    """CSV rows time,sweep,freq_mhz,dbm,mw."""

    def __init__(self):
        self.file = self.writer = None
        self.lock = threading.Lock()

    def open(self, path):
        with self.lock:
            self._close()
            if path:
                Path(path).parent.mkdir(parents=True, exist_ok=True)
                self.file = open(path, "w", newline="")
                self.writer = csv.writer(self.file)
                self.writer.writerow(["time", "sweep", "freq_mhz", "dbm", "mw"])
                print(f"saving to {path}", flush=True)

    def write(self, number, rows):
        with self.lock:
            if self.writer:
                now = datetime.now().isoformat(timespec="milliseconds")
                self.writer.writerows([now, number, f"{r[1] / 1e6:.6f}", f"{r[2]:.3f}", f"{r[3]:.6g}"] for r in rows)
                self.file.flush()

    def _close(self):
        if self.file:
            self.file.close()
            print(f"saved {self.file.name}", flush=True)
        self.file = self.writer = None

    def close(self):
        with self.lock:
            self._close()


class FakeTinySA:
    """Made-up sweeps for --fake."""

    def __enter__(self):
        self.rng = np.random.default_rng()
        return self

    def __exit__(self, *exc):
        pass

    def read(self, center_hz, span_hz, n, rbw_hz):
        time.sleep(0.8)
        f = np.linspace(center_hz - span_hz / 2, center_hz + span_hz / 2, n)
        line = 10 * np.log10(4e-3 * np.exp(-0.5 * ((f - center_hz - 7e3) / (rbw_hz / 2.355)) ** 2) + 3e-12)
        dbm = line + self.rng.normal(0, 0.5, n)
        return [(i, fi, d, 10 ** (d / 10)) for i, (fi, d) in enumerate(zip(f, dbm))]


def main():
    p = argparse.ArgumentParser(description="tinySA sweeps to the GUI.")
    p.add_argument("--center", type=float, default=CENTER_MHZ, help=f"MHz (default {CENTER_MHZ:g})")
    p.add_argument("--span", type=float, default=SPAN_KHZ, help=f"kHz (default {SPAN_KHZ:g})")
    p.add_argument("--points", type=int, default=500)
    p.add_argument("--rbw", type=float, default=10.0, help="kHz (default 10)")
    p.add_argument("--port", help="the tinySA's serial port, e.g. COM3 (default: found by itself)")
    p.add_argument("--udp-port", type=int, default=SWEEP_PORT)
    p.add_argument("--fake", action="store_true", help="no tinySA: a made-up line")
    p.add_argument("--csv", help="also save every sweep to this file")
    a = p.parse_args()
    lower_priority()
    stop = threading.Event()
    saver = Saver()
    saver.open(a.csv)

    def watch_stdin():
        for line in sys.stdin:
            if not line.strip():
                continue
            try:
                saver.open(json.loads(line).get("csv"))
            except (ValueError, AttributeError, OSError) as e:
                print(f"saving not changed: {e}", flush=True)
        stop.set()
    threading.Thread(target=watch_stdin, daemon=True).start()

    out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    out.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 16)  # macOS default is 9 KB
    failures = count = 0
    while not stop.is_set():
        try:
            if a.fake:
                device = FakeTinySA()
            else:
                from tinysa_io import TinySA
                device = TinySA(a.port)
            with device as sa:
                print("tinySA open: sweeping", flush=True)
                while not stop.is_set():
                    t = time.perf_counter()
                    rows = sa.read(a.center * 1e6, a.span * 1e3, a.points, a.rbw * 1e3)
                    failures = 0
                    count += 1
                    saver.write(count, rows)
                    out.sendto(json.dumps({"seconds": time.perf_counter() - t,
                                           "f0_mhz": rows[0][1] / 1e6, "f1_mhz": rows[-1][1] / 1e6,
                                           "dbm": [round(r[2], 2) for r in rows]},
                                          separators=(",", ":")).encode(), ("127.0.0.1", a.udp_port))
        except Exception as e:
            failures += 1
            print(f"tinySA: {type(e).__name__}: {e}" + (" (giving up)" if failures >= MAX_FAILURES else
                                                        f" (reopening, try {failures + 1} of {MAX_FAILURES})"),
                  flush=True)
            if failures >= MAX_FAILURES:
                saver.close()
                sys.exit(1)
            stop.wait(RETRY_S)
    saver.close()
    print("tinySA closed", flush=True)


if __name__ == "__main__":
    main()
