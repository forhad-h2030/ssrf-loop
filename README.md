# ssrf-loop

Each completed NMR event changes the RF power profile, as fast as possible, and every step of that loop is timed.

```
NMR computer                                             RF computer
LabVIEW saves an event → TRIG ─┐                         rf/tcp_run_power_profile.py (or the GUI's Trigger server)
nmr/nmr_send_power_profile.py ◄┘                           → FM/AM synthesis → NI PCIe-6321 → MXG N5181A FM/AM inputs
  read NMR event → make profile → send ───────────────────►  (CW 32.68 MHz, every bin's level by the AM)
```

A profile is 20 bins (frequency, power). The card sweeps them continuously, 66.25 µs per bin (one pass 1.325 ms), by
driving the MXG's FM input (frequency) and AM input (level). A new profile is written into the running card, so the
RF never stops. No bin goes above +1 dBm.

## Layout

| folder | runs on | what |
|---|---|---|
| `rf/` | RF computer | `tcp_run_power_profile.py` (server), `gui_run_power_profile.py` (manual profiles, offset check, Trigger server button), `run_power_profile.py` (one profile from the command line), and the modules they share |
| `rf/profiles/` | RF computer | profile CSVs (`freq_mhz,power_dbm` or `freq_mhz,power_mw`) |
| `rf/tools/` | RF computer | FM offset check, profile makers, tinySA capture scripts |
| `nmr/` | NMR computer | `nmr_send_power_profile.py` (client), `nmr_timing_monitor.py` (live timing plot) |
| `labview/` | NMR computer | the trigger VI and how it is wired |
| `PyComm/` | both | line-based TCP helpers |
| `tools/` | either | `inference_benchmark.py`: how fast a computer runs a model of a given size |

## Setup (both computers)

```
git clone <this repository> ssrf-loop
cd ssrf-loop
cp lab_settings_example.py lab_settings.py     # then put your lab's addresses in it
```

- RF computer: Python 3 with `numpy pyvisa nidaqmx PyQt6 pyqtgraph` (NI-DAQmx and NI-VISA drivers installed);
  `pyserial` for the tinySA tools.
- NMR computer: Python 3 with `numpy matplotlib`.
- Update later with `git pull`. Run data goes to `data/` next to the scripts and is not in git.

## Running

1. **RF computer:** `cd rf && python gui_run_power_profile.py`, then press **Trigger server**
   (or without the GUI: `python tcp_run_power_profile.py --absolute --max-dbm 1 --fixed-cw 1`).
2. **NMR computer:** `cd nmr && python nmr_send_power_profile.py --on-event --watch <folder the QCV files go to>`,
   and optionally `python nmr_timing_monitor.py` in a second terminal.
3. **LabVIEW:** SendRFTrigger.vi set to `127.0.0.1`, port `11112`; RF-Soft-Trigger on.

Stop: Ctrl+C on the NMR client (RF off), then the Trigger server button.

The profile for each event comes from `make_profile(event)` in `nmr/nmr_send_power_profile.py`: random for now,
later made from the event's information. It receives the event's number, its 27 header numbers and its points.

## Timing (one line and one CSV row per event)

| step | from → to |
|---|---|
| read NMR event | TRIG at the client → the new event read from the QCV file |
| make profile | `make_profile(event)` |
| protocol delay | profile sent → whole message at the RF computer |
| FM/AM synthesis | profile → the card's FM and AM voltage samples |
| card write | samples written into the running card |
| **event to RF** | TRIG at the client → the card has the new profile (measured directly, clocks matched by PING) |
| reply | the RF computer's answer back to the client, after the change |

Not included: LabVIEW's time before it sends TRIG, and the samples already queued in the card (up to about 5 ms)
before the new profile reaches its output.

## Safety

- The server refuses any profile above `--max-dbm` (1 dBm), and the client never sends one.
- With `--fixed-cw 1` the MXG stays at +1 dBm and the AM can only lower the level.
- RF goes off on Ctrl+C in the client, on STOP, when the server stops, and when the GUI's server button is released.
