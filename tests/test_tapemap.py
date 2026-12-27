"""Map a damaged tape, then check that data written with the map avoids the damage.
python tests/test_tapemap.py"""
import os
import sys
import tempfile

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tapearch.container import ArchiveFile, Assembler
from tapearch.demodulator import AutoDecoder, read_wav
from tapearch.modulator import WaveShape, layout_parts, protect, render
from tapearch.profiles import MONO, PROFILES, STEREO
from tapearch.tapemap import (BLOCK_S, LEAD, MapReader, TapeLibrary, fit_curvature, signal_blocks,
                              write_test_signal)

RATE = 48000
DAMAGE = [(12.0, 15.5, 0.0, (0, 1)), (30.0, 31.3, 0.1, (0,)), (52.0, 60.0, 0.0, (1,))]


def damage(x, offset=0.0):
    for a, b, level, channels in DAMAGE:
        i, j = max(0, int((a - offset) * RATE)), max(0, int((b - offset) * RATE))
        for c in [c for c in channels if c < x.shape[1]]:
            x[i:j, c] *= level
    return x


if __name__ == "__main__":
    failed = 0
    with tempfile.TemporaryDirectory() as d:
        wav = os.path.join(d, "test.wav")
        write_test_signal(wav, 1.5)
        x = damage(np.concatenate(list(read_wav(wav)[2])))
        reader = MapReader(RATE)
        reader.feed(np.concatenate((x, np.zeros((RATE * 2, 2), np.float32))))
        assert reader.finished
        live = reader.snapshot()
        duration, bad = reader.result()
        assert 0 < live[0] <= duration and [len(live[1][c]) for c in 'LR'] == [2, 2], live
        print(f"mapped {duration:.1f} s, damaged:",
              {c: [[round(a, 1), round(b, 1)] for a, b in bad[c]] for c in "LR"})
        for a, b, _, channels in DAMAGE:        # each channel is mapped on its own
            for n, c in enumerate("LR"):
                covered = any(s <= a + 0.4 and e >= b - 0.4 for s, e in bad[c])
                failed += covered != (n in channels)
        endless, pieces = MapReader(RATE), signal_blocks()
        for _ in range(101):        # leader and 100 blocks, then the tape ends
            endless.feed(next(pieces).astype(np.float32) / 32768)
        assert not endless.finished and abs(endless.position() - LEAD - 100 * BLOCK_S) < 1
        endless.feed(np.zeros((RATE * 61, 2), np.float32))
        length, holes = endless.result()
        assert endless.finished and holes == {'L': [], 'R': []} and abs(length - LEAD - 100 * BLOCK_S) < 1e-6
        library = TapeLibrary(os.path.join(d, "tapes.json"))
        tape = library.add_map("T1", "A", 100, 160, 0.0015, duration, bad)
        for t in (0, 10.0, 44.4, duration):
            assert abs(tape.time_at(tape.counter_at(t)) - t) < 1e-6
        k = fit_curvature(100, 160, duration, [(45, tape.counter_at(45))])
        assert abs(k - 0.0015) < 1e-5, k
        points = [(t, tape.counter_at(t)) for t in (10, 25, 45, 70)]
        assert abs(fit_curvature(100, 160, duration, points) - 0.0015) < 1e-5
        assert fit_curvature(100, 160, duration, [(45, 101)]) is None
        marked = library.add_map("T2", "A", 100, 160, 0.003, duration, [], [
            {"name": "reading", "time": 45, "counter": tape.counter_at(45)},
            {"name": "by time", "time": 20, "counter": None},
            {"name": "by counter", "time": None, "counter": 150}])
        assert abs(marked.d["k"] - 0.0015) < 1e-5 and len(marked.markers()) == 3
        marked.set_counter_type(0)
        assert marked.d["k"] == 0 and abs(marked.time_at(tape.counter_at(45)) - 45) < 1e-6    # readings hold
        marked.set_counter_type(0.003)
        assert abs(marked.d["k"] - 0.0015) < 1e-5
        marked.set_markers([])
        assert marked.d["k"] == 0.003
        total, used, free = tape.space(3)
        print(f"total {total:.0f} s, used {used:.0f}, free {free:.0f}")

        src = os.path.join(d, "a.bin")
        open(src, "wb").write(os.urandom(4000))
        start, margin = 5.0, 1.0
        for mode in (MONO, STEREO):
            f = ArchiveFile.from_path(src)
            protect([f], PROFILES[2], mode, 0, 0)       # no parity: skipping must do it all
            timelines = []
            tracks, _ = layout_parts([f], PROFILES[2], mode, WaveShape(), timelines=timelines,
                                     tape_start=start, avoid=tape.avoid(margin))[0]
            for a, b, ch, fid, kind, i in timelines[0]["events"]:
                assert all(b + start <= s + 0.01 or a + start >= e - 0.01
                           for s, e in tape.avoid(margin)), "chunk inside damaged area"
            y = damage(np.concatenate(list(render(tracks, PROFILES[2], WaveShape()))), start)
            dec, asm = AutoDecoder(RATE), Assembler(os.path.join(d, mode))
            for i in range(0, len(y), 4096):
                for _, p in dec.feed(y[i:i + 4096]):
                    asm.add(p)
            for _, p in dec.finish():
                asm.add(p)
            got = asm.files.get(f.file_id)
            ok = bool(got and got.saved_to)
            print(f"{mode}: {len(y) / RATE:.0f} s of audio, restored={ok}")
            failed += not ok
        library.add_usage("T1 / A", 5, 40, "a.bin")
        again = TapeLibrary(os.path.join(d, "tapes.json")).tapes["T1 / A"]
        assert again.overlapping(20, 25) and again.next_free(1) >= 40
    print("failures:", failed)
    sys.exit(failed > 0)
