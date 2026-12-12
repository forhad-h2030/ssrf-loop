# LabVIEW trigger

`SendRFTrigger.vi` sends one line over TCP each time the NMR program has saved an event:
`TRIG,` followed by the event's numbers (SaveData.vi's array, the same one written to the NMR data file, as
`Array To Spreadsheet String`, `%.4f`, comma separated). The RF computer reads the event from this line, never from
the file. The array lacks the file's first 2 header numbers; the server fills them with nan.

- **Inside:** TCP Open Connection (address, port, timeout 50 ms) → TCP Write (`TRIG,<numbers>` + end of line) →
  TCP Close Connection → Clear Errors. All of it sits in the True case of a case structure.
- **Case selector:** a global read node of the **RF-Soft-Trigger** switch on the NMR control panel (Global 2.vi),
  so the trigger can be switched off without stopping anything.
- **Where:** in SaveData.vi, after the last Write To Spreadsheet File. Its `new file path` output is wired to the
  VI's `file path in`, so the line is sent only once the event is in the file.
- **Address and port:** the RF computer's address and the Trigger server's port (the RF GUI shows it in Messages
  when the server starts). For the older path (profile made on the NMR computer by
  `nmr/nmr_send_power_profile.py --on-event`): this computer, and that script's port.

## Margin: was the RF ready before the next acquisition?

Optional, adds no delay. Two times from **High Resolution Relative Seconds** (seconds, µs resolution) go at the end
of the line, after a semicolon:

    TRIG,<event numbers>(end of line);<t_start>,<t_send>

- `t_start`, in NMRFMswitch.vi: inside the # of Sweeps loop, read it just before the frequency-step loop ("Set D/A
  converters, collect data, step frequency upwards") and wire it into that loop's border, so it is read before the
  first ADC read (Netburner_cntlTCP.vi). Write it to a new global **Sweep start (s)** (DBL, in Global 2.vi).
  SaveData.vi is not changed.
- `t_send`, in SendRFTrigger.vi: High Resolution Relative Seconds. Format Into String `;%.6f,%.6f` with the
  global's value (t_start) and t_send, and wire it as a third input of the existing Concatenate Strings (after
  `TRIG,` and the numbers). Nothing else changes: the end of line that Array To Spreadsheet String puts after the
  numbers may stay, and no end of line is needed after the times.

The RF server matches the two clocks from `t_send` and the arrival times (to about 0.3 ms), then reports for each
event the **margin**: from the previous profile being wholly at the card's output (card write, plus the samples
queued in the card, plus one pass) to this event's acquisition start. Negative means the acquisition began on the
old profile. It shows in the RF GUI's timing panel, in amber on its status line, and as `margin_ms=` in the
server's messages. Lines without the semicolon part play as before.

An unreachable address costs at most the 50 ms timeout per event; errors are cleared, so the NMR program is not
affected.
