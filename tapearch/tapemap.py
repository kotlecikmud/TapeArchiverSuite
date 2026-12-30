"""Tape surface maps: test signal, damage detection, counter <-> time, space accounting.

All positions are seconds of signal measured from the start counter of the map.
Damage is kept separately for the left and right channel: d["bad"] = {"L": [...], "R": [...]}.
d["crc"] is the part of it where the signal was there but weak or failed its checksum; the rest is
missing. With d["use_crc"] those areas count as usable.
"""
import bisect
import json
import math
import os
import random
import shutil
import wave
from datetime import datetime

import numpy as np

from . import acms, settings
from .version import VERSION
from .container import T_MAP, build_packet
from .demodulator import Decoder
from .layout import unpack
from .modulator import WaveShape, _byte_table, render
from .profiles import PROFILES, STEREO
from .progress import clock

PROFILE = PROFILES[2]       # 1200 baud
PAYLOAD = 16
LEAD = 4.0                  # seconds of tone before the first block
MAX_MARKERS = 4
CHANNELS = ("L", "R")
# Counter curvature k = tape speed * thickness / (pi * hub radius^2); 0 = a real-time counter
# (seconds of a usual side, curvature): thinner tape is used for longer sides
_CURVES = [(23 * 60, 0.00225), (30 * 60, 0.00225), (45 * 60, 0.0015), (60 * 60, 0.00113)]


def _block_units():
    return (PAYLOAD + 22) * 11 * PROFILE.bit_units      # packet (20 + payload) + 2 idle bytes


BLOCK_S = _block_units() / (2 * PROFILE.mark_freq)


def signal_blocks(shape=None, count=0):
    """Yield the test signal piece by piece as int16 stereo: the leader, then numbered blocks.

    It is a noise cancelling signal: both channels carry the same blocks, the right one inverted.
    Each channel is still read on its own, so the map serves every write mode.
    count=0 is the endless signal: it runs until it is stopped, so it fits a tape of any length.
    Every piece holds an even number of half-cycles, so the pieces join without a phase jump.
    """
    shape = shape or WaveShape()
    table = _byte_table(PROFILE)
    map_id = random.getrandbits(32)
    idle = np.ones(22 * PROFILE.bit_units, np.uint8)

    def audio(track):
        x = np.concatenate(list(render([track], PROFILE, shape)))
        x = np.repeat(x, 2, axis=1)
        x[:, 1] = -x[:, 1]
        return (x * 32767).astype("<i2")

    yield audio(np.ones(int(LEAD * 2 * PROFILE.mark_freq), np.uint8))
    for i in range(count or 0xFFFF):        # 0xFFFF blocks last over six hours
        payload = bytes((i * 37 + j * 91) & 255 for j in range(PAYLOAD))
        stamp = f"TA {VERSION};".encode()
        payload = (stamp + payload[len(stamp):])[:PAYLOAD]     # length must not change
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


def signal_position(index):
    """Where on the tape side the end of test signal block number index lies, in map seconds."""
    return LEAD + (index + 1) * BLOCK_S


def raw_capacity(seconds, stereo_seconds=None):
    """Text: bytes that fit before headers, parity and compression.

    stereo_seconds: average good time of the two channels, if it differs from seconds.
    """
    per_second = PROFILE.baud / 11 / 1000                   # 11 bits on tape per byte
    mono = max(0, seconds) * per_second
    stereo = 2 * max(0, seconds if stereo_seconds is None else stereo_seconds) * per_second
    return f"{mono:.0f} kB mono, {stereo:.0f} kB stereo at 1200 baud (double that at 2400)"


def default_curvature(duration):
    """A starting estimate from the measured length, for a map without a mid-tape reading."""
    return min(_CURVES, key=lambda c: abs(c[0] - duration))[1]


class Errors(dict):
    """{"L": error areas, "R": ...}; .crc holds those of them that are not missing."""

    def __init__(self, bad, crc):
        super().__init__(bad)
        self.crc = crc


def subtract(areas, holes):
    """areas without the stretches in holes."""
    out = []
    for a, b in merge(areas):
        for c, d in merge(holes):
            if c < b and d > a:
                if c - a > 1e-6:
                    out.append([a, c])
                a = max(a, d)
        if b - a > 1e-6:
            out.append([a, b])
    return out


