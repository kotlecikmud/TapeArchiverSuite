"""KCS square-wave synthesis with a leading spike on every half-cycle."""
import math
import wave
from dataclasses import dataclass

import numpy as np

from . import fec
from .container import T_DATA, T_META, T_PARITY
from .profiles import CLOCK, STEREO

META_EVERY = 32


@dataclass
class WaveShape:
    rate: int = 48000
    level: float = 0.8      # spike peak, fraction of full scale
    spike: float = 0.35     # how far the plateau sits below the peak
    decay: float = 0.25     # spike time constant, fraction of a mark half-cycle
    leader: float = 4.0     # seconds of mark tone before each file
    trailer: float = 2.0


def _byte_table(profile):
    """Half-cycle lengths (in units) for each byte framed 8N2, LSB first."""
    b = profile.bit_units
    one, zero = [1] * b, [2] * (b // 2)
    table = []
    for v in range(256):
        bits = [0] + [(v >> i) & 1 for i in range(8)] + [1, 1]
        table.append(np.array([h for bit in bits for h in (one if bit else zero)], np.uint8))
    return table


def protect(files, profile, mode, percent, deadzone_ms):
    """Choose parity so that one dead zone of the given length can be rebuilt."""
    byte_s = 11 * profile.bit_units / (2 * profile.mark_freq)
    for f in files:
        n = len(f.chunks)
        if not n or not (percent or deadzone_ms):
            continue
        packet_s = (len(f.chunks[0]) + 24) * byte_s
        burst = math.ceil(deadzone_ms / 1000 / packet_s) + 1 if deadzone_ms else 0
        if mode == STEREO:
            burst *= 2              # a dead zone hits both tracks
        groups = math.ceil(n / fec.GROUP)
        per_burst = math.ceil(burst / groups) + (1 if burst and groups > 1 else 0)
        m = max(math.ceil(math.ceil(n / groups) * percent / 100), per_burst)
        f.protect(groups, min(m, 96))


class _Part:
    """One WAV file being assembled."""

    def __init__(self, profile, mode, shape, offset=0, avoid=()):
        self.offset, self.avoid = offset, avoid     # position on tape, damaged stretches
        self.profile, self.shape, self.clock = profile, shape, mode == CLOCK
        self.n = 2 if mode == STEREO else 1
        self.tracks = [[] for _ in range(self.n)]
        self.length = [0] * self.n
        self.sent = [0] * self.n
        self.names = []
        self.mark = 0
        self.events = []        # [start, end, channel, file, kind, index] in units

    def add(self, ch, halves):
        self.tracks[ch].append(halves)
        self.length[ch] += int(halves.sum())

    def idle(self, ch, units):
        self.add(ch, np.ones(max(0, int(units)), np.uint8))

    def packet(self, ch, halves, fid, kind, index=0):
        size = int(halves.sum())
        here = start = self.offset + self.length[ch]
        for a, b in self.avoid:         # sorted: wait on carrier tone until the chunk fits
            if start < b and start + size > a:
                start = b
        self.idle(ch, start - here)
        start = self.length[ch]
        self.add(ch, halves)
        self.events.append([start, self.length[ch], ch, fid, kind, index])
        self.idle(ch, 22 * self.profile.bit_units)

    def result(self, trailer):
        total = max(self.length) + trailer
        total += total % 2
        for ch in range(self.n):
            self.idle(ch, total - self.length[ch])
        out = [np.concatenate(t) for t in self.tracks]
        if self.clock:
            out.append(np.full(total // 2, 2, np.uint8))
        return out


def layout_parts(files, profile, mode, shape, passes=1, max_minutes=0, deadzone_ms=0,
                 timelines=None, tape_start=0.0, avoid=()):
    """Return [(channel tracks, file names)], one entry per WAV no longer than max_minutes."""
    table = _byte_table(profile)
    unit_rate = 2 * profile.mark_freq
    limit = max_minutes * 60 * unit_rate if max_minutes else float("inf")
    leader, trailer = int(shape.leader * unit_rate), int(shape.trailer * unit_rate)
    gap = 22 * profile.bit_units
    between = int(0.5 * unit_rate)      # pause between files of one recording
    apart = int((deadzone_ms / 1000 + 0.2) * unit_rate) if deadzone_ms else 0

    def halves(data):
        return np.concatenate([table[v] for v in data])

    zones = [(int(a * unit_rate), int(math.ceil(b * unit_rate))) for a, b in avoid]

    def new_part():
        return _Part(profile, mode, shape, int(tape_start * unit_rate), zones)

    parts = [new_part()]
    for fid, f in enumerate(files):
        meta = halves(f.meta_packet())
        meta_units = int(meta.sum()) + gap

        def start():
            part = parts[-1]
            lead = between if part.names else leader
            for ch in range(part.n):
                part.idle(ch, lead)
                part.packet(ch, meta, fid, T_META)
                part.sent[ch] = 0
            part.mark = max(part.length)
            part.names.append(f.meta["n"])

        def finish():
            part = parts[-1]
            for ch in range(part.n):
                # one dead zone must not be able to reach both header copies
                part.idle(ch, part.mark + apart - part.length[ch])
                part.packet(ch, meta, fid, T_META)
            end = max(part.length)
            for ch in range(part.n):        # keep both channels aligned between files
                part.idle(ch, end - part.length[ch])

        items = []
        for p in range(passes):
            packets = [(f.data_packet, i) for i in range(len(f.chunks))]
            packets += [(f.parity_packet, i) for i in range(len(f.parity))]
            # later passes swap channels in stereo
            items += [((k + p) % parts[0].n, make, i) for k, (make, i) in enumerate(packets)]

        started = False
        for ch, make, i in items or [(0, None, 0)]:
            block = halves(make(i)) if make else np.empty(0, np.uint8)
            need = int(block.sum()) + gap + 2 * meta_units + apart + trailer
            if not started:
                if parts[-1].names and max(parts[-1].length) + between + meta_units + need > limit:
                    parts.append(new_part())
                start()
                started = True
            elif parts[-1].length[ch] + need > limit and any(parts[-1].sent):
                finish()
                parts.append(new_part())
                start()
            part = parts[-1]
            if part.length[ch] + need > limit:
                raise ValueError("Maximum length is too short for the leader and one chunk")
            if make:
                if part.sent[ch] and part.sent[ch] % META_EVERY == 0:
                    part.packet(ch, meta, fid, T_META)
                kind = T_PARITY if make == f.parity_packet else T_DATA
                part.packet(ch, block, fid, kind, i)
                part.sent[ch] += 1
        finish()
    out = [(part.result(trailer), part.names) for part in parts]
    if timelines is not None:
        for part, (tracks, _) in zip(parts, out):
            events = sorted(part.events, key=lambda e: (e[0], e[2]))
            timelines.append({
                "duration": duration(tracks, profile),
                "files": {str(i): {"name": files[i].meta["n"], "size": files[i].meta["s"],
                                   "chunks": len(files[i].chunks), "parity": len(files[i].parity),
                                   "number": i + 1, "of": len(files), "sha": files[i].meta["h"],
                                   "folder": bool(files[i].meta.get("d"))}
                          for i in sorted({e[3] for e in events})},
                "events": [[a / unit_rate, b / unit_rate, *rest] for a, b, *rest in events]})
    return out


def layout(files, profile, mode, shape, passes=1):
    """Everything as a single recording: one array of half-cycle lengths per channel."""
    return layout_parts(files, profile, mode, shape, passes)[0][0]


def duration(tracks, profile):
    return float(tracks[0].sum(dtype=np.int64)) / (2 * profile.mark_freq)


def render(tracks, profile, shape, block=48000):
    """Yield float32 blocks shaped (frames, channels)."""
    unit = 1.0 / (2 * profile.mark_freq)
    edges = [np.concatenate(([0], np.cumsum(t, dtype=np.int64))) * unit for t in tracks]
    frames = int(round(edges[0][-1] * shape.rate))
    tau = max(shape.decay * unit, 1e-9)
    for start in range(0, frames, block):
        t = (np.arange(start, min(frames, start + block)) + 0.5) / shape.rate
        cols = []
        for e in edges:
            k = np.clip(np.searchsorted(e, t, "right") - 1, 0, len(e) - 2)
            amp = (1 - shape.spike) + shape.spike * np.exp(-(t - e[k]) / tau)
            cols.append(shape.level * amp * (1 - 2 * (k & 1)))
        yield np.stack(cols, axis=1).astype(np.float32)


def write_wav(path, tracks, profile, shape, progress=None):
    total = duration(tracks, profile) * shape.rate
    done = 0
    with wave.open(path, "wb") as w:
        w.setnchannels(len(tracks))
        w.setsampwidth(2)
        w.setframerate(shape.rate)
        for block in render(tracks, profile, shape):
            w.writeframes((block * 32767).astype("<i2").tobytes())
            done += len(block)
            if progress:
                progress(min(1.0, done / total))
