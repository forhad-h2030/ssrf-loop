#!/usr/bin/env python3
"""TCP server next to the MXG: the NMR computer sends a power profile, this drives it on the MXG with FM/AM from the NI
card (the same path as run_power_profile.py and the GUI), and answers. The AM/FM counterpart of gen_send_list.py.
    python tcp_run_power_profile.py              # serve on port 11111, drive the MXG
    python tcp_run_power_profile.py --dry-run    # no hardware: check the link and the profiles, nothing is driven
    python tcp_run_power_profile.py --absolute --max-dbm 1 --fixed-cw 1   # random test profiles, fastest changes

One message = lines, then a line EOT (the format of gen_send_list.py), read and answered with PyComm.Tcp:
    SOUR:LIST:FREQ 32.6476,32.6503,...    frequencies, MHz
    SOUR:LIST:POW 0.0068,0.0082,...       powers, mW (0 = no power at that frequency, the bin is left out)
    SOUR:LIST:DWEL 0.0013                 optional, not used: the bin timing is set here (--bin-us)
    RUN:SEC 10                            optional: RF on for this long, then off. Without it: until the next profile or STOP
    FINISHED?                             optional, with RUN:SEC: the answer comes when RF goes off, not at once
    EOT
Other messages: STOP (RF off), STATUS? (what is playing). Each one ends with EOT.

Triggered mode (the NMR program says when each event is done, the profile is already waiting here):
    ARM                                   in a profile message: hold it ready, do not play it yet
    PLAYED?                               with ARM: the answer comes when a trigger has put it on, not at once
    TRIG 1217 2.63                        one line, no EOT, no answer: play the held profile now. Both numbers are
                                          optional: the event number, and LabVIEW's own time in ms up to sending
                                          the trigger; both go back in the PLAYED answer. The NMR LabVIEW program
                                          sends it after SaveData.vi, on its own connection (one per event is fine).
    PING                                  one line, no EOT: answered at once with "PONG <this computer's clock, s>",
                                          for the client to work out the difference between the two clocks.
LabVIEW may send the event itself, to be made into a profile here (--mode):
    TRIG,<event numbers>                  one line, no EOT, no answer: SaveData.vi's numbers (header, then points).
    TRIG,<event numbers>;<t_start>,<t_send>  the same, with LabVIEW's clock (High Resolution Relative Seconds) at
                                          the start of this event's acquisition and just before sending: the server
                                          then reports each event's margin (acquisition start - RF ready). The
                                          ;<t_start>,<t_send> part may also come after the line end (LabVIEW's
                                          Array To Spreadsheet String ends with one), with or without its own.
                                          Its profile is made at once and played: by the model (--mode model, with
                                          --model power_model.pth, model/power_model.py), or random, single, sine
                                          (profile_modes.py), never above the level (--fixed-cw, else --max-dbm).
                                          Its results (points, profile, step times) go by UDP, after the RF has
                                          changed: to this computer's GUI (--monitor-port) and to the NMR GUI
                                          (nmr_gui.py) on the computer that sent it (--gui-port).
    With --stop-on-stdin-close, a JSON line on the input changes the mode from the next event (the GUI's Apply):
        {"mode": "sine", "freq_mhz": 32.68, "span_khz": 100, "periods": 2}
        {"monitor": false}                    the results are no longer sent anywhere: the server only plays
The PLAYED answer ends with the times: "| trig_pc=<s> on_pc=<s> lv_ms=<ms>" (this computer's clock, perf_counter,
when the trigger arrived and when the card had the new profile).
The profile is prepared when it arrives (waveforms built), so a trigger only writes it into the card. A trigger with
nothing held is counted as missed and changes nothing. A new ARM replaces a held profile that was not played yet.
A client may send one message per connection, or keep its connection open and send message after message (faster).

The answer is one line, then EOT:
    OK playing 20 bins, pass 1.325 ms, CW 1.00 dBm, run 20261209_101500_mxg, ..., updated in place, RF on it 2.1 ms after the message
    FINISHED run 20261209_101500_mxg, RF on 10.0 s
    ERR bin 7: 32.9100 MHz is outside 32.68 MHz +/- 200 kHz            (nothing changed: what was playing goes on)

The profile repeats until it is replaced, stopped, or RUN:SEC runs out. A new profile with the same number of card samples
and the same CW level is written into the running card buffer: no stop, no RF mute, it takes over within about one pass
("updated in place"). Otherwise the card is reloaded with RF muted for about 0.1 s ("reloaded").
--fixed-cw DBM keeps the MXG at one level and makes every bin's level with the AM alone, so the CW never changes and
every profile can be updated in place (bins must lie within the AM's range below DBM, about 18.6 dB).
Powers are scaled so the strongest bin goes out at PEAK_DBM (as gen_send_list.py does), unless --absolute. Bins more
than MIN_DB below the strongest are left out (the AM cannot go deeper).
Every profile received is saved in data/from_nmr/<run id>.csv and logged in the run log (after the answer is sent).
Only computers on the lab network (ALLOWED) are answered. Do not run the GUI at the same time: one program drives the MXG.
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

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # the repository root: PyComm, lab_settings
try:
    import lab_settings as lab  # this lab's addresses (not in git)
except ImportError:
    import lab_settings_example as lab
from PyComm.Tcp import ReceiveLineStop, SendLines  # noqa: E402
from mxg_driver import MxgDriver
from rf_calibration import load_calibration
from rf_profile import ROUNDING_DB, BinTiming, DriveError, Profile, build_waveforms, profile_to_drive
from run_log import DATA_DIR, log_event, new_run_id, run_fields
from profile_modes import (CENTER_MHZ, NAMES, ORDERS, band_problem, describe, lines_profile, random_profile,
                           sine_profile, single_profile)

PORT = 11111
ALLOWED = lab.ALLOWED  # address starts answered: the lab network, and this computer (tests)
PEAK_DBM = -9.0  # the strongest bin goes out at this level; the rest keep their ratio to it. --absolute: mW as sent
MIN_DB = -18.0  # bins more than this below the strongest are left out: the AM reaches about -18.6 dB
SAFE_MAX_DBM = 3.0  # above this only with --expert: the tinySA needs its pad (20 dB or more) in front
EXPERT_MAX_DBM = 10.0  # never above this, even with --expert
HEADER_NUMBERS = 27  # numbers before the points in each event (the 7th of them is the number of points)
LABVIEW_EPOCH_S = 2082844800  # 1904-01-01 to 1970-01-01: LabVIEW's times count from 1904
GUI_PORT = 11113  # TRIG,<event>: each event's results go to nmr_gui.py on the sending computer, on this UDP port
MONITOR_PORT = 11114  # ... and to gui_run_power_profile.py on this computer, on this UDP port
BIN_US = 51.0  # dwell per bin (plus the 15 us step): 66.25 us per bin, the production setting
RECEIVED_DIR = DATA_DIR / "from_nmr"
now = time.perf_counter  # fine-grained clock (time.monotonic ticks only every 15.6 ms on Windows)


class Refused(ValueError):
    """A message that cannot be played; the answer says why and nothing changes."""


def parse(msg):
    """The message's lines -> dict. Unknown lines are refused, so a typo is not silently ignored."""
    out = {"freq": None, "pow": None, "run_s": None, "finished": False, "stop": False, "status": False,
           "arm": False, "played": False}
    for line in msg.splitlines():
        cmd, _, arg = line.strip().partition(" ")
        cmd = cmd.upper()
        if not cmd:
            continue
        try:
            if cmd == "SOUR:LIST:FREQ":
                out["freq"] = [float(v) for v in arg.split(",") if v.strip()]
            elif cmd == "SOUR:LIST:POW":
                out["pow"] = [float(v) for v in arg.split(",") if v.strip()]
            elif cmd == "RUN:SEC":
                out["run_s"] = float(arg)
            elif cmd in ("SOUR:LIST:DWEL", "SOUR:FREQ:MODE"):
                pass  # accepted for gen_send_list.py clients; the timing is set here
            elif cmd == "FINISHED?":
                out["finished"] = True
            elif cmd == "STOP":
                out["stop"] = True
            elif cmd == "STATUS?":
                out["status"] = True
            elif cmd == "ARM":
                out["arm"] = True
            elif cmd == "PLAYED?":
                out["played"] = True
            else:
                raise Refused(f"unknown line '{line.strip()[:40]}'")
        except ValueError as e:
            if isinstance(e, Refused):
                raise
            raise Refused(f"not a number in '{line.strip()[:40]}'") from e
    return out