def errors_text(bad, crc=None, limit=6):
    """Where on the tape each channel's signal is missing, and where it has bad CRC."""
    crc = getattr(bad, "crc", {}) if crc is None else crc
    lines = []
    for c in CHANNELS:
        parts = []
        for name, found in (("missing", subtract(bad[c], crc.get(c, []))),
                            ("bad CRC or weak", crc.get(c, []))):
            areas = [f"{clock(int(a))}–{clock(math.ceil(b))}" for a, b in found[:limit]]
            if len(found) > limit:
                areas.append(f"{len(found) - limit} more")
            parts.append(f"{name} {', '.join(areas) or 'none'}")
        lines.append(f"Errors on {c}: {';  '.join(parts)}")
    return "\n".join(lines)


class MapReader:
    """Feed it the played-back test signal; then ask which stretches are damaged."""
    CHUNK = 2048
    WEAK = 0.3              # a block this much quieter than usual counts as damaged
    QUIET_END = 60          # seconds without a block that mean the tape has ended

    def __init__(self, rate):
        self.dec, self.rate = Decoder(rate, PROFILE, STEREO), rate     # L and R apart
        self.levels = [{}, {}]
        self.failed = [set(), set()]    # indexes heard with a bad CRC
        self.map_id, self.count = None, 0
        self.ignore = set()             # older signals still on the tape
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
            if p.ok and p.ptype == T_MAP and p.file_id not in self.ignore \
                    and self.map_id in (None, p.file_id):
                self.map_id, self.count = p.file_id, p.total
                ch = CHANNELS.index(name)
                self.levels[ch][p.index] = self.dec.fronts[ch].env
                self.last_block, self.last_index = self.samples, p.index
            elif not p.ok and p.ptype == T_MAP and p.file_id == self.map_id:
                self.failed[CHANNELS.index(name)].add(p.index)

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
        """(duration, {"L": [[bad_start, bad_end]], "R": [...]}) covering up to the last block heard."""
        self._take(self.dec.finish())
        heard = set(self.levels[0]) | set(self.levels[1])
        if not heard:
            raise ValueError("No test signal was found")
        duration, bad = self._map(max(heard) + 1)
        bad.observed = self.observed(max(heard) + 1)
        return duration, bad

    def observed(self, blocks):
        """This reading as one ACMS pass."""
        out = {"signal": self.map_id, "blocks": blocks,
               "when": datetime.now().strftime("%Y-%m-%d %H:%M")}
        for name, level in zip(CHANNELS, self.levels):
            typical = float(np.median(list(level.values()))) if level else 0
            out.setdefault("level", {})[name] = round(typical, 5)
            out[name] = [round(float(level[i]) / typical, 2)
                         if i in level and level[i] >= self.WEAK * typical else 0
                         for i in range(blocks)]
        return out

    def snapshot(self):
        """(seconds read, {"L": damaged, "R": damaged}) while the signal is still playing."""
        left, right = self.levels
        heard = set(left) | set(right)
        if not heard:
            return 0.0, {c: [] for c in CHANNELS}
        blocks = max(heard) + 1
        if (blocks - 1 in left) != (blocks - 1 in right):
            blocks -= 1         # the other channel may simply not have got there yet
        return self._map(blocks)

    def _map(self, blocks):
        def areas(indexes):
            out = []
            for i in sorted(indexes):
                a, b = LEAD + i * BLOCK_S, LEAD + (i + 1) * BLOCK_S
                if out and a - out[-1][1] < 1e-6:
                    out[-1][1] = b
                else:
                    out.append([a, b])
            return out

        bad, crc = {}, {}
        for name, level, failed in zip(CHANNELS, self.levels, self.failed):
            typical = float(np.median(list(level.values()))) if level else 0
            good = {i for i, v in level.items() if v >= self.WEAK * typical}
            errors = set(range(blocks)) - good
            bad[name] = areas(errors)
            crc[name] = areas(errors & (failed | set(level)))       # there, but not reliable
        return LEAD + blocks * BLOCK_S, Errors(bad, crc)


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


def _fits(t, counter, points):
    """Can (t, counter) join these? Counter and time must rise together."""
    return all(abs(counter - c) <= 1 if abs(t - at) < 1 else (t - at) * (counter - c) > 0
               for at, c, *_ in points)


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


def intersect(first, second):
    """Stretches present in both of two sorted, non-overlapping interval lists."""
    out = []
    for a, b in first:
        for c, d in second:
            if max(a, c) < min(b, d):
                out.append([max(a, c), min(b, d)])
    return out


