#!/usr/bin/env python3
"""Window for putting a power profile on the MXG's RF output, styled like the tinySA spectrum GUI.
    python gui_run_power_profile.py

Top bar (wraps onto more rows when the window is narrow): profile, bin timing, run length, FM offset, Start/Stop.
The plot shows the drive while you change settings (nothing touches the hardware until Start): each bin's level, or
its power over a pass, in mW or dBm; the table lists every bin, with the volts the card sends.
Hold 0 V + Save offset replace tools/check_offset.py: hold, read the line on the tinySA, type it in, save.
While a profile runs, change the FM offset, bin timing or even the profile and press Apply: an offset change only
moves the MXG's CW frequency (RF stays on); a timing or profile change reloads the card with RF muted for a moment.
Each Apply starts a new segment in the run log, so captures match the settings that were running.
Plot, table and messages sit in panes that can be dragged to any size.
Save as default keeps the settings (not the FM offset, which has Save offset) and the window layout for the next start;
Reset goes back to the built-in values.
Same modules as run_power_profile.py (rf_profile, rf_calibration, mxg_driver, run_log); every run is logged.
Trigger server (button): starts tcp_run_power_profile.py --absolute --max-dbm L --fixed-cw L (L: "level", 1 dBm by
default; above 3 dBm only after ticking Expert, which asks first: the tinySA needs its pad) as its own program, so
the NMR computer's ARM and LabVIEW's TRIG drive the RF exactly as when it runs in a terminal (same speed: this window
only reads what it prints). Meanwhile Start, Hold and Apply are off (one program drives the MXG), and the plot and table
show the last profile a trigger played, updated once a second. Press it again: RF off, server stopped.
"""
import queue
import re
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PyQt6.QtCore import QPoint, QProcess, QRect, QSettings, QSize, Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QLayout,
    QMainWindow, QMessageBox, QPlainTextEdit, QPushButton, QSplitter, QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout,
    QWidget,
)

from mxg_driver import MxgDriver
from rf_calibration import load_calibration, save_offset
from rf_profile import PROFILES_DIR, BinTiming, DriveError, build_waveforms, profile_to_drive, read_profile
from run_log import hold_fields, log_event, new_run_id, run_fields
from tcp_run_power_profile import BIN_US as SERVER_BIN_US, EXPERT_MAX_DBM, RECEIVED_DIR, SAFE_MAX_DBM, Refused, at_fixed_cw, \
    to_profile

# the tinySA GUI's palette: measured blue there, drive red here (as in the overlay plots)
DRIVE_COLOR, LINE_COLOR = "#d04040", "#2a78d6"
SURFACE, INK, INK_2 = "#fcfcfb", "#0b0b0b", "#52514e"
ON_COLOR, WARN_COLOR = "#1a8f5a", "#9a6700"
HOLD_LEVEL_DBM = -9.0  # the offset check: no pad needed in front of the tinySA
SERVER_SCRIPT = Path(__file__).resolve().with_name("tcp_run_power_profile.py")
MODEL_FILE = Path(__file__).resolve().parent.parent / "model" / "power_model.pth"  # copied here by hand, not in git
SERVER_DBM = 1.0  # the trigger server's level by default: the MXG sits there and no bin goes above it
PLAYED_LINE = re.compile(r"^(\S+) TRIG from \S+: PLAYED event (\S+): .*?run (\S+?),.*?"
                         r"(RF switched on|updated in place|reloaded), RF on it ([\d.]+) ms")
PLAY_LINE = re.compile(r"^answer: OK playing .*?run (\S+?),.*?(RF switched on|updated in place|reloaded), "
                       r"RF on it ([\d.]+) ms after the message")  # a profile played on arrival (client --watch)
MISSED_LINE = re.compile(r"nothing armed, RF unchanged \((\d+) missed of (\d+)\)")
SETTINGS = ("ssrf-loop", "gui_run_power_profile")  # Qt's per-user store (registry on Windows), not a file here


class FlowLayout(QLayout):
    """Lays its widgets out left to right and wraps to a new row when the window is too narrow."""

    def __init__(self, parent=None, spacing=10):
        super().__init__(parent)
        self.items = []
        self.setSpacing(spacing)

    def addItem(self, item):
        self.items.append(item)

    def count(self):
        return len(self.items)

    def itemAt(self, i):
        return self.items[i] if 0 <= i < len(self.items) else None

    def takeAt(self, i):
        return self.items.pop(i) if 0 <= i < len(self.items) else None

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._arrange(QRect(0, 0, width, 0), move=False)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._arrange(rect, move=True)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        size = QSize()
        for item in self.items:
            size = size.expandedTo(item.minimumSize())
        m = self.contentsMargins()
        return size + QSize(m.left() + m.right(), m.top() + m.bottom())

    def _arrange(self, rect, move):
        m = self.contentsMargins()
        r = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        x, y, row_height = r.x(), r.y(), 0
        for item in self.items:
            hint = item.sizeHint()
            if x + hint.width() > r.right() and row_height > 0:  # no room left on this row
                x, y, row_height = r.x(), y + row_height + self.spacing(), 0
            if move:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x += hint.width() + self.spacing()
            row_height = max(row_height, hint.height())
        return y + row_height - rect.y() + m.bottom()


