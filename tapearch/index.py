"""The archive index: what lies where on each mapped tape side."""
from .layout import record as layout_record
from .progress import load_timeline


def files_from_timeline(timeline):
    """Per-file positions (seconds on tape) of one recording."""
    info = timeline["tape"]
    spans = {}
    for start, end, _, fid, *_ in timeline["events"]:
        a, b = spans.get(str(fid), (start, end))
        spans[str(fid)] = (min(a, start), max(b, end))
    out = []
    for fid, (a, b) in sorted(spans.items(), key=lambda item: item[1]):
        f = timeline["files"][fid]
        entry = dict(name=f["name"], size=f["size"], sha=f.get("sha"),
                     mode=info.get("mode"), baud=info.get("baud"),
                     start=info["start"] + a, end=info["start"] + b)
        if f.get("folder"):
            entry["folder"] = True      # an empty folder
        if f.get("contents"):           # a one-file archive: say what is in it
            entry["notes"] = "contains " + ", ".join(f["contents"])
        if f.get("split"):
            entry["split"] = f["split"]    # the rest is in other recordings
        out.append(entry)
    if out:
        out[0]["start"] = info["start"]     # the counter you typed in, not an estimate
        out[0]["exact"] = True
    return out


def complete_old_records(library, catalog):
    """Recordings noted before file positions or block layouts existed: use their timelines."""
    changed = False
    wavs = {w for e in catalog.entries for w in str(e.get("wav", "")).split("; ") if w}
    missing = [(t, u) for t in library.tapes.values() for u in t.d["usage"]
               if "files" not in u or "blocks" not in u]
    if not missing:
        return
    timelines = [t for t in (load_timeline(w) for w in wavs) if t and "tape" in t]
    for tape, record in missing:
        for timeline in timelines:
            info = timeline["tape"]
            if info["key"] == tape.key and abs(info["start"] - record["start"]) < 0.05 \
                    and abs(info["end"] - record["end"]) < 0.05:
                record.setdefault("files", files_from_timeline(timeline))
                if "blocks" not in record:
                    record.update(layout_record(timeline, info["start"]))
                changed = True
                break
    if changed:
        library.save()


def counter_text(tape, record):
    """(from, to). A leading ≈ marks a position worked out from the recording's layout."""
    given = record.get("counter")
    start = f"{given:g}" if given is not None else \
        f"{'' if record.get('exact') else '≈'}{tape.counter_at(record['start']):.0f}"
    given = record.get("counter_end")
    end = f"{given:g}" if given is not None else f"≈{tape.counter_at(record['end']):.0f}"
    return start, end


def folder_span(tape, records):
    """One record covering everything in a folder, to show its counter positions."""
    first = min(records, key=lambda r: tape.file_span(r)[0])
    last = max(records, key=lambda r: tape.file_span(r)[1])
    out = dict(first, start=tape.file_span(first)[0], end=tape.file_span(last)[1],
               size=sum(r.get("size", 0) for r in records),
               files=sum(not r.get("folder") for r in records))
    out.pop("counter_end", None)
    if last.get("counter_end") is not None:
        out["counter_end"] = last["counter_end"]
    return out


def cassettes(library):
    """{label: [sides in order]}: one physical tape per entry."""
    out = {}
    for tape in sorted(library.tapes.values(), key=lambda t: (t.d["label"], t.d["side"])):
        out.setdefault(tape.d["label"], []).append(tape)
    return out


def tape_summary(sides, margin=0):
    total, used, free = (sum(x) for x in zip(*(t.space(margin) for t in sides)))
    names = ", ".join(t.d["side"] or "?" for t in sides)
    return total, used, free, f"side{'s' if len(sides) > 1 else ''} {names} mapped"


def surface(tape):
    """Everything on one side in tape order: (position, kind, data)."""
    rows = []
    for usage in tape.d["usage"]:
        if usage.get("files"):
            rows += [(f["start"], "file", (usage, f)) for f in usage["files"]]
        else:
            rows.append((usage["start"], "recording", usage))
    left, right = ([tuple(x) for x in tape.d["bad"][c]] for c in ("L", "R"))
    for a, b in sorted(set(left) | set(right)):
        which = "L+R" if (a, b) in left and (a, b) in right else "L" if (a, b) in left else "R"
        rows.append((a, "damaged", (a, b, which)))
    rows += [(a, "free", (a, b)) for a, b in tape.free(0)]      # good on both channels
    return sorted(rows, key=lambda row: row[0])


def forget(library, catalog, lost):
    """Drop the catalog entries of removed files that have now been overwritten."""
    still = {(t.key, f["name"], f.get("sha")) for t in library.tapes.values()
             for u in t.d["usage"] for f in u.get("files", [])}
    gone = set(lost) - still
    if gone:
        catalog.entries = [e for e in catalog.entries if (
            f"{e.get('tape')} / {e.get('side')}", e.get("name"), e.get("sha256")) not in gone]
        catalog.save()


def set_removed(records, removed):
    """Free (or take back) the space of files or whole recordings; details stay."""
    for r in records:
        if removed:
            r["removed"] = True
        else:
            r.pop("removed", None)


def rename(catalog, tape, usage, record, name):
    """Rename a file in the index. The data on tape keeps the old name."""
    old = record["name"]
    if name == old:
        return
    if any(f is not record and f["name"] == name for f in usage.get("files", [])):
        raise ValueError(f"This recording already has '{name}'")
    for f in usage.get("ids", {}).values():
        if f["name"] == old:
            f["name"] = name
    for e in catalog.entries:
        if (e.get("name"), e.get("sha256")) == (old, record.get("sha")) \
                and f"{e.get('tape')} / {e.get('side')}" == tape.key:
            e["name"] = name
    record["name"] = name


def unplaced(library, catalog):
    """Catalog entries that are not on any mapped side."""
    placed = {(t.key, f["name"], f.get("sha")) for t in library.tapes.values()
              for u in t.d["usage"] for f in u.get("files", [])}
    result = []
    for e in catalog.entries:
        key = f"{e.get('tape', '')} / {e.get('side', '')}"
        if (key, e.get("name"), e.get("sha256")) not in placed \
                and (key, e.get("name"), None) not in placed:
            result.append(e)
    return result
