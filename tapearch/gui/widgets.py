"""Custom painted widgets and small helpers."""
from PySide6.QtCore import QObject, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPolygonF
from shiboken6 import isValid
from PySide6.QtWidgets import (QDoubleSpinBox, QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit,
                               QPushButton, QScrollArea, QToolTip, QVBoxLayout, QWidget)

from ..container import T_DATA, T_META, T_PARITY
from ..layout import KINDS, lanes, unpack
from ..progress import clock
from ..tapemap import BLOCK_S, LEAD, PAYLOAD, sector_at
from ..profiles import (CLOCK, DEFAULT_PROFILE, MAX_BAUD, MIN_BAUD, MODE_NAMES, PROFILES,
                        custom_profile)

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


def signal_status(dec):
    """What SignalMonitor shows, taken from a decoder after it was fed."""
    st = dec.status()
    st["mode"] = dec.mode
    count = int(dec.rate * 0.012)
    st["labels"] = dec.labels
    st["traces"] = [(name, f.scope[-count:].copy()) for name, f in zip(dec.labels, dec.fronts)]
    return st


class SignalMonitor(QWidget):
    """Scope, input levels, lock state and speed history of the signal being read."""

    def __init__(self):
        super().__init__()
        self.scope, self.trend = Scope(), Trend()
        self.levels = QLabel()
        self.clock = QLabel()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.scope, 1)
        for w in (self.levels, self.clock, self.trend):
            lay.addWidget(w)
        self.clear()

    def clear(self):
        self.scope.show_traces([])
        self.trend.clear()
        self.levels.setText("Input: —")
        self.clock.setText("Clock / speed: no signal")

    def show_status(self, st):
        self.scope.show_traces(st["traces"])
        parts = []
        for name, c in zip(st["labels"], st["channels"]):
            text = f"{name}: peak {c['env']:.3f}, auto gain {c['gain_db']:+.0f} dB" \
                if c["signal"] else f"{name}: silence"
            if c["clipped"]:
                text += "  ⚠ CLIPPING, lower the source volume"
            parts.append(text)
        self.levels.setText("Input   " + "   |   ".join(parts))
        sp = st["speed"]
        kind = "Clock" if st["mode"] == CLOCK else "Speed (from data)"
        if sp:
            text = f"{kind}: LOCKED, offset {sp['offset']:+.2f} %, variability {sp['flutter']:.2f} %"
            if st.get("skew_us") is not None:
                text += f", L↔R skew {st['skew_us']:+.0f} µs"
            self.trend.add(sp["offset"])
        else:
            text = f"{kind}: no lock"
        self.clock.setText(text + f", framing errors {st['framing_errors']}")


def paint_parity(p, x, y, size, have, bad):
    """Parity cell: purple when held, red when damaged, else grey with a purple frame."""
    p.fillRect(x, y, size, size, PARITY if have else RED if bad else GRID)
    if not have:
        p.setPen(PARITY)
        p.drawRect(x, y, size - 1, size - 1)


