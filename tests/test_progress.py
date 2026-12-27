"""The timeline must match the audio, and the decoder's estimate must be close.
python tests/test_progress.py"""
import os
import sys
import tempfile

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tapearch.container import ArchiveFile, Assembler
from tapearch.demodulator import AutoDecoder
from tapearch.modulator import WaveShape, layout_parts, protect, render
from tapearch.profiles import MONO, PROFILES, STEREO
from tapearch.progress import Eta, Playback

if __name__ == "__main__":
    failed = 0
    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, "a.bin")
        open(src, "wb").write(os.urandom(6000))
        for mode in (MONO, STEREO):
            for passes, minutes in ((1, 0), (2, 0), (1, 0.5)):
                profile, shape, timelines = PROFILES[2], WaveShape(), []
                f = ArchiveFile.from_path(src)
                protect([f], profile, mode, 20)
                f.meta.update(o=mode, r=passes)
                parts = layout_parts([f], profile, mode, shape, passes, minutes, timelines)
                # playback: walk every part and watch the file progress
                last, seen = 0.0, set()
                for i, t in enumerate(timelines):
                    player = Playback(timelines, i)
                    for now in np.arange(0, t["duration"], 0.2):
                        s = player.at(now)
                        if s["file"]:
                            assert s["fraction"] >= last - 1e-9, "file progress went backwards"
                            last = s["fraction"]
                            seen |= s["written"]
                ok = len(seen) == len(f.chunks) and last > 0.95
                # decoding: estimate against the real end of the last chunk or parity packet
                if minutes == 0:
                    x = np.concatenate(list(render(parts[0][0], profile, shape)))
                    end = max(e[1] for e in timelines[0]["events"] if e[4] != 1)
                    dec, asm, eta, errors = AutoDecoder(shape.rate), Assembler(d + "/o"), Eta(), []
                    for k in range(0, len(x), 4096):
                        for _, p in dec.feed(x[k:k + 4096]):
                            g = asm.add(p)
                            if g is None:       # the contents list
                                continue
                            now = (k + 4096) / shape.rate
                            eta.update(g.file_id, g.meta, g.total, p, *dec.detected[::-1], now)
                            if 5 < now < end - 2:
                                errors.append(eta.left(now) - (end - now))
                    worst = max(map(abs, errors))
                    ok &= worst < 0.15 * end + 3
                    print(f"{mode:6} passes={passes}: {end:.0f} s, worst estimate error {worst:.1f} s")
                else:
                    print(f"{mode:6} split into {len(timelines)} parts")
                failed += not ok
    print("failures:", failed)
    sys.exit(failed > 0)
