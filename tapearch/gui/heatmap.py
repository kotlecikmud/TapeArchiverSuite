"""Quality heatmap of one tape side, L over R, with the figures of an index on hover."""
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QToolTip, QWidget

from .. import acms
from ..tapemap import BLOCK_S, LEAD

SIZE = acms.PER_INDEX * BLOCK_S
LEFT, ROW = 16, 18


class Heatmap(QWidget):
    def __init__(self):
        super().__init__()
        self.tape, self.cells = None, {}
        self.setMouseTracking(True)
        self.setFixedHeight(2 * ROW + 6)

    def show_tape(self, tape):
        self.tape = tape
        passes = tape.d.get("acms", {}).get("passes", []) if tape else []
        self.cells = {p["index"]: p for p in acms.profiles(passes)}
        self.setVisible(bool(self.cells))
        self.update()

    def _x(self, seconds):
        return LEFT + (self.width() - LEFT) * seconds / max(self.tape.d["duration"], 1)

    def paintEvent(self, _):
        if not self.tape:
            return
        p = QPainter(self)
        end = self.tape.d["duration"]
        for row, channel in enumerate(acms.CHANNELS):
            y = row * (ROW + 6)
            p.setPen(self.palette().windowText().color())
            p.drawText(QRectF(0, y, LEFT, ROW), Qt.AlignVCenter, channel)
            p.fillRect(QRectF(LEFT, y, self.width() - LEFT, ROW), QColor("#555555"))
            for i, cell in self.cells.items():
                a = LEAD + i * SIZE
                if a < end:     # red at 50 % and below, amber at 75 %, green at 100 %
                    hue = max(0, min(100, cell[channel]) - 50) / 50 * 120
                    p.fillRect(QRectF(self._x(a), y, self._x(min(end, a + SIZE)) - self._x(a) + 0.6,
                                      ROW), QColor.fromHsv(int(hue), 220, 200))
            for a, b in self.tape.damage(channel):      # avoided by the writer
                p.fillRect(QRectF(self._x(a), y + ROW, max(1.0, self._x(b) - self._x(a)), 4),
                           QColor("#ff3030"))

    def text_at(self, x, y):
        if not self.tape or x < LEFT:
            return ""
        seconds = (x - LEFT) / max(1, self.width() - LEFT) * self.tape.d["duration"]
        i = int((seconds - LEAD) // SIZE) if seconds >= LEAD else -1
        channel = acms.CHANNELS[int(y >= ROW + 3)]
        where = f"{channel}, counter ≈{self.tape.counter_at(seconds):.0f}"
        cell = self.cells.get(i)
        if not cell:
            return f"{where}: not measured"
        d = acms.detail(self.tape.d["acms"]["passes"], channel, i)
        lines = [f"{where}, index {i}",
                 f"Quality {cell[channel]}%   blocks read {d['read']}%",
                 f"Level {d['level']}% of typical, fluctuation ±{d['fluctuation']}%"]
        if d["db"] is None:
            lines.append("(older reading: level capped at 100%, no dB figure)")
        else:
            lines.append(f"Playback level {d['db']} dBFS")
        lines.append(f"{cell['status']}, {cell['passes']} pass(es), "
                     f"confidence {cell['confidence']}%")
        return "\n".join(lines)

    def mouseMoveEvent(self, event):
        at = event.position()
        QToolTip.showText(event.globalPosition().toPoint(), self.text_at(at.x(), at.y()), self)
