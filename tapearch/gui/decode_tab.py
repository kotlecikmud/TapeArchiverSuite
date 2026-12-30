import os
import queue
import time
import wave
from datetime import datetime

import numpy as np
from PySide6.QtCore import QThread, QTimer, Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout,
                               QGroupBox, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit,
                               QProgressBar, QPushButton, QScrollArea, QSplitter, QVBoxLayout,
                               QWidget)

from ..container import (PACKET_OVERHEAD, PIECE, T_DATA, T_LIST, T_MAP, T_META, T_PARITY,
                         Assembler, extract_legacy, read_list)
from ..demodulator import AutoDecoder, Decoder, read_wav
from ..layout import Locator, lanes, unpack
from .. import nextpart, readstate
from ..progress import Eta, clock
from ..tapemap import PROFILE as SIGNAL_PROFILE, signal_position
from ..profiles import MODE_NAMES, MONO, STEREO
from .widgets import (KIND_COLORS, FileMap, MapView, PathRow, SignalMonitor,
                      chosen_profile, baud_box, tones_text, mode_box, profile_box, signal_status)


class DecodeWorker(QThread):
    """Runs the demodulator on a WAV file or on the live input."""
    status = Signal(dict)
    packet = Signal(str, object, object)    # channel, Packet, file snapshot
    message = Signal(str)
    progress_done = Signal()
    take_started = Signal()             # signal again after a pause
    PAUSE = 3.0                         # seconds of quiet that end a take
    detected = Signal(str, object)      # channel mode, Profile
    test_block = Signal(object, int, float)     # test signal ID, block number, audio seconds
    listing = Signal(object, object)    # archive set, (count, file rows, content rows)

    def __init__(self, assembler, profile, mode, wav=None, device=None, capture=None):
        super().__init__()
        self.asm, self.profile, self.mode = assembler, profile, mode
        self.wav, self.device, self.capture = wav, device, capture
        self.stopping = False
        self.last_ui = 0.0
        self.packets = self.bad = self.test_blocks = 0
        self.samples = 0
        self.last_speed = None
        self.last_format = None
        self.spans = []         # [from, to] seconds of audio with signal
        self.loudest, self.quiet, self.heard = 0.0, 0.0, False      # heard: inside a take
        self.in_take = 0        # packets of this take

    def run(self):
        try:
            self._run_file() if self.wav else self._run_live()
        except Exception as e:
            self.message.emit(f"ERROR: {e}")

    def _start(self, rate):
        self.rate, self.sniffer = rate, None
        if self.profile is None:        # automatic detection
            self.dec = AutoDecoder(rate)
        else:
            self.dec = Decoder(rate, self.profile, self.mode, keep_raw=True)

    def _handle(self, found):
        fmt = getattr(self.dec, "detected", None)
        if fmt and fmt != self.last_format:
            self.last_format = fmt
            self.detected.emit(*fmt)
        for channel, p in found:
            if p.ptype == T_MAP:        # test signal, not a file: _listen reports it
                continue
            self.packets += 1
            self.in_take += 1
            self.bad += not p.ok
            f = self.asm.add(p)
            if p.ptype == T_LIST:
                if p.ok:
                    self.listing.emit(p.file_id, read_list(p.payload))
                continue
            snap = (f.file_id, f.total, dict(f.meta or {}), set(f.chunks), set(f.bad),
                    f.saved_to, f.error, set(f.recovered),
                    self.samples / self.dec.rate, self.profile or self.dec.detected[1],
                    self.mode if self.profile else self.dec.detected[0],
                    set(f.parity), set(f.parity_bad))
            self.packet.emit(channel, p, snap)

    def _listen(self, x):
        """A second decoder just for the test signal, so that it is recognised whatever
        format the recordings around it have, or whichever is selected by hand."""
        if self.sniffer is None:
            self.sniffer = Decoder(self.rate, SIGNAL_PROFILE,
                                   STEREO if x.shape[1] >= 2 else MONO)
        heard = [p for _, p in self.sniffer.feed(x) if p.ok and p.ptype == T_MAP]
        if heard:
            self.test_blocks += len(heard)
            if isinstance(self.dec, AutoDecoder):
                self._handle(self.dec.release())
            self.test_block.emit(heard[-1].file_id, heard[-1].index, self.samples / self.rate)

    def _block(self, x, progress=None):
        if not self.wav:
            self._follow(x)
            if not self.heard:      # nothing playing: detection would burn CPU on silence
                return
        # a live pause does not move the clock: the map shows what was read, not the waiting
        if self.wav or self.quiet < self.PAUSE:
            self.samples += len(x)
        self._handle(self.dec.feed(x))
        self._listen(x)
        if any(f.signal for f in self.dec.fronts):
            now = self.samples / self.dec.rate
            began = now - len(x) / self.dec.rate
            if self.spans and began - self.spans[-1][1] < 0.05:
                self.spans[-1][1] = now
            else:
                self.spans.append([began, now])
        speed = self.dec.status()["speed"]
        if speed:
            self.last_speed = speed
        now = time.monotonic()
        if now - self.last_ui >= 0.05:
            self.last_ui = now
            st = signal_status(self.dec)
            st["progress"] = progress
            st["audio_time"] = self.samples / self.dec.rate
            st["spans"] = [tuple(s) for s in self.spans[-2000:]]
            self.status.emit(st)

    def _follow(self, x):
        """Split live input into takes, so a half-read packet never runs into the next one."""
        peak = float(np.max(np.abs(x - x.mean(axis=0)))) if len(x) else 0.0
        seconds = len(x) / self.rate
        self.loudest = max(peak, self.loudest * float(np.exp(-seconds / 300)))
        if peak > max(0.004, 0.08 * self.loudest):
            if not self.heard:
                self.heard = True
                self.take_started.emit()
            self.quiet = 0.0
            return
        self.quiet += seconds
        if self.heard and self.quiet >= self.PAUSE:
            self.end_take()
            self._start(self.rate)

    def end_take(self):
        """Read out what the decoder still holds."""
        self.heard = False
        self._handle(self.dec.finish())
        raw = self.dec.data[0].raw
        if not self.in_take and raw:
            path = extract_legacy(raw, self.asm.out_dir)
            if path:
                self.message.emit(f"Old-format recording restored (no checksum): {path}")
        self.in_take, self.last_format = 0, None

    def _finish(self):
        self._handle(self.dec.finish())
        raw = self.dec.data[0].raw
        if not self.packets and raw:
            path = extract_legacy(raw, self.asm.out_dir)
            if path:
                self.message.emit(f"Old-format recording restored (no checksum): {path}")
        saved = sum(bool(f.saved_to) for f in self.asm.files.values())
        text = f"Finished: {saved}/{len(self.asm.files)} file(s) verified, {self.bad} bad packet(s)."
        if self.asm.missing_entries():
            text += f" {self.asm.missing_entries()} file(s) not heard at all yet."
        if self.last_speed:
            text += (f" Speed offset {self.last_speed['offset']:+.2f} %, "
                     f"variability {self.last_speed['flutter']:.2f} %.")
        self.message.emit(text)
        if self.profile is None and not self.packets and not self.test_blocks:
            self.message.emit("No format detected. For recordings from the old script, turn off "
                              "automatic detection and use Custom baud rate (350 by default).")

    def _run_file(self):
        rate, total, blocks = read_wav(self.wav)
        self._start(rate)
        done = 0
        for x in blocks:
            if self.stopping:
                break
            done += len(x)
            self._block(x, done / max(total, 1))
        self._finish()
        if not self.stopping:
            self.progress_done.emit()

    def _run_live(self):
        import sounddevice as sd
        info = sd.query_devices(self.device, "input")
        channels = min(2, info["max_input_channels"])
        rate = int(info["default_samplerate"])
        q = queue.Queue(maxsize=1000)
        overflows = [0]

        def callback(data, frames, t, status):
            overflows[0] += bool(status.input_overflow)
            try:
                q.put_nowait(data.copy())
            except queue.Full:
                overflows[0] += 1

        self._start(rate)
        rec = None
        try:
            with sd.InputStream(samplerate=rate, device=self.device, channels=channels,
                                dtype="float32", blocksize=4096, latency="high",
                                callback=callback):
                self.message.emit(f"Listening at {rate} Hz, {channels} channel(s).")
                reported, warned = 0, 0.0
                while not self.stopping:
                    try:
                        x = q.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    self._block(x)
                    if self.capture and self.heard:     # one WAV per take, no silence
                        if not rec:
                            rec = wave.open(os.path.join(
                                self.asm.out_dir,
                                f"capture_{datetime.now():%Y%m%d_%H%M%S_%f}.wav"), "wb")
                            rec.setnchannels(channels)
                            rec.setsampwidth(2)
                            rec.setframerate(rate)
                        rec.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
                    elif rec:
                        rec.close()
                        rec = None
                    if overflows[0] != reported and time.monotonic() - warned > 10:
                        reported, warned = overflows[0], time.monotonic()
                        self.message.emit(f"WARNING: input overflow ×{reported}")
            if self.heard:
                self.end_take()
        finally:
            if rec:
                rec.close()


