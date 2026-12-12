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
LabVIEW's events (TRIG,<event>) become profiles here, by "events ->": the model (model/power_model.pth, copied here by
hand), random, single frequency or sinusoidal, all up to the level; Apply mode changes it from the next event. The
window shows four panels, each with its own "show" box: the profile played, the last NMR event, the timing of each step
per event and the time between events (mean and spread over groups of events), and the tinySA. With the NMR event and
timing both hidden the server sends no results: it only plays. The tinySA panel starts tools/tinysa_sweeps.py, a program
of its own at low priority (the server runs above normal), and hiding the panel stops it. As before,
the NMR computer's ARM and LabVIEW's TRIG drive the RF exactly as when it runs in a terminal (same speed: this window
only reads what it prints). Meanwhile Start, Hold and Apply are off (one program drives the MXG), and the plot and table
show the last profile a trigger played, updated once a second. Press it again: RF off, server stopped.
"""
import json
import queue
from collections import deque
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
from PyQt6.QtNetwork import QHostAddress, QUdpSocket
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QLayout,
    QGridLayout, QGroupBox, QMainWindow, QMessageBox, QPlainTextEdit, QSpinBox, QPushButton, QSplitter, QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout,
    QWidget,
)

from mxg_driver import MxgDriver
from rf_calibration import load_calibration, save_offset
from rf_profile import PROFILES_DIR, BinTiming, DriveError, build_waveforms, profile_to_drive, read_profile
from run_log import DATA_DIR as RUN_DATA_DIR, hold_fields, log_event, new_run_id, run_fields
from profile_modes import BAND_HALF_KHZ, CENTER_MHZ, HALF_SPAN_KHZ, NAMES as MODE_NAMES, ORDERS
from tcp_run_power_profile import MONITOR_PORT  # noqa: E402

SWEEP_SCRIPT = Path(__file__).resolve().parent / "tools" / "tinysa_sweeps.py"
SWEEP_PORT = 11115  # tinysa_sweeps.py sends each sweep here
from tcp_run_power_profile import BIN_US as SERVER_BIN_US, EXPERT_MAX_DBM, RECEIVED_DIR, SAFE_MAX_DBM, Refused, at_fixed_cw, \
    to_profile

# the tinySA GUI's palette: measured blue there, drive red here (as in the overlay plots)
DRIVE_COLOR, LINE_COLOR = "#d04040", "#2a78d6"
SURFACE, INK, INK_2 = "#fcfcfb", "#0b0b0b", "#52514e"
AXIS_LABEL, TICK_PT = "15pt", 14  # axis titles and tick numbers: readable from a distance
ON_COLOR, WARN_COLOR = "#1a8f5a", "#9a6700"
SERVER_OFF_STYLE = ("QPushButton { font-size: 13pt; font-weight: 700; padding: 7px 18px; border: 1px solid #9a9a96;"
                    " border-radius: 4px; background: #f1f1ef; }")  # big, as the NMR GUI's Start client
SERVER_ON_STYLE = (f"QPushButton {{ background: {ON_COLOR}; color: white; font-size: 13pt; font-weight: 700;"
                   f" border: 1px solid {ON_COLOR}; border-radius: 4px; padding: 7px 18px; }}"
                   f" QPushButton:disabled {{ background: #9fbfae; color: white; }}")
HOLD_LEVEL_DBM = -9.0  # the offset check: no pad needed in front of the tinySA
SERVER_SCRIPT = Path(__file__).resolve().with_name("tcp_run_power_profile.py")
MODEL_FILE = Path(__file__).resolve().parent.parent / "model" / "power_model.pth"  # copied here by hand, not in git
SERVER_DBM = 1.0  # the trigger server's level by default: the MXG sits there and no bin goes above it
PLAYED_LINE = re.compile(r"^(\S+) TRIG from \S+: PLAYED event (\S+): .*?run (\S+?),.*?"
                         r"(RF switched on|updated in place|reloaded), RF on it ([\d.]+) ms")
TIMING_STEPS = [("read", "read event", "#56B4E9"), ("make", "make profile", "#CC79A7"),
                ("build", "FM/AM synthesis", "#D55E00"), ("rf", "card write", "#0072B2"),
                ("total", "event to RF", "#222222")]  # the NMR GUI's colours
PLAY_LINE = re.compile(r"^answer: OK playing .*?run (\S+?),.*?(RF switched on|updated in place|reloaded), "
                       r"RF on it ([\d.]+) ms after the message")  # a profile played on arrival (client --watch)
REFUSED_LINE = re.compile(r"^\S+ TRIG from \S+: (event \S+ refused: .*|.*RF unchanged)$")  # TRIG,<event> not played
LATE_LINE = re.compile(r"STARTED BEFORE RF READY \((\d+) so far\)")  # an acquisition began on the old profile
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
            if item.widget() is not None and item.widget().isHidden():
                continue  # hidden (advanced off): takes no room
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
    plot.setLabel("bottom", bottom, **{"font-size": AXIS_LABEL})
    plot.setLabel("left", left, **{"font-size": AXIS_LABEL})
    for axis in ("bottom", "left"):
        a = plot.getAxis(axis)
        a.setPen(INK_2)
        a.setTextPen(INK_2)
        a.setStyle(tickFont=QFont("Arial", TICK_PT), tickTextOffset=6)
        a.enableAutoSIPrefix(False)
    plot.getAxis("left").setWidth(92)  # room for the bigger tick numbers and the title beside them


MARGIN_COLOR = "#7b3fa0"  # the margin plot: not one of the step colours, it is not a step


def plot_key(colour, text):
    """One line above a plot saying what it shows, with the curve's colour (never over the data)."""
    label = QLabel(f'<span style="color:{colour}; font-size:14pt;">&#9679;</span> {text}')
    label.setWordWrap(True)
    return label


def anchor(plot):
    """An invisible point that only keeps its value inside the plot's automatic range (a range set by hand stays)."""
    item = plot.plot([], [], pen=None, symbol="o", symbolSize=1, symbolPen=None, symbolBrush=None)
    item.anchor_only = True  # the mouse readout skips it
    return item


