"""An empty end counter asks for it and keeps the dialog.  python tests/test_end_counter_empty.py"""
import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from PySide6.QtWidgets import QApplication, QDialog

from tapearch.gui import map_tab
from tapearch.tapemap import CHANNELS, TapeLibrary

if __name__ == "__main__":
    app = QApplication([])
    tab = map_tab.MapTab(TapeLibrary(os.path.join(tempfile.mkdtemp(), "t.json")))
    tab.start.setText("0")
    tab.taken, tab.times = [], []
    answers, errors = [QDialog.Accepted, QDialog.Rejected], []
    map_tab.MarkerDialog.exec = lambda self: answers.pop(0)
    tab.error = errors.append
    tab.ask_end(60.0, {c: [] for c in CHANNELS})
    assert not answers and len(errors) == 1 and "end counter" in errors[0], errors
    print("failures: 0")
