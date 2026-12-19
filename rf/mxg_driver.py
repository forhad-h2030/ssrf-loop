"""The hardware: MXG N5181A (LAN) and NI PCIe-6321 (ao0 -> FM, ao1 -> AM). On exit: RF off, both outputs 0 V."""
import time

import numpy as np


DARK_AM_V = -1.0  # AM input at -1 V: nominally 40 dB down (AM depth); RF dark around a single run
LEAD_S = 1e-3  # dark lead before the first pass


class MxgError(RuntimeError):
    """MXG error; RF stays off."""


class MxgDriver:
    def __init__(self, setup, say=print):
        self.setup = setup
        self.say = say
        self.gen = None
        self.task = None
        self.card_used = False
        self.samples = 0
        self.writer = None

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
        """Read out the error queue; fatal: raise on an error."""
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
        """Reset; CW at centre minus FM offset; external FM and exponential AM, DC coupled; RF off."""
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
        """Load one pass; the card repeats it."""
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
        try:  # samples ahead of a new pass
            queued = int(self.task.out_stream.output_onbrd_buf_size)
        except Exception:
            queued = 4095  # 8191-sample AO memory, 2 channels
        self.queue_s = queued / self.setup.rate_hz
        try:  # ~2 ms faster than task.write
            from nidaqmx.stream_writers import AnalogMultiChannelWriter
            self.writer = AnalogMultiChannelWriter(self.task.out_stream, auto_start=False)
            self.writer.verify_array_shape = False
        except (ImportError, AttributeError, TypeError) as e:
            self.writer = None
            self.say(f"card: no stream writer ({e}), task.write is used")

    def _stop_card(self):
        self.writer = None
        if self.task is not None:
            self.task.stop()
            self.task.close()
            self.task = None

    def start(self, fm_wave, am_wave):
        """Card first, then RF on."""
        self._load_card(fm_wave, am_wave)
        time.sleep(0.2)
        self.gen.write("OUTPut:STATe ON")
        self.check_mxg_errors("RF on")

    def change_offset(self, cw_dbm, calibration):
        """New FM offset (and CW level) while running."""
        s = self.setup
        cw_hz = (s.center_mhz * 1e3 - calibration.fm_offset_khz) * 1e3
        self.gen.write(f"POWer {min(cw_dbm, s.max_dbm):.2f} dBm")
        self.gen.write(f"FREQuency {cw_hz:.0f} Hz")
        self.gen.query("*OPC?")
        self.check_mxg_errors(f"CW now {cw_hz / 1e6:.6f} MHz, {min(cw_dbm, s.max_dbm):.2f} dBm")

    def update_waveforms(self, fm_wave, am_wave):
        """Same-length pass into the running buffer, RF on. False if not possible: use change_waveforms."""
        if self.task is None or len(fm_wave) != self.samples or len(am_wave) != self.samples:
            return False
        wave = np.ascontiguousarray(np.vstack([fm_wave, am_wave]), dtype=np.float64)
        if self.writer is not None:
            try:
                self.writer.write_many_sample(wave, timeout=1.0)
                return True
            except (AttributeError, TypeError) as e:
                self.writer = None
                self.say(f"card: stream writer failed ({e}), back to task.write")
        self.task.write(wave, auto_start=False, timeout=1.0)
        return True

    def change_waveforms(self, fm_wave, am_wave, cw_dbm, calibration):
        """New bins or timing: RF muted while the card reloads."""
        self.gen.write("OUTPut:STATe OFF")
        self.gen.query("*OPC?")
        try:
            self._stop_card()
            self.change_offset(cw_dbm, calibration)
            self._load_card(fm_wave, am_wave)
            time.sleep(0.05)
        finally:
            if self.task is not None:
                self.gen.write("OUTPut:STATe ON")
        self.check_mxg_errors("RF on with the new waveforms")

    def play_once(self, fm_wave, am_wave, passes=1, before_start=None):
        """RF on with the AM dark, the passes driven once, dark again, RF off. Returns the seconds driven.
        before_start(): called with the RF on and dark, just before the card starts (arms the scope)."""
        import nidaqmx
        from nidaqmx.constants import AcquisitionType
        self.card_used = True
        lead = round(LEAD_S * self.setup.rate_hz)
        fm = np.concatenate([np.full(lead, fm_wave[0]), np.tile(fm_wave, passes), [fm_wave[-1]]])
        am = np.concatenate([np.full(lead, DARK_AM_V), np.tile(am_wave, passes), [DARK_AM_V]])
        with nidaqmx.Task() as z:
            for ch in (self.setup.fm_channel, self.setup.am_channel):
                z.ao_channels.add_ao_voltage_chan(ch, min_val=-1.0, max_val=1.0)
            z.write([float(fm[0]), DARK_AM_V], auto_start=True)
        self.gen.write("OUTPut:STATe ON")
        self.gen.query("*OPC?")
        self.check_mxg_errors("RF on (AM dark)")
        if before_start:
            before_start()
        with nidaqmx.Task() as t:
            for ch in (self.setup.fm_channel, self.setup.am_channel):
                t.ao_channels.add_ao_voltage_chan(ch, min_val=-1.0, max_val=1.0)
            t.timing.cfg_samp_clk_timing(rate=self.setup.rate_hz, sample_mode=AcquisitionType.FINITE,
                                         samps_per_chan=len(fm))
            t.write(np.vstack([fm, am]), auto_start=False)
            t.start()
            t.wait_until_done(timeout=10.0 + len(fm) / self.setup.rate_hz)
        self.gen.write("OUTPut:STATe OFF")
        self.gen.query("*OPC?")
        return (len(fm) - lead - 1) / self.setup.rate_hz

    def hold(self, fm_volts, am_volts):
        """Fixed volts on both inputs, RF on."""
        n = 1000
        self.start(np.full(n, fm_volts), np.full(n, am_volts))

    def stop(self):
        """RF off, card stopped, outputs 0 V."""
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