class Hover:
    """The values under the mouse: the nearest point of a curve (within 15 pixels), with a dot on it; elsewhere in the
    plot the cursor's own x and y. A click pins the values where they are; the next click lets them follow again.
    label(item, i, x, y) may give the point's text (default: the axes' names). Values are real ones on a log axis too
    (right-click > Plot Options > Transforms > Log Y)."""

    def __init__(self, plot, label=None):
        self.plot, self.label = plot, label
        item = plot.getPlotItem()
        self.vb = item.vb
        self.tip = pg.TextItem("", color=INK, fill=pg.mkBrush(255, 255, 255, 230), border=pg.mkPen("#8a93a3"))
        self.tip.setZValue(20)
        self.dot = pg.ScatterPlotItem(size=10, brush=pg.mkBrush(DRIVE_COLOR), pen=None)
        self.dot.setZValue(19)
        item.addItem(self.tip, ignoreBounds=True)  # never part of the plot's range
        item.addItem(self.dot, ignoreBounds=True)
        self.pinned = False
        plot.scene().sigMouseMoved.connect(self.moved)
        plot.scene().sigMouseClicked.connect(self.clicked)

    def clicked(self, ev):
        if ev.button() != Qt.MouseButton.LeftButton:
            return
        inside = self.vb.sceneBoundingRect().contains(ev.scenePos())
        if self.pinned or not inside:
            self.pinned = False  # follow the mouse again
            self.tip.border = pg.mkPen("#8a93a3")
            self.moved(ev.scenePos())
            return
        self.moved(ev.scenePos())
        self.pinned = bool(self.tip.textItem.toPlainText())
        if self.pinned:
            self.tip.border = pg.mkPen(DRIVE_COLOR, width=2)  # a pinned readout has a coloured frame
            self.tip.update()

    def logs(self):
        ctrl = self.plot.getPlotItem().ctrl
        return ctrl.logXCheck.isChecked(), ctrl.logYCheck.isChecked()

    def names(self):
        return (self.plot.getAxis("bottom").labelText or "x", self.plot.getAxis("left").labelText or "y")

    def hide(self):
        self.tip.setText("")
        self.dot.setData([], [])

    def moved(self, pos):
        if self.pinned:
            return
        if not self.plot.isVisible() or not self.vb.sceneBoundingRect().contains(pos):
            self.hide()
            return
        m = self.vb.mapSceneToView(pos)
        pw, ph = self.vb.viewPixelSize()
        best = None
        for item in self.plot.getPlotItem().listDataItems():
            if item is self.dot or not item.isVisible() or getattr(item, "anchor_only", False):
                continue
            x, y = item.getData()
            if x is None or y is None or len(x) == 0:
                continue
            x, y = np.asarray(x, float), np.asarray(y, float)
            ok = np.flatnonzero(np.isfinite(x) & np.isfinite(y))
            if not len(ok):
                continue
            d = np.hypot((x[ok] - m.x()) / pw, (y[ok] - m.y()) / ph)
            j = int(np.argmin(d))
            if best is None or d[j] < best[0]:
                best = (d[j], item, int(ok[j]), x[ok[j]], y[ok[j]])
        xname, yname = self.names()
        logx, logy = self.logs()
        real = lambda v, log: 10 ** v if log else v  # on a log axis the plot's own numbers are log10 of the values
        if best is not None and best[0] <= 15:
            _, item, i, x, y = best
            rx, ry = real(x, logx), real(y, logy)
            text = self.label(item, i, rx, ry) if self.label else None
            text = text or f"{xname}: {rx:.6g}\n{yname}: {ry:.4g}"
            self.dot.setData([x], [y])
        else:  # no point near: where the cursor is
            x, y = m.x(), m.y()
            text = f"{xname}: {real(x, logx):.6g}\n{yname}: {real(y, logy):.4g}"
            self.dot.setData([], [])
        (x0, x1), _ = self.vb.viewRange()
        self.tip.setAnchor((1, 1) if x > (x0 + x1) / 2 else (0, 1))  # inward, so it stays inside the plot
        self.tip.setPos(x, y)
        self.tip.setText(text)


def set_bars(plot, bars, x, y, sd):
    """Error bars of mean ± sd that also sit right on a log y axis (pyqtgraph's bars do not follow log mode)."""
    if not plot.getPlotItem().ctrl.logYCheck.isChecked():
        bars.setData(x=x, y=y, height=2 * sd)
        return
    with np.errstate(divide="ignore", invalid="ignore"):
        top, mid = np.log10(y + sd), np.log10(y)
        bottom = np.log10(np.where(y - sd > 0, y - sd, y / 10))  # below 0 cannot be shown: a decade down instead
    ok = np.isfinite(top) & np.isfinite(mid) & np.isfinite(bottom)
    bars.setData(x=x[ok], y=mid[ok], top=(top - mid)[ok], bottom=(mid - bottom)[ok])


