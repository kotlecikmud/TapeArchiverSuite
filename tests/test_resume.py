"""Write what fits on one side, save the rest, finish it later on other tape.
python tests/test_resume.py"""
import os
import random
import sys
import tempfile

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from tapearch import jobfile
from tapearch.container import ArchiveFile, Assembler
from tapearch.demodulator import AutoDecoder
from tapearch.modulator import WaveShape, protect, render
from tapearch.planner import Planner, chosen_slot, free_slots
from tapearch.profiles import MONO, PROFILES, STEREO
from tapearch.tapemap import TapeLibrary

RATE, PROFILE = 48000, PROFILES[2]


def hear(asm, tracks):
    x = np.concatenate(list(render(tracks, PROFILE, WaveShape())))
    dec = AutoDecoder(RATE)
    for i in range(0, len(x), 4096):
        for _, p in dec.feed(x[i:i + 4096]):
            asm.add(p)
    for _, p in dec.finish():
        asm.add(p)


def tape(folder, name, seconds):
    lib = TapeLibrary(os.path.join(folder, name + ".json"))
    lib.add_map(name, "A", 0, seconds, 0, seconds, {"L": [], "R": []})
    return lib


if __name__ == "__main__":
    d = tempfile.mkdtemp()
    paths = []
    for i, size in enumerate((3000, 2500)):
        paths.append(os.path.join(d, f"f{i}.bin"))
        with open(paths[-1], "wb") as f:
            f.write(random.Random(i).randbytes(size))

    # planner: every parity layout, several short sessions, mode changing between them
    for options in ({}, {"parity_end": True}, {"scatter": True}, {"shuffle": True},
                    {"passes": 2}):
        files = [ArchiveFile.from_path(p, "store") for p in paths]
        protect(files, PROFILE, MONO, 20)
        cursor, sessions, asm = None, 0, Assembler(tempfile.mkdtemp())
        while True:
            mode = (MONO, STEREO)[sessions % 2]
            lib = tape(d, f"S{sessions}", 25)
            planner = Planner(files, PROFILE, mode, WaveShape(), cursor=cursor, **options)
            first = chosen_slot(lib.tapes[f"S{sessions} / A"], 2, 0, mode == STEREO)
            plan = planner.best([], f"S{sessions} / A", first)
            built = planner.build(plan)
            assert [p.seconds for p, _ in built] == plan.seconds and plan.slots == [first]
            for _, tracks in built:
                hear(asm, tracks)
            sessions += 1
            assert plan.complete == (planner.left is None), options
            if planner.left is None:
                break
            path = jobfile.free_path(os.path.join(d, "x.wav"))
            jobfile.save(path, files, {"cursor": planner.left})
            files, state = jobfile.load(path)
            cursor = state["cursor"]
            os.remove(path)
            assert sessions < 20
        assert sessions > 1 and all(asm.files[f.file_id].saved_to for f in files), options
        print(options, "restored after", sessions, "sessions")

    # the typed side comes first even when another one could hold everything
    lib = tape(d, "small", 30)
    lib.add_map("zbig", "A", 0, 500, 0, 500, {"L": [], "R": []})
    files = [ArchiveFile.from_path(paths[0], "store")]
    first = chosen_slot(lib.tapes["small / A"], 0, 0, False)
    plan = Planner(files, PROFILE, MONO, WaveShape()).best(
        free_slots(lib.tapes, 0, False), "small / A", first)
    assert plan.complete and [s.key for s in plan.slots] == ["small / A", "zbig / A"]

    # the Write tab, start to finish
    from tapearch.gui.encode_tab import EncodeTab
    app = QApplication([])
    lib = tape(d, "G1", 30)
    tab = EncodeTab(lib)
    said, done = [], []
    QMessageBox.question = lambda *a: (said.append(a[2]), QMessageBox.Yes)[1]
    QMessageBox.critical = QMessageBox.warning = lambda *a: said.append(a[2])
    tab.written.connect(done.append)

    def wait():
        while not tab.go.isEnabled():
            app.processEvents()
        app.processEvents()

    out = os.path.join(d, "gui.wav")
    tab.files.addItem(paths[0])
    tab.compression.setCurrentText("store")
    tab.out.edit.setText(out)
    tab.counter.setText("0")
    tab.encode()
    wait()
    job = os.path.join(d, "gui.tapejob")
    assert os.path.exists(job) and os.path.exists(out) and len(done) == 1, (said, tab.status.text())
    assert "rest not yet written" in done[0][0]["notes"]
    timeline = tab.previews[out]["tape"]
    lib.add_usage(timeline["key"], timeline["start"], timeline["end"], "part")
    lib.add_map("G2", "A", 0, 300, 0, 300, {"L": [], "R": []})
    tab.refresh_tapes()
    tab.tape_map.setCurrentText("G2 / A")
    QFileDialog.getOpenFileName = lambda *a: (job, "")
    tab.continue_job()
    wait()
    assert not os.path.exists(job) and os.path.exists(os.path.join(d, "gui_cont2.wav")), said
    assert "completes" in tab.status.text()
    print("write tab: ok")
