"""Tones follow a custom baud rate, and files come back at any of them.  python tests/test_custom_baud.py"""
import os
import sys
import tempfile

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tapearch.container import ArchiveFile, Assembler
from tapearch.demodulator import Decoder
from tapearch.modulator import WaveShape, layout_parts, protect, render
from tapearch.profiles import MAX_BAUD, MIN_BAUD, MONO, PROFILES, STEREO, custom_profile

if __name__ == "__main__":
    for p in PROFILES:
        c = custom_profile(p.baud)
        assert (c.space_freq, c.space_cycles) == (p.space_freq, p.space_cycles), p.name
    assert custom_profile(350).space_freq == 1400       # the old script
    failed = 0
    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, "a.bin")
        with open(src, "wb") as f:
            f.write(os.urandom(600))
        for rate in (44100, 48000):
            for baud in (MIN_BAUD, 150, 350, 500, 900, 1500, 2000, 3000, MAX_BAUD):
                for mode in (MONO, STEREO):
                    profile, shape = custom_profile(baud), WaveShape(rate)
                    f = ArchiveFile.from_path(src)
                    protect([f], profile, mode, 0, 0)
                    tracks, _ = layout_parts([f], profile, mode, shape)[0]
                    x = np.concatenate(list(render(tracks, profile, shape)))
                    dec, asm = Decoder(rate, profile, mode), Assembler(os.path.join(d, "out"))
                    for i in range(0, len(x), 4096):
                        for _, p in dec.feed(x[i:i + 4096]):
                            asm.add(p)
                    for _, p in dec.finish():
                        asm.add(p)
                    got = asm.files.get(f.file_id)
                    ok = bool(got and got.saved_to)
                    failed += not ok
                    print(f"{rate} Hz, {profile.name}, {mode}: {'ok' if ok else 'FAILED'}")
    print("failures:", failed)
    sys.exit(failed > 0)