def split_channels(bad):
    """Damage per channel. Old maps had one list for both, so it goes to each of them."""
    if isinstance(bad, dict):
        return {c: [[float(a), float(b)] for a, b in bad.get(c, [])] for c in CHANNELS}
    return {c: [[float(a), float(b)] for a, b in bad] for c in CHANNELS}


class Tape:
    def __init__(self, data):
        self.d = data       # label side start end k duration bad usage mapped
        if "bad" in data:
            data["bad"] = split_channels(data["bad"])

    @property
    def key(self):
        return f"{self.d['label']} / {self.d['side']}"

    # --- the counter curve
    # Ground truth is what was read off the deck: the ends of the map, markers with both a time
    # and a counter, and counters typed in for files. The curve passes through those, and
    # follows the reel shape (k) in between. Estimates never shape it.
    def readings(self, markers=None):
        """[(seconds, counter, what)] entered by the user."""
        d = self.d
        out = [(m["time"], m["counter"], f"marker {m.get('name') or n}")
               for n, m in enumerate(d.get("markers", []) if markers is None else markers, 1)
               if m.get("time") is not None and m.get("counter") is not None]
        for u in d.get("usage", []):
            for f in u.get("files", []):
                for given, at, word in (("counter", "start", "start"),
                                        ("counter_end", "end", "stop")):
                    if f.get(given) is not None:
                        out.append((f[at], f[given], f"{word} of {f['name']}"))
        return out

    def dialed(self, usage):
        """(seconds, counter) the deck was set to when this recording was made."""
        counter = usage.get("counter")
        if counter is None:         # recorded before it was kept: from the plain curve
            counter = self._between(usage["start"], self._ends())
        return usage["start"], counter

    def _ends(self):
        d = self.d
        return [(0.0, d["start"]), (d["duration"], d["end"])]

    def anchors(self):
        """The points the curve goes through, in tape order."""
        # A recording's start counter yields to anything typed in later.
        found = tuple((t, c) for t, c, _ in self.readings()) \
            + tuple(self.dialed(u) for u in self.d.get("usage", []))
        key = (self.d["start"], self.d["end"], self.d["duration"], self.d["k"], found)
        if getattr(self, "_cache", (None,))[0] != key:
            points = self._ends()
            for t, c in found:
                if 0 < t < self.d["duration"] and _fits(t, c, points) \
                        and all(abs(t - at) >= 1 for at, _ in points):
                    points.append((t, c))
            self._cache = key, sorted(points)
        return self._cache[1]

    def _between(self, t, points):
        k = self.d["k"]
        t = min(max(t, 0), self.d["duration"])
        i = min(max(bisect.bisect_right([p[0] for p in points], t), 1), len(points) - 1)
        (a, low), (b, high) = points[i - 1], points[i]
        part = (_curve(t, k) - _curve(a, k)) / (_curve(b, k) - _curve(a, k))
        return low + part * (high - low)

    def counter_at(self, t):
        return self._between(t, self.anchors())

    def time_at(self, counter):
        d = self.d
        x = (counter - d["start"]) / (d["end"] - d["start"])
        if not -0.001 <= x <= 1.001:
            raise ValueError(f"Counter {counter:g} is outside the mapped area "
                             f"({d['start']:g} to {d['end']:g})")
        points, k = self.anchors(), d["k"]
        counter = min(max(counter, d["start"]), d["end"])
        i = min(max(bisect.bisect_right([p[1] for p in points], counter), 1), len(points) - 1)
        (a, low), (b, high) = points[i - 1], points[i]
        g = _curve(a, k) + (counter - low) / (high - low) * (_curve(b, k) - _curve(a, k))
        return ((g + 1) ** 2 - 1) / k if k else g

    def check_reading(self, usage, record, field, counter):
        """Raise ValueError if a counter typed in for a file contradicts what is known."""
        self.time_at(counter)       # must lie on the mapped side
        t = record["start" if field == "counter" else "end"]
        label = f"{'start' if field == 'counter' else 'stop'} of {record['name']}"
        others = [r for r in self.readings() if r[2] != label]
        others += [(0.0, self.d["start"], "start of the map"),
                   (self.d["duration"], self.d["end"], "end of the map")]
        if field == "counter_end" and record.get("counter") is None:
            others.append((*self.dialed(usage), "start of this recording"))
        for other in others:
            if not _fits(t, counter, [other]):
                raise ValueError(f"Counter {counter:g} contradicts the {other[2]} "
                                 f"(counter {round(other[1], 1):g}). Correct or clear one of them.")

    def file_span(self, record):
        """(start, end) seconds of a file; counters typed in by the user beat the estimate."""
        out = []
        for given, estimate in (("counter", "start"), ("counter_end", "end")):
            try:
                out.append(self.time_at(record[given]))
            except (KeyError, TypeError, ValueError):      # none given, or off this map
                out.append(record[estimate])
        return tuple(out)

    def extent(self, usage):
        """[start, end] a recording occupies: the estimate, widened by any real counters."""
        spans = [(usage["start"], usage["end"])]
        spans += [self.file_span(f) for f in usage.get("files", [])]
        return [min(a for a, _ in spans), max(b for _, b in spans)]

    # --- what still holds data
    # A removed file keeps its details ("removed") until a new recording goes over it.
    def stretches(self, usage):
        """[[from, to]] of one recording that must not be written over."""
        files = usage.get("files", [])
        if usage.get("removed"):
            return []
        if not (usage.get("trimmed") or any(f.get("removed") for f in files)):
            return [self.extent(usage)]
        out = []
        for a, b in sorted(self.file_span(f) for f in files if not f.get("removed")):
            if out and a <= out[-1][1] + 2:
                out[-1][1] = max(out[-1][1], b)
            else:
                out.append([a, b])
        return out

    def occupied(self):
        """[(from, to, recording name)] in tape order."""
        return sorted((a, b, u.get("name", "?")) for u in self.d["usage"]
                      for a, b in self.stretches(u))

    def live_blocks(self, usage):
        """The stored blocks of files that have not been removed."""
        gone = {f["name"] for f in usage.get("files", []) if f.get("removed")}
        ids = usage.get("ids", {})
        return [] if usage.get("removed") else \
            [b for b in unpack(usage.get("blocks", ""))
             if ids.get(b[4], {}).get("name") not in gone]

    def overwrite(self, start, end):
        """Forget removed entries that new data reaches: [(side key, name, sha)] of them."""
        lost, kept = [], []

        def hit(a, b):
            return a < end and start < b

        for u in self.d["usage"]:
            files = u.get("files", [])
            gone = [f for f in files
                    if (f.get("removed") or u.get("removed")) and hit(*self.file_span(f))]
            if gone:
                lost += [(self.key, f["name"], f.get("sha")) for f in gone]
                names = {f["name"] for f in gone}
                u["files"] = [f for f in files if f not in gone]
                u["trimmed"] = True
                ids = u.get("ids", {})
                dead = {local for local, f in ids.items() if f["name"] in names}
                if dead:
                    u["blocks"] = ";".join(x for x in u["blocks"].split(";")
                                           if x.split(",")[4] not in dead)
                    u["ids"] = {local: f for local, f in ids.items() if local not in dead}
            if files and not u.get("files") or u.get("removed") and not files \
                    and hit(u["start"], u["end"]):
                continue
            kept.append(u)
        self.d["usage"] = kept
        return lost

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
        known = [(0.0, d["start"], "start of the map"),
                 (d["duration"], d["end"], "end of the map")] + self.readings([])
        for t, counter in points:
            for other in known:
                if 0 <= t <= d["duration"] and not _fits(t, counter, [other]):
                    raise ValueError(f"Marker counter {counter:g} contradicts the {other[2]} "
                                     f"(counter {other[1]:g})")
            known.append((t, counter, "another marker"))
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

    def signal_offset(self, signal):
        """Where on the side this mapping signal begins, in seconds."""
        return next((at for s, at in self.d.get("segments", []) if s == signal), 0.0)

    def damage(self, channel=None, both=False):
        """One channel's damage; else where either (default) or both channels are damaged."""
        bad = self.d["bad"]
        if self.d.get("use_crc"):
            crc = self.d.get("crc", {})
            bad = {c: subtract(bad[c], crc.get(c, [])) for c in CHANNELS}
        if channel:
            return merge(bad[channel])
        if both:
            return intersect(merge(bad["L"]), merge(bad["R"]))
        return merge(bad["L"] + bad["R"])

    def speeds(self, margin):
        """Where packets must be slower than 1200 baud, if this side writes adaptively."""
        if not self.d.get("adaptive") or "acms" not in self.d:
            return None
        out = {c: [] for c in CHANNELS}
        found = {p["index"]: p for p in acms.profiles(self.d["acms"]["passes"])}
        size = acms.PER_INDEX * BLOCK_S
        for i in range(int(max(0, self.d["duration"] - LEAD) / size) + 1):
            baud = found.get(i, {}).get("baud")     # not measured: slowest
            slow = 1200 // (baud or 300)
            if slow > 1:
                a = LEAD + i * size
                for c in CHANNELS:
                    out[c].append((max(0, a - margin) if i else 0, a + size + margin, slow))
        return out

    def widen(self, stretches, margin):
        limit = self.d["duration"]
        return merge([[max(0, a - margin), min(limit, b + margin)] for a, b in stretches])

    def avoid(self, margin, channel=None, both=False):
        """Damaged stretches widened by the safety margin."""
        return self.widen(self.damage(channel, both), margin)

    def avoid_channels(self, margin):
        return {c: self.avoid(margin, c) for c in CHANNELS}

    def free(self, margin, channel=None, both=False):
        """Good stretches that hold no recording."""
        taken = merge(self.avoid(margin, channel, both)
                      + [[a, b] for a, b, _ in self.occupied()])
        out, at = [], 0.0
        for a, b in taken + [[self.d["duration"]] * 2]:
            if a > at + 0.5:
                out.append([at, a])
            at = max(at, b)
        return out

    def space(self, margin, channel=None):
        """(total usable, used, free) in seconds; without a channel, both must be good."""
        total = self.d["duration"] - sum(b - a for a, b in self.avoid(margin, channel))
        free = sum(b - a for a, b in self.free(margin, channel))
        return total, max(0, total - free), free

    def stereo_space(self, margin):
        """Average of the two channels: what counts when each carries its own chunks."""
        return tuple((left + right) / 2 for left, right in
                     zip(self.space(margin, "L"), self.space(margin, "R")))

    def next_free(self, margin, stereo=False, guard=0.0):
        """Start of the free run after the last recording.

        Stereo may start where one channel is still good.
        """
        last = max((b for _, b, _ in self.occupied()), default=None)
        last = 0 if last is None else last + guard
        return next((max(a, last) for a, b in self.free(margin, both=stereo) if b > last + 5), None)

    def overlapping(self, start, end):
        return [u for u in self.d["usage"]
                if any(a < end and start < b for a, b in self.stretches(u))]


