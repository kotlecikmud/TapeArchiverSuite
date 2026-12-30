import os

from PySide6.QtCore import QByteArray, QTimer
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QLineEdit, QSpinBox,
                               QMainWindow, QScrollArea, QTabWidget)

from ..version import VERSION
from .. import settings
from ..catalog import Catalog
from ..index import forget
from .archive_tab import ArchiveTab
from .decode_tab import DecodeTab
from ..player import restart_audio
from .encode_tab import EncodeTab
from .map_tab import MapTab
from ..tapemap import TapeLibrary
from .widgets import PathRow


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
        if str(value).startswith("Custom frequenc"):     # its name in older settings
            value = "Custom baud rate"
        index = w.findText(str(value))
        if index >= 0:
            w.setCurrentIndex(index)
    else:
        (w.edit if isinstance(w, PathRow) else w).setText(str(value))


SAVED = {
    "encode": "mode profile baud compression solid chunk passes parity parity_place shuffle listing max_minutes rate "
              "level auto_wave spike decay leader tape side counter out countdown device margin unmapped "
              "tape_map guard auto_plan follow",
    "decode": "device auto mode profile baud out capture follow analyzer",
    "maps": "label side start counter_type minutes out input output follow",
}


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"Tape Archiver {VERSION}")
        self.resize(1000, 850)
        self.catalog = Catalog()
        self.library = TapeLibrary()
        self.encode, self.decode = EncodeTab(self.library), DecodeTab(self.library)
        self.maps = MapTab(self.library)
        self.maps.changed.connect(self.encode.refresh_tapes)
        self.encode.used.connect(self.maps.refresh)
        self.encode.prepare_audio = self.maps.prepare_audio = self.reset_audio
        self.decode.writing = self.writing
        self.archive = ArchiveTab(self.catalog, self.library)
        self.maps.changed.connect(self.archive.refresh)
        self.encode.used.connect(self.archive.refresh)
        self.maps.overwritten.connect(
            lambda lost: forget(self.library, self.catalog, lost))
        self.encode.overwritten.connect(
            lambda lost: forget(self.library, self.catalog, lost))
        self.archive.changed.connect(self.maps.refresh)
        self.archive.changed.connect(self.encode.show_space)
        tabs = QTabWidget()
        tabs.addTab(scrollable(self.maps), "Tape maps")
        tabs.addTab(scrollable(self.encode), "Write to tape")
        tabs.addTab(scrollable(self.decode), "Read from tape")
        tabs.addTab(self.archive, "Archive index")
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

    def writing(self):
        return bool(self.encode.player.stream or self.maps.player.stream)

    def reset_audio(self):
        """Before playing: stop listening, and reload audio if nothing else is using it
        (it can stay silent after a tape was read back)."""
        self.decode.pause()
        reader = self.maps.reader
        if not (self.writing() or reader and reader.isRunning()):
            restart_audio()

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
        QApplication.processEvents()        # packets still queued from the reader
        self.decode.save_progress()
        super().closeEvent(event)
