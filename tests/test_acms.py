import os, sys, tempfile
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tapearch import acms
from tapearch.tapemap import MapReader, TapeLibrary, signal_blocks

x = np.concatenate(list(signal_blocks(count=60))).astype(np.float32) / 32768
damaged = x.copy()
damaged[48000 * 10:48000 * 12, 0] = 0       # a dropout on L


def read(audio):
    r = MapReader(48000)
    r.feed(audio)
    return r.result()


lib = TapeLibrary(os.path.join(tempfile.mkdtemp(), "tapes.json"))
duration, bad = read(damaged)
tape = lib.add_map("t", "A", 0, 100, 0, duration, bad)
before = tape.damage("L")
assert before and not tape.damage("R")
lib.add_pass(tape.key, 0, read(x)[1])       # a clean reread
tape = TapeLibrary(lib.path).tapes[tape.key]
assert tape.damage("L") == before, "a good read must not clear damage"
found = acms.profiles(tape.d["acms"]["passes"])
assert any(p["L"] < 85 <= p["R"] for p in found)
assert all(p["passes"] == 2 and p["status"] != "VERIFIED" for p in found)
tape.d["usage"].append({})
lib.tapes[tape.key] = tape
try:
    lib.add_pass(tape.key, 0, bad)
    raise AssertionError("pass accepted over recordings")
except ValueError:
    pass
print(acms.summary(tape.d["acms"]["passes"]))
print("failures: 0")
