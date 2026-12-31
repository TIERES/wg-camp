"""Bandeiras: três desenhos por time (menu, placar e entrada em campo) espalhados
por vários arquivos do jogo, comprimidos em blocos de 128 x 128 pontos."""
import struct

from . import lz
from .pixels import quantize, read_png, to15, write_png

MAX_TEAMS = 44
# Folha que o navegador envia: os três tamanhos, já reduzidos por ele.
SHEET = (64, 44)
BIG, MENU, SMALL = (0, 0, 64, 28), (0, 28, 20, 16), (20, 28, 22, 8)
SHAPE_TABLES = (1929004, 2005412, 2328060, 4904664, 5711640)   # as 5 cópias da tabela time -> desenho
BASE, STADIUM_BASE = 0x800F0000, 0x800C8000
PAGE_SMALL = ((768, 256), (800, 256))
PAGE_MENU = ((768, 384), (800, 384))
PAGE_BIG = ((832, 256), (864, 256), (832, 384), (864, 384))
PAGE_BOARD = ((608, 0), (608, 128))
STADIUM_BROKEN = "BIN/GDC_BN.BIN"     # veio estragado na ISO base; vai o da ISO "Europa"


class FlagSpace(ValueError):
    """As bandeiras comprimidas não couberam no lugar das originais."""


def picture(data):
    """O desenho maior da folha (PNG) como uma imagem comum, 128 x 84: na folha os pontos são mais altos que
    largos, e aqui a bandeira fica na proporção dela (3 x 2)."""
    x0, y0, w, h = BIG
    sheet = read_png(data, SHEET)[2]
    rows = [[p for p in sheet[y * SHEET[0] + x0:y * SHEET[0] + x0 + w] for _ in range(2)] for y in range(y0, y0 + h)]
    return write_png(w * 2, h * 3, [p for row in rows for _ in range(3) for p in row])


def split(sheet, limit=15):
    """Folha (r, g, b, a) -> (paleta de 16 cores, {tamanho: índices})."""
    values = [to15(p) for p in sheet]

    def cut(box):
        x0, y0, w, h = box
        return [values[y * SHEET[0] + x] for y in range(y0, y0 + h) for x in range(x0, x0 + w)]
    pieces = {box: cut(box) for box in (BIG, MENU, SMALL)}
    palette, index_of = quantize([v for box in pieces.values() for v in box], limit)
    colors = struct.pack("<16H", 0, *[0x8000 | v for v in palette], *[0] * (15 - len(palette)))
    return colors, {box: [index_of[v] + 1 for v in piece] for box, piece in pieces.items()}


def _paint(block, origin, box, at, pixels):
    """Desenha (ou limpa, com pixels=None) no bloco de 4 bits por ponto."""
    _x, _y, w, h = box
    for y in range(h):
        v = at[1] + y - origin[1]
        if not 0 <= v < 128:
            continue
        for x in range(w):
            u = at[0] + x - origin[0]
            if 0 <= u < 128:
                k, value = v * 64 + u // 2, pixels[y * w + x] if pixels else 0
                block[k] = (block[k] & 0x0F | value << 4) if u & 1 else (block[k] & 0xF0 | value)