class DecodeTab(QWidget):
    verified = Signal(str, str)

    def __init__(self, library):
        super().__init__()
        self.locator = Locator(library)
        self.library = library
        self.audio_blocks, self.audio_spans, self.audio_time = [], [], 0.0
        self.worker = None
        self.always = False         # listen whenever nothing else is being decoded
        self.writing = lambda: False        # set by the main window: True while we play
        self.paused = False
        self.failed_at = -1e9
        self.assembler = None
        self.current = None
        self.done_ids = set()
        self.listed = set()         # (set, piece) of contents lists already logged
        self.seeded = None          # indexed recording whose files were put on the map
        self.eta = Eta()

        self.device = QComboBox()
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(lambda: (self.load_devices(), self.restart()))
        dev_row = QHBoxLayout()
        dev_row.addWidget(self.device, 1)
        dev_row.addWidget(refresh)
        self.mode, self.profile = mode_box(), profile_box()
        self.auto = QCheckBox("Detect channel mode and speed automatically")
        self.auto.setChecked(True)
        self.auto.toggled.connect(lambda: self.enable_format())
        self.found_format = QLabel()
        self.baud = baud_box()
        self.tones = QLabel()
        for signal in (self.baud.valueChanged, self.profile.currentIndexChanged):
            signal.connect(lambda _: self.tones.setText(
                tones_text(chosen_profile(self.profile, self.baud.value()))))
        self.baud.valueChanged.emit(self.baud.value())
        self.profile.currentIndexChanged.connect(lambda _: self.enable_baud())
        self.out = PathRow("dir", os.path.join(os.path.expanduser("~"), "tape_restored"))
        self.capture = QCheckBox("Also save heard signal as WAV (to re-decode later)")
        self.capture.setChecked(True)
        form = QFormLayout()
        form.addRow("Input device", dev_row)
        form.addRow("Format", self.auto)
        form.addRow("", self.found_format)
        form.addRow("Channel mode", self.mode)
        form.addRow("Speed", self.profile)
        form.addRow("Custom speed", self.baud)
        form.addRow("", self.tones)
        form.addRow("Restore into", self.out)
        form.addRow("", self.capture)

        self.open = QPushButton("Decode WAV…")
        clean = QPushButton("Clean")
        clean.setToolTip("Forget collected chunks and clear the log. Files on disk are kept.")
        self.open.clicked.connect(self.open_wav)
        clean.clicked.connect(self.ask_clean)
        self.clean_button = clean
        actions = QHBoxLayout()
        for b in (self.open, clean):
            actions.addWidget(b)
        # settings chosen by the user restart the listener; detected ones must not
        for signal in (self.device.activated, self.mode.activated, self.profile.activated,
                       self.auto.clicked, self.capture.clicked, self.baud.valueChanged):
            signal.connect(lambda *_: self.restart())
        self.watchdog = QTimer(self)
        self.watchdog.setInterval(1000)
        self.watchdog.timeout.connect(self.keep_listening)

        self.monitor = SignalMonitor()
        self.analyzer = QCheckBox("Show waveform analyzer")
        self.analyzer.setChecked(True)
        form.addRow("", self.analyzer)
        self.progress = QProgressBar()

        header_box = QGroupBox("Received files")
        self.header = QLabel("Waiting for a file header…")
        self.header.setWordWrap(True)
        self.chunk_label = QLabel()
        self.chunks = FileMap()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.chunks)
        scroll.setMinimumHeight(260)
        inner = QVBoxLayout(header_box)
        inner.addWidget(self.header)
        self.total_bar = QProgressBar()
        self.total_bar.setRange(0, 1000)
        self.total_bar.setValue(0)
        self.total_bar.setFormat("All data: waiting")
        inner.addWidget(self.total_bar)
        self.file_bar, self.eta_label = QProgressBar(), QLabel()
        inner.addWidget(self.file_bar)
        inner.addWidget(self.eta_label)
        inner.addWidget(self.chunk_label)
        inner.addWidget(scroll, 1)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(2000)

        split = QSplitter()
        split.addWidget(header_box)
        split.addWidget(self.log)

        self.next_note = QLabel()
        self.next_note.setWordWrap(True)
        self.next_note.setStyleSheet("font-weight: bold; font-size: 15px; padding: 6px; "
                                     "border-radius: 4px; background: #ffe0a3; color: black;")
        self.next_note.hide()
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addLayout(actions)
        lay.addWidget(self.next_note)
        lay.addWidget(self.monitor, 2)
        self.read_map = MapView()
        self.follow = self.read_map.follow
        lay.addWidget(self.read_map)
        lay.addWidget(self.progress)
        lay.addWidget(split, 3)
        self.analyzer.toggled.connect(self.show_analyzer)
        self.load_devices()
        self.enable_format()
        self.state_path = os.path.join(os.path.dirname(os.path.abspath(library.path)),
                                       "reading_progress.zip")
        self.saved_changes, self.heard_at, self.last_key = 0, -1e9, None
        self.restore_progress()
        self.keeper = QTimer(self)
        self.keeper.setInterval(2000)
        self.keeper.timeout.connect(self.save_progress)
        self.keeper.timeout.connect(self.show_next)
        self.keeper.start()

    def restore_progress(self):
        try:
            self.assembler = readstate.load(self.state_path, "")
        except ValueError as e:     # keep it for inspection, never overwrite it
            os.replace(self.state_path, self.state_path + ".damaged")
            return self.log.appendPlainText(f"ERROR: {e}")
        if not self.assembler:
            return
        for key, row in list(self.assembler.listed.values()):
            number, fid, name, _, chunks, parity, folder = row
            self.chunks.describe(fid, name, chunks, (key, number), bool(folder), parity)
        for fid, f in self.assembler.files.items():
            meta = f.meta or {}
            order = tuple(meta["set"][:2]) if "set" in meta else None
            entry = self.chunks.files.get(fid)
            self.chunks.describe(fid, meta.get("n"), None,
                                 None if entry and entry["order"][0] == 0 else order,
                                 bool(meta.get("d")), meta.get("g", 0) * meta.get("p", 0))
            self.chunks.receive(fid, f.total, set(f.chunks), set(f.bad), set(f.recovered), None,
                                "✔ saved" if f.saved_to else "", set(f.parity), set(f.parity_bad))
            if f.saved_to:
                self.done_ids.add(fid)
        self.chunks.refresh()
        self.show_total()
        self.log.appendPlainText("Carrying on from saved reading progress. 'Clean' discards it.")
        self.show_next()

    def save_progress(self):
        asm = self.assembler
        if not asm or asm.changes == self.saved_changes:
            return
        try:
            changes = asm.changes
            readstate.save(self.state_path, asm)
            self.saved_changes = changes
        except OSError as e:
            self.log.appendPlainText(f"ERROR: reading progress not saved: {e}")

    def show_next(self):
        """Which tape, side and counter to set for what is still missing."""
        text = ""
        if self.assembler:
            fresh = time.monotonic() - self.heard_at < 10
            with self.assembler.lock:
                text = nextpart.text(self.assembler, self.library,
                                     self.locator.where if fresh else None, self.last_key)
        self.next_note.setText(text)
        self.next_note.setVisible(bool(text))

    def ask_clean(self):
        if readstate.unfinished(self.assembler) and QMessageBox.question(
                self, "Clean", "Discard the chunks read so far of unfinished files?") \
                != QMessageBox.Yes:
            return
        self.clean()

    def show_analyzer(self, on):
        """Hide the graphs; the input level and lock lines stay."""
        self.monitor.scope.setVisible(on)
        self.monitor.trend.setVisible(on)
        self.layout().setStretchFactor(self.monitor, 2 if on else 0)

    def load_devices(self):
        self.device.clear()
        try:
            import sounddevice as sd
            self.device.addItem("Default input", None)
            for i, d in enumerate(sd.query_devices()):
                if d["max_input_channels"] > 0:
                    self.device.addItem(f"{d['name']} ({d['max_input_channels']} ch)", i)
        except Exception as e:
            self.device.addItem(f"Audio unavailable: {e}", None)

    def enable_format(self):
        for w in (self.mode, self.profile):
            w.setEnabled(not self.auto.isChecked())
        self.enable_baud()

    def enable_baud(self):
        """Also runs when detection sets the speed: it must not touch the other controls."""
        self.baud.setEnabled(self.profile.isEnabled() and self.profile.currentData() is None)

    def listen_always(self):
        self.always = True
        self.watchdog.start()
        self.keep_listening()

    def keep_listening(self):
        """Also picks up a changed folder, and retries a device that failed or was unplugged."""
        folder = self.out.text()
        if self.assembler and folder and os.path.isdir(folder):
            self.assembler.out_dir = folder
        if self.writing():      # the deck passes our own output back to the input
            return self.pause()
        if self.paused:
            self.paused = False
            self.log.appendPlainText("Writing finished: listening again.")
        if self.always and not (self.worker and self.worker.isRunning()) \
                and time.monotonic() - self.failed_at > 10:
            self.start(None)

    def halt(self):
        """End the current reader. Its queued results are still delivered."""
        if self.worker:
            self.worker.stopping = True
            self.worker.wait(10000)

    def pause(self):
        """Stop the live reader; the watchdog starts it again when writing is over."""
        if self.worker and self.worker.isRunning() and not self.worker.wav:
            self.halt()
            self.paused = True
            self.log.appendPlainText("Listening paused while writing.")

    def restart(self):
        if self.always and not (self.worker and self.worker.isRunning() and self.worker.wav):
            self.halt()
            self.failed_at = -1e9
            self.keep_listening()

    def open_wav(self):
        path = QFileDialog.getOpenFileName(self, "Recording", "", "WAV (*.wav)")[0]
        if path:
            self.halt()         # listening resumes when the file is done
            self.start(path)

    def start(self, wav):
        if self.worker and self.worker.isRunning():     # never two readers at once
            return
        folder = self.out.text()
        try:
            if not folder:
                raise OSError("Choose a folder for restored files.")
            os.makedirs(folder, exist_ok=True)
        except OSError as e:
            self.failed_at = time.monotonic()
            return self.log.appendPlainText(f"ERROR: {e}")
        if self.assembler is None:          # kept between takes so gaps can be filled
            self.assembler = Assembler(folder)
        self.assembler.out_dir = folder
        capture = not wav and self.capture.isChecked()
        self.monitor.trend.clear()
        self.reset_map()
        self.eta.reset()
        self.file_bar.setValue(0)
        self.eta_label.clear()
        auto = self.auto.isChecked()
        self.found_format.setText("Detecting format…" if auto else "")
        profile = None if auto else chosen_profile(self.profile, self.baud.value())
        self.worker = DecodeWorker(self.assembler, profile,
                                   self.mode.currentData(), wav, self.device.currentData(), capture)
        self.worker.status.connect(self.on_status)
        self.worker.detected.connect(self.on_format)
        self.worker.packet.connect(self.on_packet)
        self.worker.listing.connect(self.on_listing)
        self.worker.test_block.connect(self.on_test_block)
        self.worker.message.connect(self.on_message)
        self.worker.take_started.connect(self.eta.reset)
        self.worker.progress_done.connect(lambda: self.progress.setValue(100))
        self.worker.start()

    def on_message(self, text):
        if text.startswith("ERROR"):
            self.failed_at = time.monotonic()
        self.log.appendPlainText(text)

    def stop(self):
        """Only when the program closes."""
        self.always = False
        self.watchdog.stop()
        if self.worker:
            self.worker.stopping = True

    def clean(self):
        if self.worker:
            for signal in (self.worker.status, self.worker.packet, self.worker.listing,
                           self.worker.message, self.worker.detected, self.worker.test_block,
                           self.worker.progress_done, self.worker.take_started):
                signal.disconnect()     # nothing still queued may come back
            self.halt()
            self.worker = None
        self.assembler, self.current, self.done_ids = None, None, set()
        readstate.forget(self.state_path)
        self.saved_changes, self.last_key = 0, None
        self.next_note.hide()
        self.header.setText("Waiting for a file header…")
        self.found_format.clear()
        self.chunk_label.clear()
        self.chunks.clear()
        self.show_total()
        self.listed, self.seeded = set(), None
        self.log.clear()
        self.monitor.clear()
        self.monitor.trend.clear()
        self.progress.setValue(0)
        self.reset_map()
        self.eta.reset()
        self.file_bar.setValue(0)
        self.eta_label.clear()
        self.failed_at = -1e9
        self.keep_listening()

    def on_format(self, mode, profile):
        text = f"Detected: {MODE_NAMES[mode]}, {profile.name}"
        self.found_format.setText(text)
        self.log.appendPlainText(text)
        self.mode.setCurrentIndex(self.mode.findData(mode))
        self.profile.setCurrentIndex(self.profile.findText(profile.name))

    def show_eta(self, now):
        if self.eta.fid is None:
            return
        left = self.eta.left(now)
        text = f"About {clock(left)} of this file left on tape" if left else "End of file reached"
        if self.eta.shuffled:       # any chunk may come at any time
            text = "Chunks are in random order: no time estimate"
        self.eta_label.setText(("Verified. " if self.eta.fid in self.done_ids else "") + text)

    def show_total(self):
        """Chunks held, data and parity, of all that is expected: the order does not matter."""
        got, expected = self.chunks.counts()
        self.total_bar.setValue(got * 1000 // expected if expected else 0)
        self.total_bar.setFormat(f"All data: {got}/{expected} chunks  %p%" if expected
                                 else "All data: waiting")
        if self.current is not None:
            got, expected = self.chunks.counts(self.current)
            self.file_bar.setValue(got * 100 // expected if expected else 0)

    def reset_map(self):
        self.locator.reset()
        self.audio_blocks, self.audio_spans, self.audio_time = [], [], 0.0
        self.chunk_bytes = 256
        self.match, self.failed_reads = None, 0     # indexed recording recognised
        self.signal_at, self.data_at = None, -1.0   # last test signal block, last file packet
        self.signal_seen = None
        self.read_map.bar.show_tape(None)
        self.read_map.note.setText("Position: waiting for the first block")

    def note_packet(self, channel, p, meta, fid, now, profile):
        """Keep the block for the map and try to place it on a mapped tape."""
        if p.ok and p.ptype != T_META and p.offset is None:
            self.chunk_bytes = len(p.payload)
        size = len(p.payload) if p.ok else self.chunk_bytes
        if p.ok and p.offset is not None:
            size += PIECE.size
        seconds = (size + PACKET_OVERHEAD) * 11 * profile.bit_units / (2 * profile.mark_freq)
        where = ("L", "R") if channel == "±" else (channel,)
        self.audio_blocks.append((now - seconds, now, where, KIND_COLORS[p.ptype],
                                  "done" if p.ok else "bad"))
        del self.audio_blocks[:-20000]
        self.audio_time = max(self.audio_time, now)
        self.data_at = now
        self.locator.packet(fid, meta, p, channel, now)
        self.match = self.locator.where or self.match or self.locator.recording(fid, meta)
        self.failed_reads += not p.ok
        self.show_map()

    def on_test_block(self, signal, index, now):
        self.signal_at = signal, index, now
        self.audio_time = max(self.audio_time, now)
        if signal != self.signal_seen:
            self.signal_seen = signal
            sides = self.library.signal_sides(signal)
            self.log.appendPlainText(
                "Test signal of " + ", ".join(t.key for t in sides) if sides else
                "Test signal that belongs to no mapped side")
        self.show_map()

    def show_test_signal(self):
        """Head cursor from the block number alone: no recording or start point needed."""
        signal, index, now = self.signal_at
        seconds = signal_position(index) + min(max(0.0, self.audio_time - now), 1.0)
        bar, note = self.read_map.bar, self.read_map.note
        sides = self.library.signal_sides(signal)
        if not sides:
            bar.show_audio(self.audio_time, self.audio_spans, self.audio_blocks, self.audio_time)
            return note.setText(
                f"Test signal index {index}, {clock(int(seconds))} into it. No mapped side is "
                "linked to this signal; map the side again to link it.")
        tape = sides[0]
        seconds = min(seconds + tape.signal_offset(signal), tape.d["duration"])
        if bar.source != ("tape", tape.key) or bar.tape is not tape:
            bar.show_tape(tape)
        bar.set_overlay([], [])
        bar.set_head(seconds)
        text = (f"Test signal on {tape.key}, index {index}, "
                f"counter ≈{tape.counter_at(seconds):.0f}")
        if len(sides) > 1:      # one saved WAV recorded on several sides
            text += "  ·  same signal also on " + ", ".join(t.key for t in sides[1:])
        note.setText(text)

    def show_map(self):
        """The stored map of a recognised recording with read errors on it; else the audio.
        While leftover test signal plays, the map of its side."""
        if self.signal_at and self.signal_at[2] >= self.data_at:
            return self.show_test_signal()
        bar, found = self.read_map.bar, self.locator.where or self.match
        tape = found and self.library.tapes.get(found[0])
        usage = tape and next((u for u in tape.d["usage"] if u["start"] == found[1]), None)
        if not usage:
            if self.audio_time:
                bar.show_audio(self.audio_time, self.audio_spans, self.audio_blocks,
                               self.audio_time)
                self.read_map.note.setText(
                    "Not (yet) matched to a recording on a mapped tape: showing the audio read")
            return
        if bar.source != ("tape", tape.key) or bar.tape is not tape:
            bar.show_tape(tape)
        stored = unpack(usage.get("blocks", ""))
        errors = self.locator.errors(found, stored)
        bar.set_overlay([(usage["start"], usage["end"])] if stored else [],
                        [(b[0], b[1], lanes(b[2], usage.get("mode")), KIND_COLORS[b[3]],
                          "bad" if b in errors else "done") for b in stored])
        if self.locator.where:
            head = min(self.locator.head(self.audio_time), usage["end"])
            bar.set_head(head)
            text = f"Reading {tape.key}, counter ≈{tape.counter_at(head):.0f}"
        else:
            bar.set_head(None)
            text = f"Found on {tape.key}, counter ≈{tape.counter_at(usage['start']):.0f} onwards"
        if stored:
            text += f"  ·  {len(errors)} read error(s)" if errors else "  ·  no read errors"
        elif self.failed_reads:
            text += (f"  ·  {self.failed_reads} read error(s), not placed: no block layout "
                     "was stored for this recording")
        self.read_map.note.setText(text)

    def on_status(self, st):
        self.audio_time, self.audio_spans = st["audio_time"], st["spans"]
        self.show_map()
        self.show_eta(st["audio_time"])
        self.monitor.show_status(st)
        if st["progress"] is not None:
            self.progress.setValue(int(st["progress"] * 100))

    def on_listing(self, key, listing):
        """The contents list read from tape: every file of the set, heard or not."""
        count, files, inside = listing
        ids = {}
        for number, fid, name, size, chunks, parity, folder in files:
            self.chunks.describe(fid, name, chunks, (key, number), bool(folder), parity)
            ids[number] = fid
        for number, name in inside:     # may arrive in a later packet than its archive
            fid = ids.get(number) or next((i for i, e in self.chunks.files.items()
                                           if e["order"] == self.chunks.order_key(key, number)), None)
            if fid is not None:
                self.chunks.inside(fid, name)
        if key not in self.listed:
            self.listed.add(key)
            self.log.appendPlainText(f"Contents list found: {count} file(s) and folder(s)")
        self.chunks.refresh()
        self.show_total()

    def seed_from_index(self):
        """Recordings without a contents list: show what the tape map knows about them."""
        if not self.match or self.match == self.seeded:
            return
        self.seeded = self.match
        tape = self.library.tapes.get(self.match[0])
        usage = tape and next((u for u in tape.d["usage"] if u["start"] == self.match[1]), None)
        if not usage:
            return
        totals = {}
        for block in unpack(usage.get("blocks", "")):
            if block[3] == T_DATA:
                totals[block[4]] = max(totals.get(block[4], 0), block[5] + 1)
        folders = {f["name"] for f in usage.get("files", []) if f.get("folder")}
        for local, f in usage.get("ids", {}).items():
            e = self.chunks.files.get(f["id"])
            if f["id"] is not None and not (e and e["name"]):
                self.chunks.describe(f["id"], f["name"], totals.get(local),
                                     (-1, int(local)), f["name"] in folders)

    def on_packet(self, channel, p, snap):
        fid, total, meta, have, bad, saved, error, recovered, now, profile, mode, parity, parity_bad = snap
        self.current = fid
        self.heard_at = time.monotonic()
        self.eta.update(fid, meta, total, p, profile, mode, now)
        self.note_packet(channel, p, meta, fid, now, profile)
        self.show_eta(now)
        kind = {T_DATA: f"chunk {p.index}", T_PARITY: f"parity {p.index}"}.get(p.ptype, "file header")
        if p.ok and p.offset is not None:
            kind += f" (bytes {p.offset}-{p.offset + len(p.payload) - 1} of {p.length})"
        self.log.appendPlainText(f"[{channel}] {fid:08X} {kind} {'OK' if p.ok else 'CRC ERROR'}")
        if meta:
            stamp = datetime.fromtimestamp(meta.get("m", 0))
            self.header.setText(
                f"<b>{_escape(meta.get('n', '?'))}</b><br>ID {fid:08X} · {meta.get('s')} bytes "
                f"→ {meta.get('z')} ({meta.get('c')})<br>modified {stamp:%Y-%m-%d %H:%M}<br>"
                f"SHA-256 {str(meta.get('h'))[:32]}…"
                + (f"<br>Entry {meta['set'][1] + 1} of {meta['set'][2]}" if "set" in meta else "")
                + ("<br>Empty folder" if meta.get("d") else ""))
        else:
            self.header.setText(f"ID {fid:08X}: data arriving, header not seen yet")
        latest = p.index if p.ptype == T_DATA else None
        if meta:        # the header names the file when no contents list did
            order = tuple(meta["set"][:2]) if "set" in meta else None
            entry = self.chunks.files.get(fid)
            self.chunks.describe(fid, meta.get("n"), None,
                                 None if entry and entry["order"][0] == 0 else order,
                                 bool(meta.get("d")), meta.get("g", 0) * meta.get("p", 0))
        self.chunks.receive(fid, total, have, bad, recovered, latest,
                            "✔ saved" if saved else "✖ failed" if error else "",
                            parity, parity_bad, p.index if p.ptype == T_PARITY else None)
        self.seed_from_index()
        if self.locator.where:
            self.last_key = self.locator.where[0]
        self.chunks.refresh()
        self.show_total()
        self.chunk_label.setText(f"This file: chunks {len(have)}/{total}, parity {len(parity)}/"
                                 f"{self.chunks.files[fid]['parity']}, bad {len(bad) + len(parity_bad)}, "
                                 f"rebuilt {len(recovered)}")
        if fid not in self.done_ids and (saved or error):
            self.done_ids.add(fid)
            self.log.appendPlainText(f"✔ Verified and saved: {saved}" if saved else f"✖ {error}")
            if saved:
                self.verified.emit(meta["h"], meta["n"])


def _escape(text):
    return str(text).replace("&", "&amp;").replace("<", "&lt;")
