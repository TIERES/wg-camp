"""Monta a ISO da temporada: só os times inscritos, com elenco, formação, nome, bandeira e uniformes."""
import hashlib
import struct
from pathlib import Path

from . import brand, chd, flags, formation, kit, voice
from .disc import NAMES_BASE, SKILLS_BASE, SLOTS, Disc, Patch, name_offset, price_raw, skills_offset
from .pixels import read_png

MIN_TEAMS = 2
SELECT, SELECT2 = "SELECT.BIN", "SELECT2.BIN"
MENU, MENU_BASE, MENU_SIZE = 1050, 0x800CB000, 271540
GRID, FLAG, CLUB, SHIRT = 0x259A8, 0x2BBE0, 0x2BE6A, 0x2A040
NAV, NAV_END = 0x800D10EC, 0x800D150C
NAMES_AT = 0x8007EB38
KIT_VERSION = 3              # muda quando a textura gerada mudar (o cache guarda as prontas)


def _navigation(neighbours):
    """Função nova do menu: (posição, botão) -> posição, por tabela [cima, direita, baixo, esquerda]."""
    table = NAV + 0x80
    code = [0x308400FF, 0x00041080, 0x3C030000 | (table + 0x8000) >> 16, 0x24630000 | table & 0xFFFF, 0x00621821]
    for k, mask in enumerate((0x1000, 0x2000, 0x4000)):
        at = len(code)
        code += [0x30A20000 | mask, 0x14400000 | (17 + 3 * (k + 1) - (at + 2)) & 0xFFFF, 0]
    code += [0x30A28000, 0x10400000 | (29 - 16) & 0xFFFF, 0]
    for k in (3, 0, 1, 2):
        code += [0x90620000 | k, 0x03E00008, 0]
    code += [0x03E00008, 0x00801021]
    blob = struct.pack(f"<{len(code)}I", *code).ljust(0x80, b"\0") + bytes(v for row in neighbours for v in row)
    if len(blob) > NAV_END - NAV:
        raise ValueError("Times demais para o menu.")
    return blob


def _menu(patch, count):
    """Match Mode com `count` times (0 a count-1) em linhas centralizadas."""
    columns = 14 if count > 40 else 8
    rows, places = [list(range(i, min(i + columns, count))) for i in range(0, count, columns)], {}
    for r, row in enumerate(rows):
        for c, team in enumerate(row):
            places[team] = (336 - len(row) * 24) // 2 + c * 24, r * 22 - 16

    def nearest(row, team):
        return min(row, key=lambda other: abs(places[other][0] - places[team][0]))
    neighbours = [(nearest(rows[r - 1], team), row[(c + 1) % len(row)], nearest(rows[(r + 1) % len(rows)], team), row[c - 1])
                  for r, row in enumerate(rows) for c, team in enumerate(row)]
    patch.file(MENU, NAV - MENU_BASE, _navigation(neighbours))
    patch.file(MENU, GRID, bytes(range(count)) + b"\xff" * (126 - count))
    data = patch.disc.read(MENU, MENU_SIZE)
    for k in range(65):
        record = bytearray(data[FLAG + k * 10:FLAG + k * 10 + 10])
        if k in places:
            struct.pack_into("<Hh", record, 4, *places[k])
        else:
            record[:2] = b"\0\0"
        patch.file(MENU, FLAG + k * 10, record)
    for k in range(32):
        patch.file(MENU, CLUB + k * 10, b"\0\0")
    patch.file(MENU, 0xCFEE8 - 0xCB000, struct.pack("<I", 0x24030001))   # o 2º jogador começa no time 1
    return [data[FLAG + t * 10 + 9] for t in range(54)]                   # a paleta de cada bandeira


def _wide(text):
    special = {" ": "\u3000", ".": "\uff0e", "-": "\uff0d"}
    return "".join(special.get(c) or chr(ord(c) + 0xFEE0) for c in text).encode("shift_jis")


