#!/usr/bin/env python3
"""Trigger server: each NMR event from LabVIEW (TRIG,<header>,<points>\r\n;<t_start>,<t_send>, no answer) becomes
a power profile on the card. Results go by UDP to the GUI.
    python tcp_run_power_profile.py [--dry-run]
    python tcp_run_power_profile.py --absolute --max-dbm 1 --fixed-cw 1  # as the GUI starts it
"""
import argparse
from collections import deque
import ctypes
import json
import os
import warnings
import socket
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    import lab_settings as lab  # not in git
except ImportError:
    import lab_settings_example as lab
from mxg_driver import MxgDriver
from rf_calibration import BIN_US, PEAK_DBM, load_calibration
from rf_profile import ROUNDING_DB, BinTiming, DriveError, Profile, build_waveforms, profile_to_drive
from run_log import DATA_DIR, log_event, new_run_id, run_fields
from profile_modes import (CENTER_MHZ, NAMES, ORDERS, band_problem, describe, lines_profile, random_profile,
                           sine_profile, single_profile)

PORT = 11111
ALLOWED = lab.ALLOWED
MIN_DB = -18.0  # AM floor
SAFE_MAX_DBM = 3.0  # above: --expert, pad before the tinySA
EXPERT_MAX_DBM = 10.0
HEADER_NUMBERS = 27
LABVIEW_EPOCH_S = 2082844800  # LabVIEW epoch 1904
MONITOR_PORT = 11114  # UDP to the GUI
RECEIVED_DIR = DATA_DIR / "from_nmr"
EVENT_IO = DATA_DIR / "last_event_io.json"  # --save-event-io
now = time.perf_counter  # monotonic is coarse on Windows


class Refused(ValueError):
    """Cannot be driven; nothing changes."""


class ModelFailed(RuntimeError):
    """Model failed: RF off, server stops."""


def to_profile(freq_mhz, power_mw, label, absolute):
    """Lists -> (Profile, notes)."""
    if not freq_mhz or not power_mw:
        raise Refused("no bins")
    if len(freq_mhz) != len(power_mw):
        raise Refused(f"{len(freq_mhz)} frequencies but {len(power_mw)} powers")
    f, p = np.array(freq_mhz), np.array(power_mw)
    if not (np.all(np.isfinite(f)) and np.all(np.isfinite(p))):
        raise Refused("a frequency or power is not a finite number")
    if np.any(p < 0):
        raise Refused(f"bin {int(np.argmax(p < 0)) + 1}: {p[p < 0][0]:g} mW is not a power")
    if p.max() <= 0:
        raise Refused("all powers are 0 mW, nothing to drive")
    notes = []
    keep = p >= p.max() * 10 ** (MIN_DB / 10)
    if not keep.all():
        notes.append(f"{(~keep).sum()} of {len(p)} bins left out (0 mW or more than {-MIN_DB:g} dB below the strongest)")
    dbm = 10 * np.log10(p[keep])
    if not absolute:
        dbm = dbm - dbm.max() + PEAK_DBM
    return Profile(label, f[keep], dbm, np.ones(keep.sum())), notes


def at_fixed_cw(drive, cw_dbm, calibration):
    """The drive at a fixed CW level, all levels by AM."""
    rel = drive.power_dbm - cw_dbm
    floor = calibration.am_curve_db[0]
    if rel.max() > ROUNDING_DB:
        raise Refused(f"a bin ({drive.power_dbm.max():.2f} dBm) is above the fixed CW level {cw_dbm:g} dBm")
    if rel.min() < floor:
        raise Refused(f"a bin ({drive.power_dbm.min():.2f} dBm) is more than {-floor:.1f} dB below the fixed CW level "
                      f"{cw_dbm:g} dBm: deeper than the AM can go")
    rel = np.minimum(rel, 0.0)
    am = np.interp(rel, calibration.am_curve_db, calibration.am_curve_volts)
    return replace(drive, am_volts=am, cw_dbm=float(cw_dbm))


def event_from_numbers(text):
    """TRIG,<numbers> -> {number, time_s, header, points}; None if not one whole event."""
    try:
        n = [float(x) for x in text.split(",") if x.strip()]
        if len(n) > HEADER_NUMBERS - 2 and len(n) == HEADER_NUMBERS - 2 + int(n[4]):
            n = [float("nan")] * 2 + n
        if len(n) <= HEADER_NUMBERS or len(n) != HEADER_NUMBERS + int(n[6]):
            return None
        return {"number": int(n[7]), "time_s": n[2] * 1e5 + n[3] - LABVIEW_EPOCH_S, "header": n[:HEADER_NUMBERS],
                "points": n[HEADER_NUMBERS:]}
    except (ValueError, OverflowError):
        return None


