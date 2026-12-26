import os
import queue
import time
import wave
from datetime import datetime

import numpy as np
from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout,
                               QGroupBox, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit,
                               QProgressBar, QPushButton, QScrollArea, QSplitter, QVBoxLayout,
                               QWidget)

from ..container import T_DATA, T_MAP, T_PARITY, Assembler, extract_legacy
from ..demodulator import AutoDecoder, Decoder, read_wav
from ..progress import Eta, clock
from ..profiles import CLOCK, MODE_NAMES
from .widgets import ChunkMap, Countdown, PathRow, Scope, Trend, chosen_profile, mode_box, profile_box


class DecodeWorker(QThread):
    """Runs the demodulator on a WAV file or on the live input."""
    status = Signal(dict)
    packet = Signal(str, object, object)    # channel, Packet, file snapshot
    message = Signal(str)
    progress_done = Signal()
    detected = Signal(str, object)      # channel mode, Profile

    def __init__(self, assembler, profile, mode, wav=None, device=None, capture=None):
        super().__init__()
        self.asm, self.profile, self.mode = assembler, profile, mode
        self.wav, self.device, self.capture = wav, device, capture
        self.stopping = False
        self.last_ui = 0.0
        self.packets = self.bad = 0
        self.samples = 0
        self.last_speed = None
        self.last_format = None

    def run(self):
        try:
            self._run_file() if self.wav else self._run_live()
        except Exception as e:
            self.message.emit(f"ERROR: {e}")

    def _start(self, rate):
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
            if p.ptype == T_MAP:        # test signal, not a file
                continue
            self.packets += 1
            self.bad += not p.ok
            f = self.asm.add(p)
            snap = (f.file_id, f.total, dict(f.meta or {}), set(f.chunks), set(f.bad),
                    f.saved_to, f.error, set(f.recovered),
                    self.samples / self.dec.rate, self.profile or self.dec.detected[1],
                    self.mode if self.profile else self.dec.detected[0])
            self.packet.emit(channel, p, snap)

    def _block(self, x, progress=None):
        self.samples += len(x)
        self._handle(self.dec.feed(x))
        st = self.dec.status()
        if st["speed"]:
            self.last_speed = st["speed"]
        now = time.monotonic()
        if now - self.last_ui >= 0.05:
            self.last_ui = now
            st["progress"] = progress
            st["audio_time"] = self.samples / self.dec.rate
            count = int(self.dec.rate * 0.012)
            st["mode"] = self.dec.mode
            names = ["L", "CLK (R)" if self.dec.mode == CLOCK else "R"]
            st["traces"] = [(names[i], f.scope[-count:].copy())
                            for i, f in enumerate(self.dec.fronts)]
            self.status.emit(st)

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
        if self.profile is None and not self.packets:
            self.message.emit("No format detected. For recordings from the old script, turn off "
                              "automatic detection and use Custom frequency.")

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
        if self.capture:
            rec = wave.open(self.capture, "wb")
            rec.setnchannels(channels)
            rec.setsampwidth(2)
            rec.setframerate(rate)
        try:
            with sd.InputStream(samplerate=rate, device=self.device, channels=channels,
                                dtype="float32", blocksize=1024, callback=callback):
                self.message.emit(f"Listening at {rate} Hz, {channels} channel(s).")
                reported = 0
                while not self.stopping or not q.empty():
                    try:
                        x = q.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    if rec:
                        rec.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
                    self._block(x)
                    if overflows[0] != reported:
                        reported = overflows[0]
                        self.message.emit(f"WARNING: input overflow ×{reported}")
                    if self.stopping:
                        break
            self._finish()
        finally:
            if rec:
                rec.close()


