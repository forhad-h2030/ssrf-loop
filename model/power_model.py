#!/usr/bin/env python3
"""The power profile model: an NMR event's points in, the power of 20 bins out. Used by train_dummy_model.py (Mac) and
by the computer that predicts, which loads the trained weights from a .pth file (copied by hand, not in git).

Check a copied .pth file on this computer (loads it, predicts one event, times it):
    python power_model.py power_model.pth
    python power_model.py power_model.pth --qcv C:/Users/.../data_2026/10     # on real events from a QCV file
    python power_model.py power_model.pth --event ../rf/data/last_event_io.json   # the last event the server drove
The input and output a model must keep: see the last_event_io.json the trigger server writes after each event.
"""
import argparse
import json
import time
from pathlib import Path

import numpy as np
import torch
from torch import nn

BINS = 20
CENTER_MHZ = 32.68
SPACING_KHZ = 2.7  # the bins sit at CENTER_MHZ +/- 25.65 kHz, 2.7 kHz apart
TOP_DBM = 1.0  # the strongest a bin can be; the RF server's level
DEPTH_DB = 15.0  # the weakest a bin can be is TOP_DBM - DEPTH_DB
HEADER_NUMBERS = 27  # numbers before the points in each event of a QCV file (the 7th of them is the number of points)


class PowerModel(nn.Module):
    """points -> hidden -> hidden -> BINS values from 0 (weakest) to 1 (strongest)."""

    def __init__(self, points, hidden=64, bins=BINS):
        super().__init__()
        self.net = nn.Sequential(nn.Linear(points, hidden), nn.ReLU(), nn.Linear(hidden, hidden), nn.ReLU(),
                                 nn.Linear(hidden, bins), nn.Sigmoid())

    def forward(self, x):
        return self.net(x)


def normalize(points):
    """Each event on its own scale: the shape matters, not the offset or the size of the signal."""
    p = np.asarray(points, np.float32)
    return (p - p.mean()) / (p.std() + 1e-9)


def bin_freqs_mhz(bins=BINS):
    return CENTER_MHZ + (np.arange(bins) - (bins - 1) / 2) * SPACING_KHZ / 1e3


def save(model, path):
    torch.save({"state": model.state_dict(), "points": model.net[0].in_features, "hidden": model.net[0].out_features,
                "bins": model.net[-2].out_features}, path)


def load(path):
    """The model from a .pth file written by save(). weights_only: the file can hold numbers only, never code."""
    saved = torch.load(path, map_location="cpu", weights_only=True)
    model = PowerModel(saved["points"], saved["hidden"], saved["bins"])
    model.load_state_dict(saved["state"])
    model.eval()
    torch.set_num_threads(1)  # one event at a time: one thread is the quickest and the steadiest
    return model


def predict(model, points, top_dbm=TOP_DBM, depth_db=DEPTH_DB):
    """One event's points -> (freq_mhz, power_mw) of the bins, from top_dbm - depth_db up to top_dbm."""
    with torch.inference_mode():
        y = model(torch.from_numpy(normalize(points))[None]).numpy()[0]
    dbm = top_dbm - depth_db * (1 - y)
    return bin_freqs_mhz(len(y)), 10 ** (dbm / 10)


def read_qcv(paths):
    """Every event in these QCV files (or folders of them): a list of (header, points). One number per line; the
    lines that are not numbers (the notes at the top) are skipped."""
    files = []
    for p in map(Path, paths):
        files += sorted(p.glob("QCV*.csv")) if p.is_dir() else [p]
    events = []
    for f in files:
        nums = []
        for line in f.read_text(errors="replace").splitlines():
            try:
                nums.append(float(line))
            except ValueError:
                pass
        i = 0
        while i + HEADER_NUMBERS <= len(nums):
            n = int(nums[i + 6])
            if not 0 < n <= 100000 or i + HEADER_NUMBERS + n > len(nums):
                break
            events.append((nums[i:i + HEADER_NUMBERS], np.array(nums[i + HEADER_NUMBERS:i + HEADER_NUMBERS + n])))
            i += HEADER_NUMBERS + n
    return events


def main():
    p = argparse.ArgumentParser(description="Load a .pth model, predict one event and time it.")
    p.add_argument("pth", help="the trained model, e.g. power_model.pth")
    p.add_argument("--qcv", nargs="*", help="QCV files or folders: predict their last event (default: a made-up event)")
    p.add_argument("--event", help="last_event_io.json from the trigger server: predict its input, compare with its output")
    a = p.parse_args()
    model = load(a.pth)
    points = model.net[0].in_features
    saved = None
    if a.event:
        saved = json.loads(Path(a.event).read_text())
        event = np.array([np.nan if v is None else v for v in saved["input"]["points"]], float)
        if len(event) != points:
            raise SystemExit(f"the event has {len(event)} points, the model takes {points}")
    elif a.qcv:
        events = [e for e in read_qcv(a.qcv) if len(e[1]) == points]
        if not events:
            raise SystemExit(f"no event of {points} points in {', '.join(a.qcv)}")
        event = events[-1][1]
    else:
        x = np.linspace(-1, 1, points)
        event = 0.4 + 0.06 * x ** 2 + 0.001 * np.random.default_rng(0).standard_normal(points)
    top = saved["output"]["top_dbm"] if saved else TOP_DBM
    freq, mw = predict(model, event, top_dbm=top)
    if saved:
        print(f"event {saved['event']} ({saved['saved']}, {saved['mode']}): {len(event)} points in, top_dbm {top:g}")
        old = dict(zip(saved["output"]["freq_mhz"], saved["output"]["power_mw"]))
    for f, w in zip(freq, mw):
        was = old.get(round(float(f), 6)) if saved else None
        print(f"  {f:.6f} MHz  {w:.6f} mW ({10 * np.log10(w):6.2f} dBm)"
              + (f"   server drove: {was:.6f} mW" if was is not None else ""))
    times = []
    for _ in range(500):
        t0 = time.perf_counter()
        predict(model, event, top_dbm=top)
        times.append((time.perf_counter() - t0) * 1e3)
    times = np.sort(times)
    print(f"{a.pth}: {points} points in, {len(freq)} bins out; one prediction: median {np.median(times):.3f} ms, "
          f"slowest 1% {times[int(len(times) * 0.99)]:.3f} ms (torch {torch.__version__})")


if __name__ == "__main__":
    main()
