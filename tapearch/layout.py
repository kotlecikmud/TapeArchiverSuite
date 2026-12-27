"""Where every block of a recording lies, and finding that place again while reading.

A recording noted on a tape map keeps, besides its start and end:
  blocks: "start,end,channel,type,file,index;..." in seconds on the tape
  ids:    {file: {"id": file id in the packets, "sha": ..., "name": ...}}
  mode:   channel mode
Everything between the blocks is carrier tone (leader, gaps, waiting out damage, trailer).
"""
from functools import lru_cache

from .container import T_DATA, T_META, T_PARITY
from .profiles import CLOCK, STEREO

KINDS = {T_META: "header", T_DATA: "data", T_PARITY: "parity"}
COAST = 15.0        # seconds the head is carried on without a packet
SLIP = 5.0          # tape and audio time may differ this much in one continuous playback
LAG = 3.0           # a block this close behind the head may still arrive


def lanes(channel, mode):
    """Which tape channels a track is on: a mono recording is on both."""
    if mode == STEREO:
        return ("L",) if channel == 0 else ("R",)
    return ("L",) if mode == CLOCK else ("L", "R")


def record(timeline, start=0.0):
    """The layout of one WAV, shifted to where it starts on the tape."""
    blocks = ";".join(f"{start + a:.3f},{start + b:.3f},{ch},{kind},{fid},{index}"
                      for a, b, ch, fid, kind, index in timeline["events"])
    ids = {fid: {"id": f.get("id"), "sha": f.get("sha"), "name": f["name"]}
           for fid, f in timeline["files"].items()}
    return {"blocks": blocks, "ids": ids,
            "mode": (timeline.get("tape") or {}).get("mode") or timeline.get("mode")}


@lru_cache(maxsize=128)
def unpack(text):
    """((start, end, channel, type, file, index), ...)"""
    out = []
    for item in filter(None, text.split(";")):
        a, b, ch, kind, fid, index = item.split(",")
        out.append((float(a), float(b), int(ch), int(kind), fid, int(index)))
    return tuple(out)


class Locator:
    """Works out from the packets being read which recording plays and where the head is."""

    def __init__(self, library):
        self.library = library
        self.reset()

    def reset(self):
        self.where = None           # (tape key, start of the recording)
        self.position = self.at = 0.0
        self.heard = {}             # (tape key, start) -> {block: read correctly}
        self.played = {}            # (tape key, start) -> [[from, to]] stretches listened to

    def recording(self, fid, meta):
        """(tape key, start) of an indexed recording holding this file, else None.

        Works without a stored block layout, and before the head position is known.
        """
        for key, tape in self.library.tapes.items():
            for usage in tape.d["usage"]:
                if any(f["id"] == fid for f in usage.get("ids", {}).values()) or meta and any(
                        f.get("sha") == meta.get("h") and f["name"] == meta.get("n")
                        for f in usage.get("files", [])):
                    return key, usage["start"]
        return None

    def candidates(self, fid, meta, ptype, index, channel):
        out = []
        for key, tape in self.library.tapes.items():
            for usage in tape.d["usage"]:
                if not usage.get("blocks"):
                    continue
                mine = {local for local, f in usage["ids"].items()
                        if f["id"] == fid or (f["id"] is None and meta and f["sha"] == meta.get("h")
                                              and f["name"] == meta.get("n"))}
                if not mine:
                    continue
                found = [b for b in unpack(usage["blocks"])
                         if b[4] in mine and b[3] == ptype and (ptype == T_META or b[5] == index)]
                if usage.get("mode") == STEREO:     # repeats swap channels
                    side = 0 if channel == "L" else 1
                    found = [b for b in found if b[2] == side] or found
                out += [((key, usage["start"]), b) for b in found]
        return out

    def packet(self, fid, meta, packet, channel, now):
        """now: seconds of audio read. True if the head position was updated."""
        found = self.candidates(fid, meta, packet.ptype, packet.index, channel)
        if not found:
            return False
        near = [c for c in found if c[0] == self.where]
        if near:
            expected = self.position + (now - self.at)
            where, block = min(near, key=lambda c: abs(c[1][1] - expected))
        elif packet.ptype == T_META and len(found) > 1:
            return False            # headers are repeated: wait for a chunk
        else:
            where, block = min(found, key=lambda c: c[1][0])
        stretches = self.played.setdefault(where, [])
        if where == self.where and stretches \
                and abs((block[1] - self.position) - (now - self.at)) < SLIP:
            stretches[-1][0] = min(stretches[-1][0], block[0])
            stretches[-1][1] = max(stretches[-1][1], block[1])
        else:                       # first block, or the tape was wound
            stretches.append([block[0], block[1]])
        self.where, self.position, self.at = where, block[1], now
        heard = self.heard.setdefault(where, {})
        heard[block] = heard.get(block, False) or packet.ok
        return True

    def errors(self, where, blocks):
        """The blocks that failed their CRC, or were played past without being heard."""
        heard = self.heard.get(where, {})
        played = self.played.get(where, [])
        return {block for block in blocks
                if (not heard[block] if block in heard else
                    any(a <= block[0] and block[1] <= b - LAG for a, b in played))}

    def head(self, now):
        """Tape position in seconds, carried on for a while between packets."""
        return self.position + min(max(0.0, now - self.at), COAST)
