import os
import time

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout, QGridLayout,
                               QGroupBox, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QTreeWidget, QTreeWidgetItem,
                               QMessageBox, QProgressBar, QPushButton, QVBoxLayout, QWidget,
                               QFileDialog)

from .. import acms
from ..rebuild import restore
from .rebuild_ui import choose_source
from .heatmap import Heatmap
from ..demodulator import read_wav
from ..modulator import WaveShape
from ..index import cassettes, tape_summary
from ..player import Player
from ..progress import clock
from ..tapemap import (BLOCK_S, LEAD, CHANNELS, MAX_MARKERS, MapReader, Tape, default_curvature, parse_time,
                       raw_capacity, sector_at, signal_blocks, errors_text,
                       write_test_signal)
from .widgets import (Countdown, MapView, PathRow, SignalMonitor, TapeBar, legend,
                      signal_status)


def side_capacity(duration, bad):
    """raw_capacity of a side: mono needs both channels good, stereo uses each."""
    tape = Tape({"duration": duration, "bad": {c: list(bad[c]) for c in CHANNELS}, "usage": []})
    return raw_capacity(tape.space(0)[0], tape.stereo_space(0)[0])


class SignalWorker(QThread):
    progress = Signal(int)
    failed = Signal(str)

    def __init__(self, path, minutes):
        super().__init__()
        self.path, self.minutes = path, minutes

    def run(self):
        try:
            write_test_signal(self.path, self.minutes,
                              progress=lambda f: self.progress.emit(int(f * 100)))
        except Exception as e:
            self.failed.emit(str(e))


class ReadWorker(QThread):
    status = Signal(str)
    result = Signal(float, object)      # seconds, {"L": damaged, "R": damaged}
    partial = Signal(float, object)
    monitor = Signal(dict)              # scope, levels and speed of the input
    failed = Signal(str)

    def __init__(self, wav=None, device=None):
        super().__init__()
        self.wav, self.device, self.stopping, self.cancelled = wav, device, False, False
        self.map, self.last_ui = None, 0.0
        self.map_id = None          # of the test signal that was read
        self.ignore = set()

    def watch(self, reader):
        now = time.monotonic()
        if now - self.last_ui >= 0.05:
            self.last_ui = now
            self.monitor.emit(signal_status(reader.dec))

    def report(self, reader):
        top = max([*reader.levels[0], *reader.levels[1], -1]) + 1
        read = reader.position() or 0
        sector = "none yet" if reader.last_index < 0 else reader.last_index
        counts = ", ".join(
            f"{c}: {len(level)} readable, {len(failed - set(level))} bad CRC, "
            f"{top - len(set(level) | {i for i in failed if i < top})} missing"
            for c, level, failed in zip(CHANNELS, reader.levels, reader.failed))
        _, bad = reader.snapshot()
        self.status.emit(f"Reading. Index {sector}, signal time {clock(read)}. "
                         f"Blocks {counts}.\n{errors_text(bad)}\n"
                         f"Raw capacity so far: {side_capacity(read, bad)}.")
        self.partial.emit(*reader.snapshot())

    def run(self):
        try:
            reader = self._file() if self.wav else self._live()
            self.map_id = reader.map_id
            if not self.cancelled:
                self.result.emit(*reader.result())
        except Exception as e:
            self.failed.emit(str(e))

    def _file(self):
        rate, _, blocks = read_wav(self.wav, 16384)
        reader = MapReader(rate)
        reader.ignore = self.ignore
        for i, x in enumerate(blocks):
            reader.feed(x)
            self.watch(reader)
            if i % 16 == 0:
                self.report(reader)
            if self.stopping or reader.finished:
                break
        return reader

    def _live(self):
        import queue
        import sounddevice as sd
        info = sd.query_devices(self.device, "input")
        rate = int(info["default_samplerate"])
        q = queue.Queue(maxsize=2000)
        overflow = []

        def callback(data, frames, t, status):
            if status.input_overflow:
                overflow.append(1)
            try:
                q.put_nowait(data.copy())
            except queue.Full:
                overflow.append(1)

        reader = self.map = MapReader(rate)
        reader.ignore = self.ignore
        n = 0
        with sd.InputStream(samplerate=rate, device=self.device, dtype="float32",
                            channels=min(2, info["max_input_channels"]), blocksize=4096, latency="high",
                            callback=callback):
            while not self.stopping and not reader.finished:
                try:
                    reader.feed(q.get(timeout=0.1))
                except queue.Empty:
                    continue
                n += 1
                self.watch(reader)
                if n % 10 == 0:
                    self.report(reader)
                if overflow:
                    raise RuntimeError("Audio input overflowed, so the map would be wrong. "
                                       "Close other programs and read the tape again.")
        return reader


