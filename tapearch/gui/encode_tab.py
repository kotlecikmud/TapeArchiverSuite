import copy
import hashlib
import math
import os
import time

from PySide6.QtCore import QThread, QTimer, Signal
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout,
                               QInputDialog,
                               QLabel, QLineEdit, QListWidget, QMessageBox, QProgressBar,
                               QPushButton, QSpinBox, QVBoxLayout, QWidget)

from ..container import COMPRESSIONS, T_DATA, T_PARITY, ArchiveFile, collect
from ..index import files_from_timeline
from .. import jobfile
from ..layout import lanes, record, unpack
from ..planner import (GUARD, Planner, chosen_slot, free_slots, partial_text, plan_text, shortage_text,
                       stop_limit, stop_text)
from ..player import Player
from ..tapemap import capacity_bytes
from ..progress import KINDS, Playback, clock, load_timeline, save_timeline
from ..modulator import WaveShape, auto_edges, chunk_choices, duration, layout_parts, protect, write_wav
from ..profiles import CANCEL, STEREO
from .widgets import (KIND_COLORS, ChunkMapPanel, Countdown, MapView, PathRow, TapeBar, chosen_profile, baud_box, tones_text,
                      mode_box, profile_box)


class Job:
    """Prepared files and the layout chosen for them; written by a second worker run."""

    def __init__(self, **values):
        self.__dict__.update(values)


