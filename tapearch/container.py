"""Archive format: compression, CRC-protected packets and file reassembly."""
import binascii
import bz2
import hashlib
import json
import lzma
import os
import struct
import threading
import zlib
from dataclasses import dataclass, field
from datetime import datetime

from . import fec

MAGIC = b"\xA5\x5A"
HEAD = struct.Struct(">2sBBIHHH")   # magic, version, type, file id, index, total, length
from .version import VERSION

T_META, T_DATA, T_PARITY, T_MAP, T_PIECE, T_LIST = 1, 2, 3, 4, 5, 6
LIST_BLOCK = 300    # bytes of contents list per packet, before compression
# A chunk that does not fit where the tape has room is cut into pieces. Each piece packet starts
# with: T_DATA or T_PARITY, offset in the chunk, length of the whole chunk.
PIECE = struct.Struct(">BHH")
PACKET_OVERHEAD = HEAD.size + 2 + 4
MAX_CHUNKS = 0xFFFF
MAX_FILE = 64 * 1024 * 1024

_PACK = {"store": lambda d: d,
         "zlib": lambda d: zlib.compress(d, 9),
         "bz2": lambda d: bz2.compress(d, 9),
         "lzma": lambda d: lzma.compress(d, preset=9 | lzma.PRESET_EXTREME)}
COMPRESSIONS = ["auto", *_PACK]


def compress(data, method="auto"):
    if method != "auto":
        return method, _PACK[method](data)
    results = [(name, fn(data)) for name, fn in _PACK.items()]
    return min(results, key=lambda r: len(r[1]))


def decompress(method, data, size):
    """Bounded decompression: never produces much more than the declared size."""
    if method == "store":
        return data
    makers = {"zlib": zlib.decompressobj, "bz2": bz2.BZ2Decompressor,
              "lzma": lzma.LZMADecompressor}
    return makers[method]().decompress(data, size + 1)


def build_packet(ptype, file_id, index, total, payload):
    head = HEAD.pack(MAGIC, 1, ptype, file_id, index, total, len(payload))
    head += struct.pack(">H", binascii.crc_hqx(head, 0xFFFF))
    return head + payload + struct.pack(">I", zlib.crc32(head + payload))


@dataclass
class Packet:
    ok: bool
    ptype: int
    file_id: int
    index: int
    total: int
    payload: bytes = b""
    offset: int = None      # set, with length, if the payload is only a piece of a chunk
    length: int = None


def _packet(ok, ptype, fid, index, total, payload):
    """Pieces get the type of their chunk, so only the Assembler has to tell them apart."""
    offset = length = None
    if ptype == T_PIECE:
        kind, offset, length = PIECE.unpack(payload[:PIECE.size].ljust(PIECE.size, b"\0"))
        ptype = kind if kind == T_PARITY else T_DATA    # a damaged one may say anything
        payload = payload[PIECE.size:]
    return Packet(ok, ptype, fid, index, total, payload if ok else b"", offset, length)


class PacketParser:
    """Finds packets in a byte stream; resynchronises after any damage."""
    FULL = HEAD.size + 2

    def __init__(self):
        self.buf = bytearray()

    def feed(self, data):
        self.buf += data
        out = []
        while True:
            i = self.buf.find(MAGIC)
            if i < 0:
                del self.buf[:-1]
                return out
            del self.buf[:i]
            if len(self.buf) < self.FULL:
                return out
            head = bytes(self.buf[:self.FULL])
            if binascii.crc_hqx(head[:-2], 0xFFFF) != int.from_bytes(head[-2:], "big"):
                del self.buf[:2]
                continue
            _, _, ptype, fid, index, total, length = HEAD.unpack(head[:-2])
            end = self.FULL + length + 4
            if len(self.buf) < end:
                return out
            payload = bytes(self.buf[self.FULL:end - 4])
            ok = zlib.crc32(head + payload) == int.from_bytes(self.buf[end - 4:end], "big")
            out.append(_packet(ok, ptype, fid, index, total, payload))
            del self.buf[:end if ok else 2]

    def flush(self):
        """End of signal: rescan behind any truncated packet."""
        out = []
        while len(self.buf) > self.FULL:
            del self.buf[:2]
            out += self.feed(b"")
        self.buf.clear()
        return out