class ChunkMap(QWidget):
    """One cell per chunk: grey missing, green received, red bad; outline = latest."""
    CELL = 12

    def __init__(self):
        super().__init__()
        self.total, self.have, self.bad, self.latest = 0, set(), set(), -1
        self.recovered = set()
        self.parity, self.phave = 0, set()
        self.setMinimumHeight(64)
        self.setMouseTracking(True)

    def set_state(self, total, have, bad, latest, recovered=frozenset(), parity=0,
                  phave=frozenset()):
        self.parity, self.phave = parity, phave
        self.recovered = recovered
        self.total, self.have, self.bad, self.latest = total, have, bad, latest
        self.fit()
        self.update()

    def fit(self):
        """Tall enough for every cell at the present width."""
        cols = max(1, self.width() // self.CELL)
        self.setMinimumHeight(max(64, -(-(self.total + self.parity) // cols) * self.CELL))

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.fit()

    def paintEvent(self, _):
        p = QPainter(self)
        cols = max(1, self.width() // self.CELL)
        for i in range(self.total + self.parity):
            x, y = i % cols * self.CELL, i // cols * self.CELL
            color = BLUE if i in self.recovered else GREEN if i in self.have else RED if i in self.bad else GRID
            if i < self.total:
                p.fillRect(x, y, self.CELL - 2, self.CELL - 2, color)
            else:
                paint_parity(p, x, y, self.CELL - 2, i - self.total in self.phave, False)
            if i == self.latest:
                p.setPen(AMBER)
                p.drawRect(x, y, self.CELL - 2, self.CELL - 2)

    def mouseMoveEvent(self, e):
        cols = max(1, self.width() // self.CELL)
        pos = e.position()
        i = int(pos.y()) // self.CELL * cols + int(pos.x()) // self.CELL
        if self.total <= i < self.total + self.parity:
            j = i - self.total
            state = "written" if j in self.phave else "not written yet"
            QToolTip.showText(e.globalPosition().toPoint(), f"parity {j}: {state}", self)
        elif 0 <= i < self.total:
            state = "rebuilt from parity" if i in self.recovered else "OK" if i in self.have else "CRC error" if i in self.bad else "missing"
            QToolTip.showText(e.globalPosition().toPoint(), f"chunk ID {i}: {state}", self)


class ChunkMapPanel(QWidget):
    """The whole chunk map, in place or moved out into a window of its own.

    It is one widget that changes parent, so it keeps updating wherever it is.
    """

    def __init__(self):
        super().__init__()
        self.map = ChunkMap()
        self.button = QPushButton("Detach chunk map")
        self.button.clicked.connect(self.toggle)
        row = QHBoxLayout()
        row.addWidget(QLabel("Chunk map"), 1)
        row.addWidget(self.button)
        self.lay = QVBoxLayout(self)
        self.lay.setContentsMargins(0, 0, 0, 0)
        self.lay.addLayout(row)
        self.lay.addWidget(self.map)

        self.dialog = QDialog(self)         # not modal: the main window stays usable
        self.dialog.setWindowTitle("Chunk map")
        self.dialog.setWindowFlag(Qt.WindowMaximizeButtonHint, True)
        self.dialog.resize(700, 450)
        self.scroll = QScrollArea()         # only for maps larger than the window
        self.scroll.setWidgetResizable(True)
        QVBoxLayout(self.dialog).addWidget(self.scroll)
        self.dialog.finished.connect(lambda _: self.attach())     # close button or Esc

    @property
    def detached(self):
        return self.scroll.widget() is self.map

    def toggle(self):
        if self.detached:
            self.dialog.close()
        else:
            self.detach()

    def detach(self):
        self.lay.removeWidget(self.map)
        self.scroll.setWidget(self.map)
        self.button.setText("Attach chunk map")
        self.dialog.show()

    def attach(self):
        if self.detached:
            self.lay.addWidget(self.scroll.takeWidget())
            self.map.show()
            self.button.setText("Detach chunk map")


class FileMap(QWidget):
    """Every file and folder on lines of its own, with one cell per data chunk below a file.

    Filled from the contents list on tape; without one it grows as packets and headers arrive.
    """
    CELL, LINE, INDENT = ChunkMap.CELL, 18, 14

    def __init__(self):
        super().__init__()
        self.setMouseTracking(True)
        self.clear()

    def clear(self):
        self.files = {}         # file id -> dict(name, total, order, have, bad, recovered ...)
        self.rows, self.dirty = [], True
        self.latest = None      # (file id, chunk)
        self.refresh()

    def entry(self, fid):
        if fid not in self.files:
            self.files[fid] = dict(name=None, total=0, order=(1, len(self.files)), folder=False,
                                   inside=[], have=set(), bad=set(), recovered=set(), state="",
                                   parity=0, phave=set(), pbad=set())
        return self.files[fid]

    def describe(self, fid, name=None, total=None, order=None, folder=False, parity=0):
        """What is known about a file before (or without) receiving it."""
        e = self.entry(fid)
        e["name"] = name or e["name"]
        e["total"] = e["total"] if total is None else total
        e["order"] = self.order_key(*order) if order else e["order"]
        e["folder"] = folder or e["folder"]
        e["parity"] = max(e["parity"], parity)
        self.dirty = True

    @staticmethod
    def order_key(job, number):
        """Sort key of a listed file. job: a number from the contents list or the tape map,
        or the same number as hex text from a file header."""
        return 0, f"{job:08x}" if isinstance(job, int) else str(job), int(number)

    def inside(self, fid, name):
        """A name inside a one-file archive."""
        e = self.entry(fid)
        if name not in e["inside"]:
            e["inside"].append(name)
            self.dirty = True

    def receive(self, fid, total, have, bad, recovered, latest=None, state="",
                phave=frozenset(), pbad=frozenset(), platest=None):
        e = self.entry(fid)
        parity = max([e["parity"], *(i + 1 for i in phave | pbad)])
        self.dirty |= total != e["total"] or parity != e["parity"]
        e.update(total=total, have=have, bad=bad, recovered=recovered, state=state,
                 parity=parity, phave=phave, pbad=pbad)
        if latest is not None:
            self.latest = fid, latest
        elif platest is not None:       # parity cells follow the data cells
            self.latest = fid, total + platest

    def counts(self, fid=None):
        """(chunks held, chunks expected), data and parity; one file or all known ones."""
        entries = [e for k, e in self.files.items()
                   if (fid is None or k == fid) and not e["folder"]]
        return (sum(len(e["have"]) + len(e["phave"]) for e in entries),
                sum(e["total"] + e["parity"] for e in entries))

    def refresh(self):
        if self.dirty:
            self._layout()
        self.update()

    def resizeEvent(self, _):
        self._layout()

    def _layout(self):
        """rows: (top, indent, file id or None for a plain line, text, is cells)."""
        rows, y, open_dirs = [], 0, []
        cols = lambda indent: max(1, (self.width() - indent) // self.CELL)

        def line(depth, fid, text):
            nonlocal y
            rows.append((y, depth * self.INDENT, fid, text, False))
            y += self.LINE

        def walk(path):
            """Lines for the folders of path that are not already open."""
            nonlocal open_dirs
            same = 0
            while same < min(len(path), len(open_dirs)) and path[same] == open_dirs[same]:
                same += 1
            for depth in range(same, len(path)):
                line(depth, None, path[depth] + "/")
            open_dirs = path

        for fid, e in sorted(self.files.items(), key=lambda item: item[1]["order"]):
            parts = e["name"].split("/") if e["name"] else [f"unknown file {fid:08X}"]
            if e["folder"]:
                walk(parts)
                continue
            walk(parts[:-1])
            depth = len(parts) - 1
            line(depth, fid, parts[-1])
            indent = (depth + 1) * self.INDENT
            cells = e["total"] + e["parity"]
            if cells:
                rows.append((y, indent, fid, "", True))
                y += -(-cells // cols(indent)) * self.CELL + 2
            for name in e["inside"]:
                line(depth + 1, None, name)
        self.rows, self.dirty = rows, False
        self.setMinimumHeight(max(64, y))

    def paintEvent(self, event):
        p = QPainter(self)
        first, last = event.rect().top(), event.rect().bottom()
        text_color = self.palette().windowText().color()
        for top, indent, fid, text, cells in self.rows:
            if top > last:
                break
            e = self.files.get(fid)
            if not cells:
                if top + self.LINE < first:
                    continue
                if e:
                    text += f"   {len(e['have'])}/{e['total']}" if e["total"] else "   (empty)"
                    text += f"  parity {len(e['phave'])}/{e['parity']}" if e["parity"] else ""
                    text += f"  {e['state']}" if e["state"] else ""
                p.setPen(text_color)
                p.drawText(indent, top + self.LINE - 5, text)
                continue
            cols = max(1, (self.width() - indent) // self.CELL)
            start = max(0, (first - top) // self.CELL) * cols
            stop = min(e["total"] + e["parity"], ((last - top) // self.CELL + 1) * cols)
            for i in range(start, stop):
                x, y = indent + i % cols * self.CELL, top + i // cols * self.CELL
                j = i - e["total"]
                if j >= 0:
                    paint_parity(p, x, y, self.CELL - 2, j in e["phave"], j in e["pbad"])
                else:
                    color = (BLUE if i in e["recovered"] else GREEN if i in e["have"] else
                             RED if i in e["bad"] else GRID)
                    p.fillRect(x, y, self.CELL - 2, self.CELL - 2, color)
                if self.latest == (fid, i):
                    p.setPen(AMBER)
                    p.drawRect(x, y, self.CELL - 2, self.CELL - 2)

    def mouseMoveEvent(self, event):
        pos = event.position()
        for top, indent, fid, _, cells in self.rows:
            if not cells:
                continue
            e, cols = self.files[fid], max(1, (self.width() - indent) // self.CELL)
            column = int(pos.x() - indent) // self.CELL
            i = int(pos.y() - top) // self.CELL * cols + column
            if pos.y() >= top and 0 <= column < cols and 0 <= i < e["total"] + e["parity"]:
                j = i - e["total"]
                if j >= 0:
                    state = "OK" if j in e["phave"] else "CRC error" if j in e["pbad"] else "missing"
                    return QToolTip.showText(
                        event.globalPosition().toPoint(),
                        f"{e['name'] or 'unknown file'}, parity {j}: {state}", self)
                state = ("rebuilt from parity" if i in e["recovered"] else "OK" if i in e["have"]
                         else "CRC error" if i in e["bad"] else "missing")
                return QToolTip.showText(event.globalPosition().toPoint(),
                                         f"{e['name'] or 'unknown file'}, chunk {i}: {state}", self)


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


def mode_box(writing=False):
    """writing: leave out the modes that can only be read, from older recordings."""
    box = QComboBox()
    for key, name in MODE_NAMES.items():
        if not (writing and key == CLOCK):
            box.addItem(name, key)
    return box


def profile_box():
    box = QComboBox()
    for p in PROFILES:
        box.addItem(p.name, p)
    box.addItem("Custom baud rate", None)
    box.setCurrentIndex(DEFAULT_PROFILE)
    return box


def baud_box():
    box = QDoubleSpinBox()
    box.setRange(MIN_BAUD, MAX_BAUD)
    box.setDecimals(0)
    box.setSingleStep(50)
    box.setSuffix(" baud")
    box.setValue(1200)
    return box


def chosen_profile(box, baud):
    return box.currentData() or custom_profile(baud)


def tones_text(profile):
    return f"Tones: {profile.space_freq:g} Hz (bit 0), {profile.mark_freq:g} Hz (bit 1)"


SYNC, HEADER, DATA, PARITY, BADREAD, OLD, HEAD = (QColor(c) for c in (
    "#77808a", "#ffffff", "#4ba8ff", "#c07cff", "#ff8c1a", "#8d7355", "#ffe03d"))
KIND_COLORS = {T_META: HEADER, T_DATA: DATA, T_PARITY: PARITY}
_TEST_PART = (PAYLOAD + 20) / (PAYLOAD + 22)        # share of a test block that is not gap


class TapeBar(QWidget):
    """A tape side (or a stretch of audio), left channel above right.

    Hovering tells what is under the mouse, double click opens a big copy (MapDialog).
    There, or with the wheel here, it zooms and drags. With follow on, a zoomed view keeps
    the head in the middle.
    """
    CLOSEST = 1.0                               # seconds across the bar at full zoom
    panned = Signal()                           # the user moved the view away

    hovered = Signal(str)

    def __init__(self, lane_height=12, detailed=False, wheel=True):
        super().__init__()
        self.detailed, self.wheel = detailed, wheel     # detailed: the copy in the dialog
        self.lane_height = lane_height
        self.LANES = {"L": (0, lane_height), "R": (lane_height + 2, lane_height)}   # top, height
        self.bottom = 2 * lane_height + 2
        self.dialog = None
        self.tape, self.margin, self.live = None, 0.0, None
        self.head, self.future = None, None     # future: planned blocks after this are dim
        self.spans, self.blocks = [], []        # carrier tone; (start, end, lanes, color, state)
        self.source, self.view, self.follow = None, None, True
        self.drag = None
        self.preview = None                     # (start, end) of audio not yet on tape
        self.setFixedHeight(self.bottom + 20)
        self.setMouseTracking(True)

    # --- what to show
    def _use(self, source):
        if source != self.source:
            self.source, self.view = source, None

    def show_tape(self, tape, margin=0.0, marker=None):
        self._use(tape and ("tape", tape.key))
        self.tape, self.margin, self.live = tape, margin, None
        self.spans, self.blocks, self.future, self.preview = [], [], None, None
        self.set_head(marker)

    def show_live(self, length, read, bad, marks=()):
        """A map still being read or recorded: no end counter yet, so the scale is in time."""
        self._use("live")
        self.tape, self.live, self.preview = None, (max(length, read, 1.0), read, bad, marks), None
        self.spans, self.blocks, self.future = [], [], None
        self.set_head(read if read else None)

    def show_audio(self, length, spans, blocks, head=None):
        """Something not placed on a mapped tape, drawn against its own time."""
        self._use("audio")
        self.tape, self.live, self.preview = None, (max(length, 1.0), 0.0, {}, ()), None
        self.spans, self.blocks, self.future = spans, blocks, None
        self.set_head(head)

    def set_overlay(self, spans, blocks):
        """Recording being written or read, on top of the tape."""
        self.spans, self.blocks = spans, blocks
        self.update()

    def set_head(self, seconds):
        self.head = seconds
        if self.follow:
            self.centre()
        self.update()

    def set_follow(self, on):
        self.follow = bool(on)
        if on:
            self.centre()
            self.update()

    # --- view
    def length(self):
        if self.live:
            return self.live[0]
        return self.tape.d["duration"] if self.tape else 1.0

    def shown(self):
        """(first second, seconds across)."""
        length = self.length()
        if not self.view:
            return 0.0, length
        span = min(self.view[1], length)
        return min(max(self.view[0], 0.0), length - span), span

    def centre(self):
        if self.view and self.head is not None:
            span = self.shown()[1]
            self.view = (self.head - span / 2, span)

    def zoom(self, factor, x):
        """factor < 1 comes closer; the second under pixel x stays put (the head when following)."""
        start, span = self.shown()
        length = self.length()
        new = max(min(self.CLOSEST, length), span * factor)
        if new >= length:
            self.view = None
        else:
            part = min(max(x / max(self.width(), 1), 0.0), 1.0)
            self.view = (start + part * (span - new), new)
            if self.follow:
                self.centre()
        self.update()

    def reset_zoom(self):
        self.view = None
        self.update()

    def wheelEvent(self, e):
        if not self.wheel:
            return e.ignore()   # inside a list: the list scrolls
        steps = e.angleDelta().y() / 120
        if steps:
            self.zoom(0.75 ** steps, e.position().x())
        e.accept()          # the page must not scroll as well

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and self.view:
            self.drag = (e.position().x(), self.shown()[0])

    def mouseMoveEvent(self, e):
        if not self.drag or not self.view:
            pos = e.position()
            text = self.describe(pos.x(), pos.y())
            self.hovered.emit(text)
            if text:
                QToolTip.showText(e.globalPosition().toPoint(), text, self)
            return
        x, start = self.drag
        moved = e.position().x() - x
        if abs(moved) < 3:
            return
        if self.follow:
            self.follow = False
            self.panned.emit()
        span = self.shown()[1]
        self.view = (start - moved / max(self.width(), 1) * span, span)
        self.view = (self.shown()[0], span)
        self.update()

    def mouseReleaseEvent(self, _):
        self.drag = None

    def leaveEvent(self, _):
        QToolTip.hideText()

    def mouseDoubleClickEvent(self, _):
        if self.detailed:
            self.reset_zoom()
        elif self.tape or self.live:
            QToolTip.hideText()
            self.open_dialog()

    def open_dialog(self):
        if not (self.dialog and isValid(self.dialog)):
            self.dialog = MapDialog(self)
        self.dialog.show()      # not modal: recording and reading carry on
        self.dialog.raise_()

    # --- what is under the mouse
    def describe(self, x, y=0):
        """Text for the point (x, y) of the bar; y picks the channel."""
        if not (self.tape or self.live):
            return ""
        start, span = self.shown()
        pixel = span / max(self.width(), 1)
        t = min(max(start + x * pixel, 0.0), self.length())
        lane = next((n for n, (top, h) in self.LANES.items() if top <= y < top + h), None)

        def inside(a, b):       # what is drawn thinner than a pixel or two can still be hit
            return a - pixel <= t <= b + pixel

        lines = [f"time {clock(int(t))}"]
        if self.tape:
            lines = [f"counter {self.tape.counter_at(t):.1f}  ·  {lines[0]}"]
        if lane:
            lines[0] += f"  ·  channel {lane}"
        channels = [lane] if lane else ["L", "R"]
        if self.tape:
            lines += self._describe_tape(t, channels, inside)
        elif self.source == "live":
            _, read, bad, _ = self.live
            if any(inside(a, b) for c in channels for a, b in bad.get(c, [])):
                crc = getattr(bad, "crc", {})
                lines.append("bad CRC or weak" if any(
                    inside(a, b) for c in channels for a, b in crc.get(c, [])) else "missing")
            else:
                lines.append("read OK" if t <= read and read else "not read yet")
            if sector_at(t) is not None:
                lines.append(f"index {sector_at(t)}")
        kinds = {HEADER.name(): "header", DATA.name(): "data", PARITY.name(): "parity"}
        hits = [(color, state) for a, b, where, color, state in self.blocks
                if inside(a, b) and set(where) & set(channels)]
        if hits:
            color, state = next((h for h in hits if h[1] == "bad"), hits[0])
            status = {"bad": "read error", "plan": "not read yet"}.get(state)
            if status is None and self.future is not None and t > self.future:
                status = "not written yet"
            lines.append(f"{kinds.get(color.name(), 'block')} block"
                         + (f": {status}" if status else ""))
        return "\n".join(lines)

    def _describe_tape(self, t, channels, inside):
        tape, lines = self.tape, []
        for c in channels:
            if any(inside(a, b) for a, b in tape.d.get("crc", {}).get(c, [])):
                lines.append(f"bad CRC or weak ({c})"
                             + (", allowed" if tape.d.get("use_crc") else ""))
            elif any(inside(a, b) for a, b in tape.d["bad"][c]):
                lines.append(f"missing ({c})")
            elif any(a <= t <= b for a, b in tape.avoid(self.margin, c)):
                lines.append(f"safety margin next to damage ({c})")
        used, gone = False, []
        for usage in tape.d["usage"]:
            for f in usage.get("files", []):
                first, last = tape.file_span(f)
                if f.get("removed") and first <= t <= last:
                    gone.append(f["name"])
            if not any(a <= t <= b for a, b in tape.stretches(usage)):
                continue
            used = True
            names = []
            for f in usage.get("files", []):
                first, last = tape.file_span(f)
                if first <= t <= last and not (f.get("folder") or f.get("removed")):
                    names.append(f"file: {f['name']}  ({tape.counter_at(first):.0f}–"
                                 f"{tape.counter_at(last):.0f})")
            lines += names or [f"recording: {usage.get('name', '?')}"]
            if usage.get("blocks"):
                found = {KINDS[kind] for a, b, ch, kind, *_ in tape.live_blocks(usage)
                         if inside(a, b) and set(lanes(ch, usage.get("mode"))) & set(channels)}
                lines.append(f"{', '.join(sorted(found))} block" if found
                             else "carrier tone (leader, gap or trailer)")
        if not used and not lines:
            lines.append("free")
        if gone:
            lines.append(f"removed, still on tape: {', '.join(gone)}")
        return lines

    # --- painting
    def _x(self, seconds):
        start, span = self.shown()
        return (seconds - start) / span * self.width()

    def _block(self, p, a, b, color, lane=None, thinnest=0.0):
        start, span = self.shown()
        if b < start or a > start + span:
            return
        top, height = (0, self.bottom) if lane is None else self.LANES[lane]
        left, right = max(self._x(a), -1.0), min(self._x(b), self.width() + 1.0)
        p.fillRect(QRectF(left, top, max(thinnest, right - left), height), color)

    def _paint_live(self, p):
        length, read, bad, marks = self.live
        for lane in self.LANES:
            self._block(p, 0, length, GRID, lane)
            if read:
                self._block(p, 0, read, GREEN.darker(160), lane)
                self._block(p, 0, min(read, LEAD), SYNC, lane)
                self._paint_test_blocks(p, lane, read)
            for a, b in bad.get(lane, []):
                self._block(p, a, b, RED, lane, 1.0)
            for a, b in getattr(bad, "crc", {}).get(lane, []):
                self._block(p, a, b, BADREAD, lane, 1.0)
        return marks

    def _paint_test_blocks(self, p, lane, read):
        """The numbered blocks of the test signal, once zoomed in far enough to tell apart."""
        start, span = self.shown()
        if BLOCK_S / span * self.width() < 4:
            return
        first = max(0, int((start - LEAD) / BLOCK_S))
        for i in range(first, int((min(read, start + span) - LEAD) / BLOCK_S)):
            a = LEAD + i * BLOCK_S
            self._block(p, a, a + BLOCK_S, SYNC, lane)
            self._block(p, a, a + BLOCK_S * _TEST_PART, GREEN.darker(120), lane)

    def _paint_tape(self, p):
        d = self.tape.d
        for lane in self.LANES:
            self._block(p, 0, d["duration"], GREEN.darker(160), lane)
        stored = []
        for u in d["usage"]:
            if u.get("blocks"):
                for a, b in self.tape.stretches(u):
                    for lane in self.LANES:
                        self._block(p, a, b, SYNC, lane)
                stored += [(a, b, lanes(ch, u.get("mode")), KIND_COLORS[kind], "done")
                           for a, b, ch, kind, *_ in self.tape.live_blocks(u)]
            else:       # recorded before layouts were kept
                for a, b in self.tape.stretches(u):
                    for lane in self.LANES:
                        self._block(p, a, b, OLD, lane)
        for a, b in self.spans:
            for lane in self.LANES:
                self._block(p, a, b, SYNC, lane)
        for lane in self.LANES:
            for a, b in self.tape.avoid(self.margin, lane):
                self._block(p, a, b, RED.darker(170), lane)
            for a, b in d["bad"][lane]:
                self._block(p, a, b, RED, lane, 1.0)
            for a, b in d.get("crc", {}).get(lane, []):
                self._block(p, a, b, BADREAD, lane, 1.0)
        self._paint_blocks(p, stored)
        return [m[0] for m in self.tape.markers()]

    def _paint_blocks(self, p, blocks):
        start, span = self.shown()
        # headers and errors are short, so they go last and are never thinner than 2 px
        for top in (False, True):
            for a, b, where, color, state in blocks:
                if b < start or a > start + span or (color == HEADER or state == "bad") != top:
                    continue
                if state == "bad":
                    color = BADREAD
                elif state == "plan" or (self.future is not None and a > self.future):
                    color = color.darker(230)
                for lane in where:
                    self._block(p, a, b, color, lane, 2.0 if top else 0.0)

    def _text(self, seconds):
        fine = self.shown()[1] < 100
        if self.tape:
            return f"{self.tape.counter_at(seconds):.{1 if fine else 0}f}"
        text = clock(int(seconds))
        return f"{text}.{int(seconds % 1 * 10)}" if fine else text

    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(self.rect(), BG)
        if not (self.tape or self.live):
            return
        font = p.font()
        font.setPixelSize(10)
        p.setFont(font)
        if self.live and self.source == "live":
            marks = self._paint_live(p)
        elif self.tape:
            marks = self._paint_tape(p)
        else:
            marks = []
            for lane in self.LANES:
                self._block(p, 0, self.length(), GRID, lane)
                for a, b in self.spans:
                    self._block(p, a, b, SYNC, lane)
        self._paint_blocks(p, self.blocks)
        width = self.width()
        if self.preview:
            left, right = (min(max(self._x(t), 0), width - 1) for t in self.preview)
            p.setPen(HEAD)
            p.drawRect(QRectF(left, 0, max(right - left, 3), self.bottom - 1))
        p.setPen(Qt.white)
        for name, (top, height) in self.LANES.items():
            p.drawText(width - 10, top + height - 2, name)
        for n, t in enumerate(marks, 1):
            x = self._x(t)
            if 0 <= x <= width:
                p.fillRect(QRectF(x, 0, 1, self.bottom), Qt.white)
                p.drawText(int(x) + 3 if x < width - 22 else int(x) - 10, 12, str(n))
        start, span = self.shown()
        if self.detailed and self.tape:
            self._paint_names(p)
            p.setPen(Qt.white)
        ticks = max(5, width // 110) if self.detailed else 5
        for i in range(ticks + 1):
            x = min(int(width * i / ticks), width - 34)
            p.drawText(max(0, x - (12 if i else 0)), self.bottom + 14,
                       self._text(start + span * i / ticks))
        if self.head is not None and start <= self.head <= start + span:
            x = min(self._x(self.head), width - 2)
            p.fillRect(QRectF(x, 0, 2, self.bottom + 4), HEAD)
            text = f"▲ {self._text(self.head)}"
            w = p.fontMetrics().horizontalAdvance(text) + 8
            box = QRectF(min(max(x - w / 2, 0), width - w), self.bottom + 3, w, 16)
            p.fillRect(box, HEAD)
            p.setPen(Qt.black)
            p.drawText(box, Qt.AlignCenter, text)


    def _paint_names(self, p):
        """File boundaries and, where there is room, names."""
        for usage in self.tape.d["usage"]:
            for f in usage.get("files", []):
                if f.get("folder") or f.get("removed"):
                    continue
                a, b = self.tape.file_span(f)
                left, right = max(self._x(a), 0), min(self._x(b), self.width())
                if right < left:
                    continue
                p.fillRect(QRectF(self._x(a), 0, 1, self.bottom), HEAD)
                if right - left > 30:
                    name = p.fontMetrics().elidedText(f["name"], Qt.ElideMiddle,
                                                      int(right - left) - 8)
                    box = QRectF(left + 2, self.lane_height / 2 - 8,
                                 p.fontMetrics().horizontalAdvance(name) + 6, 16)
                    p.fillRect(box, BG)
                    p.setPen(Qt.white)
                    p.drawText(box, Qt.AlignCenter, name)


class MapDialog(QDialog):
    """A big copy of a TapeBar that keeps up with it."""

    def __init__(self, source):
        super().__init__(source.window())
        self.source_bar = source
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.resize(1100, 420)
        self.bar = TapeBar(lane_height=90, detailed=True)
        self.bar.follow = False
        self.info = QLabel("Point at the tape to see what is there.")
        self.info.setAlignment(Qt.AlignTop)
        self.info.setMinimumHeight(self.info.fontMetrics().lineSpacing() * 6)
        self.bar.hovered.connect(self.info.setText)
        follow = QCheckBox("Follow head when zoomed")
        follow.toggled.connect(self.bar.set_follow)
        self.bar.panned.connect(lambda: follow.setChecked(False))
        row = QHBoxLayout()
        row.addWidget(QLabel("Scroll to zoom, drag to move, double click to see everything."), 1)
        row.addWidget(follow)
        for text, action in (("Zoom in", lambda: self.bar.zoom(0.5, self.bar.width() / 2)),
                             ("Zoom out", lambda: self.bar.zoom(2, self.bar.width() / 2)),
                             ("Show all", self.bar.reset_zoom)):
            button = QPushButton(text)
            button.setAutoDefault(False)
            button.clicked.connect(action)
            row.addWidget(button)
        lay = QVBoxLayout(self)
        lay.addLayout(row)
        lay.addWidget(self.bar)
        lay.addWidget(self.info)
        lay.addWidget(legend())
        lay.addStretch()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.sync)
        self.timer.start(200)
        self.sync()

    def sync(self):
        src = self.source_bar
        if not isValid(src):        # its list was rebuilt: keep showing the last state
            return self.timer.stop()
        bar = self.bar
        for name in ("tape", "margin", "live", "spans", "blocks", "future", "preview", "source", "head"):
            setattr(bar, name, getattr(src, name))
        self.setWindowTitle(f"Tape map: {bar.tape.key}" if bar.tape else "Tape map")
        if bar.follow:
            bar.centre()
        bar.update()


def legend():
    items = [(SYNC, "carrier: leader / gaps / trailer"), (HEADER, "header"), (DATA, "data"),
             (PARITY, "parity"), (BADREAD, "read error / bad CRC area"), (RED, "missing"),
             (GREEN.darker(160), "free"), (OLD, "recorded, layout unknown")]
    label = QLabel(" &nbsp; ".join(f'<span style="color:{c.name()}; background:{c.name()}">██</span>'
                                  f" {text}" for c, text in items)
                   + " &nbsp; (dim = not written / read yet)")
    label.setWordWrap(True)
    return label


class MapView(QWidget):
    """A TapeBar with its follow switch and colour key."""

    def __init__(self):
        super().__init__()
        self.bar = TapeBar()
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.follow = QCheckBox("Follow head when zoomed")
        self.follow.setChecked(True)
        self.follow.toggled.connect(self.bar.set_follow)
        self.bar.panned.connect(lambda: self.follow.setChecked(False))
        whole = QPushButton("Show all")
        whole.clicked.connect(self.bar.reset_zoom)
        row = QHBoxLayout()
        row.addWidget(self.note, 1)
        row.addWidget(self.follow)
        row.addWidget(whole)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addLayout(row)
        lay.addWidget(self.bar)
        lay.addWidget(legend())
