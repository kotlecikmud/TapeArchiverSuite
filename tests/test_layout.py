"""The head position worked out while reading must follow the tape.  python tests/test_layout.py"""
import os
import sys
import tempfile

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tapearch.container import ArchiveFile
from tapearch.demodulator import AutoDecoder
from tapearch.layout import Locator, record, unpack
from tapearch.modulator import WaveShape, layout_parts, protect, render
from tapearch.profiles import MONO, PROFILES, STEREO
from tapearch.tapemap import TapeLibrary

if __name__ == "__main__":
    failed = 0
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "a.bin")
        with open(path, "wb") as f:
            f.write(os.urandom(9000))
        for mode in (MONO, STEREO):
            for passes in (1, 2):
                files = [ArchiveFile.from_path(path, "store")]
                protect(files, PROFILES[2], mode, 20)
                timelines = []
                tracks = layout_parts(files, PROFILES[2], mode, WaveShape(), passes,
                                      timelines=timelines)[0][0]
                library = TapeLibrary(os.path.join(d, f"{mode}{passes}.json"))
                tape = library.add_map("T", "A", 0, 500, 0, 500, [])
                plan = record(dict(timelines[0], tape={"mode": mode}), 100.0)
                library.add_usage(tape.key, 100, 100 + timelines[0]["duration"], "a.bin",
                                  layout=plan)
                library = TapeLibrary(library.path)         # survives saving
                assert len(unpack(plan["blocks"])) == len(timelines[0]["events"])
                x = np.concatenate(list(render(tracks, PROFILES[2], WaveShape())))
                # from the start, and (where the channel tells the passes apart) from the middle
                for skip in (0.0, 0.4) if passes == 1 or mode == STEREO else (0.0,):
                    y = x[int(len(x) * skip):]
                    offset = 100 + (len(x) - len(y)) / 48000
                    dec, seen, locator, errors = AutoDecoder(48000), {}, Locator(library), []
                    for i in range(0, len(y), 4096):
                        now = (i + 4096) / 48000
                        for channel, p in dec.feed(y[i:i + 4096]):
                            meta = seen.get(p.file_id)
                            if p.ptype == 1:
                                meta = seen[p.file_id] = {"h": files[0].meta["h"], "n": "a.bin"}
                            if locator.packet(p.file_id, meta, p, channel, now):
                                errors.append(abs(locator.head(now) - (offset + now)))
                    ok = len(errors) > 10 and max(errors) < 1.0
                    ok &= all(all(h.values()) for h in locator.heard.values())
                    print(f"{mode:6} passes={passes} from {skip:.0%}: {len(errors)} fixes, "
                          f"worst {max(errors):.2f} s")
                    failed += not ok
    print("failures:", failed)
    sys.exit(failed > 0)