def bin_steps(freq_mhz, values):
    """Step line: each bin a flat segment over its own width, in frequency order; a gap between bins breaks the line."""
    order = np.argsort(freq_mhz)
    f, y = np.asarray(freq_mhz)[order], np.asarray(values)[order]
    gaps = np.diff(f)
    gaps = gaps[gaps > 1e-9]  # bins at the same frequency (a single frequency profile) have no gap between them
    half = min(gaps.min() / 2, 0.00135) if len(gaps) else 0.001  # widely spaced bins: narrow bars, gaps between
    xs, ys = [], []
    if len(gaps) and gaps.min() / 2 > half:  # separate lines (equal lines): each a bar from 0, easy to see
        for fi, yi in zip(f, y):
            xs += [fi - half, fi - half, fi + half, fi + half, np.nan]
            ys += [0.0, yi, yi, 0.0, np.nan]
        return np.array(xs), np.array(ys)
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
        self.seconds.setToolTip("manual Start: how long the profile plays. Trigger server: RF off when no new event "
                                "has come for this long (each event starts it again). until Stop: never off by itself")
        self.seconds.valueChanged.connect(lambda _: self.server_run_time())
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
        self.trig_mode = QComboBox()  # how LabVIEW's events become profiles here
        self.trig_mode.addItems(list(MODE_NAMES.values()))
        self.trig_mode.setToolTip(f"each event's profile: the model ({MODEL_FILE.name} in model/, copied here by hand), "
                                  "or random, single frequency, sinusoidal, equal lines (20 lines of the same power "
                                  "over the span: a check of the drive, forward against reverse); all up to the level")
        lo, hi = CENTER_MHZ - HALF_SPAN_KHZ / 1e3, CENTER_MHZ + HALF_SPAN_KHZ / 1e3
        self.trig_freq = spin(lo, hi, CENTER_MHZ, 4, " MHz", 0.001)
        self.trig_freq.setToolTip("single: the frequency; sinusoidal, equal lines: the centre")
        self.trig_span = spin(1.0, 2 * BAND_HALF_KHZ, 100.0, 1, " kHz", 10.0)
        self.trig_span.setToolTip(f"sinusoidal: the band (up to {2 * HALF_SPAN_KHZ:g} kHz); equal lines: first to "
                                  f"last line (up to {2 * BAND_HALF_KHZ:g} kHz, the whole band)")
        self.trig_order = QComboBox()
        self.trig_order.addItems(list(ORDERS))
        self.trig_order.setToolTip("the order the card plays the bins: forward = low to high frequency, reverse = high "
                                   "to low. If the drive is right, every line measures the same either way")
        self.trig_periods = spin(0.1, 10.0, 2.0, 1, "", 0.5)
        self.trig_periods.setToolTip("sinusoidal: full sine periods across the band")
        self.mode_btn = QPushButton("Apply mode")
        self.mode_btn.setToolTip("the running trigger server uses this from the next event")
        self.mode_btn.setEnabled(False)
        self.mode_btn.clicked.connect(self.apply_trig_mode)
        self.show_boxes = {}
        for key, name, on, tip in (
                ("profile", "profile", True, "the profile played"),
                ("event", "NMR event", True, "the last NMR event's signal"),
                ("timing", "timing", True, "each step's time per event, and the time between events"),
                ("tinysa", "tinySA", False, "the tinySA's spectrum, from a program of its own at low priority: it does "
                                            "not slow the trigger server. Hidden: that program stops, the port is free"),
                ("details", "details", False, "the table of bins, time per bin and Messages (the server's output); "
                                              "they open by themselves when something goes wrong")):
            box = QCheckBox(name)
            box.setChecked(on)
            box.setToolTip(f"show {tip}. With NMR event and timing both hidden, the server sends no results")
            box.toggled.connect(lambda checked, k=key: self.show_panel(k, checked))
            self.show_boxes[key] = box
        self.trig_mode.currentTextChanged.connect(self.trig_fields)
        self.model_present()
        self.trig_fields()
        self.server_btn.toggled.connect(self.toggle_server)
        self.server_btn.setStyleSheet(SERVER_OFF_STYLE)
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

        self.advanced = QPushButton("Advanced ▸")
        self.advanced.setCheckable(True)
        self.advanced.setToolTip("show the manual controls too: play a profile file (Start, Apply, Stop, bin dwell, "
                                 "pass, reverse), the FM offset check (Hold 0 V, Save offset), plot units, Reset")
        self.clear_btn = QPushButton("Clear")
        self.clear_btn.setToolTip("Clear the timing plots (steps, time between events, margin) and start them afresh (the trigger server keeps playing)")
        self.clear_btn.clicked.connect(self.clear_timing)
        bar = self.bar = FlowLayout()
        frequent = (labelled("events ->", self.trig_mode, self.trig_freq, "span", self.trig_span, "periods",
                             self.trig_periods, self.trig_order, self.mode_btn),
                    labelled("level", self.server_dbm, self.expert, self.server_btn),
                    labelled("run", self.seconds),
                    labelled("show", *self.show_boxes.values(), self.clear_btn),
                    labelled(self.save_defaults_btn, self.advanced))
        self.advanced_units = (labelled("profile", self.profile, self.browse), labelled("bin dwell", self.bin_us),
                               labelled("pass", self.pass_us), labelled(self.reverse, self.keep_average),
                               labelled(self.start_btn, self.apply_btn, self.stop_btn),
                               labelled("FM offset", self.offset, self.offset_from),
                               labelled(self.hold_btn, "line at", self.measured, self.save_offset_btn),
                               labelled("show", self.show_as, "in", self.unit), labelled(self.reset_defaults_btn))
        for unit in frequent + self.advanced_units:
            bar.addWidget(unit)
        self.advanced.toggled.connect(self.show_advanced)

        # --- status line
        self.status = QLabel("")
        self.status.setStyleSheet(f"color: {INK_2}; font-size: 12pt;")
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
        self.zero = anchor(self.plot)  # keeps 0 in the automatic range (mW): heights compare
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(["MHz", "level dBm", "weight", "µs", "FM V", "AM V", "over a pass dBm"])
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setTextElideMode(Qt.TextElideMode.ElideNone)  # never "32.6...": Windows scaling measures a bit short
        self.table.setWordWrap(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)  # sized in show_plan
        timing = QWidget()
        tl = QVBoxLayout(timing)
        tl.setContentsMargins(0, 4, 0, 0)
        self.group = QSpinBox()
        self.group.setRange(1, 500)
        self.group.setValue(10)
        self.group.valueChanged.connect(lambda _: self.draw_timing())
        self.timing_note = QLabel("")
        self.timing_note.setStyleSheet(f"color: {INK_2};")
        row = labelled("each marker: mean ± spread of", self.group, "events")
        row.layout().addStretch(1)  # no numbers here: the plots and the mouse readout give them
        tl.addWidget(row)
        self.timing_plot = pg.PlotWidget()
        style_plot(self.timing_plot, "event number", "ms")
        self.key_line = QLabel("")  # the legend, above the plot: never over the data (timing_legend)
        tl.addWidget(self.key_line)
        self.timing_curves = {}
        for key, name, colour in TIMING_STEPS:
            curve = self.timing_plot.plot(pen=pg.mkPen(colour, width=2.5 if key == "total" else 1.5), symbol="o",
                                          symbolSize=7, symbolBrush=colour, symbolPen=None, name=name)
            bars = pg.ErrorBarItem(pen=pg.mkPen(colour, width=1), beam=0)
            self.timing_plot.addItem(bars)
            self.timing_curves[key] = (curve, bars)
        tl.addWidget(self.timing_plot, 3)
        self.timing_legend()
        self.trig_mode.currentTextChanged.connect(self.timing_legend)
        self.since_plot = pg.PlotWidget()
        style_plot(self.since_plot, "event number", "s")
        self.since_plot.setMinimumHeight(70)
        self.timing_plot.setMinimumHeight(110)
        self.since_plot.setXLink(self.timing_plot)
        self.since_curve = self.since_plot.plot(pen=pg.mkPen("#555555", width=1.5), symbol="o", symbolSize=6,
                                                symbolBrush="#555555", symbolPen=None)
        self.since_bars = pg.ErrorBarItem(pen=pg.mkPen("#555555", width=1), beam=0)
        self.since_plot.addItem(self.since_bars)
        tl.addWidget(plot_key("#555555", "time between events (s): how often the NMR sends a sweep"))
        tl.addWidget(self.since_plot, 2)
        self.margin_plot = pg.PlotWidget()  # its own plot: the margin already contains the steps above
        style_plot(self.margin_plot, "event number", "margin ms")
        self.margin_plot.setMinimumHeight(90)
        self.margin_plot.setXLink(self.timing_plot)
        self.margin_plot.setToolTip("RF ready before the next acquisition, ms: above 0 the RF was ready first; below 0 "
                                    "the acquisition began on the old profile. Mean ± spread like the markers above.")
        self.margin_plot.addItem(pg.InfiniteLine(pos=0, angle=0, pen=pg.mkPen(INK_2, width=1, style=Qt.PenStyle.DashLine)))
        self.margin_curve = self.margin_plot.plot(pen=pg.mkPen(MARGIN_COLOR, width=1.5), symbol="o", symbolSize=6,
                                                  symbolBrush=MARGIN_COLOR, symbolPen=None)
        self.margin_bars = pg.ErrorBarItem(pen=pg.mkPen(MARGIN_COLOR, width=1), beam=0)
        self.margin_plot.addItem(self.margin_bars)
        tl.addWidget(plot_key(MARGIN_COLOR, "margin (ms): RF ready before the next sweep began; below 0 it began "
                                            "on the old profile"))
        tl.addWidget(self.margin_plot, 3)
        for pl in (self.timing_plot, self.since_plot):  # the three share x: its name only once, under the last
            pl.setLabel("bottom", "")
        self.event_plot = pg.PlotWidget()
        style_plot(self.event_plot, "frequency (MHz)", "NMR signal")
        self.event_curve = self.event_plot.plot(pen=pg.mkPen(INK, width=1.5))
        self.event_dot = self.event_plot.plot([], [], pen=None, symbol="o", symbolSize=9, symbolBrush=DRIVE_COLOR)
        self.event_tip = pg.TextItem("", color=INK, fill=pg.mkBrush(255, 255, 255, 230), border=pg.mkPen("#8a93a3"))
        self.event_tip.setZValue(10)
        self.event_plot.addItem(self.event_tip, ignoreBounds=True)  # never part of the plot's range
        self.event_xy = (np.array([]), np.array([]))
        self.event_plot.scene().sigMouseMoved.connect(self.hover_event)
        self.build_tinysa_panel()
        for pl in (self.plot, self.event_plot):  # the top row keeps room when the timing panel has its three plots
            pl.setMinimumHeight(190)
        self.count_base = {}  # the counts at the last Clear
        self.panels = {}
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(6)
        for key, title, widget, row, col in (("profile", "Profile played", self.plot, 0, 0),
                                             ("event", "NMR event", self.event_plot, 0, 1),
                                             ("timing", "Timing", timing, 1, 0),
                                             ("tinysa", "tinySA", self.sa_widget, 1, 1)):
            box = QGroupBox(title)
            box.setStyleSheet("QGroupBox { font-weight: 600; }")
            inner = QVBoxLayout(box)
            inner.setContentsMargins(4, 4, 4, 4)
            inner.addWidget(widget)
            grid.addWidget(box, row, col)
            self.panels[key] = box
        self.grid_layout = grid  # the panels shown share the space equally (fit_grid)
        self.grid = QWidget()
        self.grid.setLayout(grid)
        self.event_times = []  # per event made into a profile here: number, step times (ms), s since the one before
        self.last_event = None  # the newest event's results, as the server sent them
        self.timing_drawn = 0
        self.event_drawn = None
        self.udp = QUdpSocket(self)
        if not self.udp.bind(QHostAddress(QHostAddress.SpecialAddress.LocalHost), MONITOR_PORT):
            self.udp_note = f"port {MONITOR_PORT} is in use (another of these windows?): events will not be shown here"
        self.udp.readyRead.connect(self.read_results)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(5000)  # the trigger server prints a few lines per event
        self.log.setFont(QFont("Menlo", 10))
        if getattr(self, "udp_note", None):
            self.log.appendPlainText(self.udp_note)
        self.time_plot = pg.PlotWidget()
        style_plot(self.time_plot, "frequency (MHz)", "µs per bin")
        self.time_curve = self.time_plot.plot(pen=pg.mkPen(LINE_COLOR, width=2), connect="finite")
        self.time_zero = anchor(self.time_plot)
        self.hovers = [Hover(self.plot), Hover(self.time_plot), Hover(self.sa_plot),
                       Hover(self.timing_plot, self.timing_label), Hover(self.since_plot, self.since_label),
                       Hover(self.margin_plot, self.margin_label)]
        for pl, redraw in ((self.plot, self.show_plan), (self.time_plot, self.show_plan),
                           (self.timing_plot, self.draw_timing), (self.since_plot, self.draw_timing)):
            pl.getPlotItem().ctrl.logYCheck.toggled.connect(lambda _, r=redraw: r())  # bars and 0 follow log y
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
        panes.addWidget(self.grid)
        panes.addWidget(lower)
        panes.setSizes([760, 150])
        panes.setChildrenCollapsible(False)

        root = QVBoxLayout()
        root.addLayout(bar)
        root.addLayout(info)
        root.addWidget(panes, 1)
        central = QWidget()
        central.setLayout(root)
        self.setCentralWidget(central)
        self.resize(1400, 900)
        self.setMinimumSize(480, 400)

        self.clock = QTimer(self)
        self.clock.timeout.connect(self.tick)
        self.server_clock = QTimer(self)
        self.server_clock.timeout.connect(self.server_tick)
        self.builtin = {k: self.widget_value(w) for k, w in self.saved_widgets().items()}
        self.load_defaults()
        for key, box in self.show_boxes.items():
            (self.panels[key] if key in self.panels else self.lower).setVisible(box.isChecked())
        self.fit_grid()
        self.show_advanced()
        self.update_plan()

    # --- saved defaults
    def saved_widgets(self):
        return {"profile": self.profile, "bin_us": self.bin_us, "pass_us": self.pass_us, "reverse": self.reverse,
                "keep_average": self.keep_average, "advanced": self.advanced, "seconds": self.seconds, "show_as": self.show_as, "unit": self.unit, "server_dbm": self.server_dbm,
                "trig_mode": self.trig_mode, "trig_freq": self.trig_freq, "trig_span": self.trig_span,
                "trig_periods": self.trig_periods, "trig_order": self.trig_order,
                **{f"show_{k}": b for k, b in self.show_boxes.items()},
                "sa_center": self.sa_center, "sa_span": self.sa_span, "sa_points": self.sa_points,
                "sa_rbw": self.sa_rbw, "sa_average": self.sa_average, "sa_unit": self.sa_unit,
                "sa_mode": self.sa_mode, "sa_hold": self.sa_hold}

    @staticmethod
    def widget_value(w):
        if isinstance(w, QComboBox):
            return w.currentText()
        if isinstance(w, QCheckBox) or (isinstance(w, QPushButton) and w.isCheckable()):
            return w.isChecked()
        return w.value()

    @staticmethod
    def set_widget(w, value):
        if isinstance(w, QComboBox):
            if w.findText(str(value)) < 0:
                w.addItem(str(value))
            w.setCurrentText(str(value))
        elif isinstance(w, QCheckBox) or (isinstance(w, QPushButton) and w.isCheckable()):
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
                if isinstance(w, QComboBox) and w is not self.profile and w.findText(str(store.value(key))) < 0:
                    continue  # a choice that no longer exists (renamed): keep the built-in one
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
        lin = not self.time_plot.getPlotItem().ctrl.logYCheck.isChecked()  # 0 has no place on a log axis
        self.time_zero.setData([tx[0]] if lin else [], [0.0] if lin else [])  # the automatic range starts at 0; a range set by hand stays
        self.time_plot.setTitle(f"time per bin (step included), pass {d.pass_us / 1e3:.3f} ms", color=INK_2, size="10pt")
        zero = in_mw and not self.plot.getPlotItem().ctrl.logYCheck.isChecked()
        self.zero.setData([xs[0]] if zero else [], [0.0] if zero else [])  # mW from 0 (while the range is automatic)
        what = "power over a pass" if self.show_as.currentText() == "power over a pass" else "level on bin"
        self.plot.setLabel("left", f"{what} ({'mW' if in_mw else 'dBm'})", **{"font-size": AXIS_LABEL})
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
    def show_advanced(self, on=None):
        """The manual controls: shown with advanced ticked, and always while a manual run or hold is on (its Stop)."""
        on = self.advanced.isChecked() or self.worker is not None
        self.advanced.setText("Advanced ▾" if self.advanced.isChecked() else "Advanced ▸")
        for unit in self.advanced_units:
            unit.setVisible(on)
        self.bar.invalidate()

    def set_running(self, running):
        """While a profile runs, its settings stay editable (Apply sends them); during a hold they are locked."""
        self.show_advanced()
        server = self.server is not None  # the trigger server drives the MXG: nothing here may
        self.start_btn.setEnabled(not running and not server and self.drive is not None)
        self.hold_btn.setEnabled(not running and not server)
        self.stop_btn.setEnabled(running)
        self.apply_btn.setEnabled(running and self.drive is not None and self.pending())
        self.server_btn.setEnabled(not running)
        for w in (self.profile, self.browse, self.bin_us, self.pass_us, self.reverse, self.keep_average, self.offset):
            w.setEnabled(not (running and self.running_hold) and not server)
        self.seconds.setEnabled(not running)  # with the server: RF off this long after the last event
        self.save_offset_btn.setEnabled(not running and not server)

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
            self.show_details()  # show what went wrong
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

    def model_present(self):
        """The model choice only when its file is here; without it, a saved choice of model falls back to random."""
        there = MODEL_FILE.is_file()
        self.trig_mode.model().item(0).setEnabled(there)
        if not there and self.trig_mode.currentIndex() == 0:
            self.trig_mode.setCurrentIndex(1)

    def trig_key(self):
        return list(MODE_NAMES)[self.trig_mode.currentIndex()]

    def trig_fields(self, *_):
        key = self.trig_key()
        self.trig_freq.setEnabled(key in ("single", "sine", "lines"))
        self.trig_span.setEnabled(key in ("sine", "lines"))
        self.trig_periods.setEnabled(key == "sine")
        self.trig_order.setEnabled(key != "single")
        if key == "lines" and self.trig_span.value() <= 2 * HALF_SPAN_KHZ:
            self.trig_span.setValue(2 * BAND_HALF_KHZ)  # the 20 lines over the whole band, unless set otherwise

    def trig_settings(self):
        return {"mode": self.trig_key(), "freq_mhz": round(self.trig_freq.value(), 6),
                "span_khz": self.trig_span.value(), "periods": self.trig_periods.value(),
                "order": self.trig_order.currentText()}

    def trig_args(self):
        t = self.trig_settings()
        return ["--mode", t["mode"], "--freq-mhz", f"{t['freq_mhz']:g}", "--span-khz", f"{t['span_khz']:g}",
                "--periods", f"{t['periods']:g}", "--order", t["order"]]

    def server_run_time(self):
        """The run time changed while the server runs: from now, RF off this long after the last event."""
        if self.server is not None:
            self.server.write((json.dumps({"run_s": self.seconds.value()}) + "\n").encode())

    def apply_trig_mode(self):
        """The running server makes the next events' profiles this way (it says so in Messages)."""
        if self.server is not None:
            self.server.write((json.dumps(self.trig_settings()) + "\n").encode())

    def show_details(self):
        """Something went wrong: open the details with Messages in front."""
        self.show_boxes["details"].setChecked(True)
        self.side.setCurrentWidget(self.log)

    def monitoring(self):
        """The server sends each event's results only while something here shows them."""
        return self.show_boxes["event"].isChecked() or self.show_boxes["timing"].isChecked()

    def fit_grid(self):
        """The panels shown fill the window. tinySA off: Timing takes the right column at full height (its three plots
        need it), profile and NMR event share the left one; tinySA on: two by two."""
        shown = {k: not box.isHidden() for k, box in self.panels.items()}
        if shown["timing"] and not shown["tinysa"]:
            left = [k for k in ("profile", "event") if shown[k]]
            place = {"timing": (0, 1, 2, 1), "tinysa": (1, 1, 1, 1)}
            for i, k in enumerate(left):
                place[k] = (i, 0, 2 if len(left) == 1 else 1, 1)
            for k in ("profile", "event"):
                place.setdefault(k, (0, 0, 1, 1))  # hidden: anywhere
        else:
            place = {"profile": (0, 0, 1, 1), "event": (0, 1, 1, 1), "timing": (1, 0, 1, 1), "tinysa": (1, 1, 1, 1)}
        for k, box in self.panels.items():
            self.grid_layout.removeWidget(box)
            self.grid_layout.addWidget(box, *place[k])
        cover = [place[k] for k in self.panels if shown[k]]
        for i in (0, 1):
            self.grid_layout.setRowStretch(i, 1 if any(r <= i < r + rs for r, _, rs, _ in cover) else 0)
            self.grid_layout.setColumnStretch(i, 1 if any(c <= i < c + cs for _, c, _, cs in cover) else 0)

    def show_panel(self, key, on):
        """Show or hide a panel; a hidden one is not drawn. The tinySA's program runs only while its panel shows."""
        if hasattr(self, "panels") and key in self.panels:
            self.panels[key].setVisible(on)
            self.fit_grid()
        if key == "details" and hasattr(self, "lower"):
            self.lower.setVisible(on)
        if key in ("event", "timing") and self.server is not None:
            self.server.write((json.dumps({"monitor": self.monitoring()}) + "\n").encode())
        if key == "tinysa":
            self.start_sweeps() if on else self.stop_sweeps()

    # --- tinySA panel: tools/tinysa_sweeps.py does the reading, in a program of its own
    def build_tinysa_panel(self):
        self.sa_center = spin(30.0, 35.0, CENTER_MHZ, 4, " MHz", 0.01)
        self.sa_span = spin(10.0, 2000.0, 400.0, 1, " kHz", 50.0)
        self.sa_points = QSpinBox()
        self.sa_points.setRange(50, 2000)
        self.sa_points.setValue(500)
        self.sa_rbw = spin(0.2, 100.0, 10.0, 1, " kHz", 1.0)
        self.sa_average = QSpinBox()
        self.sa_average.setRange(1, 100)
        self.sa_average.setValue(5)
        self.sa_unit = QComboBox()
        self.sa_unit.addItems(["mW", "dBm"])
        self.sa_mode = QComboBox()
        self.sa_mode.addItems(["instant", "max hold", "min hold"])
        self.sa_mode.setToolTip("instant: each sweep (averaged over the last N). max hold: the highest power at each "
                                "frequency over a window of the hold length; min hold: the lowest. The last finished "
                                "window stays on screen while the next one builds up")
        self.sa_hold = spin(0.5, 600.0, 5.0, 1, " s", 1.0)
        self.sa_hold.setToolTip("the length of one max hold or min hold window")
        self.sa_mode.currentTextChanged.connect(self.sweep_mode_changed)
        self.sa_save = QCheckBox("save CSV")
        self.sa_save.setToolTip("save every sweep to data/spectrum_<time>.csv (time,sweep,freq_mhz,dbm,mw), written by "
                                "the tinySA's own program")
        self.sa_save.toggled.connect(self.toggle_sweep_csv)
        self.sa_csv = None  # the file being saved to
        self.sa_warn = QLabel("")
        self.sa_warn.setWordWrap(True)
        self.sa_warn.setStyleSheet("color: white; background: #c0392b; font-weight: 700; padding: 4px 8px;"
                                   " border-radius: 3px;")
        self.sa_warn.hide()
        self.sa_status = QLabel("")
        self.sa_status.setStyleSheet(f"color: {INK_2};")
        for w in (self.sa_center, self.sa_span, self.sa_rbw):
            w.editingFinished.connect(self.restart_sweeps)
        self.sa_points.editingFinished.connect(self.restart_sweeps)
        self.sa_average.valueChanged.connect(self.set_sweep_average)
        self.sa_unit.currentTextChanged.connect(lambda _: self.draw_sweep(force=True))
        self.sa_info = QLabel("")
        self.sa_info.setStyleSheet(f"color: {LINE_COLOR}; font-weight: 600;")
        self.sa_plot = pg.PlotWidget()
        style_plot(self.sa_plot, "frequency (MHz)", "power (mW)")
        self.sa_curve = self.sa_plot.plot(pen=pg.mkPen(LINE_COLOR, width=1.5))
        self.sa_widget = QWidget()
        lay = QVBoxLayout(self.sa_widget)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(labelled("centre", self.sa_center, "span", self.sa_span, "points", self.sa_points, "RBW",
                               self.sa_rbw))
        lay.addWidget(labelled("average", self.sa_average, self.sa_mode, "hold", self.sa_hold, "in", self.sa_unit,
                               self.sa_save))
        lay.addWidget(self.sa_warn)
        lay.addWidget(self.sa_info)
        lay.addWidget(self.sa_status)
        lay.addWidget(self.sa_plot)
        self.sa_history = deque(maxlen=self.sa_average.value())
        self.sa_drawn = 0
        self.sa_count, self.sa_seconds = 0, 0.0
        self.sa_freq = None
        self.sa_held = self.sa_shown = self.sa_window_start = None
        self.sa_window_no = 0
        self.sa_hold.setEnabled(False)
        self.sweeper = None
        self.sa_restart = False  # start again once the old program has freed the port
        self.sa_last_line = ""
        self.sa_udp = QUdpSocket(self)
        self.sa_udp.bind(QHostAddress(QHostAddress.SpecialAddress.LocalHost), SWEEP_PORT)
        self.sa_udp.readyRead.connect(self.read_sweeps)
        self.sa_clock = QTimer(self)
        self.sa_clock.timeout.connect(self.draw_sweep)
        self.sa_clock.start(500)

    def set_sweep_average(self, n):
        self.sa_history = deque(self.sa_history, maxlen=n)  # keeps the newest n
        self.draw_sweep(force=True)

    def start_sweeps(self):
        if self.sweeper is not None:
            return
        args = ["-u", str(SWEEP_SCRIPT), "--center", f"{self.sa_center.value():g}", "--span", f"{self.sa_span.value():g}",
                "--points", str(self.sa_points.value()), "--rbw", f"{self.sa_rbw.value():g}"]
        if "--fake-tinysa" in sys.argv:  # tests without a tinySA
            args.append("--fake")
        if self.sa_save.isChecked():
            self.sa_csv = self.new_sweep_csv()
            args += ["--csv", str(self.sa_csv)]
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        proc.readyReadStandardOutput.connect(lambda: self.sweep_output(proc))
        proc.finished.connect(lambda *_: self.sweeps_finished(proc))
        proc.errorOccurred.connect(lambda *_: self.sweeps_finished(proc))
        self.sweeper = proc
        self.sa_history.clear()
        self.reset_sweep_hold()
        self.sa_warn.hide()
        self.sa_info.setText("")
        self.sa_status.setText("opening the tinySA...")
        proc.start(sys.executable, args)

    def stop_sweeps(self, wait=False):
        """Ask the program to stop (it finishes its sweep, closes the CSV and frees the port). The window does not
        wait for it, unless it is closing; a program that does not end within 5 s is ended."""
        proc, self.sweeper = self.sweeper, None
        if proc is None:
            return
        proc.closeWriteChannel()
        if wait:
            if not proc.waitForFinished(5000):
                proc.kill()
            return
        QTimer.singleShot(5000, lambda: proc.state() != QProcess.ProcessState.NotRunning and proc.kill())
        self.sa_status.setText("tinySA stopped")

    def sweep_output(self, proc):
        for line in bytes(proc.readAllStandardOutput()).decode(errors="replace").splitlines():
            line = line.strip()
            if not line or proc is not self.sweeper:
                continue
            self.sa_last_line = line
            if line.startswith("tinySA:"):  # a failure: it retries a few times
                self.sweep_warning(line[7:].strip())
            elif line.startswith("tinySA open"):
                self.sa_warn.hide()
                self.sa_status.setText("tinySA open, sweeping")
            elif line.startswith(("saving to", "saved", "saving not")):
                self.sa_status.setText(line)

    def sweep_warning(self, reason, stopped=False):
        if "No tinySA found" in reason:
            hint = "check that it is switched on and plugged in with a data cable"
        elif "Could not open" in reason or "ermission" in reason or "Access" in reason:
            hint = "close the other tinySA window (gui_live_spectrum.py): only one program can use its port"
        elif "Timeout" in reason or "did not answer" in reason:
            hint = "it does not answer: switch it off and on"
        else:
            hint = "see the message"
        head = "tinySA NOT RUNNING" if stopped else "tinySA not sweeping"
        self.sa_warn.setText(f"{head}: {reason}\n{hint}" + ("\nUntick and tick tinySA to try again." if stopped else ""))
        self.sa_warn.show()

    def sweeps_finished(self, proc):
        if getattr(self, "closing", False):
            return
        if self.sweeper is proc:  # ended by itself: no tinySA, or it gave up
            self.sweeper = None
            self.sweep_warning(self.sa_last_line.replace("tinySA:", "").strip() or "the program ended", stopped=True)
        elif self.sa_restart and self.sweeper is None:  # the old one has freed the port: start the new one
            self.sa_restart = False
            if self.show_boxes["tinysa"].isChecked():
                self.start_sweeps()

    def restart_sweeps(self):
        """New centre, span, points or RBW: a new program, once the old one has freed the port."""
        if self.sweeper is not None:
            self.sa_restart = True
            self.stop_sweeps()

    def new_sweep_csv(self):
        return RUN_DATA_DIR / f"spectrum_{time.strftime('%Y%m%d_%H%M%S')}.csv"

    def toggle_sweep_csv(self, on):
        """While it runs, the program starts or stops saving; otherwise it starts saving when it starts."""
        if self.sweeper is None:
            return
        self.sa_csv = self.new_sweep_csv() if on else None
        self.sweeper.write((json.dumps({"csv": str(self.sa_csv) if on else None}) + "\n").encode())

    def sweep_mode_changed(self, *_):
        self.sa_hold.setEnabled(self.sa_mode.currentText() != "instant")
        self.reset_sweep_hold()
        self.draw_sweep(force=True)

    def reset_sweep_hold(self):
        self.sa_held = self.sa_shown = self.sa_window_start = None
        self.sa_window_no = 0

    def read_sweeps(self):
        while self.sa_udp.hasPendingDatagrams():
            data = self.sa_udp.receiveDatagram().data()
            try:
                sweep = json.loads(bytes(data))
            except ValueError:
                continue
            if self.sweeper is None:
                continue  # the last one of a stopped program
            mw = 10 ** (np.array(sweep["dbm"]) / 10)
            f = np.linspace(sweep["f0_mhz"], sweep["f1_mhz"], len(mw))
            if self.sa_freq is None or len(f) != len(self.sa_freq) or not np.allclose(f, self.sa_freq):
                self.sa_history.clear()  # new settings: start over
                self.reset_sweep_hold()
            self.sa_freq = f
            self.sa_history.append(mw)
            self.sa_count += 1
            self.sa_seconds = sweep.get("seconds", 0.0)
            if self.sa_mode.currentText() != "instant":  # the highest (lowest) per frequency over the hold window
                now = time.monotonic()
                if self.sa_window_start is None:
                    self.sa_window_start = now
                keep = np.minimum if self.sa_mode.currentText() == "min hold" else np.maximum
                self.sa_held = mw if self.sa_held is None else keep(self.sa_held, mw)
                if now - self.sa_window_start >= self.sa_hold.value():
                    self.sa_shown, self.sa_held = self.sa_held, None
                    self.sa_window_start = now
                    self.sa_window_no += 1

    def draw_sweep(self, force=False):
        """The average of the last sweeps (in mW), at most twice a second, only while the panel shows."""
        if not self.show_boxes["tinysa"].isChecked() or not self.sa_history:
            return
        if self.sa_count == self.sa_drawn and not force:
            return
        self.sa_drawn = self.sa_count
        f = self.sa_freq
        holding = self.sa_mode.currentText() != "instant"
        if holding:  # the last finished window, or the first one while it builds up
            mw = self.sa_shown if self.sa_shown is not None else self.sa_held
            if mw is None:
                return
        else:
            mw = np.mean(self.sa_history, axis=0)  # average in linear power, not in dB
        in_mw = self.sa_unit.currentText() == "mW"
        y = mw if in_mw else 10 * np.log10(mw)
        self.sa_curve.setData(f, y)
        self.sa_plot.setLabel("left", f"power ({'mW' if in_mw else 'dBm'})", **{"font-size": AXIS_LABEL})
        i = int(np.argmax(mw))
        self.sa_info.setText(f"peak {f[i]:.4f} MHz   {10 * np.log10(mw[i]):.1f} dBm   {mw[i]:.3g} mW")
        shown = (f"{self.sa_mode.currentText()}, window {self.sa_window_no + 1}: "
                 f"{time.monotonic() - self.sa_window_start:.1f} of {self.sa_hold.value():g} s" if holding and
                 self.sa_window_start is not None else f"{len(self.sa_history)}/{self.sa_history.maxlen} averaged")
        saving = f"   saving to data/{self.sa_csv.name}" if self.sa_csv is not None and self.sweeper is not None else ""
        self.sa_status.setText(f"sweep {self.sa_count}   {self.sa_seconds * 1e3:.0f} ms   {shown}{saving}")

    def read_results(self):
        """Each event's results from the server (UDP on this computer): kept, drawn once a second."""
        while self.udp.hasPendingDatagrams():
            data = self.udp.receiveDatagram().data()
            try:
                ev = json.loads(bytes(data))
            except ValueError:
                continue
            if "points" not in ev:  # only the margin of an event already received (its times came after its line)
                for row in reversed(self.event_times):
                    if row["event"] == ev.get("event"):
                        row["margin"] = ev.get("margin_ms")
                        self.timing_drawn = -1  # redraw the note
                        break
                continue
            self.last_event = ev
            st = ev.get("steps") or {}
            if st.get("total") is not None:
                row = {k: st.get(k) for k, _, _ in TIMING_STEPS}
                row.update(event=ev["event"], since=ev.get("since"), margin=ev.get("margin_ms"))
                self.event_times.append(row)

    def draw_event(self):
        ev = self.last_event
        if ev is None or ev is self.event_drawn:
            return
        self.event_drawn = ev
        pts = np.array(ev["points"], float)
        n = len(pts)
        f = ev.get("center_mhz", CENTER_MHZ) + (np.arange(n) - (n - 1) / 2) * ev.get("step_mhz", 0.002)
        self.event_xy = (f, pts)
        self.event_curve.setData(f, pts)
        done = ev.get("done_s")
        when = (time.strftime("%H:%M:%S", time.localtime(done)) + f".{int(done * 1e3) % 1000:03d}") if done else "?"
        total = (ev.get("steps") or {}).get("total")
        self.event_plot.setTitle(f"event {ev['event']}, completed {when}, event to RF "
                                 + (f"{total:.2f} ms" if total is not None else "? ms") + f" ({ev.get('how')})",
                                 color=INK, size="11pt")
        mode = ev.get("mode", "")
        self.panels["profile"].setTitle(mode if mode.startswith("AI") else f"Profile played: {mode}")

    def hover_event(self, pos):
        """The value of the point nearest the mouse (within 12 pixels)."""
        f, y = self.event_xy
        vb = self.event_plot.getPlotItem().vb
        if len(f) == 0 or not self.event_plot.sceneBoundingRect().contains(pos):
            self.event_tip.setText("")
            self.event_dot.setData([], [])
            return
        mouse = vb.mapSceneToView(pos)
        px = vb.mapViewToScene(pg.Point(mouse.x(), mouse.y()))
        i = int(np.argmin(np.abs(f - mouse.x())))
        p = vb.mapViewToScene(pg.Point(f[i], y[i]))
        if np.hypot(p.x() - px.x(), p.y() - px.y()) > 12:
            self.event_tip.setText("")
            self.event_dot.setData([], [])
            return
        self.event_dot.setData([f[i]], [y[i]])
        self.event_tip.setText(f"point {i}\n{f[i]:.4f} MHz\n{y[i]:.4f}")
        right = i > 0.7 * len(f)
        self.event_tip.setAnchor((1, 1) if right else (0, 1))
        self.event_tip.setPos(f[i], y[i])

    def timing_label(self, item, i, x, y):
        for key, (curve, bars) in self.timing_curves.items():
            if curve is item:
                sd = bars.opts["sd"][i] if bars.opts.get("sd") is not None and i < len(bars.opts["sd"]) else 0.0
                return f"events around {x:.0f} (mean of up to {self.group.value()})\n{item.name()}: {y:.2f} ± {sd:.2f} ms"
        return None

    def since_label(self, item, i, x, y):
        if item is not self.since_curve:
            return None
        h = self.since_bars.opts.get("sd")
        sd = h[i] if h is not None and i < len(h) else 0.0
        return f"events around {x:.0f}\ntime between events: {y:.3f} ± {sd:.3f} s"

    def step_name(self, key, name):
        """The make step is named after the mode that makes the profiles: "AI-inferred profile", "random profile"..."""
        return f"{self.trig_mode.currentText()} profile" if key == "make" else name

    def timing_legend(self, *_):
        self.key_line.setText("   ".join(f'<span style="color:{c}; font-size:14pt;">&#9679;</span> {self.step_name(k, n)}'
                                           for k, n, c in TIMING_STEPS))
        for key, name, _ in TIMING_STEPS:
            if key in getattr(self, "timing_curves", {}):
                self.timing_curves[key][0].opts["name"] = self.step_name(key, name)  # the mouse readout's name

    def margin_label(self, item, i, x, y):
        if item is not self.margin_curve:
            return None
        h = self.margin_bars.opts.get("sd")
        sd = h[i] if h is not None and i < len(h) else 0.0
        return f"events around {x:.0f}\nRF ready before the acquisition: {y:+.2f} ± {sd:.2f} ms"

    def clear_timing(self):
        """Timing, margins and the status line's counts start afresh; the trigger server keeps playing."""
        st = getattr(self, "served", None)
        if st is not None:
            self.count_base = {"late": st.get("late", 0), "missed": st["missed"], "triggers": st["triggers"]}
            st["played"], st["refused"] = 0, 0
        self.event_times.clear()
        self.draw_timing()
        if st is not None and self.server is not None:
            self.server_tick()

    def draw_timing(self):
        """Each step's time, mean ± spread over groups of events, as the NMR GUI shows it."""
        rows = self.event_times
        self.timing_drawn = len(rows)
        n = self.group.value()
        groups = [rows[i:i + n] for i in range(0, len(rows), n)]
        for key, (curve, bars) in self.timing_curves.items():
            if not groups:
                curve.setData([], [])
                bars.setData(x=np.array([]), y=np.array([]), height=np.array([]))
                continue
            x = np.array([np.mean([r["event"] for r in g]) for g in groups], float)
            y = np.array([np.mean([r[key] for r in g]) for g in groups])
            sd = np.array([np.std([r[key] for r in g]) for g in groups])
            curve.setData(x, y)
            bars.opts["sd"] = sd  # for the mouse readout
            set_bars(self.timing_plot, bars, x, y, sd)
        # time between events: only between consecutive events (a gap in numbers is not one interval)
        pairs = [(r["event"], r["since"]) for prev, r in zip(rows, rows[1:])
                 if r.get("since") is not None and r["event"] == prev["event"] + 1]
        sgroups = [pairs[i:i + n] for i in range(0, len(pairs), n)]
        if sgroups:
            x = np.array([np.mean([e for e, _ in g]) for g in sgroups], float)
            y = np.array([np.mean([v for _, v in g]) for g in sgroups])
            sd = np.array([np.std([v for _, v in g]) for g in sgroups])
            self.since_curve.setData(x, y)
            self.since_bars.opts["sd"] = sd
            set_bars(self.since_plot, self.since_bars, x, y, sd)
        else:
            self.since_curve.setData([], [])
            self.since_bars.setData(x=np.array([]), y=np.array([]), height=np.array([]))
        mrows = [(r["event"], r["margin"]) for r in rows if r.get("margin") is not None]
        mgroups = [mrows[i:i + n] for i in range(0, len(mrows), n)]
        if mgroups:
            x = np.array([np.mean([e for e, _ in g]) for g in mgroups], float)
            y = np.array([np.mean([v for _, v in g]) for g in mgroups])
            sd = np.array([np.std([v for _, v in g]) for g in mgroups])
            self.margin_curve.setData(x, y)
            self.margin_bars.opts["sd"] = sd
            self.margin_bars.setData(x=x, y=y, height=2 * sd)
        else:
            self.margin_curve.setData([], [])
            self.margin_bars.setData(x=np.array([]), y=np.array([]), height=np.array([]))
        if rows:
            r = rows[-1]
            margins = [x["margin"] for x in rows if x.get("margin") is not None]
            note = (f"   {len(rows)} events. Last: {r['read']:.2f} + {r['make']:.2f} + "
                    f"{r['build']:.2f} + {r['rf']:.2f} = {r['total']:.2f} ms")
            if margins:
                recent = margins[-self.group.value():]  # the same number of events as each marker
                note += (f"\n   RF ready before the next acquisition by:\n   mean {np.mean(recent):+.1f} ± "
                         f"{np.std(recent):.1f} ms (last {len(recent)}),  last {margins[-1]:+.1f},  least {min(margins):+.1f} ms")
            self.timing_note.setText(note)
            self.timing_note.setToolTip("read event + make profile + FM/AM synthesis + card write = event to RF, on "
                                        "this computer, from the event's arrival. Margin (needs LabVIEW's t_start and "
                                        "t_send in the message): from the profile being wholly at the card's output "
                                        "to the next event's acquisition start; below 0 the acquisition began on the "
                                        "old profile. About +/- 0.3 ms (network time).")
        else:
            self.timing_note.setText("   no events yet")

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
        if MODEL_FILE.is_file():  # loaded whenever it is there, so Apply mode can switch to it
            args += ["--model", str(MODEL_FILE)]
        args += self.trig_args() + ["--event-run-s", f"{self.seconds.value():g}"]
        if not self.monitoring():
            args.append("--no-monitor")
        for w in (self.server_dbm, self.expert):
            w.setEnabled(False)
        self.mode_btn.setEnabled(True)
        self.event_times, self.timing_drawn, self.last_event, self.event_drawn = [], 0, None, None
        self.draw_timing()
        self.event_curve.setData([], [])
        self.event_plot.setTitle("")
        if "--server-dry-run" in sys.argv:  # tests without the hardware
            args.append("--dry-run")
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        proc.setWorkingDirectory(str(SERVER_SCRIPT.parent))
        proc.readyReadStandardOutput.connect(self.server_output)
        proc.finished.connect(self.server_finished)
        self.server, self.server_text = proc, ""
        self.served = {"triggers": 0, "missed": 0, "last": None, "run": None, "shown": None, "rf": False}
        self.count_base = {}
        self.server_cal = load_calibration()[1]  # the server's own calibration, for showing what it plays
        self.server_btn.setText("Trigger server: ON")
        self.server_btn.setStyleSheet(SERVER_ON_STYLE)  # own colours: Windows paints a pressed button blue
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
            late = LATE_LINE.search(line)
            if late:
                st["late"] = int(late.group(1))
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
            m = REFUSED_LINE.search(line)
            if m:  # an event the server did not play: RF stays as it was
                st["refused"] = st.get("refused", 0) + 1
                st["refused_why"] = m.group(1)[:90]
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
        base = self.count_base
        missed = st["missed"] - base.get("missed", 0)
        refused = st.get("refused", 0)
        if st["last"] is None and not refused:
            text = "Waiting for the first event: run LabVIEW (or start the NMR client)"
        else:  # the plots show the events, the profile, the times and the margin; here only problems
            problems = []
            if missed:
                problems.append(f"{missed} missed triggers")
            if refused:
                problems.append(f"{refused} not played (last: {st['refused_why']})")
            text = ",  ".join(problems)
        self.say_status(text, WARN_COLOR if missed or refused else INK)
        if self.show_boxes["profile"].isChecked() and st["run"] and st["run"] != st["shown"]:
            self.show_played(st["run"])
        if self.show_boxes["timing"].isChecked() and len(self.event_times) != self.timing_drawn:
            self.draw_timing()
        if self.show_boxes["event"].isChecked():
            self.draw_event()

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
        self.summary.setText("")  # the plots say it: event, bins, time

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
        self.server_btn.setStyleSheet(SERVER_OFF_STYLE)
        self.server_dbm.setEnabled(True)
        self.expert.setEnabled(True)
        self.mode_btn.setEnabled(False)
        self.model_present()  # it may have been copied in meanwhile
        self.rf_label.setText("RF off")
        self.rf_label.setStyleSheet(f"color: {INK_2}; font-size: 12pt; font-weight: 600;")
        self.log.appendPlainText(f"--- {time.strftime('%H:%M:%S')} trigger server stopped (exit code {code})")
        self.setup, self.cal = load_calibration()
        self.offset.setValue(self.cal.fm_offset_khz)
        self.update_plan()
        if not asked:  # it ended by itself: show why
            self.show_details()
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
        self.status.setStyleSheet(f"color: {color}; font-size: 12pt;")

    def closeEvent(self, event):
        self.closing = True
        self.stop_sweeps(wait=True)  # its CSV closed and the port free before the window goes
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
    base = app.font()
    base.setPointSize(12)  # bigger controls and labels, as in the NMR GUI
    app.setFont(base)
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
