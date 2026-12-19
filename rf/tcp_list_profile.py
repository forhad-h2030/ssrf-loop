#!/usr/bin/env python3
"""Profile server in the old list-mode message format, driven with card FM + AM (no list mode on the MXG).
Message: [SOUR:LIST:]FREQ f,f,... (MHz) / POW p,p,... (mW) / [DWEL s] / [FINISHED?] / EOT.
Modes: production (drives until the next profile), test (RF on --on-ms, off --gap-ms), once (RF on --once-ms),
single (--passes passes, AM dark around them, then RF off).
    python tcp_list_profile.py [--dry-run]    # defaults: rf_calibration.py
    python tcp_list_profile.py --mode test --on-ms 50 --gap-ms 50
    python tcp_list_profile.py --mode once --once-ms 100
    python tcp_list_profile.py --mode single --passes 1
"""
import argparse
import json
import socket
import sys
import threading
import time
from dataclasses import replace

import numpy as np

from mxg_driver import MxgDriver, MxgError
from rf_calibration import DRIVE_MODE, PASSES, STEP_US, load_calibration
from rf_profile import BinTiming, DriveError, build_waveforms, profile_to_drive
from run_log import log_event, new_run_id, run_fields
import tcp_run_power_profile as trig

PORT = 11112  # trigger server: 11111
KEYS = {"FREQ": "freq", "FREQUENCY": "freq", "POW": "power", "POWER": "power", "DWEL": "dwell", "DWELL": "dwell"}
PREFIXES = ("SOURCE:LIST:", "SOUR:LIST:", "LIST:")


def key_of(command):
    """'SOUR:LIST:FREQ', 'FREQ', 'Frequency' -> 'freq'; None otherwise."""
    k = command.strip().upper().lstrip(":")
    for pre in PREFIXES:
        if k.startswith(pre):
            k = k[len(pre):]
            break
    return KEYS.get(k)


def parse_message(lines, power_in_dbm=False):
    """Lines -> (freq_mhz, power_mw, dwell_s or None, finished_asked, notes)."""
    values, finished, notes = {}, False, []
    for line in lines:
        text = line.strip()
        if not text:
            continue
        if text.upper() == "FINISHED?":
            finished = True
            continue
        command, sep, arg = text.partition(" ")
        if not sep:
            command, _, arg = text.partition(",")
        key = key_of(command)
        if key is None:
            if "MODE" not in command.upper():
                notes.append(f"line ignored: {text[:40]}")
            continue
        try:
            values[key] = [float(v) for v in arg.replace(";", ",").split(",") if v.strip()]
        except ValueError:
            raise trig.Refused(f"{command}: not a list of numbers")
    if "freq" not in values or "power" not in values:
        raise trig.Refused("the message needs a frequency line (FREQ) and a power line (POW)")
    freq = np.array(values["freq"])
    if freq.size and freq.max() > 1000:  # given in Hz
        freq = freq / 1e6
    power = np.array(values["power"])
    if power_in_dbm:
        power = np.power(10.0, power / 10)
    dwell = values.get("dwell")
    return list(freq), list(power), (dwell[0] if dwell else None), finished, notes


