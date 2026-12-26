"""Tape surface maps: test signal, damage detection, counter <-> time, space accounting.

All positions are seconds of signal measured from the start counter of the map.
"""
import json
import math
import os
import random
import wave
from datetime import datetime

import numpy as np

from . import settings
from .container import T_MAP, build_packet
from .demodulator import Decoder
from .modulator import WaveShape, _byte_table, render
from .profiles import PROFILES, STEREO

PROFILE = PROFILES[2]       # 1200 baud
PAYLOAD = 16
LEAD = 4.0                  # seconds of tone before the first block
MAX_MARKERS = 4
# Counter curvature k = tape speed * thickness / (pi * hub radius^2); 0 = a real-time counter
# (seconds of a usual side, curvature): thinner tape is used for longer sides
_CURVES = [(23 * 60, 0.00225), (30 * 60, 0.00225), (45 * 60, 0.0015), (60 * 60, 0.00113)]


def _block_units():
    return (PAYLOAD + 22) * 11 * PROFILE.bit_units      # packet (20 + payload) + 2 idle bytes


BLOCK_S = _block_units() / (2 * PROFILE.mark_freq)


def signal_blocks(shape=None, count=0):
    """Yield the test signal piece by piece as int16 stereo: the leader, then numbered blocks.

    count=0 is the endless signal: it runs until it is stopped, so it fits a tape of any length.
    Every piece holds an even number of half-cycles, so the pieces join without a phase jump.
    """
    shape = shape or WaveShape()
    table = _byte_table(PROFILE)
    map_id = random.getrandbits(32)
    idle = np.ones(22 * PROFILE.bit_units, np.uint8)

    def audio(track):
        x = np.concatenate(list(render([track], PROFILE, shape)))
        return (np.repeat(x, 2, axis=1) * 32767).astype("<i2")

    yield audio(np.ones(int(LEAD * 2 * PROFILE.mark_freq), np.uint8))
    for i in range(count or 0xFFFF):        # 0xFFFF blocks last over six hours
        payload = bytes((i * 37 + j * 91) & 255 for j in range(PAYLOAD))
        packet = build_packet(T_MAP, map_id, i, count, payload)
        yield audio(np.concatenate([table[v] for v in packet] + [idle]))


def write_test_signal(path, minutes, shape=None, progress=None):
    """A test signal of fixed length as a WAV, for playing from another device."""
    shape = shape or WaveShape()
    count = max(1, min(0xFFFF, int((minutes * 60 - LEAD) / BLOCK_S)))
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(shape.rate)
        for i, x in enumerate(signal_blocks(shape, count)):
            w.writeframes(x.tobytes())
            if progress:
                progress(min(1.0, i / count))


def sector_at(seconds):
    """ID of the block that is on the tape at this signal time; None during the leader."""
    return None if seconds < LEAD else int((seconds - LEAD) / BLOCK_S)


def raw_capacity(seconds):
    """Text: bytes that fit before headers, parity and compression."""
    mono = max(0, seconds) * PROFILE.baud / 11 / 1000       # 11 bits on tape per byte
    return (f"{mono:.0f} kB mono, {2 * mono:.0f} kB stereo at 1200 baud "
            f"(double that at 2400)")


def default_curvature(duration):
    """A starting estimate from the measured length, for a map without a mid-tape reading."""
    return min(_CURVES, key=lambda c: abs(c[0] - duration))[1]


