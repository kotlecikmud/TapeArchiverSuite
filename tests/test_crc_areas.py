"""Missing and bad CRC areas are told apart, saved, and usable on request.  python tests/test_crc_areas.py"""
import os
import sys
import tempfile

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from PySide6.QtWidgets import QApplication

from tapearch.gui.encode_tab import EncodeTab
from tapearch.tapemap import BLOCK_S, LEAD, MapReader, TapeLibrary, signal_blocks

RATE = 48000

if __name__ == "__main__":
    app = QApplication([])
    pieces = signal_blocks()
    x = np.concatenate([next(pieces) for _ in range(151)]).astype(np.float32) / 32768
    at = lambda block: int((LEAD + block * BLOCK_S) * RATE)
    x[at(40):at(50), 0] = 0                                 # nothing there on L
    i, j = at(100) + int(.7 * BLOCK_S * RATE), at(100) + int(.75 * BLOCK_S * RATE)
    x[i:j, 1] = 0                                           # a few bytes of one R block spoilt
    reader = MapReader(RATE)
    reader.feed(x)
    duration, bad = reader.result()
    print("errors", dict(bad), "crc", bad.crc)
    near = lambda areas, block: any(a <= LEAD + (block + .5) * BLOCK_S <= b for a, b in areas)
    assert near(bad["L"], 45) and not near(bad.crc["L"], 45)
    assert near(bad["R"], 100) and near(bad.crc["R"], 100)

    path = os.path.join(tempfile.mkdtemp(), "t.json")
    library = TapeLibrary(path)
    library.add_map("C", "A", 0, 100, 0, duration, bad)
    tab = EncodeTab(library)
    tape = TapeLibrary(path).tapes["C / A"]
    assert tape.d["crc"] == bad.crc and tape.damage("R")
    before = tape.space(0)[0]
    assert tab.use_crc.isEnabled() and not tab.use_crc.isChecked()
    tab.use_crc.setChecked(True)
    tape = TapeLibrary(path).tapes["C / A"]
    assert tape.d["use_crc"] and not tape.damage("R") and near(tape.damage("L"), 45)
    assert tape.space(0)[0] > before
    print("failures: 0")
