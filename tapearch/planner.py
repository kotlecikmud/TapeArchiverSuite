"""Spread a set of files over the free stretches of the mapped tape sides.

Each stretch becomes its own recording (its own WAV) with its own leader and file headers.
The decoder collects the chunks of a file over several recordings.
"""
import math
from dataclasses import dataclass

from .container import T_DATA, T_PARITY
from .modulator import Slot, fill
from .progress import clock
from .tapemap import CHANNELS, intersect, merge

GUARD = 5.0         # default seconds kept between a new recording and existing ones


@dataclass
class TapeSlot(Slot):
    """A gap between recordings on one mapped side. Damage inside it is skipped."""
    key: str = ""
    good: float = 0.0       # seconds of healthy tape inside, averaged over the tracks
    counter: float = 0.0    # where to wind to before recording
    blocked: object = ()    # where a recording cannot begin or end


def _next_counter(tape, seconds):
    """The first whole counter value at or after this position."""
    counter = math.ceil(tape.counter_at(seconds) - 1e-6)
    return min(max(counter, tape.d["start"]), tape.d["end"])


def _gaps(tape, guard):
    """[(first, last)] usable positions between recordings, keeping clear of them."""
    taken = merge([[a, b] for a, b, _ in tape.occupied()])
    edges = [[None, None]] + taken + [[None, None]]
    out = []
    for before, after in zip(edges, edges[1:]):
        a = 0.0 if before[1] is None else before[1] + guard
        b = tape.d["duration"] if after[0] is None else after[0] - guard
        out.append((a, b))
    return out


def _slot(tape, start, end, margin, stereo, counter=None):
    avoid = tape.avoid_channels(margin)
    both = intersect(avoid["L"], avoid["R"])
    either = merge(avoid["L"] + avoid["R"])

    def good(stretches):
        return end - start - sum(b - a for a, b in intersect([[start, end]], stretches))

    seconds = sum(good(avoid[c]) for c in CHANNELS) / 2 if stereo else good(either)
    return TapeSlot(start, end, avoid, tape.speeds(margin), tape.key, max(0.0, seconds),
                    _next_counter(tape, start) if counter is None else counter,
                    both if stereo else either)


def free_slots(tapes, margin, stereo, guard=GUARD, minimum=8.0):
    """Every usable gap of every mapped side. tapes: {key: Tape}."""
    out = []
    for key in sorted(tapes):
        tape = tapes[key]
        for a, b in _gaps(tape, guard):
            if b - a < minimum:
                continue
            # do not start or end inside damage
            for x, y in _slot(tape, a, b, margin, stereo).blocked:
                if x <= a < y:
                    a = y
                if x < b <= y:
                    b = x
            if b - a < minimum:
                continue
            a = max(a, tape.time_at(_next_counter(tape, a)))    # what you can dial in
            if b - a >= minimum:
                out.append(_slot(tape, a, b, margin, stereo))
    return out


def chosen_slot(tape, counter, margin, stereo, guard=GUARD):
    """The stretch from the counter typed by the user up to the next recording."""
    start = tape.time_at(counter)
    taken = tape.occupied()
    for a, b, name in taken:
        if a - 0.05 <= start < b - 0.05:
            raise ValueError(f"Would overwrite '{name}'. Press 'Next free' "
                             "or forget old recordings in Tape maps.")
    later = [a for a, _, _ in taken if a >= start]
    end = min(later) - guard if later else tape.d["duration"]
    return _slot(tape, start, max(start, end), margin, stereo, counter)


@dataclass
class Plan:
    slots: list                 # the stretches used, in recording order
    seconds: list               # length of each recording
    missing_bytes: int = 0      # compressed data with no copy on any tape
    missing_data: int = 0       # ... as a number of chunks
    missing_parity: int = 0
    extra_seconds: float = 0.0  # healthy tape still needed to write the rest

    @property
    def complete(self):
        return not (self.missing_data or self.missing_parity or self.extra_seconds)