def to_profile(freq_mhz, power_mw, label, absolute):
    """Received lists -> Profile (dBm). Returns (profile, notes)."""
    if not freq_mhz or not power_mw:
        raise Refused("need SOUR:LIST:FREQ and SOUR:LIST:POW")
    if len(freq_mhz) != len(power_mw):
        raise Refused(f"{len(freq_mhz)} frequencies but {len(power_mw)} powers")
    f, p = np.array(freq_mhz), np.array(power_mw)
    if not (np.all(np.isfinite(f)) and np.all(np.isfinite(p))):
        raise Refused("a frequency or power is not a finite number")
    if np.any(p < 0):
        raise Refused(f"bin {int(np.argmax(p < 0)) + 1}: {p[p < 0][0]:g} mW is not a power")
    if p.max() <= 0:
        raise Refused("all powers are 0 mW, nothing to play")
    notes = []
    keep = p >= p.max() * 10 ** (MIN_DB / 10)
    if not keep.all():
        notes.append(f"{(~keep).sum()} of {len(p)} bins left out (0 mW or more than {-MIN_DB:g} dB below the strongest)")
    dbm = 10 * np.log10(p[keep])
    if not absolute:
        dbm = dbm - dbm.max() + PEAK_DBM
    return Profile(label, f[keep], dbm, np.ones(keep.sum())), notes