def save_event_io(path, ev, freq_mhz, power_mw, mode_text, model_file, top_dbm, make_ms):
    """Last event's model input and output to EVENT_IO (atomic)."""
    def clean(values):
        return [round(float(v), 6) if np.isfinite(v) else None for v in values]
    head = ev["header"]
    io = {
        "about": "The last event the trigger server received and the power profile made from it. Replaced each event.",
        "path": [
            "NMR PC: SendRFTrigger.vi sends one TCP line: TRIG,<25 header numbers>,<points>\\r\\n;<t_start>,<t_send>",
            "rf/tcp_run_power_profile.py connection(): reads the line",
            "rf/tcp_run_power_profile.py event_from_numbers(): splits it into header and points (input below)",
            "rf/tcp_run_power_profile.py event_trigger() -> make_profile() -> made_profile()",
            "model/power_model.py predict(model, points, top_dbm): input.points -> output (AI mode)",
            "rf/tcp_run_power_profile.py prepare() -> put_on(): the output becomes FM/AM voltages on the NI card",
        ],
        "replay": "python model/power_model.py <model.pth> --event rf/data/last_event_io.json",
        "event": int(ev["number"]), "saved": time.strftime("%Y-%m-%d %H:%M:%S"), "mode": mode_text,
        "model_file": model_file, "make_ms": round(make_ms, 3),
        "input": {
            "what": "points: the NMR signal across the sweep, raw (predict normalises them); the header is not given "
                    "to the model",
            "center_mhz": head[4], "step_mhz": head[5], "points_count": len(ev["points"]),
            "points": clean(ev["points"]),
        },
        "call": f"freq_mhz, power_mw = predict(model, points, top_dbm={top_dbm:g})",
        "output": {
            "what": "exactly what predict returns: one frequency (MHz) and one power (mW) per bin; finite, >= 0, "
                    "none above top_dbm (in mW: 10**(top_dbm/10)); the server sorts them by frequency",
            "bins": len(freq_mhz), "top_dbm": top_dbm, "freq_mhz": clean(freq_mhz), "power_mw": clean(power_mw),
        },
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".part")
    tmp.write_text(json.dumps(io, indent=1))
    tmp.replace(path)


def save_received(path, freq_mhz, power_mw, peer, notes):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as out:
        out.write("freq_mhz,power_mw\n")
        out.write(f"# received from {peer} at {time.strftime('%Y-%m-%d %H:%M:%S')}, as sent (before scaling)"
                  + "".join(f"; {n}" for n in notes) + "\n")
        for fm, pw in zip(freq_mhz, power_mw):
            out.write(f"{fm:.6f},{pw:.6g}\n")


def read_line(soc, stop, rest=b""):
    """(line, rest, alive); line None when closed or stopped."""
    soc.settimeout(1.0)
    while b"\n" not in rest:
        if stop.is_set():
            return None, rest, True
        try:
            data = soc.recv(4096)
        except socket.timeout:
            continue
        except OSError:
            return None, rest, False
        if not data:
            return None, rest, False
        rest += data
    line, _, rest = rest.partition(b"\n")
    return line.decode("utf-8", errors="replace"), rest, True


class DryRunMxg:
    """--dry-run stand-in for MxgDriver."""

    def __init__(self, setup, say):
        self.setup, self.say, self.samples = setup, say, 0
        self.queue_s = 4095 / setup.rate_hz

    def configure_mxg(self, cw_dbm, calibration):
        self.say(f"[dry run] MXG: CW {self.setup.center_mhz:g} MHz - offset {calibration.fm_offset_khz:+.2f} kHz, {cw_dbm:.2f} dBm")

    def start(self, fm, am):
        self.samples = len(fm)
        self.say(f"[dry run] card: {len(fm)} samples per pass, RF on")

    def update_waveforms(self, fm, am):
        if len(fm) != self.samples:
            return False
        self.say(f"[dry run] new pass written into the running card buffer")
        return True

    def change_waveforms(self, fm, am, cw_dbm, calibration):
        self.samples = len(fm)
        self.say(f"[dry run] card reloaded with {len(fm)} samples per pass, CW {cw_dbm:.2f} dBm")

    def play_once(self, fm, am, passes=1):
        self.say(f"[dry run] RF on, AM dark, {passes} pass(es) of {len(fm)} samples, RF off")
        return passes * len(fm) / self.setup.rate_hz

    def stop(self):
        self.say("[dry run] RF off, card at 0 V")


