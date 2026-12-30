"""The writer's chunk map is shown whole, and can move into its own window and back.
python tests/test_chunk_panel.py"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QScrollArea, QVBoxLayout, QWidget

from tapearch.gui.widgets import ChunkMapPanel

app = QApplication([])
page = QWidget()
panel = ChunkMapPanel()
QVBoxLayout(page).addWidget(panel)
tab = QScrollArea()
tab.setWidgetResizable(True)
tab.setWidget(page)
tab.resize(600, 300)
tab.show()


def whole():
    for _ in range(3):
        app.processEvents()
    m = panel.map
    rows = -(-(m.total + m.parity) // (m.width() // m.CELL))
    return m.height() >= rows * m.CELL


panel.map.set_state(3000, set(), set(), 0, parity=600)
assert whole() and panel.map.height() > 300
for _ in range(2):
    panel.button.click()
    assert panel.detached and panel.dialog.isVisible() and whole()
    panel.dialog.resize(350, 300)       # narrower: more rows
    assert whole()
    panel.map.set_state(5000, {1}, set(), 1)
    assert whole()
    QTest.keyClick(panel.dialog, Qt.Key_Escape)
    app.processEvents()
    assert not panel.detached and panel.map.isVisible() and whole()
panel.button.click()
panel.button.click()
assert not panel.detached and not panel.dialog.isVisible()
print("chunk panel: ok")
