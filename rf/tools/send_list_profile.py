#!/usr/bin/env python3
"""Test client for tcp_list_profile.py (start the server first).
    python tools/send_list_profile.py                          # profile_sine.csv
    python tools/send_list_profile.py --no-prefix              # FREQ / POW without SOUR:LIST:
    python tools/send_list_profile.py --repeat 50 --every 200  # 50 sends, 200 ms apart
    python tools/send_list_profile.py --random --repeat 10     # a new random profile each time
"""
import argparse
import socket
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from rf_profile import dbm_to_mw, read_profile  # noqa: E402

HOST = "127.0.0.1"
PORT = 11112      
PROFILE = "profile_sine.csv"


def random_profile(rng, bins=20, spacing_mhz=0.0017):
    """(MHz, dBm, strongest 0): two close groups; first bin within 6 dB of the top, steps of at most 4 dB."""
    n = int(rng.integers(5, bins - 4))
    f = rng.uniform(32.53, 32.68) + spacing_mhz * np.arange(bins)
    f[n:] += rng.uniform(0.015, 0.08)
    dbm = [rng.uniform(-6, 0)]
    for _ in range(bins - 1):
        dbm.append(float(np.clip(dbm[-1] + rng.uniform(-4, 4), -9, 0)))
    return f, np.array(dbm) - max(dbm)


def message(freq_mhz, power_mw, prefix=True, dwell_s=None, finished=True):
    """Message lines, EOT last."""
    p = "SOUR:LIST:" if prefix else ""
    lines = [f"{p}FREQ " + ",".join(f"{f:.6f}" for f in freq_mhz),
             f"{p}POW " + ",".join(f"{w:.6g}" for w in power_mw)]
    if dwell_s is not None:
        lines.append(f"{p}DWEL {dwell_s:g}")
    if finished:
        lines.append("FINISHED?")
    return lines + ["EOT"]


def main():
    ap = argparse.ArgumentParser(description="Send an example power profile to tcp_list_profile.py.")
    ap.add_argument("profile", nargs="?", default=PROFILE, help=f"CSV in profiles/ (default {PROFILE})")
    ap.add_argument("--no-prefix", action="store_true", help="send FREQ / POW instead of SOUR:LIST:FREQ / POW")
    ap.add_argument("--dwell", type=float, help="also send a DWEL line (s); the server ignores it unless --use-dwell")
    ap.add_argument("--host", default=HOST)
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--repeat", type=int, default=1, help="send the profile this many times (default 1)")
    ap.add_argument("--every", type=float, default=200.0, help="with --repeat: ms from one send to the next (default 200)")
    ap.add_argument("--random", action="store_true", help="instead of a file: 20 bins in two random groups, new each time")
    ap.add_argument("--dbm", action="store_true", help="send the powers in dBm (server started with --dbm)")
    a = ap.parse_args()
    rng = np.random.default_rng()

    def build():
        if a.random:
            name, (freq, dbm) = "random", random_profile(rng)
        else:
            prof = read_profile(a.profile)
            name, freq, dbm = Path(prof.path).name, prof.freq_mhz, prof.power_dbm
        power, unit = (dbm, "dBm") if a.dbm else (dbm_to_mw(dbm), "mW")
        head = (f"{name}: {len(power)} bins, {freq.min():.4f}-{freq.max():.4f} MHz, "
                f"{power.min():.4g} to {power.max():.4g} {unit}")
        return head, message(freq, power, prefix=not a.no_prefix, dwell_s=a.dwell)

    head, lines = build()
    print(head + "\nsending:")
    for line in lines:
        print("  " + (line if len(line) <= 90 else line[:87] + "..."))
    times, t_next = [], time.perf_counter()
    for i in range(a.repeat):
        if a.random and i:
            lines = build()[1]
        data = ("\n".join(lines) + "\n").encode()
        t0 = time.perf_counter()
        answer = send_once(a.host, a.port, data)
        ms = (time.perf_counter() - t0) * 1e3
        times.append(ms)
        print(f"{i + 1:4d}: answer {answer} after {ms:.1f} ms" if a.repeat > 1 else f"answer: {answer} ({ms:.1f} ms)")
        t_next += a.every / 1e3
        if i + 1 < a.repeat:
            time.sleep(max(0.0, t_next - time.perf_counter()))
    if a.repeat > 1:
        t = sorted(times)
        print(f"{a.repeat} sends: answer after {sum(t) / len(t):.1f} ms on average (min {t[0]:.1f}, max {t[-1]:.1f})")


def send_once(host, port, data):
    """Send one message; the answer up to EOT."""
    with socket.create_connection((host, port), timeout=70) as s:
        s.sendall(data)
        answer = b""
        while b"EOT" not in answer:
            chunk = s.recv(4096)
            if not chunk:
                break
            answer += chunk
    return " | ".join(x for x in answer.decode(errors="replace").splitlines() if x)


if __name__ == "__main__":
    main()