class DecodeTab(QWidget):
    verified = Signal(str, str)

    def __init__(self):
        super().__init__()
        self.worker = None
        self.assembler = None
        self.current = None
        self.done_ids = set()
        self.eta = Eta()

        self.device = QComboBox()
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.load_devices)
        dev_row = QHBoxLayout()
        dev_row.addWidget(self.device, 1)
        dev_row.addWidget(refresh)
        self.mode, self.profile = mode_box(), profile_box()
        self.auto = QCheckBox("Detect channel mode and speed automatically")
        self.auto.setChecked(True)
        self.auto.toggled.connect(lambda: self.set_running(False))
        self.found_format = QLabel()
        self.custom = QDoubleSpinBox()
        self.custom.setRange(300, 20000)
        self.custom.setValue(1200)
        self.out = PathRow("dir", os.path.join(os.path.expanduser("~"), "tape_restored"))
        self.capture = QCheckBox("Also save the live input as WAV (to re-decode later)")
        self.capture.setChecked(True)
        form = QFormLayout()
        form.addRow("Input device", dev_row)
        form.addRow("Format", self.auto)
        form.addRow("", self.found_format)
        form.addRow("Channel mode", self.mode)
        form.addRow("Speed", self.profile)
        form.addRow("Custom space tone (Hz)", self.custom)
        form.addRow("Restore into", self.out)
        form.addRow("", self.capture)

        self.live = QPushButton("● Listen live")
        self.open = QPushButton("Decode WAV…")
        self.stop_button = QPushButton("■ Stop")
        clear = QPushButton("New session")
        self.countdown = QCheckBox("5 s countdown before listening")
        form.addRow("", self.countdown)
        self.delay = Countdown(self.live)
        self.delay.finished.connect(lambda: self.start(None))
        self.live.clicked.connect(self.listen)
        self.open.clicked.connect(self.open_wav)
        self.stop_button.clicked.connect(self.stop)
        clear.clicked.connect(self.clear)
        self.clear_button = clear
        actions = QHBoxLayout()
        for b in (self.live, self.open, self.stop_button, clear):
            actions.addWidget(b)

        self.scope, self.trend = Scope(), Trend()
        self.levels = QLabel("Input: —")
        self.clock = QLabel("Clock / speed: no signal")
        self.progress = QProgressBar()

        header_box = QGroupBox("File being received")
        self.header = QLabel("Waiting for a file header…")
        self.header.setWordWrap(True)
        self.chunk_label = QLabel()
        self.chunks = ChunkMap()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.chunks)
        inner = QVBoxLayout(header_box)
        inner.addWidget(self.header)
        self.file_bar, self.eta_label = QProgressBar(), QLabel()
        inner.addWidget(self.file_bar)
        inner.addWidget(self.eta_label)
        inner.addWidget(self.chunk_label)
        inner.addWidget(scroll)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(2000)

        split = QSplitter()
        split.addWidget(header_box)
        split.addWidget(self.log)

        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addLayout(actions)
        lay.addWidget(self.scope, 2)
        lay.addWidget(self.levels)
        lay.addWidget(self.clock)
        lay.addWidget(self.trend)
        lay.addWidget(self.progress)
        lay.addWidget(split, 3)
        self.load_devices()
        self.set_running(False)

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

    def set_running(self, running):
        for w in (self.live, self.open, self.clear_button, self.device, self.out, self.auto):
            w.setEnabled(not running)
        for w in (self.mode, self.profile, self.custom):
            w.setEnabled(not running and not self.auto.isChecked())
        self.stop_button.setEnabled(running)

    def listen(self):
        self.delay.start(self.countdown.isChecked())
        if self.delay.active:
            for w in (self.open, self.clear_button):
                w.setEnabled(False)
            self.stop_button.setEnabled(True)

    def open_wav(self):
        path = QFileDialog.getOpenFileName(self, "Recording", "", "WAV (*.wav)")[0]
        if path:
            self.start(path)

    def start(self, wav):
        folder = self.out.text()
        if not folder:
            return QMessageBox.warning(self, "Decode", "Choose a folder for restored files.")
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as e:
            return QMessageBox.critical(self, "Decode", str(e))
        if self.assembler is None:          # kept between takes so gaps can be filled
            self.assembler = Assembler(folder)
        self.assembler.out_dir = folder
        capture = None
        if not wav and self.capture.isChecked():
            capture = os.path.join(folder, f"capture_{datetime.now():%Y%m%d_%H%M%S}.wav")
        self.trend.clear()
        self.eta.reset()
        self.file_bar.setValue(0)
        self.eta_label.clear()
        auto = self.auto.isChecked()
        self.found_format.setText("Detecting format…" if auto else "")
        profile = None if auto else chosen_profile(self.profile, self.custom.value())
        self.worker = DecodeWorker(self.assembler, profile,
                                   self.mode.currentData(), wav, self.device.currentData(), capture)
        self.worker.status.connect(self.on_status)
        self.worker.detected.connect(self.on_format)
        self.worker.packet.connect(self.on_packet)
        self.worker.message.connect(self.log.appendPlainText)
        self.worker.progress_done.connect(lambda: self.progress.setValue(100))
        self.worker.finished.connect(lambda: self.set_running(False))
        self.set_running(True)
        self.worker.start()

    def stop(self):
        if self.delay.active:
            self.delay.cancel()
            self.set_running(False)
        if self.worker:
            self.worker.stopping = True

    def clear(self):
        self.assembler, self.current, self.done_ids = None, None, set()
        self.header.setText("Waiting for a file header…")
        self.chunk_label.clear()
        self.chunks.set_state(0, set(), set(), -1)
        self.log.clear()
        self.eta.reset()
        self.file_bar.setValue(0)
        self.eta_label.clear()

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
        self.file_bar.setValue(int(self.eta.fraction * 100))
        text = f"About {clock(left)} of this file left on tape" if left else "End of file reached"
        self.eta_label.setText(("Verified. " if self.eta.fid in self.done_ids else "") + text)

    def on_status(self, st):
        self.show_eta(st["audio_time"])
        self.scope.show_traces(st["traces"])
        parts = []
        for name, c in zip(("L", "R"), st["channels"]):
            text = f"{name}: peak {c['env']:.3f}, auto gain {c['gain_db']:+.0f} dB" \
                if c["signal"] else f"{name}: silence"
            if c["clipped"]:
                text += "  ⚠ CLIPPING, lower the source volume"
            parts.append(text)
        self.levels.setText("Input   " + "   |   ".join(parts))
        sp = st["speed"]
        kind = "Clock" if st["mode"] == CLOCK else "Speed (from data)"
        if sp:
            text = f"{kind}: LOCKED, offset {sp['offset']:+.2f} %, variability {sp['flutter']:.2f} %"
            if st.get("skew_us") is not None:
                text += f", L↔R skew {st['skew_us']:+.0f} µs"
            self.trend.add(sp["offset"])
        else:
            text = f"{kind}: no lock"
        self.clock.setText(text + f", framing errors {st['framing_errors']}")
        if st["progress"] is not None:
            self.progress.setValue(int(st["progress"] * 100))

    def on_packet(self, channel, p, snap):
        fid, total, meta, have, bad, saved, error, recovered, now, profile, mode = snap
        self.eta.update(fid, meta, total, p, profile, mode, now)
        self.show_eta(now)
        kind = {T_DATA: f"chunk {p.index}", T_PARITY: f"parity {p.index}"}.get(p.ptype, "file header")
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
        latest = p.index if p.ptype == T_DATA else self.chunks.latest
        self.chunks.set_state(total, have, bad, latest, recovered)
        self.chunk_label.setText(f"Chunks {len(have)}/{total}, bad {len(bad)}, "
                                 f"rebuilt {len(recovered)}"
                                 + (f", last ID {latest}" if latest >= 0 else ""))
        if fid not in self.done_ids and (saved or error):
            self.done_ids.add(fid)
            self.log.appendPlainText(f"✔ Verified and saved: {saved}" if saved else f"✖ {error}")
            if saved:
                self.verified.emit(meta["h"], meta["n"])


def _escape(text):
    return str(text).replace("&", "&amp;").replace("<", "&lt;")
