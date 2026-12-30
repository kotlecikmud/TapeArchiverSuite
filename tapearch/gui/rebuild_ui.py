"""Button flow of 'Rebuild map from tape'."""
from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox

from ..demodulator import read_wav
from ..rebuild import Rebuilder


class RebuildWorker(QThread):
    status = Signal(str)
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, wav, device):
        super().__init__()
        self.wav, self.device, self.stopping = wav, device, False

    def run(self):
        try:
            if self.wav:
                rate, blocks = read_wav(self.wav, 16384)
                rebuild = Rebuilder(rate)
                for x in blocks:
                    if self.stopping:
                        break
                    rebuild.feed(x)
                    self.report(rebuild)
            else:
                import sounddevice as sd
                rebuild = Rebuilder(48000)
                with sd.InputStream(samplerate=48000, device=self.device, channels=2,
                                    dtype="float32") as stream:
                    while not self.stopping:
                        rebuild.feed(stream.read(4800)[0])
                        self.report(rebuild)
            self.done.emit(rebuild.result())
        except Exception as e:              # shown to the user
            self.failed.emit(str(e))

    def report(self, rebuild):
        self.status.emit(f"Rebuilding: {rebuild.samples / rebuild.rate:.0f} s heard, "
                         f"{sum(f[3].ok for f in rebuild.found)} blocks read")


def choose_source(parent, device):
    """A worker reading a WAV or the live input; None if cancelled."""
    answer = QMessageBox.question(
        parent, "Rebuild map", "Read from a WAV capture of the whole side?\n\nNo = listen live: "
        "rewind to the start counter, press Yes/No here, then Play. Do not pause the deck. "
        "Press Finish after the last sound.",
        QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel)
    if answer == QMessageBox.Cancel:
        return None
    wav = None
    if answer == QMessageBox.Yes:
        wav = QFileDialog.getOpenFileName(parent, "Capture of the side", "", "WAV (*.wav)")[0]
        if not wav:
            return None
    return RebuildWorker(wav, device)
