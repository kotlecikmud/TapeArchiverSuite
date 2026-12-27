"""Split files over several tape sides, keep healthy data safe, convert old maps.
python tests/test_planner.py"""
import json
import os
import random
import sys
import tempfile

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tapearch.container import ArchiveFile, Assembler
from tapearch.demodulator import AutoDecoder
from tapearch.modulator import WaveShape, protect, render
from tapearch.planner import Planner, chosen_slot, free_slots, shortage_text, stop_limit
from tapearch.profiles import MONO, PROFILES, STEREO
from tapearch.tapemap import TapeLibrary

RATE, PROFILE, MARGIN, GUARD = 48000, PROFILES[2], 1.0, 4.0


def check_safe(parts, tapes, mode):
    """No packet on damage, and every recording ends before existing data."""
    for part in parts:
        slot, tape = part.slot, tapes[part.slot.key]
        end = slot.start + part.seconds
        assert end <= slot.end + 0.01, "runs past its stretch"
        for u in tape.d["usage"]:
            assert end <= u["start"] - GUARD + 0.01 or slot.start >= u["end"] - 0.05, "overwrites"
        for a, b, ch, *_ in part.timeline(FILES)["events"]:
            channel = "LR"[ch] if mode == STEREO else None
            for s, e in tape.avoid(MARGIN, channel):
                assert b + slot.start <= s + 0.01 or a + slot.start >= e - 0.01, "on damage"


def play(part, tracks, tape):
    """The audio as read back: the tape's damage silences its own channel."""
    x = np.concatenate(list(render(tracks, PROFILE, WaveShape())))
    for n, c in enumerate("LR"):
        for a, b in tape.d["bad"][c]:
            i, j = (max(0, int((t - part.slot.start) * RATE)) for t in (a, b))
            if x.shape[1] > n:
                x[i:j, n] = 0
    return x


def library(folder):
    lib = TapeLibrary(os.path.join(folder, "tapes.json"))
    bad = {"L": [[10, 14]], "R": [[25, 31]]}
    lib.add_map("T1", "A", 0, 45, 0, 45, bad)
    lib.add_map("T1", "B", 0, 45, 0, 45, {"L": [], "R": []})
    lib.add_usage("T1 / B", 25, 45, "keep-me")
    lib.add_map("T2", "A", 0, 40, 0, 40, {"L": [], "R": []})
    return lib


