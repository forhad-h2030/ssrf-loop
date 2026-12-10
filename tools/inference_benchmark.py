#!/usr/bin/env python3
"""How fast can this computer run a model that turns one NMR event into a 20-bin power profile? Run it on each
computer (with nothing else heavy running) and compare the numbers.
    python inference_benchmark.py                 # an event of 500 points (default)
    python inference_benchmark.py --points 1000   # the number of points your events have

No real model exists yet, so it times stand-in neural networks of three sizes, in numpy (and PyTorch, CPU and GPU, if
installed): one event's points in, 20 powers out, one event at a time, as in the experiment. Each is run 20 times to
warm up, then timed 500 times; the median and the slowest 1% are what matter (a slow prediction delays the RF change).
It changes nothing and drives no hardware.
"""
import argparse
import os
import platform
import time

import numpy as np

SIZES = {"small": (64, 64), "medium": (256, 256, 256), "large": (1024, 1024, 1024, 1024)}  # hidden layers
OUTPUTS = 20


def numpy_net(points, hidden, rng):
    shapes = [points, *hidden, OUTPUTS]
    weights = [(rng.standard_normal((a, b)) / np.sqrt(a)).astype(np.float32) for a, b in zip(shapes, shapes[1:])]
    biases = [np.zeros(b, np.float32) for b in shapes[1:]]

    def predict(x):
        for w, b in zip(weights[:-1], biases[:-1]):
            x = np.maximum(x @ w + b, 0)  # ReLU
        return x @ weights[-1] + biases[-1]
    return predict


def torch_net(points, hidden, device):
    import torch
    layers, a = [], points
    for b in hidden:
        layers += [torch.nn.Linear(a, b), torch.nn.ReLU()]
        a = b
    net = torch.nn.Sequential(*layers, torch.nn.Linear(a, OUTPUTS)).to(device).eval()

    def predict(x):
        with torch.no_grad():
            y = net(torch.from_numpy(x).to(device))
            return y.cpu().numpy()  # back to the CPU: the profile goes out from here
    return predict


def timed(predict, x, warm=20, runs=500):
    for _ in range(warm):
        predict(x)
    t = np.empty(runs)
    for i in range(runs):
        t0 = time.perf_counter()
        predict(x)
        t[i] = time.perf_counter() - t0
    return t * 1e3


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--points", type=int, default=500, help="numbers per event fed to the model (default 500)")
    a = p.parse_args()
    print(f"computer: {platform.node()}, {platform.system()} {platform.release()}, {platform.processor() or platform.machine()}, "
          f"{os.cpu_count()} logical CPUs")
    print(f"Python {platform.python_version()}, numpy {np.__version__}")
    backends = [("numpy", None)]
    try:
        import torch
        print(f"PyTorch {torch.__version__}, CUDA GPU: "
              + (torch.cuda.get_device_name(0) if torch.cuda.is_available() else "none"))
        backends.append(("torch cpu", "cpu"))
        if torch.cuda.is_available():
            backends.append(("torch gpu", "cuda"))
    except ImportError:
        print("PyTorch: not installed (numpy only)")
    rng = np.random.default_rng(0)
    x = rng.standard_normal((1, a.points)).astype(np.float32)
    print(f"\none event of {a.points} points -> {OUTPUTS} powers, ms per prediction:")
    print(f"{'model':<8} {'layers':<24} {'backend':<10} {'median':>8} {'slowest 1%':>11} {'max':>8}")
    for name, hidden in SIZES.items():
        for backend, device in backends:
            predict = numpy_net(a.points, hidden, rng) if device is None else torch_net(a.points, hidden, device)
            t = timed(predict, x)
            print(f"{name:<8} {'x'.join(map(str, hidden)):<24} {backend:<10} {np.median(t):8.3f} "
                  f"{np.percentile(t, 99):11.3f} {t.max():8.3f}")
    print("\nCompare the same rows between the computers. Below about 1 ms the difference hardly matters next to the "
          "rest of the path (about 1 ms to the RF computer, 1-5 ms card update).")


if __name__ == "__main__":
    main()