def capacity_bytes(seconds, baud, stereo, chunk, parity_percent):
    """Rough amount of (compressed) data that fits."""
    rate = baud / 11 * (2 if stereo else 1) * chunk / (chunk + 22) / (1 + parity_percent / 100)
    return max(0, int((seconds - 10) * rate))


class TapeLibrary:
    def __init__(self, path=None):
        self.path = path or settings.PATH.with_name("tapes.json")
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            old = any(isinstance(d.get("bad"), list) for d in data)
            self.tapes = {t.key: t for t in (Tape(d) for d in data)}
            if old:
                self._convert()
        except FileNotFoundError:
            self.tapes = {}
        except (ValueError, KeyError, TypeError):     # keep a damaged file for inspection
            os.replace(self.path, str(self.path) + ".damaged")
            self.tapes = {}

    def _convert(self):
        """Store maps of the old one-list format per channel; the old file is kept."""
        try:
            backup = str(self.path) + ".v1.bak"
            if not os.path.exists(backup):
                shutil.copy2(self.path, backup)
            self.save()
        except OSError:     # read-only folder: the converted maps are still used
            pass

    def save(self):
        tmp = str(self.path) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump([t.d for t in self.tapes.values()], f, indent=1, ensure_ascii=False)
        os.replace(tmp, self.path)

    def signal_sides(self, signal):
        """The sides mapped with this test signal, latest map first."""
        return sorted((t for t in self.tapes.values() if t.d.get("signal") == signal
                       or any(s == signal for s, _ in t.d.get("segments", []))),
                      key=lambda t: t.d.get("mapped", ""), reverse=True)

    def add_map(self, label, side, start, end, k, duration, bad, markers=(), cancel=False,
                signal=None):
        """signal: the ID carried by every block of the test signal this map was read from."""
        if end <= start:
            raise ValueError("The end counter must be greater than the start counter")
        tape = Tape(dict(label=label, side=side, start=start, end=end, k=k, duration=duration,
                         bad=bad, usage=[], mapped=datetime.now().strftime("%Y-%m-%d %H:%M")))
        tape.set_markers(list(markers))
        if getattr(bad, "crc", None):
            tape.d.update(bad=dict(bad), crc=bad.crc)
        if cancel:      # only good for noise cancelling recordings
            tape.d["nc"] = True
        if signal is not None:
            tape.d["signal"] = signal
        if getattr(bad, "observed", None):
            tape.d["acms"] = {"version": 1, "passes": [bad.observed]}
        self.tapes[tape.key] = tape
        self.save()
        return tape

    @staticmethod
    def _add_damage(d, bad, new_crc):
        """Merge new damage into a map; nothing already marked is cleared."""
        old_crc = d.get("crc", {})
        for c in CHANNELS:
            missing = merge(subtract(d["bad"][c], old_crc.get(c, []))
                            + subtract(bad[c], new_crc.get(c, [])))
            weak = subtract(old_crc.get(c, []) + new_crc.get(c, []), missing)
            clip = lambda areas: [[a, min(b, d["duration"])] for a, b in areas if a < d["duration"]]
            d["bad"][c] = clip(merge(missing + weak))
            d.setdefault("crc", {})[c] = clip(weak)

    def range_times(self, key, first, last, guard=5.0):
        """(from, to) in seconds of a counter range that a mapping signal may be written on."""
        tape = self.tapes[key]
        a, b = tape.time_at(first), tape.time_at(last)
        if b - a < 15:
            raise ValueError("The range must be at least 15 seconds of tape, start before end")
        for x, y, name in tape.occupied():
            if x < b + guard and a - guard < y:
                raise ValueError(f"The range touches '{name}' (counter {tape.counter_at(x):.0f} "
                                 f"to {tape.counter_at(y):.0f}), which the signal would erase")
        return a, b

    def remap(self, key, first, last, bad):
        """Merge a signal read from counter 'first' into an existing map.

        Returns the removed entries that it wrote over, like add_usage.
        """
        a, b = self.range_times(key, first, last)
        tape = self.tapes[key]
        d, seen = tape.d, bad.observed
        segments = d.get("segments", [])
        if seen["signal"] == d.get("signal") or any(
                s == seen["signal"] and abs(at - a) > 1 for s, at in segments):
            raise ValueError("This is an earlier mapping signal, not the one for this range. "
                             "Record the signal first, then read it from the start of the range.")

        def moved(areas):
            return {c: [[a + x, min(b, a + y)] for x, y in areas.get(c, []) if a + x < b]
                    for c in CHANNELS}

        lost = tape.overwrite(a, b)
        # stretches a rebuild never heard are measured now, so their block is lifted
        heard = subtract([[a, b]], subtract([[a, b]], d.get("unverified", [])))
        for c in CHANNELS:
            d["bad"][c] = subtract(d["bad"][c], heard)
        d["unverified"] = subtract(d.get("unverified", []), [[a, b]])
        self._add_damage(d, moved(bad), moved(getattr(bad, "crc", {})))
        shift = round(a / BLOCK_S)          # block 0 of this signal, counted from the side's start
        count = max(0, min(seen["blocks"], int((b - a - LEAD) / BLOCK_S)))
        part = dict(seen, blocks=shift + count,
                    **{c: [None] * shift + seen[c][:count] for c in CHANNELS})
        d.setdefault("acms", {"version": 1, "passes": []})["passes"].append(part)
        d["segments"] = [s for s in segments if s[0] != seen["signal"]] + [[seen["signal"], a]]
        self.save()
        return lost

    def add_pass(self, key, start, bad):
        """Another reading of a mapped side. Damage only accumulates: one good read never
        clears it. The counter calibration of the first map is kept."""
        tape = self.tapes[key]
        d = tape.d
        if d["usage"]:
            raise ValueError("This side lists recordings, which a mapping signal would erase "
                             "or be hidden by. Forget them first.")
        if abs(start - d["start"]) > 0.5 or "acms" not in d:
            raise ValueError("A further pass needs the same start counter and a map that has "
                             "quality data.")
        self._add_damage(d, bad, getattr(bad, "crc", {}))
        d["acms"]["passes"].append(bad.observed)
        d["signal"] = bad.observed["signal"]
        self.save()
        return tape

    def add_usage(self, key, start, end, name, files=None, layout=None):
        tape = self.tapes[key]
        lost = tape.overwrite(start, end)
        # playing the same recording again replaces its record
        tape.d["usage"] = [u for u in tape.d["usage"]
                           if abs(u["start"] - start) > 0.05 or abs(u["end"] - end) > 0.05]
        record = {"start": start, "end": end, "name": name,
                  "counter": tape.counter_at(start),      # what the deck was set to
                  "written": datetime.now().strftime("%Y-%m-%d %H:%M")}
        if files:
            record["files"] = files
        if layout:
            record.update(layout)       # blocks, ids, mode: see layout.py
        tape.d["usage"].append(record)
        self.save()
        return lost
