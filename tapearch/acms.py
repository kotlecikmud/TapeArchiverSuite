"""ACMS quality profiles: the tape side in indices of a few test blocks, scored over every pass.

A pass is what MapReader heard: {"signal": id, "when": text, "blocks": n, "L": [...], "R": [...]},
per channel one relative level (0..1) per test block, 0 = not read. Passes are never overwritten.
BER, SNR, timing and single tone response are not measured, so they are not reported.
"""
from math import log10

PER_INDEX = 8       # test blocks per index, about 2.8 s of tape
CHANNELS = ("L", "R")


def _channel(passes, c, i):
    """(Q, read %, spread) of one index on one channel; None if no pass reached it."""
    scores, ratios = [], []
    for p in passes:
        # None: a pass over a part of the side did not cover this block
        part = [v for v in p[c][i * PER_INDEX:(i + 1) * PER_INDEX] if v is not None]
        if part:
            scores.append(100 * sum(min(1, v) for v in part) / len(part))
            ratios.append(100 * sum(v > 0 for v in part) / len(part))
    if not scores:
        return None
    read = sum(ratios) / len(ratios)
    q = 0.5 * sum(scores) / len(scores) + 0.3 * min(scores) + 0.2 * read
    return q, read, max(scores) - min(scores)


def detail(passes, c, i):
    """Figures of one index on one channel, from the latest pass that covered it."""
    for p in reversed(passes):
        part = [v for v in p[c][i * PER_INDEX:(i + 1) * PER_INDEX] if v is not None]
        if part:
            heard = [v for v in part if v > 0]
            mean = sum(heard) / len(heard) if heard else 0
            typical = p.get("level", {}).get(c)     # absent in older readings
            db = 20 * log10(typical * mean) if typical and mean else None
            return {"read": round(100 * len(heard) / len(part)), "level": round(100 * mean),
                    "fluctuation": round(100 * (sum((v - mean) ** 2 for v in heard)
                                                / max(1, len(heard))) ** 0.5),
                    "db": None if db is None else round(db, 1)}


def profiles(passes):
    """One record per index."""
    blocks = max((p["blocks"] for p in passes), default=0)
    out = []
    for i in range((blocks + PER_INDEX - 1) // PER_INDEX):
        found = {c: _channel(passes, c, i) for c in CHANNELS}
        if None in found.values():
            continue
        q = round(min(f[0] for f in found.values()))
        read = min(f[1] for f in found.values())
        reached = [p for p in passes if _channel([p], "L", i)]
        fresh = len({p["signal"] for p in reached})     # rereads are not independent
        spread = max(f[2] for f in found.values())
        confidence = max(0, round(min(100, 40 * fresh + 10 * (len(reached) - fresh)) - spread / 2))
        status = ("UNREADABLE" if not read else "DAMAGED" if q < 50 else
                  "DEGRADED" if q < 85 or read < 100 else
                  "VERIFIED" if fresh > 1 else "TESTED")
        first = [_channel(reached[:1], c, i)[0] for c in CHANNELS]
        out.append({"index": i, "quality": q, "status": status, "confidence": confidence,
                    "passes": len(reached), "L": round(found["L"][0]), "R": round(found["R"][0]),
                    "drift": q - round(min(first)), "baud": advised_baud(q)})
    return out


def advised_baud(q):
    """Advice only. The map is read at 1200 baud, so nothing faster is ever advised."""
    return 1200 if q >= 85 else 600 if q >= 70 else 300 if q >= 1 else None


def summary(passes):
    found = profiles(passes)
    if not found:
        return "no quality data (map this side again)"
    count = {}
    for p in found:
        count[p["status"]] = count.get(p["status"], 0) + 1
    worst = min(found, key=lambda p: p["quality"])
    falling = sum(p["drift"] <= -10 for p in found)
    usable = [p["baud"] for p in found if p["status"] not in ("DAMAGED", "UNREADABLE")]
    return (f"{len(passes)} pass(es), {len(found)} indices: "
            + ", ".join(f"{n} {s}" for s, n in sorted(count.items()))
            + f". Worst: index {worst['index']} (quality {worst['quality']}, confidence "
            f"{worst['confidence']}). Degrading: {falling}."
            + (f" Advised speed for all usable tape: {min(usable)} baud." if usable else ""))
