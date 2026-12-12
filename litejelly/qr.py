"""Pure-Python QR Code SVG generator (ISO/IEC 18004 Byte mode, EC Level L).

Used for TV Quick-Connect pairing URLs without adding external dependencies.
Supports Versions 1 through 4 (single Reed-Solomon block, up to 78 UTF-8 bytes).
"""

from __future__ import annotations

# (version, size, total_codewords, data_codewords, ec_codewords, align_centers)
_VERSIONS = (
    (1, 21, 26, 19, 7, ()),
    (2, 25, 44, 34, 10, (6, 18)),
    (3, 29, 70, 55, 15, (6, 22)),
    (4, 33, 100, 80, 20, (6, 26)),
)

# Precomputed GF(256) tables with primitive polynomial 0x11D.
_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def _rs_generator(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        root = _EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, root)
        poly = nxt
    return poly


def _rs_remainder(data: list[int], ec_count: int) -> list[int]:
    gen = _rs_generator(ec_count)
    res = list(data) + [0] * ec_count
    for i in range(len(data)):
        factor = res[i]
        if factor != 0:
            for j, coef in enumerate(gen):
                res[i + j] ^= _gf_mul(coef, factor)
    return res[len(data):]


def _encode_bytes(payload: bytes) -> tuple[int, int, tuple[int, ...], list[int]]:
    length = len(payload)
    for ver, size, _tot, data_cw, ec_cw, aligns in _VERSIONS:
        # 4-bit mode (0100) + 8-bit count + payload + 4-bit terminator fits inside data_cw*8 bits.
        if length + 2 <= data_cw:
            bits: list[int] = []

            def push(val: int, width: int) -> None:
                for shift in range(width - 1, -1, -1):
                    bits.append((val >> shift) & 1)

            push(0b0100, 4)
            push(length, 8)
            for byte in payload:
                push(byte, 8)
            rem = data_cw * 8 - len(bits)
            if rem > 0:
                push(0, min(4, rem))
            while len(bits) % 8:
                bits.append(0)
            codewords = [
                sum(bits[i + b] << (7 - b) for b in range(8))
                for i in range(0, len(bits), 8)
            ]
            pad_bytes = (0xEC, 0x11)
            idx = 0
            while len(codewords) < data_cw:
                codewords.append(pad_bytes[idx & 1])
                idx += 1
            ec = _rs_remainder(codewords, ec_cw)
            return ver, size, aligns, codewords + ec
    raise ValueError("Payload too long for QR Version 1-4")


def _build_matrix(size: int, aligns: tuple[int, ...]) -> tuple[list[list[int]], list[list[bool]]]:
    grid = [[0] * size for _ in range(size)]
    func = [[False] * size for _ in range(size)]

    def set_fn(r: int, c: int, val: int) -> None:
        if 0 <= r < size and 0 <= c < size:
            grid[r][c] = val
            func[r][c] = True

    def place_finder(r0: int, c0: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                if dr in (-1, 7) or dc in (-1, 7):
                    set_fn(r, c, 0)
                elif dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4):
                    set_fn(r, c, 1)
                else:
                    set_fn(r, c, 0)

    place_finder(0, 0)
    place_finder(0, size - 7)
    place_finder(size - 7, 0)

    # Alignment patterns
    for r_c in aligns:
        for c_c in aligns:
            if func[r_c][c_c]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    val = 1 if (abs(dr) == 2 or abs(dc) == 2 or (dr == 0 and dc == 0)) else 0
                    set_fn(r_c + dr, c_c + dc, val)

    # Timing patterns & dark module
    for i in range(8, size - 8):
        val = 1 if i % 2 == 0 else 0
        if not func[6][i]:
            set_fn(6, i, val)
        if not func[i][6]:
            set_fn(i, 6, val)
    set_fn(size - 8, 8, 1)

    # Reserve format info strips
    for i in range(9):
        if i != 6:
            func[8][i] = True
            func[i][8] = True
    for i in range(8):
        func[8][size - 1 - i] = True
        if i < 7:
            func[size - 1 - i][8] = True

    return grid, func