def _draw(block, place, flags):
    x, y = place
    count = len(flags)

    def one(box, shape, at, origin):
        team = shape if shape < 44 else shape - 8
        _paint(block, origin, box, at, flags[team][box] if team < count else None)
    if place in PAGE_BOARD or place in PAGE_SMALL:
        board = place in PAGE_BOARD
        columns, origin = (5, (0, y)) if board else (10, ((x - 768) * 4, 0))
        for s in (*range(44), *range(52, 58)):     # entre 44 e 51 ficam os números
            one(SMALL, s, (s % columns * 24 + 1, 56 + s // columns * 8), origin)
        if not board:
            for s in range(36, 44):
                one(BIG, s, ((s - 36) % 4 * 64, (s - 36) // 4 * 28), origin)
    elif place in PAGE_MENU:
        block[48 * 64:] = bytes(80 * 64)
        for s in range(min(count, 44)):
            one(MENU, s, (s % 10 * 24, 176 + s // 10 * 16), ((x - 768) * 4, 128))
    else:
        for s in range(36):
            one(BIG, s, (s % 4 * 64, s // 4 * 28), ((x - 832) * 4, y - 256))


def _records(data, base):
    """(posição do registro, lugar na tela, início dos dados) de cada bloco de 4 bits."""
    for a in range(0, len(data) - 16, 2):
        if data[a] != 10 or data[a + 6] != 32 or data[a + 8] != 128:
            continue
        kind, x, y, w, h, flag, pointer = struct.unpack_from("<6HI", data, a)
        if (kind, w, h, flag) == (10, 32, 128, 0) and 0 <= pointer - base < len(data):
            yield a, (x, y), pointer - base


def _repack(patch, lba, pending):
    """Blocos vizinhos dividem o espaço: grava um atrás do outro e corrige os endereços."""
    groups = []
    for item in sorted(pending, key=lambda i: i[2]):
        if groups and 0 <= item[2] - groups[-1][-1][3] < 4:
            groups[-1].append(item)
        else:
            groups.append([item])
    for group in groups:
        position = group[0][2]
        if sum(len(i[4]) + -len(i[4]) % 4 for i in group) - 3 > group[-1][3] - position:
            raise FlagSpace(lba)
        for record, base, _start, _end, blob in group:
            patch.file(lba, position, blob)
            patch.file(lba, record + 12, struct.pack("<I", base + position))
            position += len(blob) + -len(blob) % 4


def write(patch, sheets, cluts, stadium=None):
    """Grava as bandeiras; se não couberem, repete com menos cores."""
    disc = patch.disc
    names = {n[:-2] for n in disc.files}
    jobs = [("BIN/DATSEL.BIN", PAGE_SMALL + PAGE_MENU + PAGE_BIG), ("BIN/DATSEL3.BIN", PAGE_SMALL + PAGE_MENU + PAGE_BIG),
            ("BIN/EDTR_2D.BIN", PAGE_MENU), ("BIN/EDT_2D.BIN", PAGE_SMALL), ("BIN/DAT2D.BIN", PAGE_BOARD)]
    # Lê e descomprime uma vez só; as tentativas com menos cores repetem o desenho.
    found = []
    originals = {}
    for name, places in jobs:
        data, seen = disc.file(name), set()
        for record, place, start in _records(data, BASE):
            if place not in places:
                continue
            block, end = lz.decode(data, start)
            if len(block) != 8192:
                continue
            seen.add(place)
            found.append((disc.lba(name), record, BASE, start, end, place, block))
            if name == "BIN/DATSEL.BIN":
                originals[place] = block
        if seen != set(places):
            raise ValueError(f"A ISO base não tem as bandeiras esperadas em {name}.")
    for name in sorted(n for n in names if n.startswith("BIN/GDC")):
        data = disc.file(name)
        if name == STADIUM_BROKEN and stadium:
            if len(stadium) != len(data):
                raise ValueError("Arquivo de estádio com tamanho errado.")
            data = stadium
            patch.file(disc.lba(name), 0, data)
        for record, place, start in _records(data, STADIUM_BASE):
            if place not in PAGE_SMALL + PAGE_BIG:
                continue
            try:
                block, end = lz.decode(data, start)
            except IndexError:
                continue
            if len(block) == 8192 and sum(a != b for a, b in zip(block, originals[place])) <= 4000:
                found.append((disc.lba(name), record, STADIUM_BASE, start, end, place, originals[place]))
    cache = {}
    for limit in (15, 12, 10, 8, 6, 4, 3):
        drawn = [split(sheet, limit) for sheet in sheets]
        ready = {}
        for lba, record, base, start, end, place, block in found:
            key = limit, place, block
            if key not in cache:
                fresh = bytearray(block)
                _draw(fresh, place, [d[1] for d in drawn])
                cache[key] = lz.encode(fresh)
            ready.setdefault(lba, []).append((record, base, start, end, cache[key]))
        try:
            for lba, pending in ready.items():
                _repack(patch, lba, pending)
        except FlagSpace:
            continue
        for team, (colors, _d) in enumerate(drawn):
            patch.file(disc.lba("BIN/DAT2D.BIN"), 0x10C24 + cluts[team] * 32, colors)
            for table in SHAPE_TABLES:
                patch.raw(table + team, bytes([team]))
        return limit
    raise FlagSpace("As bandeiras têm detalhe demais para caber no jogo.")