def at_fixed_cw(drive, cw_dbm, calibration):
    """The same drive with the MXG at cw_dbm and every bin's level made by the AM alone (from the measured AM curve)."""
    rel = drive.power_dbm - cw_dbm
    floor = calibration.am_curve_db[0]
    if rel.max() > ROUNDING_DB:
        raise Refused(f"a bin ({drive.power_dbm.max():.2f} dBm) is above the fixed CW level {cw_dbm:g} dBm")
    if rel.min() < floor:
        raise Refused(f"a bin ({drive.power_dbm.min():.2f} dBm) is more than {-floor:.1f} dB below the fixed CW level "
                      f"{cw_dbm:g} dBm: deeper than the AM can go")
    rel = np.minimum(rel, 0.0)  # a bin at the CW level (only rounded above it) plays at it
    am = np.interp(rel, calibration.am_curve_db, calibration.am_curve_volts)
    return replace(drive, am_volts=am, cw_dbm=float(cw_dbm))


def event_from_numbers(text):
    """LabVIEW's TRIG,<numbers> -> {number, time_s, header, points}; None if the numbers are not one whole event.
    SaveData.vi's array lacks the first 2 header numbers of the QCV file: they are filled with nan."""
    try:
        n = [float(x) for x in text.split(",") if x.strip()]
    except ValueError:
        return None
    if len(n) > HEADER_NUMBERS - 2 and len(n) == HEADER_NUMBERS - 2 + int(n[4]):
        n = [float("nan")] * 2 + n
    if len(n) <= HEADER_NUMBERS or len(n) != HEADER_NUMBERS + int(n[6]):
        return None
    return {"number": int(n[7]), "time_s": n[2] * 1e5 + n[3] - LABVIEW_EPOCH_S, "header": n[:HEADER_NUMBERS],
            "points": n[HEADER_NUMBERS:]}


def save_received(path, freq_mhz, power_mw, peer, notes):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as out:
        out.write("freq_mhz,power_mw\n")
        out.write(f"# received from {peer} at {time.strftime('%Y-%m-%d %H:%M:%S')}, as sent (before scaling)"
                  + "".join(f"; {n}" for n in notes) + "\n")
        for fm, pw in zip(freq_mhz, power_mw):
            out.write(f"{fm:.6f},{pw:.6g}\n")


def answer(soc, text, say=print):
    """One line + EOT; the client may already be gone."""
    try:
        SendLines(soc, [text])
        say(f"answer: {text}")
    except OSError as e:
        say(f"answer not sent ({e}): {text}")


class DryRunMxg:
    """Stands in for MxgDriver with --dry-run: says what it would do."""

    def __init__(self, setup, say):
        self.setup, self.say, self.samples = setup, say, 0
        self.queue_s = 4095 / setup.rate_hz  # as the PCIe-6321's output memory would hold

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

    def stop(self):
        self.say("[dry run] RF off, card at 0 V")


