import os, sys, tempfile
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tapearch import acms
from tapearch.tapemap import MapReader, TapeLibrary, signal_blocks

x = np.concatenate(list(signal_blocks(count=80))).astype(np.float32) / 32768
x[48000 * 10:48000 * 12, 0] = 0
r = MapReader(48000)
r.feed(x)
_, bad = r.result()
lib = TapeLibrary(os.path.join(tempfile.mkdtemp(), "tapes.json"))
tape = lib.add_map("t", "A", 0, 200, 0, 200.0, {"L": [[20, 21], [150, 151]], "R": []}, signal=1)
lib.add_usage(tape.key, 0, 90, "old files")
try:
    lib.range_times(tape.key, 80, 150)
    raise AssertionError("range over a recording accepted")
except ValueError:
    pass
lib.remap(tape.key, 100, 140, bad)
tape = TapeLibrary(lib.path).tapes[tape.key]
L = tape.damage("L")
assert [20, 21] in L and [150, 151] in L and any(109 < a < 111 for a, _ in L), L
assert tape.d["usage"] and tape.signal_offset(r.map_id) == 100
assert lib.signal_sides(r.map_id) and lib.signal_sides(1)
found = acms.profiles(tape.d["acms"]["passes"])
size = acms.PER_INDEX * 0.348
assert found and 95 < found[0]["index"] * size < 106 and found[-1]["index"] * size < 141
print("failures: 0")
