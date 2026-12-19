"""Baseline noise against a frozen pol shape (GUI baseline mode, tools/qcv_noise.py)."""
import numpy as np


def noise_stats(p, x, k, order):
    """p: events x points, x: frequencies. Shape = polynomial fit of the first k events, frozen; residuals = later
    events minus shape, common offset removed. Returns per-point sd, overall sigma (ddof 1) and rel (% of the shape)."""
    u = (x - x.mean()) / (np.ptp(x) / 2 or 1.0)  # -1..+1
    shape = np.polyval(np.polyfit(u, p[:k].mean(0), order), u)
    steps = np.diff(np.unique(np.round(p, 9)))
    out = {"shape": shape, "level": float(shape.mean()), "events": len(p) - k,
           "resolution": float(steps[steps > 0].min()) if np.any(steps > 0) else None}
    res = p[k:] - shape
    if len(res) == 0:
        return out
    offset = float(res.mean())
    dev = res - offset
    sd = np.sqrt(np.mean(dev ** 2, axis=0))
    sigma = float(np.sqrt(np.sum(dev ** 2) / max(dev.size - 1, 1)))
    ok = np.abs(shape) > 0
    out.update(residuals=res, offset=offset, sd=sd, sigma=sigma, chance=sigma / np.sqrt(2 * len(res)),
               rel=float(100 * np.sqrt(np.mean((sd[ok] / np.abs(shape[ok])) ** 2))) if ok.any() else None)
    return out
