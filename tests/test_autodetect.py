"""Every format must be recognised from the audio alone.  python tests/test_autodetect.py"""
import os
import sys
import tempfile
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_roundtrip import tape
from tapearch.container import ArchiveFile, Assembler
from tapearch.demodulator import AutoDecoder, read_wav
from tapearch.modulator import WaveShape, layout, render
from tapearch.profiles import MONO, PROFILES, STEREO

RATE = 48000


def audio(path, profile, mode, leader=2.0):
    shape = WaveShape(leader=leader, trailer=0.5)
    f = ArchiveFile.from_path(path, "store")
    return np.concatenate(list(render(layout([f], profile, mode, shape), profile, shape)))


def decode(x, rate=RATE):
    dec, asm, seen = AutoDecoder(rate), Assembler(tempfile.mkdtemp()), []
    for i in range(0, len(x), 1024):
        for _, p in dec.feed(x[i:i + 1024]):
            asm.add(p)
        if dec.detected and dec.detected not in seen:
            seen.append(dec.detected)
    for _, p in dec.finish():
        asm.add(p)
    return dec, asm, seen


if __name__ == "__main__":
    failed = 0
    with tempfile.TemporaryDirectory() as d:
        src, src2 = os.path.join(d, "a.bin"), os.path.join(d, "b.bin")
        for name in (src, src2):
            open(name, "wb").write(os.urandom(1200))
        for mode in (MONO, STEREO):
            for profile in PROFILES:
                for label, damage, mid in (("clean", {}, 0), ("speed+noise", dict(speed=1.07, noise=0.02), 0),
                                           ("started late", {}, 0.4)):
                    x = tape(audio(src, profile, mode), RATE, **damage)
                    x = x[int(len(x) * mid):]
                    dec, asm, _ = decode(x)
                    good = sum(len(f.chunks) for f in asm.files.values())
                    ok = dec.detected == (mode, profile) and good > 0 and (mid or any(
                        f.saved_to for f in asm.files.values()))
                    if not ok:
                        failed += 1
                        print("FAIL", mode, profile.baud, label, dec.detected, good)
            print(mode, "done")
        one = audio(src, PROFILES[2], MONO)[:, :1]
        ok = decode(one)[0].detected == (MONO, PROFILES[2])
        dup = np.repeat(one, 2, axis=1)
        ok &= decode(dup)[0].detected == (MONO, PROFILES[2])
        print("one-channel and duplicated mono:", ok)
        failed += not ok
        gap = np.zeros((RATE * 5, 2), np.float32)
        both = np.concatenate([np.repeat(audio(src, PROFILES[2], MONO), 2, axis=1), gap, audio(src2, PROFILES[1], STEREO)])
        _, asm, seen = decode(both + np.random.default_rng(0).normal(0, 0.003, both.shape).astype(np.float32))
        ok = sum(bool(f.saved_to) for f in asm.files.values()) == 2
        print("two formats on one tape:", ok, [(m, p.baud) for m, p in seen])
        failed += not ok
        t = time.perf_counter()
        silent = AutoDecoder(RATE)
        x = audio(src, PROFILES[3], STEREO, leader=10)[:RATE * 9]     # leader only: worst case
        for i in range(0, len(x), 1024):
            silent.feed(x[i:i + 1024])
        print(f"detection CPU load: {(time.perf_counter() - t) / 9:.0%} of real time")
    print("failures:", failed)
    sys.exit(failed > 0)
