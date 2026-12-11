#!/usr/bin/env python3
"""NMR computer: one window for the ssRF loop. Starts and stops the client (nmr_send_power_profile.py --on-event) and
shows, for each event: the NMR signal, the power profile sent, and the time of every step, plus the timing so far.
    python nmr_gui.py

The client sends each event here after the RF computer has answered, so the window never delays the loop. A client
started in a terminal is shown too. Needs numpy and matplotlib (Tk, part of Python).
"""
import json
import queue
import socket
import subprocess
import sys
import threading
import tkinter as tk
from datetime import datetime
from collections import deque
from pathlib import Path
from tkinter import filedialog, font, messagebox, ttk

import numpy as np
import matplotlib
matplotlib.use("TkAgg")
matplotlib.rcParams.update({"font.size": 13, "axes.titlesize": 14, "axes.labelsize": 13, "xtick.labelsize": 12,
                            "ytick.labelsize": 12, "legend.fontsize": 11.5})
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg  # noqa: E402
from matplotlib.figure import Figure  # noqa: E402
from matplotlib.ticker import MaxNLocator  # noqa: E402

from nmr_send_power_profile import EXPERT_MAX_DBM, GUI_PORT, SAFE_MAX_DBM  # noqa: E402
from nmr_timing_monitor import STEPS, draw  # noqa: E402

HERE = Path(__file__).resolve().parent
CLIENT = HERE / "nmr_send_power_profile.py"
SETTINGS = HERE / "data" / "nmr_gui.json"
COLOUR = {k: c for k, _, c, *_ in STEPS}
MODE_NAMES = {"random": "random", "single": "single frequency", "sine": "sinusoidal"}  # client's name: shown name
USES = {"random": ("power_dbm",), "single": ("freq_mhz", "power_dbm"), "sine": ("freq_mhz", "power_dbm", "span_khz", "periods")}
NAME = {"read": "read NMR event", "make": "make profile", "network": "protocol delay", "build": "FM/AM synthesis",
        "rf": "card write", "back": "reply", "total": "event to RF"}
ON_COLOUR = "#1e8c4e"
HISTORY = 2000  # events kept for the timing plot


