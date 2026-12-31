"""PNG e cores em Python puro (a produção não tem Pillow).

O navegador já manda as imagens no tamanho do jogo; aqui só se abre o PNG e se
reduz a quantidade de cores.
"""
import struct
import zlib


class PngError(ValueError):
    pass


def read_png(data, size=None):
    """(largura, altura, [(r, g, b, a), ...]); PNG de 8 bits, sem entrelaçamento.
    size: o tamanho exigido, conferido antes de descompactar."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise PngError("Envie um arquivo PNG.")
    pos, body, palette, alpha, header = 8, bytearray(), b"", b"", None
    while pos + 8 <= len(data):
        length, kind = struct.unpack_from(">I4s", data, pos)
        chunk = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if kind == b"IHDR" and len(chunk) == 13:
            header = struct.unpack(">IIBBBBB", chunk)
        elif kind == b"PLTE":
            palette = chunk
        elif kind == b"tRNS":
            alpha = chunk
        elif kind == b"IDAT":
            body += chunk
        elif kind == b"IEND":
            break
    if not header:
        raise PngError("PNG inválido.")
    width, height, depth, color, _c, _f, interlace = header
    if size and (width, height) != size:
        raise PngError(f"A imagem precisa ter {size[0]} x {size[1]} pontos (veio com {width} x {height}).")
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color)
    if not channels or depth != 8 or interlace or not 0 < width * height <= 1 << 20:
        raise PngError("Salve o PNG em 8 bits por canal, sem entrelaçamento.")
    stride = width * channels
    expected = (stride + 1) * height
    try:
        raw = zlib.decompressobj().decompress(bytes(body), expected)
    except zlib.error as error:
        raise PngError("PNG inválido.") from error
    if len(raw) < expected:
        raise PngError("PNG incompleto.")
    previous, out = bytearray(stride), []
    for y in range(height):
        start = y * (stride + 1)
        mode, line = raw[start], bytearray(raw[start + 1:start + 1 + stride])
        if mode > 4:
            raise PngError("PNG inválido.")
        for i in range(stride) if mode else ():
            left = line[i - channels] if i >= channels else 0
            up = previous[i]
            if mode == 1:
                add = left
            elif mode == 2:
                add = up
            elif mode == 3:
                add = (left + up) >> 1
            else:
                corner = previous[i - channels] if i >= channels else 0
                guess = left + up - corner
                a, b, c = abs(guess - left), abs(guess - up), abs(guess - corner)
                add = left if a <= b and a <= c else up if b <= c else corner
            line[i] = (line[i] + add) & 255
        previous = line
        for x in range(0, stride, channels):
            if color == 6:
                out.append(tuple(line[x:x + 4]))
            elif color == 2:
                out.append((line[x], line[x + 1], line[x + 2], 255))
            elif color == 3:
                i = line[x]
                if i * 3 + 3 > len(palette):
                    raise PngError("PNG inválido.")
                out.append((palette[i * 3], palette[i * 3 + 1], palette[i * 3 + 2], alpha[i] if i < len(alpha) else 255))
            else:
                out.append((line[x],) * 3 + (line[x + 1] if color == 4 else 255,))
    return width, height, out


def write_png(width, height, pixels):
    """PNG RGBA a partir de [(r, g, b, a), ...]."""
    raw = b"".join(b"\0" + bytes(v for p in pixels[y * width:(y + 1) * width] for v in p) for y in range(height))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def to15(color):
    """RGB de 8 bits por canal -> cor do PS1 (5 bits por canal)."""
    return (color[0] >> 3) | (color[1] >> 3) << 5 | (color[2] >> 3) << 10


def from15(value):
    return tuple((v << 3) | (v >> 2) for v in (value & 31, value >> 5 & 31, value >> 10 & 31))


def quantize(values, limit):
    """Reduz uma lista de cores de 15 bits a no máximo `limit` (corte pela mediana).
    Devolve (paleta, {cor: índice})."""
    counts = {}
    for value in values:
        counts[value] = counts.get(value, 0) + 1
    points = [((v & 31, v >> 5 & 31, v >> 10 & 31), n, v) for v, n in counts.items()]
    boxes = [points] if points else []

    def spread(box):
        return max((max(p[0][c] for p in box) - min(p[0][c] for p in box), c) for c in range(3))
    ranked = [(spread(box), box) for box in boxes]
    while len(ranked) < limit:
        index = max(range(len(ranked)), key=lambda i: ranked[i][0][0] * len(ranked[i][1]), default=None)
        if index is None or not ranked[index][0][0]:
            break
        (_size, channel), box = ranked.pop(index)
        box.sort(key=lambda p: p[0][channel])
        half, total, cut = sum(p[1] for p in box) / 2, 0, 1
        for cut, point in enumerate(box[:-1], 1):
            total += point[1]
            if total >= half:
                break
        ranked += [(spread(part), part) for part in (box[:cut], box[cut:])]
    palette, index_of = [], {}
    for number, (_s, box) in enumerate(ranked):
        weight = sum(p[1] for p in box)
        r, g, b = (int(sum(p[0][c] * p[1] for p in box) / weight + .5) for c in range(3))
        palette.append(r | g << 5 | b << 10)
        for point in box:
            index_of[point[2]] = number
    return palette, index_of
