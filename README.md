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
| `nmr/` | NMR computer | older path, profile made on the NMR computer: `nmr_send_power_profile.py` (client), `nmr_gui.py` (its window), `nmr_timing_monitor.py` |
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
- NMR computer: nothing for the loop itself (LabVIEW only). For the scripts in `nmr/`: Python 3 with `numpy matplotlib`.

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
   - **events →** chooses each event's profile: AI-inferred, random, single frequency, sinusoidal (with frequency,
     span, periods) or equal lines. **forward / reverse** is the order the card plays the bins (low to high
     frequency, or high to low). **Apply mode** changes them while the server runs, from the next event.
   - **equal lines** checks the drive: 20 lines of the same power over the span (400 kHz around 32.68 MHz, 21 kHz
     apart). Measured forward and reverse, every line should read the same; power that moves with the order is a
     drive timing error.
   - **level** is the top power of every profile (1 dBm by default).
   - **run** turns the RF off when no new event has come for that long (each event starts it again); **until
     Stop** keeps the last profile on.
   - Press **Trigger server**.
2. **LabVIEW (NMR computer):** RF-Soft-Trigger on and **Save** on (see "The RF trigger" below). No script runs on
   the NMR computer.

Stop: press **Trigger server** again (RF off).

The window shows four panels, each with its own **show** box:

| panel | shows |
|---|---|
| profile | the profile played for the last event, and how it was made |
| NMR event | the event's signal against frequency (hover for values), when it completed, its event to RF time |
| timing | each step's time per event, the time between events and the margin, as mean ± spread over N events (**Clear** starts them afresh) |
| tinySA | the spectrum: centre, span, points, RBW, average, instant / max hold / min hold, save CSV |

## The RF trigger

![How a sweep triggers the RF](diagram/rf_trigger.svg)

Every sweep the NMR program saves sends one line to the RF computer, and the RF plays a new profile for it:

- **Before measuring,** NMRFMswitch.vi reads the time (`t_start`) and keeps it in the global **Sweep start**.
- **After saving,** SaveData.vi calls **SendRFTrigger.vi**, which sends `TRIG,` + the sweep's numbers, then
  `;t_start,t_send` (`t_send` read just before sending). It runs only with **RF-Soft-Trigger** on and only when the
  sweep is saved (**Save** on). The NMR program does not wait: the next sweep starts right away.
- **The RF computer** reads the line, makes the profile (AI-inferred or the mode chosen), synthesizes the FM/AM
  waveforms and writes them to the NI card, about 6 ms in all. The steps' times show in the RF GUI's Timing panel.
- **Margin:** with `t_send` the server matches the two computers' clocks, then reports how long before the next
  sweep began measuring the RF was ready (card write, plus the samples queued in the card, plus one pass). Below
  0 the start of that sweep was measured on the old profile. It is the bottom plot of the Timing panel.

SendRFTrigger.vi needs the RF computer's address and the trigger port; the RF GUI shows the port in **Messages**
when the server starts ("waiting on port ..."). The server answers only computers on the lab network
(`lab_settings.py`, not in git). LabVIEW details: [labview/README.md](labview/README.md).

## Safety

No bin goes above the level set in the RF GUI. Up to 3 dBm is allowed directly; above that, up to 10 dBm, only after
ticking **Expert** and confirming. These limits are for testing: for production, adjust them to what the setup
needs, and only after proper attenuation is in place.
