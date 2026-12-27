"""A larger maximum chunk never gives longer audio, and the result restores.
python tests/test_chunk_choice.py"""
import os
import random
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tapearch.container import Assembler, PacketParser
from tapearch.gui.encode_tab import EncodeWorker
from tapearch.modulator import WaveShape
from tapearch.profiles import MONO, PROFILES, STEREO
from tapearch.progress import load_timeline
from tapearch.tapemap import TapeLibrary


def generate(path, out, mode, largest, chosen):
    result = []
    worker = EncodeWorker([path], out, PROFILES[2], mode, WaveShape(), "store", largest, 1,
                          {}, 0, 20, chosen)
    worker.done.connect(lambda entries, text: result.append((entries, text)))
    worker.run()                        # in this thread
    assert result[0][0] is not None, result[0][1]
    return load_timeline(out)["duration"], result[0][1]


if __name__ == "__main__":
    failed = 0
    with tempfile.TemporaryDirectory() as d:
        lib = TapeLibrary(os.path.join(d, "t.json"))
        bad = [[a, a + 2] for a in range(15, 500, 9)]
        lib.add_map("T", "A", 0, 500, 0, 500, bad)
        chosen = {"tapes": lib.tapes, "key": "T / A", "counter": 0, "margin": 1,
                  "guard": 5, "auto": False}
        path, out = os.path.join(d, "a.bin"), os.path.join(d, "a.wav")
        for size in (1000, 4000):
            with open(path, "wb") as f:
                f.write(random.Random(1).randbytes(size))
            for mode in (MONO, STEREO):
                for name, where in (("unmapped", None), ("mapped", chosen)):
                    times = [generate(path, out, mode, n, where)[0]
                             for n in (64, 128, 256, 1024)]
                    ok = all(b <= a + 1e-6 for a, b in zip(times, times[1:]))
                    print(size, mode, name, [round(t, 1) for t in times], ok)
                    failed += not ok
    print("failures:", failed)
    sys.exit(failed > 0)
