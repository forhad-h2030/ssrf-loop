#!/usr/bin/env python3
"""Live plot of the trigger timing, in groups of events (mean and spread), while nmr_send_power_profile.py runs (--on-event or --triggered).
    python nmr_timing_monitor.py                      # the newest timing CSV in data/, following new ones
    python nmr_timing_monitor.py data/rf_trigger_timing_20261209_204512.csv
    python nmr_timing_monitor.py --group 20           # 20 events per point (default 10)
    python nmr_timing_monitor.py --last 100           # only the last 100 events

It only reads the CSV the client writes (one row per event) and redraws once a second, in its own window: it cannot
slow the trigger or the client. Run it in a second terminal on the NMR computer, next to the client.
Each point is one group of consecutive events: the mean, with a bar of +/- one standard deviation (the spread).
The newest group is drawn as soon as it has 2 events and grows until it is full (hollow marker until then).
Top: the time of each step, in ms:
    trigger travel       NMR -> RF computer (half a ping round trip)
    card update          on the RF computer: the trigger arriving -> the NI card has the new profile
    event to RF change   trigger travel + card update (+ LabVIEW's own time, if it sends it): the delay that matters
    reply                card -> the answer back at the NMR computer: after the change, so it delays nothing
Bottom: the time between events, s (mean and spread per group).
The first event of a run (RF switching on, ~0.6 s) is left out of the top plot and counted in the title.
Needs numpy and matplotlib (pip install matplotlib).
"""
import argparse
import csv
from pathlib import Path

import numpy as np

# each step: key, its columns (newest name first), colour (colour-blind safe), label, line width; drawn when present
STEPS = [("read", ("read_ms",), "#56B4E9", "read NMR event", 1.5),
         ("make", ("make_ms",), "#CC79A7", "make profile", 1.5),
         ("network", ("protocol_ms", "travel_ms", "network_ms"), "#E69F00", "protocol delay", 1.5),
         ("build", ("synthesis_ms", "prep_ms", "build_ms"), "#D55E00", "FM/AM synthesis", 1.5),
         ("rf", ("card_write_ms", "card_update_ms", "rf_ms"), "#0072B2", "card write", 1.5),
         ("back", ("reply_ms", "back_ms"), "#009E73", "reply (RF → NMR, after the change)", 1.0),
         ("total", ("event_to_rf_ms", "total_ms"), "#222222", "event to RF (NMR event → RF card, one way)", 2.2)]
PATTERNS = ("rf_trigger_timing_*.csv", "rf_event_timing_*.csv")


DATA_DIR = Path(__file__).resolve().parent / "data"  # where nmr_send_power_profile.py writes them


def newest_csv(quiet=False):
    """The newest timing CSV in data/ (or, from before data/ was used, in this folder), by the date and time in its
    name: on Windows a file's modified time is not updated while the client still has it open."""
    files = [p for d in (DATA_DIR, Path(".")) for pat in PATTERNS for p in d.glob(pat)]
    files.sort(key=lambda p: p.name.split("_timing_")[-1])  # by the date and time in the name
    if quiet:
        return files[-1] if files else None
    if not files:
        raise SystemExit(f"no timing CSV in {DATA_DIR}: start nmr_send_power_profile.py --triggered first, "
                         "or give the file")
    return files[-1]


def read_rows(path):
    try:
        with open(path, newline="") as f:
            return list(csv.DictReader(f))
    except OSError:
        return []


def num(row, key):
    try:
        return float(row.get(key, "") or "nan")
    except ValueError:
        return float("nan")


def series(rows):
    """Arrays per column, for events that were changed in place (the RF-on event is counted apart)."""
    keep = [r for r in rows if r.get("how") not in ("RF on", "no event", "refused")]
    x = []
    for i, r in enumerate(keep):
        ev = r.get("file_event") or r.get("event") or ""
        x.append(float(ev) if ev.replace(".", "", 1).isdigit() else float(i + 1))
    out: dict = {"event": np.array(x)}
    for k, cols in [(k, cols) for k, cols, *_ in STEPS] + [("since", ("since_last_s",)), ("skipped", ("events_skipped",)),
                                                         ("ready", ("ready_ms",))]:
        col = next((c for c in cols if keep and c in keep[0]), cols[0])  # new column names, or the older ones
        out[k] = np.array([num(r, col) for r in keep])
    out["rf_on"] = sum(r.get("how") == "RF on" for r in rows)
    return out


def grouped(x, v, n):
    """Per group of n consecutive events: middle event, mean, standard deviation, events in the group."""
    mid, mean, sd, count = [], [], [], []
    for i in range(0, len(v), n):
        part = v[i:i + n]
        part = part[np.isfinite(part)]
        if len(part) < 2:
            continue
        mid.append(np.mean(x[i:i + n]))
        mean.append(part.mean())
        sd.append(part.std(ddof=1))
        count.append(len(v[i:i + n]))
    return np.array(mid), np.array(mean), np.array(sd), np.array(count)


