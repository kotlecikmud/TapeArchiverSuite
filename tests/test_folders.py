"""A folder tree must come back unchanged, even over dropouts
(tiny files need much parity, written apart from their data).  python tests/test_folders.py"""
import os
import sys
import tempfile

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tapearch.container import ArchiveFile, Assembler, collect, safe_path
from tapearch.demodulator import AutoDecoder
from tapearch.modulator import WaveShape, duration, layout_parts, protect, render
from tapearch.profiles import MONO, PROFILES, STEREO

RATE = 48000


def snapshot(root):
    out = {}
    for folder, dirs, files in os.walk(root):
        rel = os.path.relpath(folder, root)
        if not dirs and not files:
            out[rel + "/"] = None
        for name in files:
            with open(os.path.join(folder, name), "rb") as f:
                out[os.path.normpath(os.path.join(rel, name))] = f.read()
    return out


if __name__ == "__main__":
    failed = 0
    with tempfile.TemporaryDirectory() as d:
        tree = os.path.join(d, "src", "projekt")
        for name, data in {"a.txt": b"hello\n" * 50, "sub/a.txt": os.urandom(700),
                           "sub/deeper/zażółć.bin": os.urandom(40), "sub/empty.dat": b""}.items():
            os.makedirs(os.path.dirname(os.path.join(tree, name)), exist_ok=True)
            open(os.path.join(tree, name), "wb").write(data)
        os.makedirs(os.path.join(tree, "nothing", "here"))
        sources, _ = collect([tree])
        for mode in (MONO, STEREO):
            for profile in PROFILES[1:]:
                files = [ArchiveFile.from_path(p, "auto", 256, n) for p, n in sources]
                protect(files, profile, mode, 100)
                shape = WaveShape()
                parts = layout_parts(files, profile, mode, shape, parity_end=True)
                x = np.concatenate(list(render(parts[0][0], profile, shape)))
                for where in (0.0, 0.3, 0.55, 0.8):     # None means an undamaged run
                    y = x.copy()
                    if where:
                        a = int(where * len(y))
                        y[a:a + int(1.3 * RATE)] = 0
                    out = tempfile.mkdtemp(dir=d)
                    dec, asm = AutoDecoder(RATE), Assembler(out)
                    for i in range(0, len(y), 4096):
                        for _, p in dec.feed(y[i:i + 4096]):
                            asm.add(p)
                    for _, p in dec.finish():
                        asm.add(p)
                    ok = snapshot(os.path.join(out, "projekt")) == snapshot(tree)
                    failed += not ok
                    if not ok:
                        print("FAIL", mode, profile.baud, where, asm.missing_entries())
                print(mode, int(profile.baud), f"{duration(parts[0][0], profile):.0f} s")
        for bad in ("../../x", "/etc/passwd", "C:\\..\\x", "a/../../b"):
            assert os.path.abspath(safe_path(d, bad)).startswith(d + os.sep), bad
    print("failures:", failed)
    sys.exit(failed > 0)