def labelled(*parts):
    """One unit of the top bar: labels and widgets that stay together when the bar wraps."""
    box = QWidget()
    row = QHBoxLayout(box)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(4)
    for p in parts:
        row.addWidget(QLabel(p) if isinstance(p, str) else p)
    return box


def spin(lo, hi, value, decimals, suffix, step=1.0, special=None):
    box = QDoubleSpinBox()
    box.setRange(lo, hi)
    box.setDecimals(decimals)
    box.setValue(value)
    box.setSuffix(suffix)
    box.setSingleStep(step)
    if special:
        box.setSpecialValueText(special)  # shown at the minimum, e.g. "auto"
    return box


def style_plot(plot, bottom, left):
    if hasattr(plot, "setBackground"):  # a PlotWidget; a plot inside a layout takes the layout's background
        plot.setBackground(SURFACE)
    plot.showGrid(x=True, y=True, alpha=0.15)
    plot.setLabel("bottom", bottom, **{"font-size": "12pt"})
    plot.setLabel("left", left, **{"font-size": "12pt"})
    for axis in ("bottom", "left"):
        a = plot.getAxis(axis)
        a.setPen(INK_2)
        a.setTextPen(INK_2)
        a.setStyle(tickFont=QFont("Arial", 11))
        a.enableAutoSIPrefix(False)


def bin_steps(freq_mhz, values):
    """Step line: each bin a flat segment over its own width, in frequency order; a gap between bins breaks the line."""
    order = np.argsort(freq_mhz)
    f, y = np.asarray(freq_mhz)[order], np.asarray(values)[order]
    gaps = np.diff(f)
    gaps = gaps[gaps > 1e-9]  # bins at the same frequency (a single frequency profile) have no gap between them
    half = gaps.min() / 2 if len(gaps) else 0.001
    xs, ys = [], []
    for i in range(len(f)):
        if i and f[i] - f[i - 1] > 3 * half:
            xs.append(np.nan)
            ys.append(np.nan)
        xs += [f[i] - half, f[i] + half]
        ys += [y[i], y[i]]
    return np.array(xs), np.array(ys)


