"""Streaming KCS demodulator: auto gain, speed tracking, optional clock channel."""
import wave
from collections import deque

import numpy as np

from .container import T_DATA, T_MAP, PacketParser
from .profiles import CANCEL, CLOCK, MONO, PROFILES, STEREO


class FrontEnd:
    """DC removal, automatic gain and hysteresis zero-crossing detection."""
    GATE = 0.004        # below this peak level the input counts as silence
    TAIL = 512

    def __init__(self, rate, profile):
        self.win = 2 * max(2, int(round(rate / profile.space_freq)))
        self.hop = max(16, int(rate * 0.005))
        self.decay = float(np.exp(-self.hop / (rate * 0.25)))
        self.history = np.zeros(self.win - 1)
        self.tail = np.zeros(self.TAIL)
        self.env, self.state, self.base = 0.0, 0, 0
        self.loudest, self.signal = 0.0, False
        self.fade = float(np.exp(-self.hop / (rate * 10.0)))
        self.gain, self.clipped, self.scope = 1.0, False, np.zeros(1)

    def process(self, x):
        """Return the positions (in samples, fractional) of signal transitions."""
        if not len(x):
            return np.empty(0)
        self.clipped = bool(np.max(np.abs(x)) >= 0.99)
        buf = np.concatenate((self.history, x))
        csum = np.concatenate(([0.0], np.cumsum(buf)))
        mean = (csum[self.win:] - csum[:-self.win]) / self.win
        y = buf[self.win // 2: self.win // 2 + len(mean)] - mean
        self.history = buf[-(self.win - 1):]

        th = np.empty(len(y))
        for i in range(0, len(y), self.hop):
            seg = y[i:i + self.hop]
            self.env = max(float(np.max(np.abs(seg))), self.env * self.decay ** (len(seg) / self.hop))
            # Squelch relative to the recording, so tape hiss after it is not decoded.
            self.loudest = max(self.env, self.loudest * self.fade)
            self.signal = self.env > max(self.GATE, 0.08 * self.loudest)
            th[i:i + len(seg)] = 0.18 * self.env if self.signal else np.inf
        self.gain = min(0.8 / max(self.env, 1e-6), 200.0)
        self.scope = np.clip(y * self.gain, -1, 1)

        s = np.where(y > th, 1, np.where(y < -th, -1, 0))
        nz = np.flatnonzero(s)
        yy = np.concatenate((self.tail, y))
        edges = np.empty(0)
        if len(nz):
            vals = s[nz]
            trig = nz[vals != np.concatenate(([self.state], vals[:-1]))] + self.TAIL
            self.state = int(vals[-1])
            sign = yy >= 0
            zc = np.flatnonzero(sign[1:] != sign[:-1]) + 1
            if len(zc) and len(trig):
                i = zc[np.maximum(np.searchsorted(zc, trig, "right") - 1, 0)]
                a, b = yy[i - 1], yy[i]
                frac = np.divide(a, a - b, out=np.zeros(len(i)), where=a != b)
                edges = i - 1 + frac + self.base - self.TAIL
        self.tail = yy[-self.TAIL:]
        self.base += len(y)
        return edges


class Uart:
    """Recovers 8N2 bytes from a stream of short (1 unit) and long (2 unit) half-cycles."""

    def __init__(self, bit_units):
        self.b = bit_units
        self.errors = 0
        self.reset()

    def reset(self):
        self.pos = None

    def feed(self, units, out):
        if self.pos is None:
            if units != 2:
                return
            self.pos, self.zero = 0, [0] * 10
        if units == 2:
            for u in (self.pos, self.pos + 1):
                if u < 10 * self.b:
                    self.zero[u // self.b] += 1
        self.pos += units
        if self.pos >= 10 * self.b:
            bits = [0 if z * 2 > self.b else 1 for z in self.zero]
            if bits[0] == 0 and bits[9] == 1:
                out.append(sum(bit << i for i, bit in enumerate(bits[1:9])))
            else:
                self.errors += 1
            self.pos = None


class SpeedMeter:
    def __init__(self, nominal):
        self.nominal = nominal
        self.periods = deque(maxlen=4000)

    def status(self):
        if len(self.periods) < 200:
            return None
        p = np.fromiter(self.periods, float)
        blocks = p[:len(p) // 50 * 50].reshape(-1, 50).mean(axis=1)
        return {"offset": (self.nominal / p.mean() - 1) * 100,
                "flutter": blocks.std() / blocks.mean() * 100}


class DataChannel:
    def __init__(self, profile, half, track):
        """half: expected length of one unit, in samples or clock cycles."""
        self.nominal = self.half = half
        self.track = track
        self.last = None
        self.uart = Uart(profile.bit_units)
        self.parser = PacketParser()
        self.speed = SpeedMeter(half)
        self.raw = None
        self.bits, self.extra = profile.bit_units, []       # bits: of the latest good packet
        # 300, 600 and 1200 baud share their tones, so read all three side by side:
        # the speed may change from one packet to the next
        if track and profile.space_freq == 1200 and profile.space_cycles in (1, 2, 4):
            self.extra = [(Uart(b), PacketParser()) for b in (4, 8, 16) if b != profile.bit_units]

    def process(self, times):
        out = bytearray()
        more = [bytearray() for _ in self.extra]
        for t in times:
            if self.last is None:
                self.last = t
                continue
            d, self.last = t - self.last, t
            r = d / self.half
            if 0.5 <= r < 1.5:
                n = 1
            elif 1.5 <= r <= 2.7:
                n = 2
            else:
                self.uart.reset()
                for uart, _ in self.extra:
                    uart.reset()
                continue
            if self.track:
                self.half += 0.04 * (d / n - self.half)
                self.half = min(max(self.half, 0.7 * self.nominal), 1.4 * self.nominal)
                self.speed.periods.append(d / n)
            self.uart.feed(n, out)
            for (uart, _), buf in zip(self.extra, more):
                uart.feed(n, buf)
        if self.raw is not None:
            self.raw += out
        found = self._tag(self.uart, self.parser.feed(out))
        for (uart, parser), buf in zip(self.extra, more):
            found += self._tag(uart, parser.feed(buf))
        return found

    def _tag(self, uart, packets):
        if any(p.ok for p in packets):
            self.bits = uart.b
        return packets

    def flush(self):
        return self.parser.flush() + [p for _, parser in self.extra for p in parser.flush()]

    @property
    def errors(self):
        """Framing errors at the speed now being read."""
        return next((u.errors for u, _ in [(self.uart, None), *self.extra] if u.b == self.bits), 0)


class Decoder:
    """Feed it (frames, channels) float blocks; it returns [(channel name, Packet)].

    Noise cancelling mode reads (L - R) / 2, where noise common to both channels drops out
    and the signal (inverted on R) adds up. L and R are also read alone, so one dead channel
    loses nothing; a packet found more than once is reported once, as channel "±".
    All three are low-passed first: noise above the signal causes false zero crossings.
    """
    SAME = 0.25         # seconds within which two reads are the same packet

    def __init__(self, rate, profile, mode, keep_raw=False):
        self.rate, self.profile, self.mode = rate, profile, mode
        self.names = ["L", "R"] if mode == STEREO else ["±"] * 3 if mode == CANCEL else ["L"]
        count = 3 if mode == CANCEL else 2 if mode in (STEREO, CLOCK) else 1
        self.inputs = 1 if mode == MONO else 2          # channels the sound card must deliver
        self.labels = (["L−R", "L", "R"] if mode == CANCEL else
                       ["L", "CLK (R)"] if mode == CLOCK else ["L", "R"])[:count]
        self.samples, self.seen, self.held = 0, {}, {}
        width = max(1, round(0.7 * rate / (2 * profile.mark_freq)))     # of a mark half-cycle
        self.smooth = np.ones(width) / width
        self.past = [np.zeros(width - 1) for _ in range(count)]
        self.fronts = [FrontEnd(rate, profile) for _ in range(count)]
        if mode == CLOCK:
            # Time is measured in clock cycles, so tape speed cancels out.
            self.data = [DataChannel(profile, 0.25, track=False)]
            self.half = rate / (2 * profile.space_freq)
            self.clock_speed = SpeedMeter(self.half)
            self.ct, self.cp = np.empty(0), np.empty(0)
            self.pending = np.empty(0)
            self.skew = None
            self.recent = deque(maxlen=9)
        else:
            self.data = [DataChannel(profile, rate / (2 * profile.mark_freq), True)
                         for _ in self.names]
        if keep_raw:
            self.data[0].raw = bytearray()

    def feed(self, block):
        if block.shape[1] < self.inputs:
            raise ValueError("This mode needs a stereo input")
        if self.mode == CANCEL:
            left, right = block[:, 0].astype(float), block[:, 1].astype(float)
            streams = [(left - right) / 2, left, right]
            if len(left):
                for i, x in enumerate(streams):
                    joined = np.concatenate((self.past[i], x))
                    streams[i] = np.convolve(joined, self.smooth, "valid")
                    self.past[i] = joined[len(x):]
        else:
            streams = [block[:, i].astype(float) for i in range(len(self.fronts))]
        edges = [f.process(x) for f, x in zip(self.fronts, streams)]
        if self.mode == CLOCK:
            edges = [self._to_clock_time(edges[0], edges[1])]
        found = [(name, p) for name, ch, e in zip(self.names, self.data, edges)
                 for p in ch.process(e)]
        if self.mode != CANCEL:
            return found
        self.samples += len(block)
        return self._once(found)

    def _once(self, found, last=False):
        """Drop repeats between the three reads. A bad copy waits for a good one."""
        now, out = self.samples / self.rate, []
        for name, p in found:
            key = (p.ptype, p.file_id, p.index, p.offset)
            if now - self.seen.get(key, -1e9) < self.SAME:
                continue
            if p.ok:
                self.seen[key] = now
                self.held.pop(key, None)
                out.append((name, p))
            else:
                self.held.setdefault(key, (now, name, p))
        for key, (since, name, p) in list(self.held.items()):
            if last or now - since >= self.SAME:
                del self.held[key]
                out.append((name, p))
        return out

    def _to_clock_time(self, data, clock):
        times, phases = list(self.ct[-1:]), list(self.cp[-1:])
        for t in clock:
            if not times:
                times.append(t)
                phases.append(0.0)
                continue
            d = t - times[-1]
            if d < 1:           # two triggers on one crossing
                continue
            # The clock is one steady tone, so the median interval locks at any speed.
            self.recent.append(d)
            self.half = float(np.median(self.recent))
            n = max(1, int(round(d / self.half)))
            if n == 1:
                self.clock_speed.periods.append(d)
            times.append(t)
            phases.append(phases[-1] + 0.5 * n)
        self.ct = np.concatenate((self.ct[:-1], times))
        self.cp = np.concatenate((self.cp[:-1], phases))
        self.pending = np.concatenate((self.pending, data))
        if not len(self.ct):
            self.pending = self.pending[-20000:]
            return np.empty(0)
        ready = self.pending[self.pending <= self.ct[-1]]
        self.pending = self.pending[len(ready):][-20000:]
        ready = ready[ready >= self.ct[0]]
        out = np.interp(ready, self.ct, self.cp)
        if len(out):
            residual = (out + 0.125) % 0.25 - 0.125
            angle = np.angle(np.mean(np.exp(2j * np.pi * residual / 0.25)))
            self.skew = angle / (2 * np.pi) * 0.25 / self.profile.space_freq * 1e6
        keep = max(0, np.searchsorted(self.ct, ready[-1] if len(ready) else self.ct[0]) - 1)
        if len(self.pending) == 0 or keep:
            self.ct, self.cp = self.ct[keep:], self.cp[keep:]
        return out

    def finish(self):
        silence = np.zeros((int(self.rate * 0.05), self.inputs), np.float32)
        found = self.feed(silence)
        rest = [(n, p) for n, c in zip(self.names, self.data) for p in c.flush()]
        return found + (self._once(rest, last=True) if self.mode == CANCEL else rest)

    def status(self):
        st = {"channels": [{"env": f.env, "gain_db": 20 * np.log10(f.gain),
                            "clipped": f.clipped, "signal": f.signal}
                           for f in self.fronts],
              "framing_errors": sum(c.errors for c in
                                    (self.data[:1] if self.mode == CANCEL else self.data))}
        if self.mode == CLOCK:
            st["speed"] = self.clock_speed.status()
            st["skew_us"] = self.skew
        else:
            st["speed"] = self.data[0].speed.status()
        if not st["channels"][-1 if self.mode == CLOCK else 0]["signal"]:
            st["speed"] = None
        return st


def read_wav(path, block=4096):
    """Return (rate, generator of float blocks shaped (frames, channels))."""
    w = wave.open(path, "rb")
    rate, ch, width, total = w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()

    def blocks():
        with w:
            while True:
                raw = w.readframes(block)
                if not raw:
                    return
                if width == 1:
                    x = (np.frombuffer(raw, np.uint8).astype(np.float32) - 128) / 128
                elif width == 2:
                    x = np.frombuffer(raw, "<i2").astype(np.float32) / 32768
                elif width == 3:
                    b = np.frombuffer(raw, np.uint8).reshape(-1, 3).astype(np.int32)
                    x = ((b[:, 0] << 8 | b[:, 1] << 16 | b[:, 2] << 24) / 2**31).astype(np.float32)
                else:
                    x = (np.frombuffer(raw, "<i4") / 2**31).astype(np.float32)
                yield x.reshape(-1, ch)

    return rate, total, blocks()


class _Candidate:
    def __init__(self, rate, profile, mode):
        self.dec = Decoder(rate, profile, mode)
        self.found = []

    def score(self):
        """Clock beats plain (its data also decodes alone), then packets, then speed fit."""
        ok = sum(p.ok for _, p in self.found)
        meter = self.dec.clock_speed if self.dec.mode == CLOCK else self.dec.data[0].speed
        fit = meter.status()
        off = abs(fit["offset"]) if fit else 100.0
        return (ok > 0 and self.dec.mode == CLOCK, ok, -off)


class AutoDecoder:
    """Tries every format side by side and keeps the one whose packets pass CRC.

    Same interface as Decoder. Detection starts again after a pause on the tape,
    so recordings in different formats can follow each other.
    """
    OPPOSITE = -0.3     # channels correlating below this carry one signal with R inverted
    SETTLE = 0.3    # seconds to wait after the first good packet before deciding
    REARM = 3.0     # seconds of silence that end a recording (longer than tape dead zones)
    STUCK = 30.0    # seconds of signal without a good packet before detecting again
    LOST = 2.0      # seconds without a good packet after which the test signal may take over

    def __init__(self, rate):
        self.rate = rate
        self.detected = None            # (mode, profile) of the latest recording
        self.channels = 2
        self._arm()

    def _arm(self):
        self.winner, self.candidates = None, []
        self.inverted, self.tail = False, np.zeros((0, 2))
        self.settled, self.silent, self.stale = 0, 0, 0
        self.on_signal = False      # the latest good packet was a test signal block
        self.seen = {"L": set(), "R": set()}

    def _build(self):
        if self.inverted:
            self.candidates = [_Candidate(self.rate, p, CANCEL) for p in PROFILES[2:]]
            return
        plain = STEREO if self.channels >= 2 else MONO
        self.candidates = [_Candidate(self.rate, p, plain) for p in PROFILES[2:]]
        if self.channels >= 2:      # clock time is speed independent: one per bit length
            self.candidates += [_Candidate(self.rate, p, CLOCK) for p in PROFILES[:3]]

    def _polarity(self, block):
        """Switch candidates when the two channels turn out to be mirror images."""
        x = np.concatenate((self.tail, block[:, :2].astype(float)))
        width = self.rate // 1000       # crude high-pass: mains hum must not hide the signal
        if len(x) < 4 * width:
            self.tail = x
            return
        total = np.concatenate((np.zeros((1, 2)), np.cumsum(x, axis=0)))
        high = x[width // 2:width // 2 + len(x) - width + 1] - (total[width:] - total[:-width]) / width
        self.tail = x[-width:]
        left, right = high[:, 0], high[:, 1]
        power = float(np.sqrt(left @ left * (right @ right)))
        if power / len(left) < FrontEnd.GATE ** 2:
            return                      # silence says nothing
        match = float(left @ right) / power
        inverted = match < (self.OPPOSITE / 2 if self.inverted else self.OPPOSITE)
        if inverted != self.inverted and not any(p.ok for c in self.candidates for _, p in c.found):
            self.inverted = inverted
            self._build()

    @property
    def current(self):
        if self.winner:
            return self.winner
        return self.candidates[0].dec    # for the scope

    @property
    def mode(self):
        return self.detected[0] if self.winner else None

    @property
    def fronts(self):
        return self.current.fronts

    @property
    def labels(self):
        return self.current.labels

    @property
    def data(self):
        return self.current.data

    def feed(self, block):
        if not self.candidates and not self.winner:
            self.channels = block.shape[1]
            self._build()
        if self.winner:
            found = self.winner.feed(block)
            self._label(found)
            self._note(found, len(block))
            quiet = not any(f.signal for f in self.winner.fronts)
            self.silent = self.silent + len(block) if quiet else 0
            # test blocks come several a second: when they stop, something else has begun
            # STUCK: the tape was changed with no pause; long enough for one slow packet
            if self.silent > self.REARM * self.rate or (
                    self.stale > (self.REARM if self.on_signal else self.STUCK) * self.rate):
                found += self._restart()
            return found
        if self.channels >= 2:
            self._polarity(block)
        for c in self.candidates:
            c.found += c.dec.feed(block)
        if any(p.ok for c in self.candidates for _, p in c.found):
            self.settled += len(block)
            if self.settled >= self.SETTLE * self.rate:
                return self._choose()
        return []

    def _note(self, found, frames):
        good = [p for _, p in found if p.ok]
        if good and self.winner and self.detected:
            self.detected = (self.detected[0], self._speed(self.winner, self.detected[1]))
        if good:
            self.on_signal, self.stale = good[-1].ptype == T_MAP, 0
        else:
            self.stale += frames

    @staticmethod
    def _speed(dec, profile):
        """The preset of the latest packet, where one decoder reads several speeds."""
        for channel in dec.data:
            if channel.extra:
                return next(p for p in PROFILES[:3] if p.bit_units == channel.bits)
        return profile

    def _restart(self):
        """Finish the current format and detect again; returns the packets still inside."""
        last = self.winner.finish()
        self._label(last)
        self._arm()
        self._build()       # the scope and status need a decoder right away
        return last

    def release(self):
        """A test signal is playing: let go of a format that has stopped decoding."""
        if self.winner and not self.on_signal and self.stale > self.LOST * self.rate:
            return self._restart()
        return []

    def _choose(self):
        best = max(self.candidates, key=_Candidate.score)
        dec, profile = best.dec, best.dec.profile
        if dec.mode == CLOCK:
            # The measured clock tone tells 1200 from 2400 baud.
            tone = self.rate / (2 * dec.half)
            same = [p for p in PROFILES if p.bit_units == profile.bit_units]
            profile = min(same, key=lambda p: abs(np.log(tone / p.space_freq)))
            dec.profile = profile
            dec.clock_speed.nominal = self.rate / (2 * profile.space_freq)
        self.winner, self.candidates = dec, []
        self._note(best.found, 0)
        self.detected = (dec.mode if dec.mode in (CLOCK, CANCEL) else MONO, self._speed(dec, profile))
        self._label(best.found)
        return best.found

    def _label(self, found):
        """Stereo and mono share a decoder; disjoint chunk IDs on L and R mean stereo."""
        if not self.detected or self.detected[0] in (CLOCK, CANCEL):
            return
        for name, p in found:
            if p.ok and p.ptype == T_DATA:
                self.seen[name].add((p.file_id, p.index))
        left, right = self.seen["L"], self.seen["R"]
        if left and right:
            self.detected = (MONO if left & right else STEREO, self.detected[1])

    def finish(self):
        if self.winner:
            found = self.winner.finish()
            self._label(found)
            return found
        for c in self.candidates:
            c.found += c.dec.finish()
        if any(p.ok for c in self.candidates for _, p in c.found):
            return self._choose()
        return []

    def status(self):
        st = self.current.status()
        if not self.winner:
            st["speed"], st["skew_us"] = None, None
        return st
