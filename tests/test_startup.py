"""The whole window opens, saves its settings and opens again.  python tests/test_startup.py"""
import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
home = tempfile.mkdtemp()
os.environ["HOME"] = os.environ["USERPROFILE"] = home     # leave the real index alone
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from pathlib import Path

from PySide6.QtWidgets import QApplication

from tapearch import settings
from tapearch.gui.main_window import MainWindow

if __name__ == "__main__":
    app = QApplication([])
    settings.PATH = Path(home) / "config.json"
    for _ in range(2):
        window = MainWindow()
        window.save_settings()
        window.close()
    assert settings.PATH.exists()
    print("failures: 0")
