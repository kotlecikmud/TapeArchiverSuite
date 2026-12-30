"""What has been read so far, kept on disk so that reading can carry on another day."""
import json
import os
import zipfile

from .container import Assembler, Incoming

FORMAT = 1


def unfinished(asm):
    return bool(asm) and (any(not f.saved_to for f in asm.files.values())
                          or bool(set(asm.listed) - set(asm.files)))


def save(path, asm):
    """Atomically; the file is removed once nothing is left unfinished."""
    with asm.lock:          # the reader thread adds packets meanwhile
        if not unfinished(asm):
            return forget(path)
        blobs, files = [], []

        def keep(data):
            blobs.append(bytes(data))
            return len(blobs) - 1

        for f in asm.files.values():
            files.append(dict(
                id=f.file_id, total=f.total, meta=f.meta, saved_to=f.saved_to,
                chunks=[[i, keep(d)] for i, d in f.chunks.items()],
                parity=[[i, keep(d)] for i, d in f.parity.items()],
                bad=sorted(f.bad), parity_bad=sorted(f.parity_bad),
                recovered=sorted(f.recovered),
                pieces=[[kind, i, keep(buf), have] for (kind, i), (buf, have) in f.pieces.items()]))
        head = json.dumps({"format": FORMAT, "files": files,
                           "listed": [[fid, *value] for fid, value in asm.listed.items()]})
    tmp = str(path) + ".tmp"
    with zipfile.ZipFile(tmp, "w") as z:
        z.writestr("state.json", head)
        z.writestr("blobs.json", json.dumps([len(b) for b in blobs]))
        z.writestr("blobs.bin", b"".join(blobs))
    os.replace(tmp, path)


def load(path, out_dir):
    """An Assembler as it was, or None if nothing was saved. ValueError: unusable file."""
    if not os.path.exists(path):
        return None
    try:
        with zipfile.ZipFile(path) as z:
            head = json.loads(z.read("state.json"))
            sizes, data = json.loads(z.read("blobs.json")), z.read("blobs.bin")
        if head["format"] != FORMAT:
            raise ValueError("saved by an incompatible version")
        blobs, at = [], 0
        for size in sizes:
            blobs.append(data[at:at + size])
            at += size
        asm = Assembler(out_dir)
        for d in head["files"]:
            asm.files[d["id"]] = Incoming(
                d["id"], d["total"], d["meta"], saved_to=d["saved_to"],
                chunks={i: blobs[b] for i, b in d["chunks"]},
                parity={i: blobs[b] for i, b in d["parity"]},
                bad=set(d["bad"]), parity_bad=set(d["parity_bad"]),
                recovered=set(d["recovered"]),
                pieces={(kind, i): (bytearray(blobs[b]), have)
                        for kind, i, b, have in d["pieces"]})
        asm.listed = {fid: (key, row) for fid, key, row in head["listed"]}
        return asm
    except (OSError, zipfile.BadZipFile, KeyError, TypeError, IndexError) as e:
        raise ValueError(f"Unreadable reading progress: {e}") from e


def forget(path):
    if os.path.exists(path):
        os.remove(path)
