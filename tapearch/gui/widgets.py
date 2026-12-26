"""Custom painted widgets and small helpers."""
from PySide6.QtCore import QObject, QPointF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPolygonF
from PySide6.QtWidgets import (QComboBox, QFileDialog, QHBoxLayout, QLineEdit,
                               QPushButton, QToolTip, QWidget)

from ..progress import clock
from ..profiles import DEFAULT_PROFILE, MODE_NAMES, PROFILES, custom_profile

BG, GRID, GREEN, AMBER, RED = (QColor(c) for c in
                               ("#101418", "#2a333d", "#4be38a", "#ffb647", "#ff5c5c"))
BLUE = QColor("#4ba8ff")


class Scope(QWidget):
    def __init__(self):
        super().__init__()
        self.traces = []        # [(label, samples in -1..1)]
        self.setMinimumHeight(180)

    def show_traces(self, traces):
        self.traces = traces
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(self.rect(), BG)
        if not self.traces:
            p.setPen(GRID.lighter(200))
            p.drawText(self.rect(), Qt.AlignCenter, "No input")
            return
        h = self.height() / len(self.traces)
        for n, (label, data) in enumerate(self.traces):
            mid = h * (n + 0.5)
            p.setPen(GRID)
            p.drawLine(0, int(mid), self.width(), int(mid))
            p.setPen(AMBER if label.startswith("CLK") else GREEN)
            p.drawText(6, int(h * n + 14), label)
            if len(data) > 1:
                sx = self.width() / (len(data) - 1)
                p.drawPolyline(QPolygonF([QPointF(i * sx, mid - v * h * 0.45)
                                          for i, v in enumerate(data.tolist())]))


class Trend(QWidget):
    """History of tape speed offset."""

    def __init__(self):
        super().__init__()
        self.values = []
        self.setFixedHeight(70)

    def add(self, value):
        self.values = (self.values + [value])[-300:]
        self.update()

    def clear(self):
        self.values = []
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(self.rect(), BG)
        span = max([1.0] + [abs(v) for v in self.values])
        mid = self.height() / 2
        p.setPen(GRID)
        p.drawLine(0, int(mid), self.width(), int(mid))
        p.setPen(AMBER)
        p.drawText(6, 14, f"speed offset history, ±{span:.1f} %")
        if len(self.values) > 1:
            sx = self.width() / 299
            p.drawPolyline(QPolygonF([QPointF(i * sx, mid - v / span * mid * 0.85)
                                      for i, v in enumerate(self.values)]))