class DriveThread(QThread):
    """Talks to the MXG and the card away from the window, so the window stays responsive. RF stays on until the
    time is up or stop_flag is set; RF is always switched off at the end, also after an error."""
    message = pyqtSignal(str)
    rf_on = pyqtSignal(str)  # run id
    applied = pyqtSignal(str)  # run id of the new segment after a change
    done = pyqtSignal(str)  # empty, or the error

    def __init__(self, setup, calibration, cw_dbm, fields, seconds, waves=None, hold=None):
        super().__init__()
        self.setup, self.calibration, self.cw_dbm, self.fields = setup, calibration, cw_dbm, fields
        self.seconds, self.waves, self.hold = seconds, waves, hold
        self.stop_flag = threading.Event()
        self.changes = queue.Queue()  # ("offset", (cw_dbm, calibration), fields) or ("waveforms", (fm, am, cw_dbm, calibration), fields)

    def run(self):
        error, run_id, logged = "", new_run_id("mxg"), False
        try:
            with MxgDriver(self.setup, say=self.message.emit) as mxg:
                mxg.configure_mxg(self.cw_dbm, self.calibration)
                try:
                    if self.hold is not None:
                        mxg.hold(*self.hold)
                    else:
                        mxg.start(*self.waves)
                    log_event("on", run_id, **self.fields)
                    logged = True
                    self.rf_on.emit(run_id)
                    end = time.monotonic() + self.seconds if self.seconds else None  # 0: until Stop
                    while not self.stop_flag.is_set() and (end is None or time.monotonic() < end):
                        try:
                            kind, args, fields = self.changes.get(timeout=0.1)
                        except queue.Empty:
                            continue
                        if kind == "offset":
                            mxg.change_offset(*args)
                        else:
                            mxg.change_waveforms(*args)
                        log_event("off", run_id, **self.fields)  # the old settings end here
                        new_id = new_run_id("mxg")
                        run_id = new_id if new_id != run_id else run_id + "b"  # two changes in one second
                        self.fields = fields
                        log_event("on", run_id, **fields)
                        self.applied.emit(run_id)
                finally:
                    mxg.stop()
                    if logged:
                        log_event("off", run_id, **self.fields)
                    self.message.emit("RF off")
        except Exception as e:  # shown in the window; the driver has already switched RF off
            error = f"{type(e).__name__}: {e}"
        self.done.emit(error)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("RF power profile (MXG + NI card)")
        self.setup, self.cal = load_calibration()
        self.drive = None
        self.worker = None
        self.run_started = None
        self.running_hold = False
        self.applied = None  # (profile, timing, offset, drive) the card and MXG are running now

        # --- top bar
        self.profile = QComboBox()
        self.profile.setMinimumContentsLength(22)
        self.reload_profiles()
        self.profile.currentTextChanged.connect(self.update_plan)
        self.browse = QPushButton("Open...")
        self.browse.clicked.connect(self.open_profile)
        self.bin_us = spin(0, 100000, 51, 1, " µs", 1, special="auto (1/spacing)")
        self.bin_us.setToolTip("dwell per bin (weight 1), plus the step; auto: 1 / closest bin spacing")
        self.pass_us = spin(0, 1e6, 0, 1, " µs", 10, special="off")
        self.pass_us.setToolTip("time for one whole pass, shared out by time_weight; overrides bin dwell")
        self.reverse = QCheckBox("reverse")
        self.keep_average = QCheckBox("keep average")
        self.keep_average.setToolTip("with time weights: change each level so its power over a pass stays as with equal times")
        self.seconds = spin(0, 86400, 600, 0, " s", 10, special="until Stop")
        self.offset = spin(-50, 50, self.cal.fm_offset_khz, 2, " kHz", 0.1)
        self.offset.setToolTip("FM offset corrected for (the CW frequency moves by it)")
        self.offset_from = QLabel(self.cal.fm_offset_from)
        self.offset_from.setStyleSheet(f"color: {INK_2}; font-size: 9pt;")
        self.hold_btn = QPushButton("Hold 0 V")
        self.hold_btn.setToolTip(f"offset check: both inputs at 0 V, {HOLD_LEVEL_DBM:g} dBm; read the line on the tinySA")
        self.hold_btn.clicked.connect(self.start_hold)
        self.measured = spin(32.0, 33.5, self.setup.center_mhz, 4, " MHz", 0.0001)
        self.measured.setToolTip("where the held line sits on the tinySA")
        self.save_offset_btn = QPushButton("Save offset")
        self.save_offset_btn.clicked.connect(self.save_measured_offset)
        self.unit = QComboBox()
        self.unit.addItems(["mW", "dBm"])
        self.show_as = QComboBox()
        self.show_as.addItems(["level on bin", "power over a pass"])
        self.show_as.setToolTip("level on bin: the power while the bin is on. power over a pass: that level x the "
                                "bin's share of the pass time (what a slow detector sees)")
        self.start_btn = QPushButton("Start")
        self.apply_btn = QPushButton("Apply")
        self.apply_btn.setToolTip("send the changed settings to the running profile")
        self.apply_btn.setEnabled(False)
        self.apply_btn.clicked.connect(self.apply_changes)
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.setEnabled(False)
        self.server_btn = QPushButton("Trigger server: off")
        self.server_btn.setCheckable(True)
        self.server_btn.setToolTip("run tcp_run_power_profile.py --absolute at the level on its left, for the NMR "
                                   "computer's triggers; shows the last profile played. Press again: RF off, stopped")
        self.server_dbm = spin(-20.0, SAFE_MAX_DBM, SERVER_DBM, 1, " dBm", 0.5)
        self.server_dbm.setToolTip(f"the trigger server's level: the MXG sits here and no bin goes above it. Set the "
                                   f"NMR GUI's power (the top of its profile) to the same. Above {SAFE_MAX_DBM:g} dBm: "
                                   "tick Expert")
        self.expert = QCheckBox("Expert")
        self.expert.setToolTip(f"allow a level above {SAFE_MAX_DBM:g} dBm (up to {EXPERT_MAX_DBM:g}): only with the "
                               "tinySA protected by its pad")
        self.expert.toggled.connect(self.toggle_expert)
        self.server_level = SERVER_DBM  # the level the running server was started with
        self.use_model = QCheckBox("model")
        self.use_model.setToolTip(f"the server predicts each event with {MODEL_FILE} (LabVIEW sends TRIG,<event> to "
                                  "this computer); off: it plays the profiles the NMR client sends")
        self.use_model.setEnabled(MODEL_FILE.is_file())
        self.server_btn.toggled.connect(self.toggle_server)
        self.server = None  # the trigger server's QProcess while it runs
        self.save_defaults_btn = QPushButton("Save as default")
        self.save_defaults_btn.setToolTip("start with these settings and this window layout next time (FM offset: Save offset)")
        self.save_defaults_btn.clicked.connect(self.save_defaults)
        self.reset_defaults_btn = QPushButton("Reset")
        self.reset_defaults_btn.setToolTip("forget the saved defaults and go back to the built-in settings")
        self.reset_defaults_btn.clicked.connect(self.reset_defaults)
        self.start_btn.clicked.connect(self.start_profile)
        self.stop_btn.clicked.connect(self.stop)
        for w in (self.bin_us, self.pass_us, self.offset):
            w.valueChanged.connect(self.update_plan)
        for w in (self.reverse, self.keep_average):
            w.toggled.connect(self.update_plan)
        for w in (self.unit, self.show_as):
            w.currentTextChanged.connect(self.show_plan)

        bar = FlowLayout()
        for unit in (labelled("profile", self.profile, self.browse), labelled("bin dwell", self.bin_us),
                     labelled("pass", self.pass_us), labelled(self.reverse, self.keep_average),
                     labelled("run", self.seconds), labelled("FM offset", self.offset, self.offset_from),
                     labelled(self.hold_btn, "line at", self.measured, self.save_offset_btn),
                     labelled("show", self.show_as, "in", self.unit), labelled(self.start_btn, self.apply_btn, self.stop_btn), labelled("level", self.server_dbm, self.expert, self.use_model, self.server_btn),
                     labelled(self.save_defaults_btn, self.reset_defaults_btn)):
            bar.addWidget(unit)

        # --- status line
        self.status = QLabel("")
        self.status.setStyleSheet(f"color: {INK_2}; font-size: 10pt;")
        self.status.setWordWrap(True)
        self.rf_label = QLabel("RF off")
        self.rf_label.setStyleSheet(f"color: {INK_2}; font-size: 12pt; font-weight: 600;")
        self.summary = QLabel("")
        self.summary.setStyleSheet(f"color: {DRIVE_COLOR}; font-size: 12pt; font-weight: 600;")
        info = QHBoxLayout()
        info.addWidget(self.status, 1)
        info.addWidget(self.summary)
        info.addWidget(self.rf_label)

        # --- plot, table, messages
        self.plot = pg.PlotWidget()
        style_plot(self.plot, "frequency (MHz)", "power (mW)")
        self.curve = self.plot.plot(pen=pg.mkPen(DRIVE_COLOR, width=2), connect="finite")
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(["MHz", "level dBm", "weight", "µs", "FM V", "AM V", "over a pass dBm"])
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setTextElideMode(Qt.TextElideMode.ElideNone)  # never "32.6...": Windows scaling measures a bit short
        self.table.setWordWrap(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)  # sized in show_plan
        self.tabs = QTabWidget()
        self.tabs.addTab(self.plot, "Profile")
        self.tabs.setTabBarAutoHide(True)  # one tab: no tab bar
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(5000)  # the trigger server prints a few lines per event
        self.log.setFont(QFont("Menlo", 10))
        self.time_plot = pg.PlotWidget()
        style_plot(self.time_plot, "frequency (MHz)", "µs per bin")
        self.time_curve = self.time_plot.plot(pen=pg.mkPen(LINE_COLOR, width=2), connect="finite")
        self.side = QTabWidget()
        self.side.currentChanged.connect(lambda i: i == 1 and self.side.setTabText(1, "Messages"))
        self.side.addTab(self.time_plot, "Time per bin")
        self.side.addTab(self.log, "Messages")
        lower = QSplitter(Qt.Orientation.Horizontal)
        lower.addWidget(self.table)
        lower.addWidget(self.side)
        lower.setSizes([620, 380])
        self.lower = lower
        panes = QSplitter(Qt.Orientation.Vertical)
        self.panes = panes
        panes.addWidget(self.tabs)
        panes.addWidget(lower)
        panes.setSizes([420, 220])
        panes.setChildrenCollapsible(False)

        root = QVBoxLayout()
        root.addLayout(bar)
        root.addLayout(info)
        root.addWidget(panes, 1)
        central = QWidget()
        central.setLayout(root)
        self.setCentralWidget(central)
        self.resize(1100, 720)
        self.setMinimumSize(480, 400)

        self.clock = QTimer(self)
        self.clock.timeout.connect(self.tick)
        self.server_clock = QTimer(self)
        self.server_clock.timeout.connect(self.server_tick)
        self.builtin = {k: self.widget_value(w) for k, w in self.saved_widgets().items()}
        self.load_defaults()
        self.update_plan()

    # --- saved defaults
    def saved_widgets(self):
        return {"profile": self.profile, "bin_us": self.bin_us, "pass_us": self.pass_us, "reverse": self.reverse,
                "keep_average": self.keep_average, "seconds": self.seconds, "show_as": self.show_as, "unit": self.unit, "server_dbm": self.server_dbm}

    @staticmethod
    def widget_value(w):
        if isinstance(w, QComboBox):
            return w.currentText()
        if isinstance(w, QCheckBox):
            return w.isChecked()
        return w.value()

    @staticmethod
    def set_widget(w, value):
        if isinstance(w, QComboBox):
            if w.findText(str(value)) < 0:
                w.addItem(str(value))
            w.setCurrentText(str(value))
        elif isinstance(w, QCheckBox):
            w.setChecked(value in (True, "true", "True", 1, "1"))
        else:
            w.setValue(float(value))

    def save_defaults(self):
        store = QSettings(*SETTINGS)
        for key, w in self.saved_widgets().items():
            store.setValue(key, self.widget_value(w))
        store.setValue("geometry", self.saveGeometry())
        store.setValue("panes", self.panes.saveState())
        store.setValue("lower", self.lower.saveState())
        store.sync()
        self.log.appendPlainText(f"--- {time.strftime('%H:%M:%S')} settings and window layout saved as default")
        self.say_status("saved as default: the next start opens with these settings", INK_2)

    def load_defaults(self):
        store = QSettings(*SETTINGS)
        for key, w in self.saved_widgets().items():
            if store.contains(key):
                try:
                    self.set_widget(w, store.value(key))
                except (TypeError, ValueError):
                    pass  # a value from an older version: keep the built-in one
        for key, restore in (("geometry", self.restoreGeometry), ("panes", self.panes.restoreState),
                             ("lower", self.lower.restoreState)):
            if store.contains(key):
                restore(store.value(key))

    def reset_defaults(self):
        QSettings(*SETTINGS).clear()
        for key, w in self.saved_widgets().items():
            self.set_widget(w, self.builtin[key])
        self.log.appendPlainText(f"--- {time.strftime('%H:%M:%S')} saved defaults cleared, built-in settings back")
        self.update_plan()

    # --- profile and plan (no hardware)
    def reload_profiles(self, select=None):
        current = select or self.profile.currentText() or "profile_target_mw_m9.csv"
        self.profile.blockSignals(True)
        self.profile.clear()
        self.profile.addItems(sorted(p.name for p in PROFILES_DIR.glob("*.csv")))
        if current and self.profile.findText(current) < 0:
            self.profile.addItem(current)
        self.profile.setCurrentText(current)
        self.profile.blockSignals(False)

    def open_profile(self):
        path, _ = QFileDialog.getOpenFileName(self, "Profile CSV", str(PROFILES_DIR), "CSV (*.csv)")
        if path:
            p = Path(path)
            self.reload_profiles(p.name if p.parent == PROFILES_DIR else str(p))
            self.update_plan()

    def timing(self):
        return BinTiming(bin_us=self.bin_us.value() or None, pass_us=self.pass_us.value() or None,
                         reverse=self.reverse.isChecked(), keep_average=self.keep_average.isChecked())

    def calibration(self):
        self.cal.fm_offset_khz = self.offset.value()
        return self.cal

    def update_plan(self, *_):
        if self.server is not None:  # the plot shows the trigger server's last profile until it stops
            self.set_running(self.worker is not None)
            return
        try:
            self.drive = profile_to_drive(read_profile(self.profile.currentText()), self.timing(), self.setup,
                                          self.calibration())
        except (DriveError, ValueError, OSError) as e:
            self.drive = None
            self.say_status(str(e), WARN_COLOR)
            self.summary.setText("")
            self.curve.setData([], [])
            self.table.setRowCount(0)
            self.set_running(self.worker is not None)
            return
        d = self.drive
        self.summary.setText(f"{len(d.freq_mhz)} bins   pass {d.pass_us / 1e3:.3f} ms   CW {d.cw_dbm:.2f} dBm")
        us = d.bin_us_each
        times = f"{us[0]:.1f} µs per bin" if len(set(d.samples_per_bin)) == 1 else f"{us.min():.1f} to {us.max():.1f} µs per bin"
        self.say_status("   ".join([times, f"{1e6 / d.pass_us:.0f} passes per second"] + [f"note: {n}" for n in d.notes]),
                        WARN_COLOR if d.notes else INK_2)
        if self.pending():
            self.say_status("changed, not applied yet: press Apply (the plot shows the new settings)", WARN_COLOR)
        self.show_plan()
        self.set_running(self.worker is not None)

    def show_plan(self, *_):
        d = self.drive
        if d is None:
            return
        dbm = d.power_over_pass_dbm if self.show_as.currentText() == "power over a pass" else d.power_dbm
        in_mw = self.unit.currentText() == "mW"
        y = 10 ** (dbm / 10) if in_mw else dbm
        xs, ys = bin_steps(d.freq_mhz, y)
        self.curve.setData(xs, ys)
        tx, ty = bin_steps(d.freq_mhz, d.bin_us_each)
        self.time_curve.setData(tx, ty)
        self.time_plot.enableAutoRange(axis="x")
        self.time_plot.setYRange(0, np.nanmax(ty) * 1.15)
        self.time_plot.setTitle(f"time per bin (step included), pass {d.pass_us / 1e3:.3f} ms", color=INK_2, size="10pt")
        if in_mw:  # power in mW from 0, so heights compare
            self.plot.setYRange(0, np.nanmax(ys) * 1.08)
        else:
            self.plot.enableAutoRange(axis="y")
        what = "power over a pass" if self.show_as.currentText() == "power over a pass" else "level on bin"
        self.plot.setLabel("left", f"{what} ({'mW' if in_mw else 'dBm'})", **{"font-size": "12pt"})
        self.table.setRowCount(len(d.freq_mhz))
        for r, row in enumerate(zip(d.freq_mhz, d.power_dbm, d.time_weight, d.bin_us_each, d.fm_volts, d.am_volts,
                                    d.power_over_pass_dbm)):
            for c, text in enumerate(("{:.4f}", "{:.2f}", "{:.2f}", "{:.1f}", "{:+.4f}", "{:+.4f}", "{:.2f}")):
                self.table.setItem(r, c, QTableWidgetItem(text.format(row[c])))
        self.table.resizeColumnsToContents()
        pad = self.table.fontMetrics().horizontalAdvance("00")  # room for display scaling; the table scrolls when narrow
        for c in range(self.table.columnCount()):
            self.table.setColumnWidth(c, self.table.columnWidth(c) + pad)

    # --- running
    def set_running(self, running):
        """While a profile runs, its settings stay editable (Apply sends them); during a hold they are locked."""
        server = self.server is not None  # the trigger server drives the MXG: nothing here may
        self.start_btn.setEnabled(not running and not server and self.drive is not None)
        self.hold_btn.setEnabled(not running and not server)
        self.stop_btn.setEnabled(running)
        self.apply_btn.setEnabled(running and self.drive is not None and self.pending())
        self.server_btn.setEnabled(not running)
        for w in (self.profile, self.browse, self.bin_us, self.pass_us, self.reverse, self.keep_average, self.offset):
            w.setEnabled(not (running and self.running_hold) and not server)
        for w in (self.seconds, self.save_offset_btn):
            w.setEnabled(not running and not server)

    def settings(self):
        t = self.timing()
        return (self.profile.currentText(), (t.bin_us, t.pass_us, t.reverse, t.keep_average), self.offset.value())

    def pending(self):
        """Settings changed since the running profile was started or last applied."""
        return (self.worker is not None and not self.running_hold and self.applied is not None
                and self.settings() != self.applied[:3])

    def apply_changes(self):
        if not self.pending() or self.drive is None:
            return
        cal, timing = replace(self.calibration()), self.timing()
        fields = run_fields(self.drive, timing, self.setup, cal, self.profile.currentText(), self.seconds.value() or None)
        offset_only = self.settings()[:2] == self.applied[:2]
        if offset_only:
            self.worker.changes.put(("offset", (self.drive.cw_dbm, cal), fields))
            what = f"FM offset {cal.fm_offset_khz:+.2f} kHz"
        else:
            fm, am = build_waveforms(self.drive, cal)
            self.worker.changes.put(("waveforms", (fm, am, self.drive.cw_dbm, cal), fields))
            what = (f"{self.profile.currentText()}, {self.drive.bin_us_each.mean():.1f} µs per bin, pass "
                    f"{self.drive.pass_us / 1e3:.3f} ms, offset {cal.fm_offset_khz:+.2f} kHz")
        self.applied = self.settings() + (self.drive,)
        self.log.appendPlainText(f"--- {time.strftime('%H:%M:%S')} apply: {what}")
        self.apply_btn.setEnabled(False)
        self.update_plan()

    def on_applied(self, run_id):
        self.log.appendPlainText(f"run {run_id}: running the new settings")

    def start_profile(self):
        self.update_plan()
        if self.drive is None:
            return
        cal, timing = replace(self.calibration()), self.timing()
        label = self.profile.currentText()
        self.running_hold = False
        self.applied = self.settings() + (self.drive,)
        fields = run_fields(self.drive, timing, self.setup, cal, label, self.seconds.value() or None)
        self.launch(DriveThread(self.setup, cal, self.drive.cw_dbm, fields, self.seconds.value(),
                                waves=build_waveforms(self.drive, cal)), label)

    def start_hold(self):
        cal = replace(self.calibration())
        self.running_hold = True
        label = "check_offset hold FM +0 V AM +0 V"
        fields = hold_fields(self.setup, cal, label, self.seconds.value() or None, HOLD_LEVEL_DBM)
        self.launch(DriveThread(self.setup, cal, HOLD_LEVEL_DBM, fields, self.seconds.value(), hold=(0.0, 0.0)),
                    f"hold 0 V (read the line on the tinySA; right offset = {self.setup.center_mhz:.4f} MHz)")

    def launch(self, worker, what):
        self.worker = worker
        worker.message.connect(self.log.appendPlainText)
        worker.rf_on.connect(lambda run_id: self.on_rf_on(run_id, what))
        worker.applied.connect(self.on_applied)
        worker.done.connect(self.on_done)
        self.set_running(True)
        self.log.appendPlainText(f"--- {time.strftime('%H:%M:%S')} {what}")
        self.side.setTabText(1, "Messages •")  # new lines while the plot tab is shown
        self.rf_label.setText("connecting...")
        worker.start()

    def on_rf_on(self, run_id, what):
        self.run_started = time.monotonic()
        self.run_what = what
        self.rf_label.setText("RF ON")
        self.rf_label.setStyleSheet(f"color: {ON_COLOR}; font-size: 12pt; font-weight: 600;")
        self.log.appendPlainText(f"run {run_id}: RF on")
        self.clock.start(500)

    def tick(self):
        if self.run_started is None:
            return
        if self.pending():
            return  # keep the "not applied yet" message on screen
        elapsed = time.monotonic() - self.run_started
        total = self.seconds.value()
        self.say_status(f"{self.run_what}: {elapsed:.0f} s" + (f" of {total:.0f} s" if total else " (until Stop)"), INK_2)

    def stop(self):
        if self.worker:
            self.rf_label.setText("stopping...")
            self.worker.stop_flag.set()

    def on_done(self, error):
        self.clock.stop()
        self.run_started = None
        self.worker = None
        self.applied = None
        self.running_hold = False
        self.rf_label.setText("RF off")
        self.rf_label.setStyleSheet(f"color: {INK_2}; font-size: 12pt; font-weight: 600;")
        if error:
            self.log.appendPlainText(f"failed: {error}")
            self.side.setCurrentWidget(self.log)  # show what went wrong
            self.say_status(f"failed: {error}", WARN_COLOR)
            self.set_running(False)
        else:
            self.update_plan()

    # --- trigger server (its own program: this window only reads what it prints)
    def toggle_server(self, on):
        if on and self.server is None:
            self.start_server()
        elif not on and self.server is not None:
            self.server_btn.setText("stopping...")
            self.server_btn.setEnabled(False)
            self.server.closeWriteChannel()  # the server sees its input close: RF off, then it ends
            proc = self.server
            QTimer.singleShot(15000, lambda: proc.state() != QProcess.ProcessState.NotRunning and proc.kill())

    def toggle_expert(self, on):
        """Expert allows a level above SAFE_MAX_DBM, after a question; off: the level comes back to at most that."""
        if on:
            answer = QMessageBox.warning(
                self, "Expert", f"Expert allows the trigger server's level above {SAFE_MAX_DBM:g} dBm, up to "
                f"{EXPERT_MAX_DBM:g} dBm.\n\nOnly continue if the tinySA is protected by its pad (20 dB or more) and "
                "everything else on the RF output can take this power.\n\nContinue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                self.expert.blockSignals(True)
                self.expert.setChecked(False)
                self.expert.blockSignals(False)
                return
        self.server_dbm.setMaximum(EXPERT_MAX_DBM if on else SAFE_MAX_DBM)  # off: a higher level drops to the safe one

    def start_server(self):
        self.server_level = self.server_dbm.value()
        args = ["-u", str(SERVER_SCRIPT), "--absolute", "--max-dbm", f"{self.server_level:g}",
                "--fixed-cw", f"{self.server_level:g}", "--stop-on-stdin-close"]
        if self.server_level > SAFE_MAX_DBM:
            args.append("--expert")
        if self.use_model.isChecked() and MODEL_FILE.is_file():
            args += ["--model", str(MODEL_FILE)]
        for w in (self.server_dbm, self.expert, self.use_model):
            w.setEnabled(False)
        if "--server-dry-run" in sys.argv:  # tests without the hardware
            args.append("--dry-run")
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        proc.setWorkingDirectory(str(SERVER_SCRIPT.parent))
        proc.readyReadStandardOutput.connect(self.server_output)
        proc.finished.connect(self.server_finished)
        self.server, self.server_text = proc, ""
        self.served = {"triggers": 0, "missed": 0, "last": None, "run": None, "shown": None, "rf": False}
        self.server_cal = load_calibration()[1]  # the server's own calibration, for showing what it plays
        self.server_btn.setText("Trigger server: ON")
        self.server_btn.setStyleSheet(  # own colours: Windows paints a pressed button blue, under any text colour
            f"QPushButton {{ background: {ON_COLOR}; color: white; font-weight: 600; border: 1px solid {ON_COLOR};"
            f" border-radius: 4px; padding: 4px 12px; }}"
            f" QPushButton:disabled {{ background: #9fbfae; color: white; }}")
        self.log.appendPlainText(f"--- {time.strftime('%H:%M:%S')} trigger server: {SERVER_SCRIPT.name} "
                                 + " ".join(args[2:]))
        self.side.setTabText(1, "Messages •")
        self.set_running(False)
        self.curve.setData([], [])
        self.time_curve.setData([], [])
        self.time_plot.setTitle("")
        self.table.setRowCount(0)
        self.summary.setText("")
        self.say_status("", INK_2)
        self.say_status("trigger server starting...", INK)
        proc.start(sys.executable, args)
        self.server_clock.start(1000)

    def server_output(self):
        if self.server is None:
            return
        self.server_text += bytes(self.server.readAllStandardOutput()).decode(errors="replace")
        *lines, self.server_text = self.server_text.replace("\r\n", "\n").split("\n")
        st = self.served
        for line in lines:
            if not line.strip():
                continue
            self.log.appendPlainText(line)
            m = PLAYED_LINE.search(line)
            if m:
                st["triggers"] += 1
                st["last"] = {"time": m.group(1), "event": m.group(2), "how": m.group(4), "ms": float(m.group(5)),
                              "after": "the trigger"}
                st["run"], st["rf"] = m.group(3), True
                continue
            m = PLAY_LINE.search(line)
            if m:
                st["played"] = st.get("played", 0) + 1
                st["last"] = {"time": time.strftime("%H:%M:%S"), "event": "?", "how": m.group(2),
                              "ms": float(m.group(3)), "after": "the profile arrived (build + card)"}
                st["run"], st["rf"] = m.group(1), True
                continue
            m = MISSED_LINE.search(line)
            if m:
                st["missed"], st["triggers"] = int(m.group(1)), int(m.group(2))
            elif line.startswith("RF off"):
                st["rf"] = False

    def server_tick(self):
        """Once a second: the status line, the RF label, and the last profile played (when it changed)."""
        st = self.served
        if st["rf"]:
            self.rf_label.setText("RF ON (trigger)")
            self.rf_label.setStyleSheet(f"color: {ON_COLOR}; font-size: 12pt; font-weight: 600;")
        else:
            self.rf_label.setText("RF off")
            self.rf_label.setStyleSheet(f"color: {INK_2}; font-size: 12pt; font-weight: 600;")
        last = st["last"]
        changes = st["triggers"] - st["missed"] + st.get("played", 0)
        text = f"{changes} profile changes" + (f", {st['missed']} missed triggers" if st["missed"] else "")
        if last is None:
            text += ". Waiting for the first profile: start the NMR client, then LabVIEW"
        else:
            text += (f". Last {last['time']}: RF changed {last['ms']:.1f} ms after "
                     f"{'the trigger' if last['after'] == 'the trigger' else 'the profile arrived'} ({last['how']})")
        self.say_status(text, WARN_COLOR if st["missed"] else INK)
        if st["run"] and st["run"] != st["shown"]:
            self.show_played(st["run"])

    def show_played(self, run_id):
        """The profile the server saved for this run, as the server plays it (same steps as its prepare)."""
        path = RECEIVED_DIR / f"{run_id}.csv"
        if not path.is_file():
            return  # written just after the answer: next second
        try:
            rows = np.loadtxt(path, delimiter=",", comments="#", skiprows=1, ndmin=2)
            profile, _ = to_profile(list(rows[:, 0]), list(rows[:, 1]), f"from_nmr/{run_id}.csv", True)
            setup = replace(self.setup, max_dbm=self.server_level)
            drive = profile_to_drive(profile, BinTiming(bin_us=SERVER_BIN_US), setup, self.server_cal)
            drive = at_fixed_cw(drive, self.server_level, self.server_cal)
        except (OSError, ValueError, DriveError, Refused) as e:
            self.log.appendPlainText(f"cannot show {path.name}: {e}")
            self.served["shown"] = run_id
            return
        self.served["shown"] = run_id
        self.drive = drive
        self.cal = self.server_cal
        self.show_plan()
        last = self.served["last"] or {}
        self.summary.setText(f"last played: event {last.get('event', '?')}   {len(drive.freq_mhz)} bins   "
                             f"pass {drive.pass_us / 1e3:.3f} ms   CW {drive.cw_dbm:.2f} dBm")

    def server_finished(self, code, _status):
        self.server_output()
        if self.server_text.strip():
            self.log.appendPlainText(self.server_text.strip())
        asked = self.server_btn.text() == "stopping..."
        self.server, self.server_text = None, ""
        self.server_clock.stop()
        self.server_btn.blockSignals(True)
        self.server_btn.setChecked(False)
        self.server_btn.blockSignals(False)
        self.server_btn.setText("Trigger server: off")
        self.server_btn.setStyleSheet("")
        self.server_dbm.setEnabled(True)
        self.expert.setEnabled(True)
        self.use_model.setEnabled(MODEL_FILE.is_file())  # it may have been copied in meanwhile
        self.rf_label.setText("RF off")
        self.rf_label.setStyleSheet(f"color: {INK_2}; font-size: 12pt; font-weight: 600;")
        self.log.appendPlainText(f"--- {time.strftime('%H:%M:%S')} trigger server stopped (exit code {code})")
        self.setup, self.cal = load_calibration()
        self.offset.setValue(self.cal.fm_offset_khz)
        self.update_plan()
        if not asked:  # it ended by itself: show why
            self.side.setCurrentWidget(self.log)
            self.say_status("the trigger server stopped by itself: see Messages", WARN_COLOR)

    def save_measured_offset(self):
        error_khz = (self.measured.value() - self.setup.center_mhz) * 1e3
        if abs(error_khz) > 30:
            self.say_status(f"{self.measured.value():.4f} MHz is {error_khz:+.1f} kHz from the centre: read the held "
                            "line again", WARN_COLOR)
            return
        new = self.offset.value() + error_khz  # the line moves with the real offset minus the one corrected for
        save_offset(new, self.measured.value())
        self.setup, self.cal = load_calibration()
        self.offset.setValue(self.cal.fm_offset_khz)
        self.offset_from.setText(self.cal.fm_offset_from)
        self.log.appendPlainText(f"line at {self.measured.value():.4f} MHz ({error_khz:+.2f} kHz): FM offset now "
                                 f"{self.cal.fm_offset_khz:+.2f} kHz, saved")
        self.measured.setValue(self.setup.center_mhz)

    def say_status(self, text, color):
        self.status.setText(text)
        self.status.setStyleSheet(f"color: {color}; font-size: 10pt;")

    def closeEvent(self, event):
        if self.server is not None:  # RF off and the server ended before the window goes
            self.server_btn.setText("stopping...")
            self.server.closeWriteChannel()
            if not self.server.waitForFinished(15000):
                self.server.kill()
        if self.worker and self.worker.isRunning():
            self.worker.stop_flag.set()
            self.worker.wait(15000)  # RF off before the window goes
        event.accept()


def main():
    app = QApplication(sys.argv)
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
