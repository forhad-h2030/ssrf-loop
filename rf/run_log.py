"""The run log: every RF on and off goes to data/rf_events.jsonl (one JSON object per line), to line up runs with the
spectrum captures and the NMR data.

    run_id = new_run_id()
    log_event("on", run_id, profile="profile_x.csv", ...)
    runs = load_runs()          # one dict per run: the "on" fields plus t_on and t_off
"""
import json
from datetime import datetime
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data"
EVENTS = DATA_DIR / "rf_events.jsonl"


def new_run_id(mode="mxg"):
    return f"{datetime.now():%Y%m%d_%H%M%S}_{mode}"


def log_event(kind, run_id, **fields):
    DATA_DIR.mkdir(exist_ok=True)
    with open(EVENTS, "a") as f:
        f.write(json.dumps({"event_id": run_id, "kind": kind, "t": datetime.now().isoformat(), **fields}) + "\n")


def load_runs(path=EVENTS):
    """One dict per run, oldest first: the fields logged at "on", with t_on and t_off as datetimes (t_off None if the
    run has no "off", e.g. it is still on or the program was killed)."""
    runs = {}
    with open(path) as f:
        for line in f:
            if not line.strip():
                continue
            e = json.loads(line)
            t = datetime.fromisoformat(e["t"])
            if e["kind"] == "on":
                runs[e["event_id"]] = {**e, "t_on": t, "t_off": None}
            elif e["kind"] == "off" and e["event_id"] in runs:
                runs[e["event_id"]]["t_off"] = t
    return list(runs.values())


def run_fields(drive, timing, setup, calibration, label, seconds, fm_off=False):
    """What a profile run records at "on" and "off" (the analysis scripts read these names)."""
    n = len(drive.freq_mhz)
    return dict(mode="mxg", profile=label, seconds=seconds, rate=setup.rate_hz, offset_khz=calibration.fm_offset_khz,
                vmax=setup.fm_volts_at_edge, fm_gain=calibration.fm_gain, fm_off=fm_off, cw_dbm=round(drive.cw_dbm, 3),
                reverse=timing.reverse, am_delay_us=calibration.am_delay_us, bins=n, bin_us=round(drive.pass_us / n, 2),
                step_us=timing.step_us, bin_us_each=[round(float(u), 2) for u in drive.bin_us_each],
                time_weights=drive.time_weight.tolist(), levels_dbm=[round(float(d), 3) for d in drive.power_dbm],
                keep_average=timing.keep_average, pass_us=round(drive.pass_us, 2), targets_full=True,
                targets_dbm=[round(float(p), 3) for p in drive.power_over_pass_dbm])


def hold_fields(setup, calibration, label, seconds, cw_dbm, fm_off=False):
    """What a hold (fixed volts) records."""
    return dict(mode="mxg", profile=label, seconds=seconds, rate=setup.rate_hz, offset_khz=calibration.fm_offset_khz,
                vmax=setup.fm_volts_at_edge, fm_gain=calibration.fm_gain, fm_off=fm_off, cw_dbm=round(cw_dbm, 3))
