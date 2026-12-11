# ssrf-loop

Each completed NMR event changes the RF power profile, as fast as possible, and every step of that loop is timed.

![The ssRF loop: NMR event to RF power profile](diagram/ssrf_loop.svg)

LabVIEW sends each completed event straight to the RF computer. There the profile is made from it (by a trained AI
model, or random, single frequency or sinusoidal) and played at once. A profile is 20 bins (frequency, power). The NI
card sweeps them continuously, 66.25 µs per bin (one pass 1.325 ms), by driving the MXG's FM input (frequency) and AM
input (level). A new profile is written into the running card, so the RF never stops.

## Layout

| folder | runs on | what |
|---|---|---|
| `rf/` | RF computer | `gui_run_power_profile.py` (the window for everything: profile choice, Trigger server, the four panels), `tcp_run_power_profile.py` (the server it starts), `run_power_profile.py` (one profile from the command line), and the modules they share |
| `rf/profiles/` | RF computer | profile CSVs (`freq_mhz,power_dbm` or `freq_mhz,power_mw`), for manual runs |
| `rf/tools/` | RF computer | `tinysa_sweeps.py` (the tinySA panel's reader), `set_cw.py` (one plain CW tone), FM offset check, tinySA capture scripts |
| `model/` | any, then RF computer | `power_model.py` (the network, load and predict), `train_dummy_model.py`; the trained `power_model.pth` is copied by hand, not in git |
| `profile_modes.py` | RF computer | random, single frequency and sinusoidal profiles |
| `labview/` | NMR computer | the trigger VI and how it is wired |
| `nmr/` | NMR computer | the older path: `nmr_send_power_profile.py` (client), `nmr_gui.py` (its window), `nmr_timing_monitor.py` |
| `PyComm/` | both | line-based TCP helpers |
| `tools/` | either | `inference_benchmark.py`: how fast a computer runs a model of a given size |

## Setup

```
git clone https://github.com/forhad-h2030/ssrf-loop.git
cd ssrf-loop
cp lab_settings_example.py lab_settings.py     # then put your lab's addresses in it
```

- RF computer: Python 3 with `numpy pyvisa nidaqmx PyQt6 pyqtgraph pyserial` (NI-DAQmx and NI-VISA drivers
  installed), and `torch` (CPU) for the AI model.
- NMR computer: nothing for the loop itself (LabVIEW only). For the older path: Python 3 with `numpy matplotlib`.
- Update later with `git pull`. Run data goes to `data/` next to the scripts and is not in git.

## The AI model

Train on any computer, copy the weights to the RF computer:

```
cd model
python train_dummy_model.py <folder of NMR data files>   # the QCV files; writes power_model.pth
# copy power_model.pth to ssrf-loop/model/ on the RF computer, then check it there:
python power_model.py power_model.pth                  # prints the 20 bins and the prediction time
```

The `.pth` file holds the weights only and is loaded with `weights_only=True`: a file can never run code. The dummy
model puts more power where the NMR signal is lower; one prediction takes about 0.05 ms.

## Running

1. **RF computer:** `cd rf && python gui_run_power_profile.py`.
   - **events →** chooses each event's profile: AI-inferred, random, single frequency or sinusoidal (with frequency,
     span, periods). **Apply mode** changes it while the server runs, from the next event.
   - **level** is the top power of every profile (1 dBm by default).
   - Press **Trigger server**.
2. **LabVIEW (NMR computer):** SendRFTrigger.vi sends `TRIG,<event numbers>` to the RF computer's address, port
   `11111`. RF-Soft-Trigger on. No script runs on the NMR computer.

Stop: press **Trigger server** again (RF off).

The window shows four panels, each with its own **show** box:

| panel | shows |
|---|---|
| profile | the profile played for the last event, and how it was made |
| NMR event | the event's signal against frequency (hover for values), when it completed, its event to RF time |
| timing | each step's time per event, and the time between events, as mean ± spread over N events |
| tinySA | the spectrum: centre, span, points, RBW, average, instant / max hold / min hold, save CSV |

With the NMR event and timing panels both hidden, the server sends no results: it only plays. **details** opens the bin
table, time per bin and the server's messages; it opens by itself when something goes wrong. The status line shows the
events played, and in amber any event not played and why.

The tinySA is read by `rf/tools/tinysa_sweeps.py`, a program of its own at low priority, and the server runs at a
higher priority, so the tinySA and the window's drawing never delay the loop. If the tinySA cannot be opened, the
panel says so in red, with what to do. Close any other tinySA window first: only one program can use its port.

## Timing (one line per event in the server's messages)

| step | from → to |
|---|---|
| read event | LabVIEW's message at the RF computer → its numbers read |
| make profile | the AI-inferred power profile, or the random, single or sinusoidal one |
| FM/AM synthesis | profile → the card's FM and AM voltage samples |
| card write | samples written into the running card |
| **event to RF** | LabVIEW's message at the RF computer → the card has the new profile |

Not included: LabVIEW's time before it sends, the network from the NMR computer (about 0.3 ms on the lab network),
and the samples already queued in the card (up to about 5 ms) before the new profile reaches its output.

## The older path (NMR client)

The profile can also be made on the NMR computer: SendRFTrigger.vi to `127.0.0.1`, port `11112`, and on the NMR
computer `cd nmr && python nmr_gui.py`, **Start client** (or `python nmr_send_power_profile.py --on-event`). The RF
computer runs the Trigger server as above; it plays the profiles the client sends.

## Safety

No bin goes above the level set in the RF GUI. Up to 3 dBm is allowed directly; above that, up to 10 dBm, only after
ticking **Expert** and confirming, and only with the tinySA protected by its pad (20 dB or more) and everything else on
the RF output able to take the power. These limits are for testing: for production, adjust them to what the setup
needs, and only after proper attenuation is in place.