class ProfileServer:
    def __init__(self, mxg, setup, calibration, timing, absolute=False, fixed_cw=None, say=print):
        self.mxg, self.setup, self.cal, self.timing = mxg, setup, calibration, timing
        self.absolute, self.fixed_cw, self.say = absolute, fixed_cw, say
        self.run_id = self.fields = self.off_at = None
        self.on_since = None
        self.cw_dbm = None
        self.records = []
        self.lock = threading.Lock()
        self.mixed = 0  # DAQmx 200015
        self.mixed_noted = False
        self.model = self.model_name = self.model_file = None
        self.monitor_port = MONITOR_PORT
        self.monitor = True
        self.event_run_s = None
        self.clock_diffs = deque(maxlen=300)  # arrival - t_send
        self.ready_at = None
        self.last_send = None
        self.save_io = False
        self.nan_test = False
        self.failed = None
        self.late = 0
        self.awaiting_stamps = None
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.last_event = self.last_event_t = None
        self.mode = {"mode": "random", "freq_mhz": CENTER_MHZ, "span_khz": 100.0, "periods": 2.0, "order": "forward"}
        self.rng = np.random.default_rng()

    @property
    def level(self):
        """Top power of every profile."""
        return self.fixed_cw if self.fixed_cw is not None else self.setup.max_dbm

    def mode_text(self):
        m = self.mode
        if m["mode"] == "baseline":
            return "baseline: RF off, no AI inference, no profile (the noise is measured)"
        if m["mode"] == "model":
            text = f"AI-inferred power profile ({self.model_name}), up to {self.level:g} dBm"
        else:
            text = describe(m["mode"], m["freq_mhz"], self.level, m["span_khz"], m["periods"])
        return text + (", driven in reverse (high to low)" if m["order"] == "reverse" else "")

    def set_mode(self, change):
        """Mode change from the next event; returns what was refused, or None."""
        if "monitor" in change:
            self.monitor = bool(change["monitor"])
        if "run_s" in change:
            self.event_run_s = float(change["run_s"]) or None
            if self.running and self.off_at and self.event_run_s is None:
                self.off_at = None
            elif self.running and self.event_run_s:
                self.off_at = now() + self.event_run_s
        new = dict(self.mode)
        for k in ("mode", "freq_mhz", "span_khz", "periods"):
            if k in change:
                new[k] = change[k] if k == "mode" else float(change[k])
        if "order" in change:
            new["order"] = change["order"]
        if new["order"] not in ORDERS:
            return f"unknown order {new['order']!r} (forward or reverse)"
        if new["mode"] not in NAMES:
            return f"unknown mode {new['mode']!r}"
        if new["mode"] == "model" and self.model is None:
            return "no model loaded (--model)"
        problem = band_problem(new["mode"], new["freq_mhz"], new["span_khz"], new["periods"])
        if problem:
            return problem
        self.mode = new
        if new["mode"] == "baseline" and self.running:
            self.rf_off("baseline: no RF while the noise is measured")
        return None

    def make_profile(self, points):
        """Bins in drive order."""
        freq, mw = self.made_profile(points)
        if self.mode["order"] == "reverse":
            order = np.argsort(freq)[::-1]
        else:
            order = np.argsort(freq, kind="stable")
        return np.asarray(freq)[order], np.asarray(mw)[order]

    def made_profile(self, points):
        m = self.mode
        if m["mode"] == "model":
            return self.power_model.predict(self.model, points, top_dbm=self.level)
        if m["mode"] == "single":
            return single_profile(m["freq_mhz"], self.level)
        if m["mode"] == "sine":
            return sine_profile(m["freq_mhz"], self.level, m["span_khz"], m["periods"])
        if m["mode"] == "lines":
            return lines_profile(m["freq_mhz"], self.level, m["span_khz"])
        return random_profile(self.rng, top_dbm=self.level)

    def load_model(self, path):
        """Load the --model .pth (needs PyTorch)."""
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "model"))
        try:
            import power_model
            self.power_model = power_model
            self.model = power_model.load(path)
            self.model_name = Path(path).name
            self.model_file = str(Path(path).resolve())
            self.model_points = self.model.net[0].in_features
            freq, mw = power_model.predict(self.model, np.zeros(self.model_points))  # warm-up
            if not np.all(np.isfinite(mw)):
                raise ValueError("its first profile has missing or infinite values")
        except Exception as e:
            print(f"MODEL FAILED: cannot load {Path(path).name}: {type(e).__name__}: {e}", flush=True)
            raise SystemExit(3)
        self.say(f"model {self.model_name}: {self.model_points} points in, {len(freq)} bins out, up to {self.level:g} dBm")

    def event_trigger(self, text, peer, t_trig):
        """Make and drive the event's profile; results to the GUI."""
        text, _, stamps = text.partition(";")
        ev = event_from_numbers(text)
        clock = time.strftime("%H:%M:%S")
        if ev is None:
            self.say(f"{clock} TRIG from {peer}: the numbers are not one whole event, RF unchanged")
            return
        t_read = now()
        number = ev["number"]
        if self.failed:
            self.say(f"{clock} TRIG from {peer}: event {number} ignored: the model failed, the server is stopping")
            return
        if self.mode["mode"] == "baseline":
            self.baseline_event(ev, stamps, peer, t_trig, t_read, clock)
            return
        model = self.mode["mode"] == "model"
        if model and not np.all(np.isfinite(ev["points"])):
            self.say(f"{clock} TRIG from {peer}: event {number} has missing or infinite points: RF unchanged")
            return
        if model and len(ev["points"]) != self.model_points:
            self.say(f"{clock} TRIG from {peer}: event {number} has {len(ev['points'])} points, the model takes "
                     f"{self.model_points}: RF unchanged")
            return
        test = ""
        try:
            freq, mw = self.make_profile(ev["points"])
            freq, mw = np.asarray(freq, float), np.asarray(mw, float)
            if model and self.nan_test:
                self.nan_test, test = False, " (the GUI's NaN profile test)"
                mw = np.full_like(mw, np.nan)
            if not (len(freq) and freq.shape == mw.shape and np.all(np.isfinite(freq)) and np.all(np.isfinite(mw))
                    and np.all(mw >= 0)):
                raise ValueError("the profile has missing, infinite or negative values" + test)
        except Exception as e:
            why = f"{type(e).__name__}: {e}"
            if model:
                raise ModelFailed(f"event {number}: {why}") from e
            self.say(f"{clock} TRIG from {peer}: event {number} refused, no profile made ({why}): RF unchanged")
            return
        t_pred = now()
        if self.save_io:
            self.records.append(lambda ev=ev, f=freq, w=mw, text=self.mode_text(), ms=(t_pred - t_read) * 1e3:
                                save_event_io(EVENT_IO, ev, f, w, text, self.model_file if model else None, self.level,
                                              ms))
        m = {"freq": [float(v) for v in freq], "pow": [float(v) for v in mw], "run_s": self.event_run_s}
        steps = {"read": (t_read - t_trig) * 1e3, "make": (t_pred - t_read) * 1e3, "network": None, "build": None,
                 "rf": None, "back": None, "total": None}
        try:
            st = self.prepare(m, peer)
            t_built = now()
            how, t_on = self.put_on(st)
            steps.update(build=(t_built - t_pred) * 1e3, rf=(t_on - t_built) * 1e3, total=(t_on - t_trig) * 1e3,
                         output=(getattr(self.mxg, "queue_s", 0.0) + st["drive"].pass_us / 1e6) * 1e3)  # queue + 1 pass
            margin, left, ready = self.margin(stamps, t_trig, self.ready_at, number)
            self.awaiting_stamps = None if stamps else {"event": number, "t_trig": t_trig, "ready": self.ready_at}
            self.ready_at = t_on + getattr(self.mxg, "queue_s", 0.0) + st["drive"].pass_us / 1e6
            if margin is not None and margin < 0:
                self.late += 1
            self.say(f"{clock} TRIG from {peer}: DRIVEN event {number}: {self.describe(st)}, {how}, RF on it "
                     f"{steps['total']:.1f} ms after the trigger | read_ms={steps['read']:.3f} "
                     f"make_ms={steps['make']:.3f} build_ms={steps['build']:.3f} card_ms={steps['rf']:.3f} "
                     f"total_ms={steps['total']:.3f} mode={self.mode['mode']}"
                     + (f" left_ms={left:.2f}" if left is not None else "")
                     + (f" ready_ms={ready:.2f}" if ready is not None else "")
                     + (f" margin_ms={margin:+.2f}" + (f" STARTED BEFORE RF READY ({self.late} so far)" if margin < 0
                                                       else "") if margin is not None else ""))
            how = {"updated in place": "in place", "RF switched on": "RF on"}.get(how, how)
        except Refused as e:
            how, margin, left, ready = "refused", None, None, None
            self.say(f"{clock} TRIG from {peer}: event {number} refused: {e}")
        skipped = number - self.last_event - 1 if self.last_event is not None else 0
        since = time.time() - self.last_event_t if self.last_event_t else None
        self.last_event, self.last_event_t = number, time.time()
        if self.monitor and self.monitor_port:
            try:
                packet = json.dumps({
                    "event": number, "time": time.strftime("%H:%M:%S") + f".{int(time.time() * 1e3) % 1000:03d}",
                    "file": "TCP", "how": how, "done_s": ev["time_s"], "mode": self.mode_text(),
                    "skipped": skipped, "since": since, "points": [round(v, 4) for v in ev["points"]],
                    "freq_mhz": [round(v, 6) for v in m["freq"]],
                    "dbm": [round(float(v), 3) for v in 10 * np.log10(mw)], "steps": steps,
                    "margin_ms": margin, "left_ms": left, "ready_ms": ready, "late": self.late,
                    "center_mhz": ev["header"][4], "step_mhz": ev["header"][5]}).encode()
            except ValueError:
                packet = None
            try:
                if packet:
                    self.udp.sendto(packet, ("127.0.0.1", self.monitor_port))
            except OSError:
                pass

    def baseline_event(self, ev, stamps, peer, t_trig, t_read, clock):
        """Baseline: RF off; the event only goes to the GUI."""
        number = ev["number"]
        if self.running:
            self.rf_off("baseline: no RF while the noise is measured")
        _, left, _ = self.margin(stamps, t_trig, None, number)
        self.awaiting_stamps = None if stamps else {"event": number, "t_trig": t_trig, "ready": None}
        skipped = number - self.last_event - 1 if self.last_event is not None else 0
        since = time.time() - self.last_event_t if self.last_event_t else None
        self.last_event, self.last_event_t = number, time.time()
        read = (t_read - t_trig) * 1e3
        self.say(f"{clock} TRIG from {peer}: BASELINE event {number}: RF off, nothing driven | read_ms={read:.3f}")
        if not (self.monitor and self.monitor_port):
            return
        try:
            packet = json.dumps({
                "event": number, "time": time.strftime("%H:%M:%S") + f".{int(time.time() * 1e3) % 1000:03d}",
                "file": "TCP", "how": "baseline", "done_s": ev["time_s"], "mode": self.mode_text(),
                "skipped": skipped, "since": since, "points": [float(v) for v in ev["points"]],
                "freq_mhz": [], "dbm": [], "steps": {"read": read}, "margin_ms": None, "left_ms": left,
                "ready_ms": None, "late": self.late, "center_mhz": ev["header"][4], "step_mhz": ev["header"][5]}).encode()
            self.udp.sendto(packet, ("127.0.0.1", self.monitor_port))
        except (ValueError, OSError):
            pass

    def event_stamps(self, stamps):
        """;<t_start>,<t_send>: report the margin of the event just driven."""
        waiting, self.awaiting_stamps = self.awaiting_stamps, None
        if waiting is None:
            return
        margin, left, ready = self.margin(stamps, waiting["t_trig"], waiting["ready"], waiting["event"])
        if margin is None and left is None and ready is None:
            return
        if margin is not None and margin < 0:
            self.late += 1
        self.say(f"{time.strftime('%H:%M:%S')} event {waiting['event']}:"
                 + (f" left_ms={left:.2f}" if left is not None else "")
                 + (f" ready_ms={ready:.2f}" if ready is not None else "")
                 + (f" margin_ms={margin:+.2f}" + (f" STARTED BEFORE RF READY ({self.late} so far)" if margin < 0
                                                    else "") if margin is not None else ""))
        if self.monitor and self.monitor_port:
            packet = json.dumps({"event": waiting["event"], "margin_ms": margin, "left_ms": left,
                                 "ready_ms": ready, "late": self.late}).encode()
            try:
                self.udp.sendto(packet, ("127.0.0.1", self.monitor_port))
            except OSError:
                pass

    def margin(self, stamps, t_arrived, ready_at, number):
        """(margin, left, ready) ms or None. left: last t_send to this t_start; ready: last t_send to its profile at
        the output; margin = left - ready (negative: acquisition began on the old profile)."""
        try:
            t_start, t_send = (float(v) for v in stamps.split(","))
        except ValueError:
            return None, None, None
        last, self.last_send = self.last_send, (number, t_send)
        left = ready = None
        follows = last is not None and number == last[0] + 1 and 0 <= t_start - last[1] < 10.0
        if follows:
            left = (t_start - last[1]) * 1e3
        diff = t_arrived - t_send
        jump = diff - min(self.clock_diffs) if self.clock_diffs else 0.0
        if abs(jump) > 10.0:  # LabVIEW restarted
            self.clock_diffs.clear()
            self.say(f"{time.strftime('%H:%M:%S')} LabVIEW's clock jumped by {-jump:+.0f} s"
                     " (restarted?): matching the clocks again over the next 5 events")
        self.clock_diffs.append(diff)
        if len(self.clock_diffs) < 5 or ready_at is None:
            return None, left, None
        offset = min(self.clock_diffs)
        if follows:
            ready = (ready_at - (last[1] + offset)) * 1e3
        return (t_start + offset - ready_at) * 1e3, left, ready

    @property
    def running(self):
        return self.run_id is not None

    def prepare(self, m, peer):
        """Profile -> drive and waveforms; Refused if it cannot be driven."""
        base = run_id = new_run_id("mxg")
        taken = {self.run_id}
        for extra in "bcdefghijklmnopqrstuvwxyz":
            if run_id not in taken and not (RECEIVED_DIR / f"{run_id}.csv").exists():
                break
            run_id = base + extra
        label = f"from_nmr/{run_id}.csv"
        profile, notes = to_profile(m["freq"], m["pow"], label, self.absolute)
        try:
            drive = profile_to_drive(profile, self.timing, self.setup, self.cal)
        except DriveError as e:
            raise Refused(str(e)) from e
        if self.fixed_cw is not None:
            drive = at_fixed_cw(drive, self.fixed_cw, self.cal)
        notes += drive.notes
        fm, am = build_waveforms(drive, self.cal)
        fields = run_fields(drive, self.timing, self.setup, self.cal, label, m["run_s"])
        fields["sender"] = peer
        return {"run_id": run_id, "drive": drive, "fm": fm, "am": am, "fields": fields, "notes": notes, "m": m,
                "peer": peer}

    def put_on(self, st):
        """Drive a prepared profile: (how, t_on)."""
        m, drive = st["m"], st["drive"]
        old_run, old_fields = self.run_id, self.fields
        caught = []
        if self.running:
            how = "reloaded"
            if abs(drive.cw_dbm - self.cw_dbm) < 1e-6:
                try:
                    with warnings.catch_warnings(record=True) as caught:
                        warnings.simplefilter("always")
                        done = self.mxg.update_waveforms(st["fm"], st["am"])
                    if done:
                        how = "updated in place"
                except Exception as e:
                    self.say(f"in-place update failed ({e}): reloading")
            if how == "reloaded":
                self.mxg.change_waveforms(st["fm"], st["am"], drive.cw_dbm, self.cal)
        else:
            self.mxg.configure_mxg(drive.cw_dbm, self.cal)
            self.mxg.start(st["fm"], st["am"])
            how = "RF switched on"
        t_on = now()
        self.count_mixed(caught)
        if how == "RF switched on":
            self.warm_up(st)
        run_id, fields = st["run_id"], st["fields"]
        self.cw_dbm = drive.cw_dbm
        self.run_id, self.fields = run_id, fields
        self.off_at = t_on + m["run_s"] if m["run_s"] else None
        self.on_since = t_on

        def records():
            save_received(RECEIVED_DIR / f"{run_id}.csv", m["freq"], m["pow"], st["peer"], st["notes"])
            if old_run is not None:
                log_event("off", old_run, **old_fields)
            log_event("on", run_id, **fields)
        self.records.append(records)
        return how, t_on

    def warm_up(self, st):
        """Rewrite the same pass once so the first in-place write (20-100 ms) is not paid at the next trigger."""
        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                self.mxg.update_waveforms(st["fm"], st["am"])
            if any("200015" in str(w.message) for w in caught) and self.mixed == 0:
                self.say("note: the card reports that a switch may mix old and new samples for one pass (~1.3 ms); "
                         "expected for in-place changes, counted from now on")
                self.mixed_noted = True
        except Exception as e:
            self.say(f"warm-up write failed ({e})")

    def count_mixed(self, caught):
        """Count DAQmx 200015 (one pass may mix old and new samples); show other warnings."""
        for w in caught:
            if "200015" in str(w.message):
                self.mixed += 1
                if self.mixed == 1 and not self.mixed_noted:
                    self.say("note: the card reports that a switch may mix old and new samples for one pass (~1.3 ms); "
                             "expected for in-place changes, counted from now on")
            else:
                self.say(f"warning: {w.message}")

    def describe(self, st):
        drive, m = st["drive"], st["m"]
        return (f"{len(drive.freq_mhz)} bins, pass {drive.pass_us / 1e3:.3f} ms, CW {drive.cw_dbm:.2f} dBm, "
                f"run {st['run_id']}" + (f", for {m['run_s']:g} s" if m["run_s"] else ", until the next profile"))

    def do_records(self):
        while self.records:
            try:
                self.records.pop(0)()
            except OSError as e:
                self.say(f"record not written: {e}")

    def tick(self):
        """RF off after event_run_s without events."""
        if self.running and self.off_at and now() >= self.off_at:
            self.rf_off(f"no new event for {self.event_run_s:g} s")

    def rf_off(self, why):
        run, fields, seconds = self.run_id, self.fields, now() - self.on_since
        self.mxg.stop()
        self.records.append(lambda: log_event("off", run, **fields))
        self.run_id = self.fields = self.off_at = self.cw_dbm = self.ready_at = None
        self.say(f"RF off ({why}), run {run} after {seconds:.1f} s")
        self.do_records()

    def shutdown(self):
        if self.running:
            self.rf_off("server stopped")


