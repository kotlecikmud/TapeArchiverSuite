"""Where are we? Playback position from the encoder's timeline, decoding time from headers."""
import json
import math

from .container import T_DATA, T_META, T_PARITY

SUFFIX = ".timeline.json"
KINDS = {T_META: "header", T_DATA: "chunk", T_PARITY: "parity"}


def clock(seconds):
    s = int(math.ceil(max(0, seconds)))
    return f"{s // 3600}:{s // 60 % 60:02}:{s % 60:02}" if s >= 3600 else f"{s // 60}:{s % 60:02}"


def save_timeline(wav, timeline):
    with open(wav + SUFFIX, "w", encoding="utf-8") as f:
        json.dump(timeline, f, separators=(",", ":"))


def load_timeline(wav, duration=None):
    """None if there is no timeline, or it belongs to another version of the WAV."""
    try:
        with open(wav + SUFFIX, encoding="utf-8") as f:
            t = json.load(f)
        if duration is not None and abs(t["duration"] - duration) > 0.5:
            return None
        return t
    except (OSError, ValueError, KeyError, TypeError):
        return None


class Playback:
    """timelines: one per part (None where unknown); index: the part being played."""

    def __init__(self, timelines, index):
        self.parts, self.index = timelines, index
        self.now = timelines[index]

    def at(self, t):
        part, later = self.now, [p for p in self.parts[self.index + 1:] if p]
        state = {"part_left": part["duration"] - t,
                 "all_left": part["duration"] - t + sum(p["duration"] for p in later),
                 "file": None, "writing": []}
        events = part["events"]             # [start, end, channel, file, kind, index]
        active = [e for e in events if e[0] <= t < e[1]]
        started = [e for e in events if e[0] <= t]
        if not started:
            return state
        fid = str((active or started)[-1][3])
        info = part["files"][fid]
        mine = [e for e in events if str(e[3]) == fid]
        before = [e for p in self.parts[:self.index] if p for e in p["events"] if str(e[3]) == fid]
        after = [[e for e in p["events"] if str(e[3]) == fid] for p in later]
        done = len(before) + sum(e[1] <= t for e in mine)
        total = len(before) + len(mine) + sum(map(len, after))
        state.update(
            file=info, file_id=int(fid), fraction=done / max(total, 1),
            file_left=max(e[1] for e in mine) - min(t, max(e[1] for e in mine))
            + sum(max(e[1] for e in ev) for ev in after if ev),
            writing=[(e[2], e[4], e[5]) for e in active],
            written={e[5] for e in before + mine
                     if e[4] == T_DATA and (e in before or e[1] <= t)},
            written_parity={e[5] for e in before + mine
                            if e[4] == T_PARITY and (e in before or e[1] <= t)})
        return state


class Eta:
    """Time left for the file being decoded, from its declared size and chunk count."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.fid, self.done, self.chunk = None, -1, 0
        self.shuffled = False

    def update(self, fid, meta, total, packet, profile, mode, now):
        if fid != self.fid:
            self.reset()
            self.fid = fid
        meta = meta or {}
        self.shuffled = meta.get("x") == 2
        chunk = meta.get("k") or max(self.chunk, len(packet.payload))
        parity = meta.get("g", 0) * meta.get("p", 0)
        sequence, passes = total + parity, meta.get("r", 1)
        scattered = packet.ptype == T_PARITY and meta.get("x")
        if packet.ok and packet.ptype != T_META and not scattered:
            pos = packet.index + (total if packet.ptype == T_PARITY else 0)
            # position over all passes: pick the pass that lands nearest to where we were,
            # which also copes with the two stereo tracks wrapping at different moments
            options = [r * sequence + pos for r in range(passes)]
            here = pos if self.done < 0 else min(options, key=lambda g: abs(g - self.done))
            self.done = max(self.done, here)
        if packet.ok and packet.ptype == T_DATA:
            self.chunk = max(self.chunk, len(packet.payload))
        if packet.ok and packet.ptype == T_DATA and not meta.get("k"):
            chunk = self.chunk
        remaining = max(0, sequence * passes - self.done - 1)
        tracks = 2 if meta.get("o", mode) == "stereo" else 1
        byte_s = 11 * profile.bit_units / (2 * profile.mark_freq)
        size = meta.get("z", chunk * total)
        data_bytes = min(chunk, size) if size else 0
        seconds = math.ceil(remaining / tracks) * (data_bytes + 22) * byte_s
        self.until = now + seconds
        self.fraction = 1 - remaining / max(1, sequence * passes)

    def left(self, now):
        return max(0.0, self.until - now)