class App:
    def __init__(self, root):
        self.root, self.proc, self.lines = root, None, queue.Queue()
        self.events = deque(maxlen=HISTORY)  # per event: its number and step times
        self.newest, self.since_draw = None, 0
        root.title("ssRF loop: NMR")
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont"):  # bigger controls and labels
            font.nametofont(name).configure(size=12)
        ttk.Style().configure("TButton", padding=(8, 4))
        s = self.load_settings()

        bar = ttk.Frame(root, padding=(10, 8))
        bar.pack(fill="x")
        ttk.Label(bar, text="QCV folder (optional)").pack(side="left")
        self.folder = tk.StringVar(value=s.get("folder", ""))
        ttk.Entry(bar, textvariable=self.folder, width=46, font=("TkDefaultFont", 12)).pack(side="left", padx=4)
        ttk.Button(bar, text="...", width=3, command=self.pick_folder).pack(side="left")
        self.run_btn = tk.Button(bar, text="Start client", width=14, command=self.toggle, relief="raised",
                                 font=("TkDefaultFont", 13, "bold"), padx=8, pady=5)
        self.run_btn.pack(side="left", padx=(12, 4))
        ttk.Button(bar, text="Clear", command=self.clear).pack(side="left", padx=(0, 12))
        ttk.Label(bar, text="redraw every").pack(side="left")
        self.every = tk.IntVar(value=int(s.get("every", 1)))
        ttk.Spinbox(bar, from_=1, to=50, width=4, textvariable=self.every, font=("TkDefaultFont", 12)).pack(side="left", padx=4)
        ttk.Label(bar, text="events").pack(side="left")
        ttk.Label(bar, text="   average over").pack(side="left")
        self.group = tk.IntVar(value=int(s.get("group", 10)))
        box = ttk.Spinbox(bar, from_=2, to=500, width=5, textvariable=self.group, font=("TkDefaultFont", 12),
                          command=self.regroup)
        box.pack(side="left", padx=4)
        box.bind("<Return>", lambda e: self.regroup())
        box.bind("<FocusOut>", lambda e: self.regroup())
        ttk.Label(bar, text="events").pack(side="left")
        row2 = ttk.Frame(root, padding=(10, 0, 10, 6))
        row2.pack(fill="x")
        ttk.Label(row2, text="power profile").pack(side="left")
        self.mode = tk.StringVar(value=s.get("mode", "random"))
        mode_box = ttk.Combobox(row2, textvariable=self.mode, values=list(MODE_NAMES.values()), state="readonly",
                                width=16, font=("TkDefaultFont", 12))
        mode_box.pack(side="left", padx=(4, 12))
        mode_box.bind("<<ComboboxSelected>>", lambda e: self.mode_fields())
        if self.mode.get() in MODE_NAMES:
            self.mode.set(MODE_NAMES[self.mode.get()])
        self.fields = {}
        for key, label, default, width in (("freq_mhz", "frequency MHz", 32.68, 9), ("power_dbm", "power dBm", 1.0, 5),
                                           ("span_khz", "span kHz", 100.0, 6), ("periods", "periods", 2.0, 4)):
            ttk.Label(row2, text=label).pack(side="left")
            var = tk.StringVar(value=str(s.get(key, default)))
            entry = ttk.Entry(row2, textvariable=var, width=width, font=("TkDefaultFont", 12))
            entry.pack(side="left", padx=(4, 12))
            self.fields[key] = (var, entry)
            if key == "power_dbm":  # above SAFE_MAX_DBM only after ticking Expert (never saved: off at every start)
                self.expert = tk.BooleanVar(value=False)
                ttk.Checkbutton(row2, text="Expert", variable=self.expert,
                                command=self.toggle_expert).pack(side="left", padx=(0, 12))
        ttk.Button(row2, text="Apply", command=self.apply_mode).pack(side="left")
        self.mode_fields()
        self.status = ttk.Label(root, text=f"waiting for events on port {GUI_PORT}", padding=(12, 2),
                                font=("TkDefaultFont", 13))
        self.status.pack(fill="x")

        self.fig = Figure(figsize=(12, 8), dpi=90)
        grid = self.fig.add_gridspec(3, 2, height_ratios=[2, 2.3, 0.9], hspace=0.55, wspace=0.2,
                                     left=0.07, right=0.98, top=0.94, bottom=0.08)
        self.ax_event = self.fig.add_subplot(grid[0, 0])
        self.ax_profile = self.fig.add_subplot(grid[0, 1])
        self.ax_hist = self.fig.add_subplot(grid[1, :])
        self.ax_cycle = self.fig.add_subplot(grid[2, :], sharex=self.ax_hist)
        self.event_line, = self.ax_event.plot([], [], color="#222222", lw=1.2)
        self.ax_event.set_xlabel("point")
        self.ax_event.set_ylabel("NMR signal")
        self.ax_profile.set_xlabel("frequency (MHz)")
        self.ax_profile.set_ylabel("power (dBm)")
        for ax in (self.ax_event, self.ax_profile, self.ax_hist):
            ax.grid(alpha=0.3)
        self.canvas = FigureCanvasTkAgg(self.fig, master=root)
        self.hover, self.tip, self.mouse = {}, None, None  # per axes: marker x, y and the text shown when the mouse rests on one
        self.canvas.mpl_connect("motion_notify_event", self.on_move)
        self.canvas.get_tk_widget().pack(fill="both", expand=True)

        self.log = tk.Text(root, height=5, font=("Courier", 9), bg="#f7f7f7", relief="flat")
        self.log.pack(fill="x", padx=6, pady=(0, 6))

        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 21)
        try:
            self.udp.bind(("", GUI_PORT))  # from the client here, or from the RF server (--model)
        except OSError:
            self.status.config(text=f"port {GUI_PORT} is in use: is another nmr_gui.py open?")
        self.udp.setblocking(False)
        self.draw_empty()
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(50, self.tick)

    # ---- settings
    def load_settings(self):
        try:
            return json.loads(SETTINGS.read_text())
        except (OSError, ValueError):
            return {}

    def save_settings(self):
        try:
            SETTINGS.parent.mkdir(exist_ok=True)
            settings = {"folder": self.folder.get(), "every": self.every_n(), "group": self.group_n(),
                        "mode": self.mode_key()}
            settings.update({k: var.get() for k, (var, _) in self.fields.items()})
            SETTINGS.write_text(json.dumps(settings))
        except OSError:
            pass

    def every_n(self):
        try:
            return max(1, int(self.every.get()))
        except (tk.TclError, ValueError):
            return 1

    def group_n(self):
        try:
            return max(2, int(self.group.get()))
        except (tk.TclError, ValueError):
            return 10

    def regroup(self):
        """A new number of events per average: redraw now with it."""
        if self.newest is not None:
            self.redraw()

    def mode_key(self):
        shown = self.mode.get()
        return next((k for k, v in MODE_NAMES.items() if v == shown), "random")

    def mode_fields(self):
        """Only the fields the chosen mode uses can be edited."""
        used = USES[self.mode_key()]
        for key, (_, entry) in self.fields.items():
            entry.state(["!disabled"] if key in used else ["disabled"])

    def toggle_expert(self):
        """Expert allows a power above SAFE_MAX_DBM, after a question. Off: a higher power comes down to it."""
        if self.expert.get():
            if not messagebox.askyesno(
                    "Expert", f"Expert allows powers above {SAFE_MAX_DBM:g} dBm, up to {EXPERT_MAX_DBM:g} dBm.\n\n"
                    "Only continue if the tinySA is protected by its pad (20 dB or more) and everything else on the "
                    "RF output can take this power. The RF computer's level must be set the same (with its own "
                    "Expert).\n\nContinue?", icon="warning", default="no"):
                self.expert.set(False)
                return
            self.status.config(text=f"Expert: powers up to {EXPERT_MAX_DBM:g} dBm allowed (press Apply to send)")
            return
        var = self.fields["power_dbm"][0]
        try:
            high = float(var.get()) > SAFE_MAX_DBM
        except ValueError:
            high = False
        if high:
            var.set(f"{SAFE_MAX_DBM:g}")
        self.status.config(text=f"Expert off: at most {SAFE_MAX_DBM:g} dBm")
        if self.proc is not None:
            self.apply_mode()

    def mode_settings(self):
        """The chosen mode and its numbers, or a message about the first field that is not a number or too high."""
        out = {"mode": self.mode_key(), "expert": bool(self.expert.get())}
        for key in USES[out["mode"]]:
            text = self.fields[key][0].get().strip()
            try:
                out[key] = float(text)
            except ValueError:
                return None, f"{key.replace('_', ' ')}: {text!r} is not a number"
        top = EXPERT_MAX_DBM if out["expert"] else SAFE_MAX_DBM
        if out.get("power_dbm", 0) > top + 1e-9:
            return None, (f"power {out['power_dbm']:g} dBm is above {top:g} dBm"
                          + ("" if out["expert"] else ": tick Expert first (only with the tinySA's pad in place)"))
        return out, None

    def apply_mode(self):
        """Send the mode to the running client (it checks it and says so); otherwise it is used at the next start."""
        settings, problem = self.mode_settings()
        if problem:
            self.status.config(text=problem)
            return
        self.save_settings()
        if self.proc is None:
            self.status.config(text=f"{MODE_NAMES[settings['mode']]}: used when the client starts")
            return
        try:
            self.proc.stdin.write((json.dumps(settings) + "\n").encode())
            self.proc.stdin.flush()
        except OSError:
            self.status.config(text="the client did not take it: is it still running?")

    def pick_folder(self):
        d = filedialog.askdirectory(initialdir=self.folder.get() or str(Path.home()))
        if d:
            self.folder.set(d)

    # ---- the client
    def toggle(self):
        if self.proc is None:
            self.start_client()
        else:
            self.stop_client()

    def start_client(self):
        settings, problem = self.mode_settings()
        if problem:
            self.status.config(text=problem)
            return
        folder = self.folder.get().strip()
        if folder and not Path(folder).is_dir():
            self.status.config(text=f"no folder {folder}: clear the field to run without one")
            return
        self.save_settings()
        self.clear()  # a new run starts with empty plots
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen(
            [sys.executable, "-u", str(CLIENT), "--on-event", "--stop-on-stdin-close"] + (["--watch", folder] if folder else [])
            + [f"--{k.replace('_', '-')}={v}" for k, v in settings.items() if k != "expert"]
            + (["--expert"] if settings["expert"] else []),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=str(HERE),
            creationflags=flags)
        threading.Thread(target=self.read_output, args=(self.proc,), daemon=True).start()
        self.run_btn.config(text="Client: ON", bg=ON_COLOUR, fg="white", activebackground=ON_COLOUR,
                            activeforeground="white", relief="sunken")
        self.status.config(text="client starting: then run LabVIEW with RF-Soft-Trigger on")

    def read_output(self, proc):
        for raw in proc.stdout:
            self.lines.put(raw.decode("utf-8", errors="replace").rstrip())
        self.lines.put(None)  # the client has ended

    def stop_client(self):
        if self.proc is None:
            return
        try:
            self.proc.stdin.close()  # the client stops and switches RF off
        except OSError:
            pass
        try:
            self.proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.proc.kill()

    def client_ended(self):
        self.proc = None
        self.run_btn.config(text="Start client", bg="SystemButtonFace" if sys.platform == "win32" else "#ececec",
                            fg="black", relief="raised", activebackground="#dddddd", activeforeground="black")
        self.status.config(text="client stopped")

    # ---- every 50 ms
    def tick(self):
        got = 0
        while True:
            try:
                data = self.udp.recv(65536)
            except (BlockingIOError, OSError):
                break
            try:
                ev = json.loads(data.decode())
            except ValueError:
                continue
            self.events.append((ev["event"], ev["steps"], ev.get("how"), ev.get("done_s")))
            self.newest, got = ev, got + 1
        self.since_draw += got
        if self.newest is not None and self.since_draw >= self.every_n():
            self.since_draw = 0
            self.redraw()
        while True:
            try:
                line = self.lines.get_nowait()
            except queue.Empty:
                break
            if line is None:
                self.client_ended()
                continue
            self.log.insert("end", line + "\n")
            self.log.see("end")
            if int(self.log.index("end-1c").split(".")[0]) > 500:
                self.log.delete("1.0", "100.0")
        self.root.after(50, self.tick)

    # ---- drawing
    def clear(self):
        """Forget the events shown so far: empty plots until the next event (the client's CSV keeps them all)."""
        self.events.clear()
        self.newest, self.since_draw, self.tip, self.hover = None, 0, None, {}
        self.event_line.set_data([], [])
        self.ax_event.set_title("")
        for ax in (self.ax_profile, self.ax_hist, self.ax_cycle):
            ax.cla()
            ax.grid(alpha=0.3)
        self.status.config(text="cleared: waiting for the next event" if self.proc else "cleared")
        self.draw_empty()

    def draw_empty(self):
        self.ax_profile.set_xlabel("frequency (MHz)")
        self.ax_profile.set_ylabel("power (dBm)")
        self.ax_hist.set_ylabel("ms")
        self.ax_hist.tick_params(labelbottom=False)
        self.ax_cycle.set_xlabel("event number")
        self.ax_cycle.set_ylabel("s between\nevents")
        self.canvas.draw_idle()

    def drop_tip(self):
        """Take the hover box off its plot (the NMR event plot is not cleared on redraw, so it must go by hand)."""
        if self.tip is not None:
            try:
                self.tip.remove()
            except (ValueError, AttributeError, NotImplementedError):
                pass  # its axes were already cleared
            self.tip = None

    def redraw(self):
        self.drop_tip()
        self.hover = {}
        ev = self.newest
        st = ev["steps"]
        total = st.get("total")
        self.status.config(text=f"event {ev['event']}  {ev['time']}  event to RF "
                                f"{'?' if total is None else f'{total:.2f}'} ms ({ev.get('how')})"
                                + (f"   {ev['skipped']} events skipped before it" if ev.get("skipped") else ""))
        # the NMR signal
        pts = np.array(ev["points"], float)
        self.event_line.set_data(np.arange(len(pts)), pts)
        self.hover[self.ax_event] = (np.arange(len(pts)), pts,
                                     [f"point {i}\n{v:.4f}" for i, v in enumerate(pts)])
        self.ax_event.relim()
        self.ax_event.autoscale_view()
        done = ev.get("done_s")
        done = datetime.fromtimestamp(done).strftime("%H:%M:%S.%f")[:-3] if done else ev["time"]
        self.ax_event.set_title(f"NMR event {ev['event']}, completed {done}")
        # the profile sent
        ax = self.ax_profile
        ax.cla()
        f, d = np.array(ev["freq_mhz"]), np.array(ev["dbm"])
        floor = min(np.floor(d.min() / 5) * 5, -15)
        ax.bar(f, d - floor, bottom=floor, width=0.0022, color=COLOUR["make"], edgecolor="white", linewidth=0.5)
        ax.set_ylim(floor, max(2, np.ceil(d.max()) + 1))
        if f.max() - f.min() < 0.01:  # one frequency (or nearly): a window around it, not a zoom into one bar
            ax.set_xlim(f.mean() - 0.025, f.mean() + 0.025)
        self.hover[ax] = (f, d, [f"{fi:.4f} MHz\n{di:.2f} dBm  ({10 ** (di / 10):.3f} mW)" for fi, di in zip(f, d)])
        ax.set_xlabel("frequency (MHz)")
        ax.set_ylabel("power (dBm)")
        mode = ev.get("mode") or ""
        mode = next((n for n in ("single frequency", "sinusoidal", "random") if mode.startswith(n[:6])), "")
        ax.set_title(f"power profile sent{', ' + mode if mode else ''}: max {d.max():.1f} dBm")
        ax.grid(alpha=0.3)
        # the timing so far
        ax = self.ax_hist
        ax.cla()
        rows = [e for e in self.events if e[2] not in ("RF on", "refused")]
        if len(rows) >= 2:
            x = np.array([r[0] for r in rows], float)
            g = self.group_n()
            for i, (k, _, colour, label, width) in enumerate(STEPS):
                v = np.array([np.nan if r[1].get(k) is None else r[1][k] for r in rows], float)
                shift = (i - (len(STEPS) - 1) / 2) * 0.025
                draw(ax, x, v, g, colour, NAME[k], width, shift)
                self.add_group_hover(ax, x, v, g, shift, NAME[k])
            ax.legend(loc="upper left", ncol=4, frameon=False)
            ax.set_ylim(0, ax.get_ylim()[1] * 1.35)  # room for the legend
            ax.set_title(f"timing so far: each marker the mean ± spread of {g} events ({len(rows)} events)")
        ax.set_ylabel("ms")
        ax.grid(alpha=0.3)
        ax.tick_params(labelbottom=False)
        # how long each NMR event takes: completion to completion, by LabVIEW's own clock
        ax = self.ax_cycle
        ax.cla()
        every = sorted((e[0], e[3]) for e in self.events if e[3])
        if len(every) >= 3:
            n = np.array([e[0] for e in every], float)
            t = np.array([e[1] for e in every], float)
            dt = np.where(np.diff(n) == 1, np.diff(t), np.nan)  # only from one event to the next one
            draw(ax, n[1:], dt, self.group_n(), "#555555", "time between events", 1.4)
            self.add_group_hover(ax, n[1:], dt, self.group_n(), 0.0, "NMR event to event", unit="s", digits=3)
        ax.xaxis.set_major_locator(MaxNLocator(integer=True))
        ax.set_xlabel("event number")
        ax.set_ylabel("s between\nevents")
        ax.grid(alpha=0.3)
        if self.mouse is not None:  # the mouse still rests on a marker: show it again for the new data
            self.on_move(self.mouse)
        self.canvas.draw_idle()

    def add_group_hover(self, ax, x, v, g, shift, name, unit="ms", digits=2):
        """The same groups as draw(): for each marker, which events it covers and its mean and spread."""
        hx, hy, texts = self.hover.get(ax, ([], [], []))
        hx, hy = list(hx), list(hy)
        for i in range(0, len(v), g):
            part = v[i:i + g]
            ok = part[np.isfinite(part)]
            if len(ok) < 2:
                continue
            hx.append(np.mean(x[i:i + g]) + shift * g)
            hy.append(ok.mean())
            texts.append(f"{name}\nevents {int(x[i])} to {int(x[min(i + g, len(x)) - 1])}\n"
                         f"mean {ok.mean():.{digits}f} {unit}, spread {ok.std(ddof=1):.{digits}f}\n"
                         f"max {ok.max():.{digits}f} {unit}")
        self.hover[ax] = (np.array(hx), np.array(hy), texts)

    def on_move(self, event):
        """Mouse over a plot: show the values of the nearest marker within a few pixels."""
        self.mouse = event
        best = None
        if event.inaxes in self.hover and event.x is not None:
            ax = event.inaxes
            hx, hy, texts = self.hover[ax]
            if len(hx):
                xy = ax.transData.transform(np.column_stack([hx, hy]))
                dist = np.hypot(xy[:, 0] - event.x, xy[:, 1] - event.y)
                i = int(np.nanargmin(dist))
                if dist[i] <= 12:
                    best = (ax, hx[i], hy[i], texts[i])
        if best is None and self.tip is None:
            return
        self.drop_tip()
        if best is not None:
            ax, bx, by, text = best
            right = ax.transData.transform((bx, by))[0] > ax.bbox.x0 + 0.7 * ax.bbox.width  # near the right edge
            self.tip = ax.annotate(text, (bx, by), xytext=(-14 if right else 14, 14), textcoords="offset points",
                                   ha="right" if right else "left", fontsize=11, zorder=10,
                                   bbox=dict(boxstyle="round,pad=0.4", fc="white", ec="#8a93a3", alpha=0.95),
                                   arrowprops=dict(arrowstyle="-", color="#8a93a3"))
        self.canvas.draw_idle()

    def close(self):
        self.save_settings()
        self.stop_client()
        self.udp.close()
        self.root.destroy()


def main():
    root = tk.Tk()
    root.geometry("1200x900")
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