class ListServer:
    def __init__(self, mxg, setup, calibration, timing, absolute, seconds, use_dwell, mode="production",
                 once_ms=100.0, on_ms=50.0, gap_ms=0.0, passes=1, say=print):
        self.mxg, self.setup, self.calibration, self.timing = mxg, setup, calibration, timing
        self.absolute, self.seconds, self.use_dwell, self.say = absolute, seconds, use_dwell, say
        self.mode, self.on_ms, self.gap_ms, self.passes = mode, on_ms, gap_ms, passes
        self.play_ms = once_ms if mode == "once" else None
        self.cycler = None
        self.on = False  # card running
        self.cw_dbm = None
        self.last_message = None
        self.run_id, self.fields = None, None
        self.count = 0
        self.lock = threading.Lock()

    def play(self, freq_mhz, power_mw, dwell_s, label):
        """Drive a profile; returns the drive, raises Refused / DriveError."""
        profile, notes = trig.to_profile(freq_mhz, power_mw, label, self.absolute)
        timing = self.timing
        if self.use_dwell and dwell_s:
            timing = replace(timing, bin_us=dwell_s * 1e6)
        drive = profile_to_drive(profile, timing, self.setup, self.calibration)
        for note in notes + drive.notes:
            self.say(f"  note: {note}")
        fm, am = build_waveforms(drive, self.calibration)
        n = len(drive.freq_mhz)
        what = (f"{n} bins {drive.freq_mhz.min():.4f}-{drive.freq_mhz.max():.4f} MHz, {drive.power_dbm.min():.2f} to "
                f"{drive.power_dbm.max():.2f} dBm, pass {drive.pass_us / 1e3:.3f} ms")
        if self.run_id is None:
            self.run_id = new_run_id("list")
        run_s = drive.pass_us * self.passes / 1e6 if self.mode == "single" else (
            self.play_ms / 1e3 if self.play_ms else (self.seconds or None))
        self.fields = run_fields(drive, timing, self.setup, self.calibration, label, run_s)
        self.count += 1
        name = f"list_{self.run_id.rsplit('_', 1)[0]}_{self.count:04d}"
        trig.save_received(trig.RECEIVED_DIR / f"{name}.csv", drive.freq_mhz, np.power(10.0, drive.power_dbm / 10),
                           label, ["as driven: the strongest bin at its level, bins far below left out"])
        self.name = name
        if self.mode == "single":
            self.play_single(drive, fm, am, what)
        elif self.play_ms:
            self.play_once(drive, fm, am, what)
        elif self.cycling():
            if not self.on:
                self.mxg.configure_mxg(drive.cw_dbm, self.calibration)
                self.mxg.start(fm, am)
                self.on = True
            elif drive.cw_dbm != self.cw_dbm or not self.mxg.update_waveforms(fm, am):
                self.mxg.change_waveforms(fm, am, drive.cw_dbm, self.calibration)
            if self.cycler is None or not self.cycler.is_alive():
                self.cycler = threading.Thread(target=self.cycle, daemon=True)
                self.cycler.start()
            log_event("on", self.run_id, **self.fields)
            self.say(f"  driving {what}, test: RF on {self.on_ms:g} ms, off {self.gap_ms:g} ms")
            self.say(f"{time.strftime('%H:%M:%S')} {label.replace('tcp:', 'profile from ')}: DRIVEN {n} bins: "
                     f"run {name}, cycling")
        else:
            if not self.on:
                self.mxg.configure_mxg(drive.cw_dbm, self.calibration)
                self.mxg.start(fm, am)
                self.on = True
            elif drive.cw_dbm != self.cw_dbm or not self.mxg.update_waveforms(fm, am):
                self.mxg.change_waveforms(fm, am, drive.cw_dbm, self.calibration)
            log_event("on", self.run_id, **self.fields)
            self.say(f"  driving {what}")
            self.say(f"{time.strftime('%H:%M:%S')} {label.replace('tcp:', 'profile from ')}: DRIVEN {n} bins: "
                     f"run {name}, driving")
        self.cw_dbm = drive.cw_dbm
        self.last_message = time.monotonic()
        return drive

    def rf_output(self, on):
        """MXG RF output on/off; the card keeps running."""
        gen = getattr(self.mxg, "gen", None)
        if gen is None:  # dry run
            self.say(f"[dry run] RF output {'on' if on else 'off'}")
            return
        gen.write(f"OUTPut:STATe {'ON' if on else 'OFF'}")
        gen.query("*OPC?")

    def cycling(self):
        return self.mode == "test" and self.gap_ms > 0

    def cycle(self):
        """Test mode: RF on on_ms, off gap_ms; prints measured times every 10 s."""
        quiet = getattr(self.mxg, "gen", None) is None
        on_times, gap_times, t_report = [], [], time.monotonic() + 10
        t_next = time.perf_counter()
        last_off = None
        while True:
            with self.lock:
                if not self.on:
                    break
                self.switch(True, quiet)
                if not self.cycling():
                    break
            t_on = time.perf_counter()
            if last_off is not None:
                gap_times.append((t_on - last_off) * 1e3)
            t_next += self.on_ms / 1e3
            wait_until(t_next)
            with self.lock:
                if not self.on or not self.cycling():
                    break
                self.switch(False, quiet)
            last_off = time.perf_counter()
            on_times.append((last_off - t_on) * 1e3)
            t_next += self.gap_ms / 1e3
            wait_until(t_next)
            if time.perf_counter() - t_next > 0.5:  # far behind: restart the schedule
                t_next = time.perf_counter()
            if time.monotonic() > t_report and on_times:
                self.say(f"{time.strftime('%H:%M:%S')} TEST CYCLE: {len(on_times)} cycles, RF on "
                         + stats(on_times) + ", gap " + (stats(gap_times) if gap_times else "-")
                         + f" (set {self.on_ms:g} / {self.gap_ms:g} ms)")
                on_times, gap_times, t_report = [], [], time.monotonic() + 10

    def switch(self, on, quiet):
        if quiet:
            return
        self.rf_output(on)

    def play_once(self, drive, fm, am, what):
        """RF on for play_ms with this profile, then off."""
        if not self.on:
            self.mxg.configure_mxg(drive.cw_dbm, self.calibration)
            self.mxg.start(fm, am)
            self.on = True
        elif drive.cw_dbm != self.cw_dbm or not self.mxg.update_waveforms(fm, am):
            self.mxg.change_waveforms(fm, am, drive.cw_dbm, self.calibration)
        else:  # wait for the new pass to reach the output
            time.sleep(getattr(self.mxg, "queue_s", 0.005) + drive.pass_us * 1e-6)
            self.rf_output(True)
        t_on = time.perf_counter()
        log_event("on", self.run_id, **self.fields)
        time.sleep(self.play_ms / 1e3)
        self.rf_output(False)
        on_ms = (time.perf_counter() - t_on) * 1e3
        log_event("off", self.run_id, **self.fields)
        self.say(f"  driven {what}: RF on {on_ms:.1f} ms, now off")
        self.say(f"{time.strftime('%H:%M:%S')} {self.fields['profile'].replace('tcp:', 'profile from ')}: DRIVEN "
                 f"{len(drive.freq_mhz)} bins: run {self.name}, RF on {on_ms:.1f} ms, now off")

    def play_single(self, drive, fm, am, what):
        """The passes once, AM dark before and after, then RF off."""
        if drive.cw_dbm != self.cw_dbm:
            self.mxg.configure_mxg(drive.cw_dbm, self.calibration)
        log_event("on", self.run_id, **self.fields)
        played_s = self.mxg.play_once(fm, am, self.passes)
        log_event("off", self.run_id, **self.fields)
        self.say(f"  driven {what}: {self.passes} pass(es), {played_s * 1e3:.3f} ms, now off")
        self.say(f"{time.strftime('%H:%M:%S')} {self.fields['profile'].replace('tcp:', 'profile from ')}: DRIVEN "
                 f"{len(drive.freq_mhz)} bins: run {self.name}, {self.passes} pass(es), now off")

    def tick(self):
        """RF off --seconds after the last message."""
        if self.on and self.seconds and time.monotonic() - self.last_message > self.seconds:
            self.rf_off(f"{self.seconds:g} s without a new profile" + (": card stopped" if self.play_ms else ""))

    def set_test(self, on_ms, gap_ms):
        """New test times, from the next switch."""
        start = not self.cycling()
        self.on_ms, self.gap_ms = on_ms, gap_ms
        if self.mode != "test" or not self.on:
            return
        if start and self.cycling():
            self.cycler = threading.Thread(target=self.cycle, daemon=True)
            self.cycler.start()

    def rf_off(self, why):
        if self.on:
            self.mxg.stop()
            self.on = False
            if self.run_id and not self.play_ms:
                log_event("off", self.run_id, **(self.fields or {}))
            self.run_id = None
            self.say(f"{time.strftime('%H:%M:%S')} RF off: {why}")


