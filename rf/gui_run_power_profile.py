#!/usr/bin/env python3
"""RF window: manual profiles, the trigger server (Infer + drive) or the list server (Drive), and live panels.
    python gui_run_power_profile.py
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
from PyQt6.QtCore import QPoint, QProcess, QUrl, QRect, QSettings, QSize, Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QDesktopServices, QFont
from PyQt6.QtNetwork import QHostAddress, QUdpSocket
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QLayout, QLineEdit,
    QGridLayout, QGroupBox, QMainWindow, QMessageBox, QPlainTextEdit, QSpinBox, QPushButton, QSplitter, QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout,
    QWidget,
)

from mxg_driver import MxgDriver
from rf_calibration import lab, load_calibration, save_offset
from rf_profile import PROFILES_DIR, BinTiming, DriveError, build_waveforms, profile_to_drive, read_profile
from run_log import DATA_DIR as RUN_DATA_DIR, hold_fields, log_event, new_run_id, run_fields
from profile_modes import BAND_HALF_KHZ, CENTER_MHZ, HALF_SPAN_KHZ, NAMES as MODE_NAMES, ORDERS
from baseline_noise import noise_stats
from tcp_run_power_profile import MONITOR_PORT  # noqa: E402

SWEEP_SCRIPT = Path(__file__).resolve().parent / "tools" / "tinysa_sweeps.py"
SWEEP_PORT = 11115
SCOPE_SCRIPT = Path(__file__).resolve().parent / "tools" / "scope_live.py"
SEND_SCRIPT = Path(__file__).resolve().parent / "tools" / "send_list_profile.py"
from rf_calibration import BIN_US as SERVER_BIN_US, DRIVE_MODE, PASSES, PEAK_DBM as SERVER_DBM, STEP_US
from tcp_run_power_profile import EXPERT_MAX_DBM, RECEIVED_DIR, SAFE_MAX_DBM, Refused, at_fixed_cw, \
    to_profile

DRIVE_COLOR, LINE_COLOR = "#d04040", "#2a78d6"
SURFACE, INK, INK_2 = "#fcfcfb", "#0b0b0b", "#52514e"
PROFILE_BLUE, MEASURE_PURPLE = "#2563eb", "#7138e8"
COMMAND_SLATE = "#475569"
PLOT_SURFACE = "#f8fafc"
AXIS_LABEL, TICK_PT = "15pt", 14
ON_COLOR, WARN_COLOR = "#1a8f5a", "#9a6700"
SERVER_OFF_STYLE = ("QPushButton { font-size: 13pt; font-weight: 700; padding: 7px 18px; border: 1px solid #9a9a96;"
                    " border-radius: 4px; background: #f1f1ef; }")
SERVER_ON_STYLE = (f"QPushButton {{ background: {ON_COLOR}; color: white; font-size: 13pt; font-weight: 700;"
                   f" border: 1px solid {ON_COLOR}; border-radius: 4px; padding: 7px 18px; }}"
                   f" QPushButton:disabled {{ background: #9fbfae; color: white; }}")
FAIL_COLOR = "#c62828"
PENDING_STYLE = f"QPushButton {{ color: {WARN_COLOR}; font-weight: 700; border: 2px solid {WARN_COLOR}; border-radius: 4px; padding: 4px 10px; }}"
MODEL_STYLE = ("QPushButton {{ background: {bg}; color: {fg}; font-size: 13pt; font-weight: 700; padding: 7px 18px;"
               " border: 1px solid {border}; border-radius: 4px; }}")
MODEL_STYLES = {"unknown": MODEL_STYLE.format(bg="#f1f1ef", fg="#555555", border="#9a9a96"),
                "ok": MODEL_STYLE.format(bg=ON_COLOR, fg="white", border=ON_COLOR),
                "failed": MODEL_STYLE.format(bg=FAIL_COLOR, fg="white", border=FAIL_COLOR)}
MODEL_OK_LINE = re.compile(r"^model \S+: \d+ points in")
MODEL_FAILED_LINE = re.compile(r"MODEL FAILED: (.*?)(?:\. RF off, trigger server stopped)?$")
HOLD_LEVEL_DBM = -9.0
SERVER_SCRIPT = Path(__file__).resolve().with_name("tcp_run_power_profile.py")
LIST_SCRIPT = Path(__file__).resolve().with_name("tcp_list_profile.py")
DRIVE_PORT = 11112
SERVER_KINDS = ("Infer + drive", "Drive")
DRIVE_MODES = {"production": "production", "test": "test", "drive once": "once", "single pass": "single"}
TEST_CYCLE_LINE = re.compile(r"TEST CYCLE: (.*)$")
LIST_PLAYED_LINE = re.compile(r"^(\S+) profile from \S+: DRIVEN (\d+) bins: run (\S+?), (.*)$")
LIST_REFUSED_LINE = re.compile(r"^\S+ profile from \S+ refused: (.*)$")
PULSE_LINE = re.compile(r"RF on ([\d.]+) ms, now off")
MODEL_FILE = Path(__file__).resolve().parent.parent / "model" / "power_model.pth"  # not in git
PLAYED_LINE = re.compile(r"^(\S+) TRIG from \S+: DRIVEN event (\S+): .*?run (\S+?),.*?"
                         r"(RF switched on|updated in place|reloaded), RF on it ([\d.]+) ms")
TIMING_STEPS = [("read", "read event", "#56B4E9"), ("make", "make profile", "#CC79A7"),
                ("drive", "RF driving", "#0072B2"), ("sum", "total (sum of the three)", "#222222")]
REFUSED_LINE = re.compile(r"^\S+ TRIG from \S+: (event \S+ refused: .*|.*RF unchanged)$")
LATE_LINE = re.compile(r"STARTED BEFORE RF READY \((\d+) so far\)")
SETTINGS = ("ssrf-loop", "gui_run_power_profile")  # QSettings key


class FlowLayout(QLayout):
    """Left-to-right layout that wraps."""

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
                continue
            hint = item.sizeHint()
            if x + hint.width() > r.right() and row_height > 0:
                x, y, row_height = r.x(), y + row_height + self.spacing(), 0
            if move:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x += hint.width() + self.spacing()
            row_height = max(row_height, hint.height())
        return y + row_height - rect.y() + m.bottom()


def labelled(*parts):
    """Widgets kept together when wrapping."""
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
        box.setSpecialValueText(special)
    return box


def style_plot(plot, bottom, left):
    if hasattr(plot, "setBackground"):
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
    plot.getAxis("left").setWidth(92)


NOISE_DIR = RUN_DATA_DIR / "baseline"
MARGIN_COLOR = "#7b3fa0"
LEFT_COLOR = "#2a9d5c"
READY_COLOR = "#b07400"


def plot_keys(*pairs):
    """Legend line: (colour, text), ..."""
    label = QLabel("&nbsp;&nbsp;&nbsp;".join(f'<span style="color:{c}; font-size:14pt;">&#9679;</span> {t}'
                                             for c, t in pairs))
    label.setWordWrap(True)
    return label


def plot_key(colour, text):
    """Legend line above a plot."""
    label = QLabel(f'<span style="color:{colour}; font-size:14pt;">&#9679;</span> {text}')
    label.setWordWrap(True)
    return label


def anchor(plot):
    """Invisible point that keeps a value in the auto range."""
    item = plot.plot([], [], pen=None, symbol="o", symbolSize=1, symbolPen=None, symbolBrush=None)
    item.anchor_only = True
    return item


class Hover:
    """Mouse readout: nearest point (15 px) or the cursor; a click pins it."""

    def __init__(self, plot, label=None):
        self.plot, self.label = plot, label
        item = plot.getPlotItem()
        self.vb = item.vb
        self.tip = pg.TextItem("", color=INK, fill=pg.mkBrush(255, 255, 255, 230), border=pg.mkPen("#8a93a3"))
        self.tip.setZValue(20)
        self.dot = pg.ScatterPlotItem(size=10, brush=pg.mkBrush(DRIVE_COLOR), pen=None)
        self.dot.setZValue(19)
        item.addItem(self.tip, ignoreBounds=True)
        item.addItem(self.dot, ignoreBounds=True)
        self.pinned = False
        plot.scene().sigMouseMoved.connect(self.moved)
        plot.scene().sigMouseClicked.connect(self.clicked)

    def clicked(self, ev):
        if ev.button() != Qt.MouseButton.LeftButton:
            return
        inside = self.vb.sceneBoundingRect().contains(ev.scenePos())
        if self.pinned or not inside:
            self.pinned = False
            self.tip.border = pg.mkPen("#8a93a3")
            self.moved(ev.scenePos())
            return
        self.moved(ev.scenePos())
        self.pinned = bool(self.tip.textItem.toPlainText())
        if self.pinned:
            self.tip.border = pg.mkPen(DRIVE_COLOR, width=2)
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
        real = lambda v, log: 10 ** v if log else v
        if best is not None and best[0] <= 15:
            _, item, i, x, y = best
            rx, ry = real(x, logx), real(y, logy)
            text = self.label(item, i, rx, ry) if self.label else None
            text = text or f"{xname}: {rx:.6g}\n{yname}: {ry:.4g}"
            self.dot.setData([x], [y])
        else:
            x, y = m.x(), m.y()
            text = f"{xname}: {real(x, logx):.6g}\n{yname}: {real(y, logy):.4g}"
            self.dot.setData([], [])
        (x0, x1), _ = self.vb.viewRange()
        self.tip.setAnchor((1, 1) if x > (x0 + x1) / 2 else (0, 1))
        self.tip.setPos(x, y)
        self.tip.setText(text)


def set_bars(plot, bars, x, y, sd):
    """Mean ± sd bars that work on a log axis."""
    if not plot.getPlotItem().ctrl.logYCheck.isChecked():
        bars.setData(x=x, y=y, height=2 * sd)
        return
    with np.errstate(divide="ignore", invalid="ignore"):
        top, mid = np.log10(y + sd), np.log10(y)
        bottom = np.log10(np.where(y - sd > 0, y - sd, y / 10))
    ok = np.isfinite(top) & np.isfinite(mid) & np.isfinite(bottom)
    bars.setData(x=x[ok], y=mid[ok], top=(top - mid)[ok], bottom=(mid - bottom)[ok])


def bin_steps(freq_mhz, values):
    """Step line per bin, broken at gaps."""
    order = np.argsort(freq_mhz)
    f, y = np.asarray(freq_mhz)[order], np.asarray(values)[order]
    gaps = np.diff(f)
    gaps = gaps[gaps > 1e-9]
    half = min(gaps.min() / 2, 0.00135) if len(gaps) else 0.001
    xs, ys = [], []
    if len(gaps) and gaps.min() / 2 > half:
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


def display_steps(freq_mhz, values):
    """Draw bin levels without artificial drops to zero between bins."""
    order = np.argsort(freq_mhz)
    f, y = np.asarray(freq_mhz)[order], np.asarray(values)[order]
    gaps = np.diff(f)
    positive = gaps[gaps > 1e-9]
    half = min(positive.min() / 2, 0.00135) if len(positive) else 0.001
    xs, ys = [], []
    for i, (freq, value) in enumerate(zip(f, y)):
        if i and freq - f[i - 1] > 2 * half + 1e-9:
            xs.append(np.nan)
            ys.append(np.nan)
        xs.extend((freq - half, freq + half))
        ys.extend((value, value))
    return np.array(xs), np.array(ys)


class DriveThread(QThread):
    """Drives the hardware off the GUI thread; RF always off at the end."""
    message = pyqtSignal(str)
    rf_on = pyqtSignal(str)  # run id
    applied = pyqtSignal(str)  # run id of the new segment after a change
    done = pyqtSignal(str)  # error or empty

    def __init__(self, setup, calibration, cw_dbm, fields, seconds, waves=None, hold=None):
        super().__init__()
        self.setup, self.calibration, self.cw_dbm, self.fields = setup, calibration, cw_dbm, fields
        self.seconds, self.waves, self.hold = seconds, waves, hold
        self.stop_flag = threading.Event()
        self.changes = queue.Queue()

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
                    end = time.monotonic() + self.seconds if self.seconds else None
                    while not self.stop_flag.is_set() and (end is None or time.monotonic() < end):
                        try:
                            kind, args, fields = self.changes.get(timeout=0.1)
                        except queue.Empty:
                            continue
                        if kind == "offset":
                            mxg.change_offset(*args)
                        else:
                            mxg.change_waveforms(*args)
                        log_event("off", run_id, **self.fields)
                        new_id = new_run_id("mxg")
                        run_id = new_id if new_id != run_id else run_id + "b"
                        self.fields = fields
                        log_event("on", run_id, **fields)
                        self.applied.emit(run_id)
                finally:
                    mxg.stop()
                    if logged:
                        log_event("off", run_id, **self.fields)
                    self.message.emit("RF off")
        except Exception as e:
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
        self.applied = None

        # --- top bar
        self.profile = QComboBox()
        self.profile.setMinimumContentsLength(22)
        self.reload_profiles()
        self.profile.currentTextChanged.connect(self.update_plan)
        self.browse = QPushButton("Open...")
        self.browse.clicked.connect(self.open_profile)
        self.bin_us = spin(0, 100000, SERVER_BIN_US, 1, " µs", 1, special="auto (1/spacing)")
        self.bin_us.setToolTip("dwell per bin (weight 1), plus the step; auto: 1 / closest bin spacing")
        self.pass_us = spin(0, 1e6, 0, 1, " µs", 10, special="off")
        self.pass_us.setToolTip("time for one whole pass, shared out by time_weight; overrides bin dwell")
        self.reverse = QCheckBox("reverse")
        self.keep_average = QCheckBox("keep average")
        self.keep_average.setToolTip("with time weights: change each level so its power over a pass stays as with equal times")
        self.seconds = spin(0, 86400, 600, 0, " s", 10, special="until Stop")
        self.seconds.setToolTip("manual Start: how long the profile is driven. Trigger server: RF off when no new event "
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
                                   "computer's triggers; shows the last profile driven. Press again: RF off, stopped")
        self.server_dbm = spin(-20.0, SAFE_MAX_DBM, SERVER_DBM, 1, " dBm", 0.5)
        self.server_dbm.setToolTip(f"the trigger server's level: the MXG sits here and no bin goes above it. Set the "
                                   f"NMR GUI's power (the top of its profile) to the same. Above {SAFE_MAX_DBM:g} dBm: "
                                   "tick Expert")
        self.expert = QCheckBox("Expert")
        self.expert.setToolTip(f"allow a level above {SAFE_MAX_DBM:g} dBm (up to {EXPERT_MAX_DBM:g}): only with the "
                               "tinySA protected by its pad")
        self.expert.toggled.connect(self.toggle_expert)
        self.server_level = SERVER_DBM
        self.model_flag = QPushButton("Model")
        self.model_flag.clicked.connect(self.show_details)
        self.model_why = ""
        self.set_model_flag("unknown")
        self.nan_test_btn = QPushButton("Test: NaN profile")
        self.nan_test_btn.setToolTip("model check while running (AI-inferred mode): the next event's profile is made "
                                     "NaN, as a failing model's. The server must switch RF off and stop, and Model "
                                     "turns red. Start the trigger server again afterwards")
        self.nan_test_btn.setEnabled(False)
        self.nan_test_btn.clicked.connect(self.nan_profile_test)
        self.debug_io = QCheckBox("Debug: save model I/O")
        self.debug_io.setToolTip("each event's model input (the points) and output (bins: MHz, mW), with the code path, "
                                 "go to rf/data/last_event_io.json, replaced each event. Replay: model/power_model.py "
                                 "--event. Written after the RF changed; off, it costs nothing")
        self.debug_io.toggled.connect(self.debug_io_changed)
        self.server_kind = QComboBox()
        self.server_kind.addItems(list(SERVER_KINDS))
        self.server_kind.setToolTip("Infer + drive: LabVIEW's NMR events (TRIG) become profiles here (AI model or a "
                                    "test mode), tcp_run_power_profile.py. Drive: another program sends ready-made "
                                    "profiles (FREQ / POW lines, with or without SOUR:LIST:, then EOT) and they are "
                                    "driven as sent, tcp_list_profile.py. Only one runs: stop the server to switch")
        self.play_mode = QComboBox()
        self.play_mode.addItems(list(DRIVE_MODES))
        self.play_mode.setCurrentText({v: k for k, v in DRIVE_MODES.items()}[DRIVE_MODE])
        self.play_mode.setToolTip("production: as Infer + drive, each profile is driven pass after pass (no gap) until the "
                                  "next one; RF off 'run' seconds after the last. test: RF on and off with the times "
                                  "you set (gap 0: no gap), to check the power on the tinySA; can be changed while it "
                                  "runs. drive once: each profile gets RF for the time set, then RF off, then FINISHED "
                                  "(as the old list-mode server). single pass: each profile is driven for the passes set, "
                                  "the AM dark around them, then RF off, then FINISHED")
        self.play_ms = spin(1, 60000, 100, 0, " ms", 10)
        self.play_ms.setToolTip("drive once: how long each profile gets RF")
        self.play_passes = spin(1, 100000, PASSES, 0, " pass", 1)
        self.play_passes.setToolTip("single pass: passes per profile, then RF off")
        self.test_on_ms = spin(1, 60000, 50, 0, " ms", 10)
        self.test_on_ms.setToolTip("test: RF on this long each cycle. The RF output is switched over SCPI, so a few ms "
                                   "uncertain: the measured times show every 10 s")
        self.test_gap_ms = spin(0, 60000, 0, 0, " ms", 10, special="no gap")
        self.test_gap_ms.setToolTip("test: RF off this long between (a true off, not the AM floor); 0: no gap")
        for w in (self.test_on_ms, self.test_gap_ms):
            w.valueChanged.connect(self.send_test_times)
        self.drive_dwell = spin(1, 10000, SERVER_BIN_US, 2, " µs", 1)
        self.drive_dwell.setToolTip(f"dwell per bin, + {STEP_US:g} µs step")
        self.use_dwell = QCheckBox("client's DWEL")
        self.use_dwell.setToolTip("use the DWEL line of each message (in s) as the dwell instead (a message without "
                                  "one uses the dwell on the left)")
        self.power_in = QComboBox()
        self.power_in.addItems(["mW", "dBm"])
        self.power_in.setToolTip("the unit of the POW values the client sends")
        self.random_btn = QPushButton("Send random")
        self.random_btn.setToolTip("send the running Drive server one random test profile, as a client would: 20 bins "
                                   "in two groups, strongest bin at the level. Turns the RF on for it")
        self.random_btn.setEnabled(False)
        self.random_btn.clicked.connect(self.send_random)
        self.play_mode.currentTextChanged.connect(self.drive_fields)
        self.server_kind.currentTextChanged.connect(self.server_kind_changed)
        self.trig_mode = QComboBox()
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
        self.trig_order.setToolTip("the order the card drives the bins: forward = low to high frequency, reverse = high "
                                   "to low. If the drive is right, every line measures the same either way")
        self.trig_periods = spin(0.1, 10.0, 2.0, 1, "", 0.5)
        self.trig_periods.setToolTip("sinusoidal: full sine periods across the band")
        self.mode_btn = QPushButton("Apply mode")
        self.mode_btn.setToolTip("the running trigger server uses this from the next event")
        self.mode_btn.setEnabled(False)
        self.mode_btn.clicked.connect(self.apply_trig_mode)
        self.active_mode = None
        self.mode_sent = []
        self.show_boxes = {}
        for key, name, on, tip in (
                ("profile", "profile", True, "the profile driven"),
                ("event", "NMR event", True, "the last NMR event's signal"),
                ("timing", "timing", True, "each step's time per event, and the time between events"),
                ("tinysa", "tinySA", False, "the tinySA's spectrum, from a program of its own at low priority: it does "
                                            "not slow the trigger server. Hidden: that program stops, the port is free"),
                ("scope", "scope", False, "the driven RF measured by the oscilloscope, over the RF "
                                          "applied; from a program of its own, while the server runs"),
                ("details", "details", False, "the table of bins, time per bin and Messages (the server's output); "
                                              "they open by themselves when something goes wrong")):
            box = QCheckBox(name)
            box.setChecked(on)
            box.setToolTip(f"show {tip}. With NMR event and timing both hidden, the server sends no results")
            box.toggled.connect(lambda checked, k=key: self.show_panel(k, checked))
            self.show_boxes[key] = box
        self.trig_mode.currentTextChanged.connect(self.trig_fields)
        for w in (self.trig_freq, self.trig_span, self.trig_periods):
            w.valueChanged.connect(self.mode_state)
        self.trig_order.currentTextChanged.connect(self.mode_state)
        self.model_present()
        self.trig_fields()
        self.server_btn.toggled.connect(self.toggle_server)
        self.server_btn.setStyleSheet(SERVER_OFF_STYLE)
        self.server = None
        self.drive_mode = False
        self.drive_test = False
        width = 0
        for button, texts in ((self.server_btn, ("Trigger server: off", "Trigger server: ON", "Drive server: off",
                                                 "Drive server: ON", "stopping...")),
                              (self.model_flag, ("AI model: FAILED", "AI model: OK"))):
            now_text = button.text()
            for t in texts:
                button.setText(t)
                width = max(width, button.sizeHint().width())
            button.setText(now_text)
        for button in (self.server_btn, self.model_flag):
            button.setFixedWidth(width)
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
        self.advanced.setToolTip("show the manual controls too: drive a profile file (Start, Apply, Stop, bin dwell, "
                                 "pass, reverse), the FM offset check (Hold 0 V, Save offset), plot units, Reset")
        self.clear_btn = QPushButton("Clear")
        self.clear_btn.setToolTip("Clear the timing plots (steps, time between events, margin) and start them afresh (the trigger server keeps driving)")
        self.clear_btn.clicked.connect(self.clear_timing)
        bar = self.bar = FlowLayout()
        self.events_unit = labelled("events ->", self.trig_mode, self.trig_freq, "span", self.trig_span, "periods",
                                    self.trig_periods, self.trig_order, self.mode_btn)
        self.on_label, self.gap_label = QLabel("on"), QLabel("gap")
        self.drive_unit = labelled("profiles ->", self.play_mode, self.on_label, self.test_on_ms, self.gap_label,
                                   self.test_gap_ms, self.play_ms, self.play_passes, "dwell", self.drive_dwell,
                                   self.use_dwell, "power in", self.power_in, self.random_btn)
        frequent = (labelled("server", self.server_kind), self.events_unit, self.drive_unit,
                    labelled("level", self.server_dbm, self.expert, self.server_btn, self.model_flag),
                    labelled("run", self.seconds),
                    labelled("show", *self.show_boxes.values(), self.clear_btn),
                    labelled(self.save_defaults_btn, self.advanced))
        self.advanced_units = (labelled("profile", self.profile, self.browse), labelled("bin dwell", self.bin_us),
                               labelled("pass", self.pass_us), labelled(self.reverse, self.keep_average),
                               labelled(self.start_btn, self.apply_btn, self.stop_btn),
                               labelled("FM offset", self.offset, self.offset_from),
                               labelled(self.hold_btn, "line at", self.measured, self.save_offset_btn),
                               labelled("show", self.show_as, "in", self.unit), labelled(self.reset_defaults_btn),
                               labelled(self.nan_test_btn, self.debug_io))
        self.manual_units = self.advanced_units[:7]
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
        self.plot.setBackground(PLOT_SURFACE)
        self.plot.showGrid(x=True, y=True, alpha=0.09)
        self.curve = self.plot.plot(pen=pg.mkPen(PROFILE_BLUE, width=2.5), connect="finite")
        self.zero = anchor(self.plot)
        self.profile_info = QLabel("")
        self.profile_info.setStyleSheet(f"color: {INK_2}; font-size: 11pt;")
        self.profile_unit = QComboBox()
        self.profile_unit.addItems(["mW", "dBm"])
        self.profile_unit.setCurrentText(self.unit.currentText())
        self.profile_unit.currentTextChanged.connect(self.unit.setCurrentText)
        self.unit.currentTextChanged.connect(self.profile_unit.setCurrentText)
        profile_header = QHBoxLayout()
        profile_header.addWidget(self.profile_info, 1)
        profile_header.addWidget(self.profile_unit)
        self.profile_widget = QWidget()
        profile_layout = QVBoxLayout(self.profile_widget)
        profile_layout.setContentsMargins(0, 0, 0, 0)
        profile_layout.setSpacing(4)
        profile_layout.addLayout(profile_header)
        profile_layout.addWidget(self.plot, 1)
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(["MHz", "level dBm", "weight", "µs", "FM V", "AM V", "over a pass dBm"])
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.table.setWordWrap(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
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
        row.layout().addStretch(1)
        tl.addWidget(row)
        self.timing_plot = pg.PlotWidget()
        style_plot(self.timing_plot, "event number", "ms")
        self.key_line = QLabel("")
        self.key_line.setToolTip("From the TCP line's arrival on this computer:\n"
                                 "read event: the line into header and points\n"
                                 "make profile: the model's prediction (or the test mode)\n"
                                 "RF driving: FM/AM synthesis + card write + the card's queue (5.1 ms) + one pass of "
                                 "the new profile (1.3 ms), until the RF has driven the whole new profile\n"
                                 "total = the sum of the three. Below: RF ready after the trigger = the delivery from "
                                 "LabVIEW + this total")
        tl.addWidget(self.key_line)
        self.timing_curves = {}
        for key, name, colour in TIMING_STEPS:
            curve = self.timing_plot.plot(pen=pg.mkPen(colour, width=2.5 if key == "sum" else 1.5), symbol="o",
                                          symbolSize=7, symbolBrush=colour, symbolPen=None, name=name)
            bars = pg.ErrorBarItem(pen=pg.mkPen(colour, width=1), beam=0)
            self.timing_plot.addItem(bars)
            self.timing_curves[key] = (curve, bars)
        tl.addWidget(self.timing_plot, 3)
        self.timing_legend()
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
        self.margin_plot = pg.PlotWidget()
        style_plot(self.margin_plot, "event number", "ms")
        self.margin_plot.setMinimumHeight(90)
        self.margin_plot.setXLink(self.timing_plot)
        self.margin_plot.setToolTip("Time left after the trigger: from LabVIEW sending the trigger to the next sweep's "
                                    "start (both on the NMR PC's clock): what LabVIEW gives.\nRF ready after the "
                                    "trigger: from LabVIEW sending the trigger to the RF being wholly on the new "
                                    "profile: the delivery from LabVIEW + the total above: what the RF side takes.\nMargin = time left - RF ready; below 0 the "
                                    "sweep began on the old profile. Mean ± spread like the markers above.")
        self.margin_plot.addItem(pg.InfiniteLine(pos=0, angle=0, pen=pg.mkPen(INK_2, width=1, style=Qt.PenStyle.DashLine)))
        self.margin_curve = self.margin_plot.plot(pen=pg.mkPen(MARGIN_COLOR, width=1.5), symbol="o", symbolSize=6,
                                                  symbolBrush=MARGIN_COLOR, symbolPen=None)
        self.margin_bars = pg.ErrorBarItem(pen=pg.mkPen(MARGIN_COLOR, width=1), beam=0)
        self.margin_plot.addItem(self.margin_bars)
        self.left_curve = self.margin_plot.plot(pen=pg.mkPen(LEFT_COLOR, width=1.5), symbol="o", symbolSize=6,
                                                symbolBrush=LEFT_COLOR, symbolPen=None)
        self.left_bars = pg.ErrorBarItem(pen=pg.mkPen(LEFT_COLOR, width=1), beam=0)
        self.margin_plot.addItem(self.left_bars)
        self.ready_curve = self.margin_plot.plot(pen=pg.mkPen(READY_COLOR, width=1.5), symbol="o", symbolSize=6,
                                                 symbolBrush=READY_COLOR, symbolPen=None)
        self.ready_bars = pg.ErrorBarItem(pen=pg.mkPen(READY_COLOR, width=1), beam=0)
        self.margin_plot.addItem(self.ready_bars)
        tl.addWidget(plot_keys((LEFT_COLOR, "time left after the trigger"), (READY_COLOR, "RF ready after the trigger"),
                               (MARGIN_COLOR, "margin")))
        tl.addWidget(self.margin_plot, 3)
        for pl in (self.timing_plot, self.since_plot):
            pl.setLabel("bottom", "")
        self.event_plot = pg.PlotWidget()
        style_plot(self.event_plot, "frequency (MHz)", "NMR signal")
        self.event_curve = self.event_plot.plot(pen=pg.mkPen(INK, width=1.5))
        self.event_dot = self.event_plot.plot([], [], pen=None, symbol="o", symbolSize=9, symbolBrush=DRIVE_COLOR)
        self.event_tip = pg.TextItem("", color=INK, fill=pg.mkBrush(255, 255, 255, 230), border=pg.mkPen("#8a93a3"))
        self.event_tip.setZValue(10)
        self.event_plot.addItem(self.event_tip, ignoreBounds=True)
        self.event_xy = (np.array([]), np.array([]))
        self.event_plot.scene().sigMouseMoved.connect(self.hover_event)
        self.build_tinysa_panel()
        self.build_scope_panel()
        self.build_noise_panel()
        self.event_box = QWidget()
        lay = QVBoxLayout(self.event_box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.noise_top)
        lay.addWidget(self.event_plot, 1)
        lay.addWidget(self.noise_plot, 1)
        for pl in (self.plot, self.event_plot):
            pl.setMinimumHeight(190)
        self.count_base = {}
        self.panels = {}
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(6)
        for key, title, widget, row, col in (("profile", "Power profile", self.profile_widget, 0, 0),
                                             ("event", "NMR event", self.event_box, 0, 1),
                                             ("timing", "Timing", timing, 1, 0),
                                             ("tinysa", "tinySA", self.sa_widget, 1, 1),
                                             ("scope", "RF monitor", self.sc_widget, 2, 0)):
            box = QGroupBox(title)
            if key in ("profile", "scope"):
                box.setStyleSheet("QGroupBox { font-weight: 600; border: 1px solid #cbd5e1; "
                                  "border-radius: 8px; margin-top: 12px; padding-top: 8px; } "
                                  "QGroupBox::title { subcontrol-origin: margin; left: 12px; padding: 0 5px; }")
            else:
                box.setStyleSheet("QGroupBox { font-weight: 600; }")
            inner = QVBoxLayout(box)
            inner.setContentsMargins(4, 4, 4, 4)
            inner.addWidget(widget)
            grid.addWidget(box, row, col)
            self.panels[key] = box
        self.grid_layout = grid
        self.grid = QWidget()
        self.grid.setLayout(grid)
        self.event_times = []
        self.last_event = None
        self.timing_drawn = 0
        self.event_drawn = None
        self.udp = QUdpSocket(self)
        if not self.udp.bind(QHostAddress(QHostAddress.SpecialAddress.LocalHost), MONITOR_PORT):
            self.udp_note = f"port {MONITOR_PORT} is in use (another of these windows?): events will not be shown here"
        self.udp.readyRead.connect(self.read_results)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(5000)
        self.log.setFont(QFont("Menlo", 10))
        if getattr(self, "udp_note", None):
            self.log.appendPlainText(self.udp_note)
        self.time_plot = pg.PlotWidget()
        style_plot(self.time_plot, "frequency (MHz)", "µs per bin")
        self.time_curve = self.time_plot.plot(pen=pg.mkPen(LINE_COLOR, width=2), connect="finite")
        self.time_zero = anchor(self.time_plot)
        self.hovers = [Hover(self.plot), Hover(self.time_plot), Hover(self.sa_plot), Hover(self.sc_plot),
                       Hover(self.timing_plot, self.timing_label), Hover(self.since_plot, self.since_label),
                       Hover(self.margin_plot, self.margin_label)]
        for pl, redraw in ((self.plot, self.show_plan), (self.time_plot, self.show_plan),
                           (self.timing_plot, self.draw_timing), (self.since_plot, self.draw_timing)):
            pl.getPlotItem().ctrl.logYCheck.toggled.connect(lambda _, r=redraw: r())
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
        self.server_kind_changed()
        self.mode_state()
        self.show_advanced()
        self.update_plan()

    # --- saved defaults
    def saved_widgets(self):
        return {"profile": self.profile, "bin_us": self.bin_us, "pass_us": self.pass_us, "reverse": self.reverse,
                "keep_average": self.keep_average, "advanced": self.advanced, "seconds": self.seconds, "show_as": self.show_as, "unit": self.unit, "server_dbm": self.server_dbm,
                "trig_mode": self.trig_mode, "trig_freq": self.trig_freq, "trig_span": self.trig_span,
                "trig_periods": self.trig_periods, "trig_order": self.trig_order, "server_kind": self.server_kind,
                "play_mode": self.play_mode, "play_ms": self.play_ms, "play_passes": self.play_passes, "test_on_ms": self.test_on_ms,
                "test_gap_ms": self.test_gap_ms, "drive_dwell": self.drive_dwell,
                "use_dwell": self.use_dwell, "power_in": self.power_in,
                **{f"show_{k}": b for k, b in self.show_boxes.items()},
                "sa_center": self.sa_center, "sa_span": self.sa_span, "sa_points": self.sa_points,
                "sa_rbw": self.sa_rbw, "sa_average": self.sa_average, "sa_unit": self.sa_unit,
                "sa_mode": self.sa_mode, "sa_hold": self.sa_hold,
                "sc_address": self.sc_address, "sc_against": self.sc_against, "sc_unit": self.sc_unit}

    @staticmethod
    def widget_value(w):
        if isinstance(w, QComboBox):
            return w.currentText()
        if isinstance(w, QLineEdit):
            return w.text()
        if isinstance(w, QCheckBox) or (isinstance(w, QPushButton) and w.isCheckable()):
            return w.isChecked()
        return w.value()

    @staticmethod
    def set_widget(w, value):
        if isinstance(w, QComboBox):
            if w.findText(str(value)) < 0:
                w.addItem(str(value))
            w.setCurrentText(str(value))
        elif isinstance(w, QLineEdit):
            w.setText(str(value))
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
                    continue
                try:
                    self.set_widget(w, store.value(key))
                except (TypeError, ValueError):
                    pass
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
        if self.server is not None:
            self.set_running(self.worker is not None)
            return
        try:
            self.drive = profile_to_drive(read_profile(self.profile.currentText()), self.timing(), self.setup,
                                          self.calibration())
        except (DriveError, ValueError, OSError) as e:
            self.drive = None
            self.profile_info.setText("")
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
            self.profile_info.setText("")
            return
        self.profile_info.setText(f"{len(d.freq_mhz)} bins  ·  {d.pass_us / 1e3:.3f} ms/pass  ·  CW {d.cw_dbm:.2f} dBm")
        dbm = d.power_over_pass_dbm if self.show_as.currentText() == "power over a pass" else d.power_dbm
        in_mw = self.unit.currentText() == "mW"
        y = 10 ** (dbm / 10) if in_mw else dbm
        xs, ys = display_steps(d.freq_mhz, y)
        self.curve.setData(xs, ys)
        tx, ty = bin_steps(d.freq_mhz, d.bin_us_each)
        self.time_curve.setData(tx, ty)
        lin = not self.time_plot.getPlotItem().ctrl.logYCheck.isChecked()
        self.time_zero.setData([tx[0]] if lin else [], [0.0] if lin else [])
        self.time_plot.setTitle(f"time per bin (step included), pass {d.pass_us / 1e3:.3f} ms", color=INK_2, size="10pt")
        zero = in_mw and not self.plot.getPlotItem().ctrl.logYCheck.isChecked()
        self.zero.setData([xs[0]] if zero else [], [0.0] if zero else [])
        what = "power over a pass" if self.show_as.currentText() == "power over a pass" else "level on bin"
        self.plot.setLabel("left", f"{what} ({'mW' if in_mw else 'dBm'})", **{"font-size": AXIS_LABEL})
        self.table.setRowCount(len(d.freq_mhz))
        for r, row in enumerate(zip(d.freq_mhz, d.power_dbm, d.time_weight, d.bin_us_each, d.fm_volts, d.am_volts,
                                    d.power_over_pass_dbm)):
            for c, text in enumerate(("{:.4f}", "{:.2f}", "{:.2f}", "{:.1f}", "{:+.4f}", "{:+.4f}", "{:.2f}")):
                self.table.setItem(r, c, QTableWidgetItem(text.format(row[c])))
        self.table.resizeColumnsToContents()
        pad = self.table.fontMetrics().horizontalAdvance("00")
        for c in range(self.table.columnCount()):
            self.table.setColumnWidth(c, self.table.columnWidth(c) + pad)

    # --- running
    def show_advanced(self, on=None):
        """Manual controls: with advanced, or while a manual run is on."""
        on = self.advanced.isChecked() or self.worker is not None
        self.advanced.setText("Advanced ▾" if self.advanced.isChecked() else "Advanced ▸")
        server = getattr(self, "server", None) is not None
        for unit in self.advanced_units:
            unit.setVisible(on and not (server and unit in self.manual_units))
        self.bar.invalidate()

    def set_running(self, running):
        """Lock or unlock the settings."""
        self.show_advanced()
        server = self.server is not None
        self.start_btn.setEnabled(not running and not server and self.drive is not None)
        self.hold_btn.setEnabled(not running and not server)
        self.stop_btn.setEnabled(running)
        self.apply_btn.setEnabled(running and self.drive is not None and self.pending())
        self.server_btn.setEnabled(not running)
        for w in (self.profile, self.browse, self.bin_us, self.pass_us, self.reverse, self.keep_average, self.offset):
            w.setEnabled(not (running and self.running_hold) and not server)
        self.seconds.setEnabled(not running)
        self.save_offset_btn.setEnabled(not running and not server)

    def settings(self):
        t = self.timing()
        return (self.profile.currentText(), (t.bin_us, t.pass_us, t.reverse, t.keep_average), self.offset.value())

    def pending(self):
        """Settings changed since last applied."""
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
        self.side.setTabText(1, "Messages •")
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
            return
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
            self.show_details()
            self.say_status(f"failed: {error}", WARN_COLOR)
            self.set_running(False)
        else:
            self.update_plan()

    # --- servers
    def toggle_server(self, on):
        if on and self.server is None:
            self.start_server()
        elif not on and self.server is not None:
            self.server_btn.setText("stopping...")
            self.server_btn.setEnabled(False)
            self.server.closeWriteChannel()  # RF off, server exits
            proc = self.server
            QTimer.singleShot(15000, lambda: proc.state() != QProcess.ProcessState.NotRunning and proc.kill())

    def driving(self):
        """Drive selected."""
        return hasattr(self, "server_kind") and self.server_kind.currentIndex() == 1

    def server_name(self):
        return "Drive server" if self.driving() else "Trigger server"

    def drive_fields(self, *_):
        """Show the drive mode's time fields."""
        mode = DRIVE_MODES.get(self.play_mode.currentText())
        for w in (self.on_label, self.test_on_ms, self.gap_label, self.test_gap_ms):
            w.setVisible(mode == "test")
        self.play_ms.setVisible(mode == "once")
        self.play_passes.setVisible(mode == "single")
        if hasattr(self, "bar"):
            self.bar.invalidate()

    def send_test_times(self, *_):
        """Send new test times to the running server."""
        if self.server is not None and getattr(self, "drive_mode", False) and self.drive_test:
            self.server.write((json.dumps({"on_ms": self.test_on_ms.value(),
                                           "gap_ms": self.test_gap_ms.value()}) + "\n").encode())

    def server_kind_changed(self, *_):
        """Show the selected server's settings."""
        drive = self.driving()
        self.events_unit.setVisible(not drive)
        self.drive_unit.setVisible(drive)
        self.drive_fields()
        if self.server is None:
            self.server_btn.setText(f"{self.server_name()}: off")
        self.server_btn.setToolTip(
            ("run tcp_list_profile.py: profiles from another program (FREQ / POW lines, with or without SOUR:LIST:, "
             "then EOT) on its port, driven as sent with the strongest bin at the level on the left. Press again: "
             "RF off, stopped") if drive else
            ("run tcp_run_power_profile.py --absolute at the level on its left, for the NMR computer's triggers; "
             "shows the last profile driven. Press again: RF off, stopped"))
        self.server_dbm.setToolTip("Drive: the strongest bin of each profile goes out here, the others keep their "
                                   "ratio to it" if drive else
                                   "the trigger server's level: the MXG sits here and no bin goes above it. Set the "
                                   "NMR GUI's power (the top of its profile) to the same")
        self.mode_state()
        self.bar.invalidate()

    def model_present(self):
        """Offer the AI model only if its file is here."""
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
        self.trig_order.setEnabled(key not in ("single", "baseline"))
        if key == "lines" and self.trig_span.value() <= 2 * HALF_SPAN_KHZ:
            self.trig_span.setValue(2 * BAND_HALF_KHZ)
        self.mode_state()

    @staticmethod
    def mode_essentials(settings):
        """Settings the mode uses."""
        uses = {"model": ("order",), "random": ("order",), "single": ("freq_mhz",),
                "sine": ("freq_mhz", "span_khz", "periods", "order"), "lines": ("freq_mhz", "span_khz", "order")}
        return {"mode": settings["mode"], **{k: settings[k] for k in uses.get(settings["mode"], ())}}

    def mode_state(self, *_):
        """Mark Apply mode when the menu differs from the running mode."""
        if not hasattr(self, "model_flag"):
            return
        pending = self.active_mode is not None and \
            self.mode_essentials(self.trig_settings()) != self.mode_essentials(self.active_mode)
        self.mode_btn.setText("Apply mode •" if pending else "Apply mode")
        self.mode_btn.setStyleSheet(PENDING_STYLE if pending else "")
        self.mode_btn.setToolTip((f"not applied yet: the server still drives {MODE_NAMES[self.active_mode['mode']]}. "
                                  if pending else "") + "the running trigger server uses this from the next event")
        played = "drive" if self.driving() else (self.active_mode or self.trig_settings())["mode"]
        for w in (self.model_flag, self.nan_test_btn):
            w.setVisible(played == "model")
        if hasattr(self, "panels"):
            baseline = played == "baseline"
            if self.noise_top.isHidden() == baseline:
                self.noise_top.setVisible(baseline)
                self.noise_plot.setVisible(baseline)
                if not baseline:
                    self.shape_curve.setData([], [])
                self.panels["profile"].setVisible(self.show_boxes["profile"].isChecked() and not baseline)
                self.panels["event"].setTitle("NMR event and noise: baseline, RF off" if baseline else "NMR event")
                self.panels["timing"].setTitle("Timing: paused, nothing is driven in baseline (RF off)" if baseline
                                               else "Timing")
                self.fit_grid()
            if not baseline and self.measuring_noise:
                self.stop_noise("stopped: the mode changed")
            self.noise_btn.setEnabled(baseline and self.server is not None)
            self.send_monitor()
        if hasattr(self, "key_line"):
            self.timing_legend()

    def trig_settings(self):
        return {"mode": self.trig_key(), "freq_mhz": round(self.trig_freq.value(), 6),
                "span_khz": self.trig_span.value(), "periods": self.trig_periods.value(),
                "order": self.trig_order.currentText()}

    def trig_args(self):
        t = self.trig_settings()
        return ["--mode", t["mode"], "--freq-mhz", f"{t['freq_mhz']:g}", "--span-khz", f"{t['span_khz']:g}",
                "--periods", f"{t['periods']:g}", "--order", t["order"]] + (["--save-event-io"] if self.debug_io.isChecked()
                                                                              else [])

    def server_run_time(self):
        """Send the new run time."""
        if self.server is not None:
            self.server.write((json.dumps({"run_s": self.seconds.value()}) + "\n").encode())

    def apply_trig_mode(self):
        """Send the mode to the running server."""
        if self.server is not None:
            self.mode_sent.append(self.trig_settings())
            self.server.write((json.dumps(self.trig_settings()) + "\n").encode())

    def set_model_flag(self, state, why=""):
        """unknown, ok or failed (reason in the tooltip)."""
        self.model_state, self.model_why = state, why
        self.model_flag.setText({"unknown": "AI model", "ok": "AI model: OK", "failed": "AI model: FAILED"}[state])
        self.model_flag.setStyleSheet(MODEL_STYLES[state])
        there = MODEL_FILE.is_file()
        self.model_flag.setToolTip({
            "unknown": f"the AI model ({MODEL_FILE.name}): " + ("not checked yet, the trigger server loads it" if there
                                                               else "not in model/, copy it there"),
            "ok": f"{MODEL_FILE.name} loaded and every profile it made so far was fine",
            "failed": f"the model failed: {why}\nRF was switched off and the trigger server stopped. Click: Messages"}[state])

    def debug_io_changed(self, on):
        if self.server is not None:
            self.server.write((json.dumps({"debug_io": on}) + "\n").encode())

    def nan_profile_test(self):
        if self.server is not None:
            self.server.write((json.dumps({"test": "nan_profile"}) + "\n").encode())

    def show_details(self):
        """Open Messages."""
        self.show_boxes["details"].setChecked(True)
        self.side.setCurrentWidget(self.log)

    def monitoring(self):
        """Whether a results panel shows."""
        return self.show_boxes["event"].isChecked() or self.show_boxes["timing"].isChecked()

    def send_monitor(self):
        """Tell the server whether to send results."""
        if getattr(self, "server", None) is not None and getattr(self, "monitor_sent", None) != self.monitoring():
            self.monitor_sent = self.monitoring()
            self.server.write((json.dumps({"monitor": self.monitor_sent}) + "\n").encode())

    def fit_grid(self):
        """Pack the shown panels: 1 fills, 2 side by side, 3 two over one, 4 as 2 x 2, 5 with a third row."""
        shown = {k: not box.isHidden() for k, box in self.panels.items()}
        if shown["timing"] and not shown["tinysa"] and not shown["scope"]:
            left = [k for k in ("profile", "event") if shown[k]]
            place = {"timing": (0, 1, 2, 1), "tinysa": (1, 1, 1, 1), "scope": (1, 1, 1, 1)}
            for i, k in enumerate(left):
                place[k] = (i, 0, 2 if len(left) == 1 else 1, 1)
            for k in ("profile", "event"):
                place.setdefault(k, (0, 0, 1, 1))
        else:
            order = [k for k in ("profile", "scope", "event", "timing", "tinysa") if shown[k]]
            slots = {0: [], 1: [(0, 0, 2, 2)], 2: [(0, 0, 2, 1), (0, 1, 2, 1)],
                     3: [(0, 0, 1, 1), (0, 1, 1, 1), (1, 0, 1, 2)],
                     4: [(0, 0, 1, 1), (0, 1, 1, 1), (1, 0, 1, 1), (1, 1, 1, 1)],
                     5: [(0, 0, 1, 1), (0, 1, 1, 1), (1, 0, 1, 1), (1, 1, 1, 1), (2, 0, 1, 2)]}[len(order)]
            place = dict(zip(order, slots))
            for k in self.panels:
                place.setdefault(k, (0, 0, 1, 1))
        for k, box in self.panels.items():
            self.grid_layout.removeWidget(box)
            self.grid_layout.addWidget(box, *place[k])
        cover = [place[k] for k in self.panels if shown[k]]
        for i in (0, 1, 2):
            self.grid_layout.setRowStretch(i, 1 if any(r <= i < r + rs for r, _, rs, _ in cover) else 0)
        for i in (0, 1):
            self.grid_layout.setColumnStretch(i, 1 if any(c <= i < c + cs for _, c, _, cs in cover) else 0)

    def show_panel(self, key, on):
        """Show or hide a panel (the tinySA program runs only while shown)."""
        if hasattr(self, "panels") and key in self.panels:
            baseline = (self.active_mode or self.trig_settings())["mode"] == "baseline"
            self.panels[key].setVisible(on and not (key == "profile" and baseline))
            self.fit_grid()
        if key == "details" and hasattr(self, "lower"):
            self.lower.setVisible(on)
        if key in ("event", "timing"):
            self.send_monitor()
        if key == "tinysa":
            self.start_sweeps() if on else self.stop_sweeps()
        if key == "scope":
            self.start_scope() if on else self.stop_scope()

    # --- scope panel (tools/scope_live.py)
    def build_scope_panel(self):
        self.sc_address = QLineEdit(getattr(lab, "SCOPE_ADDRESS", None) or "")
        self.sc_address.setPlaceholderText("scope address")
        self.sc_address.setMinimumWidth(230)
        self.sc_address.setToolTip("the scope's VISA address, TCPIP::<address>::INSTR (Save as default keeps it). "
                                   "RF OUT on CH1")
        self.sc_address.editingFinished.connect(self.scope_address_changed)
        self.sc_against = QComboBox()
        self.sc_against.addItems(["frequency", "time"])
        self.sc_against.setToolTip("frequency: one point per bin, after its step. time: the RF level through the pass")
        self.sc_unit = QComboBox()
        self.sc_unit.addItems(["dBm", "mW"])
        for w in (self.sc_against, self.sc_unit):
            w.currentTextChanged.connect(self.draw_scope)
        self.sc_info, self.sc_status = QLabel(""), QLabel("")
        self.sc_info.setStyleSheet(f"color: {INK}; font-weight: 600;")
        for w in (self.sc_info, self.sc_status):
            w.setWordWrap(True)
        self.sc_plot = pg.PlotWidget()
        style_plot(self.sc_plot, "frequency (MHz)", "RF level (dBm)")
        self.sc_plot.setBackground(PLOT_SURFACE)
        self.sc_plot.showGrid(x=True, y=True, alpha=0.35)
        for axis in ("bottom", "left"):
            self.sc_plot.getAxis(axis).setTickPen(pg.mkPen("#64748b", width=1, style=Qt.PenStyle.DotLine))
        self.sc_plot.setMinimumHeight(190)
        self.sc_applied = self.sc_plot.plot(pen=pg.mkPen(COMMAND_SLATE, width=2, style=Qt.PenStyle.DashLine),
                                            connect="finite")
        self.sc_applied.setZValue(5)
        self.sc_line = self.sc_plot.plot(pen=pg.mkPen(MEASURE_PURPLE, width=1.8))
        self.sc_line.setZValue(6)
        self.sc_dots = self.sc_plot.plot([], [], pen=None, symbol="o", symbolSize=7, symbolBrush=MEASURE_PURPLE,
                                         symbolPen=pg.mkPen(PLOT_SURFACE, width=1))
        self.sc_dots.setZValue(6)
        self.sc_widget = QWidget()
        lay = QVBoxLayout(self.sc_widget)
        lay.setContentsMargins(0, 0, 0, 0)
        self.sc_settings = QPushButton("Settings ▸")
        self.sc_settings.setCheckable(True)
        self.sc_address_row = labelled("VISA address", self.sc_address)
        self.sc_address_row.hide()
        self.sc_settings.toggled.connect(self.sc_address_row.setVisible)
        self.sc_settings.toggled.connect(lambda on: self.sc_settings.setText("Settings ▾" if on else "Settings ▸"))
        header = QHBoxLayout()
        header.addWidget(self.sc_against)
        header.addWidget(self.sc_unit)
        header.addStretch(1)
        header.addWidget(self.sc_settings)
        lay.addLayout(header)
        lay.addWidget(self.sc_address_row)
        lay.addWidget(QLabel(f'<span style="color:{COMMAND_SLATE}">&#9548;</span> Commanded &nbsp; '
                             f'<span style="color:{MEASURE_PURPLE}">&#9679;</span> Measured'))
        lay.addWidget(self.sc_info)
        lay.addWidget(self.sc_status)
        lay.addWidget(self.sc_plot, 1)
        self.scoper, self.sc_text, self.sc_last, self.sc_data, self.sc_count = None, "", "", None, 0
        self.sc_restart = False
        self.scope_say("start the server to measure")

    def scope_say(self, text, color=INK_2):
        self.sc_status.setText(text)
        self.sc_status.setStyleSheet(f"color: {color};")
        self.sc_status.setVisible(bool(text))

    def start_scope(self):
        """Runs while the panel is shown and a server is on."""
        if self.scoper is not None or not self.show_boxes["scope"].isChecked():
            return
        if self.server is None:
            self.scope_say("start the server to measure")
            return
        if self.drive_mode and self.use_dwell.isChecked():
            self.scope_say("needs the dwell set here: untick client's DWEL", WARN_COLOR)
            return
        if not self.sc_address.text().strip():
            self.sc_settings.setChecked(True)
            self.scope_say("Enter the VISA address in Settings, then press Enter.", WARN_COLOR)
            return
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        proc.readyReadStandardOutput.connect(lambda: self.scope_output(proc))
        proc.finished.connect(lambda *_: self.scope_finished(proc))
        proc.errorOccurred.connect(lambda *_: self.scope_finished(proc))
        self.scoper, self.sc_text, self.sc_last = proc, "", ""
        self.scope_say("opening the scope...")
        args = ["-u", str(SCOPE_SCRIPT), "--address", self.sc_address.text().strip(), "--level", f"{self.server_level:g}",
                "--bin-us", f"{self.drive_bin_us if self.drive_mode else SERVER_BIN_US:g}", "--server",
                "drive" if self.drive_mode else "infer"]
        if not self.drive_mode or DRIVE_MODES[self.play_mode.currentText()] != "single":
            args.append("--repeat")
        proc.start(sys.executable, args)

    def stop_scope(self, wait=False):
        proc, self.scoper = self.scoper, None
        if proc is None:
            return
        proc.closeWriteChannel()
        if wait:
            if not proc.waitForFinished(5000):
                proc.kill()
            return
        QTimer.singleShot(5000, lambda: proc.state() != QProcess.ProcessState.NotRunning and proc.kill())
        self.scope_say("scope stopped")

    def scope_address_changed(self):
        if not self.sc_address.isModified():
            return
        self.sc_address.setModified(False)
        if self.scoper is None:
            self.start_scope()
        else:
            self.sc_restart = True
            self.stop_scope()

    def scope_output(self, proc):
        text = bytes(proc.readAllStandardOutput()).decode(errors="replace")
        if proc is not self.scoper:
            return
        *lines, self.sc_text = (self.sc_text + text).replace("\r\n", "\n").split("\n")
        for line in filter(None, (x.strip() for x in lines)):
            if line.startswith("DATA "):
                try:
                    self.sc_data = json.loads(line[5:])
                except ValueError:
                    continue
                self.sc_count += 1
                self.draw_scope()
                continue
            self.sc_last = line
            if line.startswith("ready"):
                if self.sc_data is None:
                    self.scope_say("ready for a pass")
                continue
            self.log.appendPlainText(f"scope: {line.removeprefix('scope: ')}")
            self.scope_say(line, WARN_COLOR if line.startswith(("a record", "no RF", "scope: ", "time scale")) else INK_2)

    def scope_finished(self, proc):
        if getattr(self, "closing", False):
            return
        if self.scoper is proc:
            self.scope_output(proc)
            self.scoper = None
            why = (self.sc_text.strip() or self.sc_last or "the program ended").removeprefix("scope: ")
            self.scope_say(f"scope NOT RUNNING: {why}. Untick and tick scope to try again", FAIL_COLOR)
            self.log.appendPlainText(f"scope stopped: {why}")
        elif self.sc_restart and self.scoper is None:
            self.sc_restart = False
            self.start_scope()

    def draw_scope(self, *_):
        """Applied and measured RF of the last pass; the offset common to all bins is taken out and shown."""
        d = self.sc_data
        if d is None:
            return
        f, p, gf, gp = (np.array(d[k]) for k in ("mhz", "dbm", "got_mhz", "got_dbm"))
        ok = ~np.array(d["unclear"], dtype=bool)
        if not ok.any():
            self.sc_info.setText(f"{d['run']}: no bin is measurable, all too near the scope's mirror frequency")
            return
        common = float(np.median((gp - p)[ok]))
        mw = self.sc_unit.currentText() == "mW"
        y = (lambda dbm: 10 ** (dbm / 10)) if mw else (lambda dbm: dbm)
        if self.sc_against.currentText() == "time":
            self.sc_applied.setData(np.column_stack([d["start_us"], d["end_us"]]).ravel(), np.repeat(y(p), 2))
            self.sc_line.setData(np.array(d["t_us"]), y(np.array(d["level_dbm"]) - common))
            self.sc_dots.setData([], [])
            self.sc_plot.setLabel("bottom", "time from the pass start (µs)", **{"font-size": AXIS_LABEL})
        else:
            order = np.argsort(f)
            self.sc_applied.setData(*display_steps(f[order], y(p[order])))
            self.sc_line.setData([], [])
            self.sc_dots.setData(gf[ok], y(gp[ok] - common))
            self.sc_plot.setLabel("bottom", "frequency (MHz)", **{"font-size": AXIS_LABEL})
        self.sc_plot.setLabel("left", f"RF level ({'mW' if mw else 'dBm'})", **{"font-size": AXIS_LABEL})
        khz, db = np.abs(gf - f)[ok] * 1e3, np.abs(gp - p - common)[ok]
        self.sc_info.setText(f"Pass {self.sc_count}  ·  Measured shift {-common:+.2f} dB")
        self.sc_info.setToolTip(f"{d['run']}: frequency within {khz.max():.1f} kHz, level within {db.max():.2f} dB\n"
                                f"measured shifted {-common:+.2f} dB (same for all bins)\nshown {d['seconds']:.2f} s after "
                                + ("it was recorded" if d["repeat"] else "the profile arrived"))
        notes = (["off the scope's screen: levels too low"] if d["clipped"] else []) + (
            [f"{(~ok).sum()} bins left out: too near the scope's mirror frequency"] if not ok.all() else [])
        self.scope_say("; ".join(notes), WARN_COLOR)

    def send_random(self):
        """One random profile to the Drive server, from the test client."""
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)

        def done(*_):
            lines = bytes(proc.readAllStandardOutput()).decode(errors="replace").strip().splitlines()
            self.log.appendPlainText(f"random profile: {lines[-1] if lines else proc.errorString()}")
            self.random_btn.setEnabled(self.server is not None and self.drive_mode)
            proc.deleteLater()
        proc.finished.connect(done)
        self.random_btn.setEnabled(False)
        proc.start(sys.executable, ["-u", str(SEND_SCRIPT), "--random"]
                   + (["--dbm"] if self.power_in.currentText() == "dBm" else []))

    # --- tinySA panel (tools/tinysa_sweeps.py)
    def build_tinysa_panel(self):
        self.sa_center = spin(30.0, 35.0, CENTER_MHZ, 4, " MHz", 0.01)
        self.sa_span = spin(10.0, 2000.0, self.setup.span_khz, 1, " kHz", 50.0)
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
        self.sa_csv = None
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
        self.sa_restart = False
        self.sa_last_line = ""
        self.sa_udp = QUdpSocket(self)
        self.sa_udp.bind(QHostAddress(QHostAddress.SpecialAddress.LocalHost), SWEEP_PORT)
        self.sa_udp.readyRead.connect(self.read_sweeps)
        self.sa_clock = QTimer(self)
        self.sa_clock.timeout.connect(self.draw_sweep)
        self.sa_clock.start(500)

    def set_sweep_average(self, n):
        self.sa_history = deque(self.sa_history, maxlen=n)
        self.draw_sweep(force=True)

    def start_sweeps(self):
        if self.sweeper is not None:
            return
        args = ["-u", str(SWEEP_SCRIPT), "--center", f"{self.sa_center.value():g}", "--span", f"{self.sa_span.value():g}",
                "--points", str(self.sa_points.value()), "--rbw", f"{self.sa_rbw.value():g}"]
        if "--fake-tinysa" in sys.argv:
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
        """Stop the sweep program (killed after 5 s)."""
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
            if line.startswith("tinySA:"):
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
            hint = "close the other program that uses the tinySA: only one program can use its port"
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
        if self.sweeper is proc:
            self.sweeper = None
            self.sweep_warning(self.sa_last_line.replace("tinySA:", "").strip() or "the program ended", stopped=True)
        elif self.sa_restart and self.sweeper is None:
            self.sa_restart = False
            if self.show_boxes["tinysa"].isChecked():
                self.start_sweeps()

    def restart_sweeps(self):
        """Restart the sweep program with new settings."""
        if self.sweeper is not None:
            self.sa_restart = True
            self.stop_sweeps()

    def new_sweep_csv(self):
        return RUN_DATA_DIR / f"spectrum_{time.strftime('%Y%m%d_%H%M%S')}.csv"

    def toggle_sweep_csv(self, on):
        """Start or stop saving the sweeps."""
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
                continue
            mw = 10 ** (np.array(sweep["dbm"]) / 10)
            f = np.linspace(sweep["f0_mhz"], sweep["f1_mhz"], len(mw))
            if self.sa_freq is None or len(f) != len(self.sa_freq) or not np.allclose(f, self.sa_freq):
                self.sa_history.clear()
                self.reset_sweep_hold()
            self.sa_freq = f
            self.sa_history.append(mw)
            self.sa_count += 1
            self.sa_seconds = sweep.get("seconds", 0.0)
            if self.sa_mode.currentText() != "instant":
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
        """Draw the averaged sweeps (mW)."""
        if not self.show_boxes["tinysa"].isChecked() or not self.sa_history:
            return
        if self.sa_count == self.sa_drawn and not force:
            return
        self.sa_drawn = self.sa_count
        f = self.sa_freq
        holding = self.sa_mode.currentText() != "instant"
        if holding:
            mw = self.sa_shown if self.sa_shown is not None else self.sa_held
            if mw is None:
                return
        else:
            mw = np.mean(self.sa_history, axis=0)  # in mW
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
        """Collect event results from the server (UDP)."""
        while self.udp.hasPendingDatagrams():
            data = self.udp.receiveDatagram().data()
            try:
                ev = json.loads(bytes(data))
            except ValueError:
                continue
            if "points" not in ev:  # margin of an earlier event
                for row in reversed(self.event_times):
                    if row["event"] == ev.get("event"):
                        row["margin"], row["left"], row["ready"] = ev.get("margin_ms"), ev.get("left_ms"), \
                            ev.get("ready_ms")
                        self.timing_drawn = -1
                        break
                continue
            self.last_event = ev
            if ev.get("how") == "baseline":
                self.noise_event(ev)
            st = ev.get("steps") or {}
            if st.get("total") is not None:
                out = st.get("output") or 0.0
                drive = st["build"] + st["rf"] + out
                row = {"read": st["read"], "make": st["make"], "drive": drive, "sum": st["read"] + st["make"] + drive,
                       "build": st["build"], "rf": st["rf"], "output": out}
                row.update(event=ev["event"], since=ev.get("since"), margin=ev.get("margin_ms"), left=ev.get("left_ms"),
                           ready=ev.get("ready_ms"))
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
        st = ev.get("steps") or {}
        if ev.get("how") == "baseline":
            self.event_plot.setTitle(f"event {ev['event']}, completed {when}, baseline: RF off", color=INK, size="11pt")
            return
        total = (st["total"] + (st.get("output") or 0.0)) if st.get("total") is not None else None
        self.event_plot.setTitle(f"event {ev['event']}, completed {when}, total on the RF side "
                                 + (f"{total:.2f} ms" if total is not None else "? ms") + f" ({ev.get('how')})",
                                 color=INK, size="11pt")
        mode = ev.get("mode", "")
        if not self.noise_top.isVisible():
            self.panels["profile"].setTitle(mode if mode.startswith("AI") else f"Profile sent: {mode}")

    def hover_event(self, pos):
        """Nearest point value (12 px)."""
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
                text = f"events around {x:.0f} (mean of up to {self.group.value()})\n{item.name()}: {y:.2f} ± {sd:.2f} ms"
                if key == "drive" and self.event_times:
                    r = self.event_times[-1]
                    text += (f"\nlast event: FM/AM synthesis {r['build']:.2f} + card write {r['rf']:.2f} + card queue "
                             f"and one pass {r['output']:.2f} ms")
                return text
        return None

    def since_label(self, item, i, x, y):
        if item is not self.since_curve:
            return None
        h = self.since_bars.opts.get("sd")
        sd = h[i] if h is not None and i < len(h) else 0.0
        return f"events around {x:.0f}\ntime between events: {y:.3f} ± {sd:.3f} s"

    def step_name(self, key, name):
        """Step name after the running mode."""
        played = (self.active_mode or self.trig_settings())["mode"]
        return f"{MODE_NAMES[played]} profile" if key == "make" and played != "baseline" else name

    def timing_legend(self, *_):
        self.key_line.setText("   ".join(f'<span style="color:{c}; font-size:14pt;">&#9679;</span> {self.step_name(k, n)}'
                                           for k, n, c in TIMING_STEPS))
        for key, name, _ in TIMING_STEPS:
            if key in getattr(self, "timing_curves", {}):
                self.timing_curves[key][0].opts["name"] = self.step_name(key, name)

    def margin_label(self, item, i, x, y):
        if item is self.margin_curve:
            bars, what = self.margin_bars, "margin"
        elif item is self.left_curve:
            bars, what = self.left_bars, "time left after the trigger"
        elif item is self.ready_curve:
            bars, what = self.ready_bars, "RF ready after the trigger"
        else:
            return None
        h = bars.opts.get("sd")
        sd = h[i] if h is not None and i < len(h) else 0.0
        return f"events around {x:.0f}\n{what}: {y:+.2f} ± {sd:.2f} ms"

    def clear_timing(self):
        """Clear timing and counts."""
        st = getattr(self, "served", None)
        if st is not None:
            self.count_base = {"late": st.get("late", 0), "triggers": st["triggers"]}
            st["refused"] = 0
        self.event_times.clear()
        self.draw_timing()
        if st is not None and self.server is not None:
            self.server_tick()

    def draw_timing(self):
        """Step times, mean ± sd per group of events."""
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
            bars.opts["sd"] = sd
            set_bars(self.timing_plot, bars, x, y, sd)
        # intervals only between consecutive events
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
        for key, curve, bars in (("margin", self.margin_curve, self.margin_bars), ("left", self.left_curve, self.left_bars),
                                 ("ready", self.ready_curve, self.ready_bars)):
            mrows = [(r["event"], r[key]) for r in rows if r.get(key) is not None]
            mgroups = [mrows[i:i + n] for i in range(0, len(mrows), n)]
            if mgroups:
                x = np.array([np.mean([e for e, _ in g]) for g in mgroups], float)
                y = np.array([np.mean([v for _, v in g]) for g in mgroups])
                sd = np.array([np.std([v for _, v in g]) for g in mgroups])
                curve.setData(x, y)
                bars.opts["sd"] = sd
                bars.setData(x=x, y=y, height=2 * sd)
            else:
                curve.setData([], [])
                bars.setData(x=np.array([]), y=np.array([]), height=np.array([]))
        if rows:
            r = rows[-1]
            margins = [x["margin"] for x in rows if x.get("margin") is not None]
            note = (f"   {len(rows)} events. Last: {r['read']:.2f} + {r['make']:.2f} + {r['drive']:.2f} = "
                    f"{r['sum']:.2f} ms  (RF driving: synthesis {r['build']:.2f} + card write {r['rf']:.2f} + "
                    f"queue and one pass {r['output']:.2f})")
            if margins:
                recent = margins[-self.group.value():]
                note += (f"\n   RF ready before the next acquisition by:\n   mean {np.mean(recent):+.1f} ± "
                         f"{np.std(recent):.1f} ms (last {len(recent)}),  last {margins[-1]:+.1f},  least {min(margins):+.1f} ms")
            self.timing_note.setText(note)
            self.timing_note.setToolTip("read event + make profile + RF driving = total, from the event's arrival; RF "
                                        "driving = FM/AM synthesis + card write + the card's queue + one pass. Margin (needs LabVIEW's t_start and "
                                        "t_send in the message): from the profile being wholly at the card's output "
                                        "to the next event's acquisition start; below 0 the acquisition began on the "
                                        "old profile. About +/- 0.3 ms (network time).")
        else:
            self.timing_note.setText("   no events yet")

    def toggle_expert(self, on):
        """Expert: levels above SAFE_MAX_DBM."""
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
        self.server_dbm.setMaximum(EXPERT_MAX_DBM if on else SAFE_MAX_DBM)

    def start_server(self):
        self.server_level = self.server_dbm.value()
        self.drive_mode = self.driving()
        if self.drive_mode:
            script = LIST_SCRIPT
            self.drive_bin_us = self.drive_dwell.value()
            args = ["-u", str(LIST_SCRIPT), "--max-dbm", f"{self.server_level:g}", "--peak-dbm",
                    f"{self.server_level:g}", "--seconds", f"{self.seconds.value():g}", "--bin-us",
                    f"{self.drive_bin_us:g}", "--stop-on-stdin-close"]
            mode = DRIVE_MODES[self.play_mode.currentText()]
            args += ["--mode", mode]
            if mode == "test":
                args += ["--on-ms", f"{self.test_on_ms.value():g}", "--gap-ms", f"{self.test_gap_ms.value():g}"]
            elif mode == "once":
                args += ["--once-ms", f"{self.play_ms.value():g}"]
            elif mode == "single":
                args += ["--passes", f"{self.play_passes.value():g}"]
            if self.use_dwell.isChecked():
                args.append("--use-dwell")
            if self.power_in.currentText() == "dBm":
                args.append("--dbm")
        else:
            script = SERVER_SCRIPT
            args = ["-u", str(SERVER_SCRIPT), "--absolute", "--max-dbm", f"{self.server_level:g}",
                    "--fixed-cw", f"{self.server_level:g}", "--stop-on-stdin-close"]
            if MODEL_FILE.is_file():
                args += ["--model", str(MODEL_FILE)]
            args += self.trig_args() + ["--event-run-s", f"{self.seconds.value():g}"]
            if not self.monitoring():
                args.append("--no-monitor")
        if self.server_level > SAFE_MAX_DBM:
            args.append("--expert")
        self.monitor_sent = self.monitoring()
        for w in (self.server_dbm, self.expert, self.server_kind, self.play_mode, self.play_ms, self.play_passes,
                  self.drive_dwell, self.use_dwell, self.power_in):
            w.setEnabled(False)
        self.drive_test = self.drive_mode and DRIVE_MODES[self.play_mode.currentText()] == "test"
        self.mode_btn.setEnabled(not self.drive_mode)
        self.event_times, self.timing_drawn, self.last_event, self.event_drawn = [], 0, None, None
        self.draw_timing()
        self.event_curve.setData([], [])
        self.event_plot.setTitle("")
        if "--server-dry-run" in sys.argv:
            args.append("--dry-run")
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        proc.setWorkingDirectory(str(script.parent))
        proc.readyReadStandardOutput.connect(self.server_output)
        proc.finished.connect(self.server_finished)
        self.server, self.server_text = proc, ""
        self.served = {"triggers": 0, "last": None, "run": None, "shown": None, "rf": False}
        self.stop_noise("the trigger server restarted")
        self.count_base = {}
        self.server_cal = load_calibration()[1]
        self.server_btn.setText(f"{self.server_name()}: ON")
        self.server_btn.setStyleSheet(SERVER_ON_STYLE)
        self.set_model_flag("unknown")
        self.nan_test_btn.setEnabled(not self.drive_mode)
        self.active_mode, self.mode_sent = self.trig_settings(), []
        self.mode_state()
        self.log.appendPlainText(f"--- {time.strftime('%H:%M:%S')} {self.server_name().lower()}: {script.name} "
                                 + " ".join(args[2:]))
        self.side.setTabText(1, "Messages •")
        self.set_running(False)
        self.curve.setData([], [])
        self.time_curve.setData([], [])
        self.time_plot.setTitle("")
        self.table.setRowCount(0)
        self.summary.setText("")
        self.say_status("", INK_2)
        self.say_status(f"{self.server_name().lower()} starting...", INK)
        proc.start(sys.executable, args)
        self.server_clock.start(1000)
        self.random_btn.setEnabled(self.drive_mode)
        self.start_scope()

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
            m = MODEL_FAILED_LINE.search(line)
            if m:
                self.set_model_flag("failed", m.group(1))
                st["rf"] = False
                continue
            if MODEL_OK_LINE.search(line):
                self.set_model_flag("ok")
                continue
            if line.startswith("profile mode from the next event:") or line.startswith("mode not changed:"):
                sent = self.mode_sent.pop(0) if self.mode_sent else None
                if sent is not None and line.startswith("profile mode"):
                    self.active_mode = sent
                self.mode_state()
            late = LATE_LINE.search(line)
            if late:
                st["late"] = int(late.group(1))
            m = LIST_PLAYED_LINE.search(line)
            if m:
                st["triggers"] += 1
                pulse = PULSE_LINE.search(m.group(4))
                st["last"] = {"time": m.group(1), "bins": int(m.group(2)),
                              "pulse_ms": float(pulse.group(1)) if pulse else None, "single": "pass(es)" in m.group(4)}
                st["run"], st["rf"] = m.group(3), ("cycling" if m.group(4) == "cycling" else
                                                    not m.group(4).endswith("now off"))
                continue
            if line.startswith("test: ") and st["rf"]:
                st["rf"] = "cycling" if "off" in line else True
                st.pop("cycle", None)
                continue
            m = TEST_CYCLE_LINE.search(line)
            if m:
                st["cycle"] = m.group(1)
                continue
            m = LIST_REFUSED_LINE.search(line)
            if m:
                st["refused"] = st.get("refused", 0) + 1
                st["refused_why"] = m.group(1)[:90]
                continue
            if " RF off: " in line:
                st["rf"] = False
            m = PLAYED_LINE.search(line)
            if m:
                st["triggers"] += 1
                st["last"] = {"time": m.group(1), "event": m.group(2), "how": m.group(4), "ms": float(m.group(5)),
                              "after": "the trigger"}
                st["run"], st["rf"] = m.group(3), True
                continue
            m = REFUSED_LINE.search(line)
            if m:
                st["refused"] = st.get("refused", 0) + 1
                st["refused_why"] = m.group(1)[:90]
                continue
            if line.startswith("RF off"):
                st["rf"] = False

    def server_tick(self):
        """Once a second: status, RF label, last profile."""
        st = self.served
        if getattr(self, "drive_mode", False):
            self.drive_tick(st)
            return
        if st["rf"]:
            self.rf_label.setText("RF ON (trigger)")
            self.rf_label.setStyleSheet(f"color: {ON_COLOR}; font-size: 12pt; font-weight: 600;")
        else:
            self.rf_label.setText("RF off")
            self.rf_label.setStyleSheet(f"color: {INK_2}; font-size: 12pt; font-weight: 600;")
        refused = st.get("refused", 0)
        if (self.active_mode or {}).get("mode") == "baseline":
            self.rf_label.setText("RF off (baseline)")
            self.say_status(self.noise_status(), INK)
            if self.measuring_noise or self.noise_dirty:
                self.draw_noise()
            if self.show_boxes["event"].isChecked():
                self.draw_event()
            return
        if st["last"] is None and not refused:
            text = "Waiting for the first event: run LabVIEW with RF-Soft-Trigger on"
        else:
            text = f"{refused} not driven (last: {st['refused_why']})" if refused else ""
        self.say_status(text, WARN_COLOR if refused else INK)
        if self.show_boxes["profile"].isChecked() and st["run"] and st["run"] != st["shown"]:
            self.show_played(st["run"])
        if self.show_boxes["timing"].isChecked() and len(self.event_times) != self.timing_drawn:
            self.draw_timing()
        if self.show_boxes["event"].isChecked():
            self.draw_event()

    def drive_tick(self, st):
        """drive_tick for the Drive server."""
        last = st["last"] or {}
        if st["rf"] == "cycling":
            self.rf_label.setText("RF on/off (test)")
            self.rf_label.setStyleSheet(f"color: {ON_COLOR}; font-size: 12pt; font-weight: 600;")
        elif st["rf"]:
            self.rf_label.setText("RF ON (drive)")
            self.rf_label.setStyleSheet(f"color: {ON_COLOR}; font-size: 12pt; font-weight: 600;")
        else:
            pulse = last.get("pulse_ms")
            self.rf_label.setText(f"RF off (last pulse {pulse:.0f} ms)" if pulse else
                                  "RF off (single pass done)" if last.get("single") else "RF off")
            self.rf_label.setStyleSheet(f"color: {INK_2}; font-size: 12pt; font-weight: 600;")
        refused = st.get("refused", 0)
        if not st["triggers"] and not refused:
            text = (f"Waiting for a profile on port {DRIVE_PORT}: FREQ / POW lines (with or without SOUR:LIST:), "
                    "then EOT")
            colour = INK
        else:
            text = (f"{st['triggers']} profiles driven, last at {last.get('time', '?')} ({last.get('bins', '?')} bins)"
                    + (f"; test cycle: {st['cycle']}" if st.get("cycle") else "")
                    + (f"; {refused} refused (last: {st['refused_why']})" if refused else ""))
            colour = WARN_COLOR if refused else INK
        self.say_status(text, colour)
        if self.show_boxes["profile"].isChecked() and st["run"] and st["run"] != st["shown"]:
            self.show_played(st["run"])

    def show_played(self, run_id):
        """Show the profile the server saved for this run."""
        path = RECEIVED_DIR / f"{run_id}.csv"
        if not path.is_file():
            return
        try:
            rows = np.loadtxt(path, delimiter=",", comments="#", skiprows=1, ndmin=2)
            profile, _ = to_profile(list(rows[:, 0]), list(rows[:, 1]), f"from_nmr/{run_id}.csv", True)
            setup = replace(self.setup, max_dbm=self.server_level)
            if getattr(self, "drive_mode", False):
                drive = profile_to_drive(profile, BinTiming(bin_us=self.drive_bin_us), setup, self.server_cal)
            else:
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
        self.summary.setText("")

    # --- baseline noise (RF off)
    def build_noise_panel(self):
        self.noise_n = QSpinBox()
        self.noise_n.setRange(10, 10000)
        self.noise_n.setValue(100)
        self.noise_n.setSuffix(" events")
        self.noise_n.setToolTip("how many baseline events are measured against the frozen pol shape (after the events "
                                "that build it)")
        self.shape_n = QSpinBox()
        self.shape_n.setRange(2, 1000)
        self.shape_n.setValue(20)
        self.shape_n.setPrefix("pol shape from ")
        self.shape_n.setSuffix(" events")
        self.shape_n.setToolTip("the first events of a measurement build the baseline shape: their average, fitted "
                                "with the chosen polynomial, then frozen. They are not part of the noise")
        self.shape_order = QComboBox()
        self.shape_order.addItems(["pol3", "pol4", "pol5"])
        self.shape_order.setToolTip("the polynomial fitted to the shape. A curved baseline (a deep Q-curve) may need "
                                    "pol4 or pol5: a shape the fit cannot follow shows up as a wave in the residuals "
                                    "and counts as noise")
        self.noise_btn = QPushButton("Measure noise")
        self.noise_btn.setToolTip("build the pol shape from the first events, then measure every later event "
                                  "against it: the residuals are the noise. Needs the trigger server in baseline mode")
        self.noise_btn.setEnabled(False)
        self.noise_btn.clicked.connect(self.toggle_noise)
        self.noise_save_btn = QPushButton("Open saved")
        self.noise_save_btn.setToolTip("every measurement is saved by itself when it ends, in data/baseline/: "
                                       "noise_<time>.csv (frequency, frozen pol shape, sigma of each point), "
                                       "noise_<time>_events.csv (the raw events, shape events marked), "
                                       "noise_<time>_residuals.csv (each measured event minus the shape) and "
                                       "noise_results.csv (one line per measurement). This opens the folder")
        self.noise_save_btn.setEnabled(False)
        self.noise_save_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(NOISE_DIR))))
        self.noise_save_btn.setEnabled(True)
        self.noise_label = QLabel("Baseline mode: press Measure noise to collect N events")
        self.noise_label.setWordWrap(True)
        self.noise_top = QWidget()
        lay = QVBoxLayout(self.noise_top)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(labelled(self.shape_n, self.shape_order, "then", self.noise_n, self.noise_btn,
                               self.noise_save_btn))
        lay.addWidget(self.noise_label)
        self.noise_stats = QLabel()
        self.noise_stats.setTextFormat(Qt.TextFormat.RichText)
        self.noise_stats.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.noise_stats.setStyleSheet(f"QLabel {{ background: white; border: 1px solid {INK_2}; border-radius: 4px; "
                                       "padding: 8px 12px; }")
        self.noise_stats.setWordWrap(True)
        self.noise_stats.setToolTip("Noise σ: the spread of the residuals (each later event minus the frozen pol shape, "
                                    "around their common offset), the uncertainty of one data point in one event. It "
                                    "includes the instrument noise, drift from event to event, and any shape the "
                                    "polynomial cannot follow. σ / total baseline level: σ against the pol shape "
                                    "(mostly the DC pedestal), not an error on a polarization")
        lay.addWidget(self.noise_stats)
        self.noise_top.hide()
        self.noise_plot = pg.PlotWidget()
        style_plot(self.noise_plot, "frequency (MHz)", "noise σ")
        self.noise_plot.setTitle("noise of each point: spread of the residuals (event − frozen pol shape)",
                                 color=INK, size="11pt")
        self.noise_plot.setXLink(self.event_plot)
        self.noise_band = pg.LinearRegionItem(orientation="horizontal", movable=False, brush=pg.mkBrush(42, 120, 214, 60),
                                              pen=pg.mkPen(None))
        self.noise_band.hide()
        self.noise_plot.addItem(self.noise_band)
        self.noise_mean_line = self.noise_plot.plot(pen=pg.mkPen(LINE_COLOR, width=1.5, style=Qt.PenStyle.DashLine))
        self.noise_curve = self.noise_plot.plot(pen=pg.mkPen(INK, width=1.2))
        self.noise_plot.setToolTip("black: σ of each frequency point, the spread of its residuals (event − frozen "
                                   "shape, around their mean). "
                                   "Dashed: the noise σ of the stat box. Shaded: how far the black line scatters by "
                                   "chance alone. Flat inside the band: one σ describes the whole sweep. Bumps: noisier "
                                   "frequencies. A wave: the polynomial cannot follow the shape (try a higher order)")
        self.noise_plot.hide()
        self.shape_curve = self.event_plot.plot(pen=pg.mkPen(LINE_COLOR, width=2, style=Qt.PenStyle.DashLine))
        self.noise_events = []
        self.noise_setup = (20, 3, 100)
        self.noise_result = None
        self.measuring_noise = self.noise_dirty = False

    def toggle_noise(self):
        if self.measuring_noise:
            self.stop_noise("stopped by hand")
            return
        self.noise_events, self.noise_result = [], None
        self.measuring_noise, self.noise_dirty = True, True
        self.noise_btn.setText("Stop")
        self.noise_saved = None
        self.noise_setup = (self.shape_n.value(), int(self.shape_order.currentText()[3:]), self.noise_n.value())
        for w in (self.shape_n, self.shape_order, self.noise_n):
            w.setEnabled(False)
        self.log.appendPlainText(f"--- {time.strftime('%H:%M:%S')} noise measurement: pol shape from {self.noise_setup[0]} "
                                 f"events (pol{self.noise_setup[1]}), then {self.noise_setup[2]} events")
        self.draw_noise()

    def stop_noise(self, why):
        if getattr(self, "measuring_noise", False):
            self.log.appendPlainText(f"noise measurement {why} after {len(self.noise_events)} events")
            self.measuring_noise = False
            self.compute_noise()
            if self.noise_result and self.noise_result.get("events"):
                self.save_noise(f"stopped ({why}) after {self.noise_result['events']} of {self.noise_setup[2]} events")
        self.measuring_noise = False
        self.noise_idle()

    def noise_idle(self):
        if hasattr(self, "noise_btn"):
            self.noise_btn.setText("Measure noise")
            for w in (self.shape_n, self.shape_order, self.noise_n):
                w.setEnabled(True)

    def noise_event(self, ev):
        if not self.measuring_noise:
            return
        pts = np.array(ev["points"], float)
        if self.noise_events and len(pts) != len(self.noise_events[0][1]):
            self.noise_events = []
            self.log.appendPlainText("noise measurement: the number of points changed, started again")
        if not self.noise_events:
            self.noise_axis = (ev.get("center_mhz", CENTER_MHZ), ev.get("step_mhz", 0.002))
        self.noise_events.append((ev["event"], pts))
        self.noise_dirty = True
        if len(self.noise_events) >= self.noise_setup[0] + self.noise_setup[2]:
            self.compute_noise()
            self.measuring_noise = False
            self.noise_idle()
            self.log.appendPlainText(f"noise measurement done: {self.noise_text()}")
            self.save_noise("complete")

    @staticmethod
    def noise_stats_of(p, x, k, order):
        """See baseline_noise.noise_stats (shared with tools/qcv_noise.py)."""
        return noise_stats(p, x, k, order)

    def compute_noise(self):
        """Noise so far; None until the shape is built."""
        ev = self.noise_events
        k, order, _n = self.noise_setup
        if len(ev) < k:
            self.noise_result = None
            return
        p = np.array([x for _, x in ev])
        nums = np.array([n for n, _ in ev])
        center, step = self.noise_axis
        m = p.shape[1]
        freq = center + (np.arange(m) - (m - 1) / 2) * step
        self.noise_result = {"freq": freq, "shape_events": k, "order": order, "first": int(nums[0]),
                             "shape_last": int(nums[k - 1]), "last": int(nums[-1]),
                             **self.noise_stats_of(p, freq, k, order)}

    @staticmethod
    def coarse(r):
        """Data step size; below 1.5 steps of noise sigma is less certain."""
        return r.get("sigma") and r["resolution"] and r["sigma"] < 1.5 * r["resolution"]

    @staticmethod
    def rel_pct(r):
        """rms of sigma_k / |shape| over the points (relative to the pedestal, not the NMR line)."""
        return f"{r['rel']:.3g}%" if r.get("rel") is not None else "n/a"

    def noise_text(self):
        r = self.noise_result
        if r is None or not r.get("sigma"):
            return "not enough events yet"
        s, n = r["sigma"], r["events"]
        text = (f"noise σ = {s:.3g} per data point in a single event (σ / total baseline level = {self.rel_pct(r)}): spread of the residuals of "
                f"{n} events (events {r['shape_last'] + 1} to {r['last']}) from a pol{r['order']} shape fitted to the "
                f"average of events {r['first']} to {r['shape_last']}; averaging {n} events: {s / np.sqrt(n):.3g}; "
                f"level {r['level']:.6g}")
        if self.coarse(r):
            text += f";  CAUTION: the data's step is {r['resolution']:.3g}, the noise only {s / r['resolution']:.1f} steps"
        return text

    def noise_status(self):
        if self.measuring_noise:
            return "baseline (RF off): " + self.noise_progress()
        saved = getattr(self, "noise_saved", None)
        return "baseline (RF off): " + (f"measurement saved: {saved}" if saved else "press Measure noise")

    def noise_progress(self):
        k, order, n = self.noise_setup
        got = len(self.noise_events)
        return (f"building the pol{order} shape: {got} / {k} events" if got < k else
                f"measuring the noise: {got - k} / {n} events")

    def draw_noise(self):
        self.noise_dirty = False
        self.compute_noise()
        r = self.noise_result
        got = self.measuring_noise
        if r is None or not r.get("sigma"):
            self.noise_label.setText(self.noise_progress() if got else
                                     "Baseline mode: press Measure noise (the first events build the shape)")
            self.noise_stats.setText(f"<b>Noise</b> &nbsp; <span style='color:{INK_2}'>"
                                     + (self.noise_progress() if got else "no measurement yet") + "</span>")
            for c in (self.noise_curve, self.noise_mean_line):
                c.setData([], [])
            self.noise_band.hide()
            self.shape_curve.setData(r["freq"], r["shape"]) if r else self.shape_curve.setData([], [])
            return
        saved = getattr(self, "noise_saved", None)
        self.noise_label.setText(self.noise_progress() if got else
                                 f"pol{r['order']} shape: events {r['first']} to {r['shape_last']}; noise: events {r['shape_last'] + 1} "
                                 f"to {r['last']}" + (f", saved as {saved}" if saved else ""))
        s = r["sigma"]
        self.noise_stats.setText(
            f"<b>Noise σ</b> &nbsp;<b style='font-size:16pt'>{s:.3g}</b> &nbsp; "
            f"<span style='color:{INK_2}'>σ / total baseline level = {self.rel_pct(r)}</span>"
            + (f"<br><b style='color:#9a6700'>CAUTION: the data comes in steps of {r['resolution']:.3g} and the noise is "
               f"only {s / r['resolution']:.1f} steps: more ADC reads per point (# Sample/step) give finer steps</b>"
               if self.coarse(r) else ""))
        f = r["freq"]
        self.shape_curve.setData(f, r["shape"])
        self.noise_curve.setData(f, r["sd"])
        self.noise_mean_line.setData(f[[0, -1]], [s, s])
        self.noise_band.setRegion((s - r["chance"], s + r["chance"]))
        self.noise_band.show()

    def save_noise(self, how):
        """Save shape, noise, raw events, residuals; one line in noise_results.csv."""
        r = self.noise_result
        if r is None or not r.get("sigma"):
            return
        stamp = time.strftime("%Y%m%d_%H%M%S")
        NOISE_DIR.mkdir(parents=True, exist_ok=True)
        path, raw, resid, log = (NOISE_DIR / f"noise_{stamp}.csv", NOISE_DIR / f"noise_{stamp}_events.csv",
                                 NOISE_DIR / f"noise_{stamp}_residuals.csv", NOISE_DIR / "noise_results.csv")
        head = (f"# baseline noise, RF off ({how}), saved {time.strftime('%Y-%m-%d %H:%M:%S')}: shape = pol{r['order']} "
                f"fit to the average of events {r['first']} to {r['shape_last']}; noise = residuals of events "
                f"{r['shape_last'] + 1} to {r['last']}\n# {self.noise_text()}\n")
        freqs = ",".join(f"{f:.6f}" for f in r["freq"])
        k = r["shape_events"]
        try:
            with open(path, "w", encoding="utf-8") as out:
                out.write(head + "freq_mhz,shape,sigma\n")
                for i, f in enumerate(r["freq"]):
                    out.write(f"{f:.6f},{r['shape'][i]:.8g},{r['sd'][i]:.6g}\n")
            with open(raw, "w", encoding="utf-8") as out:
                out.write(head + "event,use," + freqs + "\n")
                for i, (n, p) in enumerate(self.noise_events):
                    out.write(f"{n},{'shape' if i < k else 'noise'}," + ",".join(repr(float(v)) for v in p) + "\n")
            with open(resid, "w", encoding="utf-8") as out:
                out.write(head + "event," + freqs + "\n")
                for (n, _p), row in zip(self.noise_events[k:], r["residuals"]):
                    out.write(f"{n}," + ",".join(f"{v:.6g}" for v in row) + "\n")
            header = ("saved,shape_order,shape_first,shape_last,first_event,last_event,events,sigma,"
                      "sigma_over_level_pct,sigma_of_average,level,resolution,how,file\n")
            if log.exists():
                with open(log, encoding="utf-8") as old:
                    if old.readline() != header:
                        log.rename(NOISE_DIR / f"noise_results_until_{stamp}.csv")
            new = not log.exists()
            with open(log, "a", encoding="utf-8") as out:
                if new:
                    out.write(header)
                s = r["sigma"]
                out.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')},pol{r['order']},{r['first']},{r['shape_last']},"
                          f"{r['shape_last'] + 1},{r['last']},{r['events']},{s:.6g},"
                          f"{r['rel'] if r['rel'] is not None else float('nan'):.4g},{s / np.sqrt(r['events']):.6g},"
                          f"{r['level']:.8g},{format(r['resolution'], '.3g') if r['resolution'] else ''},"
                          f"{how},{path.name}\n")
        except Exception as e:
            self.log.appendPlainText(f"noise measurement NOT saved: {type(e).__name__}: {e}")
            self.show_details()
            return
        self.noise_saved = path.name
        self.log.appendPlainText(f"noise measurement saved: {path} (raw events: {raw.name}; residuals: {resid.name}; "
                                 f"log: {log.name})")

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
        self.server_btn.setText(f"{self.server_name()}: off")
        self.server_btn.setStyleSheet(SERVER_OFF_STYLE)
        for w in (self.server_dbm, self.expert, self.server_kind, self.play_mode, self.play_ms, self.play_passes,
                  self.drive_dwell, self.use_dwell, self.power_in):
            w.setEnabled(True)
        self.random_btn.setEnabled(False)
        self.stop_scope()
        name = "drive server" if getattr(self, "drive_mode", False) else "trigger server"
        self.drive_mode = False
        self.mode_btn.setEnabled(False)
        self.nan_test_btn.setEnabled(False)
        self.active_mode, self.mode_sent = None, []
        self.stop_noise("stopped: the trigger server ended")
        self.mode_state()
        self.show_advanced()
        self.model_present()
        self.rf_label.setText("RF off")
        self.rf_label.setStyleSheet(f"color: {INK_2}; font-size: 12pt; font-weight: 600;")
        self.log.appendPlainText(f"--- {time.strftime('%H:%M:%S')} {name} stopped (exit code {code})")
        self.setup, self.cal = load_calibration()
        self.offset.setValue(self.cal.fm_offset_khz)
        self.update_plan()
        if self.model_state == "failed":
            self.show_details()
            self.say_status(f"MODEL FAILED: RF off, trigger server stopped ({self.model_why[:120]}). "
                            "Fix the model, then start the trigger server again", FAIL_COLOR)
        elif not asked:
            self.show_details()
            self.say_status(f"the {name} stopped by itself: see Messages", WARN_COLOR)

    def save_measured_offset(self):
        error_khz = (self.measured.value() - self.setup.center_mhz) * 1e3
        if abs(error_khz) > 30:
            self.say_status(f"{self.measured.value():.4f} MHz is {error_khz:+.1f} kHz from the centre: read the held "
                            "line again", WARN_COLOR)
            return
        new = self.offset.value() + error_khz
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
        self.stop_sweeps(wait=True)
        self.stop_scope(wait=True)
        if self.server is not None:
            self.server_btn.setText("stopping...")
            self.server.closeWriteChannel()
            if not self.server.waitForFinished(15000):
                self.server.kill()
        if self.worker and self.worker.isRunning():
            self.worker.stop_flag.set()
            self.worker.wait(15000)
        event.accept()


def main():
    app = QApplication(sys.argv)
    base = app.font()
    base.setPointSize(12)
    app.setFont(base)
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
