"""Rebuild a lost map of a tape side by playing it: test signal and recordings.

The playback must run without pauses from the start counter. Map time is audio time, counted so that
the test signal's block numbers fit, or else from the first carrier heard.
"""
import json
from datetime import datetime

import numpy as np

from .container import (PACKET_OVERHEAD, PIECE, T_DATA, T_LIST, T_MAP, T_META, T_PARITY, T_PIECE,
                        read_list)
from .demodulator import Decoder
from .profiles import MONO, PROFILES, STEREO
from .tapemap import BLOCK_S, CHANNELS, LEAD, merge, signal_position, subtract

GAP = 10.0          # silence of packets this long ends a recording


class Rebuilder:
    def __init__(self, rate):
        self.rate, self.samples, self.carrier = rate, 0, None
        # one decoder per channel, or a block heard on both would be reported once only.
        # PROFILES[2] reads 300 to 1200 baud, PROFILES[3] 2400
        self.decoders = [(c, Decoder(rate, p, MONO)) for p in PROFILES[2:] for c in (0, 1)]
        self.found = []         # (start, end, channel, packet, level, baud)

    def feed(self, audio):
        audio = audio if audio.ndim == 2 else audio[:, None]
        if audio.shape[1] == 1:
            audio = np.repeat(audio, 2, axis=1)
        for i in range(0, len(audio), self.rate // 10):
            part = audio[i:i + self.rate // 10]
            self.samples += len(part)
            for c, dec in self.decoders:
                for _, p in dec.feed(part[:, c:c + 1]):
                    self._note(dec, c, p)
                if self.carrier is None and any(f.signal for f in dec.fronts):
                    self.carrier = self.samples / self.rate

    def _note(self, dec, ch, p):
        bits = dec.data[0].bits
        seconds = (len(p.payload) + PACKET_OVERHEAD) * 11 * bits / (2 * dec.profile.space_freq)
        now = self.samples / self.rate
        self.found.append((now - seconds, now, ch, p, float(dec.fronts[0].env),
                           dec.profile.space_freq * 2 // bits if bits else 0))

    def result(self):
        for c, dec in self.decoders:
            for _, p in dec.finish():
                self._note(dec, c, p)
        found = sorted((f for f in self.found if f[3].ok), key=lambda f: f[1])
        if not found:
            raise ValueError("Nothing readable was heard")
        first = found[0]
        zero = (first[1] - signal_position(first[3].index) if first[3].ptype == T_MAP
                else self.carrier or first[0] - LEAD)
        duration = found[-1][1] - zero
        signals, data = {}, []
        for f in found:
            (signals.setdefault(f[3].file_id, []) if f[3].ptype == T_MAP else data).append(f)
        bad, heard, segments, passes = {c: [] for c in CHANNELS}, [], [], []
        for sid, blocks in signals.items():
            offset = float(np.median([f[1] - signal_position(f[3].index) for f in blocks])) - zero
            offset = 0.0 if abs(offset) < 1 else max(0.0, offset)
            shift = round(offset / BLOCK_S)
            indices = [f[3].index for f in blocks]
            lo, hi = min(indices), max(indices) + 1
            heard.append([offset + (LEAD + lo * BLOCK_S if lo else 0), offset + LEAD + hi * BLOCK_S])
            record = {"signal": sid, "blocks": shift + hi, "level": {},
                      "when": datetime.now().strftime("%Y-%m-%d %H:%M")}
            for n, c in enumerate(CHANNELS):
                level = {f[3].index: f[4] for f in blocks if f[2] == n}
                typical = float(np.median(list(level.values()))) if level else 0
                rel = [round(level[i] / typical, 2) if i in level and level[i] >= 0.3 * typical
                       else 0 for i in range(lo, hi)]
                record["level"][c] = round(typical, 5)
                record[c] = [None] * (shift + lo) + rel
                bad[c] += [[offset + LEAD + i * BLOCK_S, offset + LEAD + (i + 1) * BLOCK_S]
                           for i, v in zip(range(lo, hi), rel) if not v]
            passes.append(record)
            segments.append([sid, offset])
        recordings = [self._recording(g, zero) for g in self._groups(data)]
        heard += [[r["start"], r["end"]] for r in recordings]
        unknown = subtract([[0, duration]], heard)      # nothing heard: do not write there
        unknown = [[a, b] for a, b in unknown if b - a > GAP]
        return {"duration": duration, "segments": segments, "passes": passes,
                "unverified": unknown, "recordings": recordings,
                "bad": {c: merge(bad[c] + unknown) for c in CHANNELS}}

    @staticmethod
    def _groups(data):
        groups = []
        for f in data:
            if not groups or f[0] - groups[-1][-1][1] > GAP:
                groups.append([])
            groups[-1].append(f)
        return groups

    @staticmethod
    def _recording(group, zero):
        events, metas = [], {}
        for a, b, ch, p, _, _ in group:
            kind, index = p.ptype, p.index
            if kind == T_LIST:
                for row in read_list(p.payload)[1]:
                    metas.setdefault(row[1], {"n": row[2], "s": row[3]})
                continue
            if kind == T_PIECE:
                kind = PIECE.unpack_from(p.payload)[0]
            if kind not in (T_META, T_DATA, T_PARITY):
                continue
            if kind == T_META and p.ptype == T_META:
                try:
                    metas[p.file_id] = json.loads(p.payload)
                except ValueError:
                    pass
            events.append((a, b, ch, p.file_id, kind, index))
        # the same block on both channels at once means a mono recording
        unique, data, doubled = [], 0, 0
        for e in events:
            same = any(u[3:6] == e[3:] and u[2] != e[2] and abs(u[1] - e[1]) < 0.3
                       for u in unique[-6:])
            if e[4] != T_META:          # stereo writes some headers on both channels too
                data += 1
                doubled += same
            unique.append(e + (same,))
        mode = MONO if doubled > data / 4 else STEREO
        unique = [e[:6] for e in unique if not (mode == MONO and e[6])]
        ids, files = {}, []
        for fid in dict.fromkeys(e[3] for e in unique):
            mine = [e for e in unique if e[3] == fid]
            meta = metas.get(fid, {})
            name = meta.get("n", f"unknown file {fid}")
            ids[str(fid)] = {"id": fid, "sha": meta.get("h"), "name": name}
            files.append({"name": name, "size": meta.get("s", 0), "sha": meta.get("h"),
                          "mode": mode, "baud": group[0][5], "app": meta.get("v"),
                          "start": max(0, mine[0][0] - zero), "end": mine[-1][1] - zero})
        blocks = ";".join(f"{a - zero:.3f},{b - zero:.3f},{0 if mode == MONO else ch},{k},{f},{i}"
                          for a, b, ch, f, k, i in unique)
        return {"start": max(0, group[0][0] - zero - LEAD), "end": group[-1][1] - zero + 2,
                "name": ", ".join(f["name"] for f in files) or "recording", "files": files,
                "layout": {"blocks": blocks, "ids": ids, "mode": mode}}


def restore(library, label, side, start, end, k, found, markers=()):
    """Save what Rebuilder.result() returned as the map of label / side."""
    signals = found["segments"]
    main = next((s for s, at in signals if at == 0), None)
    tape = library.add_map(label, side, start, end, k, found["duration"], found["bad"], markers,
                           signal=main)
    tape.d["segments"] = [s for s in signals if s[0] != main]
    tape.d["unverified"] = found["unverified"]
    if found["passes"]:
        tape.d["acms"] = {"version": 1, "passes": found["passes"]}
    for r in found["recordings"]:
        library.add_usage(tape.key, r["start"], min(r["end"], found["duration"]), r["name"],
                          r["files"], r["layout"])
    library.save()
    return tape
