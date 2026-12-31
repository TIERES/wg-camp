"""A marca do WE Camp no jogo: a logo do menu principal e o selo AO VIVO da partida.

Menu: o endereço do site na caixa do "Winning Eleven", o escudo no lugar da bola e
"MASTER LEAGUE" no lugar do "2002", mais acima, na ponta do escudo. O degradê é o do
jogo, atrás do escudo e com o centro no controle. Partida: o selo fica no canto direito e vai junto do placar, então some nos
replays como ele; o tempo, que ficava ali, passa para cima do placar.
"""
import struct
from pathlib import Path

from . import flags, lz
from .pixels import read_png, to15

FOLDER = Path(__file__).with_name("brand")
PALETTES = 0x10C24            # DAT2D.BIN: as paletas (0, 496) a (255, 511), 32 bytes cada
MENU, MATCH = "BIN/DATSEL.BIN", "BIN/DAT2D.BIN"
# desenho: (tamanho, paleta, transparência do jogo, [(arquivo, bloco, recorte, lugar no bloco)])
PIECES = {
    "shield": ((128, 184), (192, 504), False, [(MENU, (384, 0), (0, 0, 128, 128), (0, 0)),
                                               (MENU, (416, 0), (8, 128, 112, 56), (0, 0))]),
    "address": ((128, 48), (240, 504), True, [(MENU, (416, 0), (0, 0, 128, 48), (0, 56))]),
    "title": ((120, 24), (128, 502), True, [(MENU, (416, 0), (0, 0, 120, 24), (0, 104))]),
    # O selo usa a paleta do escudo e o lugar das letras japonesas, que o jogo traduzido não mostra.
    "live": ((78, 27), (192, 504), False, [(MATCH, (640, 128), (0, 0, 78, 27), (0, 4))]),
}
# As peças da logo no menu, de 10 bytes: (largura, altura, u, v) -> quanto anda. O jogo desenha de trás para a frente.
LOGO_FILE, LOGO_BASE, LOGO_AT, LOGO_POINTERS = "SELECT2.BIN", 0x800CB000, 0x2B920, 0x2F560
GLOW = 5, -48                                        # o centro do degradê fica no controle do escudo
LOGO = [((128, 128, 0, 0), (0, 0)), ((112, 56, 128, 0), (0, 0)), ((128, 48, 128, 56), (0, 0)),
        ((128, 128, 128, 128), GLOW), ((128, 56, 0, 152), GLOW), ((128, 24, 0, 128), GLOW),
        ((120, 24, 128, 104), (10, -23))]            # o "2002" sobe para a ponta do escudo
PROGRAM, PROGRAM_BASE = "SLPM_870.56", 0x8000F800
SCORE_POINTER, SCORE_LIST, SCORE_SIZE = 0x45444, 0x80053E0C, 70     # as 7 peças do placar, de 10 bytes
SPARE = 0x506A8                                      # um aviso de direitos da biblioteca, que nunca aparece
SPARE_TEXT = b"Library Programs (c) 1993-1997 Sony"
# Na tela da partida (512 x 240): o tempo vai para cima do placar, à esquerda e centralizado com ele; o selo fica
# à direita, na altura dos dois.
SCORE_DOWN = 3                                       # mais que isso, o título da pausa cobre o placar
LIVE = struct.pack("<4Bhh2B", 78, 27, 0, 132, 310, -14, 0xFF, 0x8C)     # a posição conta do placar; paleta (192, 504)
# (posição no programa, começo da peça: largura, altura, u, v) -> quanto anda
MOVES = [((0x44654, (6, 12, 142, 180)), (-329, -10)),                                   # os dois pontos do relógio
         *(((0x4465E + k * 10, (10, 12, 52, 96)), (-329, -10)) for k in range(4)),      # e os números
         ((0x448CC, (32, 12, 96, 208)), (-329, -10)),                                   # 1ºt, 2ºt
         ((0x448A4, (86, 12, 170, 196)), (-349, -10)),                                  # ACRESCIMOS, no lugar do relógio
         *(((at + k * 10, (96 if k == 1 else 8, 10, 96, 29)), (0, SCORE_DOWN)) for at in (0x448A4, 0x448CC) for k in (1, 2, 3))]