class EncodeWorker(QThread):
    progress = Signal(int)
    done = Signal(object, str)      # list of catalog entries, or None + error
    parts = Signal(list)            # paths of the WAV files written
    proposal = Signal(object, str)  # Job that needs a yes, and its description

    def __init__(self, *args, job=None):
        super().__init__()
        self.args, self.job = args, job

    def run(self):
        try:
            if self.job and self.job.planner:
                self.write(self.job)
            elif self.job:
                self.layout_on_tape(self.job, [self.job.files])
            else:
                self.prepare()
        except Exception as e:
            self.done.emit(None, str(e))

    def prepare(self):
        (paths, out, profile, mode, shape, compression, chunk, passes, tape,
         max_minutes, percent, chosen, *extra) = self.args
        place = extra[0] if extra else False
        parity_end, scatter = place is True, place == "random"
        solid = len(extra) > 1 and extra[1]
        shuffle = len(extra) > 2 and extra[2]
        listing = extra[3] if len(extra) > 3 else True
        sources, skipped = collect(paths)
        base, ext = os.path.splitext(os.path.abspath(out))
        for p in map(os.path.abspath, paths):
            if os.path.isdir(p) and os.path.commonpath([p, base]) == p:
                raise ValueError("Save the WAV outside the folder being archived")
        if solid and len(sources) > 1:
            files = [ArchiveFile.solid(sources, compression, chunk)]
        else:
            files = [ArchiveFile.from_path(p, compression, chunk, name) for p, name in sources]
        if not files:
            raise ValueError("Nothing to archive")
        # lets the decoder notice a file that was lost completely
        key = hashlib.sha256("".join(f"{f.file_id}" for f in files).encode()).hexdigest()[:8]
        for i, f in enumerate(files):
            f.meta.update(set=[key, i, len(files)], o=mode, r=passes)
            if scatter or shuffle:
                # what a chunk's number no longer says about progress: 1 parity, 2 data too
                f.meta["x"] = 2 if shuffle else 1
        job = Job(sources=sources, skipped=skipped, out=out, profile=profile,
                  mode=mode, shape=shape, tape=tape, chosen=chosen, planner=None, plan=None,
                  max_minutes=max_minutes, passes=passes, percent=percent,
                  parity_end=parity_end, scatter=scatter, shuffle=shuffle, listing=listing,
                  saved=None, saved_path=None)
        choices = chunk_choices(files, profile, mode, shape, passes, percent)

        if not chosen:
            def length(files):
                try:
                    timelines = []
                    layout_parts(files, profile, mode, shape, passes, max_minutes,
                                 timelines, dry=True, parity_end=parity_end,
                                 scatter=scatter, shuffle=shuffle,
                                 listing=listing)
                except ValueError:          # a chunk too long for the maximum per WAV
                    return math.inf, math.inf
                return len(timelines), sum(t["duration"] for t in timelines)

            job.files = min(choices, key=length)
            protect(job.files, profile, mode, percent)
            return self.write(job)
        self.layout_on_tape(job, choices)

    def layout_on_tape(self, job, choices):
        """Plan on the mapped tapes; job.saved: the rest of an earlier, partly written job."""
        profile, mode, shape, chosen = job.profile, job.mode, job.shape, job.chosen
        tapes, margin, guard = chosen["tapes"], chosen["margin"], chosen["guard"]
        stereo = mode == STEREO
        first = None
        if chosen["counter"] is not None:
            first = chosen_slot(tapes[chosen["key"]], chosen["counter"], margin, stereo, guard)
        slots = free_slots(tapes, margin, stereo, guard) if chosen["auto"] else None
        best = None
        for files in choices:
            planner = Planner(files, profile, mode, shape, job.passes, job.parity_end,
                              job.scatter, job.shuffle, job.listing,
                              job.saved and job.saved["cursor"])
            plan = planner.best(slots, chosen["key"], first) if chosen["auto"] \
                else planner.measure([first])
            rank = (not plan.complete, plan.extra_seconds,
                    len(plan.slots), sum(plan.seconds))
            if best is None or rank < best[0]:
                best = rank, files, planner, plan
        _, job.files, job.planner, job.plan = best
        files = job.files
        if not job.saved:
            protect(files, profile, mode, job.percent)      # now with the real parity
        if not job.plan.slots:
            return self.done.emit(None, shortage_text(job.plan, files))
        if job.plan.complete and first and job.plan.slots == [first]:
            return self.write(job)          # what was asked for: no question needed
        count = len(job.plan.slots)
        head = ("The files do not fit at the chosen place. Proposed layout" if first else
                "Proposed layout")
        rest = "" if job.plan.complete else "\n\n" + partial_text(job.plan)
        if rest and not chosen["auto"]:
            rest += " Automatic planning, now off, would also use other free space."
        self.proposal.emit(job, f"{head}: {count} recording(s), each with its own WAV.\n\n"
                                f"{plan_text(job.plan, tapes)}{rest}")

    def write(self, job):
        files, profile, mode, shape = job.files, job.profile, job.mode, job.shape
        if job.plan:
            built = job.planner.build(job.plan)
            tracks_list = [tracks for _, tracks in built]
            inside = [part.names for part, _ in built]
            timelines = [part.timeline(files) for part, _ in built]
        else:
            timelines = []
            plan = layout_parts(files, profile, mode, shape, job.passes, job.max_minutes,
                                timelines, parity_end=job.parity_end,
                                scatter=job.scatter, shuffle=job.shuffle,
                                listing=job.listing)
            tracks_list = [tracks for tracks, _ in plan]
            inside = [names for _, names in plan]
        count = len(tracks_list)
        base, ext = os.path.splitext(job.out)
        ext = ext or ".wav"
        left = job.planner.left if job.plan else None
        session = job.saved["session"] + 1 if job.saved else 1
        if session > 1:
            base += f"_cont{session}"       # never over an earlier session's WAVs
        names = [f"{base}{ext}"] if count == 1 else \
            [f"{base}_part{i + 1}of{count}{ext}" for i in range(count)]
        if set(map(os.path.abspath, names)) & {p for p, _ in job.sources}:
            raise ValueError("The output WAV would overwrite an input file")

        # which recordings hold each file, so the index can say where the rest is
        where = []
        if job.plan:
            tapes = job.chosen["tapes"]
            for slot, timeline in zip(job.plan.slots, timelines):
                tape = tapes[slot.key]
                end = slot.start + timeline["duration"]
                timeline["tape"] = {"key": slot.key, "start": slot.start, "end": end,
                                    "name": ", ".join(f["name"] for f in
                                                      list(timeline["files"].values())[:3]),
                                    "mode": mode, "baud": round(profile.baud)}
                where.append(f"{slot.key} @ {slot.counter:g}")
        rest = left["rest"] if left else set()
        for fid in range(len(files)):
            holding = [n for n, t in enumerate(timelines) if str(fid) in t["files"]]
            if holding and (job.saved or fid in rest):
                places = ", ".join(where[n] for n in holding)
                text = f"split over sessions: here {places}" \
                    + (", rest not yet written" if fid in rest else "")
                for n in holding:
                    timelines[n]["files"][str(fid)]["split"] = text
            elif len(holding) > 1:
                places = ", ".join(where[n] if where else os.path.basename(names[n])
                                   for n in holding)
                for number, n in enumerate(holding, 1):
                    timelines[n]["files"][str(fid)]["split"] = \
                        f"part {number}/{len(holding)} (all: {places})"

        times = [duration(tracks, profile) for tracks in tracks_list]
        total, done = sum(times), 0.0
        for path, tracks, seconds, timeline in zip(names, tracks_list, times, timelines):
            write_wav(path, tracks, profile, shape,
                      lambda f: self.progress.emit(int((done + f * seconds) / total * 100)))
            save_timeline(path, timeline)
            done += seconds

        entries = []
        for fid, f in enumerate(files):
            if f.meta.get("d"):
                continue
            holding = [n for n, part in enumerate(inside) if f.meta["n"] in part]
            if not holding:
                continue                    # written in another session
            tape = dict(job.tape)
            if job.plan:
                slot = job.plan.slots[holding[0]]
                mapped = job.chosen["tapes"][slot.key]
                tape.update(tape=mapped.d["label"], side=mapped.d["side"],
                            counter=f"{slot.counter:g}")
                if len(holding) > 1:
                    tape["notes"] = "split: " + ", ".join(where[n] for n in holding)
                if fid in rest or job.saved:
                    tape["notes"] = timelines[holding[0]]["files"][str(fid)]["split"]
            if f.contents:
                tape["notes"] = "; ".join(filter(None, [
                    tape.get("notes"), "contains " + ", ".join(f.contents)]))
            entries.append(dict(tape, name=f.meta["n"], size=f.meta["s"], sha256=f.meta["h"],
                                mode=mode, baud=round(profile.baud),
                                seconds=round(sum(times[n] for n in holding)),
                                wav="; ".join(names[n] for n in holding)))
        size = sum(f.meta["s"] for f in files)
        packed = sum(f.meta["z"] for f in files)
        files_count = sum(not f.meta.get("d") for f in files)
        what = f"{files_count} file(s)"
        if files and files[0].contents:
            inside = sum(not n.endswith("/") for n in files[0].contents)
            what = f"One archive of {inside} file(s)"
        summary = (f"{what}, {size} → {packed} B, "
                   f"{sum(len(f.chunks) for f in files)} chunks + "
                   f"{sum(len(f.parity) for f in files)} parity, chunk size "
                   + "/".join(map(str, sorted({f.meta["k"] for f in files}))) + " B")
        if job.skipped:
            summary += f". Skipped {job.skipped} symbolic link(s)"
        saved_note = ""
        if left:        # only now: the WAVs holding everything before the cursor exist
            path = job.saved_path or jobfile.free_path(job.out)
            placed = (job.saved["placed"] if job.saved else []) + [
                [t["tape"]["key"], t["tape"]["start"], t["tape"]["end"], name]
                for t, name in zip(timelines, names)]
            jobfile.save(path, files, dict(out=job.out, cursor=left, session=session,
                                           placed=placed, passes=job.passes,
                                           parity_end=job.parity_end, scatter=job.scatter,
                                           shuffle=job.shuffle, listing=job.listing))
            saved_note = f" The rest is saved in {path}."
        elif job.saved_path:
            os.remove(job.saved_path)
            saved_note = " This completes the saved job."
        self.progress.emit(100)
        self.parts.emit(names)
        text = f"{summary}. {count} WAV file(s), tape time {total / 60:.1f} min."
        if job.plan and (count > 1 or left or job.saved):
            text += " Record every part, and restore them all in one session."
        text += saved_note
        self.done.emit(entries, text)