@dataclass
class ArchiveFile:
    """One file prepared for writing."""
    path: str
    file_id: int
    meta: dict
    chunks: list
    parity: list = field(default_factory=list)
    contents: list = field(default_factory=list)    # names inside a one-file archive

    @classmethod
    def from_path(cls, path, compression="auto", chunk_size=256, name=None):
        """name is the '/'-separated path to restore; a folder becomes an empty entry."""
        folder = os.path.isdir(path)
        if not folder and os.path.getsize(path) > MAX_FILE:
            raise ValueError(f"{path}: larger than {MAX_FILE // 2**20} MB")
        raw = b""
        if not folder:
            with open(path, "rb") as f:
                raw = f.read()
        return cls._build(path, raw, compression, chunk_size, name or os.path.basename(path),
                          os.path.getmtime(path), {"d": 1} if folder else {})

    @classmethod
    def solid(cls, sources, compression="auto", chunk_size=256):
        """All of collect()'s [(path, name)] as one file, compressed as a single stream.

        Layout: length of the list (4 bytes), JSON [[name, size or -1 for a folder, mtime]],
        then the contents of the files in that order.
        """
        listing, data, total = [], [], 0
        for path, name in sources:
            size, body = -1, b""
            if not os.path.isdir(path):
                total += os.path.getsize(path)
                if total > MAX_FILE:
                    break
                with open(path, "rb") as f:
                    body = f.read()
                size = len(body)
            listing.append([name, size, int(os.path.getmtime(path))])
            data.append(body)
        head = json.dumps(listing, separators=(",", ":")).encode()
        raw = b"".join([len(head).to_bytes(4, "big"), head, *data])
        if total > MAX_FILE or len(raw) > MAX_FILE:
            raise ValueError(f"One archive can hold {MAX_FILE // 2**20} MB at most")
        roots = ", ".join(dict.fromkeys(name.split("/")[0] for _, name in sources))
        if len(roots) > 60:
            roots = roots[:57] + "..."
        count = sum(size >= 0 for _, size, _ in listing)
        made = cls._build("", raw, compression, chunk_size, f"{roots} [{count} files].tapearc",
                          max(m for *_, m in listing), {"a": 1})
        made.contents = [name + ("/" if size < 0 else "") for name, size, _ in listing]
        return made

    @classmethod
    def _build(cls, path, raw, compression, chunk_size, name, mtime, extra):
        method, packed = compress(raw, compression)
        chunks = [packed[i:i + chunk_size] for i in range(0, len(packed), chunk_size)]
        if len(chunks) > MAX_CHUNKS:
            raise ValueError("Too many chunks, use a larger chunk size")
        meta = {"n": name, "s": len(raw), "m": int(mtime), "h": hashlib.sha256(raw).hexdigest(),
                "c": method, "z": len(packed), "k": chunk_size, "v": VERSION, **extra}
        return cls(path, _file_id(meta), meta, chunks)

    def resized(self, chunk_size):
        """The same file cut into chunks of another size, without parity. None: too many."""
        packed = b"".join(self.chunks)
        chunks = [packed[i:i + chunk_size] for i in range(0, len(packed), chunk_size)]
        if len(chunks) > MAX_CHUNKS:
            return None
        meta = {k: v for k, v in self.meta.items() if k not in ("g", "p")}
        meta["k"] = chunk_size
        return ArchiveFile(self.path, _file_id(meta), meta, chunks, contents=self.contents)

    def meta_packet(self):
        return build_packet(T_META, self.file_id, 0, len(self.chunks),
                            json.dumps(self.meta, separators=(",", ":")).encode())

    def protect(self, groups, m, dry=False):
        """Add m parity chunks per group. dry: blanks of the right size, to measure with."""
        self.meta.update(g=groups, p=m)
        self.parity = [bytes(len(self.chunks[0]))] * (groups * m) if dry \
            else fec.encode(self.chunks, groups, m)
        seed = f"{self.meta['h']}|{self.meta['n']}|{self.meta['c']}|{self.meta['k']}|{groups}|{m}"
        self.file_id = int.from_bytes(hashlib.sha256(seed.encode()).digest()[:4], "big")

    def parity_packet(self, i):
        return build_packet(T_PARITY, self.file_id, i, len(self.chunks), self.parity[i])

    def data_packet(self, i):
        return build_packet(T_DATA, self.file_id, i, len(self.chunks), self.chunks[i])

    def chunk(self, ptype, i):
        return (self.chunks if ptype == T_DATA else self.parity)[i]

    def piece_packet(self, ptype, i, offset, size):
        data = self.chunk(ptype, i)
        return build_packet(T_PIECE, self.file_id, i, len(self.chunks),
                            PIECE.pack(ptype, offset, len(data)) + data[offset:offset + size])


