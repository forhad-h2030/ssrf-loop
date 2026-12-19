# LabVIEW trigger

Each saved sweep sends one line to the RF computer: `TRIG,<event numbers>(end of line);<t_start>,<t_send>`.

![The two VIs of the RF trigger](../diagram/labview_vis.svg)

- **NMRFMswitch.vi:** `t_start` (High Resolution Relative Seconds) before the data-taking loop, into the global **Sweep start**.
- **SendRFTrigger.vi** (in SaveData.vi): sends the line when **RF-Soft-Trigger** and **Save** are on. Its file path comes from the same wire as the last Write To Spreadsheet File, so the two run side by side and the RF does not wait for the file write. Address and port: the RF computer, the port the RF GUI shows in Messages.

## In the RF scripts

1. [`serve()`](https://github.com/forhad-h2030/ssrf-loop/blob/main/rf/tcp_run_power_profile.py#L642): accepts the connection (lab network only)
2. [`connection()`](https://github.com/forhad-h2030/ssrf-loop/blob/main/rf/tcp_run_power_profile.py#L603): reads the line
3. [`event_trigger()`](https://github.com/forhad-h2030/ssrf-loop/blob/main/rf/tcp_run_power_profile.py#L316): the event → [`make_profile()`](https://github.com/forhad-h2030/ssrf-loop/blob/main/rf/tcp_run_power_profile.py#L277) → [`put_on()`](https://github.com/forhad-h2030/ssrf-loop/blob/main/rf/tcp_run_power_profile.py#L509) → [`update_waveforms()`](https://github.com/forhad-h2030/ssrf-loop/blob/main/rf/mxg_driver.py#L136) (NI card, MXG)
4. [`event_stamps()`](https://github.com/forhad-h2030/ssrf-loop/blob/main/rf/tcp_run_power_profile.py#L433), [`margin()`](https://github.com/forhad-h2030/ssrf-loop/blob/main/rf/tcp_run_power_profile.py#L456): the time left after the trigger (`t_start` of the next sweep − `t_send`), and the margin (clocks matched with `t_send`)
5. [`read_results()`](https://github.com/forhad-h2030/ssrf-loop/blob/main/rf/gui_run_power_profile.py#L1699): the RF GUI shows it (Timing panel)
