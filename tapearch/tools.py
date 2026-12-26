"""Image <-> binary, QR code and Polish diacritics tools (from the original scripts)."""
import os
import re

SEPARATOR = b"\x00\xFF\x00\xFF"
IMAGE_MODES = ["MONO2", "MONO4", "MONO8", "RGB4", "RGB8"]
_BITS = {"MONO2": (1, 2), "MONO4": (1, 4), "RGB4": (3, 4)}     # channels, bits
POLISH = "ąćęłńóśźżĄĆĘŁŃÓŚŹŻ"


def _pack(values, bits):
    per = 8 // bits
    values = values + [0] * (-len(values) % per)
    return bytes(sum(v << (8 - bits * (j + 1)) for j, v in enumerate(values[i:i + per]))
                 for i in range(0, len(values), per))


def encode_image(path, mode):
    from PIL import Image
    img = Image.open(path).convert("RGB")
    w, h = img.size
    px = list(img.getdata())
    out = bytearray(w.to_bytes(4, "big") + h.to_bytes(4, "big") + mode.encode() + SEPARATOR)
    for y in range(h):
        row = px[y * w:(y + 1) * w]
        if mode == "RGB8":
            out += bytes(c for p in row for c in p)
        elif mode == "MONO8":
            gray = [round(sum(p) / 3) for p in row]
            start = 0
            for x in range(1, w + 1):
                if x == w or gray[x] != gray[start]:
                    out += bytes([gray[start]]) + (x - start).to_bytes(4, "big")
                    start = x
        else:
            chans, bits = _BITS[mode]
            top = (1 << bits) - 1
            vals = ([c * top // 255 for p in row for c in p] if chans == 3
                    else [round(sum(p) / 3) * top // 255 for p in row])
            out += _pack(vals, bits)
        out += b"\n"
    target = f"{os.path.splitext(path)[0]}_encoded_{mode}.bin"
    with open(target, "wb") as f:
        f.write(out)
    return target


def decode_image(path, fmt="png"):
    """Rows are read by length, so pixel bytes equal to newline are harmless."""
    from PIL import Image
    with open(path, "rb") as f:
        data = f.read()
    w, h = int.from_bytes(data[:4], "big"), int.from_bytes(data[4:8], "big")
    sep = data.index(SEPARATOR, 8)
    mode, pos = data[8:sep].decode(), sep + len(SEPARATOR)
    if mode not in IMAGE_MODES or not 0 < w * h <= 40_000_000:
        raise ValueError("Not a supported image file")
    px = []
    for _ in range(h):
        if mode == "MONO8":
            row = []
            while len(row) < w:
                if pos + 5 > len(data):
                    raise ValueError("Truncated image data")
                count = int.from_bytes(data[pos + 1:pos + 5], "big")
                if not 0 < count <= w - len(row):
                    raise ValueError("Damaged image data")
                row += [(data[pos],) * 3] * count
                pos += 5
        else:
            chans, bits = _BITS.get(mode, (3, 8))
            size = (w * chans * bits + 7) // 8
            raw = data[pos:pos + size]
            if len(raw) < size:
                raise ValueError("Truncated image data")
            pos += size
            top = (1 << bits) - 1
            v = [((b >> s) & top) * 255 // top for b in raw
                 for s in range(8 - bits, -1, -bits)][:w * chans]
            row = [(x,) * 3 for x in v] if chans == 1 else list(zip(v[0::3], v[1::3], v[2::3]))
        px += row
        pos += 1        # row newline
    img = Image.new("RGB", (w, h))
    img.putdata(px)
    target = f"{os.path.splitext(path)[0]}_decoded.{fmt}"
    img.save(target)
    return target


def make_qr(data, path):
    import qrcode
    qrcode.make(data, error_correction=qrcode.constants.ERROR_CORRECT_L).save(path)


def polish_to_ascii(text):
    """Escape Polish letters as '\\uXXXX' so they can be restored later."""
    return "".join(f"'\\u{ord(c):04x}'" if c in POLISH else c for c in text)


def polish_restore(text):
    def back(m):
        c = chr(int(m.group(1), 16))
        return c if c in POLISH else m.group(0)
    return re.sub(r"'\\u([0-9A-Fa-f]{4})'", back, text)