def wait_until(t):
    """Sleep to 2 ms before t, then spin."""
    while True:
        left = t - time.perf_counter()
        if left <= 0:
            return
        time.sleep(left - 0.002 if left > 0.003 else 0)


def stats(ms):
    return f"{sum(ms) / len(ms):.1f} ms (min {min(ms):.1f}, max {max(ms):.1f})"


def handle(server, soc, peer, power_in_dbm, say):
    """One client until it closes; answers only FINISHED?."""
    stop, rest, lines = threading.Event(), b"", []
    try:
        while True:
            line, rest, alive = trig.read_line(soc, stop, rest)
            if line is None:
                break
            if line.strip().upper() != "EOT":
                lines.append(line)
                continue
            message, lines = lines, []
            clock = time.strftime("%H:%M:%S")
            answer = "FINISHED"
            try:
                freq, power, dwell, finished, notes = parse_message(message, power_in_dbm)
                for note in notes:
                    say(f"  note: {note}")
                say(f"{clock} profile from {peer}: {len(freq)} bins")
                with server.lock:
                    server.play(freq, power, dwell, f"tcp:{peer}")
            except (trig.Refused, DriveError) as e:
                finished = any(m.strip().upper() == "FINISHED?" for m in message)
                answer = f"REFUSED: {e}"
                say(f"{clock} profile from {peer} refused: {e}")
            except MxgError as e:
                finished = any(m.strip().upper() == "FINISHED?" for m in message)
                answer = f"REFUSED: generator: {e}"
                say(f"{clock} generator error: {e}")
                with server.lock:
                    server.rf_off("generator error")
            if finished:
                try:
                    soc.sendall((answer + "\nEOT\n").encode())
                except OSError as e:
                    say(f"  could not answer {peer}: {e}")
    finally:
        soc.close()


