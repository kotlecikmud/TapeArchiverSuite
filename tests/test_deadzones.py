"""1.3 s dropouts and split recordings must be recovered by the chosen parity.  python tests/test_deadzones.py"""
import os
import sys
import tempfile

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tapearch.container import ArchiveFile, Assembler
from tapearch.demodulator import AutoDecoder
from tapearch.modulator import WaveShape, duration, layout_parts, protect, render
from tapearch.profiles import MONO, PROFILES, STEREO

RATE = 48000


def run(mode, profile, size, level, where, max_minutes=0, zone=1.3, percent=20):
    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, "a.bin")
        data = os.urandom(size)
        open(src, "wb").write(data)
        files = [ArchiveFile.from_path(src, "store")]
        protect(files, profile, mode, percent)
        shape = WaveShape()
        parts = layout_parts(files, profile, mode, shape, max_minutes=max_minutes)
        asm = Assembler(os.path.join(d, "out"))
        for tracks, _ in parts:
            x = np.concatenate(list(render(tracks, profile, shape)))
            for pos in where:
                a = int(pos * len(x))
                x[a:a + int(zone * RATE)] *= level
            x += np.random.default_rng(1).normal(0, 0.002, x.shape).astype(np.float32)
            dec = AutoDecoder(RATE)
            for i in range(0, len(x), 4096):
                for _, p in dec.feed(x[i:i + 4096]):
                    asm.add(p)
            for _, p in dec.finish():
                asm.add(p)
        f = asm.files.get(files[0].file_id)
        ok = bool(f and f.saved_to and open(f.saved_to, "rb").read() == data)
        longest = max(duration(t, profile) for t, _ in parts)
        return ok, len(f.recovered) if f else 0, len(parts), longest


if __name__ == "__main__":
    failed = 0
    for mode in (MONO, STEREO):
        for profile in PROFILES:
            size = int(profile.baud * 4)        # about 40 s of data
            for name, level, where in (("silent", 0.0, [0.45]), ("quiet", 0.03, [0.6]),
                                       ("start", 0.0, [0.0]), ("end", 0.0, [0.85])):
                # few chunks and both stereo tracks hit: one parity chunk is not enough
                percent = 60 if mode == STEREO and profile.baud == 300 else 20
                ok, rebuilt, _, _ = run(mode, profile, size, level, where, percent=percent)
                if not ok:
                    failed += 1
                    print("FAIL", mode, profile.baud, name, rebuilt)
        print(mode, "done")
    ok, rebuilt, _, _ = run(MONO, PROFILES[2], 8000, 0.0, [0.2, 0.5, 0.75])
    print("three dead zones:", ok, "rebuilt", rebuilt)
    failed += not ok
    for mode in (MONO, STEREO):
        ok, rebuilt, parts, longest = run(mode, PROFILES[2], 20000, 0.0, [0.4], max_minutes=1)
        print(f"split {mode}: {parts} parts, longest {longest:.1f} s, ok={ok}")
        failed += not (ok and parts > 1 and longest <= 60.01)
    print("failures:", failed)
    sys.exit(failed > 0)
