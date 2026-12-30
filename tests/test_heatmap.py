import os, sys
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from PySide6.QtWidgets import QApplication
from tapearch.gui.heatmap import LEFT, Heatmap
from tapearch.tapemap import MapReader, Tape, signal_blocks

app = QApplication.instance() or QApplication([])
x = np.concatenate(list(signal_blocks(count=60))).astype(np.float32) / 32768
x[48000 * 10:48000 * 12, 0] = 0
r = MapReader(48000)
r.feed(x)
duration, bad = r.result()
tape = Tape(dict(label="t", side="A", start=0, end=100, k=0, duration=duration, bad=bad, usage=[],
                 acms={"passes": [bad.observed]}))
h = Heatmap()
h.resize(600, h.height())
h.show_tape(tape)
h.grab().save("/tmp/heat.png")
text = h.text_at(LEFT + (600 - LEFT) * 11 / duration, 5)
print(text)
assert "Quality" in text and "dBFS" in text
assert "not measured" in h.text_at(LEFT + 1, 5)
print("failures: 0")