class ProfileServer:
    def __init__(self, mxg, setup, calibration, timing, absolute=False, fixed_cw=None, say=print):
        self.mxg, self.setup, self.cal, self.timing = mxg, setup, calibration, timing
        self.absolute, self.fixed_cw, self.say = absolute, fixed_cw, say
        self.run_id = self.fields = self.off_at = self.waiting = None
        self.on_since = None
        self.cw_dbm = None  # the MXG level now
        self.records = []  # bookkeeping to do after the answer has gone out
        self.lock = threading.Lock()  # one message (or tick) at a time touches the hardware
        self.armed = None  # a prepared profile waiting for TRIG
        self.triggers = self.missed = self.mixed = 0
        self.last_trig = None  # perf_counter of the last TRIG: how soon after it the next profile was armed
        self.mixed_noted = False
        self.model = self.model_name = None  # --model: set by load_model()
        self.gui_port, self.monitor_port = GUI_PORT, MONITOR_PORT
        self.monitor = True  # off: no results are sent (the GUI's monitor switch)
        self.event_run_s = None  # TRIG,<event>: RF off this long after the last event; None: until STOP
        self.clock_diffs = deque(maxlen=300)  # arrival (here) - t_send (LabVIEW): the smallest is the clock difference
        self.ready_at = None  # when the last profile played was wholly at the card's output (here, perf_counter)
        self.late = 0  # events whose acquisition started before the profile before them was ready
        self.awaiting_stamps = None  # the last event played, if its ;<t_start>,<t_send> may still follow its line
        self.gui = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)  # results to nmr_gui.py, after the RF changed
        self.last_event = self.last_event_t = None
        self.mode = {"mode": "random", "freq_mhz": CENTER_MHZ, "span_khz": 100.0, "periods": 2.0, "order": "forward"}  # TRIG,<event>
        self.rng = np.random.default_rng()

    @property
    def level(self):
        """The top power of every profile made here: the MXG's fixed level, or the limit."""
        return self.fixed_cw if self.fixed_cw is not None else self.setup.max_dbm

    def mode_text(self):
        m = self.mode
        if m["mode"] == "model":
            text = f"AI-inferred power profile ({self.model_name}), up to {self.level:g} dBm"
        else:
            text = describe(m["mode"], m["freq_mhz"], self.level, m["span_khz"], m["periods"])
        return text + (", played in reverse (high to low)" if m["order"] == "reverse" else "")

    def set_mode(self, change):
        """A mode change (the GUI's Apply): used from the next event. Returns what was refused, or None."""
        if "monitor" in change:
            self.monitor = bool(change["monitor"])
        if "run_s" in change:
            self.event_run_s = float(change["run_s"]) or None
            if self.running and self.off_at and self.event_run_s is None:
                self.off_at = None  # now: until STOP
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
        return None

    def make_profile(self, points):
        """The bins in the order the card plays them: low to high frequency, or reversed (order)."""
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
        """--model: the trained model (a .pth file, copied here by hand). Needs PyTorch on this computer."""
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "model"))
        import power_model
        self.power_model = power_model
        self.model = power_model.load(path)
        self.model_name = Path(path).name
        self.model_points = self.model.net[0].in_features
        freq, mw = power_model.predict(self.model, np.zeros(self.model_points))  # the first prediction is slower
        self.say(f"model {self.model_name}: {self.model_points} points in, {len(freq)} bins out, up to {self.level:g} dBm")

    def event_trigger(self, text, peer, t_trig):
        """TRIG,<event>: its profile is made by the mode (the model, or random, single, sine) and played at once.
        No answer; the NMR GUI hears of it. With ;<t_start>,<t_send> the margin is worked out too."""
        text, _, stamps = text.partition(";")
        ev = event_from_numbers(text)
        clock = time.strftime("%H:%M:%S")
        if ev is None:
            self.say(f"{clock} TRIG from {peer}: the numbers are not one whole event, RF unchanged")
            return
        t_read = now()
        number = ev["number"]
        if self.mode["mode"] == "model" and len(ev["points"]) != self.model_points:
            self.say(f"{clock} TRIG from {peer}: event {number} has {len(ev['points'])} points, the model takes "
                     f"{self.model_points}: RF unchanged")
            return
        freq, mw = self.make_profile(ev["points"])
        t_pred = now()
        m = {"freq": [float(v) for v in freq], "pow": [float(v) for v in mw], "run_s": self.event_run_s, "finished": False,
             "stop": False, "status": False, "arm": False, "played": False}
        steps = {"read": (t_read - t_trig) * 1e3, "make": (t_pred - t_read) * 1e3, "network": None, "build": None,
                 "rf": None, "back": None, "total": None}
        try:
            st = self.prepare(m, peer)
            t_built = now()
            how, t_on = self.put_on(st)
            steps.update(build=(t_built - t_pred) * 1e3, rf=(t_on - t_built) * 1e3, total=(t_on - t_trig) * 1e3)
            margin = self.margin(stamps, t_trig, self.ready_at)  # this acquisition against the profile before it
            self.awaiting_stamps = None if stamps else {"event": number, "t_trig": t_trig, "ready": self.ready_at,
                                                        "peer": peer}
            self.ready_at = t_on + getattr(self.mxg, "queue_s", 0.0) + st["drive"].pass_us / 1e6
            if margin is not None and margin < 0:
                self.late += 1
            self.say(f"{clock} TRIG from {peer}: PLAYED event {number}: {self.describe(st)}, {how}, RF on it "
                     f"{steps['total']:.1f} ms after the trigger | read_ms={steps['read']:.3f} "
                     f"make_ms={steps['make']:.3f} build_ms={steps['build']:.3f} card_ms={steps['rf']:.3f} "
                     f"total_ms={steps['total']:.3f} mode={self.mode['mode']}"
                     + (f" margin_ms={margin:+.2f}" + (f" STARTED BEFORE RF READY ({self.late} so far)" if margin < 0
                                                       else "") if margin is not None else ""))
            how = {"updated in place": "in place", "RF switched on": "RF on"}.get(how, how)
        except Refused as e:
            how, margin = "refused", None
            self.say(f"{clock} TRIG from {peer}: event {number} refused: {e}")
        skipped = number - self.last_event - 1 if self.last_event is not None else 0
        since = time.time() - self.last_event_t if self.last_event_t else None
        self.last_event, self.last_event_t = number, time.time()
        targets = [(peer, self.gui_port)] if self.gui_port else []
        targets += [("127.0.0.1", self.monitor_port)] if self.monitor_port else []
        if self.monitor and targets:  # after the RF changed: outside the timed part
            try:
                packet = json.dumps({
                    "event": number, "time": time.strftime("%H:%M:%S") + f".{int(time.time() * 1e3) % 1000:03d}",
                    "file": "TCP", "how": how, "done_s": ev["time_s"], "mode": self.mode_text(),
                    "skipped": skipped, "since": since, "points": [round(v, 4) for v in ev["points"]],
                    "freq_mhz": [round(v, 6) for v in m["freq"]],
                    "dbm": [round(float(v), 3) for v in 10 * np.log10(mw)], "steps": steps,
                    "margin_ms": margin, "late": self.late,
                    "center_mhz": ev["header"][4], "step_mhz": ev["header"][5]}).encode()
            except ValueError:
                packet = None
            for target in targets if packet else []:
                try:
                    self.gui.sendto(packet, target)
                except OSError:
                    pass

    def event_stamps(self, stamps):
        """;<t_start>,<t_send> after the event's line (LabVIEW sends the numbers' line end first): the margin of the
        event just played, reported on a line and to the GUIs of its own."""
        waiting, self.awaiting_stamps = self.awaiting_stamps, None
        if waiting is None:
            return
        margin = self.margin(stamps, waiting["t_trig"], waiting["ready"])
        if margin is None:
            return
        if margin < 0:
            self.late += 1
        self.say(f"{time.strftime('%H:%M:%S')} event {waiting['event']}: margin_ms={margin:+.2f}"
                 + (f" STARTED BEFORE RF READY ({self.late} so far)" if margin < 0 else ""))
        targets = [(waiting["peer"], self.gui_port)] if self.gui_port else []
        targets += [("127.0.0.1", self.monitor_port)] if self.monitor_port else []
        packet = json.dumps({"event": waiting["event"], "margin_ms": margin, "late": self.late}).encode()
        for target in targets if self.monitor else []:
            try:
                self.gui.sendto(packet, target)
            except OSError:
                pass

    def margin(self, stamps, t_arrived, ready_at):
        """ms from the moment the last profile was wholly at the card's output to the start of this event's acquisition
        (LabVIEW's t_start on this computer's clock). Negative: the acquisition began on the old profile. None without
        stamps, before 5 events have matched the clocks, or with no profile playing before this event."""
        try:
            t_start, t_send = (float(v) for v in stamps.split(","))
        except ValueError:
            return None
        diff = t_arrived - t_send  # = clock difference + network time; the smallest is the closest
        jump = diff - min(self.clock_diffs) if self.clock_diffs else 0.0
        if abs(jump) > 10.0:  # LabVIEW restarted: its clock starts anew
            self.clock_diffs.clear()
            self.say(f"{time.strftime('%H:%M:%S')} LabVIEW's clock jumped by {-jump:+.0f} s"
                     " (restarted?): matching the clocks again over the next 5 events")
        self.clock_diffs.append(diff)
        if len(self.clock_diffs) < 5 or ready_at is None:
            return None
        return (t_start + min(self.clock_diffs) - ready_at) * 1e3

    @property
    def running(self):
        return self.run_id is not None

    def handle(self, msg, peer, soc, t_msg, in_ms):
        """One message. Returns the answer, or None when the answer comes later (FINISHED?)."""
        try:
            m = parse(msg)
            if m["status"]:
                return self.status()
            if m["stop"]:
                if not self.running:
                    return "OK RF was off"
                run = self.run_id
                self.rf_off("STOP")
                return f"OK RF off, run {run} stopped"
            if m["played"] and not m["arm"]:
                raise Refused("PLAYED? needs ARM")
            if m["arm"] and m["finished"]:
                raise Refused("FINISHED? cannot go with ARM: use PLAYED?")
            if m["finished"] and not m["run_s"]:
                raise Refused("FINISHED? needs RUN:SEC: without it RF stays on until the next profile or STOP")
            if m["run_s"] is not None and not 0 < m["run_s"] <= 24 * 3600:
                raise Refused(f"RUN:SEC {m['run_s']:g} must be above 0 and at most a day")
            if m["arm"]:
                return self.arm(m, peer, soc)
            return self.play(m, peer, soc, t_msg, in_ms)
        except Refused as e:
            return f"ERR {e}"

    def prepare(self, m, peer):
        """The message's profile -> everything needed to put it on (waveforms built). Refused if it cannot be played."""
        base = run_id = new_run_id("mxg")
        taken = {self.run_id, self.armed["run_id"] if self.armed else None}
        for extra in "bcdefghijklmnopqrstuvwxyz":  # more than one profile in the same second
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
                "peer": peer, "waiter": None}

    def put_on(self, st):
        """Switch the RF to a prepared profile. Returns (how, time it was on)."""
        m, drive = st["m"], st["drive"]
        old_run, old_fields = self.run_id, self.fields
        caught = []
        if self.running:
            self.finish_waiting("FINISHED replaced by a new profile")
            how = "reloaded"
            if abs(drive.cw_dbm - self.cw_dbm) < 1e-6:
                try:
                    with warnings.catch_warnings(record=True) as caught:  # DAQmx 200015: see count_mixed
                        warnings.simplefilter("always")
                        done = self.mxg.update_waveforms(st["fm"], st["am"])
                    if done:
                        how = "updated in place"
                except Exception as e:  # the card refused: reload instead
                    self.say(f"in-place update failed ({e}): reloading")
            if how == "reloaded":
                self.mxg.change_waveforms(st["fm"], st["am"], drive.cw_dbm, self.cal)
        else:
            self.mxg.configure_mxg(drive.cw_dbm, self.cal)
            self.mxg.start(st["fm"], st["am"])
            how = "RF switched on"
        t_on = now()
        self.count_mixed(caught)  # after t_on: printing a note must not count as switching time
        if how == "RF switched on":
            self.warm_up(st)
        run_id, fields = st["run_id"], st["fields"]
        self.cw_dbm = drive.cw_dbm
        self.run_id, self.fields = run_id, fields
        self.off_at = t_on + m["run_s"] if m["run_s"] else None
        self.on_since = t_on

        def records():  # after the answer: they cost a few ms of file writing
            save_received(RECEIVED_DIR / f"{run_id}.csv", m["freq"], m["pow"], st["peer"], st["notes"])
            if old_run is not None:
                log_event("off", old_run, **old_fields)
            log_event("on", run_id, **fields)
        self.records.append(records)
        return how, t_on

    def warm_up(self, st):
        """Right after RF on: write the same pass once more into the running buffer. The output does not change, but the
        first in-place write (driver set-up, the first 200015 warning) is paid now, not at the next trigger, which
        otherwise took 20-100 ms instead of 1-5 ms."""
        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                self.mxg.update_waveforms(st["fm"], st["am"])
            if any("200015" in str(w.message) for w in caught) and self.mixed == 0:
                self.say("note: the card reports that a switch may mix old and new samples for one pass (~1.3 ms); "
                         "expected for in-place changes, counted from now on (STATUS?)")
                self.mixed_noted = True
        except Exception as e:  # only a warm-up: the next profile reloads instead if the card refuses
            self.say(f"warm-up write failed ({e})")

    def count_mixed(self, caught):
        """DAQmx warning 200015: while the new pass was written into the running buffer, the card may have played one
        pass mixing old and new samples (about 1.3 ms). Expected when changing without an RF mute: counted, not printed
        (STATUS? shows the count). Other warnings are shown."""
        for w in caught:
            if "200015" in str(w.message):
                self.mixed += 1
                if self.mixed == 1 and not self.mixed_noted:
                    self.say("note: the card reports that a switch may mix old and new samples for one pass (~1.3 ms); "
                             "expected for in-place changes, counted from now on (STATUS?)")
            else:
                self.say(f"warning: {w.message}")

    def describe(self, st):
        drive, m = st["drive"], st["m"]
        return (f"{len(drive.freq_mhz)} bins, pass {drive.pass_us / 1e3:.3f} ms, CW {drive.cw_dbm:.2f} dBm, "
                f"run {st['run_id']}" + (f", for {m['run_s']:g} s" if m["run_s"] else ", until the next profile or STOP"))

    def play(self, m, peer, soc, t_msg, in_ms):
        t_build = now()
        st = self.prepare(m, peer)
        t_built = now()
        how, t_on = self.put_on(st)
        text = (f"playing {self.describe(st)}, message in {in_ms:.1f} ms, {how}, "
                f"RF on it {(t_on - t_msg) * 1e3:.1f} ms after the message"
                f" | msg_pc={t_msg:.6f} build_ms={(t_built - t_build) * 1e3:.3f} card_ms={(t_on - t_built) * 1e3:.3f}"
                f" on_pc={t_on:.6f}")  # step times for the sender
        if m["finished"]:
            self.waiting = soc
            self.say(text + "".join(f"\n  note: {n}" for n in st["notes"]))
            return None
        return "OK " + text + "".join(f"; note: {n}" for n in st["notes"])

    def arm(self, m, peer, soc):
        """Hold the profile, prepared, for the next TRIG. With PLAYED? the answer comes when it is put on."""
        st = self.prepare(m, peer)
        if self.armed is not None:
            self.answer_armed("REPLACED by a newer profile before a trigger came")
        self.armed = st
        st["armed_pc"] = now()
        notes = "".join(f"; note: {n}" for n in st["notes"])
        if m["played"]:
            st["waiter"] = soc
            return None
        return f"OK armed {self.describe(st)}, waiting for TRIG{notes}"

    def answer_armed(self, text):
        if self.armed is not None and self.armed["waiter"] is not None:
            answer(self.armed["waiter"], text, lambda s: None)
            self.armed["waiter"] = None

    def trigger(self, event, peer, t_trig, lv_ms=""):
        """TRIG: put the held profile on now. No answer to the trigger; the ARM ... PLAYED? sender hears of it."""
        self.triggers += 1
        if self.armed is None:
            self.missed += 1
            self.say(f"{time.strftime('%H:%M:%S')} TRIG{' ' + event if event else ''} from {peer}: nothing armed, "
                     f"RF unchanged ({self.missed} missed of {self.triggers})")
            return
        st, self.armed = self.armed, None
        prev, self.last_trig = self.last_trig, t_trig
        how, t_on = self.put_on(st)
        text = (f"PLAYED event {event or '?'}: {self.describe(st)}, {how}, "
                f"RF on it {(t_on - t_trig) * 1e3:.1f} ms after the trigger"
                f" | trig_pc={t_trig:.6f} on_pc={t_on:.6f}" + (f" lv_ms={lv_ms}" if lv_ms else "")
                + f" margin_ms={(t_trig - st['armed_pc']) * 1e3:.1f}"  # armed this long before its trigger
                + (f" ready_ms={(st['armed_pc'] - prev) * 1e3:.1f}" if prev is not None and st["armed_pc"] > prev else ""))
        if st["waiter"] is not None:
            answer(st["waiter"], text, lambda s: None)
        self.say(f"{time.strftime('%H:%M:%S')} TRIG from {peer}: {text}")

    def do_records(self):
        while self.records:
            try:
                self.records.pop(0)()
            except OSError as e:
                self.say(f"record not written: {e}")

    def status(self):
        trig = (f"; triggers {self.triggers}, missed {self.missed}, mixed passes {self.mixed}, "
                + ("a profile armed" if self.armed else "nothing armed")) if self.triggers or self.armed else ""
        if not self.running:
            return "OK RF off" + trig
        f = self.fields
        left = f", {self.off_at - now():.0f} s left" if self.off_at else ", until the next profile or STOP"
        return (f"OK playing run {self.run_id}: {f['bins']} bins, pass {f['pass_us'] / 1e3:.3f} ms, "
                f"CW {f['cw_dbm']:.2f} dBm, on {now() - self.on_since:.0f} s{left}{trig}")

    def tick(self):
        """Called about once a second: RF off when RUN:SEC has run out."""
        if self.running and self.off_at and now() >= self.off_at:
            self.rf_off(f"no new event for {self.event_run_s:g} s" if self.event_run_s else "RUN:SEC done")

    def rf_off(self, why):
        run, fields, seconds = self.run_id, self.fields, now() - self.on_since
        self.mxg.stop()
        self.records.append(lambda: log_event("off", run, **fields))
        self.run_id = self.fields = self.off_at = self.cw_dbm = self.ready_at = None
        self.say(f"RF off ({why}), run {run} after {seconds:.1f} s")
        self.finish_waiting(f"FINISHED run {run}, RF on {seconds:.1f} s")
        self.do_records()

    def finish_waiting(self, text):
        """Answer a client waiting for FINISHED. Its connection stays open: it may send more."""
        if self.waiting is not None:
            answer(self.waiting, text, self.say)
            self.waiting = None

    def shutdown(self):
        self.answer_armed("REPLACED: the server stopped")
        self.armed = None
        if self.running:
            self.rf_off("server stopped")