class MapReader:
    """Feed it the played-back test signal; then ask which stretches are damaged."""
    CHUNK = 2048
    WEAK = 0.3              # a block this much quieter than usual counts as damaged
    QUIET_END = 60          # seconds without a block that mean the tape has ended

    def __init__(self, rate):
        self.dec, self.rate = Decoder(rate, PROFILE, STEREO), rate
        self.levels = [{}, {}]
        self.map_id, self.count = None, 0
        self.samples, self.last_block, self.last_index = 0, 0, -1

    def feed(self, x):
        if x.shape[1] < 2:
            raise ValueError("Mapping needs a stereo input")
        for i in range(0, len(x), self.CHUNK):
            part = x[i:i + self.CHUNK]
            self.samples += len(part)
            self._take(self.dec.feed(part))

    def _take(self, found):
        for name, p in found:
            if p.ok and p.ptype == T_MAP and self.map_id in (None, p.file_id):
                self.map_id, self.count = p.file_id, p.total
                ch = 0 if name == "L" else 1
                self.levels[ch][p.index] = self.dec.fronts[ch].env
                self.last_block, self.last_index = self.samples, p.index

    def position(self):
        """Seconds of signal at what is being heard now; None before the first block."""
        if self.map_id is None:
            return None
        return (LEAD + (self.last_index + 1) * BLOCK_S
                + (self.samples - self.last_block) / self.rate)

    @property
    def finished(self):
        """The last block of a fixed signal was heard, or nothing readable for a long time."""
        if self.map_id is None:
            return False
        quiet = (self.samples - self.last_block) / self.rate
        ended = any(self.count - 1 in level for level in self.levels)
        return (ended and quiet > 1) or quiet > self.QUIET_END

    def result(self):
        """(duration, [[bad_start, bad_end]]) covering up to the last block heard."""
        self._take(self.dec.finish())
        heard = set(self.levels[0]) | set(self.levels[1])
        if not heard:
            raise ValueError("No test signal was found")
        return self._map(max(heard) + 1)

    def snapshot(self):
        """(seconds read, damaged stretches) while the signal is still playing."""
        left, right = self.levels
        heard = set(left) | set(right)
        if not heard:
            return 0.0, []
        blocks = max(heard) + 1
        if (blocks - 1 in left) != (blocks - 1 in right):
            blocks -= 1         # the other channel may simply not have got there yet
        return self._map(blocks)

    def _map(self, blocks):
        good = set(range(blocks))
        for level in self.levels:           # a block must be fine on both channels
            typical = float(np.median(list(level.values()))) if level else 0
            good &= {i for i, v in level.items() if v >= self.WEAK * typical}
        bad = []
        for i in sorted(set(range(blocks)) - good):
            a, b = LEAD + i * BLOCK_S, LEAD + (i + 1) * BLOCK_S
            if bad and a - bad[-1][1] < 1e-6:
                bad[-1][1] = b
            else:
                bad.append([a, b])
        return LEAD + blocks * BLOCK_S, bad


def _curve(t, k):
    return math.sqrt(1 + k * t) - 1 if k else t


def fit_curvature(start, end, duration, points):
    """Best k for up to a few (time, counter) readings; None if one of them is implausible."""
    if end == start or not points:
        return None
    wants = []
    for t, counter in points:
        if not 0 < t < duration:
            return None
        want = (counter - start) / (end - start)
        if not t / duration - 0.02 <= want <= math.sqrt(t / duration) + 0.02:
            return None
        wants.append((t, want))

    def error(x):               # x = log10(k)
        k = 10 ** x
        return sum((_curve(t, k) / _curve(duration, k) - w) ** 2 for t, w in wants)

    low, high = -7.0, -1.0
    for _ in range(6):
        step = (high - low) / 60
        best = min((low + i * step for i in range(61)), key=error)
        low, high = max(-7.0, best - step), min(-1.0, best + step)
    return 10 ** best


def parse_time(text):
    """"12:30", "1:02:00" or plain minutes ("12.5") -> seconds."""
    parts = text.strip().split(":")
    values = [float(p) for p in parts]
    if len(values) == 1:
        return values[0] * 60
    if len(values) > 3 or any(v < 0 for v in values):
        raise ValueError(f"Not a time: {text}")
    seconds = 0
    for v in values:
        seconds = seconds * 60 + v
    return seconds


def merge(intervals):
    out = []
    for a, b in sorted(intervals):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