def connection(server, soc, peer, stop, say):
    """One LabVIEW connection: the event line, then maybe ;<t_start>,<t_send>."""
    rest = b""
    try:
        while not stop.is_set():
            line, rest, alive = read_line(soc, stop, rest)
            if line is None and not alive and rest.strip():
                line, rest = rest.decode("utf-8", errors="replace"), b""
            elif line is None:
                break
            text = line.strip()
            if text.startswith(";"):
                with server.lock:
                    server.event_stamps(text[1:])
            elif text.upper().startswith("TRIG,"):
                t_trig = now()
                with server.lock:
                    try:
                        server.event_trigger(text[5:], peer, t_trig)
                    except ModelFailed as e:
                        server.failed = str(e)
                        say(f"{time.strftime('%H:%M:%S')} MODEL FAILED: {e}. RF off, trigger server stopped")
                        try:
                            server.shutdown()
                        except Exception as e2:
                            say(f"RF off failed too: {e2}")
                    except Exception as e:
                        say(f"event failed: {e}")
                        try:
                            server.shutdown()
                        except Exception as e2:
                            say(f"RF off failed too: {e2}")
                    server.do_records()
            elif text:
                say(f"{time.strftime('%H:%M:%S')} from {peer}: not a TRIG, line ignored: {text[:50]}")
    finally:
        soc.close()


