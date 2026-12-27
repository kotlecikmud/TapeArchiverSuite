"""Streams a 16-bit WAV to the sound card, so long recordings are never held in memory."""
import wave


def restart_audio():
    """Reload PortAudio, as a program restart would. No stream may be open."""
    import sounddevice as sd
    sd._terminate()         # sounddevice has no public call for this
    sd._initialize()


class Player:
    def __init__(self):
        self.stream = self.wav = None
        self.latency = 0.0

    def play(self, path, device=None):
        import sounddevice as sd
        self.stop()
        w = self.wav = wave.open(path, "rb")
        size = 2 * w.getnchannels()

        def callback(out, frames, time, status):
            data = w.readframes(frames)
            out[:len(data)] = data
            if len(data) < frames * size:
                out[len(data):] = b"\0" * (frames * size - len(data))
                raise sd.CallbackStop

        seconds = w.getnframes() / w.getframerate()
        self.stream = sd.RawOutputStream(samplerate=w.getframerate(), channels=w.getnchannels(),
                                         dtype="int16", device=device, latency="high",
                                         callback=callback)
        self.stream.start()
        self.latency = self.stream.latency
        return seconds

    def play_blocks(self, blocks, rate, device=None):
        """Play int16 stereo pieces from an iterator, which may be endless."""
        import sounddevice as sd
        self.stop()
        pending = bytearray()

        def callback(out, frames, time, status):
            need = frames * 4
            while len(pending) < need:
                block = next(blocks, None)
                if block is None:
                    out[:] = bytes(pending).ljust(need, b"\0")
                    raise sd.CallbackStop
                pending.extend(block.tobytes())
            out[:] = bytes(pending[:need])
            del pending[:need]

        self.stream = sd.RawOutputStream(samplerate=rate, channels=2, dtype="int16",
                                         device=device, latency="high", callback=callback)
        self.stream.start()
        self.latency = self.stream.latency

    def stop(self):
        if self.stream:
            self.stream.abort()
            self.stream.close()
        if self.wav:
            self.wav.close()
        self.stream = self.wav = None
