"""Waveform tuning is on by default, follows the speed and can be overridden.  python tests/test_auto_wave.py"""
import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from PySide6.QtWidgets import QApplication

from tapearch.gui.encode_tab import EncodeTab
from tapearch.modulator import auto_edges
from tapearch.tapemap import TapeLibrary

if __name__ == "__main__":
    app = QApplication([])
    tab = EncodeTab(TapeLibrary(os.path.join(tempfile.mkdtemp(), "t.json")))
    assert tab.auto_wave.isChecked() and not tab.spike.isEnabled()
    assert auto_edges(300) == auto_edges(1200) == (0.35, 0.25)
    assert auto_edges(2400) == auto_edges(3600) == (0.0, 1.2)
    tab.profile.setCurrentIndex(3)
    assert tab.edges() == (0.0, 1.2)
    tab.auto_wave.setChecked(False)
    assert tab.spike.isEnabled() and tab.edges() == (tab.spike.value(), tab.decay.value())
    print("failures: 0")
