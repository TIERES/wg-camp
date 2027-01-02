"""Uniforme de um time: o arquivo de textura (TEX) da partida.

O navegador monta a camisa aberta (PNG de 128 x 256, nos dois modos do editor) e o
servidor só troca as partes do time - camisa, gola, mangas, calção e meião dos
jogadores e do goleiro, as luvas e as faixas de capitão - e os algarismos (DIGITS). O resto (chuteira, cotoveleira)
continua o do jogo.
"""
import struct

from . import lz
from .pixels import quantize, to15

WIDTH, HEIGHT = 128, 256
SIZE = (WIDTH, HEIGHT)
TEX_LBA, TEX_STEP, TEX_MAX, TEX_BASE = 8400, 20, 40960, 0x800F0000
TEMPLATE = 10                # time da ISO base que serve de molde
# Partes da textura (o mapa que o navegador recebe; static/js/team-kit.js usa os mesmos números).
KEPT, SHIRT, COLLAR, SHORTS, SLEEVE, SOCKS, KEEPER, KEEPER_COLLAR, NUMBER, EMPTY, KEEPER_SHORTS, KEEPER_SLEEVE, KEEPER_SOCKS, GLOVES, BAND, KEEPER_BAND = range(16)
MAP_FILE = "kit-map-3.bin"   # browser_map() guardado; o número muda junto com o mapa, e o servidor refaz sozinho
DIGITS = (64, 68, 124, 80)    # os algarismos de 0 a 9, de 6 x 12 pontos cada: cada uniforme tem a sua fonte
# A faixa de capitão: a primeira das 5 linhas em cada braço de capitão (manga curta, goleiro e manga comprida).
BANDS, BAND_ROWS, BAND_COLORS = {148: BAND, 191: KEEPER_BAND, 205: BAND}, 5, 16
BAND_EDGES = {row for first in BANDS for row in (first, first + BAND_ROWS - 1)}      # a dobra, um pouco mais escura
HOME, AWAY = (0, 9, 1, 4), (2, 10, 3, 5)   # imagem de cima, de baixo, paleta, paleta do goleiro


def open_tex(disc, team):
    data = disc.read(TEX_LBA + TEX_STEP * team, TEX_MAX)
    pointers = [p - TEX_BASE for p in struct.unpack_from("<12I", data)]
    heads = [struct.unpack_from("<6HI", data, p) if 0 <= p < len(data) - 16 else None for p in pointers]
    return data, pointers, heads


