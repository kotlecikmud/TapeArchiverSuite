"""The end counter is asked after writing and saved.  python tests/test_end_counter.py"""
import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox
from tapearch.gui.encode_tab import EncodeTab
from tapearch.index import counter_text
from tapearch.progress import save_timeline
from tapearch.tapemap import TapeLibrary

if __name__ == "__main__":
    app = QApplication([])
    folder = tempfile.mkdtemp()
    lib = TapeLibrary(os.path.join(folder, "t.json"))
    lib.add_map("T", "A", 0, 100, 0, 100, [])
    wav = os.path.join(folder, "a.wav")
    save_timeline(wav, {"duration": 20.0, "mode": "mono",
                        "tape": {"key": "T / A", "start": 10.0, "end": 30.0, "name": "a",
                                 "mode": "mono", "baud": 1200},
                        "files": {"0": {"name": "a", "size": 1, "sha": "x", "id": 1}},
                        "events": [[4.0, 18.0, 0, 0, 2, 0]]})
    tab = EncodeTab(lib)
    QMessageBox.question = lambda *a: QMessageBox.Yes
    failed = 0
    for answers, saved in (([(33, True)], 33), ([(5, True), (31, True)], 31), ([(30, False)], None)):
        asked, queue = [], list(answers)

        def get_int(parent, title, label, value, low, high):
            asked.append(value)
            return queue.pop(0)

        QInputDialog.getInt = get_int
        tab.record_usage(wav, 20.0)
        tape = TapeLibrary(lib.path).tapes["T / A"]         # what was saved
        record = tape.d["usage"][-1]["files"][0]
        ok = asked[0] == 30 and record.get("counter_end") == saved and not queue
        print(answers, "->", counter_text(tape, record), ok)
        failed += not ok
    sys.exit(failed > 0)
