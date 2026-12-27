"""A side mapped with noise cancelling locks the writing mode.  python tests/test_nc_lock.py"""
import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from PySide6.QtWidgets import QApplication
from tapearch.gui.encode_tab import EncodeTab
from tapearch.profiles import CANCEL, STEREO
from tapearch.tapemap import TapeLibrary

if __name__ == "__main__":
    app = QApplication([])
    lib = TapeLibrary(os.path.join(tempfile.mkdtemp(), "t.json"))
    lib.add_map("N", "A", 0, 100, 0, 100, [], cancel=True)
    lib.add_map("P", "A", 0, 100, 0, 100, [])
    tab = EncodeTab(lib)        # the noise cancelling side is selected first
    ok = tab.mode.currentData() == CANCEL and not tab.mode.isEnabled()
    tab.tape_map.setCurrentText("P / A")
    ok &= tab.mode.isEnabled()
    tab.mode.setCurrentIndex(tab.mode.findData(STEREO))
    tab.tape_map.setCurrentText("N / A")
    ok &= tab.mode.currentData() == CANCEL and not tab.mode.isEnabled()
    tab.refresh_tapes()
    ok &= tab.mode.currentData() == CANCEL and not tab.mode.isEnabled()
    tab.unmapped.setChecked(True)       # plain WAV export: no map involved
    ok &= tab.mode.currentData() == STEREO and tab.mode.isEnabled()
    tab.unmapped.setChecked(False)
    tab.tape_map.setCurrentText("P / A")
    ok &= tab.mode.currentData() == STEREO and tab.mode.isEnabled()
    print("mode lock:", ok)
    sys.exit(not ok)
