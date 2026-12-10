# LabVIEW trigger

`SendRFTrigger.vi` sends one line, `TRIG`, over TCP each time the NMR program has saved an event. Put the VI file
in this folder.

- **Inside:** TCP Open Connection (address, port, timeout 50 ms) → TCP Write (`TRIG` + end of line) → TCP Close
  Connection → Clear Errors. All of it sits in the True case of a case structure.
- **Case selector:** a global read node of the **RF-Soft-Trigger** switch on the NMR control panel (Global 2.vi),
  so the trigger can be switched off without stopping anything.
- **Where:** in SaveData.vi, after the last Write To Spreadsheet File. Its `new file path` output is wired to the
  VI's `file path in`, so the trigger is sent only once the event is in the file.
- **Address and port**, depending on the client's mode:

  | client mode | address | port |
  |---|---|---|
  | `--on-event` (profile made from each event) | `127.0.0.1` | `11112` |
  | `--triggered` (profile armed ahead) | the RF computer | `11111` |

An unreachable address costs at most the 50 ms timeout per event; errors are cleared, so the NMR program is not
affected.