class ChunkMap(QWidget):
    """One cell per chunk: grey missing, green received, red bad; outline = latest."""
    CELL = 12

    def __init__(self):
        super().__init__()
        self.total, self.have, self.bad, self.latest = 0, set(), set(), -1
        self.recovered = set()
        self.setMinimumHeight(64)
        self.setMouseTracking(True)

    def set_state(self, total, have, bad, latest, recovered=frozenset()):
        self.recovered = recovered
        self.total, self.have, self.bad, self.latest = total, have, bad, latest
        cols = max(1, self.width() // self.CELL)
        self.setMinimumHeight(max(64, -(-total // cols) * self.CELL))
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        cols = max(1, self.width() // self.CELL)
        for i in range(self.total):
            x, y = i % cols * self.CELL, i // cols * self.CELL
            color = BLUE if i in self.recovered else GREEN if i in self.have else RED if i in self.bad else GRID
            p.fillRect(x, y, self.CELL - 2, self.CELL - 2, color)
            if i == self.latest:
                p.setPen(AMBER)
                p.drawRect(x, y, self.CELL - 2, self.CELL - 2)

    def mouseMoveEvent(self, e):
        cols = max(1, self.width() // self.CELL)
        pos = e.position()
        i = int(pos.y()) // self.CELL * cols + int(pos.x()) // self.CELL
        if 0 <= i < self.total:
            state = "rebuilt from parity" if i in self.recovered else "OK" if i in self.have else "CRC error" if i in self.bad else "missing"
            QToolTip.showText(e.globalPosition().toPoint(), f"chunk ID {i}: {state}", self)


class Countdown(QObject):
    """Optional delay before an action, shown on its button."""
    finished = Signal()
    SECONDS = 5

    def __init__(self, button):
        super().__init__(button)
        self.button, self.text, self.left = button, button.text(), 0
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self._tick)

    @property
    def active(self):
        return self.timer.isActive()

    def start(self, enabled):
        if not enabled:
            return self.finished.emit()
        self.left = self.SECONDS
        self.button.setText(f"Starting in {self.left}…")
        self.button.setEnabled(False)
        self.timer.start()

    def _tick(self):
        self.left -= 1
        if self.left > 0:
            self.button.setText(f"Starting in {self.left}…")
        else:
            self.cancel()
            self.finished.emit()

    def cancel(self):
        self.timer.stop()
        self.button.setText(self.text)
        self.button.setEnabled(True)


class PathRow(QWidget):
    def __init__(self, kind="open", text=""):
        super().__init__()
        self.kind = kind
        self.edit = QLineEdit(text)
        button = QPushButton("Browse…")
        button.clicked.connect(self.browse)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.edit)
        row.addWidget(button)

    def browse(self):
        if self.kind == "dir":
            path = QFileDialog.getExistingDirectory(self, "Folder", self.text())
        elif self.kind == "save":
            path = QFileDialog.getSaveFileName(self, "Save as", self.text())[0]
        else:
            path = QFileDialog.getOpenFileName(self, "Open", self.text())[0]
        if path:
            self.edit.setText(path)

    def text(self):
        return self.edit.text().strip()


def mode_box():
    box = QComboBox()
    for key, name in MODE_NAMES.items():
        box.addItem(name, key)
    return box


def profile_box():
    box = QComboBox()
    for p in PROFILES:
        box.addItem(p.name, p)
    box.addItem("Custom frequency (old recordings)", None)
    box.setCurrentIndex(DEFAULT_PROFILE)
    return box


def chosen_profile(box, custom_hz):
    return box.currentData() or custom_profile(custom_hz)


class TapeBar(QWidget):
    """The whole mapped side: green free, red damaged, blue used, amber line = write start."""

    def __init__(self):
        super().__init__()
        self.tape, self.margin, self.marker = None, 0.0, None
        self.live = None            # (expected length, seconds read, damaged, marker times)
        self.setFixedHeight(44)

    def show_tape(self, tape, margin=0.0, marker=None):
        self.tape, self.margin, self.marker, self.live = tape, margin, marker, None
        self.update()

    def show_live(self, length, read, bad, marks=()):
        """A map still being read: no end counter yet, so the scale is in time."""
        self.live = (max(length, read, 1.0), read, bad, marks)
        self.update()

    def _paint_live(self, p):
        length, read, bad, marks = self.live
        sx = self.width() / length

        def block(a, b, color):
            p.fillRect(int(a * sx), 0, max(1, int((b - a) * sx)), 26, color)

        block(0, length, GRID)
        if read:
            block(0, read, GREEN.darker(160))
        for a, b in bad:
            block(a, b, RED)
        p.fillRect(min(int(read * sx), self.width() - 2), 0, 2, 26, AMBER)
        self._paint_marks(p, [t for t in marks if t <= length], sx)
        self._paint_scale(p, length, lambda t: clock(t))

    def _paint_marks(self, p, times, sx):
        p.setPen(Qt.white)
        for n, t in enumerate(times, 1):
            x = min(int(t * sx), self.width() - 2)
            p.fillRect(x, 0, 1, 26, Qt.white)
            p.drawText(x + 3 if x < self.width() - 12 else x - 10, 12, str(n))

    def _paint_scale(self, p, length, text):
        p.setPen(Qt.white)
        for i in range(6):
            t = length * i / 5
            x = min(int(t * self.width() / length), self.width() - 34)
            p.drawText(max(0, x - (12 if i else 0)), 40, text(t))

    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(self.rect(), BG)
        if self.live:
            return self._paint_live(p)
        if not self.tape:
            return
        d = self.tape.d
        sx = self.width() / d["duration"]

        def block(a, b, color):
            p.fillRect(int(a * sx), 0, max(1, int((b - a) * sx)), 26, color)

        block(0, d["duration"], GREEN.darker(160))
        for u in d["usage"]:
            block(u["start"], u["end"], BLUE)
        for a, b in self.tape.avoid(self.margin):
            block(a, b, RED.darker(170))
        for a, b in d["bad"]:
            block(a, b, RED)
        if self.marker is not None:
            p.fillRect(int(self.marker * sx), 0, 2, 26, AMBER)
        self._paint_marks(p, [m[0] for m in self.tape.markers()], sx)
        self._paint_scale(p, d["duration"], lambda t: f"{self.tape.counter_at(t):.0f}")
