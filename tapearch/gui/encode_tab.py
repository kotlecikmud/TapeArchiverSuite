import hashlib
import math
import os
import time

from PySide6.QtCore import QThread, QTimer, Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout,
                               QLabel, QLineEdit, QListWidget, QMessageBox, QProgressBar,
                               QPushButton, QScrollArea, QSpinBox, QVBoxLayout, QWidget)

from ..container import COMPRESSIONS, T_DATA, T_PARITY, ArchiveFile, collect
from ..index import files_from_timeline
from ..player import Player
from ..tapemap import capacity_bytes
from ..progress import KINDS, Playback, clock, load_timeline, save_timeline
from ..modulator import WaveShape, duration, layout_parts, protect, write_wav
from ..profiles import CLOCK, STEREO
from .widgets import ChunkMap, Countdown, PathRow, TapeBar, chosen_profile, mode_box, profile_box


class EncodeWorker(QThread):
    progress = Signal(int)
    done = Signal(object, str)      # list of catalog entries, or None + error
    parts = Signal(list)            # paths of the WAV files written

    def __init__(self, *args):
        super().__init__()
        self.args = args

    def run(self):
        (paths, out, profile, mode, shape, compression, chunk, passes, tape,
         max_minutes, percent, deadzone, chosen) = self.args
        try:
            sources, skipped = collect(paths)
            base, ext = os.path.splitext(os.path.abspath(out))
            for p in map(os.path.abspath, paths):
                if os.path.isdir(p) and os.path.commonpath([p, base]) == p:
                    raise ValueError("Save the WAV outside the folder being archived")
            files = [ArchiveFile.from_path(p, compression, chunk, name) for p, name in sources]
            if not files:
                raise ValueError("Nothing to archive")
            # lets the decoder notice a file that was lost completely
            key = hashlib.sha256("".join(f"{f.file_id}" for f in files).encode()).hexdigest()[:8]
            for i, f in enumerate(files):
                f.meta.update(set=[key, i, len(files)], o=mode, r=passes)
            protect(files, profile, mode, percent, deadzone)
            timelines = []
            start, avoid = 0.0, ()
            if chosen:                  # (Tape, start position, margin)
                mapped, start, margin = chosen
                avoid, max_minutes = mapped.avoid(margin), 0
            plan = layout_parts(files, profile, mode, shape, passes, max_minutes, deadzone,
                                timelines, start, avoid)
            if chosen:
                seconds = timelines[0]["duration"]
                if start + seconds > mapped.d["duration"]:
                    raise ValueError(f"Does not fit: needs {clock(seconds)}, only "
                                     f"{clock(mapped.d['duration'] - start)} of tape after "
                                     "this counter (damaged areas included)")
                clash = mapped.overlapping(start, start + seconds)
                if clash:
                    raise ValueError(f"Would overwrite '{clash[0]['name']}'. Press 'Next free' "
                                     "or forget old recordings in Tape maps.")
                timelines[0]["tape"] = {"key": mapped.key, "start": start,
                                        "end": start + seconds,
                                        "name": ", ".join(f.meta["n"] for f in files[:3]),
                                        "mode": mode, "baud": round(profile.baud)}
            base, ext = os.path.splitext(out)
            ext = ext or ".wav"
            names = [f"{base}{ext}"] if len(plan) == 1 else \
                [f"{base}_part{i + 1}of{len(plan)}{ext}" for i in range(len(plan))]
            if set(map(os.path.abspath, names)) & {p for p, _ in sources}:
                raise ValueError("The output WAV would overwrite an input file")
            times = [duration(tracks, profile) for tracks, _ in plan]
            total, done = sum(times), 0.0
            for path, (tracks, _), seconds in zip(names, plan, times):
                write_wav(path, tracks, profile, shape,
                          lambda f: self.progress.emit(int((done + f * seconds) / total * 100)))
                save_timeline(path, timelines[names.index(path)])
                done += seconds
            entries = []
            for f in files:
                if f.meta.get("d"):
                    continue
                mine = [(n, t) for n, t, (_, inside) in zip(names, times, plan)
                        if f.meta["n"] in inside]
                entries.append(dict(tape, name=f.meta["n"], size=f.meta["s"], sha256=f.meta["h"],
                                    mode=mode, baud=round(profile.baud),
                                    seconds=round(sum(t for _, t in mine)),
                                    wav="; ".join(n for n, _ in mine)))
            size = sum(f.meta["s"] for f in files)
            packed = sum(f.meta["z"] for f in files)
            count = sum(not f.meta.get("d") for f in files)
            summary = (f"{count} file(s), {size} → {packed} B, "
                       f"{sum(len(f.chunks) for f in files)} chunks + "
                       f"{sum(len(f.parity) for f in files)} parity")
            if skipped:
                summary += f". Skipped {skipped} symbolic link(s)"
            self.progress.emit(100)
            self.parts.emit(names)
            self.done.emit(entries, f"{summary}. {len(names)} WAV file(s), "
                                    f"tape time {total / 60:.1f} min.")
        except Exception as e:
            self.done.emit(None, str(e))


