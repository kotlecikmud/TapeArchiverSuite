import os, sys
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tapearch.container import ArchiveFile
from tapearch.demodulator import AutoDecoder, Decoder
from tapearch.modulator import Slot, WaveShape, fill, render
from tapearch.profiles import CANCEL, MONO, PROFILES, STEREO

path = "/tmp/adaptive.bin"
open(path, "wb").write(os.urandom(3000))
speeds = {c: [(6, 12, 2), (12, 20, 4)] for c in "LR"}
bad = 0
for mode in (MONO, STEREO, CANCEL):
    f = ArchiveFile.from_path(path, "store", 256)
    f.file_id = 7
    part = fill([f], PROFILES[2], mode, WaveShape(), [Slot(speeds=speeds)])[0]
    x = np.concatenate(list(render(part.result(), PROFILES[2], WaveShape())))
    for dec in (Decoder(48000, PROFILES[2], mode), AutoDecoder(48000)):
        found, seen = [], set()
        for i in range(0, len(x), 4096):
            found += dec.feed(x[i:i + 4096])
            if isinstance(dec, AutoDecoder) and dec.detected:
                seen.add(round(dec.detected[1].baud))
        found += dec.finish()
        got = {p.index for _, p in found if p.ok and p.ptype == 2 and p.offset is None}
        ok = got == set(range(len(f.chunks)))
        bad += not ok
        print(mode, type(dec).__name__, f"{len(got)}/{len(f.chunks)}", sorted(seen), ok)
print("failures:", bad)

# through a tape map and the planner
from tapearch.planner import Planner, chosen_slot
from tapearch.tapemap import Errors, Tape
q = [1.0] * 100 + [0.6] * 100 + [1.0] * 100
tape = Tape(dict(label="t", side="A", start=0, end=200, k=0, duration=120.0, bad={"L": [], "R": []},
                 usage=[], adaptive=True,
                 acms={"passes": [{"signal": 1, "blocks": 300, "L": q, "R": q}]}))
slot = chosen_slot(tape, 0, 1.0, False)
planner = Planner([f], PROFILES[2], MONO, WaveShape())
assert slot.speeds["L"] and planner.measure([slot]).complete
assert planner.build(planner.measure([slot]))
print("planner ok")