def _file_id(meta):
    seed = f"{meta['h']}|{meta['n']}|{meta['c']}|{meta['k']}|{int('d' in meta)}".encode()
    return int.from_bytes(hashlib.sha256(seed).digest()[:4], "big")


def list_packets(files):
    """The contents of a whole archive set, written at the start and end of every recording.

    Rows: [number, file id, name, size, data chunks, parity chunks, is folder], and
    [number, name] for each name inside a one-file archive. Every packet is compressed on
    its own, so whichever packets survive can be used.
    """
    rows = []
    for i, f in enumerate(files):
        rows.append([i, f.file_id, f.meta["n"], f.meta["s"], len(f.chunks), len(f.parity),
                     int(bool(f.meta.get("d")))])
        rows += [[i, name] for name in f.contents]
    groups, size = [[]], 0
    for row in rows:
        length = len(json.dumps(row, separators=(",", ":")))
        if groups[-1] and size + length > LIST_BLOCK:
            groups.append([])
            size = 0
        groups[-1].append(row)
        size += length
    if len(groups) > MAX_CHUNKS:
        raise ValueError("Too many files for one contents list")
    if files and "set" in files[0].meta:        # the same job number as in the file headers
        key = int(files[0].meta["set"][0], 16)
    else:
        key = int.from_bytes(hashlib.sha256(" ".join(str(f.file_id) for f in files).encode())
                             .digest()[:4], "big")
    return [build_packet(T_LIST, key, i, len(groups), zlib.compress(
        json.dumps([len(files), group], separators=(",", ":")).encode(), 9))
        for i, group in enumerate(groups)]


def read_list(payload):
    """(number of files, file rows, content rows) of one packet; damaged rows are dropped."""
    try:
        count, rows = json.loads(zlib.decompressobj().decompress(payload, 1 << 17))
        files, inside = [], []
        for row in rows:
            if len(row) == 7 and isinstance(row[2], str) \
                    and all(type(row[i]) is int and row[i] >= 0 for i in (0, 1, 3, 4, 5, 6)) \
                    and row[4] <= MAX_CHUNKS:
                files.append(row)
            elif len(row) == 2 and type(row[0]) is int and isinstance(row[1], str):
                inside.append(row)
        return int(count), files, inside
    except (ValueError, TypeError, zlib.error, RecursionError):
        return 0, [], []


@dataclass
class Incoming:
    file_id: int
    total: int
    meta: dict = None
    chunks: dict = field(default_factory=dict)
    bad: set = field(default_factory=set)
    parity: dict = field(default_factory=dict)
    parity_bad: set = field(default_factory=set)
    recovered: set = field(default_factory=set)
    saved_to: str = None
    error: str = None
    pieces: dict = field(default_factory=dict)      # (type, index) -> [buffer, [[from, to]]]


