"""Chunks are cut to fill the tape around damage, and still restore.  python tests/test_chunks.py"""
import os
import random
import sys
import tempfile

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tapearch.container import ArchiveFile, Assembler, PacketParser
from tapearch.demodulator import AutoDecoder
from tapearch.modulator import Slot, WaveShape, fill, protect, render
from tapearch.profiles import CANCEL, MONO, PROFILES, STEREO

PROFILE, RATE = PROFILES[2], 48000


if __name__ == "__main__":
    failed = 0
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "a.bin")
        data = random.Random(1).randbytes(5000)
        with open(path, "wb") as f:
            f.write(data)
        for mode in (MONO, STEREO, CANCEL):
            # healthy stretches of about 1.7 s (a file header needs one whole): too short for one 1024 byte chunk (9.6 s)
            bad = [[a, a + 0.5] for a in np.arange(6.0, 400, 2.2)]
            files = [ArchiveFile.from_path(path, "store", 1024)]
            protect(files, PROFILE, mode, 20, 0)
            # the first recording ends part way through a chunk
            slots = [Slot(0, 25, bad), Slot(0, 400, bad)]
            parts = fill(files, PROFILE, mode, WaveShape(), slots)
            asm = Assembler(os.path.join(d, mode))
            for part in parts:
                tracks = part.result()
                for a, b, *_ in part.timeline(files)["events"]:
                    assert b <= part.slot.end and all(b <= s + 1e-3 or a >= e - 1e-3
                                                      for s, e in bad), "on damage"
                x = np.concatenate(list(render(tracks, PROFILE, WaveShape())))
                for a, b in bad:
                    x[int(a * RATE):int(b * RATE)] = 0
                dec = AutoDecoder(RATE)
                for i in range(0, len(x), 4096):
                    for _, p in dec.feed(x[i:i + 4096]):
                        asm.add(p)
                for _, p in dec.finish():
                    asm.add(p)
            f = asm.files.get(files[0].file_id)
            ok = bool(f and f.saved_to) and open(f.saved_to, "rb").read() == data
            print(f"{mode}: {len(parts)} recordings, restored={ok}")
            failed += not (ok and len(parts) == 2)

        # pieces cut in different places (two takes) add up; a damaged one is only noted
        a = ArchiveFile.from_path(path, "store", 1024)
        asm, parser = Assembler(os.path.join(d, "joined")), PacketParser()
        broken = bytearray(a.piece_packet(2, 0, 0, 300))
        broken[-1] ^= 1
        stream = bytes(broken) + a.piece_packet(2, 0, 500, 524) + a.piece_packet(2, 0, 0, 600)
        for p in parser.feed(stream) + parser.flush():
            asm.add(p)
        got = asm.files[a.file_id]
        ok = got.chunks.get(0) == a.chunks[0] and not got.bad and not got.pieces
        print("overlapping pieces joined:", ok)
        failed += not ok
    print("failures:", failed)
    sys.exit(failed > 0)
