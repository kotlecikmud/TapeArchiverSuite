"""Reed-Solomon erasure coding across chunks (Cauchy matrix over GF(256)).

Packet CRCs tell us which chunks are lost, so m parity chunks rebuild any m lost ones.
Chunk i belongs to group i % groups, which spreads a burst over several groups.
"""
import numpy as np

GROUP = 32      # most data chunks in one group

_exp, _log = [1] * 510, [0] * 256
_v = 1
for _i in range(255):
    _exp[_i] = _exp[_i + 255] = _v
    _log[_v] = _i
    _v = (_v << 1) ^ (0x11D if _v & 0x80 else 0)
MUL = np.array([[_exp[_log[a] + _log[b]] if a and b else 0 for b in range(256)]
                for a in range(256)], np.uint8)


def _inv(a):
    return _exp[255 - _log[a]]


def _coef(j, i):
    return _inv((128 + j) ^ i)


def _array(chunk, size):
    return np.frombuffer(chunk.ljust(size, b"\0"), np.uint8)


def encode(chunks, groups, m):
    """Return parity chunks; index j * groups + g is parity j of group g."""
    size = len(chunks[0])
    out = [b""] * (m * groups)
    for g in range(groups):
        data = [_array(c, size) for c in chunks[g::groups]]
        for j in range(m):
            acc = np.zeros(size, np.uint8)
            for i, d in enumerate(data):
                acc ^= MUL[_coef(j, i)][d]
            out[j * groups + g] = acc.tobytes()
    return out


def recover(chunks, parity, total, groups, m, packed_size):
    """Rebuild missing entries of the {index: bytes} dict 'chunks'; return their indices."""
    rebuilt = []
    for g in range(groups):
        members = range(g, total, groups)
        lost = [i for i, index in enumerate(members) if index not in chunks]
        rows = [j for j in range(m) if j * groups + g in parity][:len(lost)]
        if not lost or len(rows) < len(lost):
            continue
        size = len(parity[rows[0] * groups + g])
        rhs = []
        for j in rows:
            acc = _array(parity[j * groups + g], size).copy()
            for i, index in enumerate(members):
                if index in chunks:
                    acc ^= MUL[_coef(j, i)][_array(chunks[index], size)]
            rhs.append(acc)
        mat = [[_coef(j, i) for i in lost] for j in rows]
        for col in range(len(lost)):            # Gauss-Jordan; Cauchy is always invertible
            piv = next(r for r in range(col, len(lost)) if mat[r][col])
            mat[col], mat[piv] = mat[piv], mat[col]
            rhs[col], rhs[piv] = rhs[piv], rhs[col]
            f = _inv(mat[col][col])
            mat[col] = [int(MUL[f, v]) for v in mat[col]]
            rhs[col] = MUL[f][rhs[col]]
            for r in range(len(lost)):
                f = mat[r][col]
                if r != col and f:
                    mat[r] = [v ^ int(MUL[f, w]) for v, w in zip(mat[r], mat[col])]
                    rhs[r] = rhs[r] ^ MUL[f][rhs[col]]
        for i, block in zip(lost, rhs):
            index = members[i]
            length = packed_size - size * (total - 1) if index == total - 1 else size
            chunks[index] = block.tobytes()[:length]
            rebuilt.append(index)
    return rebuilt