class Tape:
    def __init__(self, data):
        self.d = data       # label side start end k duration bad usage mapped

    @property
    def key(self):
        return f"{self.d['label']} / {self.d['side']}"

    def time_at(self, counter):
        d = self.d
        x = (counter - d["start"]) / (d["end"] - d["start"])
        if not -0.001 <= x <= 1.001:
            raise ValueError(f"Counter {counter:g} is outside the mapped area "
                             f"({d['start']:g} to {d['end']:g})")
        g = min(max(x, 0), 1) * _curve(d["duration"], d["k"])
        return ((g + 1) ** 2 - 1) / d["k"] if d["k"] else g

    def counter_at(self, t):
        d = self.d
        x = _curve(min(max(t, 0), d["duration"]), d["k"]) / _curve(d["duration"], d["k"])
        return d["start"] + x * (d["end"] - d["start"])

    def markers(self):
        """[(seconds, counter, name, measured)] sorted by position."""
        out = []
        for m in self.d.get("markers", []):
            t, counter = m.get("time"), m.get("counter")
            measured = t is not None and counter is not None
            if t is None:
                t = self.time_at(counter)
            out.append((t, self.counter_at(t) if counter is None else counter,
                        m.get("name", ""), measured))
        return sorted(out, key=lambda m: m[0])

    def set_markers(self, markers):
        """Each: {name, time, counter}; time or counter may be None.

        Markers having both are counter readings, and the curve is fitted to them.
        """
        if len(markers) > MAX_MARKERS:
            raise ValueError(f"At most {MAX_MARKERS} markers")
        d = self.d
        preset = d.get("preset_k", d["k"])
        points = [(m["time"], m["counter"]) for m in markers
                  if m["time"] is not None and m["counter"] is not None]
        k = preset
        if preset and points:           # a linear time counter has nothing to fit
            k = fit_curvature(d["start"], d["end"], d["duration"], points)
            if k is None:
                raise ValueError("A marker's counter does not fit its time. "
                                 "Correct it or leave the counter empty.")
        trial = Tape(dict(d, k=k, preset_k=preset, markers=markers))
        for t, *_ in trial.markers():   # raises for a counter outside the map
            if not 0 <= t <= d["duration"]:
                raise ValueError("A marker time is beyond the end of the mapped tape")
        self.d.update(k=k, preset_k=preset, markers=markers)

    def set_counter_type(self, preset):
        """Reinterpret the counter: preset is the uncorrected curvature, or 0 for linear.

        The map itself is in seconds, so it does not change. Marker readings refit the curve.
        """
        trial = Tape(dict(self.d, k=preset, preset_k=preset))
        trial.set_markers(self.d.get("markers", []))    # raises and leaves this map as it was
        self.d.update(trial.d)

    def avoid(self, margin):
        """Damaged stretches widened by the safety margin."""
        limit = self.d["duration"]
        return merge([[max(0, a - margin), min(limit, b + margin)] for a, b in self.d["bad"]])

    def free(self, margin):
        """Good stretches that hold no recording."""
        taken = merge(self.avoid(margin) + [[u["start"], u["end"]] for u in self.d["usage"]])
        out, at = [], 0.0
        for a, b in taken + [[self.d["duration"]] * 2]:
            if a > at + 0.5:
                out.append([at, a])
            at = max(at, b)
        return out

    def space(self, margin):
        """(total usable, used, free) in seconds."""
        total = self.d["duration"] - sum(b - a for a, b in self.avoid(margin))
        free = sum(b - a for a, b in self.free(margin))
        return total, max(0, total - free), free

    def next_free(self, margin):
        """Start of the free run after the last recording."""
        last = max((u["end"] for u in self.d["usage"]), default=0)
        return next((max(a, last) for a, b in self.free(margin) if b > last + 5), None)

    def overlapping(self, start, end):
        return [u for u in self.d["usage"] if u["start"] < end and start < u["end"]]


def capacity_bytes(seconds, baud, stereo, chunk, parity_percent):
    """Rough amount of (compressed) data that fits."""
    rate = baud / 11 * (2 if stereo else 1) * chunk / (chunk + 22) / (1 + parity_percent / 100)
    return max(0, int((seconds - 10) * rate))


class TapeLibrary:
    def __init__(self, path=None):
        self.path = path or settings.PATH.with_name("tapes.json")
        try:
            with open(self.path, encoding="utf-8") as f:
                self.tapes = {t.key: t for t in (Tape(d) for d in json.load(f))}
        except FileNotFoundError:
            self.tapes = {}
        except (ValueError, KeyError, TypeError):     # keep a damaged file for inspection
            os.replace(self.path, str(self.path) + ".damaged")
            self.tapes = {}

    def save(self):
        tmp = str(self.path) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump([t.d for t in self.tapes.values()], f, indent=1, ensure_ascii=False)
        os.replace(tmp, self.path)

    def add_map(self, label, side, start, end, k, duration, bad, markers=()):
        if end <= start:
            raise ValueError("The end counter must be greater than the start counter")
        tape = Tape(dict(label=label, side=side, start=start, end=end, k=k, duration=duration,
                         bad=bad, usage=[], mapped=datetime.now().strftime("%Y-%m-%d %H:%M")))
        tape.set_markers(list(markers))
        self.tapes[tape.key] = tape
        self.save()
        return tape

    def add_usage(self, key, start, end, name, files=None):
        tape = self.tapes[key]
        # playing the same recording again replaces its record
        tape.d["usage"] = [u for u in tape.d["usage"]
                           if abs(u["start"] - start) > 0.05 or abs(u["end"] - end) > 0.05]
        record = {"start": start, "end": end, "name": name,
                  "written": datetime.now().strftime("%Y-%m-%d %H:%M")}
        if files:
            record["files"] = files
        tape.d["usage"].append(record)
        self.save()
