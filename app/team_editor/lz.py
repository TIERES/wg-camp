"""Compressão das imagens do jogo (codec próprio, escrito a partir do formato).

Bits de controle do menos para o mais significativo: 0 = byte literal; 1 = cópia
curta, cópia longa, sequência literal ou fim (0xFF).
"""


def decode(data, pos=0):
    """Devolve (bytes, posição logo depois do fim)."""
    out = bytearray()
    control = left = 0
    while True:
        if not left:
            control, pos, left = data[pos], pos + 1, 8
        flag, control, left = control & 1, control >> 1, left - 1
        code, pos = data[pos], pos + 1
        if not flag:
            out.append(code)
            continue
        if code < 0x80:
            distance, pos = ((code & 3) << 8) | data[pos], pos + 1
            length = (code >> 2) + 3
        elif code < 0xC0:
            distance, length = (code & 15) + 1, ((code >> 4) & 3) + 2
        elif code == 0xFF:
            return bytes(out), pos
        else:
            length = code - 0xB8
            out += data[pos:pos + length]
            pos += length
            continue
        for _ in range(length):
            out.append(out[-distance] if distance and distance <= len(out) else 0)


def _matches(data):
    size, seen, best = len(data), {}, []
    for i in range(size):
        key = data[i:i + 2]
        long, short = (0, 0), (0, 0)
        for j in reversed(seen.get(key, ())):
            distance = i - j
            if distance > 1023:
                break
            length = 2
            while length < 34 and i + length < size and data[j + length] == data[i + length]:
                length += 1
            if length > long[0]:
                long = (length, distance)
            if distance <= 16 and length > short[0]:
                short = (length, distance)
            if length == 34:
                break
        best.append((long, short))
        bucket = seen.setdefault(key, [])
        bucket.append(i)
        if len(bucket) > 192:
            del bucket[:96]
    return best


def encode(data):
    data = bytes(data)
    size, matches = len(data), _matches(data)
    cost, choice = [0] * (size + 1), [None] * size
    for i in range(size - 1, -1, -1):
        best, pick = 9 + cost[i + 1], ("L", 1, 0)
        (long, far), (short, near) = matches[i]
        for length in range(3, long + 1):
            value = 17 + cost[i + length]
            if value < best:
                best, pick = value, ("F", length, far)
        for length in range(2, min(short, 5) + 1):
            value = 9 + cost[i + length]
            if value < best:
                best, pick = value, ("S", length, near)
        for length in range(8, min(70, size - i) + 1):
            value = 9 + 8 * length + cost[i + length]
            if value < best:
                best, pick = value, ("R", length, 0)
        cost[i], choice[i] = best, pick
    out, group, flags, count = bytearray(), bytearray(), 0, 0

    def put(flag, piece):
        nonlocal group, flags, count
        flags |= flag << count
        count += 1
        group += piece
        if count == 8:
            out.append(flags)
            out.extend(group)
            group, flags, count = bytearray(), 0, 0

    i = 0
    while i < size:
        kind, length, distance = choice[i]
        if kind == "L":
            put(0, data[i:i + 1])
        elif kind == "F":
            put(1, bytes([((length - 3) << 2) | (distance >> 8), distance & 255]))
        elif kind == "S":
            put(1, bytes([0x80 | ((length - 2) << 4) | (distance - 1)]))
        else:
            put(1, bytes([0xB8 + length]) + data[i:i + length])
        i += length
    put(1, b"\xff")
    if count:
        out.append(flags)
        out.extend(group)
    return bytes(out)
