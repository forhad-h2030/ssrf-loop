#!/usr/bin/env python3
"""NMR computer: send power profiles to rf/tcp_run_power_profile.py on the RF computer, and time them.
    python nmr_send_power_profile.py --on-event --watch QCV_FOLDER    # TRIG here -> profile made from the event -> play
    python nmr_send_power_profile.py --on-event --mode single --freq-mhz 32.68 --power-dbm 0     # one frequency
    python nmr_send_power_profile.py --on-event --mode sine --span-khz 100 --periods 2         # sine across a band
    python nmr_send_power_profile.py --triggered --watch QCV_FOLDER   # a random profile armed ahead, TRIG at the RF PC
    python nmr_send_power_profile.py --watch QCV_FOLDER               # no TRIG: a profile per new event in the file
    python nmr_send_power_profile.py --file ../rf/profiles/profile_example.csv   # one given profile now
    python nmr_send_power_profile.py --stop | --status | --show       # RF off | what is playing | print a profile

--on-event: SendRFTrigger.vi sends TRIG to 127.0.0.1:11112; each completed event gets a profile from make_profile().
  If TRIG comes with the event's numbers (TRIG,<27 header numbers>,<points>), the file is not read.
--triggered: the next profile is armed on the RF computer; LabVIEW's TRIG plays it, then the next one is armed.
--watch: the folder the NMR program writes its QCV*.csv files to (the newest one is followed). With --on-event it is
  only needed if SendRFTrigger.vi sends TRIG without the event's numbers.
Times per event go to data/ (plot: nmr_timing_monitor.py). Ctrl+C: RF off.
Random profile: 20 bins, 2.7 kHz apart, in 1-3 blocks within 32.68 MHz +/- 190 kHz, each -14 to +1 dBm.
The RF computer must play them as sent: tcp_run_power_profile.py --absolute --max-dbm 1 --fixed-cw 1
"""
import argparse
import ctypes
import csv
import json
import os
import re
import select
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # the repository root: PyComm, lab_settings
try:
    import lab_settings as lab  # this lab's addresses (not in git)
except ImportError:
    import lab_settings_example as lab
from PyComm.Tcp import ReceiveLines  # noqa: E402


def SendLine(soc, text):
    """Like PyComm's SendLine, but with sendall: a long profile message is never cut short."""
    soc.sendall((text + "\n").encode("utf-8"))

RF_COMPUTER = lab.RF_COMPUTER  # the RF computer
PORT = 11111
GUI_PORT = 11113  # with --on-event: each event, its profile and times go here (nmr_gui.py), after the RF answer
EVENT_PORT = 11112  # --on-event: LabVIEW's TRIG comes here, on this computer
CENTER_MHZ = 32.68
HALF_SPAN_KHZ = 190.0  # the RF side drives 32.68 MHz +/- 200 kHz; stay a little inside
SPACING_KHZ = 2.7  # bin spacing, as in the target profile
BINS = 20
MAX_DBM = 1.0  # the power by default: random's top, single's level, sine's peak (the RF server's level by default)
SAFE_MAX_DBM = 3.0  # no bin above this, unless --expert (Expert in nmr_gui.py): the tinySA needs its pad above it
EXPERT_MAX_DBM = 10.0  # never above this, even with --expert
DEPTH_DB = 15.0  # random bins from the power - DEPTH_DB to the power (the AM reaches about 18 dB below the strongest bin)
HEADER_NUMBERS = 27  # numbers before the points in each event (the 7th of them is the number of points)
LABVIEW_EPOCH_S = 2082844800  # 1904-01-01 to 1970-01-01: the NMR program's times count from 1904
DATA_DIR = Path(__file__).resolve().parent / "data"  # timing CSVs go here (made if missing)


# ---- profiles