def _place_data(grid: list[list[int]], func: list[list[bool]], codewords: list[int]) -> None:
    size = len(grid)
    bits: list[int] = []
    for cw in codewords:
        for shift in range(7, -1, -1):
            bits.append((cw >> shift) & 1)
    bit_idx = 0
    up = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if up else range(size)
        for row in rows:
            for dc in (0, -1):
                c = col + dc
                if not func[row][c]:
                    grid[row][c] = bits[bit_idx] if bit_idx < len(bits) else 0
                    bit_idx += 1
        up = not up
        col -= 2


def _format_bits(mask_id: int) -> int:
    # EC level L = 0b01
    data = (0b01 << 3) | mask_id
    rem = data << 10
    for shift in range(4, -1, -1):
        if rem & (1 << (shift + 10)):
            rem ^= 0x537 << shift
    return ((data << 10) | rem) ^ 0x5412


def _apply_format(grid: list[list[int]], mask_id: int) -> None:
    size = len(grid)
    fmt = _format_bits(mask_id)
    for i in range(6):
        bit = (fmt >> i) & 1
        grid[8][size - 1 - i] = bit
        grid[i][8] = bit
    grid[8][size - 7] = (fmt >> 6) & 1
    grid[8][size - 8] = (fmt >> 7) & 1
    grid[7][8] = (fmt >> 7) & 1
    grid[8][8] = (fmt >> 8) & 1
    grid[8][7] = (fmt >> 9) & 1
    for i in range(9, 15):
        bit = (fmt >> i) & 1
        grid[8][14 - i] = bit
        grid[size - 15 + i][8] = bit


def _mask_fn(mask_id: int):
    return (
        lambda r, c: (r + c) % 2 == 0,
        lambda r, c: r % 2 == 0,
        lambda r, c: c % 3 == 0,
        lambda r, c: (r + c) % 3 == 0,
        lambda r, c: (r // 2 + c // 3) % 2 == 0,
        lambda r, c: ((r * c) % 2) + ((r * c) % 3) == 0,
        lambda r, c: (((r * c) % 2) + ((r * c) % 3)) % 2 == 0,
        lambda r, c: (((r + c) % 2) + ((r * c) % 3)) % 2 == 0,
    )[mask_id]


def _penalty(grid: list[list[int]]) -> int:
    size = len(grid)
    score = 0
    for line_is_row in (True, False):
        for i in range(size):
            run = 1
            prev = grid[i][0] if line_is_row else grid[0][i]
            for j in range(1, size):
                val = grid[i][j] if line_is_row else grid[j][i]
                if val == prev:
                    run += 1
                else:
                    if run >= 5:
                        score += run - 2
                    run = 1
                    prev = val
            if run >= 5:
                score += run - 2
    for r in range(size - 1):
        for c in range(size - 1):
            v = grid[r][c]
            if v == grid[r][c + 1] == grid[r + 1][c] == grid[r + 1][c + 1]:
                score += 3
    return score


def encode_matrix(text: str) -> list[list[int]]:
    """Return a square 0/1 module matrix for ``text``."""
    _ver, size, aligns, codewords = _encode_bytes(text.encode("utf-8"))
    base_grid, func = _build_matrix(size, aligns)
    _place_data(base_grid, func, codewords)

    best_grid = None
    best_score = None
    for mask_id in range(8):
        fn = _mask_fn(mask_id)
        candidate = [
            [
                base_grid[r][c] ^ (1 if (not func[r][c] and fn(r, c)) else 0)
                for c in range(size)
            ]
            for r in range(size)
        ]
        _apply_format(candidate, mask_id)
        score = _penalty(candidate)
        if best_score is None or score < best_score:
            best_score = score
            best_grid = candidate
    return best_grid  # type: ignore[return-value]


def qr_svg(text: str, *, quiet: int = 2) -> str:
    """Render ``text`` as a crisp inline SVG with dark modules on a white card."""
    matrix = encode_matrix(text)
    size = len(matrix)
    total = size + quiet * 2
    paths: list[str] = []
    for r, row in enumerate(matrix):
        for c, val in enumerate(row):
            if val:
                paths.append(f"M{c + quiet},{r + quiet}h1v1h-1z")
    d = "".join(paths)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'shape-rendering="crispEdges" role="img" aria-label="QR code">'
        f'<rect width="{total}" height="{total}" fill="#ffffff"/>'
        f'<path d="{d}" fill="#07090e"/>'
        f"</svg>"
    )
