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
- **Address and port:** the RF computer, port `11111` (the Trigger server started by the RF GUI). For the older
  path (profile made on the NMR computer by `nmr/nmr_send_power_profile.py --on-event`): `127.0.0.1`, port `11112`.

An unreachable address costs at most the 50 ms timeout per event; errors are cleared, so the NMR program is not
affected.