def _spin(value, low, high, step=0.05):
    box = QDoubleSpinBox()
    box.setRange(low, high)
    box.setSingleStep(step)
    box.setValue(value)
    return box


class EncodeTab(QWidget):
    written = Signal(list)
    used = Signal()
    overwritten = Signal(list)      # removed files that new data went over

    def __init__(self, library):
        super().__init__()
        self.library, self.player = library, Player()
        self.prepare_audio = lambda: None       # set by the main window
        self.free_mode = None       # the mode to go back to while a noise cancelling side locks it
        self.tape_map = QComboBox()
        self.margin = _spin(3, 0, 30, 0.5)
        self.use_crc = QCheckBox("Also write on this side's bad CRC or weak areas")
        self.guard = _spin(GUARD, 1, 60, 1)
        self.auto_plan = QCheckBox("Plan across free space on all mapped tapes if it does not fit")
        self.auto_plan.setChecked(True)
        self.unmapped = QCheckBox("Allow writing without a tape map (plain WAV export)")
        self.next_free = QPushButton("Next free")
        self.tape_bar, self.space = TapeBar(), QLabel()
        self.play_after = False     # Play was pressed before there was audio
        self.previews = {}          # WAV path -> its timeline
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

        self.mode, self.profile = mode_box(writing=True), profile_box()
        self.baud = baud_box()
        self.tones = QLabel()
        self.compression = QComboBox()
        self.compression.addItems(COMPRESSIONS)
        self.chunk, self.passes = QSpinBox(), QSpinBox()
        self.chunk.setRange(64, 4096)
        self.chunk.setValue(256)
        self.passes.setRange(1, 3)
        self.parity_place = QComboBox()
        self.parity_place.addItem("After each file", False)
        self.parity_place.addItem("At the end of each entry", True)
        self.parity_place.addItem("Random places across all input data", "random")
        self.parity_place.setToolTip("An entry is one item of the list above: a file or a folder")
        self.solid = QCheckBox("Pack several files or folders into one compressed archive")
        self.solid.setToolTip("Usually smaller, but no single file can be restored "
                              "until the whole archive has been read")
        self.shuffle = QCheckBox("Randomize data chunk order")
        self.shuffle.setToolTip("Data chunks of all files are written mixed together, so no "
                                "file is complete until nearly everything has been read")
        self.listing = QCheckBox("Attach the contents list (chunk map)")
        self.listing.setChecked(True)
        self.listing.setToolTip("Lets any computer show all files and chunks at once. "
                                "Costs some tape time, more with many files")
        self.rate = QComboBox()
        self.rate.addItems(["48000", "44100", "96000"])
        self.level, self.spike = _spin(0.8, 0.05, 1.0), _spin(0.35, 0.0, 0.8)
        self.decay, self.leader = _spin(0.25, 0.02, 2.0), _spin(4, 0.5, 30, 0.5)
        self.adaptive = QCheckBox("Adaptive speed from the tape's quality map")
        self.adaptive.setToolTip("Writes 1200, 600 or 300 baud packet by packet. Needs Speed set "
                                 "to 1200 baud and a map with quality data")
        self.adaptive.toggled.connect(self.set_adaptive)
        self.auto_wave = QCheckBox("Tune edge spike to the speed automatically")
        self.auto_wave.setChecked(True)
        self.wave_note = QLabel()
        self.tape, self.side, self.counter = QLineEdit(), QLineEdit("A"), QLineEdit()
        self.out = PathRow("save", os.path.join(os.path.expanduser("~"), "tape.wav"))
        self.max_minutes = _spin(45, 0, 180, 1)
        self.parity = QSpinBox()
        self.parity.setRange(0, 100)
        self.parity.setValue(20)
        self.part = QComboBox()
        self.out.edit.textChanged.connect(self.part.clear)     # parts belong to the old name
        self.countdown = QCheckBox("5 s countdown before playing")

        counter_row = QHBoxLayout()
        counter_row.addWidget(self.counter, 1)
        counter_row.addWidget(self.next_free)
        form = QFormLayout()
        for label, widget in [
                ("Channel mode", self.mode), ("Speed", self.profile), ("", self.adaptive),
                ("Custom speed", self.baud),
                ("", self.tones), ("Compression", self.compression),
                ("", self.solid),
                ("Largest chunk (bytes)", self.chunk), ("Passes (repeat data)", self.passes),
                ("Error correction (% parity)", self.parity),
                ("Parity data is written", self.parity_place),
                ("", self.shuffle), ("", self.listing),
                ("Max minutes per WAV (unmapped only, 0 = off)", self.max_minutes),
                ("Sample rate", self.rate), ("Output level", self.level),
                ("Waveform", self.auto_wave), ("", self.wave_note),
                ("Edge spike amount", self.spike), ("Spike decay", self.decay),
                ("Leader (s)", self.leader), ("Label (unmapped only)", self.tape), ("Side (unmapped only)", self.side),
                ("Tape map", self.tape_map), ("Start counter", counter_row),
                ("Safety margin around damage (s)", self.margin),
                ("", self.use_crc),
                ("Gap kept to existing recordings (s)", self.guard), ("", self.auto_plan),
                ("", self.tape_bar),
                ("", self.space), ("", self.unmapped), ("Output WAV", self.out), ("Part to play", self.part),
                ("", self.countdown)]:
            form.addRow(label, widget)

        self.go = QPushButton("Generate WAV")
        self.go.clicked.connect(self.encode)
        play, stop = QPushButton("▶ Play to tape"), QPushButton("■ Stop")
        self.delay = Countdown(play)
        self.delay.finished.connect(self.play)
        play.clicked.connect(self.request_play)
        stop.clicked.connect(self.stop)
        stop.clicked.connect(lambda: setattr(self, "play_after", False))
        self.resume = QPushButton("Continue saved job…")
        self.resume.setToolTip("Write the rest of files that did not fit, starting on the "
                               "selected tape side")
        self.resume.clicked.connect(self.continue_job)
        actions = QHBoxLayout()
        for b in (self.go, self.resume, play, stop):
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
        self.chunk_panel = ChunkMapPanel()      # the tab itself scrolls, so no inner box
        self.chunk_map = self.chunk_panel.map
        inner = QVBoxLayout(box)
        self.stop_note = QLabel()
        self.stop_note.setWordWrap(True)
        self.stop_note.hide()
        self.write_map = MapView()
        self.follow = self.write_map.follow
        for w in (self.stop_note, self.write_map, self.now, self.part_bar, self.file_bar, self.chunk_panel):
            inner.addWidget(w)
        lay.addWidget(box)
        self.ticker = QTimer(self)
        self.ticker.setInterval(100)
        self.ticker.timeout.connect(self.tick)
        self.parity.setSpecialValueText("0 (no parity)")
        self.part.currentIndexChanged.connect(lambda _: self.show_part())
        self.profile.currentIndexChanged.connect(lambda _: self.show_tones())
        self.baud.valueChanged.connect(lambda _: self.show_tones())
        self.profile.currentIndexChanged.connect(lambda _: self.show_wave())
        self.baud.valueChanged.connect(lambda _: self.show_wave())
        self.auto_wave.toggled.connect(lambda _: self.show_wave())
        self.show_wave()
        self.show_tones()
        self.load_devices()
        self.refresh_tapes()
        self.next_free.clicked.connect(self.fill_next_free)
        self.use_crc.toggled.connect(self.set_use_crc)
        self.unmapped.toggled.connect(lambda _: self.show_space())
        self.tape_map.currentTextChanged.connect(lambda _: self.show_space())
        self.counter.textChanged.connect(lambda _: self.show_space())
        for box in (self.margin, self.parity, self.chunk):
            box.valueChanged.connect(lambda _: self.show_space())
        self.baud.valueChanged.connect(lambda _: self.show_space())
        for box in (self.mode, self.profile):
            box.currentIndexChanged.connect(lambda _: self.show_space())

    def edges(self):
        """(spike, decay) to write with: tuned to the speed, or as set by hand."""
        if self.auto_wave.isChecked():
            return auto_edges(chosen_profile(self.profile, self.baud.value()).baud)
        return self.spike.value(), self.decay.value()

    def show_wave(self):
        auto = self.auto_wave.isChecked()
        self.spike.setEnabled(not auto)
        self.decay.setEnabled(not auto)
        spike, decay = self.edges()
        self.wave_note.setText(f"Automatic: spike {spike:.2f}, decay {decay:.2f}" if auto
                               else "Manual: the values below are used")

    def show_tones(self):
        """The baud rate is editable for a custom speed; the tones always follow it."""
        self.baud.setEnabled(self.profile.currentData() is None)
        self.tones.setText(tones_text(chosen_profile(self.profile, self.baud.value())))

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
        t = tape.next_free(self.margin.value(), self.mode.currentData() == STEREO,
                           self.guard.value())
        # round up so the number never points back into the previous recording
        counter = None if t is None else math.ceil(tape.counter_at(t) - 1e-6)
        if counter is None or counter > tape.d["end"]:
            return self.status.setText("No free space left after the last recording.")
        self.counter.setText(str(counter))

    def show_part(self):
        """Another part was chosen or generated: bring up its tape and preview."""
        info = (self.previews.get(self.part.currentData()) or {}).get("tape")
        if info and info["key"] in self.library.tapes:
            self.tape_map.setCurrentText(info["key"])
        self.show_space()

    def show_preview(self, tape):
        """Draw the generated audio on the map; return a line describing the chosen part."""
        chosen, spans, blocks, outline, text = self.part.currentData(), [], [], None, ""
        for i in range(self.part.count()):
            path = self.part.itemData(i)
            timeline = self.previews.get(path)
            if not timeline:
                continue
            info, seconds = timeline.get("tape"), timeline["duration"]
            if tape:
                if not info or info["key"] != tape.key:
                    continue
                start = info["start"]
            elif path == chosen:
                start = 0.0
            else:
                continue
            plan = record(timeline, start)
            blocks += [(a, b, lanes(ch, plan["mode"]), KIND_COLORS[kind],
                        "done" if path == chosen else "plan")
                       for a, b, ch, kind, *_ in unpack(plan["blocks"])]
            spans.append((start, start + seconds))
            if path == chosen:
                outline = spans[-1]
                text = f"Preview of part {i + 1}/{self.part.count()}: {clock(seconds)}"
                if tape:
                    text += (f", counter {tape.counter_at(start):.0f} to "
                             f"≈{tape.counter_at(start + seconds):.0f}")
        if tape:
            self.tape_bar.set_overlay(spans, blocks)
        elif outline:
            self.tape_bar.show_audio(outline[1], spans, blocks)
        self.tape_bar.preview = outline
        self.tape_bar.update()
        return text

    def lock_mode(self):
        """A side mapped with noise cancelling is only written in that mode."""
        tape = self.selected_tape()
        lock = bool(tape and tape.d.get("nc")) and not self.unmapped.isChecked()
        self.mode.setEnabled(not lock)
        self.mode.setToolTip("This side was mapped with noise cancelling" if lock else "")
        if lock:
            if self.free_mode is None:
                self.free_mode = self.mode.currentIndex()
            self.mode.setCurrentIndex(self.mode.findData(CANCEL))
        elif self.free_mode is not None:
            previous, self.free_mode = self.free_mode, None
            self.mode.setCurrentIndex(previous)

    def set_use_crc(self, on):
        """Kept in the side's map. WAVs planned under the other setting are dropped."""
        tape = self.selected_tape()
        if tape:
            tape.d["use_crc"] = on
            self.library.save()
            self.part.clear()
            self.show_space()

    def set_adaptive(self, on):
        tape = self.selected_tape()
        if tape:
            tape.d["adaptive"] = on
            self.library.save()
            self.show_space()

    def show_space(self):
        self.lock_mode()
        tape = self.selected_tape()
        self.adaptive.blockSignals(True)
        self.adaptive.setEnabled(bool(tape and "acms" in tape.d))
        self.adaptive.setChecked(bool(tape and tape.d.get("adaptive")))
        self.adaptive.blockSignals(False)
        found = bool(tape and any(tape.d.get("crc", {}).values()))
        self.use_crc.blockSignals(True)
        self.use_crc.setEnabled(found)
        self.use_crc.setChecked(found and bool(tape.d.get("use_crc")))
        self.use_crc.setToolTip("Less reliable tape: keep error correction on" if found else
                                "This map has no such areas (older maps need mapping again)")
        self.use_crc.blockSignals(False)
        if not tape:
            self.tape_bar.show_tape(None)
            return self.space.setText(self.show_preview(None)
                                      or "No mapped tape. Map one on the 'Tape maps' tab.")
        margin = self.margin.value()
        stereo = self.mode.currentData() == STEREO
        total, used, free = tape.stereo_space(margin) if stereo else tape.space(margin)
        try:
            marker = tape.time_at(self.counter_value())
        except ValueError:
            marker = None
        self.tape_bar.show_tape(tape, margin, marker)
        profile = chosen_profile(self.profile, self.baud.value())
        size = capacity_bytes(free, profile.baud, stereo,
                              self.chunk.value(), self.parity.value())
        self.space.setText(f"Total {clock(total)}, used {clock(used)}, free {clock(free)} "
                           f"(about {size / 1000:.0f} kB after compression)")
        preview = self.show_preview(tape)
        if preview:
            self.space.setText(self.space.text() + "\n" + preview)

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
        shape = self.wave_shape()
        tape = {"tape": self.tape.text(), "side": self.side.text(), "counter": self.counter.text()}
        mode = self.mode.currentData()
        chosen = None
        if not self.unmapped.isChecked():
            chosen = self.tape_choice(mode)
            if not chosen:
                return
        self.stop()
        self.worker = EncodeWorker(paths, self.out.text(),
                                   chosen_profile(self.profile, self.baud.value()), mode, shape,
                                   self.compression.currentText(), self.chunk.value(),
                                   self.passes.value(), tape, self.max_minutes.value(),
                                   self.parity.value(), chosen,
                                   self.parity_place.currentData(), self.solid.isChecked(),
                                   self.shuffle.isChecked(), self.listing.isChecked())
        self.run_worker("Compressing and generating…")

    def wave_shape(self):
        return WaveShape(int(self.rate.currentText()), self.level.value(), *self.edges(),
                         self.leader.value())

    def tape_choice(self, mode):
        """Where to write on the mapped tapes; None after telling the user what is wrong."""
        mapped = self.selected_tape()
        if not mapped:
            return QMessageBox.warning(self, "Encode", "Map the tape first (Tape maps tab).") and None
        if mapped.d.get("nc") and mode != CANCEL:
            QMessageBox.warning(
                self, "Encode", "This side has a noise cancelling map, which is too optimistic "
                "for other modes. Choose noise cancelling mode or map the side again.")
            return None
        auto = self.auto_plan.isChecked()
        try:        # with automatic planning the counter may be left empty
            counter = None if auto and not self.counter.text().strip() else self.counter_value()
            if counter is not None:
                mapped.time_at(counter)
        except ValueError as e:
            QMessageBox.warning(self, "Start counter", str(e))
            return None
        usable = {key: t for key, t in self.library.tapes.items()
                  if mode == CANCEL or not t.d.get("nc")}
        return {"tapes": copy.deepcopy(usable), "key": mapped.key, "counter": counter,
                "margin": self.margin.value(), "guard": self.guard.value(), "auto": auto}

    def unrecorded(self, placed):
        """Parts of earlier sessions whose tape space is not marked as used."""
        out = []
        for key, start, end, wav in placed:
            tape = self.library.tapes.get(key)
            if not tape or not any(abs(u["start"] - start) < 0.05 and abs(u["end"] - end) < 0.05
                                   for u in tape.d["usage"]):
                out.append(f"{os.path.basename(wav)} ({key})")
        return out

    def continue_job(self):
        path = QFileDialog.getOpenFileName(self, "Saved job", os.path.dirname(self.out.text()),
                                           f"Tape jobs (*{jobfile.SUFFIX})")[0]
        if not path:
            return
        try:
            files, saved = jobfile.load(path)
        except (OSError, ValueError) as e:
            return QMessageBox.critical(self, "Saved job", str(e))
        missing = self.unrecorded(saved["placed"])
        if missing and QMessageBox.question(
                self, "Earlier parts not recorded",
                "These parts are not marked as recorded:\n" + "\n".join(missing)
                + "\n\nTheir data is NOT in the rest of the job, and their tape space counts as "
                "free, so the next part may be planned over them. Record them first.\n\n"
                "Continue anyway?") != QMessageBox.Yes:
            return
        mode = self.mode.currentData()
        chosen = self.tape_choice(mode)
        if not chosen:
            return
        self.stop()
        job = Job(files=files, saved=saved, saved_path=path, sources=[], skipped=0,
                  out=saved["out"], profile=chosen_profile(self.profile, self.baud.value()),
                  mode=mode, shape=self.wave_shape(), chosen=chosen, planner=None, plan=None,
                  tape={"tape": "", "side": "", "counter": ""}, max_minutes=0,
                  **{k: saved[k] for k in ("passes", "parity_end", "scatter", "shuffle",
                                           "listing")})
        self.worker = EncodeWorker(job=job)
        self.run_worker("Planning the rest of the job…")

    def run_worker(self, message):
        self.worker.parts.connect(self.set_parts)
        self.worker.progress.connect(self.progress.setValue)
        self.worker.done.connect(self.finished)
        self.worker.proposal.connect(self.propose)
        self.go.setEnabled(False)
        self.resume.setEnabled(False)
        self.status.setText(message)
        self.worker.start()

    def propose(self, job, text):
        if QMessageBox.question(self, "Proposed tape layout",
                                text + "\n\nGenerate these WAV files?") != QMessageBox.Yes:
            self.go.setEnabled(True)
            self.resume.setEnabled(True)
            self.play_after = False
            return self.status.setText("Nothing was generated.")
        self.worker.wait()
        self.worker = EncodeWorker(job=job)
        self.run_worker("Generating…")

    def set_parts(self, paths):
        self.previews = {path: load_timeline(path) for path in paths}
        self.part.clear()
        for path in paths:
            text = os.path.basename(path)
            info = (load_timeline(path) or {}).get("tape")
            tape = info and self.library.tapes.get(info["key"])
            if tape:
                text += f"  →  {info['key']} @ ≈{tape.counter_at(info['start']):.0f}"
            self.part.addItem(text, path)

    def finished(self, entries, message):
        self.go.setEnabled(True)
        self.resume.setEnabled(True)
        self.status.setText(message)
        if entries is None:
            title = "Not enough tape space" if message.startswith("Not enough") else "Encoding failed"
            QMessageBox.critical(self, title, message)
            self.play_after = False
        else:
            modes = {(t or {}).get("mode") for t in self.previews.values()}
            if CANCEL in modes:
                self.status.setText(message + " Record both channels; never mix them to mono.")
            self.written.emit(entries)
            if self.play_after:
                self.play_after = False
                self.request_play()     # still says where to wind to before playing

    def recording_info(self, path):
        """(tape section of the timeline, mapped Tape) or (None, None)."""
        info = (load_timeline(path) or {}).get("tape")
        tape = info and self.library.tapes.get(info["key"])
        return (info, tape) if tape else (None, None)

    def request_play(self):
        """Say where to start and stop before anything can be erased."""
        if not self.go.isEnabled():         # still generating: play when it is done
            self.play_after = True
            return
        self.stop()
        path = self.part.currentData()
        if not (path and os.path.exists(path)):
            # A WAV chosen by hand, with no files listed, is played as it is.
            if not self.files.count() and os.path.exists(self.out.text()):
                path = self.out.text()
            else:
                self.encode()               # warns by itself if something is missing
                self.play_after = not self.go.isEnabled()
                return
        info, tape = self.recording_info(path)
        if info:
            if tape.d.get("nc") and info.get("mode") != CANCEL:   # mapped again since
                return QMessageBox.critical(
                    self, "Wrong channel mode", f"{tape.key} has a noise cancelling map. "
                    "Generate the WAV again.")
            clash = [u for u in tape.overlapping(info["start"], info["end"])
                     if abs(u["start"] - info["start"]) > 0.05 or abs(u["end"] - info["end"]) > 0.05]
            if clash:       # something was recorded there after this WAV was planned
                return QMessageBox.critical(
                    self, "Would erase data", f"This part would overwrite '{clash[0]['name']}' "
                    f"on {tape.key}. Generate the WAV again.")
            if QMessageBox.information(
                    self, "Before you record", stop_text(tape, info["start"], info["end"]),
                    QMessageBox.Ok | QMessageBox.Cancel) != QMessageBox.Ok:
                return
        self.delay.start(self.countdown.isChecked())

    def play(self):
        try:
            self.stop_playback()
            path = self.part.currentData() or self.out.text()
            self.prepare_audio()
            device = self.device.currentData()
            if device is not None:      # numbers may change on reload: find it by name
                import sounddevice as sd
                device = next((i for i, d in enumerate(sd.query_devices())
                               if d["name"] == self.device.currentText()
                               and d["max_output_channels"] > 0), device)
            seconds = self.player.play(path, device)
            self.begin_progress(path, seconds, self.player.latency)
            self.status.setText("Playing. Start the deck recording before the leader ends.")
        except Exception as e:
            QMessageBox.critical(self, "Playback", str(e))

    def record_usage(self, path, seconds):
        """After playback: note on the tape map which stretch now holds data."""
        timeline = load_timeline(path, seconds) or {}
        info = timeline.get("tape")
        if info and info["key"] in self.library.tapes and QMessageBox.question(
                self, "STOP THE DECK", "STOP THE DECK NOW.\n\n"
                f"Was it recorded? Mark this space on {info['key']} as used.") \
                == QMessageBox.Yes:
            lost = self.library.add_usage(
                info["key"], info["start"], info["end"], info["name"],
                files_from_timeline(timeline), record(timeline, info["start"]))
            self.overwritten.emit(lost)
            self.ask_end_counter(self.library.tapes[info["key"]])
            self.show_space()
            self.used.emit()

    def ask_end_counter(self, tape):
        """Note where the deck really stopped, for the recording just added to this side."""
        usage = tape.d["usage"][-1]
        if not usage.get("files"):
            return
        last = max(usage["files"], key=lambda f: f["end"])
        low = math.ceil(tape.counter_at(usage["start"]) - 1e-6)
        high = max(low, math.floor(tape.d["end"]))
        value = min(max(math.ceil(tape.counter_at(usage["end"]) - 1e-6), low), high)
        estimate, problem = value, ""
        while True:
            value, ok = QInputDialog.getInt(
                self, "End counter", f"{problem}Counter shown where the deck stopped on {tape.key} "
                f"(estimated {estimate}):", value, low, high)
            if not ok:
                return              # the estimate stays, marked ≈
            # the deck stopped where the audio ended, a little after the last block
            record = dict(last, end=usage["end"])
            try:
                tape.check_reading(usage, record, "counter_end", value)
            except ValueError as e:
                problem = f"{e}\n\n"
                continue
            last.update(end=usage["end"], counter_end=value)
            self.library.save()
            return

    def stop(self):
        self.delay.cancel()
        if self.ticker.isActive():
            self.now.setText("Stopped. Stop the deck as well.")
            self.stop_note.hide()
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
        info, tape = self.recording_info(path)
        self.stop_info = None
        if info:
            limit, name = stop_limit(tape, info["start"], info["end"])
            self.stop_info = (tape.counter_at(info["end"]), tape.counter_at(limit), name,
                              limit - info["end"])
        self.show_stop(seconds)
        self.show_plan(timelines[index], info, tape, seconds)
        self.ticker.start()

    def show_plan(self, timeline, info, tape, seconds):
        """The map of what this WAV puts on tape; the cursor then moves along it."""
        self.head_origin = None
        bar = self.write_map.bar
        if not timeline:
            bar.show_tape(None)
            return self.write_map.note.setText("No timeline file: nothing to draw.")
        start = info["start"] if info else 0.0
        plan = record(timeline, start)
        blocks = [(a, b, lanes(ch, plan["mode"]), KIND_COLORS[kind], "done")
                  for a, b, ch, kind, *_ in unpack(plan["blocks"])]
        spans = [(start, start + seconds)]
        self.head_origin = start
        if tape:
            bar.show_tape(tape, self.margin.value(), start)
            bar.set_overlay(spans, blocks)
            self.tape_map.setCurrentText(tape.key)
            self.write_map.note.setText(f"Writing on {tape.key}")
        else:
            bar.show_audio(seconds, spans, blocks, 0.0)
            self.write_map.note.setText("No tape map for this WAV: position in the audio")
        bar.future = start

    def move_head(self, t):
        if self.head_origin is None:
            return
        position = self.head_origin + t
        bar = self.write_map.bar
        bar.future = position
        bar.set_head(position)
        if bar.tape and self.tape_bar.tape and self.tape_bar.tape.key == bar.tape.key:
            self.tape_bar.set_head(position)

    def show_stop(self, left):
        """The standing instruction of where to stop; it turns red near the end."""
        self.stop_note.setVisible(bool(self.stop_info))
        if not self.stop_info:
            return
        stop, limit, name, slack = self.stop_info
        text = (f"STOP the deck in {clock(left)}, at about counter {stop:.0f}." if left > 0
                else f"STOP THE DECK NOW (about counter {stop:.0f}).")
        if name:
            text += (f" Never pass counter {limit:.0f}: '{name}' starts there "
                     f"({slack:.0f} s after the audio ends).")
        self.stop_note.setText(text)
        self.stop_note.setStyleSheet(
            "font-weight: bold; font-size: 15px; padding: 4px; border-radius: 4px; "
            + ("background: #c62828; color: white;" if left <= 10
               else "background: #ffe0a3; color: black;"))

    def tick(self):
        index, count, seconds = self.playing
        t = max(0.0, time.monotonic() - self.started)
        self.show_stop(seconds - t)
        self.move_head(min(t, seconds))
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
            if self.stop_info:
                QApplication.beep()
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
            f"{'L+R' if self.playback.now.get('mode') == CANCEL else 'LR'[ch]}: {KINDS[kind]}" + (f" {i + 1}/{counts[kind]}" if kind in counts else "")
            for ch, kind, i in s["writing"]) or "carrier tone (gap between chunks or damaged area)"
        self.now.setText(f"{info['name']}  (file {info['number']} of {info['of']}, "
                         f"{info['size']} bytes)\nWriting {doing}\n"
                         f"All parts: {clock(s['all_left'])} left")
        self.file_bar.setValue(int(s["fraction"] * 100))
        self.file_bar.setFormat(f"File %p%  ({clock(s['file_left'])} left)")
        latest = next((i if kind == T_DATA else info["chunks"] + i
                       for _, kind, i in s["writing"] if kind in counts), -1)
        self.chunk_map.set_state(info["chunks"], s["written"], set(), latest,
                                 parity=info["parity"], phave=s["written_parity"])
