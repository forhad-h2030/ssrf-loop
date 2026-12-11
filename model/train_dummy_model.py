#!/usr/bin/env python3
"""Train a dummy power profile model on real NMR events, to test the whole path before a real model exists:
train here, copy the .pth file to the computer that predicts, load it there (power_model.py).

The dummy rule it learns: more power where the NMR signal is lower, across the 20 bins (32.68 MHz +/- 25.65 kHz).
    python train_dummy_model.py ../data/nmr                 # QCV files, or folders of them
    python train_dummy_model.py QCV3879683903.csv --epochs 500 --out power_model.pth
Then copy power_model.pth to the other computer (it is not in git) and check it there:
    python power_model.py power_model.pth
"""
import argparse
import time

import numpy as np
import torch
from torch import nn

from power_model import BINS, DEPTH_DB, TOP_DBM, PowerModel, bin_freqs_mhz, load, normalize, predict, read_qcv, save


def dummy_target(header, points):
    """0 to 1 per bin: 1 where the signal is lowest among the bins, 0 where it is highest. The event's own frequency
    axis comes from its header: centre (5th number), step (6th), number of points (7th)."""
    center, step, n = header[4], header[5], int(header[6])
    freq = center + (np.arange(n) - (n - 1) / 2) * step
    s = np.interp(bin_freqs_mhz(), freq, points)
    return 1 - (s - s.min()) / (s.max() - s.min() + 1e-12)


def main():
    p = argparse.ArgumentParser(description="Train the dummy power profile model.")
    p.add_argument("qcv", nargs="+", help="QCV files or folders of them")
    p.add_argument("--epochs", type=int, default=300)
    p.add_argument("--hidden", type=int, default=64, help="neurons per hidden layer (default 64)")
    p.add_argument("--out", default="power_model.pth")
    a = p.parse_args()

    events = read_qcv(a.qcv)
    if not events:
        raise SystemExit("no events found")
    points = len(events[0][1])
    events = [e for e in events if len(e[1]) == points]
    x = np.stack([normalize(pts) for _, pts in events])
    y = np.stack([dummy_target(h, pts) for h, pts in events]).astype(np.float32)
    rng = np.random.default_rng(0)
    order = rng.permutation(len(x))
    test = order[:max(1, len(x) // 5)]  # a fifth kept aside, to see how well it does on events it never saw
    train = order[len(test):]
    print(f"{len(events)} events of {points} points: {len(train)} to train on, {len(test)} to test")

    torch.manual_seed(0)
    model = PowerModel(points, a.hidden, BINS)
    opt = torch.optim.Adam(model.parameters(), lr=1e-3)
    loss_fn = nn.MSELoss()
    xt, yt = torch.from_numpy(x[train]), torch.from_numpy(y[train])
    xv, yv = torch.from_numpy(x[test]), torch.from_numpy(y[test])
    for epoch in range(1, a.epochs + 1):
        model.train()
        for i in torch.randperm(len(xt)).split(32):
            noisy = xt[i] + 0.02 * torch.randn_like(xt[i])  # a little noise: it must not just remember the events
            opt.zero_grad()
            loss = loss_fn(model(noisy), yt[i])
            loss.backward()
            opt.step()
        if epoch == 1 or epoch % 50 == 0 or epoch == a.epochs:
            model.eval()
            with torch.no_grad():
                print(f"epoch {epoch:4d}: train error {loss_fn(model(xt), yt).item():.4f}, "
                      f"test error {loss_fn(model(xv), yv).item():.4f}")

    save(model, a.out)
    print(f"saved {a.out}: copy it to the computer that predicts and check it there with: python power_model.py {a.out}")

    model = load(a.out)  # as the other computer will: from the file
    h, pts = events[test[0]]
    freq, mw = predict(model, pts)
    want = dummy_target(h, pts)
    print("one test event, predicted vs wanted (dBm):")
    for f, w, t in zip(freq, mw, want):
        print(f"  {f:.6f} MHz  {10 * np.log10(w):6.2f}  {TOP_DBM - DEPTH_DB * (1 - t):6.2f}")
    t0 = time.perf_counter()
    for _ in range(500):
        predict(model, pts)
    print(f"one prediction here: {(time.perf_counter() - t0) / 500 * 1e3:.3f} ms on average")


if __name__ == "__main__":
    main()
