"""Several files and folders as one archive: smaller, and restored as they were.
python tests/test_solid.py"""
import filecmp
import os
import random
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import numpy as np
from tapearch.container import Assembler
from tapearch.demodulator import AutoDecoder
from tapearch.gui.encode_tab import EncodeWorker
from tapearch.modulator import WaveShape
from tapearch.profiles import MONO, PROFILES
from tapearch.progress import load_timeline

if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, "src")
        os.makedirs(os.path.join(src, "docs", "empty"))
        common = random.Random(1).randbytes(1200)       # shared by all files
        for name in ("docs/a.bin", "docs/b.bin", "c.bin"):
            with open(os.path.join(src, name), "wb") as f:
                f.write(common + name.encode())
        paths = [os.path.join(src, "docs"), os.path.join(src, "c.bin")]
        times = {}
        for solid in (False, True):
            out, result = os.path.join(d, f"{solid}.wav"), []
            worker = EncodeWorker(paths, out, PROFILES[2], MONO, WaveShape(), "auto", 256, 1,
                                  {}, 0, 20, None, False, solid)
            worker.done.connect(lambda e, t: result.append((e, t)))
            worker.run()
            assert result[0][0] is not None, result[0][1]
            times[solid] = load_timeline(out)["duration"]
            print(f"one archive={solid}: {times[solid]:.1f} s, {result[0][1]}")

        import wave
        with wave.open(os.path.join(d, "True.wav"), "rb") as w:
            x = np.frombuffer(w.readframes(w.getnframes()), "<i2").reshape(-1, w.getnchannels())
        x = x.astype(np.float32) / 32768
        restored = os.path.join(d, "restored")
        asm, dec = Assembler(restored), AutoDecoder(48000)
        for i in range(0, len(x), 4096):
            for _, p in dec.feed(x[i:i + 4096]):
                asm.add(p)
        for _, p in dec.finish():
            asm.add(p)
        ok = times[True] < times[False] and os.path.isdir(os.path.join(restored, "docs", "empty"))
        ok &= all(filecmp.cmp(os.path.join(src, n), os.path.join(restored, n), shallow=False)
                  for n in ("docs/a.bin", "docs/b.bin", "c.bin"))
        print("restored:", ok)
        sys.exit(not ok)
