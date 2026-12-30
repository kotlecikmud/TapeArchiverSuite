"""Read a split file over two program runs, told where to go next.
python tests/test_next_part.py"""
import os
import random
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication

from tapearch import nextpart, readstate
from tapearch.container import ArchiveFile, Assembler, PacketParser, build_packet, T_DATA, T_PIECE, PIECE
from tapearch.gui.decode_tab import DecodeTab
from tapearch.layout import record
from tapearch.tapemap import TapeLibrary

d = tempfile.mkdtemp()
path = os.path.join(d, "a.bin")
data = random.Random(1).randbytes(1000)
with open(path, "wb") as f:
    f.write(data)
a = ArchiveFile.from_path(path, "store", 100)       # 10 chunks

lib = TapeLibrary(os.path.join(d, "tapes.json"))
for label, chunks in (("T1", range(0, 6)), ("T2", range(5, 10))):   # chunk 5 is cut in two
    lib.add_map(label, "A", 0, 100, 0, 100, {"L": [], "R": []})
    events = [[n, n + 1, 0, 0, T_DATA, i] for n, i in enumerate(chunks)]
    timeline = {"events": events, "mode": "mono",
                "files": {"0": {"id": a.file_id, "sha": a.meta["h"], "name": "a.bin"}}}
    lib.add_usage(f"{label} / A", 20, 30, "a.bin", layout=record(timeline, 20))


def feed(asm, *packets):
    for p in PacketParser().feed(b"".join(packets)):
        asm.add(p)


def piece(offset, size):
    return build_packet(T_PIECE, a.file_id, 5, 10,
                        PIECE.pack(T_DATA, offset, 100) + a.chunks[5][offset:offset + size])


out = os.path.join(d, "out")
first = Assembler(out)
feed(first, a.meta_packet(), *(a.data_packet(i) for i in range(5)), piece(0, 40))
recordings, nowhere = nextpart.plan(first, lib)
assert [r["key"] for r in recordings] == ["T2 / A"] and nowhere == 0, recordings
assert "NEXT: tape T2, side A, counter 20" in nextpart.text(first, lib)
assert "Keep playing" in nextpart.text(first, lib, ("T2 / A", 20))

state = os.path.join(d, "reading_progress.zip")
readstate.save(state, first)
app = QApplication([])
tab = DecodeTab(lib)        # "another day"
assert not tab.next_note.isHidden() and "tape T2" in tab.next_note.text()
assert tab.chunks.counts() == (5, 10), tab.chunks.counts()
tab.assembler.out_dir = out       # start() does this in the program
feed(tab.assembler, piece(40, 60), *(a.data_packet(i) for i in range(6, 10)))
saved = tab.assembler.files[a.file_id].saved_to
assert saved and open(saved, "rb").read() == data       # the half chunk survived the restart
tab.save_progress()
tab.show_next()
assert not os.path.exists(state) and tab.next_note.isHidden()

# not on any map: say so
other = Assembler(out)
feed(other, a.data_packet(0))
assert "no recording in your tape maps" in nextpart.text(other, TapeLibrary(os.path.join(d, "e.json")))
print("next part and saved progress: ok")