class MarkerDialog(QDialog):
    """Start/end counter (after reading back) and up to four time/counter markers."""

    def __init__(self, parent, title, markers, start=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        lay = QVBoxLayout(self)
        self.end = None
        if start is not None:
            self.end = QLineEdit()
            form = QFormLayout()
            form.addRow(QLabel(f"Start counter was {start:g}."))
            form.addRow("End counter (where the signal stopped)", self.end)
            lay.addLayout(form)
        hint = QLabel("Markers: fill in time and counter for a reading (improves accuracy), "
                      "or just one of them to bookmark a spot. Time is mm:ss.")
        hint.setWordWrap(True)
        lay.addWidget(hint)
        grid = QGridLayout()
        for col, text in enumerate(("Name", "Time", "Counter"), 1):
            grid.addWidget(QLabel(text), 0, col)
        self.rows, self.exact = [], {}
        for n in range(MAX_MARKERS):
            m = markers[n] if n < len(markers) else {}
            t, counter = m.get("time"), m.get("counter")
            row = (QLineEdit(m.get("name", "")),
                   QLineEdit("" if t is None else clock(t)),
                   QLineEdit("" if counter is None else f"{counter:g}"))
            if t is not None:
                self.exact[row[1]] = (row[1].text(), t)     # the box shows whole seconds
            grid.addWidget(QLabel(str(n + 1)), n + 1, 0)
            for col, w in enumerate(row, 1):
                grid.addWidget(w, n + 1, col)
            self.rows.append(row)
        lay.addLayout(grid)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)

    def markers(self):
        out = []
        for name, box, counter in self.rows:
            t, counter = box.text().strip(), counter.text().strip().replace(",", ".")
            if not t and not counter:
                continue
            out.append({"name": name.text().strip(),
                        "time": (None if not t else self.exact[box][1] if self.exact.get(box, ("",))[0] == t
                                 else parse_time(t.replace(",", "."))),
                        "counter": float(counter) if counter else None})
        return out