def collect(paths):
    """Expand files and folders into [(source, archive name)] and count skipped links."""
    found, roots, skipped = [], set(), 0
    for path in paths:
        path = os.path.abspath(path)
        base = os.path.basename(path) or "root"
        stem, ext = (base, "") if os.path.isdir(path) else os.path.splitext(base)
        root, n = base, 1
        while root.lower() in roots:        # same name picked from two places
            root, n = f"{stem}_{n}{ext}", n + 1
        roots.add(root.lower())
        if not os.path.isdir(path):
            found.append((path, root))
            continue

        def fail(error):
            raise error                     # never leave a folder out silently

        for folder, dirs, files in os.walk(path, onerror=fail):
            rel = os.path.relpath(folder, path)
            prefix = root if rel == "." else f"{root}/{rel.replace(os.sep, '/')}"
            skipped += sum(os.path.islink(os.path.join(folder, x)) for x in dirs + files)
            dirs[:] = sorted(d for d in dirs if not os.path.islink(os.path.join(folder, d)))
            keep = sorted(x for x in files if os.path.isfile(os.path.join(folder, x))
                          and not os.path.islink(os.path.join(folder, x)))
            found += [(os.path.join(folder, x), f"{prefix}/{x}") for x in keep]
            if not keep and not dirs:
                found.append((folder, prefix))
    return found, skipped


def _clean(part):
    part = "".join(c for c in part if c.isprintable() and c not in '<>:"|?*').strip(" ")
    part = part.rstrip(".")
    stem, ext = os.path.splitext(part)
    if stem.upper() in {"CON", "PRN", "AUX", "NUL"} or (
            len(stem) == 4 and stem.upper()[:3] in {"COM", "LPT"}):
        stem = "_" + stem
    while len((stem + ext).encode()) > 200:
        stem, ext = (stem[:-1], ext) if stem else (stem, ext[:-1])
    return stem + ext


def safe_path(folder, name):
    """Names come from tape, so nothing may lead outside the folder."""
    parts = [_clean(p) for p in name.replace("\\", "/").split("/")]
    path = os.path.join(folder, *([p for p in parts if p] or ["restored.bin"]))
    root = os.path.realpath(folder)
    if os.path.commonpath([root, os.path.realpath(os.path.dirname(path))]) != root:
        raise ValueError(f"Unsafe path on tape: {name}")
    return path


def safe_target(folder, name, sha=None):
    """A free file name, or an existing file that already has the same content."""
    path = safe_path(folder, name)
    base, ext = os.path.splitext(path)
    n = 1
    while os.path.exists(path):
        if sha and os.path.isfile(path):
            with open(path, "rb") as f:
                if hashlib.sha256(f.read()).hexdigest() == sha:
                    break
        path, n = f"{base}_{n}{ext}", n + 1
    os.makedirs(os.path.dirname(path), exist_ok=True)
    return path


def unpack_solid(raw, out_dir):
    """Restore the files of a one-file archive (see ArchiveFile.solid)."""
    at = 4 + int.from_bytes(raw[:4], "big")
    entries = []
    for name, size, mtime in json.loads(raw[4:at]):     # check all before writing any
        body = None
        if size >= 0:
            body, at = raw[at:at + size], at + size
        elif size != -1:
            raise ValueError("damaged archive list")
        safe_path(out_dir, name)
        entries.append((name, body, mtime))
    if at != len(raw):
        raise ValueError("archive size mismatch")
    for name, body, mtime in entries:
        if body is None:
            path = safe_path(out_dir, name)
            os.makedirs(path, exist_ok=True)
        else:
            path = safe_target(out_dir, name, hashlib.sha256(body).hexdigest())
            with open(path, "wb") as out:
                out.write(body)
        os.utime(path, (mtime, mtime))


