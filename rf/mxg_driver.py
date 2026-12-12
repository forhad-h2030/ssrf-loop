"""The only module that talks to hardware: the Agilent MXG N5181A (LAN) and the NI PCIe-6321 card.
    card ao0 -> MXG rear FM input (frequency)    card ao1 -> MXG rear AM input (level, exponential AM)

    with MxgDriver(setup) as mxg:              # connects; on leaving, RF off and both inputs at 0 V, always
        mxg.configure_mxg(drive.cw_dbm, calibration)
        mxg.start(fm_wave, am_wave)            # card first, then RF on
        ...
        mxg.stop()

Problems raise MxgError. Messages go through `say` (print by default; the GUI passes its own).
"""
import time

import numpy as np


class MxgError(RuntimeError):
    """The MXG refused a command or could not be reached; RF stays off."""


class MxgDriver:
    def __init__(self, setup, say=print):
        self.setup = setup
        self.say = say
        self.gen = None
        self.task = None
        self.card_used = False  # once the card has driven the inputs, stop() returns them to 0 V
        self.samples = 0  # samples per pass in the running card buffer

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        self.close()

    def connect(self):
        import pyvisa
        self.gen = pyvisa.ResourceManager().open_resource(self.setup.mxg_address, timeout=10000)
        self.gen.read_termination = self.gen.write_termination = "\n"
        idn = self.gen.query("*IDN?").strip()
        self.say(f"generator: {idn}")
        return idn

    def check_mxg_errors(self, what, fatal=True):
        """Empty the MXG's error queue; report it. fatal: raise MxgError if there was an error."""
        errs = []
        while True:
            e = self.gen.query("SYSTem:ERRor?").strip()
            if e.startswith("+0") or e.startswith("0"):
                break
            errs.append(e)
        self.say(f"{what}: " + ("no error" if not errs else "; ".join(errs)))
        if errs and fatal:
            raise MxgError("the generator refused a command, RF stays off")
        return not errs

    def configure_mxg(self, cw_dbm, calibration, fm_on=True, am_on=True):
        """Reset, CW at the centre (moved by the FM offset), FM from the rear FM input and exponential AM from the rear
        AM input, both DC coupled. RF stays off."""
        s, gen = self.setup, self.gen
        cw_hz = (s.center_mhz * 1e3 - calibration.fm_offset_khz) * 1e3
        for cmd in ("*RST", "*CLS", "OUTPut:STATe OFF", f"POWer {min(cw_dbm, s.max_dbm):.2f} dBm",
                    f"FREQuency {cw_hz:.0f} Hz"):
            gen.write(cmd)
        gen.query("*OPC?")
        self.check_mxg_errors("reset and CW")
        deviation_hz = s.span_khz * 1e3 / 2 / s.fm_volts_at_edge
        for cmd in (f"FM1:SOURce {s.fm_input}", f"FM1:DEViation {deviation_hz:.0f} Hz",
                    f"FM1:EXTernal{s.fm_input[-1]}:COUPling DC", "FM1:STATe ON"):
            gen.write(cmd)
        gen.query("*OPC?")
        self.check_mxg_errors(f"FM from {s.fm_input}, {deviation_hz / 1e3:g} kHz per volt")
        for cmd in (f"AM1:SOURce {s.am_input}", "AM1:TYPE EXPonential", f"AM1:DEPTh:EXPonential {s.am_depth_db:g} dB",
                    f"AM1:EXTernal{s.am_input[-1]}:COUPling DC", "AM1:STATe ON"):
            gen.write(cmd)
        gen.query("*OPC?")
        if not self.check_mxg_errors(f"exponential AM from {s.am_input}, depth {s.am_depth_db:g} dB", fatal=False):
            raise MxgError("this MXG refused exponential AM")
        if not am_on:
            gen.write("AM1:STATe OFF")
            self.say("AM off: level is the plain CW level")
        if not fm_on:
            gen.write("FM1:STATe OFF")
            self.say(f"FM off: carrier at the plain CW frequency {cw_hz / 1e6:.4f} MHz")
        gen.write("OUTPut:MODulation:STATe ON")
        gen.query("*OPC?")
        self.check_mxg_errors("modulation on")
        for q in ("FM1:SOURce?", "FM1:DEViation?", "AM1:SOURce?", "AM1:TYPE?", "POWer?", "FREQuency?"):
            self.say(f"  {q:16} {gen.query(q).strip()}")

    def _load_card(self, fm_wave, am_wave):
        """Load one pass into the card and repeat it continuously."""
        import nidaqmx
        from nidaqmx.constants import AcquisitionType
        wave = np.vstack([fm_wave, am_wave])
        self.card_used = True
        self.samples = wave.shape[1]
        self.task = nidaqmx.Task()
        for ch in (self.setup.fm_channel, self.setup.am_channel):
            self.task.ao_channels.add_ao_voltage_chan(ch, min_val=-1.0, max_val=1.0)
        self.task.timing.cfg_samp_clk_timing(rate=self.setup.rate_hz, sample_mode=AcquisitionType.CONTINUOUS,
                                             samps_per_chan=wave.shape[1])
        self.task.write(wave, auto_start=False)
        self.task.start()
        try:  # samples waiting in the card's output memory: a new pass reaches the output only after them
            queued = int(self.task.out_stream.output_onbrd_buf_size)
        except Exception:
            queued = 4095  # PCIe-6321: 8191-sample AO memory shared by the 2 channels
        self.queue_s = queued / self.setup.rate_hz

    def _stop_card(self):
        if self.task is not None:
            self.task.stop()
            self.task.close()
            self.task = None

    def start(self, fm_wave, am_wave):
        """Load one pass into the card, repeat it continuously, then switch RF on (frequency and level are steered
        before RF comes on)."""
        self._load_card(fm_wave, am_wave)
        time.sleep(0.2)
        self.gen.write("OUTPut:STATe ON")
        self.check_mxg_errors("RF on")

    def change_offset(self, cw_dbm, calibration):
        """While running: move the CW frequency to a new FM offset (and set the CW level). The card keeps running and
        RF stays on."""
        s = self.setup
        cw_hz = (s.center_mhz * 1e3 - calibration.fm_offset_khz) * 1e3
        self.gen.write(f"POWer {min(cw_dbm, s.max_dbm):.2f} dBm")
        self.gen.write(f"FREQuency {cw_hz:.0f} Hz")
        self.gen.query("*OPC?")
        self.check_mxg_errors(f"CW now {cw_hz / 1e6:.6f} MHz, {min(cw_dbm, s.max_dbm):.2f} dBm")

    def update_waveforms(self, fm_wave, am_wave):
        """While running, a pass of the same length: write it into the running card buffer. The card never stops and RF
        stays on; the new pass takes over as the card works through the buffer (within about one pass; the pass during
        the change can be part old, part new). The MXG is not touched, so the CW level must stay the same.
        Returns False when it cannot be done this way (no card running, different length): use change_waveforms."""
        if self.task is None or len(fm_wave) != self.samples:
            return False
        self.task.write(np.vstack([fm_wave, am_wave]), auto_start=False, timeout=1.0)
        return True

    def change_waveforms(self, fm_wave, am_wave, cw_dbm, calibration):
        """While running: new bins or timing. RF is muted while the card is reloaded (a fraction of a second), so no
        power goes out at a half-changed setting; the MXG keeps its modulation setup."""
        self.gen.write("OUTPut:STATe OFF")
        self.gen.query("*OPC?")
        try:
            self._stop_card()
            self.change_offset(cw_dbm, calibration)
            self._load_card(fm_wave, am_wave)
            time.sleep(0.05)
        finally:
            if self.task is not None:  # only back on if the card is running the new waveforms
                self.gen.write("OUTPut:STATe ON")
        self.check_mxg_errors("RF on with the new waveforms")

    def hold(self, fm_volts, am_volts):
        """Hold both inputs at fixed volts (calibration checks), then RF on."""
        n = 1000
        self.start(np.full(n, fm_volts), np.full(n, am_volts))

    def stop(self):
        """RF off, card stopped, both inputs left at 0 V. Safe to call more than once."""
        if self.gen is not None:
            self.gen.write("OUTPut:STATe OFF")
        if self.card_used:
            import nidaqmx
            self._stop_card()
            self.card_used = False
            with nidaqmx.Task() as z:
                for ch in (self.setup.fm_channel, self.setup.am_channel):
                    z.ao_channels.add_ao_voltage_chan(ch, min_val=-1.0, max_val=1.0)
                z.write([0.0, 0.0], auto_start=True)

    def close(self):
        try:
            self.stop()
        finally:
            if self.gen is not None:
                self.gen.close()
                self.gen = None
