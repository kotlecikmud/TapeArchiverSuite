"""Detecting a format while reading leaves Stop usable and Listen locked.  python tests/test_reading_controls.py"""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tempfile

from PySide6.QtWidgets import QApplication

from tapearch.gui.decode_tab import DecodeTab
from tapearch.profiles import PROFILES, STEREO
from tapearch.tapemap import TapeLibrary

if __name__ == "__main__":
    app = QApplication([])
    tab = DecodeTab(TapeLibrary(os.path.join(tempfile.mkdtemp(), "t.json")))
    for before in range(tab.profile.count()):
        tab.profile.setCurrentIndex(before)
        tab.set_running(True)
        tab.on_format(STEREO, PROFILES[2])
        assert tab.stop_button.isEnabled() and not tab.live.isEnabled(), before
        assert not tab.open.isEnabled() and not tab.baud.isEnabled(), before
        tab.set_running(False)
    print("failures: 0")