def _names(patch, teams):
    disc, count = patch.disc, len(teams)
    lba, data = disc.lba(SELECT), disc.file(SELECT)
    zone, zone_end = 0x8007F61C - NAMES_AT, 0x8007FF64 - NAMES_AT
    wide = 0xBEF64 - 0x7EB38
    normal, short = wide + 0x184, wide + 0x184 + 0x17C
    texts, seen, pointers = bytearray(), {}, []

    def put(text):
        text += b"\0"
        if text not in seen:
            texts.extend(b"\0" * (-len(texts) % 4))
            seen[text] = len(texts)
            texts.extend(text)
        return NAMES_AT + zone + seen[text]

    def original(position):
        start = struct.unpack_from("<I", data, position)[0] - NAMES_AT
        return data[start:data.index(b"\0", start)]
    for t in range(95):
        name = teams[t]["name"] if t < count else None
        pointers.append((wide + 4 * t, put(_wide(name) if name else b"\x82\x81")))
        pointers.append((normal + 4 * t, put(name.encode("ascii") if name else original(normal + 4 * t))))
    if len(texts) > zone_end - zone:
        raise ValueError("Os nomes dos times não couberam no jogo.")
    patch.file(lba, zone, bytes(texts).ljust(zone_end - zone, b"\0"))
    for position, value in pointers:
        patch.file(lba, position, struct.pack("<I", value))
    for t, team in enumerate(teams):
        patch.file(lba, struct.unpack_from("<I", data, short + 4 * t)[0] - NAMES_AT, team["abbr"].encode("ascii") + b"\0")
    for name, table, base in (("RESULT.BIN", 0x4164, 0x80149800), ("SELECT3.BIN", 0x13B88, 0x800CB000),
                              ("SELFORM.BIN", 0x13BC4, 0x8014A000), ("SELECTC.BIN", 0x12868, 0x800FC000),
                              ("ENDING.BIN", 0x1A4A4, 0x8007EB38)):
        data, lba = disc.file(name), disc.lba(name)
        starts = [v - base for v in struct.unpack_from("<95I", data, table)]
        ends = [data.index(b"\0", s) for s in starts]
        first, last = min(starts), max(ends) + 1
        texts, seen = bytearray(), {}
        for t in range(95):
            text = (teams[t]["name"].encode("ascii") if t < count else data[starts[t]:ends[t]]) + b"\0"
            if text not in seen:
                seen[text] = len(texts)
                texts += text
            patch.file(lba, table + 4 * t, struct.pack("<I", base + first + seen[text]))
        if len(texts) > last - first:
            raise ValueError("Os nomes dos times não couberam no jogo.")
        patch.file(lba, first, bytes(texts).ljust(last - first, b"\0"))


def _squad(patch, team, players):
    for i, player in enumerate(players):
        name = player["name"].encode("latin-1", "replace")[:10].ljust(10, b"\0")
        patch.linear(NAMES_BASE, name_offset(team, i), name)
        patch.linear(SKILLS_BASE, skills_offset(team, i), bytes.fromhex(player["attr"]))
        patch.raw(price_raw(team, i), bytes([player["price"]]))


def _texture(team, template, cache):
    """O TEX do time; o já feito com as mesmas imagens sai do cache (são segundos por time)."""
    digest = hashlib.sha256(repr((KIT_VERSION, team["home_numbers"], team["away_numbers"])).encode())
    digest.update(hashlib.sha256(template[0]).digest())
    for side in ("home", "away"):
        digest.update(hashlib.sha256(team[side]).digest())
    path = Path(cache) / f"{digest.hexdigest()[:40]}.tex"
    if path.exists():
        blob = path.read_bytes()
        if len(blob) == kit.TEX_MAX + 64:
            return blob[:-64], blob[-64:]
    home, away = (read_png(team[side], kit.SIZE)[2] for side in ("home", "away"))
    tex, menu_home, menu_away = kit.build_tex(template, home, away, team["home_numbers"], team["away_numbers"])
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".part")
    partial.write_bytes(tex + menu_home + menu_away)
    partial.replace(path)
    return tex, menu_home + menu_away


def build(base_iso, base_chd, target, teams, cache, sounds, stadium=None, progress=lambda percent, text: None):
    """Grava target (.chd). base_chd: a ISO base convertida pelo chdman (chd.py).
    teams: [{name, abbr, flag, home, away (PNG), home_number, away_number (r, g, b),
    tactics: formation.resolve(), com os 23 jogadores {name, attr (hex), price, source}}]. sounds: a pasta das vozes
    das ISOs de mercado (voice.py)."""
    if not MIN_TEAMS <= len(teams) <= flags.MAX_TEAMS:
        raise ValueError(f"A ISO precisa de {MIN_TEAMS} a {flags.MAX_TEAMS} times completos.")
    for team in teams:
        if len(team["tactics"]["lineup"]) != SLOTS:
            raise ValueError(f"{team['name']}: o elenco precisa ter {SLOTS} jogadores.")
    target = Path(target)
    partial = target.with_name(target.name + ".part")
    try:
        with Disc(base_iso) as disc:
            patch = Patch(disc)
            progress(2, "Menu e nomes")
            cluts = _menu(patch, len(teams))
            _names(patch, teams)
            progress(6, "Bandeiras")
            flags.write(patch, [read_png(t["flag"], flags.SHEET)[2] for t in teams], cluts, stadium)
            brand.write(patch)
            formation.install(patch)
            template = kit.open_tex(disc, kit.TEMPLATE)
            for t, team in enumerate(teams):
                progress(20 + 60 * t // len(teams), f"Elenco e uniformes: {team['name']}")
                _squad(patch, t, team["tactics"]["lineup"])
                tex, menu = _texture(team, template, cache)
                patch.file(kit.TEX_LBA + kit.TEX_STEP * t, 0, tex)
                patch.file(MENU, SHIRT + t * 64, menu)
                # 15 = o corpo da camisa em cada uma das duas paletas do menu
                formation.write(patch, t, team["tactics"], [struct.unpack_from("<H", menu, at + 30)[0] for at in (0, 32)])
            progress(82, "Gravando a ISO")
            with voice.write(patch, teams, sounds) as audio:
                chd.write(disc.m, base_chd, partial, voice.Sectors(disc, patch.changes(), audio),
                          lambda done, total: progress(82 + 17 * done // total, "Gravando a ISO"))
        partial.replace(target)
    finally:
        partial.unlink(missing_ok=True)
    progress(100, "Pronta")