def _image(data, heads, index):
    return lz.decode(data, heads[index][6] - TEX_BASE)[0][:WIDTH * HEIGHT // 2]


def _palette(data, heads, index):
    return list(struct.unpack_from("<256H", data, heads[index][6] - TEX_BASE))


def parts(base):
    """{(x, y): (parte, ponto de onde vem a sombra)} a partir dos índices do molde."""
    def empty(x, y):
        return base[y * WIDTH + x] == 0
    out = {}
    for y in range(30):
        for x in range(64):
            if empty(x, y):
                continue
            if x >= 44 and y < 5:
                out[x, y], out[x + 64, y] = (SHORTS, (x, y)), (KEEPER_SHORTS, (x, y))
                continue
            collar = (50 <= x < 59 and 5 <= y < 8) or any(
                0 <= x + a < 64 and y + b >= 0 and 17 <= x + a <= 26 and empty(x + a, y + b)
                for a in range(-2, 3) for b in range(-2, 1))
            out[x, y] = (COLLAR, None) if collar else (SHIRT, (x, y))
            out[x + 64, y] = (KEEPER_COLLAR, None) if collar else (KEEPER, (x, y))
    for y in range(30, 48):
        for x in range(64):
            out[x, y] = SHORTS, (x, y)
        # O calção do goleiro é uma perna só (as duas usam a mesma): do meio da frente (x 64) ao meio das costas (x 95).
        for x in range(32):
            out[x + 64, y] = KEEPER_SHORTS, (x + 22, y)
            out[x + 96, y] = KEEPER_SOCKS, (x, y + 18)
    for y in range(48, 66):
        for x in range(32):
            out[x, y] = SOCKS, (x, y)
        for x in range(32, 48):
            out[x, y] = SHORTS, (x, y)
        for x in range(48, 64):
            out[x, y] = KEEPER_SHORTS if x >= 56 else KEEPER, (x - 16, y)
    for y in range(66, 80):
        for x in range(64):
            out[x, y] = SLEEVE, (x, y)
    for y in range(48, 63):
        for x in range(64, 96):
            out[x, y] = KEEPER_SLEEVE, (x - 64, min(y + 18, 79))
    for y in range(48, 68):
        for x in range(96, 128):
            # Boa parte dos times do jogo tem uma cotoveleira preta ali: a sombra vem do outro lado da manga.
            out[x, y] = KEEPER_SLEEVE if y < 57 else GLOVES, (223 - x if x < 104 and y < 56 else x, y)
    for y in range(107):
        for x in range(32, 64):
            if 85 <= y < 93 and 40 <= x < 56:      # a cotoveleira
                continue
            if 56 <= y < 71:
                out[x, y + 128] = KEEPER_SLEEVE, (x, 170 + min(y - 56, 13))
            else:
                out[x, y + 128] = SLEEVE, (x, y + 128)
    for first, part in BANDS.items():
        for y in range(first, first + BAND_ROWS):
            for x in range(32, 64):
                out[x, y] = part, None
    return out


_REGIONS = (((0, 0, 64, 30),), ((0, 66, 64, 80),), ((0, 30, 64, 48), (32, 48, 48, 66)), ((0, 48, 32, 66),))
_KEEPER_REGIONS = (((96, 48, 128, 57),), ((96, 57, 128, 68),))       # antebraço e luvas, na paleta do goleiro


def _shades(disc):
    """Quanto cada ponto escurece o tecido: a mediana dos 54 times da ISO base."""
    seen = {}
    for team in range(54):
        data, _p, heads = open_tex(disc, team)
        for top, bottom, colors, keeper in (HOME, AWAY):
            light, second = ([max(v & 31, v >> 5 & 31, v >> 10 & 31) for v in _palette(data, heads, p)] for p in (colors, keeper))
            pixels = _image(data, heads, top)
            for region, light_of in [(r, light) for r in _REGIONS] + [(r, second) for r in _KEEPER_REGIONS]:
                spots = [(x, y, pixels[y * WIDTH + x]) for x0, y0, x1, y1 in region
                         for y in range(y0, y1) for x in range(x0, x1)]
                top_light = sorted(light_of[i] for _x, _y, i in spots)[int(len(spots) * .95)]
                if top_light < 16:
                    continue
                for x, y, i in spots:
                    if i:
                        seen.setdefault((x, y), []).append(light_of[i] / top_light)
            pixels = _image(data, heads, bottom)
            sleeve = sorted(light[pixels[y * WIDTH + x]] for y in range(28, 56) for x in range(32, 64))
            top_light = sleeve[int(len(sleeve) * .95)]
            if top_light < 16:
                continue
            for y in range(107):
                for x in range(32, 64):
                    seen.setdefault((x, y + 128), []).append(light[pixels[y * WIDTH + x]] / top_light)
    out = {}
    for spot, values in seen.items():
        if len(values) > 20:
            values.sort()
            half = len(values) // 2
            out[spot] = values[half] if len(values) % 2 else (values[half - 1] + values[half]) / 2
    return out


def browser_map(disc):
    """O que o navegador precisa para montar a camisa: 6 bytes por ponto
    (parte, sombra 0-255, coluna da estampa 0-31, e a cor original RGB)."""
    data, _p, heads = open_tex(disc, TEMPLATE)
    pixels = _image(data, heads, 0) + _image(data, heads, 9)
    colors, spots, shades = _palette(data, heads, 1), parts(pixels), _shades(disc)
    out = bytearray()
    for i, index in enumerate(pixels):
        x, y = i % WIDTH, i // WIDTH
        part, source = spots.get((x, y), (KEPT, None))
        if part == KEPT:
            part = EMPTY if index == 0 else NUMBER if index == 2 else KEPT
        shade = min(1.0, shades.get(source, .8)) if source else .9 if y in BAND_EDGES else 1.0
        value = colors[index]
        out += bytes([part, int(shade * 255 + .5), (x % 64 - 6) % 32,
                      *((c << 3) | (c >> 2) for c in (value & 31, value >> 5 & 31, value >> 10 & 31))])
    return bytes(out)


def menu_shirt(pixels, spots):
    """As 16 cores da camisa do menu do jogo, tiradas da textura."""
    def color(part):
        # A cor que mais aparece, sem os pontos mais escuros (dobras): a média misturaria as listras.
        found = sorted((pixels[y * WIDTH + x][:3] for (x, y), (p, _s) in spots.items() if p == part and y < 128),
                       key=sum)
        values = [to15(c) for c in found[len(found) // 3:]]
        palette, index_of = quantize(values, 4)
        counts = [0] * len(palette)
        for value in values:
            counts[index_of[value]] += 1
        return palette[counts.index(max(counts))] or 0x421
    shirt, sleeve, collar, shorts = (color(p) for p in (SHIRT, SLEEVE, COLLAR, SHORTS))
    return struct.pack("<16H", 0, 0x0842, sleeve, shirt, sleeve, sleeve, shirt, shirt, sleeve, 0x4E73,
                       collar, shorts, shorts, shorts, shorts, shirt)


def draw_digits(pixels, drawn):
    """Passa para a textura a fonte que veio no desenho (os pontos opacos). Sem nenhum ponto, fica a do molde."""
    x0, y0, x1, y1 = DIGITS
    spots = [y * WIDTH + x for y in range(y0, y1) for x in range(x0, x1)]
    if any(drawn[i][3] > 127 for i in spots):
        for i in spots:
            pixels[i] = 2 if drawn[i][3] > 127 else 0


def build_tex(template, home, away, home_numbers, away_numbers):
    """(arquivo TEX, camisa do menu em casa, camisa do menu fora).

    template: open_tex(disc, TEMPLATE); home e away: 32768 pontos (r, g, b, a);
    números: as cores (r, g, b) do número dos jogadores e do goleiro. Imagem com detalhe demais perde cores até caber."""
    data, pointers, heads = template
    for limit in (200, 128, 80, 48, 24, 12):
        blobs, menus = {}, []
        for (top, bottom, colors, keeper), drawn, numbers in ((HOME, home, home_numbers), (AWAY, away, away_numbers)):
            pixels = bytearray(_image(data, heads, top) + _image(data, heads, bottom))
            spots = {k: v for k, v in parts(pixels).items() if pixels[k[1] * WIDTH + k[0]]}
            draw_digits(pixels, drawn)
            used = {i for n, i in enumerate(pixels) if (n % WIDTH, n // WIDTH) not in spots} | {0, 1, 2}
            free = [i for i in range(256) if i not in used]
            main, second = _palette(data, heads, colors), _palette(data, heads, keeper)
            # As faixas têm as suas próprias cores: junto com o resto, a letra C (9 pontos) sumiria na redução.
            for band, most in ((True, BAND_COLORS), (False, limit)):
                wanted = {(x, y): to15(drawn[y * WIDTH + x]) or 0x421 for (x, y), (part, _source) in spots.items()
                          if (part in (BAND, KEEPER_BAND)) == band}
                palette, index_of = quantize(wanted.values(), min(most, len(free)))
                for (x, y), value in wanted.items():
                    pixels[y * WIDTH + x] = free[index_of[value]]
                for i, value in enumerate(palette):
                    main[free[i]] = second[free[i]] = value or 0x421
                free = free[len(palette):]
            main[2], second[2] = (to15(number) or 0x421 for number in numbers)
            half = len(pixels) // 2
            blobs[top], blobs[bottom] = lz.encode(pixels[:half]), lz.encode(pixels[half:])
            blobs[colors], blobs[keeper] = struct.pack("<256H", *main), struct.pack("<256H", *second)
            menus.append(menu_shirt(drawn, spots))
        out = bytearray(data[:48])
        for i in (0, 9, 1, 4, 2, 10, 3, 5, 7, 8, 11):
            if heads[i] is None:
                continue
            start = heads[i][6] - TEX_BASE
            if i in blobs:
                blob = blobs[i]
            elif heads[i][0] & 255 == 10:
                blob = data[start:lz.decode(data, start)[1]]
            else:
                blob = data[start:start + 512]
            out += b"\0" * (-len(out) % 4)
            at = len(out)
            out += blob
            out += b"\0" * (-len(out) % 4)
            struct.pack_into("<I", out, i * 4, TEX_BASE + len(out))
            out += struct.pack("<6HI", *heads[i][:6], TEX_BASE + at) + data[pointers[i] + 16:pointers[i] + 32]
        if len(out) <= TEX_MAX:
            return bytes(out).ljust(TEX_MAX, b"\0"), menus[0], menus[1]
    raise ValueError("O uniforme não coube no jogo.")