class Planner:
    def __init__(self, files, profile, mode, shape, passes=1,
                 parity_end=False, scatter=False, shuffle=False, listing=True, cursor=None):
        self.files = files
        self.cursor = cursor        # where an earlier session stopped, see fill()
        self.left = None            # after build(): where this one stopped
        self.args = dict(passes=passes, parity_end=parity_end, scatter=scatter,
                         shuffle=shuffle, listing=listing)
        self.profile, self.mode, self.shape = profile, mode, shape

    def fill(self, slots, dry, cursor=None):
        return fill(self.files, self.profile, self.mode, self.shape, slots, dry=dry,
                    cursor=cursor, **self.args)

    def _start(self):
        return dict(self.cursor) if self.cursor else None

    def measure(self, slots):
        """What these stretches would hold; the rest goes to an imaginary endless tape."""
        rest = Slot()
        parts = self.fill([*slots, rest], True, self._start())
        for part in parts:
            part.result()
        real = [p for p in parts if p.slot is not rest]
        plan = Plan([p.slot for p in real], [p.seconds for p in real])
        over = [p for p in parts if p.slot is rest]
        if over:
            written = set().union(*(p.whole for p in real))
            lost = {(e[3], e[4], e[5]) for p in over for e in p.events} - written
            data = [(fid, i) for fid, kind, i in lost if kind == T_DATA]
            plan.missing_data = len(data)
            plan.missing_bytes = sum(len(self.files[fid].chunks[i]) for fid, i in data)
            plan.missing_parity = sum(kind == T_PARITY for _, kind, _ in lost)
            plan.extra_seconds = sum(p.seconds for p in over)
        return plan

    def best(self, slots, preferred=None, first=None):
        """The layout to propose. It starts on the preferred side whenever that has room.

        first: the stretch starting at the counter the user typed. Used alone if it is enough.
        The preferred side is filled from there on (then its earlier gaps), and only what is
        left goes to other sides, in as few recordings as possible. An incomplete plan holds
        everything that fits; the rest can be written later.
        """
        if first:
            # the typed counter replaces the gap it lies in
            slots = [s for s in slots if s.key != first.key
                     or not s.start - GUARD <= first.start < s.end] + [first]
        anchor = first.start if first else 0.0
        home = sorted((s for s in slots if first is None and s.key == preferred
                       or first and s.key == first.key),
                      key=lambda s: (s is not first, s.start < anchor, s.start))
        others = [s for s in slots if s not in home]

        for slot in [first] if first else sorted(home, key=lambda s: s.good):
            plan = self.measure([slot])
            if plan.complete and plan.slots:
                return plan
        if not home:
            for slot in sorted(others, key=lambda s: s.good):
                plan = self.measure([slot])
                if plan.complete and plan.slots:
                    return plan

        others.sort(key=lambda s: (-s.good, s.key, s.start))
        plan = self.measure(home + others)
        if plan.complete and len(plan.slots) > 1 and plan.slots[-1] not in home:
            # the last one may not need a large stretch
            for slot in sorted(others, key=lambda s: s.good):
                if slot not in plan.slots:
                    trial = self.measure(plan.slots[:-1] + [slot])
                    if trial.complete and len(trial.slots) == len(plan.slots):
                        plan = trial
                        break
        # fewer cassette swaps: record the other sides in tape order
        order = [s for s in plan.slots if s in home] \
            + sorted((s for s in plan.slots if s not in home), key=lambda s: (s.key, s.start))
        if order != plan.slots:
            trial = self.measure(order)
            if (trial.extra_seconds <= plan.extra_seconds and len(trial.slots) <= len(plan.slots)
                    and trial.complete >= plan.complete):
                plan = trial
        return plan

    def build(self, plan):
        """The finished recordings: fill()'s parts, with audio. self.left: what remains."""
        cursor = self._start() or {"at": 0, "sent": 0}
        parts = self.fill(plan.slots, False, cursor)
        self.left = None if cursor["at"] is None else cursor
        return [(part, part.result()) for part in parts]


def partial_text(plan):
    """What a partial plan leaves for later."""
    what = (f"{plan.missing_bytes} bytes (compressed), {plan.missing_data} data chunk(s)"
            if plan.missing_data else "parity or repeat passes only")
    return (f"Not everything fits on the free mapped tape. Left for later: {what}; about "
            f"{clock(plan.extra_seconds)} of healthy tape.\nThe rest is saved as a job file. "
            "Record these parts, map another tape or side, select it and press "
            "'Continue saved job…'.")


def shortage_text(plan, files):
    """What does not fit and how much more tape it needs."""
    data = sum(len(c) for f in files for c in f.chunks)
    lines = [f"Not enough free tape. {plan.missing_bytes} of {data} bytes (compressed) "
             f"do not fit: {plan.missing_data} data chunk(s)"
             + (f" and {plan.missing_parity} parity chunk(s)" if plan.missing_parity else "") + "."]
    if not plan.missing_data:
        lines = ["Not enough free tape. Every data chunk fits once, but "
                 + (f"{plan.missing_parity} parity chunk(s) do not." if plan.missing_parity
                    else "not all repeats (passes) do.")]
    lines.append(f"About {plan.extra_seconds / 60:.1f} more minutes "
                 f"({clock(plan.extra_seconds)}) of healthy tape are needed to write all chunks. "
                 "Map another tape or side, free some space, or lower error correction / passes. "
                 "Nothing was generated.")
    return "\n".join(lines)


def stop_limit(tape, start, end):
    """(position where healthy data begins after this recording, its name or None)."""
    later = [u for u in tape.occupied() if u[0] >= end - 0.05]
    if not later:
        return tape.d["duration"], None
    return later[0][0], later[0][2]


def stop_text(tape, start, end):
    """Where to start and where to stop the deck for one recording."""
    limit, name = stop_limit(tape, start, end)
    stop = math.ceil(tape.counter_at(end) * 10 - 1e-6) / 10
    lines = [f"Tape {tape.key}: wind to counter {math.ceil(tape.counter_at(start) * 10 - 1e-6) / 10:g}"
             ", then start recording.",
             f"STOP the deck when the audio ends, at about counter {stop:g}."]
    if name:
        lines.append(f"Never pass counter {math.floor(tape.counter_at(limit) * 10) / 10:g}: "
                     f"'{name}' starts there and would be erased "
                     f"({max(0, limit - end):.0f} s after the audio ends).")
    else:
        lines.append("No recording is listed after this one; still stop to keep the rest of the "
                     "tape as it was.")
    return "\n".join(lines)


def plan_text(plan, tapes):
    """A readable proposal."""
    lines = []
    for n, (slot, seconds) in enumerate(zip(plan.slots, plan.seconds), 1):
        tape = tapes[slot.key]
        end = slot.start + seconds
        lines.append(f"Part {n}: {slot.key}, counter {slot.counter:g} to "
                     f"≈{tape.counter_at(end):.0f} ({clock(seconds)})")
    return "\n".join(lines)