class Assembler:
    """Collects packets, possibly over several takes, and restores verified files."""

    def __init__(self, out_dir):
        self.out_dir = out_dir
        self.files = {}
        self.listed = {}        # file id -> (set, row of the contents list)
        self.lock = threading.RLock()   # held while a packet goes in
        self.changes = 0                # packets taken in: is there something new to save?

    def add(self, p):
        """The file the packet belongs to; None for a piece of the contents list."""
        with self.lock:
            self.changes += 1
            return self._add(p)

    def _add(self, p):
        if p.ptype == T_LIST:
            if p.ok:
                for row in read_list(p.payload)[1]:
                    self.listed[row[1]] = p.file_id, row
            return None
        f = self.files.setdefault(p.file_id, Incoming(p.file_id, p.total))
        if not p.ok:
            if p.ptype == T_DATA and p.index not in f.chunks:
                f.bad.add(p.index)
            elif p.ptype == T_PARITY and p.index not in f.parity:
                f.parity_bad.add(p.index)
            return f
        if p.offset is not None:
            p = self._join(f, p)
            if p is None:           # the rest of the chunk has not been heard yet
                return f
        if p.ptype == T_META:
            try:
                f.meta, f.total = json.loads(p.payload), p.total
            except ValueError:
                return f
        elif p.ptype == T_DATA:
            f.chunks[p.index] = p.payload
            f.bad.discard(p.index)
            f.recovered.discard(p.index)
        elif p.ptype == T_PARITY:
            f.parity[p.index] = p.payload
            f.parity_bad.discard(p.index)
        if f.meta and not f.saved_to and not f.error:
            self._repair(f)
            if all(i in f.chunks for i in range(f.total)):
                self._restore(f)
        return f

    def _join(self, f, p):
        """The whole chunk as a packet once all its bytes are in, else None.

        Pieces may come from different passes, takes or recordings, cut in different places.
        """
        end = p.offset + len(p.payload)
        if end > p.length:
            return None
        key = p.ptype, p.index
        buf, have = f.pieces.get(key, (None, []))
        if buf is None or len(buf) != p.length:
            buf, have = bytearray(p.length), []
        buf[p.offset:end] = p.payload
        merged = []
        for a, b in sorted(have + [[p.offset, end]]):
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        if merged != [[0, p.length]]:
            f.pieces[key] = buf, merged
            return None
        f.pieces.pop(key, None)
        return Packet(True, p.ptype, p.file_id, p.index, p.total, bytes(buf))

    def missing_entries(self):
        """Entries announced by a contents list or headers but not heard at all."""
        if self.listed:
            return len(set(self.listed) - set(self.files))
        sets = {}
        for f in self.files.values():
            if f.meta and "set" in f.meta:
                key, i, count = f.meta["set"]
                sets.setdefault((key, count), set()).add(i)
        return sum(count - len(seen) for (_, count), seen in sets.items())

    def _repair(self, f):
        if not f.parity or len(f.chunks) >= f.total:
            return
        try:
            rebuilt = fec.recover(f.chunks, f.parity, f.total, f.meta["g"], f.meta["p"],
                                  f.meta["z"])
        except (KeyError, ValueError, IndexError, TypeError, StopIteration):
            return
        f.recovered.update(rebuilt)
        f.bad.difference_update(rebuilt)

    def _restore(self, f):
        try:
            m = f.meta
            packed = b"".join(f.chunks[i] for i in range(f.total))
            if len(packed) != m["z"] or not 0 <= m["s"] <= MAX_FILE:
                raise ValueError("size mismatch")
            raw = decompress(m["c"], packed, m["s"])
            if hashlib.sha256(raw).hexdigest() != m["h"]:
                raise ValueError("SHA-256 mismatch")
            os.makedirs(self.out_dir, exist_ok=True)
            if m.get("a"):
                unpack_solid(raw, self.out_dir)
                f.saved_to = self.out_dir
                return
            if m.get("d"):
                path = safe_path(self.out_dir, m["n"])
                os.makedirs(path, exist_ok=True)
            else:
                path = safe_target(self.out_dir, m["n"], m["h"])
                with open(path, "wb") as out:
                    out.write(raw)
            os.utime(path, (m["m"], m["m"]))
            f.saved_to = path
        except Exception as e:      # damaged or hostile metadata must not stop decoding
            f.error = f"Restore failed: {e}"


def extract_legacy(raw, out_dir):
    """Restore a recording made with the old kcs_enco_deco.py (no checksums)."""
    start = raw.find(b"###TIMESTAMP:")
    end = raw.find(b"###\n", raw.find(b"###ORIGINAL_FILE:", start) + 17)
    if start < 0 or end < 0:
        return None
    try:
        stamp, name = bytes(raw[start + 13:end]).decode().split("###ORIGINAL_FILE:")
        when = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        return None
    body = bytes(raw[end + 4:]).replace(b"\r" + b"\0" * 10, b"\r")
    os.makedirs(out_dir, exist_ok=True)
    path = safe_target(out_dir, name)
    with open(path, "wb") as f:
        f.write(body)
    os.utime(path, (when, when))
    return path
