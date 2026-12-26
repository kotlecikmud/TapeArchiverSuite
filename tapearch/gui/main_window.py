import os

from PySide6.QtCore import QByteArray, QTimer
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDoubleSpinBox, QLineEdit, QSpinBox,
                               QFormLayout, QHBoxLayout, QMainWindow,
                               QMessageBox, QPlainTextEdit, QPushButton, QScrollArea,
                               QTabWidget, QVBoxLayout, QWidget)

from .. import settings, tools
from ..catalog import Catalog
from .archive_tab import ArchiveTab
from .decode_tab import DecodeTab
from .encode_tab import EncodeTab
from .map_tab import MapTab
from ..tapemap import TapeLibrary
from .widgets import PathRow


class ToolsTab(QWidget):
    def __init__(self):
        super().__init__()
        self.image = PathRow()
        self.image_mode, self.image_format = QComboBox(), QComboBox()
        self.image_mode.addItems(tools.IMAGE_MODES)
        self.image_mode.setCurrentText("MONO8")
        self.image_format.addItems(["png", "bmp", "jpg", "webp"])
        self.qr_text, self.text = QPlainTextEdit(), QPlainTextEdit()
        self.qr_out = PathRow("save", os.path.join(os.path.expanduser("~"), "qrcode.png"))

        def button(label, fn):
            b = QPushButton(label)
            b.clicked.connect(lambda: self.guard(fn))
            return b

        def row(*widgets):
            box = QHBoxLayout()
            for w in widgets:
                box.addWidget(w)
            return box

        form = QFormLayout(self)
        form.addRow("Image or .bin", self.image)
        form.addRow("Binary mode / image format", row(self.image_mode, self.image_format))
        form.addRow("", row(
            button("Image → binary", lambda: tools.encode_image(
                self.image.text(), self.image_mode.currentText())),
            button("Binary → image", lambda: tools.decode_image(
                self.image.text(), self.image_format.currentText()))))
        form.addRow("QR data", self.qr_text)
        form.addRow("QR image", self.qr_out)
        form.addRow("", button("Generate QR code", self.make_qr))
        form.addRow("Polish text", self.text)
        form.addRow("", row(
            button("Polish → ASCII", lambda: self.convert(tools.polish_to_ascii)),
            button("ASCII → Polish", lambda: self.convert(tools.polish_restore))))

    def make_qr(self):
        tools.make_qr(self.qr_text.toPlainText(), self.qr_out.text())
        return self.qr_out.text()

    def convert(self, fn):
        self.text.setPlainText(fn(self.text.toPlainText()))

    def guard(self, fn):
        try:
            result = fn()
            if result:
                QMessageBox.information(self, "Done", f"Saved: {result}")
        except Exception as e:
            QMessageBox.critical(self, "Error", str(e))


def scrollable(widget):
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setWidget(widget)
    return area


def _get(w):
    if isinstance(w, QCheckBox):
        return w.isChecked()
    if isinstance(w, (QSpinBox, QDoubleSpinBox)):
        return w.value()
    if isinstance(w, QComboBox):
        return w.currentText()
    return w.text() if isinstance(w, (QLineEdit, PathRow)) else None


def _set(w, value):
    if isinstance(w, QCheckBox):
        w.setChecked(bool(value))
    elif isinstance(w, (QSpinBox, QDoubleSpinBox)):
        w.setValue(type(w.value())(value))
    elif isinstance(w, QComboBox):      # by text: device numbers change between restarts
        index = w.findText(str(value))
        if index >= 0:
            w.setCurrentIndex(index)
    else:
        (w.edit if isinstance(w, PathRow) else w).setText(str(value))


SAVED = {
    "encode": "mode profile custom compression chunk passes parity deadzone max_minutes rate "
              "level spike decay leader tape side counter out countdown device margin unmapped "
              "tape_map",
    "decode": "device auto mode profile custom out capture countdown",
    "tools": "image image_mode image_format qr_out",
    "maps": "label side start counter_type minutes out input output",
}


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Tape Archiver")
        self.resize(1000, 850)
        self.catalog = Catalog()
        self.library = TapeLibrary()
        self.encode, self.decode = EncodeTab(self.library), DecodeTab()
        self.maps = MapTab(self.library)
        self.maps.changed.connect(self.encode.refresh_tapes)
        self.encode.used.connect(self.maps.refresh)
        self.archive = ArchiveTab(self.catalog, self.library)
        self.maps.changed.connect(self.archive.refresh)
        self.encode.used.connect(self.archive.refresh)
        tabs = QTabWidget()
        tabs.addTab(scrollable(self.maps), "Tape maps")
        tabs.addTab(scrollable(self.encode), "Write to tape")
        tabs.addTab(scrollable(self.decode), "Read from tape")
        tabs.addTab(self.archive, "Archive index")
        self.tools = ToolsTab()
        tabs.addTab(scrollable(self.tools), "Tools")
        self.setCentralWidget(tabs)
        self.encode.written.connect(self.add_entries)
        self.decode.verified.connect(self.mark_verified)
        self.tabs = tabs
        self.restore_settings()
        autosave = QTimer(self)             # survives a crash or a killed process
        autosave.timeout.connect(self.save_settings)
        autosave.start(1500)

    def _widgets(self):
        for section, names in SAVED.items():
            for name in names.split():
                yield f"{section}.{name}", getattr(getattr(self, section), name)

    def restore_settings(self):
        self.saved = settings.load()
        for key, widget in self._widgets():
            if key in self.saved:
                try:
                    _set(widget, self.saved[key])
                except (TypeError, ValueError):
                    pass                    # hand-edited value: keep the default
        parts = self.saved.get("parts")
        if isinstance(parts, list):
            self.encode.set_parts([p for p in parts if isinstance(p, str) and os.path.exists(p)])
            self.encode.part.setCurrentText(str(self.saved.get("part", "")))
        try:
            self.restoreGeometry(QByteArray.fromHex(self.saved.get("window", "").encode()))
            self.tabs.setCurrentIndex(int(self.saved.get("tab", 0)))
        except (AttributeError, TypeError, ValueError):
            pass

    def save_settings(self):
        data = {key: _get(widget) for key, widget in self._widgets()}
        data["window"] = bytes(self.saveGeometry().toHex()).decode()
        data["tab"] = self.tabs.currentIndex()
        part = self.encode.part
        data["parts"] = [part.itemData(i) for i in range(part.count())]
        data["part"] = part.currentText()
        if data != self.saved:
            try:
                settings.save(data)
                self.saved = data
            except OSError as e:
                self.statusBar().showMessage(f"Settings not saved: {e}")

    def add_entries(self, entries):
        self.catalog.add(entries)
        self.archive.refresh()

    def mark_verified(self, sha, name):
        self.catalog.verified(sha, name)
        self.archive.refresh()

    def closeEvent(self, event):
        self.save_settings()
        self.maps.stop()
        if self.maps.reader:
            self.maps.reader.cancelled = True
            self.maps.reader.wait(10000)
        if self.maps.signal_worker:
            self.maps.signal_worker.wait()
        self.encode.stop()
        self.decode.stop()
        for worker in (self.decode.worker, self.encode.worker):
            if worker:
                worker.wait(10000)
        super().closeEvent(event)
