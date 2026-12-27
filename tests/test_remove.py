"""Removing frees tape but keeps details until overwritten.  python tests/test_remove.py"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tapearch.index import set_removed
from tapearch.planner import chosen_slot, stop_limit
from tapearch.tapemap import TapeLibrary

if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        library = TapeLibrary(os.path.join(d, "tapes.json"))
        tape = library.add_map("T", "A", 0, 500, 0.0015, 2700, [])
        files = [dict(name=n, size=1, start=a, end=b, sha=n)
                 for n, a, b in (("a", 100, 400), ("b", 400, 900), ("c", 900, 1200))]
        layout = dict(blocks="110,111,0,2,0,0;500,501,0,2,1,0;950,951,0,2,2,0",
                      ids={str(i): {"name": n} for i, n in enumerate("abc")})
        library.add_usage(tape.key, 100, 1200, "abc", files=files, layout=layout)
        usage = tape.d["usage"][0]
        free = tape.space(0)[2]
        set_removed([usage["files"][1]], True)
        assert abs(tape.space(0)[2] - free - 500) < 1e-6
        assert [u[:2] for u in tape.occupied()] == [(100, 400), (900, 1200)]
        chosen_slot(tape, tape.counter_at(450), 0, False)       # may be written now
        assert stop_limit(tape, 450, 600)[0] == 900
        assert not tape.overlapping(450, 600) and len(tape.live_blocks(usage)) == 2
        set_removed([usage["files"][1]], False)                 # restore
        assert tape.space(0)[2] == free and tape.overlapping(450, 600)
        set_removed([usage["files"][1]], True)
        assert library.add_usage(tape.key, 450, 600, "new") == [(tape.key, "b", "b")]
        tape = TapeLibrary(library.path).tapes[tape.key]
        old = tape.d["usage"][0]
        assert [f["name"] for f in old["files"]] == ["a", "c"] and "1" not in old["ids"]
        assert [u[:2] for u in tape.occupied()] == [(100, 400), (450, 600), (900, 1200)]
        set_removed(old["files"], True)
        library.tapes[tape.key] = tape
        assert len(library.add_usage(tape.key, 50, 1300, "all")) == 2
        assert [u["name"] for u in tape.d["usage"]] == ["new", "all"]

        from tapearch.catalog import Catalog
        from tapearch.index import forget
        catalog = Catalog.__new__(Catalog)
        catalog.entries = [dict(name=n, sha256=n, tape="T", side="A") for n in ("b", "kept")]
        catalog.save = lambda: None
        forget(library, catalog, [(tape.key, "b", "b")])
        assert [e["name"] for e in catalog.entries] == ["kept"]
    print("failures: 0")
