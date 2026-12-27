"""Noise cancelling mode must beat mono on a noisy tape.  python tests/test_cancel.py"""
import os
import sys
import tempfile

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tapearch.container import ArchiveFile, Assembler
from tapearch.demodulator import AutoDecoder, Decoder
from tapearch.modulator import WaveShape, layout, render
from tapearch.profiles import CANCEL, MONO, PROFILES
from tapearch.tapemap import MapReader, signal_blocks

RATE = 48000


def read(x, expect, dec=None):
    """(share of chunks read, detected mode, bad packets); dec: instead of auto detection."""
    dec, asm, bad = dec or AutoDecoder(RATE), Assembler(tempfile.mkdtemp()), 0
    for i in range(0, len(x), 4096):
        for _, p in dec.feed(x[i:i + 4096]):
            bad += not p.ok
            asm.add(p)
    for _, p in dec.finish():
        bad += not p.ok
        asm.add(p)
    got = asm.files.get(expect.file_id)
    return (len(got.chunks) / len(expect.chunks) if got else 0,
            getattr(dec, "detected", None) and dec.detected[0], bad)


def noisy(x, hiss=0.0, common=0.0, hum=0.0):
    """hiss differs between the channels; common noise and 50 Hz hum are the same on both."""
    rng = np.random.default_rng(3)
    t = np.arange(len(x)) / RATE
    both = rng.normal(0, common, len(x)) + hum * np.sin(2 * np.pi * 50 * t)
    return (x + rng.normal(0, hiss, x.shape) + both[:, None]).astype(np.float32)


if __name__ == "__main__":
    failed = 0
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "a.bin")
        with open(path, "wb") as f:
            f.write(os.urandom(2000))
        file = ArchiveFile.from_path(path, "store")
        shape = WaveShape(leader=2.0)
        for profile in PROFILES:
            audio = {m: np.concatenate(list(render(layout([file], profile, m, shape), profile,
                                                   shape))) for m in (MONO, CANCEL)}
            x = audio[CANCEL]
            assert x.shape[1] == 2 and np.allclose(x[:, 0], -x[:, 1])
            share, mode, bad = read(x, file)
            ok = share == 1 and mode == CANCEL and bad == 0
            print(f"{profile.baud:4.0f} baud clean: {share:.0%} as {mode}, {bad} bad")
            failed += not ok

        profile = PROFILES[2]
        audio = {m: np.concatenate(list(render(layout([file], profile, m, shape), profile, shape)))
                 for m in (MONO, CANCEL)}
        cases = [("hiss", dict(hiss=level)) for level in (0.2, 0.3)]
        cases += [("common noise", dict(common=level)) for level in (0.4,)]
        cases += [("hum", dict(hum=0.6))]
        for name, noise in cases:
            mono = read(noisy(audio[MONO], **noise), file)[0]
            cancel, mode, _ = read(noisy(audio[CANCEL], **noise), file)
            print(f"{name} {list(noise.values())[0]}: mono {mono:.0%}, cancelling {cancel:.0%}")
            failed += cancel < 1

        # noise louder than the signal hides the polarity: the mode is then chosen by hand
        share = read(noisy(audio[CANCEL], common=0.8), file, Decoder(RATE, profile, CANCEL))[0]
        print(f"common noise 0.8, mode set by hand: {share:.0%}")
        failed += share < 1

        x = noisy(audio[CANCEL], hiss=0.02)
        for channel in (0, 1):
            y = x.copy()
            y[len(y) // 3:, channel] = 0
            share = read(y, file)[0]
            print(f"channel {'LR'[channel]} dies: {share:.0%}")
            failed += share < 1

        # the test signal is inverted on R, and each channel is mapped on its own
        pieces = signal_blocks()
        signal = np.concatenate([next(pieces) for _ in range(120)]).astype(np.float32) / 32768
        failed += not np.allclose(signal[:, 0], -signal[:, 1], atol=1e-3)
        for channel in (0, 1):
            y = signal.copy()
            y[len(y) // 3:len(y) // 2, channel] = 0
            reader = MapReader(RATE)
            reader.feed(y)
            bad = reader.result()[1]
            hit, other = "LR"[channel], "RL"[channel]
            print(f"dropout on {hit}: errors L={len(bad['L'])}, R={len(bad['R'])}")
            failed += len(bad[hit]) != 1 or len(bad[other]) != 0
    print("failures:", failed)
    sys.exit(failed > 0)
