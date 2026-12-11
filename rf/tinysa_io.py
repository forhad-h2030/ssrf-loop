"""tinySA serial I/O: read power per frequency bin (dBm and mW). From the tinySA tools (tinySA_IO.py), library only.
    with TinySA() as sa:
        bins = sa.read(center_hz=32.68e6, span_hz=400e3, n=500, rbw_hz=10e3)   # -> list of (bin, freq_hz, dbm, mw)
"""
import re
import time

import numpy as np
import serial
import serial.tools.list_ports

VID = 0x0483        # STMicroelectronics, the tinySA's USB vendor ID

MAX_SCAN = 250     # the tinySA rejects large scans, so longer grids are stitched
SETTLE_S = 1.0     # wait after opening the port before the first command (it can hang when written to at once)


def find_ports():
    """Serial ports that look like a tinySA, best match first (macOS, Windows and Linux)."""
    ranked = []
    for p in serial.tools.list_ports.comports():
        text = f"{p.description} {p.manufacturer} {p.product}".lower()
        if p.vid == VID:
            rank = 0
        elif "tinysa" in text or "stm" in text:
            rank = 1
        elif "usbmodem" in p.device or "ttyACM" in p.device:
            rank = 2
        else:
            continue
        ranked.append((rank, p.device))
    return [dev for _, dev in sorted(ranked)]


def _number(token):
    """The firmware prints exact powers of ten with ':' as the leading digit (':.0e-01' is 1.0)."""
    try:
        return float(token)
    except ValueError:
        return float(re.sub(r"^([+-]?):\.", r"\g<1>10.", token))


class TinySA:
    def __init__(self, port=None, tries=5):
        self._rbw_hz = None  # last RBW sent, so repeated sweeps do not resend it
        candidates = [port] if port else find_ports()
        if not candidates:
            seen = ", ".join(f"{p.device} ({p.description})" for p in serial.tools.list_ports.comports()) or "none"
            raise RuntimeError(f"No tinySA found (serial ports seen: {seen}). "
                               "Is it plugged in with a data cable? Try --port COMx.")
        err = None
        for _ in range(tries):  # the first open often fails right after enumeration
            for dev in candidates:
                self.ser = None
                try:
                    self.ser = serial.Serial(dev, 115200, timeout=0.5, write_timeout=2)  # a blocked write raises, not hangs
                    time.sleep(SETTLE_S)
                    self._drain()  # the rest of an interrupted scan would be read as the answer to the next command
                    self.cmd("version", 3)
                    self.cmd("trace dBm", 3)  # scan units follow the display unit, so force dBm
                    self.cmd("pause")
                    return
                except Exception as e:
                    err = e
                    if self.ser:
                        self.ser.close()  # Windows ports are exclusive, so release before retrying
            time.sleep(1)
        raise RuntimeError(f"Could not open the tinySA on {', '.join(candidates)}: {err}")

    def _drain(self, limit_s=10.0):
        """Discard what the tinySA is still sending, until the line has been silent for the port timeout."""
        end = time.monotonic() + limit_s
        while time.monotonic() < end and self.ser.read(max(1, self.ser.in_waiting)):
            pass

    def cmd(self, text, timeout=15.0):
        """Send a command, return its response lines."""
        self.ser.reset_input_buffer()
        self.ser.write(text.encode() + b"\r")
        buf, end = b"", time.monotonic() + timeout
        while not buf.rstrip().endswith(b"ch>"):
            if time.monotonic() > end:
                raise TimeoutError(f"tinySA did not answer {text!r}")
            buf += self.ser.read(max(1, self.ser.in_waiting))  # read(4096) would wait out the whole port timeout
        lines = buf.decode(errors="replace").splitlines()[1:]
        return [l.strip() for l in lines if l.strip() and not l.startswith("ch>")]

    def read(self, center_hz, span_hz, n=500, rbw_hz=10e3):
        """One sweep on an n-point grid centered on center_hz. Returns [(bin, freq_hz, dbm, mw)]."""
        if rbw_hz != self._rbw_hz:
            self.cmd(f"rbw {rbw_hz / 1e3:g}")
            self._rbw_hz = rbw_hz
        grid = np.linspace(center_hz - span_hz / 2, center_hz + span_hz / 2, n)
        pts = []
        for idx in np.array_split(np.arange(n), -(-n // MAX_SCAN)):
            lo, hi = int(round(grid[idx[0]])), int(round(grid[idx[-1]]))
            rows = []
            for line in self.cmd(f"scan {lo} {hi} {len(idx)} 3"):
                parts = line.split()
                try:
                    rows.append((float(parts[0]), _number(parts[1])))
                except (ValueError, IndexError):
                    pass
            if len(rows) != len(idx):
                raise RuntimeError(f"tinySA returned {len(rows)} of {len(idx)} points for {lo}-{hi} Hz")
            pts += rows
        return [(i, f, d, 10 ** (d / 10)) for i, (f, d) in enumerate(pts)]

    def close(self):
        try:
            self.cmd("resume", 2)
        except Exception:
            pass  # a tinySA that does not answer must not keep the port open
        finally:
            self.ser.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