def connection(server, soc, peer, stop, say):
    """One client: read messages (lines up to EOT, with PyComm) until it hangs up, answer each one."""
    soc.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)  # every line and answer goes out at once
    rest, lines, t_first = b"", [], None
    try:
        while not stop.is_set():
            line, rest, alive = ReceiveLineStop(soc, stop, rest)  # checks stop every second
            if line is None and not alive and (rest.strip().upper().startswith(b"TRIG,") or rest.strip().startswith(b";")):
                line, rest = rest.decode("utf-8", errors="replace"), b""  # LabVIEW closed without a line end
            elif line is None:
                break  # the client hung up (or the server stops)
            if not lines and line.strip().startswith(";"):  # the times after an event's line: its margin
                with server.lock:
                    server.event_stamps(line.strip()[1:])
                continue
            if not lines and line.strip().upper() == "PING":  # clock check: answered at once, outside the lock
                answer(soc, f"PONG {now():.6f}", lambda s: None)
                continue
            if not lines and line.strip().upper().startswith("TRIG,"):  # LabVIEW's event: the model plays it
                t_trig = now()
                with server.lock:
                    try:
                        server.event_trigger(line.strip()[5:], peer, t_trig)
                    except Exception as e:
                        say(f"event failed: {e}")
                        try:
                            server.shutdown()
                        except Exception as e2:
                            say(f"RF off failed too: {e2}")
                    server.do_records()
                continue
            if not lines and line.strip().upper().startswith("TRIG"):  # a trigger: one line, act at once
                t_trig = now()
                words = line.split()[1:]  # TRIG [event] [LabVIEW ms]
                with server.lock:
                    try:
                        server.trigger(words[0] if words else "", peer, t_trig, words[1] if len(words) > 1 else "")
                    except Exception as e:
                        say(f"trigger failed: {e}")
                        try:
                            server.shutdown()
                        except Exception as e2:
                            say(f"RF off failed too: {e2}")
                    server.do_records()
                continue
            if t_first is None:
                t_first = now()
            if line.strip().upper() != "EOT":
                lines.append(line)
                continue
            t_msg = now()
            msg, in_ms = "\n".join(lines), (t_msg - t_first) * 1e3  # first line -> EOT
            lines, t_first = [], None
            with server.lock:
                try:
                    reply = server.handle(msg, peer, soc, t_msg, in_ms)
                except Exception as e:  # hardware trouble: RF off, tell the client, keep serving
                    say(f"failed: {e}")
                    try:
                        server.shutdown()
                    except Exception as e2:
                        say(f"RF off failed too: {e2}")
                    reply = f"ERR the generator failed ({e}): RF is off"
                if reply is not None:
                    answer(soc, reply, lambda s: None)
                say(f"---- {time.strftime('%H:%M:%S')} from {peer}: " + " | ".join(l[:50] for l in msg.splitlines())
                    + (f"\nanswer: {reply}" if reply is not None else ""))
                server.do_records()
    finally:
        with server.lock:
            if server.waiting is soc:
                server.waiting = None
            if server.armed is not None and server.armed["waiter"] is soc:
                server.armed["waiter"] = None  # its sender is gone; the profile stays armed
        soc.close()


