"""Counters typed in by the user shape the curve.  python tests/test_curve.py"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tapearch.tapemap import TapeLibrary

if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        library = TapeLibrary(os.path.join(d, "tapes.json"))
        tape = library.add_map("T", "A", 0, 500, 0.0015, 2700, [])
        files = [dict(name="a", size=1, start=100.0, end=600.0),
                 dict(name="b", size=1, start=900.0, end=1500.0)]
        library.add_usage(tape.key, 100.0, 1500.0, "x", files=files)
        usage, plain = tape.d["usage"][0], [tape.counter_at(t) for t in range(0, 2701, 100)]
        a, b = usage["files"]
        begin = tape.counter_at(100)
        real = round(tape.counter_at(600)) + 12
        tape.check_reading(usage, a, "counter_end", real)
        a["counter_end"] = real
        assert abs(tape.counter_at(600) - real) < 1e-9 and abs(tape.time_at(real) - 600) < 1e-6
        assert abs(tape.counter_at(100) - begin) < 1e-9             # the dialed start stays
        assert tape.counter_at(0) == 0 and abs(tape.counter_at(2700) - 500) < 1e-9
        curve = [tape.counter_at(t) for t in range(0, 2701, 10)]
        assert all(x < y for x, y in zip(curve, curve[1:]))
        for t in range(0, 2701, 137):
            assert abs(tape.time_at(tape.counter_at(t)) - t) < 1e-6
        for wrong in (begin - 1, 501):
            try:
                tape.check_reading(usage, a, "counter_end", wrong)
                raise AssertionError(f"{wrong} accepted")
            except ValueError:
                pass
        try:        # a marker may not contradict a file reading
            tape.set_markers([{"name": "", "time": 800, "counter": real - 20}])
            raise AssertionError("contradicting marker accepted")
        except ValueError:
            pass
        del a["counter_end"]                        # clearing it restores the estimate
        assert all(abs(tape.counter_at(t) - c) < 1e-9
                   for t, c in zip(range(0, 2701, 100), plain))
    print("failures: 0")