if __name__ == "__main__":
    failed = 0
    with tempfile.TemporaryDirectory() as d:
        lib = library(d)

        for mode in (MONO, STEREO):
            paths = []          # stereo carries twice as much
            for i, size in enumerate((3000, 1000)):
                paths.append(os.path.join(d, f"f{i}.bin"))
                with open(paths[-1], "wb") as f:
                    f.write(os.urandom(size * (2 if mode == STEREO else 1)))
            FILES = [ArchiveFile.from_path(p, "store") for p in paths]
            protect(FILES, PROFILE, mode, 20)
            planner = Planner(FILES, PROFILE, mode, WaveShape(), 1)
            slots = free_slots(lib.tapes, MARGIN, mode == STEREO, GUARD)
            plan = planner.best(slots, "T1 / A")
            assert plan.complete and len(plan.slots) > 1, (mode, plan)
            built = planner.build(plan)
            check_safe([p for p, _ in built], lib.tapes, mode)
            asm = Assembler(os.path.join(d, mode))
            for part, tracks in built:
                dec = AutoDecoder(RATE)
                x = play(part, tracks, lib.tapes[part.slot.key])
                for i in range(0, len(x), 4096):
                    for _, p in dec.feed(x[i:i + 4096]):
                        asm.add(p)
                for _, p in dec.finish():
                    asm.add(p)
            ok = all(f.file_id in asm.files and asm.files[f.file_id].saved_to for f in FILES)
            print(f"{mode}: split into {[s.key for s in plan.slots]}, restored={ok}")
            failed += not ok

        # too much data: say how much is left over and how long it needs
        big = os.path.join(d, "big.bin")
        with open(big, "wb") as f:
            f.write(os.urandom(40000))
        FILES = [ArchiveFile.from_path(big, "store")]
        planner = Planner(FILES, PROFILE, STEREO, WaveShape())
        slots = free_slots(lib.tapes, MARGIN, True, GUARD)
        plan = planner.best(slots)
        assert not plan.complete and 0 < plan.missing_bytes < 40000 and plan.extra_seconds > 0
        print(shortage_text(plan, FILES))
        # a stretch of the promised length really holds the rest
        roomy = library(tempfile.mkdtemp())
        roomy.add_map("T3", "A", 0, 1000, 0, plan.extra_seconds + 2, {"L": [], "R": []})
        more = planner.best(free_slots(roomy.tapes, 0, True, GUARD))
        assert more.complete, more
        empty = planner.best([])
        assert empty.missing_bytes == 40000 and empty.extra_seconds > 150

        # small enough for one place: no splitting, and the typed counter is respected
        small = os.path.join(d, "small.bin")
        with open(small, "wb") as f:
            f.write(os.urandom(500))
        FILES = [ArchiveFile.from_path(small, "store")]
        planner = Planner(FILES, PROFILE, STEREO, WaveShape())
        first = chosen_slot(lib.tapes["T2 / A"], 7, MARGIN, True, GUARD)
        plan = planner.best(slots, "T2 / A", first)
        assert plan.complete and plan.slots == [first]
        try:
            chosen_slot(lib.tapes["T1 / B"], 30, MARGIN, True, GUARD)
            failed += 1
        except ValueError:
            pass
        assert stop_limit(lib.tapes["T1 / B"], 0, 12) == (25, "keep-me")

        # a dead channel: stereo carries on with the other one
        lib.add_map("D", "A", 0, 60, 0, 60, {"L": [], "R": [[0, 60]]})
        plan = planner.best(free_slots({"D / A": lib.tapes["D / A"]}, MARGIN, True, GUARD))
        assert plan.complete
        assert {e[2] for p, _ in planner.build(plan) for e in p.events} == {0}

        # random tapes: every complete plan is safe, and incomplete ones say what is missing
        rng = random.Random(5)
        for trial in range(150):
            tapes = TapeLibrary(os.path.join(tempfile.mkdtemp(), "t.json"))
            for n in range(rng.randint(1, 3)):
                length = rng.uniform(20, 200)
                bad = {}
                for c in "LR":
                    marks = sorted(rng.uniform(0, length) for _ in range(rng.randrange(0, 7, 2)))
                    bad[c] = [marks[i:i + 2] for i in range(0, len(marks), 2)]
                tape = tapes.add_map(f"R{n}", "A", 0, int(length) + 1, 0.0015, length, bad)
                if rng.random() < 0.5:
                    a = rng.uniform(0, length - 8)
                    tapes.add_usage(tape.key, a, a + 7, "old")
            mode = rng.choice((MONO, STEREO))
            path = os.path.join(d, "r.bin")
            with open(path, "wb") as f:
                f.write(os.urandom(rng.randint(100, 15000)))
            FILES = [ArchiveFile.from_path(path, "store")]
            passes = rng.choice((1, 1, 2))
            protect(FILES, PROFILE, mode, 10)
            planner = Planner(FILES, PROFILE, mode, WaveShape(), passes)
            plan = planner.best(free_slots(tapes.tapes, MARGIN, mode == STEREO, GUARD))
            if plan.complete:
                built = planner.build(plan)
                check_safe([p for p, _ in built], tapes.tapes, mode)
                for part, seconds in zip([p for p, _ in built], plan.seconds):
                    assert abs(part.seconds - seconds) < 1e-9
                got = {(e[4], e[5]) for p, _ in built for e in p.events}
                assert len([1 for k, _ in got if k == 2]) == len(FILES[0].chunks)
            else:
                assert plan.extra_seconds > 0 and shortage_text(plan, FILES)
        print("random tapes: ok")

        # a tapes.json from before per-channel maps
        old = os.path.join(d, "old.json")
        record = dict(label="C", side="A", start=0, end=100, k=0, duration=100.0,
                      bad=[[5, 6]], usage=[], mapped="2026-12-25 10:00")
        with open(old, "w") as f:
            json.dump([record], f)
        converted = TapeLibrary(old).tapes["C / A"].d["bad"]
        with open(old) as f, open(old + ".v1.bak") as g:
            saved, backup = json.load(f)[0]["bad"], json.load(g)[0]["bad"]
        ok = converted == saved == {"L": [[5, 6]], "R": [[5, 6]]} and backup == [[5, 6]]
        ok &= converted["L"] is not converted["R"] and TapeLibrary(old).tapes["C / A"].d["bad"] == saved
        print("old map converted:", ok)
        failed += not ok
    print("failures:", failed)
    sys.exit(failed > 0)