def serve(server, port, say=print, quit_event=None):
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("", port))
    listener.listen(4)
    listener.settimeout(0.5)  # accept() gives up twice a second: RUN:SEC is checked and Ctrl+C works on Windows
    say(f"waiting on port {port} for {' or '.join(a + '*' for a in ALLOWED)} (Ctrl+C to stop)")
    stop = threading.Event()
    try:
        while quit_event is None or not quit_event.is_set():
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
        say("stopped (asked by the GUI)")
    except KeyboardInterrupt:
        say("stopped")
    finally:
        stop.set()
        with server.lock:
            server.finish_waiting("FINISHED server stopped")
            server.shutdown()
        listener.close()


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--port", type=int, default=PORT)
    p.add_argument("--bin-us", type=float, default=BIN_US, help=f"dwell per bin, us (default {BIN_US:g}; 0: 1/spacing)")
    p.add_argument("--offset", type=float, help="FM offset, kHz (default: the saved one, data/fm_offset.json)")
    p.add_argument("--absolute", action="store_true", help=f"play the mW as sent, not scaled to a {PEAK_DBM:g} dBm peak")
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
                   help="the order the bins are played: forward (low to high frequency) or reverse")
    p.add_argument("--periods", type=float, default=2.0, help="sine: full periods across the band (default 2)")
    p.add_argument("--gui-port", type=int, default=GUI_PORT,
                   help=f"TRIG,<event>: each event's results to nmr_gui.py on the sending computer (default {GUI_PORT}; 0: no)")
    p.add_argument("--event-run-s", type=float, default=0.0,
                   help="TRIG,<event>: RF off when no new event comes for this long, s (default 0: until STOP)")
    p.add_argument("--monitor-port", type=int, default=MONITOR_PORT, help=f"TRIG,<event>: each event's results to "
                   f"the GUI on this computer (default {MONITOR_PORT}; 0: no)")
    p.add_argument("--no-monitor", action="store_true", help="TRIG,<event>: send no results at all (only play)")
    p.add_argument("--dry-run", action="store_true", help="no hardware: check the link and the profiles")
    p.add_argument("--stop-on-stdin-close", action="store_true",
                   help="stop (RF off) when the input closes: how gui_run_power_profile.py stops the server it started")
    a = p.parse_args()
    quit_event = None
    servers = []  # the server, once made: mode changes on the input go to it
    if a.stop_on_stdin_close:
        quit_event = threading.Event()

        def watch_stdin():  # a JSON line: a mode change (the GUI's Apply). EOF: the GUI closed the pipe, or is gone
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
                with servers[0].lock:
                    problem = servers[0].set_mode(change)
                    if "monitor" in change:
                        print("monitor " + ("on: each event's results go to the GUIs" if servers[0].monitor else
                                            "off: no results sent, the server only plays"), flush=True)
                    if "run_s" in change:
                        r = servers[0].event_run_s
                        print(f"RF off {r:g} s after the last event" if r else "RF on until stopped, after the last event",
                              flush=True)
                    if set(change) - {"monitor", "run_s"}:
                        print(f"mode not changed: {problem}" if problem else
                              f"profile mode from the next event: {servers[0].mode_text()}", flush=True)
            quit_event.set()
        threading.Thread(target=watch_stdin, daemon=True).start()

    if os.name == "nt":  # Windows wakes waiting threads only every 15.6 ms; 1 ms makes the card write return sooner
        ctypes.windll.winmm.timeBeginPeriod(1)
        try:  # above normal: the GUI's drawing and the tinySA sweeps (below normal) never come first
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
        srv.gui_port, srv.monitor_port, srv.monitor = a.gui_port, a.monitor_port, not a.no_monitor
        srv.event_run_s = a.event_run_s or None
        if a.model:
            srv.load_model(a.model)
        problem = srv.set_mode({"mode": a.mode or ("model" if a.model else "random"), "freq_mhz": a.freq_mhz,
                                "span_khz": a.span_khz, "periods": a.periods, "order": a.order})
        if problem:
            raise SystemExit(f"--mode: {problem}")
        print(f"LabVIEW's events (TRIG,<event>): {srv.mode_text()}")
        servers.append(srv)
        return srv
    if a.dry_run:
        serve(server(DryRunMxg(setup, print)), a.port, quit_event=quit_event)
        return
    with mxg_cm as mxg:  # on leaving: RF off and both inputs at 0 V, whatever happened
        serve(server(mxg), a.port, quit_event=quit_event)


if __name__ == "__main__":
    main()
