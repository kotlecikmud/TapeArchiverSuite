"""Removing unconfirmed entries, folders and all.  python tests/test_remove_unconfirmed.py"""
import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from PySide6.QtWidgets import QApplication, QMessageBox

from tapearch.catalog import Catalog
from tapearch.gui.archive_tab import ArchiveTab
from tapearch.tapemap import TapeLibrary

if __name__ == "__main__":
    app = QApplication([])
    QMessageBox.question = lambda *a: QMessageBox.Yes
    with tempfile.TemporaryDirectory() as d:
        catalog = Catalog(os.path.join(d, "catalog.json"))
        catalog.add([dict(name=n) for n in ("d/a", "d/e/b", "dx", "k", "z1", "z2")])
        tab = ArchiveTab(catalog, TapeLibrary(os.path.join(d, "tapes.json")))

        def names():
            return [e["name"] for e in catalog.entries]

        def remove(*path):
            item = tab.tree.invisibleRootItem()
            for part in ("Not confirmed on a mapped tape",) + path:
                item = next(item.child(i) for i in range(item.childCount())
                            if item.child(i).text(0) == part)
            assert tab.menu(tab._row(item)).actions()
            tab.tree.setCurrentItem(item)
            tab.remove()
            app.processEvents()

        remove("d/")
        assert names() == ["dx", "k", "z1", "z2"]
        remove("k")
        assert names() == ["dx", "z1", "z2"]
        tab.search.setText("z")
        remove()
        assert names() == ["dx"]
        tab.search.setText("")
        remove()
        assert names() == [] and Catalog(catalog.path).entries == []
    print("failures: 0")
