"""Which recordings on the mapped tapes hold what the reader still lacks."""
import math

from .container import T_DATA
from .layout import unpack


def wanted(asm):
    """{file id: (name, missing data chunk numbers)} of every unfinished file. An empty set of
    numbers stands for a file or folder of which nothing was heard and that has no chunks."""
    out = {}
    for fid, (_, row) in asm.listed.items():
        if fid not in asm.files:
            out[fid] = row[2], set(range(row[4]))
    for fid, f in asm.files.items():
        if f.saved_to or f.error:
            continue
        row = asm.listed.get(fid)
        name = (f.meta or {}).get("n") or (row[1][2] if row else f"file {fid:08X}")
        out[fid] = name, set(range(f.total)) - set(f.chunks)
    return out


def plan(asm, library):
    """(recordings to read, chunks on no listed recording).

    As few recordings as cover what is missing, in tape order:
    [dict(key, label, side, start, counter, chunks, names)].
    """
    need = wanted(asm)
    missing = {(fid, i) for fid, (_, chunks) in need.items() for i in (chunks or [None])}
    holds = {}
    for key, tape in library.tapes.items():
        for usage in tape.d["usage"]:
            ids = {local: f["id"] for local, f in usage.get("ids", {}).items()}
            found = set()
            for block in unpack(usage.get("blocks", "")):
                fid = ids.get(block[4])
                if fid not in need:
                    continue
                if not need[fid][1]:
                    found.add((fid, None))
                elif block[3] == T_DATA:
                    found.add((fid, block[5]))
            if found & missing:
                holds[key, usage["start"]] = found & missing, tape, usage
    out, left = [], set(missing)
    while holds:
        best = max(sorted(holds), key=lambda k: len(holds[k][0] & left))
        found, tape, usage = holds.pop(best)
        new = found & left
        if not new:
            break
        left -= new
        counter = usage.get("counter")
        if counter is None:
            counter = tape.counter_at(usage["start"])
        out.append(dict(key=best[0], label=tape.d["label"], side=tape.d["side"], start=best[1],
                        counter=math.floor(counter + 1e-6), chunks=len(new),
                        names=sorted({need[fid][0] for fid, _ in new})))
    return sorted(out, key=lambda r: (r["key"], r["start"])), len(left)


def _where(r):
    side = f", side {r['side']}" if r["side"] else ""
    return f"tape {r['label']}{side}, counter {r['counter']}"


def _what(r):
    names = ", ".join(r["names"][:2]) + (f" +{len(r['names']) - 2} more" if len(r["names"]) > 2 else "")
    return f"{r['chunks']} missing chunk(s) of {names}"


def text(asm, library, reading=None, last=None):
    """The banner; "" when nothing is missing.

    reading: (tape key, start) being heard now. last: the tape key read most recently.
    """
    need = wanted(asm)
    if not need:
        return ""
    recordings, nowhere = plan(asm, library)
    lines = []
    if recordings:
        here = [r for r in recordings if (r["key"], r["start"]) == reading]
        others = [r for r in recordings if r not in here]
        if here:
            lines.append(f"Keep playing: {_what(here[0])} are on this recording.")
        if others:
            others.sort(key=lambda r: r["key"] != last)     # no cassette swap first
            first = others[0]
            lines.append(f"{'After it' if here else 'NEXT'}: {_where(first)}, then press play "
                         f"({_what(first)}).")
            if others[1:]:
                lines.append("Later: " + "; ".join(_where(r) for r in others[1:4])
                             + (f"; and {len(others) - 4} more" if len(others) > 4 else ""))
    if nowhere:
        lines.append(f"{nowhere} missing item(s) are on no recording in your tape maps (not "
                     "written yet, not confirmed as recorded, or mapped on another computer).")
    if not lines:
        lines.append(f"{len(need)} file(s) still incomplete.")
    return "\n".join(lines)
