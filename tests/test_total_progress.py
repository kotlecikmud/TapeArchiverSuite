"""Shuffled chunks: the total bar only rises and counts parity.  python tests/test_total_progress.py"""
import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import numpy as np
from PySide6.QtWidgets import QApplication

from tapearch.container import ArchiveFile
from tapearch.gui.decode_tab import DecodeTab, DecodeWorker
from tapearch.modulator import WaveShape, layout_parts, protect, render
from tapearch.profiles import MONO, PROFILES
from tapearch.tapemap import TapeLibrary

if __name__ == "__main__":
    app = QApplication([])
    d = tempfile.mkdtemp()
    files = []
    for name in ("a.bin", "b.bin"):
        path = os.path.join(d, name)
        open(path, "wb").write(os.urandom(3000))
        files.append(ArchiveFile.from_path(path))
    profile, shape = PROFILES[2], WaveShape()
    protect(files, profile, MONO, 20)
    for f in files:
        f.meta.update(o=MONO)
    parts = layout_parts(files, profile, MONO, shape, 1, 0, [], shuffle=True, scatter=True)
    wav = np.concatenate(list(render(parts[0][0], profile, shape)))

    tab = DecodeTab(TapeLibrary(os.path.join(d, "t.json")))
    from tapearch.container import Assembler
    worker = DecodeWorker(Assembler(os.path.join(d, "out")), profile, MONO)
    tab.reset_map()
    seen = []

    def on_packet(*a):
        tab.on_packet(*a)
        seen.append(tab.total_bar.value())

    worker.packet.connect(on_packet)
    worker.listing.connect(tab.on_listing)
    worker._start(shape.rate)
    for k in range(0, len(wav), 4096):
        worker._block(wav[k:k + 4096].reshape(-1, 1) if wav.ndim == 1 else wav[k:k + 4096])
    worker._finish()
    tab.resize(900, 900)
    tab.grab()
    got, expected = tab.chunks.counts()
    want = sum(len(f.chunks) + len(f.parity) for f in files)
    ok = got == expected == want and seen == sorted(seen) and seen[-1] == 1000
    print(f"{got}/{expected} chunks, expected {want}\nfailures: {int(not ok)}")
    sys.exit(not ok)
