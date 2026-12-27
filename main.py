"""Tape Archiver: store any file as KCS-style audio. Run: python main.py"""
import sys

from PySide6.QtWidgets import QApplication

from tapearch.gui.main_window import MainWindow

if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    window = MainWindow()
    window.show()
    window.decode.listen_always()      # reading from tape is always on
    sys.exit(app.exec())
