"""KCS square-wave synthesis with a leading spike on every half-cycle."""
import functools
import itertools
import random
import math
import wave
from dataclasses import dataclass, replace

import numpy as np

from . import fec
from .container import PACKET_OVERHEAD, PIECE, T_DATA, T_META, T_PARITY, list_packets
from .profiles import CANCEL, STEREO

META_EVERY = 32


@dataclass
class WaveShape:
    rate: int = 48000
    level: float = 0.8      # spike peak, fraction of full scale
    spike: float = 0.35     # how far the plateau sits below the peak
    decay: float = 0.25     # spike time constant, fraction of a mark half-cycle
    leader: float = 4.0     # seconds of mark tone before each file
    trailer: float = 2.0


def auto_edges(baud):
    """(spike amount, spike decay) for a speed. Up to 1200 baud the usual 0.35 / 0.25; from
    there the spike fades out and lasts longer, down to a plain square wave at 2400 baud:
    with little treble left on tape, the lowered plateau costs more than the edge gains."""
    fast = min(1.0, max(0.0, (baud - 1200) / 1200))
    return round(0.35 * (1 - fast), 3), round(0.25 + 0.95 * fast, 3)


def _byte_table(profile):
    """Half-cycle lengths (in units) for each byte framed 8N2, LSB first."""
    b = profile.bit_units
    one, zero = [1] * b, [2] * (b // 2)
    table = []
    for v in range(256):
        bits = [0] + [(v >> i) & 1 for i in range(8)] + [1, 1]
        table.append(np.array([h for bit in bits for h in (one if bit else zero)], np.uint8))
    return table


def protect(files, profile, mode, percent, dry=False):
    """Add at least percent parity, spread over the groups; 0 means none."""
    for f in files:
        n = len(f.chunks)
        if not n or not percent:
            continue
        groups = math.ceil(n / fec.GROUP)
        m = math.ceil(math.ceil(n / groups) * percent / 100)
        f.protect(groups, min(m, 96), dry)


# chunk sizes tried below the largest one allowed
SIZES = (64, 96, 128, 192, 256, 384, 512, 768, 1024, 1536, 2048, 3072, 4096)


def chunk_choices(files, profile, mode, shape, passes, percent):
    """Ways to cut the files, none with a chunk larger than the one they arrive with.

    Small chunks spend tape on packet overhead; large ones round the parity up further. So each file gets the size that takes it the least tape. One list of
    protected (dry) files per limit: the real tape layout then decides between them. A larger
    largest size only adds choices, so it never ends up with a longer recording.
    """
    largest = max(f.meta["k"] for f in files)
    sizes = [s for s in SIZES if s < largest] + [largest]
    tried = []                          # per file: [(size, seconds, file)]
    for f in files:
        found = []
        for size in sizes:
            g = f.resized(size)
            if g is None:
                continue
            protect([g], profile, mode, percent, dry=True)
            part = fill([g], profile, mode, shape, [Slot()], passes, dry=True,
                        listing=False)[0]
            part.result()
            found.append((size, part.seconds, g))
        tried.append(found)
    out, seen = [], set()
    for limit in sizes:
        if any(found[0][0] > limit for found in tried):
            continue
        best = [min((t for t in found if t[0] <= limit), key=lambda t: t[1]) for found in tried]
        key = tuple(t[0] for t in best)
        if key not in seen:
            seen.add(key)
            out.append([t[2] for t in best])
    return out


FAR = 2.0       # seconds one stereo track may run ahead of the other before chunks move over
MIN_PIECE = 16  # fewest chunk bytes worth a packet of their own
PIECE_OVERHEAD = PACKET_OVERHEAD + PIECE.size
HEADER_APART = 1.5  # seconds between header copies: parity does not cover headers


@dataclass
class Slot:
    """One stretch of tape that one recording (one WAV) may use, in seconds."""
    start: float = 0.0
    end: float = math.inf
    avoid: object = ()      # damaged stretches: a list, or {"L": [...], "R": [...]}
    speeds: object = None   # {"L": [(from, to, slowdown 1, 2 or 4)], "R": ...}: adaptive baud


class Tracks(list):
    """Half-cycle lengths per output channel; inverted: channels played with opposite polarity."""
    inverted = ()


class _Part:
    """One recording being assembled. dry=True only measures it, without building audio."""

    def __init__(self, profile, mode, shape, slot, dry=False):
        self.slot, self.dry, self.mode = slot, dry, mode
        self.profile, self.shape = profile, shape
        self.n = 2 if mode == STEREO else 1
        rate = self.rate = 2 * profile.mark_freq
        self.offset = int(slot.start * rate)        # position on tape
        self.limit = slot.end * rate - self.offset if slot.end != math.inf else math.inf
        avoid = slot.avoid
        left, right = (avoid["L"], avoid["R"]) if isinstance(avoid, dict) else (avoid, avoid)
        # stereo tracks dodge their own damage; a single data track needs both channels good
        stretches = [left, right] if self.n == 2 else [_union(left, right)]
        self.zones = [[(int(a * rate), int(math.ceil(b * rate))) for a, b in z] for z in stretches]
        self.leader, self.trailer = int(shape.leader * rate), int(shape.trailer * rate)
        self.gap = 22 * profile.bit_units
        self.slow = []
        if slot.speeds and profile.space_freq == 1200 and profile.space_cycles == 1:
            tracks = [slot.speeds["L"], slot.speeds["R"]]
            if self.n == 1:
                tracks = [tracks[0] + tracks[1]]
            self.slow = [[(int(a * rate), int(b * rate), f) for a, b, f in t] for t in tracks]
            self.gap *= 4           # idle long enough for the 300 baud reader to resync
        self.byte_units = 11 * profile.bit_units    # every byte takes the same time
        self.whole = set()      # (file, kind, index) of the chunks completed here
        self.between = int(0.5 * rate)              # pause between files of one recording
        self.tracks = [[] for _ in range(self.n)]
        self.length = [0] * self.n
        self.sent = [0] * self.n                    # chunk packets since the last header
        self.names = []
        self.current = None     # number of the file being written
        self.headed = set()     # files that have a header in this recording
        self.loose = False      # adding parity to such a file: no new headers around it
        self.marks = {}         # channel -> end of its leading header
        self.mixed = False      # chunks of all files in random order: see put_mixed
        self.listing = []       # packets of the contents list, as (length, build)
        self.reserve = 0        # room kept for its second copy at the end
        self.opened = {}        # mixed: file -> (header, {channel: end of its first copy})
        self.since = {}         # mixed: file -> chunks since its last header
        self.events = []        # [start, end, channel, file, kind, index] in units

    def set_listing(self, blocks):
        self.listing = blocks
        self.reserve = sum(size * (4 if self.slow else 1) + self.gap for size, _ in blocks)
        self.limit -= self.reserve

    def write_listing(self):
        """The contents list on every track that can take it; False if a packet got nowhere.

        It is bare carrier as far as the timeline goes, because it belongs to no file.
        """
        for size, halves in self.listing:
            tracks = [ch for ch in range(self.n) if self.header_ok(ch, size)]
            if not tracks:
                return False
            for ch in tracks:
                self.idle(ch, self.place(ch, self.length[ch], size) - self.length[ch])
                if not self.dry:
                    self.tracks[ch].append(halves(self.factor(ch, self.length[ch], size)))
                self.length[ch] += self.span(ch, self.length[ch], size)
                self.idle(ch, self.gap)
        return True

    def begin(self):
        """Leader, then the contents list, before anything else."""
        for ch in range(self.n):
            self.idle(ch, self.leader)
        if not self.write_listing():
            self.limit = -1             # no recording here without its list

    def end_listing(self):
        """The second copy of the contents list, as far as the stretch still has room."""
        self.limit += self.reserve
        self.write_listing()
        end = max(self.length)
        for ch in range(self.n):
            self.idle(ch, end - self.length[ch])

    def idle(self, ch, units):
        units = max(0, int(units))
        if not self.dry:
            self.tracks[ch].append(np.ones(units, np.uint8))
        self.length[ch] += units

    def factor(self, ch, at, size):
        """Slowdown of a packet starting at 'at': what the worst tape under it needs."""
        if not self.slow:
            return 1
        here = self.offset + at
        for f in (1, 2, 4):
            if all(z <= f for a, b, z in self.slow[ch] if here < b and here + size * f > a):
                return f
        return 4

    def span(self, ch, at, size):
        return size * self.factor(ch, at, size)

    def place(self, ch, at, size):
        """Where a packet really starts: it waits on carrier tone until it fits."""
        for _ in range(8 if self.slow else 0):     # moving on may change the speed
            start = self._clear(ch, at, self.span(ch, at, size))
            if start == at:
                return at
            at = start
        return self._clear(ch, at, self.span(ch, at, size))

    def _clear(self, ch, at, size):
        here = self.offset + at
        for a, b in self.zones[ch]:     # sorted
            if here < b and here + size > a:
                here = b
        return here - self.offset

    def fits(self, ch, at, size):
        start = self.place(ch, at, size)
        return start + self.span(ch, start, size) + self.gap + self.trailer <= self.limit

    def packet(self, ch, block, fid, kind, index=0):
        size, halves = block
        self.idle(ch, self.place(ch, self.length[ch], size) - self.length[ch])
        start = self.length[ch]
        if not self.dry:
            self.tracks[ch].append(halves(self.factor(ch, start, size)))
        self.length[ch] += self.span(ch, start, size)
        self.events.append([start, self.length[ch], ch, fid, kind, index])
        self.idle(ch, self.gap)

    def header_ok(self, ch, size):
        """A header must fit without first running far ahead of the other track."""
        starts = [self.place(c, self.length[c], size) for c in range(self.n)]
        return (self.fits(ch, self.length[ch], size)
                and starts[ch] - min(starts) <= FAR * self.rate)

    def open_file(self, fid, name, meta):
        self.marks, self.current = {}, fid
        if self.names:
            for ch in range(self.n):
                self.idle(ch, self.between)
        else:
            self.begin()
        for ch in [c for c in range(self.n) if self.header_ok(c, meta[0])]:
            self.head(ch, fid, meta)
        self.sent = [0] * self.n
        self.add_name(name)

    def add_name(self, name):
        if name not in self.names:
            self.names.append(name)

    def head(self, ch, fid, meta):
        self.packet(ch, meta, fid, T_META)
        self.headed.add(fid)
        self.marks.setdefault(ch, self.length[ch])

    def closings(self, size, apart):
        """{channel: position} of the trailing headers; a track that cannot take one is left out."""
        found = {}
        for ch in range(self.n):
            own = self.marks.get(ch)
            if own is None and self.marks:
                own = max(self.marks.values())
            # one dropout must not be able to reach both header copies
            near = [m for m in self.marks.values() if m - own <= apart] if own is not None else []
            at = max([self.length[ch]] + [m + apart for m in near])
            if self.fits(ch, at, size):
                found[ch] = at, self.place(ch, at, size)
        # not one that would have to wait long behind the damage of its own track
        first = min((landing for _, landing in found.values()), default=0)
        return {ch: at for ch, (at, landing) in found.items()
                if landing - first <= FAR * self.rate + apart}

    def closing_headers(self, apart):
        """Mixed: [(channel, position, header, file)] to end the recording with a second copy
        of every header; None if some file's header no longer fits on any track."""
        length, out = self.length[:], []
        for fid, (meta, marks) in self.opened.items():
            found = False
            for ch in range(self.n):
                at = max(length[ch], marks.get(ch, max(marks.values())) + apart)
                if self.fits(ch, at, meta[0]):
                    start = self.place(ch, at, meta[0])
                    out.append((ch, start, meta, fid))
                    length[ch], found = start + self.span(ch, start, meta[0]) + self.gap, True
            if not found:
                return None
        return out

    def can_close(self, meta, apart):
        if self.mixed:      # without an end of tape the closing headers always fit
            return (max(self.length) + self.trailer <= self.limit
                    and (self.limit == math.inf or self.closing_headers(apart) is not None))
        return (max(self.length) + self.trailer <= self.limit
                and (self.loose or bool(self.closings(meta[0], apart))))

    def close_file(self, meta, apart):
        if self.mixed:
            for ch, at, header, fid in self.closing_headers(apart):
                self.idle(ch, at - self.length[ch])
                self.packet(ch, header, fid, T_META)
        else:
            self.close_tracks(meta, apart)
        end = max(self.length)
        for ch in range(self.n):            # keep both channels aligned between files
            self.idle(ch, end - self.length[ch])
        self.current, self.loose = None, False

    def close_tracks(self, meta, apart):
        for ch, at in {} if self.loose else self.closings(meta[0], apart).items():
            self.idle(ch, at - self.length[ch])
            self.packet(ch, meta, self.current, T_META)

    def room(self, ch, at):
        """(first healthy position from at, units until the next damage)."""
        here = self.offset + at
        for a, b in self.zones[ch]:     # sorted
            if b <= here:
                continue
            if a > here:
                return here - self.offset, a - here
            here = b
        return here - self.offset, math.inf

    def landing(self, ch, rest):
        """Where this track could next take some of a chunk."""
        least = min((rest + PACKET_OVERHEAD), MIN_PIECE + PIECE_OVERHEAD) * self.byte_units
        return self.place(ch, self.length[ch], least)

    def order(self, rest, preferred):
        """Tracks to try for a chunk: the preferred one, unless it lags far behind."""
        size = (rest + PACKET_OVERHEAD) * self.byte_units
        ends = [self.landing(c, rest) + size for c in range(self.n)]
        best = min(range(self.n), key=ends.__getitem__)
        first = preferred if ends[preferred] - ends[best] <= max(size * 1.5, FAR * self.rate) \
            else best
        return [first] + [c for c in range(self.n) if c != first]

    def state(self):
        return ([len(t) for t in self.tracks], self.length[:], self.sent[:], len(self.events),
                dict(self.marks), self.current, len(self.names), set(self.headed), self.loose,
                dict(self.opened), dict(self.since))

    def restore(self, state):
        counts, length, sent, events, marks, self.current, names, headed, loose, *mixed = state
        self.loose, self.opened, self.since = loose, dict(mixed[0]), dict(mixed[1])
        # copies: the same state may be restored more than once
        self.length, self.sent, self.marks = length[:], sent[:], dict(marks)
        self.headed = set(headed)
        for track, count in zip(self.tracks, counts):
            del track[count:]
        del self.events[events:], self.names[names:]

    def attempt(self, ch, at, block, fid, meta, kind, index, apart):
        """Write one packet at 'at', if the recording can still be closed after it."""
        if (self.slow and self.span(ch, at, block[0]) > self.room(ch, at)[1]
                or not self.fits(ch, at, block[0])):
            return False
        before = self.state()
        self.idle(ch, at - self.length[ch])
        self.packet(ch, block, fid, kind, index)
        self.sent[ch] += 1
        if self.can_close(meta, apart):
            return True
        self.restore(before)
        return False

    def chunk_on(self, ch, fid, meta, chunk, done, kind, index, apart, headers=True):
        """Put the rest of a chunk, or as much of it as fits, on one track: the bytes written.

        Healthy stretches are tried in tape order, so that none is left as bare carrier.
        headers=False: fid is not the open file (meta is the open one's), so none are repeated.
        """
        total, whole, piece = chunk
        rest, at = total - done, self.length[ch]
        while True:
            at, space = self.room(ch, at)
            if at + self.gap + self.trailer >= self.limit:
                return 0
            if (headers and self.sent[ch] >= META_EVERY and self.span(ch, at, meta[0]) <= space
                    and self.fits(ch, at, meta[0])):
                self.idle(ch, at - self.length[ch])
                self.packet(ch, meta, fid, T_META)
                self.sent[ch], at = 0, self.length[ch]
                continue
            block = piece(done, rest) if done else whole()
            if self.span(ch, at, block[0]) <= space and self.attempt(ch, at, block, fid, meta, kind, index, apart):
                return rest
            # the longest piece that ends before the damage and leaves room to close
            low, high, found = MIN_PIECE, rest - 1, 0
            if space != math.inf:
                high = min(high, space // self.byte_units - PIECE_OVERHEAD)
            state = self.state()
            while low <= high:
                size = (low + high) // 2
                if self.attempt(ch, at, piece(done, size), fid, meta, kind, index, apart):
                    found, low = size, size + 1
                    self.restore(state)
                else:
                    high = size - 1
            if found:
                self.attempt(ch, at, piece(done, found), fid, meta, kind, index, apart)
                return found
            if space == math.inf:
                return 0
            at += space

    def put(self, fid, name, meta, chunk, done, preferred, kind, index, apart, tail=False,
            scattered=False):
        """Add a chunk from byte 'done' on, opening its file first.

        Returns the number of bytes written (they may be fewer than are left), 0 if nothing
        fits here. chunk=None is an empty folder, which returns 1 once its headers are in.
        tail: parity written apart from its file; headers are only added if it has none here.
        scattered: parity that may go inside another file's stretch without interrupting it.
        """
        if scattered and self.current not in (None, fid):
            before = self.state()
            for ch in self.order(chunk[0] - done, preferred):
                written = self.chunk_on(ch, fid, self.closing_meta, chunk, done, kind, index,
                                        apart, headers=False)
                if written:
                    self.add_name(name)
                    return written
                self.restore(before)
            return 0
        loose = tail and fid in self.headed
        if self.current not in (None, fid):
            if self.loose and loose:        # parity to parity: nothing to close or align
                self.current = None
            else:
                self.close_file(self.closing_meta, apart)
        before = self.state()
        written = 0
        for ch in self.order(chunk[0] - done, preferred) if chunk else [None]:
            self.restore(before)
            if self.current is None:
                if loose:
                    self.current, self.loose = fid, True
                else:
                    self.open_file(fid, name, meta)
            if ch is None:                  # an empty folder: headers only
                if self.marks and self.can_close(meta, apart):
                    written = 1
                    break
                continue
            if not self.loose and ch not in self.marks:
                if not self.fits(ch, self.length[ch], meta[0]):
                    continue
                self.head(ch, fid, meta)
            written = self.chunk_on(ch, fid, meta, chunk, done, kind, index, apart)
            if written:
                break
        if not written:
            self.restore(before)
            return 0
        self.closing_meta = meta
        return written

    def put_mixed(self, fid, name, meta, chunk, done, preferred, kind, index, apart):
        """put() for chunks in random order. Files are not kept together, so a file's header
        goes before its first chunk here, again every META_EVERY chunks of that file, and once
        more for every file at the end of the recording."""
        before = self.state()
        for ch in self.order(chunk[0] - done, preferred) if chunk else [0]:
            self.restore(before)
            if self.current is None:        # the start of the recording
                self.begin()
            self.current, self.closing_meta = fid, meta
            if fid not in self.opened:
                marks = {}
                for c in range(self.n):
                    if self.header_ok(c, meta[0]):
                        self.packet(c, meta, fid, T_META)
                        marks[c] = self.length[c]
                if not marks:
                    continue
                self.opened[fid], self.since[fid] = (meta, marks), 0
                self.add_name(name)
                if not self.can_close(meta, apart):
                    continue
            elif self.since[fid] >= META_EVERY and self.fits(ch, self.length[ch], meta[0]):
                self.packet(ch, meta, fid, T_META)
                self.since[fid] = 0
            if chunk is None:               # an empty folder: headers only
                return 1
            written = self.chunk_on(ch, fid, meta, chunk, done, kind, index, apart,
                                    headers=False)
            if written:
                self.since[fid] += 1
                return written
        self.restore(before)
        return 0

    def result(self):
        total = max(self.length) + self.trailer
        total += total % 2
        for ch in range(self.n):
            self.idle(ch, total - self.length[ch])
        self.total = total
        if self.dry:
            return []
        out = Tracks(np.concatenate(t) for t in self.tracks)
        if self.mode == CANCEL:
            out.append(out[0])
            out.inverted = (1,)
        return out

    @property
    def seconds(self):
        return self.total / self.rate

    def timeline(self, files):
        events = sorted(self.events, key=lambda e: (e[0], e[2]))
        return {
            "duration": self.seconds,
            "mode": self.mode,
            "files": {str(i): {"name": files[i].meta["n"], "size": files[i].meta["s"],
                               "chunks": len(files[i].chunks), "parity": len(files[i].parity),
                               "number": i + 1, "of": len(files), "sha": files[i].meta["h"],
                               "folder": bool(files[i].meta.get("d")),
                               "contents": files[i].contents,
                               "id": files[i].file_id}
                      for i in sorted({e[3] for e in events})},
            "events": [[a / self.rate, b / self.rate, *rest] for a, b, *rest in events]}


def _union(first, second):
    out = []
    for a, b in sorted([*first, *second]):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def fill(files, profile, mode, shape, slots, passes=1, dry=False, repeating=False,
         parity_end=False, scatter=False, shuffle=False, listing=True, cursor=None):
    """Write the files into the slots in order, one _Part per slot that receives something.

    parity_end: write parity after all the data of its entry, not after each file.
    scatter: put the parity of all files at random places among all the data.
    shuffle: write the data chunks of all files in one random order.
    A chunk is cut into pieces where the whole of it does not fit: before damage and at the end
    of a slot. The pieces of one chunk may lie in two recordings.

    A slot too small for a header and a chunk is skipped (an error if every slot is the same).
    Raises ValueError when the slots run out, unless a cursor is given.
    cursor: {"at": n, "sent": bytes} starts at item n of the writing order, that many bytes into
    its chunk. It is updated to where writing stopped; "rest" lists the unfinished files.
    Everything written: "at" is None. The order depends only on the files and the parity options,
    so the rest may be written later, on another tape, at another speed or channel mode.
    """
    table = _byte_table(profile)
    tables = {1: table}
    byte_units = 11 * profile.bit_units         # every byte takes the same time
    apart = int(HEADER_APART * 2 * profile.mark_freq)

    def sound(data, f=1):
        if f not in tables:
            tables[f] = _byte_table(replace(profile, space_cycles=profile.space_cycles * f))
        return np.concatenate([tables[f][v] for v in data])

    def block(make, *args):
        data = make(*args)
        return len(data) * byte_units, lambda f=1: sound(data, f)

    def splittable(f, kind, make, i):
        """(length, the whole packet, any piece of it): blocks are only built when used."""
        @functools.cache
        def whole():
            return block(make, i)

        def piece(offset, size):
            return ((size + PIECE_OVERHEAD) * byte_units,
                    lambda s=1: sound(f.piece_packet(kind, i, offset, size), s))

        return len(f.chunk(kind, i)), whole, piece

    slots, parts, part = iter(slots), [], None

    def done():
        if part.current is not None:
            part.close_file(part.closing_meta, apart)
        part.end_listing()
        parts.append(part)

    n = 2 if mode == STEREO else 1
    contents = [(len(data) * byte_units, functools.partial(sound, data))
                for data in (list_packets(files) if listing else [])]

    def writing_order():
        """(file number, preferred track, kind, chunk index, parity written apart).

        An entry is one item of the list being archived: a file, or a folder with its files.
        """
        def chunks(fid, wanted):
            f = files[fid]
            packets = [(T_DATA, i) for i in range(len(f.chunks))]
            packets += [(T_PARITY, i) for i in range(len(f.parity))]
            # later passes swap channels in stereo
            return [(fid, (k + p) % n, kind, i, parity_end and kind == T_PARITY)
                    for p in range(passes)
                    for k, (kind, i) in enumerate(packets) if kind in wanted]

        if not (parity_end or scatter or shuffle):
            for fid in range(len(files)):
                yield from chunks(fid, (T_DATA, T_PARITY)) or [(fid, 0, None, 0, False)]
            return
        def data_of(fid):
            return chunks(fid, (T_DATA,)) or [(fid, 0, None, 0, False)]

        def entry_of(fid):
            return files[fid].meta["n"].split("/")[0]

        # seeded by the contents: measuring and building must give the same layout
        rng = random.Random("|".join(f.meta["h"] + f.meta["n"] for f in files))
        everything = range(len(files))
        data = [item for fid in everything for item in data_of(fid)]
        if shuffle:     # one pass after another, so that repeats stay far apart
            turns = [[] for _ in range(passes)]
            for fid in everything:
                items = data_of(fid)
                size = len(items) // passes or 1
                for p in range(len(items) // size):
                    turns[p] += items[p * size:(p + 1) * size]
            for turn in turns:
                rng.shuffle(turn)
            data = [item for turn in turns for item in turn]
        parity = [item for fid in everything for item in chunks(fid, (T_PARITY,))]

        if scatter:
            rng.shuffle(parity)
            total = len(data) + len(parity)
            spots = set(rng.sample(range(total), len(parity)))
            data, parity = iter(data), iter(parity)
            for spot in range(total):
                yield next(parity if spot in spots else data)
            return
        # after the last data chunk of its file, or of its entry
        group = entry_of if parity_end else lambda fid: fid
        last = {group(item[0]): i for i, item in enumerate(data)}
        waiting = {}
        for item in parity:
            waiting.setdefault(group(item[0]), []).append(item)
        for i, item in enumerate(data):
            yield item
            key = group(item[0])
            if last[key] == i:
                yield from waiting.pop(key, [])

    @functools.cache
    def header(fid):
        return block(files[fid].meta_packet)

    order = writing_order()
    begin, resume = (cursor["at"], cursor["sent"]) if cursor else (0, 0)
    if cursor is not None:
        cursor.update(at=None, sent=0, rest=set())
    for number, (fid, preferred, kind, i, tail) in enumerate(order):
        if number < begin:
            continue
        f, meta = files[fid], header(fid)
        make = {T_DATA: f.data_packet, T_PARITY: f.parity_packet, None: None}[kind]
        chunk = splittable(f, kind, make, i) if make else None
        sent = resume if number == begin else 0
        while True:
            if part is None:
                slot = next(slots, None)
                if slot is None:
                    if cursor is None:
                        raise ValueError("Does not fit on the given tape space")
                    cursor.update(at=number, sent=sent,
                                  rest={fid} | {item[0] for item in order})
                    return parts
                part = _Part(profile, mode, shape, slot, dry)
                part.mixed = shuffle
                part.set_listing(contents)
            if shuffle:
                written = part.put_mixed(fid, f.meta["n"], meta, chunk, sent, preferred, kind, i,
                                         apart)
            else:
                written = part.put(fid, f.meta["n"], meta, chunk, sent, preferred, kind, i, apart,
                                   tail, scatter and kind == T_PARITY)
            if written:
                sent += written
                if chunk is None or sent >= chunk[0]:
                    part.whole.add((fid, kind, i))
                    break
                continue
            if part.names:
                done()
            elif repeating:
                raise ValueError("Maximum length is too short for the leader, the contents list "
                                 "and one chunk")
            part = None
    if part is not None and part.names:
        done()
    return parts


def layout_parts(files, profile, mode, shape, passes=1, max_minutes=0,
                 timelines=None, tape_start=0.0, avoid=(), dry=False, parity_end=False,
                 scatter=False, shuffle=False, listing=True):
    """Return [(channel tracks, file names)], one entry per WAV no longer than max_minutes."""
    if max_minutes:
        slots = itertools.repeat(Slot(tape_start, tape_start + max_minutes * 60, avoid))
    else:
        slots = [Slot(tape_start, math.inf, avoid)]
    parts = fill(files, profile, mode, shape, slots, passes,
                 repeating=bool(max_minutes), dry=dry, parity_end=parity_end,
                 scatter=scatter, shuffle=shuffle,
                 listing=listing)
    out = [(part.result(), part.names) for part in parts]
    if timelines is not None:
        timelines += [part.timeline(files) for part in parts]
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
        for ch, e in enumerate(edges):
            k = np.clip(np.searchsorted(e, t, "right") - 1, 0, len(e) - 2)
            amp = (1 - shape.spike) + shape.spike * np.exp(-(t - e[k]) / tau)
            sign = -1 if ch in getattr(tracks, "inverted", ()) else 1
            cols.append(sign * shape.level * amp * (1 - 2 * (k & 1)))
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
