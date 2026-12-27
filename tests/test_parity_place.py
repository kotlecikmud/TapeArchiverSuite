"""Parity after each file, at the end of each entry or scattered over it; all restore.  python tests/test_parity_place.py"""
import os
import random
import sys
import tempfile

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tapearch.container import T_DATA, T_PARITY, ArchiveFile, Assembler, collect
from tapearch.demodulator import AutoDecoder
from tapearch.modulator import Slot, WaveShape, fill, protect, render
from tapearch.profiles import MONO, PROFILES, STEREO

PROFILE, RATE = PROFILES[2], 48000

if __name__ == "__main__":
    failed = 0
    with tempfile.TemporaryDirectory() as d:
        os.makedirs(os.path.join(d, "folder"))
        for name in ("folder/a", "folder/b", "c"):
            with open(os.path.join(d, name), "wb") as f:
                f.write(random.Random(name).randbytes(1500))
        sources, _ = collect([os.path.join(d, "folder"), os.path.join(d, "c")])
        for mode in (MONO, STEREO):
            for end, shuffle in [(e, s) for e in (False, True, "random") for s in (False, True)]:
                for name, slots in (("one", [Slot()]), ("split", [Slot(0, 25), Slot(0, 500)])):
                    files = [ArchiveFile.from_path(p, "store", 128, n) for p, n in sources]
                    protect(files, PROFILE, mode, 20)
                    parts = fill(files, PROFILE, mode, WaveShape(), slots, 1, parity_end=end is True,
                                 scatter=end == "random", shuffle=shuffle)
                    asm = Assembler(tempfile.mkdtemp(dir=d))
                    order = []
                    for number, part in enumerate(parts):
                        tracks = part.result()
                        order += [(e[3], e[4]) for e in part.timeline(files)["events"]
                                  if e[4] in (T_DATA, T_PARITY)]
                        x = np.concatenate(list(render(tracks, PROFILE, WaveShape())))
                        if number == 0:     # a dropout that parity has to repair
                            x[8 * RATE:int(9.3 * RATE)] = 0
                        dec = AutoDecoder(RATE)
                        for i in range(0, len(x), 4096):
                            for _, p in dec.feed(x[i:i + 4096]):
                                asm.add(p)
                        for _, p in dec.finish():
                            asm.add(p)
                    ok = all(asm.files.get(f.file_id) and asm.files[f.file_id].saved_to for f in files)
                    if mode == MONO and end != "random" and not shuffle:    # folder (files 0, 1) is one entry, c (file 2) another
                        first_parity_0 = order.index((0, T_PARITY))
                        last_data_1 = len(order) - 1 - order[::-1].index((1, T_DATA))
                        ok &= (first_parity_0 > last_data_1) == end
                        ok &= order.index((2, T_DATA)) > order.index((1, T_PARITY))
                    print(f"{mode:6} parity at end={end} shuffle={shuffle} {name}: {len(parts)} recording(s), "
                          f"{sum(p.seconds for p in parts):.1f} s, ok={bool(ok)}")
                    failed += not ok
    print("failures:", failed)
    sys.exit(failed > 0)