def random_profile(rng, bins=BINS, max_dbm=MAX_DBM, depth_db=DEPTH_DB):
    """bins bins, 2.7 kHz apart, in 1 to 3 blocks with gaps between; random power per bin. Returns (freq_mhz, mW)."""
    grid = np.arange(-HALF_SPAN_KHZ, HALF_SPAN_KHZ + 1e-9, SPACING_KHZ)  # every frequency a bin may use, kHz
    n_blocks = int(rng.integers(1, min(3, bins // 4) + 1)) if bins >= 4 else 1
    cuts = np.sort(rng.choice(np.arange(1, bins), n_blocks - 1, replace=False)) if n_blocks > 1 else []
    sizes = np.diff(np.concatenate([[0], cuts, [bins]])).astype(int)
    free = np.ones(len(grid), bool)
    freq = []
    for size in sizes:
        starts = [i for i in range(len(grid) - size + 1) if free[max(i - 5, 0):i + size + 5].all()]  # 5-bin gaps
        i0 = int(rng.choice(starts))
        free[i0:i0 + size] = False
        freq += list(CENTER_MHZ + grid[i0:i0 + size] / 1e3)
    freq = np.sort(np.array(freq))
    dbm = rng.uniform(max_dbm - depth_db, max_dbm, len(freq))
    return freq, 10 ** (dbm / 10)


def read_csv(path):
    """A profile CSV: header freq_mhz,power_mw or freq_mhz,power_dbm (as in profiles/); lines starting with # are
    skipped. Returns (freq_mhz, mW)."""
    rows = [l.split(",") for l in open(path).read().splitlines() if l.strip() and not l.startswith("#")]
    head = [h.strip().lower() for h in rows[0][:2]]
    if head not in (["freq_mhz", "power_mw"], ["freq_mhz", "power_dbm"]):
        raise SystemExit(f"{path}: the first line must be freq_mhz,power_mw or freq_mhz,power_dbm")
    freq, val = np.array([float(r[0]) for r in rows[1:]]), np.array([float(r[1]) for r in rows[1:]])
    return freq, (10 ** (val / 10) if head[1] == "power_dbm" else val)


def fixed_profile(a):
    """--file: the same profile for every event, checked once against --max-dbm. None without --file."""
    if not a.file:
        return None
    freq, mw = read_csv(a.file)
    top = 10 * np.log10(mw.max())
    if top > a.max_dbm + 1e-9:
        raise SystemExit(f"{a.file}: its strongest bin is {top:.2f} dBm, above --max-dbm {a.max_dbm:g}: not sent")
    print(f"same profile every event: {Path(a.file).name}, {len(freq)} bins, {top:.2f} dBm max")
    return freq, mw


def message(freq_mhz, power_mw, run_sec=None, wait=False):
    lines = ["SOUR:LIST:FREQ " + ",".join(f"{f:.6f}" for f in freq_mhz),
             "SOUR:LIST:POW " + ",".join(f"{p:.6g}" for p in power_mw)]
    if run_sec:
        lines.append(f"RUN:SEC {run_sec:g}")
    if wait:
        lines.append("FINISHED?")
    return lines


NODELAY = True  # send each line at once; False (--nagle): Windows may hold a small line back until the last one is acknowledged


def send_timed(lines, host=RF_COMPUTER, port=PORT, timeout=10.0):
    """Send the lines + EOT and wait for the answer line (OK ..., ERR ..., FINISHED ...). With FINISHED? in the lines
    the answer comes when RF goes off, so timeout must cover RUN:SEC.
    Returns (answer, times in ms: connect, send, wait for the answer)."""
    t0 = time.perf_counter()
    with socket.create_connection((host, port), timeout=10) as soc:
        if NODELAY:
            soc.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        t1 = time.perf_counter()
        for line in list(lines) + ["EOT"]:
            SendLine(soc, line)
        t2 = time.perf_counter()
        soc.settimeout(timeout)  # ReceiveLines stops at EOT, or when nothing comes within timeout
        answer = ReceiveLines(soc).strip() or "(no answer)"
        t3 = time.perf_counter()
    return answer, {"connect_ms": (t1 - t0) * 1e3, "send_ms": (t2 - t1) * 1e3, "wait_ms": (t3 - t2) * 1e3}


def send(lines, host=RF_COMPUTER, port=PORT, timeout=10.0):
    """send_timed() without the times."""
    return send_timed(lines, host, port, timeout)[0]


class Link:
    """One connection to the RF computer, kept open for message after message (no connection to open per event).
    The message goes out in one sendall (its lines joined, EOT last), the answer comes back with ReceiveLines.
    If the connection has dropped, it is opened again and the message sent once more."""

    def __init__(self, host=RF_COMPUTER, port=PORT):
        self.host, self.port, self.soc = host, port, None

    def open(self):
        self.soc = socket.create_connection((self.host, self.port), timeout=10)
        if NODELAY:
            self.soc.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def close(self):
        if self.soc is not None:
            self.soc.close()
            self.soc = None

    def send_timed(self, lines, timeout=10.0):
        """Returns (answer, times in ms: connect (0 when the connection was already open), send, wait)."""
        for attempt in (1, 2):
            t0 = time.perf_counter()
            try:
                if self.soc is None:
                    self.open()
                t1 = time.perf_counter()
                SendLine(self.soc, "\n".join(list(lines) + ["EOT"]))  # the whole message in one go
                t2 = time.perf_counter()
                self.soc.settimeout(timeout)
                answer = ReceiveLines(self.soc).strip()
                t3 = time.perf_counter()
                if not answer:
                    raise ConnectionError("the RF computer closed the connection")
                return answer, {"connect_ms": (t1 - t0) * 1e3, "send_ms": (t2 - t1) * 1e3, "wait_ms": (t3 - t2) * 1e3}
            except OSError:
                self.close()
                if attempt == 2:
                    raise


def answer_ms(answer, words):
    """A number of ms the RF computer put in its answer after words ('RF on it', 'message in'), or ''."""
    m = re.search(re.escape(words) + r" ([\d.]+) ms", answer)
    return m.group(1) if m else ""


# ---- NMR events

class EventReader:
    """Follows the newest QCV*.csv file of a folder as it grows and returns each event once it is complete. When the NMR
    program starts a newer file, it moves to that one (from its first line); older files are left alone.
    An event: text lines, blank lines, then numbers: HEADER_NUMBERS header numbers (the 7th is the number of points),
    then the points. Only new bytes are read on each poll."""

    def __init__(self, folder, pattern="QCV*.csv", from_start=False):
        self.folder, self.pattern = Path(folder), pattern
        if not self.folder.is_dir():
            raise SystemExit(f"no folder {self.folder}")
        self.current, self.st = self.newest(), None
        if self.current is not None:  # the file being written now: its events so far are skipped, unless from_start
            self.st = self.fresh(0 if from_start else self.end_of(self.current))

    @staticmethod
    def fresh(offset=0):
        return {"offset": offset, "rest": b"", "nums": [], "started": False}

    def newest(self):
        """The newest file: the largest number in its name (QCV<time stamp>.csv), the latest change if no number."""
        def key(p):
            digits = "".join(ch for ch in p.stem if ch.isdigit())
            return (int(digits) if digits else -1, p.stat().st_mtime if p.exists() else 0)
        files = list(self.folder.glob(self.pattern))
        return max(files, key=key) if files else None

    @staticmethod
    def end_of(path):
        """Where the file ends now. Asked of the open file, not the folder listing: on Windows the listed size of a file
        another program keeps open and writes to can lag behind until that program closes it."""
        try:
            with open(path, "rb") as f:
                return f.seek(0, 2)
        except OSError:
            return 0

    def poll(self, find=True):
        """Events completed since the last poll, oldest first: dicts with file, number, time_s (unix), header, points.
        find=False: skip looking for a newer file (a folder listing). self.cost: ms spent finding, reading, parsing."""
        t0 = time.perf_counter()
        newest = self.newest() if find or self.current is None else self.current
        t1 = time.perf_counter()
        self.cost = {"find": (t1 - t0) * 1e3, "io": 0.0, "parse": 0.0}
        if newest is None:
            return []
        if newest != self.current:  # the NMR program started a new file: follow it from its start
            self.current, self.st = newest, self.fresh(0)
            print(f"now following {newest.name}")
        st, p = self.st, self.current
        try:
            with open(p, "rb") as f:
                end = f.seek(0, 2)  # the real end, even while the NMR program is writing
                if end < st["offset"]:  # the file was rewritten: start it again
                    st.update(self.fresh(0))
                if end == st["offset"]:
                    return []
                f.seek(st["offset"])
                data = f.read()
        except OSError:
            return []  # being written or moved: next poll
        t2 = time.perf_counter()
        self.cost["io"] = (t2 - t1) * 1e3
        st["offset"] += len(data)
        lines = (st["rest"] + data).split(b"\n")
        st["rest"] = lines.pop()  # no newline yet: the end of this line is still to come
        events = []
        for raw in lines:
            ev = self._line(st, raw.decode("utf-8", errors="replace").strip(), p)
            if ev:
                events.append(ev)
        self.cost["parse"] = (time.perf_counter() - t2) * 1e3
        return events

    @staticmethod
    def _line(st, s, path):
        if not s:
            return None
        try:
            v = float(s)
        except ValueError:  # a text line: an event's text header, the numbers follow
            st["nums"], st["started"] = [], True
            return None
        if not st["started"]:
            return None  # joined in the middle of an event: wait for the next one
        n = st["nums"]
        n.append(v)
        if len(n) > 6 and len(n) == HEADER_NUMBERS + int(n[6]):  # header + points
            st["started"] = False
            return {"file": path.name, "number": int(n[7]), "time_s": n[2] * 1e5 + n[3] - LABVIEW_EPOCH_S,
                    "header": n[:HEADER_NUMBERS], "points": n[HEADER_NUMBERS:]}
        return None


def event_from_numbers(body):
    """An event sent with the trigger (TRIG,<header numbers>,<points>), as EventReader returns it; None if the numbers
    are not one whole event. SaveData.vi's array lacks the first 2 header numbers of the file (212.8 and 213.2, written
    separately): they are filled with nan, so the positions match the file's."""
    try:
        n = [float(x) for x in body.split(b",") if x.strip()]
    except ValueError:
        return None
    if len(n) > HEADER_NUMBERS - 2 and len(n) == HEADER_NUMBERS - 2 + int(n[4]):  # SaveData.vi's array
        n = [float("nan")] * 2 + n
    if len(n) <= HEADER_NUMBERS or len(n) != HEADER_NUMBERS + int(n[6]):
        return None
    return {"file": "TCP", "number": int(n[7]), "time_s": n[2] * 1e5 + n[3] - LABVIEW_EPOCH_S,
            "header": n[:HEADER_NUMBERS], "points": n[HEADER_NUMBERS:]}


def wait_answer(soc):
    """Wait as long as it takes for an answer (lines up to EOT), Ctrl+C still works; the lines read with PyComm.
    Returns (answer, perf_counter when it arrived)."""
    while not select.select([soc], [], [], 0.5)[0]:
        pass
    t = time.perf_counter()
    soc.settimeout(10)
    answer = ReceiveLines(soc).strip()
    if not answer:
        raise ConnectionError("the RF computer closed the connection")
    return answer, t


class ClockCheck:
    """The RF computer's clock (its perf_counter) against this one's, from PING / PONG on a connection of its own:
    offset = RF clock - this clock, accurate to half the round trip. The fastest of a few pings is used."""

    def __init__(self, host, port):
        self.host, self.port, self.soc = host, port, None
        self.offset_s = self.rtt_ms = None

    def measure(self, pings=5):
        try:
            if self.soc is None:
                self.soc = socket.create_connection((self.host, self.port), timeout=5)
                self.soc.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            best = None
            for _ in range(pings):
                t0 = time.perf_counter()
                SendLine(self.soc, "PING")
                self.soc.settimeout(5)
                answer = ReceiveLines(self.soc).strip()
                t1 = time.perf_counter()
                m = re.match(r"PONG ([\d.]+)", answer)
                if not m:
                    raise ConnectionError(f"no PONG: {answer[:60]}")
                if best is None or t1 - t0 < best[0]:
                    best = (t1 - t0, float(m.group(1)) - (t0 + t1) / 2)
            self.rtt_ms, self.offset_s = best[0] * 1e3, best[1]
        except OSError as e:
            print(f"clock check failed ({e})")
            self.close()

    def close(self):
        if self.soc is not None:
            self.soc.close()
            self.soc = None


def triggered(a, rng):
    """Keep one random profile (or the --file one) armed on the RF computer; each TRIG from LabVIEW puts it on, then the next is armed.
    One CSV row per event with every step's time (see the columns)."""
    log_path = Path(a.timing_csv or DATA_DIR / f"rf_trigger_timing_{datetime.now():%Y%m%d_%H%M%S}.csv")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    columns = ["played_time", "event", "labview_ms", "travel_ms", "card_update_ms", "reply_ms", "event_to_rf_ms", "how",
               "since_last_s", "file", "file_event", "events_skipped", "event_stamp", "stamp_to_back_ms_rough",
               "clock_offset_s", "ping_rtt_ms", "arm_ms", "ready_ms", "margin_ms", "bins", "max_dbm", "answer"]
    fixed = fixed_profile(a)
    reader = EventReader(a.watch) if a.watch else None  # the event number from the QCV file, when TRIG has none
    print(f"waiting for TRIG via {a.host}:{a.port} (Ctrl+C: RF off). Timing: {log_path}")
    link, played, last_t, pending = Link(a.host, a.port), 0, None, None
    clock_check = ClockCheck(a.host, a.port)
    clock_check.measure()
    with open(log_path, "w", newline="") as f:
        out = csv.writer(f)
        out.writerow(columns)
        f.flush()
        if a.plot:  # the live plot, in its own process (cannot slow this one), on exactly this file
            monitor = Path(__file__).resolve().with_name("nmr_timing_monitor.py")
            subprocess.Popen([sys.executable, str(monitor), str(log_path)])
            print(f"plot window: {monitor.name} {log_path.name}")
        try:
            while a.count is None or played < a.count:
                freq, mw = fixed or random_profile(rng, a.bins, a.power_dbm, a.depth)
                t0 = time.perf_counter()
                for attempt in (1, 2):
                    try:
                        if link.soc is None:
                            link.open()
                        SendLine(link.soc, "\n".join(message(freq, mw) + ["ARM", "PLAYED?", "EOT"]))
                        break
                    except OSError:
                        link.close()
                        if attempt == 2:
                            raise
                arm_ms = (time.perf_counter() - t0) * 1e3
                if pending is not None:  # the previous event's row, now the next profile is armed
                    file_ev = newest_event(reader)  # written before the trigger was sent: it is in the file
                    clock_check.measure()  # between events: nothing waits on it
                    write_row(out, f, *pending, clock_check, file_ev)
                    pending = None
                try:
                    answer, t_back = wait_answer(link.soc)
                except OSError as e:
                    print(f"connection lost ({e}): arming again")
                    link.close()
                    continue
                if not answer.startswith("PLAYED"):
                    print(f"  {answer}")  # ERR (profile refused) or REPLACED: arm a new one
                    if answer.startswith("ERR"):
                        time.sleep(0.5)
                    continue
                t = time.time()
                played += 1
                since = f"{t - last_t:.3f}" if last_t else ""
                last_t = t
                pending = (answer, t_back, t, since, arm_ms, freq, mw)
        except KeyboardInterrupt:
            print("stopped")
        finally:
            if pending is not None:
                write_row(out, f, *pending, clock_check, newest_event(reader))
            clock_check.close()
            if not a.keep_on:
                try:
                    link.close()  # the armed profile's wait is dropped with this connection
                    print("RF off: " + send(["STOP"], a.host, a.port))
                except OSError as e:
                    print(f"STOP not sent ({e})")
            link.close()



def newest_event(reader, wait_s=0.2):
    """The newest complete event in the QCV file (None without --watch). LabVIEW writes the event before it sends
    TRIG, so it is there by the time the PLAYED answer is; waits up to wait_s in case the file lags.
    Adds 'skipped': how many event numbers were jumped since the last one (0 when each event had its trigger)."""
    if reader is None:
        return None
    t_end, latest = time.perf_counter() + wait_s, None
    while True:
        events = reader.poll()
        if events:
            latest = events[-1]
        if latest is not None or time.perf_counter() > t_end:
            break
        time.sleep(0.002)
    if latest is not None:
        prev = getattr(reader, "last_number", None)
        latest["skipped"] = latest["number"] - prev - 1 if prev is not None else 0
        reader.last_number = latest["number"]
    return latest


def write_row(out, f, answer, t_back, t, since, arm_ms, freq, mw, clock_check, file_ev=None):
    """One event: split its time into steps, print it, write it."""
    def num(name):
        m = re.search(name + r"=([-\d.]+)", answer)
        return float(m.group(1)) if m else None
    event = re.search(r"PLAYED event (\S+?):", answer)
    event = event.group(1) if event else "?"
    if event == "?" and file_ev is not None:
        event = str(file_ev["number"])
    how = "in place" if "updated in place" in answer else ("reloaded" if "reloaded" in answer else "RF on")
    trig, on, lv = num("trig_pc"), num("on_pc"), num("lv_ms")
    rf = (on - trig) * 1e3 if trig is not None and on is not None else None
    off, rtt = clock_check.offset_s, clock_check.rtt_ms
    back = (t_back - (on - off)) * 1e3 if on is not None and off is not None else None
    net = rtt / 2 if rtt is not None else None
    total = sum(v for v in (lv, net, rf) if v is not None) if rf is not None else None

    def ms(v):
        return "" if v is None else f"{v:.2f}"
    fe = file_ev or {}
    stamp_to_back = (t - fe["time_s"]) * 1e3 if fe else None  # both wall clocks of this computer: rough (~16 ms)
    out.writerow([clock(t), event, ms(lv), ms(net), ms(rf), ms(back), ms(total), how, since,
                  fe.get("file", ""), fe.get("number", ""), fe.get("skipped", ""),
                  clock(fe["time_s"]) if fe else "", "" if stamp_to_back is None else f"{stamp_to_back:.0f}",
                  "" if off is None else f"{off:.6f}", ms(rtt), f"{arm_ms:.1f}", ms(num("ready_ms")),
                  ms(num("margin_ms")), len(freq),
                  f"{10 * np.log10(mw.max()):.2f}", answer])
    f.flush()
    parts = ([f"labview {lv:.1f}"] if lv is not None else []) + [f"travel ~{ms(net) or '?'}",
                                                                 f"card update {ms(rf) or '?'}"]
    print(f"{clock(t)} event {event}: " + " + ".join(parts) + f" = {ms(total) or '?'} ms ({how})"
          + (f"  !! {fe['skipped']} skipped" if fe.get("skipped") else ""))


def clock(t):
    return datetime.fromtimestamp(t).strftime("%H:%M:%S.%f")[:-3]


def watch(a, rng):
    reader = EventReader(a.watch, from_start=a.from_start)
    log_path = Path(a.timing_csv or DATA_DIR / f"rf_timing_{datetime.now():%Y%m%d_%H%M%S}.csv")
    fixed = fixed_profile(a)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    columns = ["file", "event", "event_time", "seen_time", "answer_time", "event_to_seen_ms", "seen_to_answer_ms",
               "event_to_answer_ms", "connect_ms", "send_ms", "wait_ms", "rf_message_in_ms", "rf_on_ms",
               "network_and_python_ms", "skipped_before", "bins", "max_dbm", "nodelay", "answer"]
    print(f"watching {Path(a.watch).resolve()} (Ctrl+C: RF off). Timing: {log_path}")
    sent = 0
    last = None  # (file, event number) of the last event a profile was sent for: never again, never an older one
    link = Link(a.host, a.port)
    with open(log_path, "w", newline="") as f:
        out = csv.writer(f)
        out.writerow(columns)
        try:
            while a.count is None or sent < a.count:
                events = reader.poll()
                if not events:
                    time.sleep(a.poll)
                    continue
                t_seen = time.time()
                ev, skipped = events[-1], len(events) - 1  # behind by more than one: only the newest gets a profile
                if last is not None and ev["file"] == last[0] and ev["number"] <= last[1]:
                    continue  # this event (or a later one) already had its profile, e.g. the file was read again
                last = (ev["file"], ev["number"])
                freq, mw = fixed or random_profile(rng, a.bins, a.power_dbm, a.depth)
                answer, ms = link.send_timed(message(freq, mw))
                t_answer = time.time()
                sent += 1
                rf_in, rf_on = answer_ms(answer, "message in"), answer_ms(answer, "RF on it")
                how = "in place" if "updated in place" in answer else ("reloaded" if "reloaded" in answer else "RF on")
                total = (t_answer - t_seen) * 1e3
                rest = f"{total - float(rf_on or 0):.0f}" if rf_on else ""  # what the RF computer's own time leaves
                row = [ev["file"], ev["number"], clock(ev["time_s"]), clock(t_seen), clock(t_answer),
                       f"{(t_seen - ev['time_s']) * 1e3:.0f}", f"{total:.0f}", f"{(t_answer - ev['time_s']) * 1e3:.0f}",
                       f"{ms['connect_ms']:.1f}", f"{ms['send_ms']:.1f}", f"{ms['wait_ms']:.1f}", rf_in, rf_on, rest,
                       skipped, len(freq), f"{10 * np.log10(mw.max()):.2f}", NODELAY, answer]
                out.writerow(row)
                f.flush()
                print(f"{clock(t_answer)} event {ev['number']}: seen {row[5]} ms after its stamp, answer after "
                      f"{total:.0f} ms ({how})" + (f"  !! {skipped} skipped" if skipped else ""))
        except KeyboardInterrupt:
            print("stopped")
        finally:
            if not a.keep_on:
                try:
                    print("RF off: " + link.send_timed(["STOP"])[0])
                except OSError as e:
                    print(f"STOP not sent ({e})")
            link.close()


# ---- on-event mode: TRIG -> read the event -> make its profile -> play

MODES = ("random", "single", "sine")


def set_limit(a):
    """The highest power allowed: --max-dbm if given, otherwise SAFE_MAX_DBM, or EXPERT_MAX_DBM with --expert."""
    a.max_dbm = a.max_given if a.max_given is not None else (EXPERT_MAX_DBM if a.expert else SAFE_MAX_DBM)


def mode_problem(a):
    """Why these mode settings cannot be played (None if they can): inside the band, and never above the limit."""
    if a.mode not in MODES:
        return f"unknown mode {a.mode!r} (one of {', '.join(MODES)})"
    if a.power_dbm > a.max_dbm + 1e-9:
        expert = not a.expert and a.max_given is None and a.power_dbm <= EXPERT_MAX_DBM + 1e-9
        return (f"power {a.power_dbm:g} dBm is above the limit of {a.max_dbm:g} dBm"
                + (": above that needs Expert (--expert)" if expert else ""))
    lo, hi = CENTER_MHZ - HALF_SPAN_KHZ / 1e3, CENTER_MHZ + HALF_SPAN_KHZ / 1e3
    half = a.span_khz / 2e3 if a.mode == "sine" else 0.0
    if a.mode != "random" and not (lo - 1e-9 <= a.freq_mhz - half and a.freq_mhz + half <= hi + 1e-9):
        return f"{a.freq_mhz - half:.4f} to {a.freq_mhz + half:.4f} MHz is outside {lo:.3f} to {hi:.3f} MHz"
    if a.mode == "sine" and (a.span_khz <= 0 or a.periods <= 0):
        return "span and periods must be above 0"
    return None


def mode_text(a):
    if a.mode == "single":
        return f"single frequency {a.freq_mhz:.4f} MHz at {a.power_dbm:g} dBm"
    if a.mode == "sine":
        return (f"sinusoidal: {a.freq_mhz:.4f} MHz +/- {a.span_khz / 2:g} kHz, {a.periods:g} periods, "
                f"peak {a.power_dbm:g} dBm")
    return f"random (blocks of bins, {a.power_dbm - a.depth:g} to {a.power_dbm:g} dBm)"


def make_profile(event, rng, a):
    """The profile for this event, by --mode (random for now; later made from the event's information).
    event: file, number, time_s (unix), header (the 27 header numbers), points. Returns (freq_mhz, power_mw)."""
    if a.mode == "single":  # every bin at the same frequency: all the power there
        return np.full(a.bins, a.freq_mhz), np.full(a.bins, 10 ** (a.power_dbm / 10))
    if a.mode == "sine":  # power in mW as a sine across the band, from 10% of the peak up to the peak
        step = a.span_khz / a.bins
        freq = a.freq_mhz + (np.arange(a.bins) - (a.bins - 1) / 2) * step / 1e3
        x = np.arange(a.bins) / (a.bins - 1)
        s = (1 + np.sin(2 * np.pi * a.periods * x - np.pi / 2)) / 2
        return freq, 10 ** (a.power_dbm / 10) * (0.1 + 0.9 * s)
    return random_profile(rng, a.bins, a.power_dbm, a.depth)


def read_commands(a, stop):
    """Started by nmr_gui.py: each line of our input is a JSON mode change; the input closing stops us (RF off)."""
    for line in sys.stdin:
        try:
            change = json.loads(line)
        except ValueError:
            continue
        new = argparse.Namespace(**vars(a))
        for k in ("mode", "freq_mhz", "power_dbm", "span_khz", "periods"):
            if k in change:
                setattr(new, k, change[k] if k == "mode" else float(change[k]))
        if "expert" in change:
            new.expert = bool(change["expert"])
            set_limit(new)
        problem = mode_problem(new)
        if problem:
            print(f"mode not changed: {problem}")
            continue
        for k in ("mode", "freq_mhz", "power_dbm", "span_khz", "periods", "expert", "max_dbm"):
            setattr(a, k, getattr(new, k))
        print(f"profile mode from the next event: {mode_text(a)}")
    stop.set()


def on_event_mode(a, rng):
    if os.name == "nt":  # Windows wakes waiting threads only every 15.6 ms otherwise
        ctypes.windll.winmm.timeBeginPeriod(1)
    reader = EventReader(a.watch) if a.watch else None  # only for a TRIG that comes without the event's numbers
    fixed = fixed_profile(a)
    log_path = Path(a.timing_csv or DATA_DIR / f"rf_event_timing_{datetime.now():%Y%m%d_%H%M%S}.csv")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    columns = ["played_time", "event", "read_ms", "read_find_ms", "read_io_ms", "read_parse_ms", "read_tries", "make_ms",
               "protocol_ms", "synthesis_ms", "card_write_ms", "event_to_rf_ms", "reply_ms", "how", "since_last_s", "file", "file_event", "events_skipped", "points",
               "clock_offset_s", "ping_rtt_ms", "bins", "max_dbm", "answer"]
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", a.listen_port))  # LabVIEW on this computer only
    listener.listen(4)
    listener.settimeout(0.5)  # Ctrl+C works on Windows
    link, clock_check = Link(a.host, a.port), ClockCheck(a.host, a.port)
    clock_check.measure()
    gui = socket.socket(socket.AF_INET, socket.SOCK_DGRAM) if a.gui_port else None  # no GUI listening: just dropped
    stop = threading.Event()
    problem = mode_problem(a)
    if problem:
        raise SystemExit(f"--mode: {problem}")
    if a.stop_on_stdin_close:  # started by nmr_gui.py: mode changes come in on our input; it closing stops us
        threading.Thread(target=read_commands, args=(a, stop), daemon=True).start()
    print(f"on-event mode: TRIG on 127.0.0.1:{a.listen_port} -> read NMR event -> make profile -> protocol -> FM/AM synthesis"
          f" -> card write on "
          f"{a.host}:{a.port} (Ctrl+C: RF off). Timing: {log_path}")
    print(f"profile mode: {'the file ' + a.file if fixed else mode_text(a)}")
    played, last_t, last_number = 0, None, None
    read_parts = []  # (find, io, parse) per event: printed as medians at the end
    with open(log_path, "w", newline="") as f:
        out = csv.writer(f)
        out.writerow(columns)
        f.flush()
        try:
            while (a.count is None or played < a.count) and not stop.is_set():
                try:
                    soc, _ = listener.accept()
                except socket.timeout:
                    continue
                with soc:
                    soc.settimeout(0.5)
                    line = b""
                    try:  # TCP may split the message: read up to the end of the line (or until LabVIEW closes)
                        while b"\n" not in line and len(line) < 1_000_000:
                            data = soc.recv(65536)
                            if not data:
                                break
                            line += data
                    except OSError:
                        if not line:
                            continue
                t_trig = time.perf_counter()
                if not line.strip().upper().startswith(b"TRIG"):
                    print(f"not a trigger: {line[:40]!r}")
                    continue
                t = time.time()
                body = line.strip()[4:].lstrip(b",")  # "TRIG,<numbers>": LabVIEW sent the event with the trigger
                ev_tcp = None
                if body:
                    t0 = time.perf_counter()
                    ev_tcp = event_from_numbers(body)
                    cost, tries = {"find": 0.0, "io": 0.0, "parse": (time.perf_counter() - t0) * 1e3}, 0
                    if ev_tcp is None:
                        print("the numbers with TRIG are not one whole event"
                              + (": reading the file instead" if reader else ""))
                if ev_tcp is not None:
                    events = [ev_tcp]
                elif reader is None:  # no numbers and no QCV folder to read them from
                    events, cost, tries = [], {"find": 0.0, "io": 0.0, "parse": 0.0}, 0
                else:  # TRIG alone: the event is read from the file
                    events, t_end, tries = reader.poll(find=False), t_trig + 0.05, 1  # the file it follows: no listing
                    cost = dict(reader.cost)
                    while not events and time.perf_counter() < t_end:  # nothing new: a newer file, or a lagging one
                        time.sleep(0.001)
                        events, tries = reader.poll(find=True), tries + 1
                        for k in cost:
                            cost[k] += reader.cost.get(k, 0.0)
                t_read = time.perf_counter()
                if not events:
                    print(f"{clock(t)} TRIG " + ("but no new event in the file" if reader else
                                                 "without the event's numbers (and no --watch folder)") + ": nothing sent")
                    out.writerow([clock(t), "", f"{(t_read - t_trig) * 1e3:.2f}", f"{cost['find']:.2f}",
                                  f"{cost['io']:.2f}", f"{cost['parse']:.2f}", tries] + [""] * 6 + ["no event"]
                                 + [""] * 9 + ["nothing sent"])
                    f.flush()
                    continue
                ev = events[-1]
                read_parts.append((cost["find"], cost["io"], cost["parse"]))
                skipped = ev["number"] - last_number - 1 if last_number is not None else 0
                last_number = ev["number"]
                freq, mw = fixed or make_profile(ev, rng, a)
                t_pred = time.perf_counter()
                if 10 * np.log10(np.max(mw)) > a.max_dbm + 1e-9:
                    print(f"event {ev['number']}: profile above {a.max_dbm:g} dBm: not sent")
                    continue
                try:
                    answer, _ = link.send_timed(message(freq, mw))
                except OSError as e:
                    print(f"event {ev['number']}: not sent ({e})")
                    continue
                t_back = time.perf_counter()
                played += 1
                since = f"{t - last_t:.3f}" if last_t else ""
                last_t = t

                def num(name):
                    m = re.search(name + r"=([-\d.]+)", answer)
                    return float(m.group(1)) if m else None
                off = clock_check.offset_s
                msg_pc, on_pc, build, card = num("msg_pc"), num("on_pc"), num("build_ms"), num("card_ms")
                travel = (msg_pc - off - t_pred) * 1e3 if msg_pc is not None and off is not None else None
                total = (on_pc - off - t_trig) * 1e3 if on_pc is not None and off is not None else None
                reply = (t_back - (on_pc - off)) * 1e3 if on_pc is not None and off is not None else None
                how = "in place" if "updated in place" in answer else ("reloaded" if "reloaded" in answer else "RF on")
                if not answer.startswith("OK"):
                    how = "refused"

                def ms(v):
                    return "" if v is None else f"{v:.2f}"
                read_ms, pred_ms = (t_read - t_trig) * 1e3, (t_pred - t_read) * 1e3
                out.writerow([clock(t), ev["number"], ms(read_ms), ms(cost["find"]), ms(cost["io"]), ms(cost["parse"]),
                              tries, ms(pred_ms), ms(travel), ms(build), ms(card),
                              ms(total), ms(reply), how, since, ev["file"], ev["number"], skipped, len(ev["points"]),
                              "" if off is None else f"{off:.6f}", ms(clock_check.rtt_ms), len(freq),
                              f"{10 * np.log10(np.max(mw)):.2f}", answer])
                f.flush()
                print(f"{clock(t)} event {ev['number']}: read NMR event {read_ms:.2f} + make {pred_ms:.2f} + protocol "
                      f"{ms(travel) or '?'} + FM/AM synthesis {ms(build) or '?'} + card write {ms(card) or '?'} = event to RF "
                      f"{ms(total) or '?'} ms ({how})" + (f"  !! {skipped} skipped" if skipped else ""))
                if how == "refused":
                    print(f"  {answer}")
                if gui is not None:  # after the RF answer: outside the timed part
                    try:
                        gui.sendto(json.dumps({
                            "event": ev["number"], "time": clock(t), "file": ev["file"], "how": how,
                            "done_s": ev.get("time_s"),  # when LabVIEW saved the event (its own clock)
                            "mode": mode_text(a),
                            "skipped": skipped, "since": t - last_t if since else None,
                            "points": [round(v, 4) for v in ev["points"]],
                            "freq_mhz": [round(float(v), 6) for v in freq],
                            "dbm": [round(float(v), 3) for v in 10 * np.log10(mw)],
                            "steps": {"read": read_ms, "make": pred_ms, "network": travel, "build": build, "rf": card,
                                      "back": reply, "total": total}}).encode(), ("127.0.0.1", a.gui_port))
                    except (OSError, ValueError):
                        pass
                clock_check.measure()  # between events: nothing waits on it
        except KeyboardInterrupt:
            print("stopped")
        finally:
            if read_parts:
                med = np.median(np.array(read_parts), axis=0)
                print(f"read NMR event, median ms: find file {med[0]:.2f}, open+read {med[1]:.2f}, parse {med[2]:.2f}")
            listener.close()
            clock_check.close()
            if not a.keep_on:
                try:
                    print("RF off: " + link.send_timed(["STOP"])[0])
                except OSError as e:
                    print(f"STOP not sent ({e})")
            link.close()


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--host", default=RF_COMPUTER, help=f"the RF computer (default {RF_COMPUTER})")
    p.add_argument("--port", type=int, default=PORT)
    p.add_argument("--triggered", action="store_true",
                   help="keep a random profile armed; the NMR program's TRIG puts it on (no file watching)")
    p.add_argument("--watch", metavar="FOLDER", help="send a random profile for each new complete event in FOLDER; "
                   "with --triggered: only read each event's number from the newest QCV file there")
    p.add_argument("--on-event", action="store_true",
                   help="LabVIEW's TRIG comes here: read the event, make its profile, play it (needs --watch)")
    p.add_argument("--mode", choices=MODES, default="random",
                   help="with --on-event: random (default), single (one frequency), sine (power as a sine across a band)")
    p.add_argument("--freq-mhz", type=float, default=CENTER_MHZ, help=f"single: the frequency; sine: the center (default {CENTER_MHZ})")
    p.add_argument("--power-dbm", type=float, default=MAX_DBM, help=f"the power: random's top, single's level, sine's peak (default {MAX_DBM:g}); set the RF server's "
                        "level to the same")
    p.add_argument("--span-khz", type=float, default=100.0, help="sine: the band, kHz (default 100)")
    p.add_argument("--periods", type=float, default=2.0, help="sine: full periods across the band (default 2)")
    p.add_argument("--gui-port", type=int, default=GUI_PORT,
                   help=f"with --on-event: send each event to nmr_gui.py on this port (default {GUI_PORT}; 0: no)")
    p.add_argument("--stop-on-stdin-close", action="store_true", help="stop (RF off) when the input closes (nmr_gui.py)")
    p.add_argument("--listen-port", type=int, default=EVENT_PORT, help=f"with --on-event: TRIG port (default {EVENT_PORT})")
    p.add_argument("--from-start", action="store_true", help="with --watch: also the events already in the files")
    p.add_argument("--poll", type=float, default=0.005, help="with --watch: seconds between looks at the file (default 0.005)")
    p.add_argument("--timing-csv", help="with --watch/--triggered: where the times go (default data/rf_timing_<date_time>.csv or data/rf_trigger_timing_<date_time>.csv next to this script)")
    p.add_argument("--plot", action="store_true", help="with --triggered: open the live timing plot on this run's file")
    p.add_argument("--keep-on", action="store_true", help="with --watch/--triggered: leave RF on at the end (default: STOP)")
    p.add_argument("--nagle", action="store_true", help="leave Windows' small-packet holding on (to compare timings)")
    p.add_argument("--bins", type=int, default=BINS, help=f"bins per random profile (default {BINS})")
    p.add_argument("--max-dbm", type=float, help=f"no bin above this (default {SAFE_MAX_DBM:g} dBm, "
                   f"{EXPERT_MAX_DBM:g} with --expert)")
    p.add_argument("--expert", action="store_true", help=f"allow powers above {SAFE_MAX_DBM:g} dBm, up to "
                   f"{EXPERT_MAX_DBM:g}: only with the tinySA protected by its pad")
    p.add_argument("--depth", type=float, default=DEPTH_DB, help=f"bins down to max-dbm minus this (default {DEPTH_DB:g} dB)")
    p.add_argument("--file", help="send this profile CSV (freq_mhz,power_mw or freq_mhz,power_dbm) instead of a random "
                   "one; with --triggered/--watch: the same profile every event")
    p.add_argument("--run-sec", type=float, help="RF on for this long, then off (default: until the next profile or STOP)")
    p.add_argument("--wait", action="store_true", help="with --run-sec: return when RF is off again")
    p.add_argument("--count", type=int, help="profiles to send (default 1; with --watch: no limit)")
    p.add_argument("--every", type=float, default=30.0, help="seconds between profiles with --count (default 30)")
    p.add_argument("--seed", type=int, help="random seed, to send the same profiles again")
    p.add_argument("--stop", action="store_true", help="RF off")
    p.add_argument("--status", action="store_true", help="ask what is playing")
    p.add_argument("--show", action="store_true", help="print the profile and send nothing")
    a = p.parse_args()
    a.max_given = a.max_dbm
    top = EXPERT_MAX_DBM if a.expert else SAFE_MAX_DBM
    if a.max_given is not None and a.max_given > top:
        p.error(f"--max-dbm {a.max_given:g} is above {top:g} dBm" + ("" if a.expert else ": above that needs --expert"))
    set_limit(a)
    if a.wait and not a.run_sec:
        p.error("--wait needs --run-sec")
    rng = np.random.default_rng(a.seed)
    global NODELAY
    NODELAY = not a.nagle

    try:
        if a.stop or a.status:
            print(send(["STOP" if a.stop else "STATUS?"], a.host, a.port))
            return
        if a.on_event:
            on_event_mode(a, rng)
            return
        if a.triggered:
            triggered(a, rng)
            return
        if a.watch:
            watch(a, rng)
            return
        for k in range(a.count or 1):
            freq, mw = read_csv(a.file) if a.file else random_profile(rng, a.bins, a.power_dbm, a.depth)
            print(f"profile {k + 1}: {len(freq)} bins, {freq.min():.4f} to {freq.max():.4f} MHz, "
                  f"{10 * np.log10(mw.min()):.2f} to {10 * np.log10(mw.max()):.2f} dBm")
            if a.show:
                for fr, m in zip(freq, mw):
                    print(f"  {fr:.6f} MHz  {m:.5g} mW  {10 * np.log10(m):6.2f} dBm")
                continue
            t0 = time.monotonic()
            answer = send(message(freq, mw, a.run_sec, a.wait), a.host, a.port,
                          timeout=(a.run_sec or 0) + 30 if a.wait else 10)
            print(f"  {answer}   ({(time.monotonic() - t0) * 1e3:.0f} ms)")
            if k + 1 < (a.count or 1):
                time.sleep(max(0.0, a.every - (time.monotonic() - t0)))
    except (ConnectionRefusedError, socket.timeout, OSError) as e:
        print(f"no connection to {a.host}:{a.port} ({e}). Is tcp_run_power_profile.py running on the RF computer?")


if __name__ == "__main__":
    main()
