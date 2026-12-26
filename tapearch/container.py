"""Archive format: compression, CRC-protected packets and file reassembly."""
import binascii
import bz2
import hashlib
import json
import lzma
import os
import struct
import zlib
from dataclasses import dataclass, field
from datetime import datetime

from . import fec

MAGIC = b"\xA5\x5A"
HEAD = struct.Struct(">2sBBIHHH")   # magic, version, type, file id, index, total, length
T_META, T_DATA, T_PARITY, T_MAP = 1, 2, 3, 4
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
            out.append(Packet(ok, ptype, fid, index, total, payload if ok else b""))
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
        method, packed = compress(raw, compression)
        chunks = [packed[i:i + chunk_size] for i in range(0, len(packed), chunk_size)]
        if len(chunks) > MAX_CHUNKS:
            raise ValueError("Too many chunks, use a larger chunk size")
        meta = {"n": name or os.path.basename(path), "s": len(raw),
                "m": int(os.path.getmtime(path)), "h": hashlib.sha256(raw).hexdigest(),
                "c": method, "z": len(packed), "k": chunk_size}
        if folder:
            meta["d"] = 1
        seed = f"{meta['h']}|{meta['n']}|{method}|{chunk_size}|{int(folder)}".encode()
        fid = int.from_bytes(hashlib.sha256(seed).digest()[:4], "big")
        return cls(path, fid, meta, chunks)

    def meta_packet(self):
        return build_packet(T_META, self.file_id, 0, len(self.chunks),
                            json.dumps(self.meta, separators=(",", ":")).encode())

    def protect(self, groups, m):
        """Add m parity chunks per group."""
        self.meta.update(g=groups, p=m)
        self.parity = fec.encode(self.chunks, groups, m)
        seed = f"{self.meta['h']}|{self.meta['n']}|{self.meta['c']}|{self.meta['k']}|{groups}|{m}"
        self.file_id = int.from_bytes(hashlib.sha256(seed.encode()).digest()[:4], "big")

    def parity_packet(self, i):
        return build_packet(T_PARITY, self.file_id, i, len(self.chunks), self.parity[i])

    def data_packet(self, i):
        return build_packet(T_DATA, self.file_id, i, len(self.chunks), self.chunks[i])


@dataclass
class Incoming:
    file_id: int
    total: int
    meta: dict = None
    chunks: dict = field(default_factory=dict)
    bad: set = field(default_factory=set)
    parity: dict = field(default_factory=dict)
    recovered: set = field(default_factory=set)
    saved_to: str = None
    error: str = None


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


class Assembler:
    """Collects packets, possibly over several takes, and restores verified files."""

    def __init__(self, out_dir):
        self.out_dir = out_dir
        self.files = {}

    def add(self, p):
        f = self.files.setdefault(p.file_id, Incoming(p.file_id, p.total))
        if not p.ok:
            if p.ptype == T_DATA and p.index not in f.chunks:
                f.bad.add(p.index)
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
        if f.meta and not f.saved_to and not f.error:
            self._repair(f)
            if all(i in f.chunks for i in range(f.total)):
                self._restore(f)
        return f

    def missing_entries(self):
        """Entries announced by a recording's headers but not heard at all."""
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
