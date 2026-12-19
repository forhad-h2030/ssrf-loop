# ssrf-loop

Each NMR event from LabVIEW becomes an RF power profile, driven at once by the NI card through the MXG's FM
(frequency) and AM (level) inputs.

## Setup (RF computer, once)

```
git clone https://github.com/forhad-h2030/ssrf-loop.git
cd ssrf-loop
cp lab_settings_example.py lab_settings.py     # put your lab's addresses in it
```

- Python 3 with `numpy pyvisa nidaqmx PyQt6 pyqtgraph pyserial`, and `torch` for the AI model; NI-DAQmx and NI-VISA.
- Copy the trained `power_model.pth` into `model/` (not in git).

## Run

```
python rf/gui_run_power_profile.py
```

1. Choose the server: **Infer + drive** (LabVIEW's NMR events become profiles) or **Drive** (a client sends the profiles).
2. Set **level**, the highest RF power.
3. Press the server button. Press it again to stop: RF off.
4. Infer + drive: in LabVIEW, switch on **RF-Soft-Trigger** and **Save** ([wiring](labview/README.md)).
5. To see the RF, tick **scope** (RF OUT on CH1, 50 ohm) or **tinySA**.

## Safety

No bin goes above **level**. Above 3 dBm needs **Expert**: only with proper attenuation in place.