def draw(ax, x, v, n, colour, label, width=1.5, shift=0.0):
    mid, mean, sd, count = grouped(x, v, n)
    mid = mid + shift * n  # small sideways shift so the bars of different steps don't overlap
    if not len(mid):
        return
    ax.errorbar(mid, mean, yerr=sd, fmt="none", ecolor=colour, elinewidth=width, capsize=3)  # the spread
    ax.plot(mid, mean, color=colour, lw=width, marker="o", ms=5, label=label)  # the mean (plain line: every
    # matplotlib version puts it in the legend)
    if count[-1] < n:  # the newest group is still filling: hollow marker
        ax.plot(mid[-1:], mean[-1:], "o", ms=7, mfc="white", mec=colour, mew=1.5)


def stats(v):
    v = v[np.isfinite(v)]
    if not len(v):
        return "-"
    return f"90% under {np.percentile(v, 90):.1f}, max {v.max():.1f}"


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("csv", nargs="?", help="the timing CSV (default: the newest rf_trigger_timing_*.csv in data/)")
    p.add_argument("--group", type=int, default=10, help="events per point (default 10)")
    p.add_argument("--last", type=int, default=0, help="show only the last N events (default: all)")
    p.add_argument("--every", type=float, default=1.0, help="seconds between redraws (default 1)")
    a = p.parse_args()
    path = Path(a.csv) if a.csv else newest_csv()

    import matplotlib.pyplot as plt
    from matplotlib.ticker import MaxNLocator
    fig, (top, bottom) = plt.subplots(2, 1, figsize=(11, 7), sharex=True, gridspec_kw={"height_ratios": [3, 1]})
    try:  # where the window title lives differs between matplotlib versions
        fig.canvas.manager.set_window_title("ssRF loop timing")
    except AttributeError:
        pass
    print(f"showing {path} (close the window or Ctrl+C to stop)")
    shown = -1
    try:
        while plt.fignum_exists(fig.number):
            if not a.csv:  # follow the client: a restarted client writes a new file
                newer = newest_csv(quiet=True)
                if newer and newer.name != path.name:
                    path, shown = newer, -1
                    print(f"now showing {path}")
                    try:
                        fig.canvas.manager.set_window_title("ssRF loop timing")
                    except AttributeError:
                        pass
            rows = read_rows(path)
            if len(rows) != shown:
                shown = len(rows)
                d = series(rows)
                if a.last and len(d["event"]) > a.last:
                    d = {k: (v[-a.last:] if isinstance(v, np.ndarray) else v) for k, v in d.items()}
                top.clear()
                bottom.clear()
                g = max(2, a.group)
                present = [st for st in STEPS if np.isfinite(d[st[0]]).any()]
                for i, (k, _, colour, label, width) in enumerate(present):
                    shift = (i - (len(present) - 1) / 2) * 0.025  # side by side, so the bars don't overlap
                    draw(top, d["event"], d[k], g, colour, label, width, shift)
                skipped = np.nan_to_num(d["skipped"]) > 0
                if skipped.any():
                    top.plot(d["event"][skipped], np.zeros(skipped.sum()), "x", color="#7F7F7F", ms=9,
                             clip_on=False, label="event numbers skipped before")
                top.set_ylabel(f"ms (mean ± spread of {g} events)")
                top.set_ylim(bottom=0)
                top.grid(alpha=0.3)
                if top.get_legend_handles_labels()[1]:
                    top.legend(loc="upper left", ncol=4, frameon=False, fontsize=9)
                else:  # nothing to plot yet: say what the file holds instead
                    kinds = {}
                    for r in rows:
                        kinds[r.get("how") or "?"] = kinds.get(r.get("how") or "?", 0) + 1
                    text = (f"nothing to plot yet: {len(rows)} event row(s), by kind: "
                            + (", ".join(f"{k} {v}" for k, v in kinds.items()) or "none")
                            + f"\n(a point needs 2 events switched in place or reloaded; 'RF on' rows are left out)")
                    if rows:
                        text += "\nlast answer: " + (rows[-1].get("answer") or "")[:110]
                    top.text(0.5, 0.5, text, transform=top.transAxes, ha="center", va="center", fontsize=9)
                n = len(d["event"])
                top.set_title("ssRF loop timing", fontsize=10)
                draw(bottom, d["event"], d["since"], g, "#555555", None, 1.2)
                bottom.set_ylabel("s between\nevents")
                bottom.set_xlabel("event number")
                bottom.xaxis.set_major_locator(MaxNLocator(integer=True))
                bottom.grid(alpha=0.3)
                fig.tight_layout()
                fig.canvas.draw_idle()
            plt.pause(a.every)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