def _palettes():
    """{paleta: ([cores], transparência)}: os desenhos da mesma paleta dividem as 15 cores."""
    colors, images = {}, {}
    for name, (size, palette, blend, _places) in PIECES.items():
        images[name] = [to15(p) if p[3] else None for p in read_png((FOLDER / f"{name}.png").read_bytes(), size)[2]]
        known = colors.setdefault(palette, ([], blend))[0]
        known += [c for c in dict.fromkeys(images[name]) if c is not None and c not in known]
        if len(known) > 15:
            raise ValueError(f"brand/{name}.png: mais de 15 cores na paleta.")
    return colors, images


def _move(patch, lba, data, at, step):
    """Anda com uma peça de 10 bytes: a posição na tela vem depois de largura, altura, u e v."""
    patch.file(lba, at + 4, struct.pack("<2h", *(a + b for a, b in zip(struct.unpack_from("<2h", data, at + 4), step))))


def write(patch):
    disc = patch.disc
    program, menu = disc.file(PROGRAM), disc.file(LOGO_FILE)
    first, box, title = (LOGO_BASE + LOGO_AT + k * 10 for k in (0, 2, 6))
    if ([tuple(menu[LOGO_AT + k * 10:LOGO_AT + k * 10 + 4]) for k in range(len(LOGO))] != [piece for piece, _step in LOGO]
            or struct.unpack_from("<3I", menu, LOGO_POINTERS) != (first, box, title)):
        raise ValueError("A ISO base não tem o menu esperado.")
    at = SCORE_LIST - PROGRAM_BASE
    score = bytearray(program[at:at + SCORE_SIZE])
    if (struct.unpack_from("<I", program, SCORE_POINTER)[0] != SCORE_LIST or not program.startswith(SPARE_TEXT, SPARE)
            or [score[i] for i in range(8, SCORE_SIZE, 10)] != [0] * 6 + [0xFF]):
        raise ValueError("A ISO base não tem o placar esperado.")
    if any(tuple(program[at:at + 4]) != piece for (at, piece), _step in MOVES):
        raise ValueError("A ISO base não tem o relógio esperado.")
    colors, images = _palettes()
    blocks = {}
    for name, (size, palette, _blend, places) in PIECES.items():
        index = {None: 0, **{color: i for i, color in enumerate(colors[palette][0], 1)}}
        for file, place, (x0, y0, w, h), at in places:
            if (file, place) not in blocks:
                data = disc.file(file)
                record, start = next((r, s) for r, p, s in flags._records(data, flags.BASE) if p == place)
                block, end = lz.decode(data, start)
                blocks[file, place] = record, start, end, bytearray(block)
            pixels = [index[images[name][y * size[0] + x]] for y in range(y0, y0 + h) for x in range(x0, x0 + w)]
            flags._paint(blocks[file, place][3], (0, 0), (0, 0, w, h), at, pixels)
    for file in (MENU, MATCH):
        flags._repack(patch, disc.lba(file), [(record, flags.BASE, start, end, lz.encode(block))
                                              for (f, _p), (record, start, end, block) in blocks.items() if f == file])
    for (x, y), (known, blend) in colors.items():
        values = [(0x8000 if blend else 0) | (c or 1) for c in known]
        patch.file(disc.lba(MATCH), PALETTES + ((y - 496) * 16 + x // 16) * 32, struct.pack("<16H", 0, *values, *[0] * (15 - len(values))))
    for k, (_piece, step) in enumerate(LOGO):
        _move(patch, disc.lba(LOGO_FILE), menu, LOGO_AT + k * 10, step)
    # O escudo entra na lista do degradê, que é desenhado antes; na lista que era só dele fica o título, coberto depois.
    patch.file(disc.lba(LOGO_FILE), LOGO_AT + 18, b"\0")
    patch.file(disc.lba(LOGO_FILE), LOGO_POINTERS, struct.pack("<2I", title, first))
    for (at, _piece), step in MOVES:
        _move(patch, disc.lba(PROGRAM), program, at, step)
    for k in range(6, SCORE_SIZE, 10):
        struct.pack_into("<h", score, k, struct.unpack_from("<h", score, k)[0] + SCORE_DOWN)
    score[-2] = 0                                    # a lista agora termina no selo
    patch.file(disc.lba(PROGRAM), SPARE, bytes(score) + LIVE)
    patch.file(disc.lba(PROGRAM), SCORE_POINTER, struct.pack("<I", SPARE + PROGRAM_BASE))