def main():
    p = argparse.ArgumentParser(description="Old list-mode message format, driven on the MXG with FM + AM.")
    p.add_argument("--port", type=int, default=PORT)
    p.add_argument("--dry-run", action="store_true", help="no hardware: say what would be done")
    p.add_argument("--seconds", type=float, default=60.0,
                   help="RF off this long after the last message (default 60; 0: on until Ctrl+C); with --once-ms: "
                        "the card stops this long after the last message")
    p.add_argument("--mode", choices=("production", "test", "once", "single"), default=DRIVE_MODE,
                   help=f"default {DRIVE_MODE}. production: drive until the next profile; test: RF on --on-ms, off --gap-ms, "
                        "repeated; once: each profile gets RF for --once-ms, then RF off, then FINISHED; single: "
                        "each profile is driven for --passes passes, AM dark around them, then RF off, then FINISHED")
    p.add_argument("--passes", type=int, default=PASSES, help=f"single: passes per profile (default {PASSES})")
    p.add_argument("--on-ms", type=float, default=50.0, help="test: RF on this long each cycle (default 50)")
    p.add_argument("--gap-ms", type=float, default=0.0, help="test: RF off this long between (default 0: no gap)")
    p.add_argument("--once-ms", type=float, default=100.0,
                   help="once: RF on this long per profile (default 100)")
    p.add_argument("--bin-us", type=float, default=trig.BIN_US, help=f"dwell per bin, us (default {trig.BIN_US:g})")
    p.add_argument("--step-us", type=float, default=STEP_US,
                   help=f"time added to every bin for the MXG to move (default {STEP_US:g}); the bin holds its own FM and AM "
                        "during it, so a bin lasts step + dwell. Below 15: for tests")
    p.add_argument("--use-dwell", action="store_true", help="use the message's DWEL (s) as the dwell per bin instead")
    p.add_argument("--dbm", action="store_true", help="the POW values are dBm (default mW)")
    p.add_argument("--absolute", action="store_true", help="drive the powers as sent (default: strongest at --peak-dbm)")
    p.add_argument("--peak-dbm", type=float, default=trig.PEAK_DBM,
                   help=f"level of the strongest bin, dBm (default {trig.PEAK_DBM:g})")
    p.add_argument("--max-dbm", type=float, help="highest level allowed, dBm (default: max_dbm in rf_calibration.py)")
    p.add_argument("--am-delay-us", type=float,
                   help="delay of the AM against the FM, us (default: am_delay_us in rf_calibration.py); for tests")
    p.add_argument("--expert", action="store_true",
                   help=f"allow --max-dbm above {trig.SAFE_MAX_DBM:g} dBm (up to {trig.EXPERT_MAX_DBM:g}): tinySA padded")
    p.add_argument("--stop-on-stdin-close", action="store_true",
                   help="(the GUI) stop when the input closes; a JSON line {\"run_s\": S} changes --seconds")
    a = p.parse_args()

    setup, cal = load_calibration()
    if a.am_delay_us is not None:
        cal = replace(cal, am_delay_us=a.am_delay_us)
        print(f"AM delay {a.am_delay_us:g} us (rf_calibration.py has {load_calibration()[1].am_delay_us:g})")
    if a.max_dbm is not None:
        top = trig.EXPERT_MAX_DBM if a.expert else trig.SAFE_MAX_DBM
        if a.max_dbm > top:
            p.error(f"--max-dbm {a.max_dbm:g} is above {top:g} dBm" + ("" if a.expert else " (above that: --expert)"))
        setup = replace(setup, max_dbm=a.max_dbm)
    if not a.absolute and a.peak_dbm > setup.max_dbm:
        p.error(f"--peak-dbm {a.peak_dbm:g} is above the {setup.max_dbm:g} dBm limit")
    trig.PEAK_DBM = a.peak_dbm
    for name, v, lo in (("--once-ms", a.once_ms, 1), ("--on-ms", a.on_ms, 1), ("--gap-ms", a.gap_ms, 0)):
        if not lo <= v <= 60000:
            p.error(f"{name} must be between {lo} and 60000")
    if not 0 <= a.step_us <= 1000:
        p.error("--step-us must be between 0 and 1000")
    if not 1 <= a.passes <= 100000:
        p.error("--passes must be between 1 and 100000")
    timing = BinTiming(bin_us=a.bin_us, step_us=a.step_us)

    quit_event = threading.Event()

    def run(mxg):
        server = ListServer(mxg, setup, cal, timing, a.absolute, a.seconds, a.use_dwell, a.mode, a.once_ms, a.on_ms,
                            a.gap_ms, a.passes)
        if a.stop_on_stdin_close:
            def watch_stdin():  # end of input: stop
                for line in sys.stdin:
                    try:
                        change = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(change, dict) and "gap_ms" in change:
                        with server.lock:
                            server.set_test(float(change.get("on_ms", server.on_ms)), float(change["gap_ms"]))
                        print(f"test: RF on {server.on_ms:g} ms, off {server.gap_ms:g} ms" if server.gap_ms else
                              "test: no gap, RF stays on", flush=True)
                    if isinstance(change, dict) and "run_s" in change:
                        with server.lock:
                            server.seconds = float(change["run_s"])
                        print(f"RF off {server.seconds:g} s after the last profile" if server.seconds else
                              "RF stays on until stopped", flush=True)
                quit_event.set()
            threading.Thread(target=watch_stdin, daemon=True).start()
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("", a.port))
        listener.listen(4)
        listener.settimeout(0.5)
        print(f"waiting on port {a.port} for a profile (FREQ / POW lines, then EOT); nothing above {setup.max_dbm:g} "
              f"dBm, strongest bin " + ("as sent" if a.absolute else f"at {a.peak_dbm:g} dBm") + "; "
              + {"production": "production: each profile is driven until the next",
                 "test": f"test: RF on {a.on_ms:g} ms, off {a.gap_ms:g} ms" if a.gap_ms else "test: no gap",
                 "once": f"drive once: {a.once_ms:g} ms per profile",
                 "single": f"single: {a.passes} pass(es) per profile, then RF off"}[a.mode] + ". Ctrl+C to stop")
        try:
            while not quit_event.is_set():
                with server.lock:
                    server.tick()
                try:
                    soc, (peer, _) = listener.accept()
                except socket.timeout:
                    continue
                if not peer.startswith(trig.ALLOWED):
                    print(f"refused a connection from {peer}: not on the lab network")
                    soc.close()
                    continue
                threading.Thread(target=handle, args=(server, soc, peer, a.dbm, print), daemon=True).start()
            print("stopped (asked by the GUI)")
        except KeyboardInterrupt:
            print("stopped")
        finally:
            with server.lock:
                server.rf_off("server stopped")
            listener.close()

    if a.dry_run:
        run(trig.DryRunMxg(setup, print))
    else:
        try:
            with MxgDriver(setup) as mxg:
                run(mxg)
        except MxgError as e:
            raise SystemExit(str(e))


if __name__ == "__main__":
    main()
