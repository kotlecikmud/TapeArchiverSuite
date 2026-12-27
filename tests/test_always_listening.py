"""One endless listener: later part of the tape, rewind, earlier part, Clean.  python tests/test_always_listening.py"""
import os
import sys
import tempfile
import threading
import time
import types

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import numpy as np
from PySide6.QtWidgets import QApplication

from tapearch.container import ArchiveFile
from tapearch.modulator import WaveShape, layout_parts, protect, render
from tapearch.profiles import MONO, PROFILES
from tapearch.tapemap import TapeLibrary

feed = []


class FakeStream:
    def __init__(self, callback, **_):
        self.callback, self.running = callback, True

    def __enter__(self):
        threading.Thread(target=self.run, daemon=True).start()

    def __exit__(self, *_):
        self.running = False

    def run(self):
        status = types.SimpleNamespace(input_overflow=False)
        while self.running:
            if feed:
                self.callback(feed.pop(0), 4096, None, status)
            time.sleep(0.002)


sys.modules["sounddevice"] = types.SimpleNamespace(
    InputStream=FakeStream,
    query_devices=lambda *a: {"max_input_channels": 1, "default_samplerate": 48000,
                              "name": "fake"} if a else [])


def wait(app, done, limit=90):
    end = time.time() + limit
    while time.time() < end and not done():
        app.processEvents()
        time.sleep(0.01)
    return done()


if __name__ == "__main__":
    from tapearch.gui.decode_tab import DecodeTab
    app = QApplication([])
    d = tempfile.mkdtemp()
    path, out = os.path.join(d, "a.bin"), os.path.join(d, "out")
    open(path, "wb").write(os.urandom(4000))
    f = ArchiveFile.from_path(path)
    profile, shape = PROFILES[2], WaveShape()
    protect([f], profile, MONO, 0, 0)
    track, _ = layout_parts([f], profile, MONO, shape)[0]
    wav = np.concatenate(list(render(track, profile, shape)))[:, :1].astype(np.float32)
    cut, over, quiet = len(wav) // 2, 48000 * 4, np.zeros((48000 * 5, 1), np.float32)

    def play(x):
        feed.extend(x[i:i + 4096] for i in range(0, len(x), 4096))

    for auto in (True, False):
        tab = DecodeTab(TapeLibrary(os.path.join(d, "t.json")))
        tab.out.edit.setText(out + str(auto))
        tab.auto.setChecked(auto)
        tab.profile.setCurrentIndex(2)
        tab.listen_always()
        play(np.concatenate((quiet, wav[cut - over:], quiet)))      # later part first
        assert wait(app, lambda: not feed and tab.current is not None), "nothing recognised"
        first = tab.chunks.counts()[0]
        assert 0 < first < len(f.chunks) and not tab.done_ids
        play(np.concatenate((wav[:cut + over], quiet)))             # rewound
        assert wait(app, lambda: tab.done_ids), (auto, first, tab.chunks.counts())
        assert tab.worker.isRunning()
        assert any(n.startswith("capture_") for n in os.listdir(out + str(auto)))
        tab.clean()
        assert tab.chunks.counts() == (0, 0) and tab.assembler is not None
        assert not tab.assembler.files and tab.worker.isRunning() and not tab.done_ids
        tab.stop()
        tab.worker.wait(5000)
        print(f"auto={auto}: ok")
    print("failures: 0")
