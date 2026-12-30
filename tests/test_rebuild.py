import os, sys, tempfile
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tapearch.container import ArchiveFile
from tapearch.modulator import Slot, WaveShape, fill, render
from tapearch.profiles import MONO, PROFILES, STEREO
from tapearch.rebuild import Rebuilder, restore
from tapearch.tapemap import TapeLibrary, signal_blocks

signal = np.concatenate(list(signal_blocks(count=40))).astype(np.float32) / 32768
path = os.path.join(tempfile.mkdtemp(), "song.bin")
open(path, "wb").write(os.urandom(2000))
for mode in (MONO, STEREO):
    f = ArchiveFile.from_path(path, "store", 256)
    part = fill([f], PROFILES[2], mode, WaveShape(), [Slot()])[0]
    wav = np.concatenate(list(render(part.result(), PROFILES[2], WaveShape())))
    wav = wav.astype(np.float32) / (32768 if wav.dtype == np.int16 else 1)
    if wav.ndim == 1:
        wav = wav[:, None]
    if wav.shape[1] == 1:
        wav = np.repeat(wav, 2, axis=1)
    silence = np.zeros((48000 * 15, 2), np.float32)
    r = Rebuilder(48000)
    r.feed(np.concatenate([signal, silence, wav]))
    found = r.result()
    lib = TapeLibrary(os.path.join(tempfile.mkdtemp(), "t.json"))
    tape = restore(lib, "t", "A", 0, 100, 0, found)
    u = tape.d["usage"]
    at = (len(signal) + len(silence)) / 48000
    print(mode, [x["name"] for x in u], u[0]["start"], at, found["unverified"], u[0]["mode"])
    assert len(u) == 1 and u[0]["name"] == "song.bin" and u[0]["mode"] == mode
    assert abs(u[0]["start"] - at) < 2 and tape.d["signal"] and tape.d["acms"]
print("failures: 0")
