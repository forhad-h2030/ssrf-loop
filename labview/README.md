# LabVIEW trigger

Each saved NMR sweep sends one line to the RF computer, which plays a new power profile for it. LabVIEW only
sends; everything else happens in the RF scripts.

![The two VIs of the RF trigger](../diagram/labview_vis.svg)

1. **NMRFMswitch.vi** reads **High Resolution Relative Seconds** just before the data-taking loop (`t_start`) and
   writes it to the global **Sweep start** (Global 2.vi).
2. **SendRFTrigger.vi**, called by SaveData.vi once the sweep is in the data file, sends one line:

       TRIG,<event numbers>(end of line);<t_start>,<t_send>

   It runs only with the **RF-Soft-Trigger** global on, and only when the sweep is saved. Address and port: the RF
   computer, and the port the RF GUI shows in Messages when its Trigger server starts.

## Where the line goes in the RF scripts

| step | code |
|---|---|
| accept the connection (lab network only, `lab_settings.py`) | `rf/tcp_run_power_profile.py`: `serve()` |
| read the line, also when the times come after the line end | `connection()` |
| parse the event, make the 20-bin profile (AI model or the mode chosen) | `ProfileServer.event_trigger()` → `event_from_numbers()`, `make_profile()` (`model/power_model.py`, `profile_modes.py`) |
| FM/AM waveforms to the NI card, RF on the MXG | `prepare()`, `put_on()` → `rf/mxg_driver.py` |
| match the clocks with `t_send`, work out the margin | `event_stamps()`, `margin()` |
| results to the RF GUI (UDP): profile, timing, margin | `rf/gui_run_power_profile.py`: `read_results()` |

Without the `;<t_start>,<t_send>` part the events still play; only the margin is missing.