class MapTab(QWidget):
    changed = Signal()
    overwritten = Signal(object)        # removed entries that a remapped range wrote over

    def __init__(self, library):
        super().__init__()
        self.library, self.player = library, Player()
        self.signal_worker = self.reader = None
        self.prepare_audio = lambda: None       # set by the main window
        self.taken = []                 # markers noted while the tape was running
        self.remap = None               # (side key, from counter, to counter)
        self.rebuilder = None
        self.times, self.elapsed = [], 0.0

        self.label, self.side, self.start = QLineEdit(), QLineEdit("A"), QLineEdit("0")
        self.counter_type = QComboBox()
        self.counter_type.addItems(["Reel counter", "Time counter (linear)"])
        self.minutes = QDoubleSpinBox()
        self.minutes.setRange(0.5, 90)
        self.minutes.setValue(65)
        self.marks = QLineEdit()
        self.marks.setPlaceholderText("optional reminders, e.g. 5:00 20:00 (or use Mark counter)")
        self.out = PathRow("save", os.path.join(os.path.expanduser("~"), "tape_test.wav"))
        self.input, self.output = QComboBox(), QComboBox()

        box = QGroupBox("Map a tape side (erases what is on it)")
        form = QFormLayout(box)
        for text, w in [("Tape label", self.label), ("Side", self.side),
                        ("Counter type", self.counter_type),
                        ("Start counter", self.start),
                        ("Remind me at", self.marks),
                        ("Save WAV (optional)", self.out),
                        ("Saved WAV minutes", self.minutes),
                        ("Output device", self.output),
                        ("Input device", self.input)]:
            form.addRow(text, w)

        self.generate = QPushButton("Save WAV")
        self.play = QPushButton("1. ▶ Record to tape")
        self.listen = QPushButton("2. ● Read back live")
        self.mark = QPushButton("Mark counter")
        self.mark.setEnabled(False)
        self.mark.clicked.connect(self.mark_counter)
        self.from_wav = QPushButton("…or read a WAV")
        stop = QPushButton("■ Stop")
        self.generate.clicked.connect(self.make_signal)
        self.play_delay, self.listen_delay = Countdown(self.play), Countdown(self.listen)
        self.play_delay.finished.connect(self.start_playing)
        self.listen_delay.finished.connect(lambda: self.read(None))
        self.play.clicked.connect(lambda: self.play_delay.start(True))
        self.listen.clicked.connect(lambda: self.listen_delay.start(True))
        self.from_wav.clicked.connect(self.open_wav)
        stop.clicked.connect(self.stop)
        row = QHBoxLayout()
        for b in (self.play, self.mark, self.listen, self.from_wav, stop, self.generate):
            row.addWidget(b)
        self.status, self.bar = QLabel(), QProgressBar()
        self.status.setWordWrap(True)
        self.bar.hide()             # only for saving a WAV, which has a known length
        self.ticker = QTimer(self)
        self.ticker.setInterval(200)
        self.ticker.timeout.connect(self.tick)

        self.tapes = QTreeWidget()
        self.tapes.setHeaderHidden(True)
        self.tapes.setMaximumHeight(150)
        self.tapes.currentItemChanged.connect(lambda *_: self.show_selected())
        self.map_bar, self.map_bar2, self.info = TapeBar(), TapeBar(), QLabel()
        self.info.setWordWrap(True)
        delete, wipe = QPushButton("Delete map"), QPushButton("Forget recordings (reuse space)")
        delete.clicked.connect(lambda: self.modify("delete"))
        wipe.clicked.connect(lambda: self.modify("wipe"))
        edit = QPushButton("Edit markers…")
        edit.clicked.connect(self.edit_markers)
        convert = QPushButton("Counter type…")
        convert.clicked.connect(self.convert_counter)
        row2 = QHBoxLayout()
        row2.addWidget(edit)
        row2.addWidget(convert)
        self.range_button = QPushButton("Remap free range…")
        self.range_button.clicked.connect(self.choose_range)
        row2.addWidget(self.range_button)
        self.rebuild_button = QPushButton("Rebuild map from tape…")
        self.rebuild_button.clicked.connect(self.rebuild)
        row2.addWidget(self.rebuild_button)
        row2.addWidget(delete)
        row2.addWidget(wipe)

        lay = QVBoxLayout(self)
        lay.addWidget(box)
        lay.addLayout(row)
        lay.addWidget(self.status)
        lay.addWidget(self.bar)
        self.live_map = MapView()
        self.live_bar, self.follow = self.live_map.bar, self.live_map.follow
        self.live_map.hide()
        lay.addWidget(self.live_map)
        self.monitor = SignalMonitor()
        self.monitor.setMinimumHeight(300)
        self.monitor.hide()         # shown while reading a test signal back
        lay.addWidget(self.monitor)
        lay.addWidget(QLabel("Mapped tapes"))
        lay.addWidget(self.tapes)
        self.heat, self.heat2 = Heatmap(), Heatmap()
        lay.addWidget(self.map_bar)
        lay.addWidget(self.heat)
        lay.addWidget(self.map_bar2)
        lay.addWidget(self.heat2)
        lay.addWidget(legend())
        lay.addWidget(self.info)
        lay.addLayout(row2)
        lay.addStretch()
        self.load_devices()
        self.refresh()

    def load_devices(self):
        try:
            import sounddevice as sd
            devices = list(enumerate(sd.query_devices()))
            for box, key, default in ((self.output, "max_output_channels", "Default output"),
                                      (self.input, "max_input_channels", "Default input")):
                box.addItem(default, None)
                for i, d in devices:
                    if d[key] > 0:
                        box.addItem(d["name"], i)
        except Exception as e:
            self.status.setText(f"Audio unavailable: {e}")

    def _start_value(self):
        return float(self.start.text().replace(",", "."))

    def marker_times(self):
        """The times at which to remind about the counter; raises ValueError."""
        texts = self.marks.text().replace(",", " ").replace(";", " ").split()
        times = sorted({parse_time(t) for t in texts})
        if len(times) > MAX_MARKERS:
            raise ValueError(f"Use at most {MAX_MARKERS} reminder times.")
        return times

    def reminder(self, now):
        return next((" NOTE THE COUNTER NOW: press Mark counter." for t in self.times
                     if t <= now < t + 8), "")

    def mark_counter(self):
        if self.ticker.isActive():
            t = self.elapsed
        elif self.reader and self.reader.isRunning() and self.reader.map:
            t = self.reader.map.position()
        else:
            t = None
        if not t:
            return self.status.setText("The test signal is not running yet.")
        if len(self.taken) >= MAX_MARKERS:
            return self.status.setText(f"All {MAX_MARKERS} markers are taken.")
        mark = {"name": "", "time": t, "counter": None}    # the time is taken at the click
        self.taken.append(mark)
        counter, ok = QInputDialog.getDouble(
            self, "Mark counter", f"Counter when you pressed the button ({clock(t)}):",
            0, -1e6, 1e6, 1)
        if ok:
            mark["counter"] = counter
        else:
            self.taken.remove(mark)

    def rebuild(self):
        if self.rebuilder and self.rebuilder.isRunning():
            self.rebuilder.stopping = True
            return
        label, side = self.label.text().strip(), self.side.text().strip()
        if not label or not side:
            return self.error("Enter the label and side the lost map had.")
        if f"{label} / {side}" in self.library.tapes:
            return self.error("That side still has a map. Rebuilding is for a deleted one.")
        try:
            start = self._start_value()
        except ValueError as e:
            return self.error(str(e))
        worker = choose_source(self, self.input.currentData())
        if not worker:
            return
        self.rebuilder = worker
        worker.status.connect(self.status.setText)
        worker.failed.connect(self.error)
        worker.done.connect(lambda found: self.rebuilt(label, side, start, found))
        worker.finished.connect(lambda: self.rebuild_button.setText("Rebuild map from tape…"))
        self.rebuild_button.setText("Finish rebuild")
        worker.start()

    def rebuilt(self, label, side, start, found):
        names = "\n".join(r["name"] for r in found["recordings"]) or "none"
        self.status.setText(f"Heard {clock(found['duration'])} of tape, "
                            f"{len(found['recordings'])} recording(s).")
        dialog = MarkerDialog(self, f"Rebuilt. Recordings:\n{names}"[:300], [], start)
        while dialog.exec() == QDialog.Accepted:
            try:
                end = float(dialog.end.text().strip().replace(",", "."))
                if end <= start:
                    raise ValueError("The end counter must be greater than the start counter")
                k = 0 if self.counter_type.currentIndex() == 1 else \
                    default_curvature(found["duration"])
                tape = restore(self.library, label, side, start, end, k, found, dialog.markers())
                self.refresh(tape.key)
                return self.changed.emit()
            except ValueError as e:
                self.error(str(e))

    def choose_range(self):
        if self.remap:
            return self.end_remap("Range remap cancelled.")
        sides = self.selected()
        if len(sides) != 1:
            return self.status.setText("Select one side in the list to remap a range of it.")
        tape = sides[0]
        d = tape.d
        free = tape.next_free(0, guard=5.0)
        values = [d["start"] if free is None else tape.counter_at(free), d["end"]]
        for i, word in enumerate(("From", "To")):
            values[i], ok = QInputDialog.getDouble(
                self, "Remap free range", f"{word} counter on {tape.key}:",
                round(values[i] + 0.5 * (i == 0)), d["start"], d["end"], 1)
            if not ok:
                return
        try:
            self.library.range_times(tape.key, *values)
        except ValueError as e:
            return self.error(str(e))
        self.remap = (tape.key, *values)
        self.label.setText(d["label"])
        self.side.setText(d["side"])
        self.start.setText(f"{values[0]:g}")
        self.range_button.setText("Cancel range remap")
        self.status.setText(f"Remapping {tape.key}, counter {values[0]:g} to {values[1]:g}. "
                            f"Wind to {values[0]:g} and press Record to tape. STOP the deck when "
                            f"the signal ends, then rewind to {values[0]:g} and read back.")

    def end_remap(self, message):
        self.remap = None
        self.range_button.setText("Remap free range…")
        self.status.setText(message)

    def make_signal(self):
        self.generate.setEnabled(False)
        self.status.setText("Generating test signal…")
        self.bar.setValue(0)
        self.bar.show()
        self.signal_worker = SignalWorker(self.out.text(), self.minutes.value())
        self.signal_worker.progress.connect(self.bar.setValue)
        self.signal_worker.failed.connect(self.error)
        self.signal_worker.finished.connect(lambda: self.generate.setEnabled(True))
        self.signal_worker.finished.connect(lambda: self.status.setText("Test signal ready."))
        self.signal_worker.finished.connect(self.bar.hide)
        self.signal_worker.start()

    def start_playing(self):
        try:
            self.times = self.marker_times()
            shape = WaveShape()
            count = 0                   # endless
            if self.remap:              # ends by itself at the end of the range
                a, b = self.library.range_times(*self.remap)
                count = int((b - a - LEAD) / BLOCK_S)
            self.prepare_audio()
            self.player.play_blocks(signal_blocks(shape, count),
                                    shape.rate, self.output.currentData())
            self.taken, self.elapsed = [], 0.0
            self.monitor.hide()
            self.live_bar.reset_zoom()
            self.live_map.note.setText("Recording the test signal (the counter is not mapped yet)")
            self.live_map.show()
            self.began = time.monotonic()
            self.ticker.start()
            self.mark.setEnabled(True)
        except Exception as e:
            self.error(str(e))

    def tick(self):
        self.elapsed = max(0.0, time.monotonic() - self.began - self.player.latency)
        self.live_bar.show_live(0, self.elapsed, {}, sorted(m["time"] for m in self.taken)
                                or self.times)
        sector = sector_at(self.elapsed)
        sector = "leader tone" if sector is None else sector
        self.status.setText(f"Recording. Index {sector}, signal time {clock(int(self.elapsed))}.\n"
                            "Press Stop when the tape ends. Mark the counter around the middle."
                            + self.reminder(self.elapsed))

    def open_wav(self):
        path = QFileDialog.getOpenFileName(self, "Recorded test signal", "", "WAV (*.wav)")[0]
        if path:
            self.read(path)

    def read(self, wav):
        try:
            self._start_value()
        except ValueError:
            return self.error("Enter the start counter as a number.")
        try:
            self.times = self.marker_times()
        except ValueError as e:
            return self.error(str(e))
        if not self.label.text().strip():
            return self.error("Give the tape a label first.")
        self.stop()
        self.live_bar.reset_zoom()
        self.live_map.note.setText("Reading the test signal back")
        self.set_reading(True)
        self.status.setText("Waiting for the test signal…")
        self.reader = ReadWorker(wav, self.input.currentData())
        if self.remap:
            d = self.library.tapes[self.remap[0]].d
            self.reader.ignore = {d.get("signal")}
        self.mark.setEnabled(not wav)
        self.reader.status.connect(self.status.setText)
        self.reader.partial.connect(self.show_live)
        self.reader.monitor.connect(self.monitor.show_status)
        self.monitor.clear()
        self.monitor.show()
        self.show_live(0.0, {c: [] for c in CHANNELS})
        self.live_map.show()
        self.reader.result.connect(self.ask_end)
        self.reader.failed.connect(self.error)
        self.reader.finished.connect(lambda: self.set_reading(False))
        self.reader.finished.connect(lambda: self.mark.setEnabled(False))
        self.reader.start()

    def set_reading(self, reading):
        for w in (self.listen, self.from_wav, self.generate, self.play):
            w.setEnabled(not reading)

    def show_live(self, read, bad):
        marks = sorted([m["time"] for m in self.taken] or self.times)
        self.live_bar.show_live(0, read, bad, marks)     # the scale grows with what is read
        if self.reminder(read):
            self.status.setText(self.status.text() + self.reminder(read))

    def ask_end(self, duration, bad):
        if self.remap:
            try:
                key = self.remap[0]
                lost = self.library.remap(*self.remap, bad)
            except (KeyError, ValueError) as e:
                return self.error(str(e))
            self.end_remap(f"Range merged into {key}. Recordings and counter markers are kept.")
            self.live_map.hide()
            self.overwritten.emit(lost)
            self.refresh(key)
            return self.changed.emit()
        start = self._start_value()
        self.show_live(duration, bad)
        preset = [m for m in self.taken if m["time"] < duration]
        preset += [{"time": t} for t in self.times
                   if t < duration and all(abs(t - m["time"]) > 10 for m in preset)]
        preset = sorted(preset[:MAX_MARKERS], key=lambda m: m["time"])
        dialog = MarkerDialog(self, "Test signal ended", preset, start)
        damaged = "; ".join(f"{c}: {len(bad[c])} damaged area(s), "
                            f"{sum(b - a for a, b in bad[c]):.1f} s" for c in CHANNELS)
        self.status.setText(f"Read {clock(duration)} of tape. {damaged}.\n{errors_text(bad)}\n"
                            f"Raw capacity of this side: {side_capacity(duration, bad)}.")
        while dialog.exec() == QDialog.Accepted:
            try:
                try:
                    end = float(dialog.end.text().strip().replace(",", "."))
                except ValueError:
                    raise ValueError("Enter the end counter as a number: the reading on the "
                                     "deck where the signal stopped.") from None
                if self.finish_map(start, end, dialog.markers(), duration, bad) is False:
                    continue
                return
            except ValueError as e:
                self.error(str(e))

    def finish_map(self, start, end, markers, duration, bad):
        k = 0 if self.counter_type.currentIndex() == 1 else default_curvature(duration)
        if end <= start:
            raise ValueError("The end counter must be greater than the start counter")
        # check the markers before asking to replace anything
        Tape(dict(start=start, end=end, k=k, duration=duration)).set_markers(markers)
        if k and not any(m["time"] is not None and m["counter"] is not None
                         and 0 < m["time"] < duration for m in markers) and QMessageBox.question(
                self, "No mid-tape reading", "Without a reading from the middle of the tape, "
                "counter positions are only a rough estimate. Save the map anyway?") != QMessageBox.Yes:
            return False
        label, side = self.label.text().strip(), self.side.text().strip()
        old = self.library.tapes.get(f"{label} / {side}")
        if old and "acms" in old.d and not old.d["usage"] and QMessageBox.question(
                self, "Another pass", "This side is already mapped. Add this reading as another "
                "pass? (No replaces the map and its history.)") == QMessageBox.Yes:
            tape = self.library.add_pass(old.key, start, bad)     # end and markers are kept
            self.live_map.hide()
            self.taken = []
            self.refresh(tape.key)
            self.changed.emit()
            return
        if old and old.d["usage"] and QMessageBox.question(
                self, "Replace map", "This side already lists recordings. Replace the map and "
                "forget them?") != QMessageBox.Yes:
            return
        tape = self.library.add_map(label, side, start, end, k, duration, bad, markers,
                                    signal=self.reader and self.reader.map_id)
        self.live_map.hide()
        self.taken = []
        self.refresh(tape.key)
        self.changed.emit()

    def edit_markers(self):
        sides = self.selected()
        if len(sides) != 1:
            return self.status.setText("Select one side in the list to edit its markers.")
        tape = sides[0]
        dialog = MarkerDialog(self, f"Markers: {tape.key}", tape.d.get("markers", []))
        while dialog.exec() == QDialog.Accepted:
            try:
                tape.set_markers(dialog.markers())
            except ValueError as e:
                self.error(str(e))
                continue
            self.library.save()
            self.refresh(tape.key)
            self.changed.emit()
            return

    def convert_counter(self):
        sides = self.selected()
        if not sides:
            return
        names = ["Reel counter", "Time counter (linear)"]
        first = sides[0].d
        current = 0 if first.get("preset_k", first["k"]) else 1
        what = ", ".join(t.key for t in sides)
        name, ok = QInputDialog.getItem(self, "Counter type", f"Counter type for {what}:",
                                        names, current, False)
        if not ok:
            return
        if any(t.d["usage"] for t in sides) and QMessageBox.question(
                self, "Counter type", "This tape lists recordings. Their positions were worked out "
                "with the old counter type and will not be corrected. Convert anyway?"
                ) != QMessageBox.Yes:
            return
        before = [dict(t.d) for t in sides]
        try:
            for tape in sides:
                d = tape.d
                preset = d.get("preset_k", d["k"]) or default_curvature(d["duration"])
                tape.set_counter_type(preset if name == names[0] else 0)
        except ValueError as e:
            for tape, old in zip(sides, before):
                tape.d.clear()
                tape.d.update(old)
            return self.error(str(e))
        self.library.save()
        self.refresh()
        self.changed.emit()
        self.status.setText(f"{what} now uses: {name}.")

    def refresh(self, select=None):
        """select: a side key ("label / side") or a tape label."""
        select = select or self._current()
        self.tapes.blockSignals(True)
        self.tapes.clear()
        chosen = None
        for label, sides in cassettes(self.library).items():
            whole = QTreeWidgetItem(self.tapes, [f"{label}  ({tape_summary(sides)[3]})"])
            whole.setData(0, Qt.UserRole, label)
            whole.setExpanded(True)
            chosen = whole if select == label else chosen
            for tape in sides:
                item = QTreeWidgetItem(whole, [f"Side {tape.d['side']}"])
                item.setData(0, Qt.UserRole, tape.key)
                chosen = item if select == tape.key else chosen
        self.tapes.setCurrentItem(chosen or self.tapes.topLevelItem(0))
        self.tapes.blockSignals(False)
        self.show_selected()

    def _current(self):
        item = self.tapes.currentItem()
        return item.data(0, Qt.UserRole) if item else None

    def selected(self):
        """The sides covered by the selection: one side, or a whole tape."""
        key = self._current()
        if key in self.library.tapes:
            return [self.library.tapes[key]]
        return cassettes(self.library).get(key, [])

    def show_selected(self):
        sides = self.selected()
        self.map_bar.show_tape(sides[0] if sides else None)
        self.map_bar2.show_tape(sides[1] if len(sides) > 1 else None)
        self.map_bar2.setVisible(len(sides) > 1)
        self.heat.show_tape(sides[0] if sides else None)
        self.heat2.show_tape(sides[1] if len(sides) > 1 else None)
        if not sides:
            return self.info.setText("No tape mapped yet.")
        lines = []
        for tape in sides:
            for channel in CHANNELS:
                total, used, free = tape.space(0, channel)
                areas = tape.d["bad"][channel]
                bad = f"{len(areas)} area(s), {sum(b - a for a, b in areas):.1f} s" \
                    if areas else "none"
                lines.append(f"Side {tape.d['side']} {channel}: total {clock(total)}, "
                             f"used {clock(used)}, free {clock(free)} (before safety margins). "
                             f"Damaged: {bad}")
            lines.append(errors_text(tape.d["bad"], tape.d.get("crc", {})).replace("Errors", f"Side {tape.d['side']} errors"))
            if tape.d.get("use_crc"):
                lines.append(f"Side {tape.d['side']}: bad CRC areas are allowed for writing.")
            files = "; ".join(f"{u['name']} @ {tape.counter_at(u['start']):.0f}"
                              for u in tape.d["usage"] if tape.stretches(u)) or "empty"
            lines.append(f"Side {tape.d['side']} recordings: {files}")
            if "acms" in tape.d:
                lines.append(f"Side {tape.d['side']} quality: "
                             f"{acms.summary(tape.d['acms']['passes'])}")
            if tape.d.get("nc"):
                lines.append(f"Side {tape.d['side']} is a noise cancelling map.")
            lines.append(f"Side {tape.d['side']} raw capacity: "
                         f"{raw_capacity(tape.space(0)[0], tape.stereo_space(0)[0])}")
            marks = "; ".join(f"{n}. {name or 'marker'} at {clock(t)} = {counter:.0f}"
                              for n, (t, counter, name, _) in enumerate(tape.markers(), 1))
            if marks:
                lines.append(f"Side {tape.d['side']} markers: {marks}")
        if len(sides) > 1:
            total, used, free, _ = tape_summary(sides)
            lines.append(f"Whole tape: total {clock(total)}, used {clock(used)}, "
                         f"free {clock(free)}")
            stereo = sum(tape.stereo_space(0)[0] for tape in sides)
            lines.append(f"Whole tape raw capacity: {raw_capacity(total, stereo)}")
        self.info.setText("\n".join(lines))
        # the scrolled page does not allow for wrapped lines by itself
        self.info.setMinimumHeight(self.info.fontMetrics().lineSpacing() * (len(lines) + 2))

    def modify(self, action):
        sides = self.selected()
        if not sides:
            return
        what = ", ".join(t.key for t in sides)
        if QMessageBox.question(self, "Tape map", f"{action.title()} {what}?") != QMessageBox.Yes:
            return
        for tape in sides:
            if action == "delete":
                del self.library.tapes[tape.key]
            else:
                tape.d["usage"] = []
        self.library.save()
        self.refresh()
        self.changed.emit()

    def stop(self):
        for delay in (self.play_delay, self.listen_delay):
            delay.cancel()
        if self.ticker.isActive():
            self.ticker.stop()
            self.mark.setEnabled(False)
            self.status.setText(f"Recorded {clock(self.elapsed)}. Rewind to the start counter, "
                                "then read it back.")
        self.player.stop()
        if self.reader and self.reader.isRunning():
            self.reader.stopping = True     # still produces a map of what was heard

    def error(self, message):
        self.status.setText(message)
        QMessageBox.critical(self, "Tape mapping", message)