def serve(server, port, say=print, quit_event=None):
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("", port))
    listener.listen(4)
    listener.settimeout(0.5)  # Ctrl+C on Windows
    say(f"waiting on port {port} for {' or '.join(a + '*' for a in ALLOWED)} (Ctrl+C to stop)")
    stop = threading.Event()
    try:
        while (quit_event is None or not quit_event.is_set()) and not server.failed:
            with server.lock:
                server.tick()
            try:
                soc, (peer, _) = listener.accept()
            except socket.timeout:
                continue
            if not peer.startswith(ALLOWED):
                say(f"refused a connection from {peer}: not on the lab network")
                soc.close()
                continue
            threading.Thread(target=connection, args=(server, soc, peer, stop, say), daemon=True).start()
        say("stopped: the model failed" if server.failed else "stopped (asked by the GUI)")
    except KeyboardInterrupt:
        say("stopped")
    finally:
        stop.set()
        with server.lock:
            server.shutdown()
        listener.close()


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--port", type=int, default=PORT)
    p.add_argument("--bin-us", type=float, default=BIN_US, help=f"dwell per bin, us (default {BIN_US:g}; 0: 1/spacing)")
    p.add_argument("--offset", type=float, help="FM offset, kHz (default: the saved one, data/fm_offset.json)")
    p.add_argument("--absolute", action="store_true", help=f"drive the mW as sent, not scaled to a {PEAK_DBM:g} dBm peak")
    p.add_argument("--max-dbm", type=float, help="highest level allowed, dBm (default: max_dbm in rf_calibration.py)")
    p.add_argument("--fixed-cw", type=float, metavar="DBM",
                   help="keep the MXG at this level, every bin's level by the AM: profiles change without an RF mute")
    p.add_argument("--expert", action="store_true",
                   help=f"allow --max-dbm and --fixed-cw above {SAFE_MAX_DBM:g} dBm (up to {EXPERT_MAX_DBM:g}): only with "
                        "the tinySA protected by its pad")
    p.add_argument("--model", metavar="PTH", help="a trained model (model/power_model.py), for --mode model (needs "
                   "PyTorch)")
    p.add_argument("--mode", choices=list(NAMES), help="how LabVIEW's TRIG,<event> becomes a profile here (default: "
                   "model with --model, else random)")
    p.add_argument("--freq-mhz", type=float, default=CENTER_MHZ, help=f"single: the frequency; sine: the centre "
                   f"(default {CENTER_MHZ})")
    p.add_argument("--span-khz", type=float, default=100.0, help="sine, lines: the band, kHz (default 100)")
    p.add_argument("--order", choices=ORDERS, default="forward",
                   help="the order the bins are driven: forward (low to high frequency) or reverse")
    p.add_argument("--periods", type=float, default=2.0, help="sine: full periods across the band (default 2)")
    p.add_argument("--event-run-s", type=float, default=0.0,
                   help="RF off when no new event comes for this long, s (default 0: until the server stops)")
    p.add_argument("--monitor-port", type=int, default=MONITOR_PORT, help=f"TRIG,<event>: each event's results to "
                   f"the GUI on this computer (default {MONITOR_PORT}; 0: no)")
    p.add_argument("--no-monitor", action="store_true", help="TRIG,<event>: send no results at all (only drive)")
    p.add_argument("--save-event-io", action="store_true",
                   help=f"debug: write each event's model input and output, with the code path, to {EVENT_IO.name} "
                        "(after the RF changed; off by default)")
    p.add_argument("--dry-run", action="store_true", help="no hardware: check the link and the profiles")
    p.add_argument("--stop-on-stdin-close", action="store_true",
                   help="stop (RF off) when the input closes: how gui_run_power_profile.py stops the server it started")
    a = p.parse_args()
    quit_event = None
    servers = []
    if a.stop_on_stdin_close:
        quit_event = threading.Event()

        def watch_stdin():  # mode changes; EOF stops
            while True:
                line = sys.stdin.readline()
                if not line:
                    break
                try:
                    change = json.loads(line)
                except ValueError:
                    continue
                if not servers:
                    continue
                if "debug_io" in change:
                    with servers[0].lock:
                        servers[0].save_io = bool(change["debug_io"])
                    print(f"debug: each event's model input and output go to {EVENT_IO}" if servers[0].save_io
                          else "debug: model input and output no longer saved", flush=True)
                    continue
                if change.get("test") == "nan_profile":
                    with servers[0].lock:
                        if servers[0].mode["mode"] == "model":
                            servers[0].nan_test = True
                            print("NaN profile test: the next event's AI-inferred profile is made NaN, as a failing "
                                  "model's", flush=True)
                        else:
                            print("NaN profile test: needs the AI-inferred mode (Apply mode first)", flush=True)
                    continue
                with servers[0].lock:
                    problem = servers[0].set_mode(change)
                    if "monitor" in change:
                        print("monitor " + ("on: each event's results go to the GUIs" if servers[0].monitor else
                                            "off: no results sent, the server only drives"), flush=True)
                    if "run_s" in change:
                        r = servers[0].event_run_s
                        print(f"RF off {r:g} s after the last event" if r else "RF on until stopped, after the last event",
                              flush=True)
                    if set(change) - {"monitor", "run_s"}:
                        print(f"mode not changed: {problem}" if problem else
                              f"profile mode from the next event: {servers[0].mode_text()}", flush=True)
            quit_event.set()
        threading.Thread(target=watch_stdin, daemon=True).start()

    if os.name == "nt":  # 1 ms timer
        ctypes.windll.winmm.timeBeginPeriod(1)
        try:  # above normal priority
            ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x8000)
        except Exception as e:
            print(f"priority not raised: {e}")
    setup, cal = load_calibration()
    if a.offset is not None:
        cal = replace(cal, fm_offset_khz=a.offset, fm_offset_from="--offset")
    if a.max_dbm is not None:
        setup = replace(setup, max_dbm=a.max_dbm)
    top = EXPERT_MAX_DBM if a.expert else SAFE_MAX_DBM
    for name, v in (("--max-dbm", setup.max_dbm), ("--fixed-cw", a.fixed_cw)):
        if v is not None and v > top:
            p.error(f"{name} {v:g} is above {top:g} dBm" + ("" if a.expert else ": above that needs --expert (Expert "
                                                                        "in the GUI), with the tinySA protected by its pad"))
    if a.fixed_cw is not None and a.fixed_cw > setup.max_dbm:
        p.error(f"--fixed-cw {a.fixed_cw:g} is above the {setup.max_dbm:g} dBm limit (--max-dbm)")
    timing = BinTiming(bin_us=a.bin_us or None)
    print(f"FM offset {cal.fm_offset_khz:+.2f} kHz ({cal.fm_offset_from}), bin dwell "
          + (f"{a.bin_us:g} us" if a.bin_us else "1/spacing")
          + (", powers as sent" if a.absolute else f", strongest bin at {PEAK_DBM:g} dBm")
          + f", nothing above {setup.max_dbm:g} dBm"
          + (f", MXG fixed at {a.fixed_cw:g} dBm (levels by AM)" if a.fixed_cw is not None else ""))
    mxg_cm = None if a.dry_run else MxgDriver(setup)
    def server(mxg):
        srv = ProfileServer(mxg, setup, cal, timing, a.absolute, a.fixed_cw)
        srv.monitor_port, srv.monitor = a.monitor_port, not a.no_monitor
        srv.event_run_s = a.event_run_s or None
        if a.model:
            srv.load_model(a.model)
        problem = srv.set_mode({"mode": a.mode or ("model" if a.model else "random"), "freq_mhz": a.freq_mhz,
                                "span_khz": a.span_khz, "periods": a.periods, "order": a.order})
        if problem:
            raise SystemExit(f"--mode: {problem}")
        print(f"LabVIEW's events (TRIG,<event>): {srv.mode_text()}")
        srv.save_io = a.save_event_io
        if srv.save_io:
            print(f"debug: each event's model input and output go to {EVENT_IO}")
        servers.append(srv)
        return srv
    if a.dry_run:
        serve(server(DryRunMxg(setup, print)), a.port, quit_event=quit_event)
    else:
        with mxg_cm as mxg:
            serve(server(mxg), a.port, quit_event=quit_event)
    if servers and servers[0].failed:
        raise SystemExit(3)


if __name__ == "__main__":
    main()
