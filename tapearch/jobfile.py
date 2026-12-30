"""The rest of a job that did not fit on tape, kept to be written later.

A zip holding the prepared (compressed, protected) chunks, so the continuation is made of
exactly the same packets even if the original files have changed or are gone.
"""
import json
import os
import zipfile

from .container import ArchiveFile

SUFFIX = ".tapejob"
FORMAT = 1      # raise it if fill() ever changes the order it writes chunks in


def free_path(out):
    """A name next to the WAV that no other saved job has."""
    base = os.path.splitext(out)[0]
    path, n = base + SUFFIX, 2
    while os.path.exists(path):
        path, n = f"{base}_{n}{SUFFIX}", n + 1
    return path


def save(path, files, state):
    state = dict(state, cursor=dict(state["cursor"], rest=sorted(state["cursor"]["rest"])))
    head = {"format": FORMAT, "state": state, "files": [
        {"path": f.path, "id": f.file_id, "meta": f.meta, "contents": f.contents,
         "parity": len(f.parity)} for f in files]}
    tmp = path + ".tmp"
    with zipfile.ZipFile(tmp, "w") as z:
        z.writestr("job.json", json.dumps(head))
        for i, f in enumerate(files):
            z.writestr(f"{i}.data", b"".join(f.chunks))
            z.writestr(f"{i}.parity", b"".join(f.parity))
    os.replace(tmp, path)


def load(path):
    """(files, state). ValueError if this is not a usable job file."""
    def cut(data, size):
        return [data[i:i + size] for i in range(0, len(data), size)]

    try:
        with zipfile.ZipFile(path) as z:
            head = json.loads(z.read("job.json"))
            if head["format"] != FORMAT:
                raise ValueError("saved by an incompatible version")
            files = []
            for i, f in enumerate(head["files"]):
                chunks = cut(z.read(f"{i}.data"), f["meta"]["k"])
                parity = cut(z.read(f"{i}.parity"), len(chunks[0])) if f["parity"] else []
                files.append(ArchiveFile(f["path"], f["id"], f["meta"], chunks, parity,
                                         f["contents"]))
        return files, head["state"]
    except (zipfile.BadZipFile, KeyError, TypeError, IndexError) as e:
        raise ValueError(f"Not a saved tape job: {e}") from e
