"""Encode, damage the audio like a tape deck would, decode, compare.  python tests/test_roundtrip.py"""
import os
import sys
import tempfile

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tapearch.container import ArchiveFile, Assembler
from tapearch.demodulator import Decoder
from tapearch.modulator import WaveShape, layout, render
from tapearch.profiles import CLOCK, MONO, PROFILES, STEREO


def tape(x, rate, speed=1.0, wow=0.0, wow_hz=4.0, noise=0.0, gain=1.0, dc=0.0,
         lowpass=1, invert=False, skew=0, seed=1):
    t = np.arange(int(len(x) / speed)) / rate
    pos = speed * (t + wow / (2 * np.pi * wow_hz) * np.sin(2 * np.pi * wow_hz * t)) * rate
    cols = []
    for c in range(x.shape[1]):
        y = np.interp(pos - (skew if c else 0), np.arange(len(x)), x[:, c])
        y = np.convolve(y, np.ones(lowpass) / lowpass, "same")
        y = y * gain * (-1 if invert else 1) + dc
        cols.append(y + np.random.default_rng(seed + c).normal(0, noise, len(y)))
    return np.stack(cols, 1).astype(np.float32)


def run(mode, profile, data, damage, rate=48000):
    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, "test.bin")
        open(src, "wb").write(data)
        f = ArchiveFile.from_path(src, "store")
        shape = WaveShape(rate=rate, leader=1, trailer=0.5)
        x = np.concatenate(list(render(layout([f], profile, mode, shape), profile, shape)))
        x = tape(x, rate, **damage)
        dec, asm = Decoder(rate, profile, mode), Assembler(os.path.join(d, "out"))
        for i in range(0, len(x), 4096):
            for _, p in dec.feed(x[i:i + 4096]):
                asm.add(p)
        for _, p in dec.finish():
            asm.add(p)
        got = asm.files.get(f.file_id)
        ok = bool(got and got.saved_to and open(got.saved_to, "rb").read() == data)
        return ok, len(got.chunks) if got else 0, len(f.chunks), len(x) / rate, dec.status()


CASES = {
    "clean": {},
    "quiet (-34 dB) + DC": dict(gain=0.02, dc=0.05),
    "noise + lowpass": dict(noise=0.04, lowpass=5),
    "speed +8%": dict(speed=1.08),
    "speed -10%, wow 1%": dict(speed=0.9, wow=0.01),
    "inverted, skewed": dict(invert=True, skew=2, noise=0.01),
}

if __name__ == "__main__":
    data = os.urandom(1200)
    failed = 0
    for mode in (MONO, STEREO, CLOCK):
        for prof in PROFILES:
            for name, damage in CASES.items():
                ok, n, total, secs, _ = run(mode, prof, data, damage)
                failed += not ok
                if not ok:
                    print(f"FAIL {mode:6} {prof.baud:5.0f} {name}: {n}/{total}")
        print(mode, "done")
    for mode in (MONO, CLOCK):
        for wow, hz in ((0.08, 6), (0.2, 3), (0.3, 8), (0.3, 25)):
            ok, n, total, secs, st = run(mode, PROFILES[2], data, dict(wow=wow, wow_hz=hz))
            print(f"heavy wow {wow:.0%} @{hz}Hz {mode}: {n}/{total} {'ok' if ok else 'lost'}")
    for mode in (MONO, STEREO, CLOCK):
        ok, *_, secs, st = run(mode, PROFILES[2], data, {})
        print(mode, f"{secs:.1f}s", st["speed"], st.get("skew_us"))
    print("44.1k:", run(CLOCK, PROFILES[2], data, dict(noise=0.02), rate=44100)[0])
    print("failures in standard cases:", failed)
    sys.exit(failed > 0)