def _spin(value, low, high, step=0.05):
    box = QDoubleSpinBox()
    box.setRange(low, high)
    box.setSingleStep(step)
    box.setValue(value)
    return box


class EncodeTab(QWidget):
    written = Signal(list)
    used = Signal()

    def __init__(self, library):
        super().__init__()
        self.library, self.player = library, Player()
        self.tape_map = QComboBox()
        self.margin = _spin(3, 0, 30, 0.5)
        self.unmapped = QCheckBox("Allow writing without a tape map (plain WAV export)")
        self.next_free = QPushButton("Next free")
        self.tape_bar, self.space = TapeBar(), QLabel()
        self.space.setWordWrap(True)
        self.worker = None
        self.files = QListWidget()
        add, remove = QPushButton("Add files…"), QPushButton("Remove selected")
        folder = QPushButton("Add folder…")
        folder.clicked.connect(self.add_folder)
        add.clicked.connect(self.add_files)
        remove.clicked.connect(lambda: [self.files.takeItem(self.files.row(i))
                                        for i in self.files.selectedItems()])
        buttons = QHBoxLayout()
        for b in (add, folder, remove):
            buttons.addWidget(b)
        buttons.addStretch()

        self.mode, self.profile = mode_box(), profile_box()
        self.custom = _spin(1200, 300, 6000, 100)
        self.compression = QComboBox()
        self.compression.addItems(COMPRESSIONS)
        self.chunk, self.passes = QSpinBox(), QSpinBox()
        self.chunk.setRange(64, 4096)
        self.chunk.setValue(256)
        self.passes.setRange(1, 3)
        self.rate = QComboBox()
        self.rate.addItems(["48000", "44100", "96000"])
        self.level, self.spike = _spin(0.8, 0.05, 1.0), _spin(0.35, 0.0, 0.8)
        self.decay, self.leader = _spin(0.25, 0.02, 2.0), _spin(4, 0.5, 30, 0.5)
        self.tape, self.side, self.counter = QLineEdit(), QLineEdit("A"), QLineEdit()
        self.out = PathRow("save", os.path.join(os.path.expanduser("~"), "tape.wav"))
        self.max_minutes = _spin(45, 0, 180, 1)
        self.parity, self.deadzone = QSpinBox(), QSpinBox()
        self.parity.setRange(0, 100)
        self.parity.setValue(20)
        self.deadzone.setRange(0, 10000)
        self.deadzone.setSingleStep(100)
        self.deadzone.setValue(1300)
        self.part = QComboBox()
        self.out.edit.textChanged.connect(self.part.clear)     # parts belong to the old name
        self.countdown = QCheckBox("5 s countdown before playing")

        counter_row = QHBoxLayout()
        counter_row.addWidget(self.counter, 1)
        counter_row.addWidget(self.next_free)
        form = QFormLayout()
        for label, widget in [
                ("Channel mode", self.mode), ("Speed", self.profile),
                ("Custom space tone (Hz)", self.custom), ("Compression", self.compression),
                ("Chunk size (bytes)", self.chunk), ("Passes (repeat data)", self.passes),
                ("Error correction (% parity)", self.parity),
                ("Dead zone to survive (ms)", self.deadzone),
                ("Max minutes per WAV (unmapped only, 0 = off)", self.max_minutes),
                ("Sample rate", self.rate), ("Output level", self.level),
                ("Edge spike amount", self.spike), ("Spike decay", self.decay),
                ("Leader (s)", self.leader), ("Label (unmapped only)", self.tape), ("Side (unmapped only)", self.side),
                ("Tape map", self.tape_map), ("Start counter", counter_row),
                ("Safety margin around damage (s)", self.margin), ("", self.tape_bar),
                ("", self.space), ("", self.unmapped), ("Output WAV", self.out), ("Part to play", self.part),
                ("", self.countdown)]:
            form.addRow(label, widget)

        self.go = QPushButton("Generate WAV")
        self.go.clicked.connect(self.encode)
        play, stop = QPushButton("▶ Play to tape"), QPushButton("■ Stop")
        self.delay = Countdown(play)
        self.delay.finished.connect(self.play)
        play.clicked.connect(lambda: self.delay.start(self.countdown.isChecked()))
        stop.clicked.connect(self.stop)
        actions = QHBoxLayout()
        for b in (self.go, play, stop):
            actions.addWidget(b)
        self.device = QComboBox()
        actions.addWidget(self.device, 1)
        self.progress = QProgressBar()
        self.status = QLabel()
        self.status.setWordWrap(True)

        lay = QVBoxLayout(self)
        lay.addWidget(self.files)
        lay.addLayout(buttons)
        lay.addLayout(form)
        lay.addLayout(actions)
        lay.addWidget(self.progress)
        lay.addWidget(self.status)

        box = QGroupBox("Being written to tape")
        self.now = QLabel("Not playing")
        self.now.setWordWrap(True)
        self.part_bar, self.file_bar = QProgressBar(), QProgressBar()
        self.chunk_map = ChunkMap()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.chunk_map)
        scroll.setFixedHeight(90)
        inner = QVBoxLayout(box)
        for w in (self.now, self.part_bar, self.file_bar, scroll):
            inner.addWidget(w)
        lay.addWidget(box)
        self.ticker = QTimer(self)
        self.ticker.setInterval(100)
        self.ticker.timeout.connect(self.tick)
        self.load_devices()
        self.refresh_tapes()
        self.next_free.clicked.connect(self.fill_next_free)
        self.tape_map.currentTextChanged.connect(lambda _: self.show_space())
        self.counter.textChanged.connect(lambda _: self.show_space())
        for box in (self.margin, self.parity, self.chunk):
            box.valueChanged.connect(lambda _: self.show_space())
        for box in (self.mode, self.profile):
            box.currentIndexChanged.connect(lambda _: self.show_space())

    def refresh_tapes(self):
        current = self.tape_map.currentText()
        self.tape_map.clear()
        self.tape_map.addItems(sorted(self.library.tapes))
        if current in self.library.tapes:
            self.tape_map.setCurrentText(current)
        self.show_space()

    def selected_tape(self):
        return self.library.tapes.get(self.tape_map.currentText())

    def counter_value(self):
        return float(self.counter.text().replace(",", "."))

    def fill_next_free(self):
        tape = self.selected_tape()
        if not tape:
            return
        t = tape.next_free(self.margin.value())
        if t is None:
            return self.status.setText("No free space left after the last recording.")
        # round up so the text never points back into the previous recording
        self.counter.setText(f"{math.ceil(tape.counter_at(t) * 10) / 10:g}")

    def show_space(self):
        tape = self.selected_tape()
        if not tape:
            self.tape_bar.show_tape(None)
            return self.space.setText("No mapped tape. Map one on the 'Tape maps' tab.")
        margin = self.margin.value()
        total, used, free = tape.space(margin)
        try:
            marker = tape.time_at(self.counter_value())
        except ValueError:
            marker = None
        self.tape_bar.show_tape(tape, margin, marker)
        profile = chosen_profile(self.profile, self.custom.value())
        size = capacity_bytes(free, profile.baud, self.mode.currentData() == STEREO,
                              self.chunk.value(), self.parity.value())
        self.space.setText(f"Total {clock(total)}, used {clock(used)}, free {clock(free)} "
                           f"(about {size / 1000:.0f} kB after compression)")

    def load_devices(self):
        try:
            import sounddevice as sd
            self.device.addItem("Default output", None)
            for i, d in enumerate(sd.query_devices()):
                if d["max_output_channels"] > 0:
                    self.device.addItem(d["name"], i)
        except Exception as e:      # PortAudio missing: file encoding still works
            self.device.addItem(f"Audio unavailable: {e}", None)

    def add_files(self):
        self.files.addItems(QFileDialog.getOpenFileNames(self, "Files to archive")[0])

    def add_folder(self):
        path = QFileDialog.getExistingDirectory(self, "Folder to archive")
        if path:
            self.files.addItem(path)

    def encode(self):
        paths = [self.files.item(i).text() for i in range(self.files.count())]
        if not paths or not self.out.text():
            return QMessageBox.warning(self, "Encode", "Add files or folders and choose an output WAV.")
        shape = WaveShape(int(self.rate.currentText()), self.level.value(), self.spike.value(),
                          self.decay.value(), self.leader.value())
        tape = {"tape": self.tape.text(), "side": self.side.text(), "counter": self.counter.text()}
        mode = self.mode.currentData()
        chosen, mapped = None, self.selected_tape()
        if not self.unmapped.isChecked():
            if not mapped:
                return QMessageBox.warning(self, "Encode", "Map the tape first (Tape maps tab).")
            try:
                chosen = (mapped, mapped.time_at(self.counter_value()), self.margin.value())
            except ValueError as e:
                return QMessageBox.warning(self, "Start counter", str(e))
            tape["tape"], tape["side"] = mapped.d["label"], mapped.d["side"]
        self.stop()
        self.worker = EncodeWorker(paths, self.out.text(),
                                   chosen_profile(self.profile, self.custom.value()), mode, shape,
                                   self.compression.currentText(), self.chunk.value(),
                                   self.passes.value(), tape, self.max_minutes.value(),
                                   self.parity.value(), self.deadzone.value(), chosen)
        self.worker.parts.connect(self.set_parts)
        self.worker.progress.connect(self.progress.setValue)
        self.worker.done.connect(self.finished)
        self.go.setEnabled(False)
        self.status.setText("Compressing and generating…")
        self.worker.start()

    def set_parts(self, paths):
        self.part.clear()
        for path in paths:
            self.part.addItem(os.path.basename(path), path)

    def finished(self, entries, message):
        self.go.setEnabled(True)
        self.status.setText(message)
        if entries is None:
            QMessageBox.critical(self, "Encoding failed", message)
        else:
            if self.mode.currentData() == CLOCK:
                self.status.setText(message + " Record both channels.")
            self.written.emit(entries)

    def play(self):
        try:
            self.stop_playback()
            path = self.part.currentData() or self.out.text()
            seconds = self.player.play(path, self.device.currentData())
            self.begin_progress(path, seconds, self.player.latency)
            self.status.setText("Playing. Start the deck recording before the leader ends.")
        except Exception as e:
            QMessageBox.critical(self, "Playback", str(e))

    def record_usage(self, path, seconds):
        """After playback: note on the tape map which stretch now holds data."""
        timeline = load_timeline(path, seconds) or {}
        info = timeline.get("tape")
        if info and info["key"] in self.library.tapes and QMessageBox.question(
                self, "Tape map", f"Was it recorded? Mark this space on {info['key']} as used.") \
                == QMessageBox.Yes:
            self.library.add_usage(info["key"], info["start"], info["end"], info["name"],
                                   files_from_timeline(timeline))
            self.show_space()
            self.used.emit()

    def stop(self):
        self.delay.cancel()
        if self.ticker.isActive():
            self.now.setText("Stopped")
        self.stop_playback()

    def stop_playback(self):
        self.ticker.stop()
        self.player.stop()

    def begin_progress(self, path, seconds, latency):
        self.playing_path = path
        paths = [self.part.itemData(i) for i in range(self.part.count())]
        if path not in paths:
            paths = [path]
        index = paths.index(path)
        timelines = [load_timeline(p, seconds if p == path else None) for p in paths]
        self.playback = Playback(timelines, index) if timelines[index] else None
        self.playing = (index, len(paths), seconds)
        self.started = time.monotonic() + latency
        self.chunk_map.set_state(0, set(), set(), -1)
        self.file_bar.setValue(0)
        self.ticker.start()

    def tick(self):
        index, count, seconds = self.playing
        t = max(0.0, time.monotonic() - self.started)
        self.part_bar.setValue(int(min(t / seconds, 1) * 100))
        self.part_bar.setFormat(f"Part {index + 1}/{count}  {clock(int(min(t, seconds)))} / "
                                f"{clock(seconds)}  ({clock(seconds - t)} left)  %p%")
        if t >= seconds:
            self.ticker.stop()
            self.now.setText("Part finished.")
            if index + 1 < self.part.count():
                self.part.setCurrentIndex(index + 1)
                self.now.setText("Part finished. The next part is selected.")
            self.player.stop()
            self.record_usage(self.playing_path, seconds)
            return
        if not self.playback:
            self.now.setText("Playing (no timeline file, so no chunk details)")
            return
        s = self.playback.at(t)
        if not s["file"]:
            self.now.setText(f"Leader tone. All parts: {clock(s['all_left'])} left")
            return
        info = s["file"]
        counts = {T_DATA: info["chunks"], T_PARITY: info["parity"]}
        doing = ", ".join(
            f"{'LR'[ch]}: {KINDS[kind]}" + (f" {i + 1}/{counts[kind]}" if kind in counts else "")
            for ch, kind, i in s["writing"]) or "carrier tone (gap between chunks or damaged area)"
        self.now.setText(f"{info['name']}  (file {info['number']} of {info['of']}, "
                         f"{info['size']} bytes)\nWriting {doing}\n"
                         f"All parts: {clock(s['all_left'])} left")
        self.file_bar.setValue(int(s["fraction"] * 100))
        self.file_bar.setFormat(f"File %p%  ({clock(s['file_left'])} left)")
        latest = next((i for _, kind, i in s["writing"] if kind == T_DATA), -1)
        self.chunk_map.set_state(info["chunks"], s["written"], set(), latest)
