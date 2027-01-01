"""O card do jogador: a nota, o tipo (a cor do card) e a foto.

A foto é o rosto que o jogo mostra, montado com as peças do WE2002 Team Editor (faces.bin, ver
app/tools/juntar-rostos.py). Cabelo, barba e cores vêm dos 12 bytes do jogador na ISO (look); as peças guardam
índices de cor, e a paleta muda conforme o jogador e o uniforme do time dele."""
import functools
import re
import struct
import zlib
from pathlib import Path

from ..tournament import teams as base
from . import catalog, starters, trade

PIECES = Path(__file__).with_name("faces.bin")
VERSION = "1"                      # muda quando o desenho da foto muda: o navegador guarda a foto por um ano
BASE, HAIR, BEARD = (182, 224), (140, 150), (57, 50)      # tamanho das peças
HAIR_AT, BEARD_AT = (25, 29), (54, 119)                   # onde entram na base
HAIRS, BEARDS = 32, 7
LEFT, TOP, WIDTH, HEIGHT = 12, 38, 168, 184               # o recorte da foto
# Índices das peças: 0 e 1 fundo e moldura, 2-9 camisa, 10-25 pele, 26-30 cabelo, 31-33 barba.
SHIRT = (1, .95, .89, .84, .83, .79, .74, .62)
SKINS = ("f7d6a5e7c694cead73bd9463a5844a9c6b39946b39946b428c63398c5a2984735a845a31844a187b5229734a21733908",
         "e7ad52d69c4abd8439b57b319c6b21945a18b57329b57331ad6b298c4a1084735aa55a21844a189c5221944a18733908",
         "ed8755dc7744ba6633a95533874422773311985518985522874411663311645a50873311552200773311663300441100",
         "986633875533664422553c19443311442211553308553311552211332200505050442211221100442200332200111100")
HAIR_COLORS = ("3030302020201010104a3820080808", "6438204a2808382000634218311000", "7262386252285a42187b52214a3108",
               "5a524a524a424a42426b4a31312921", "a4a4a49494948484848b7b736b6b6b", "e6bc4ac69428a472109b6b21936e10",
               "844a006a38005a30007342104a2100", "ac8418946a10845a10835a18734a00")
BEARD_COLORS = ("7a5230624228423020", "8c5a287a5220523000", "946238846238726238", "a48c5aa49c62acac72", "8484849c948ca4a4a4",
                "bc9442cea442e6bc4a", "6a52425a4a424a4a4a")
PLAIN = "46566b"                   # camisa de quem não tem time

# Nota do jogador dentro da posição dele, igual em qualquer ISO: o valor (catalog.worth) do jogador do meio e o
# de quem está entre os 3% melhores, nas ISOs de mercado que temos, valem 65 e 85.
SCALE = ((36, 48), (43, 53), (46, 58), (53, 66), (54, 66), (68, 84), (67, 85), (66, 82))
LOW, HIGH = 40, 99
GOLD, SILVER, STAR = 75, 65, 90


def look(attr):
    """(cabelo, barba, pele, cor do cabelo, cor da barba) dos 12 bytes do jogador."""
    return ((attr[0] >> 4) | (attr[1] & 1) << 4, min(attr[1] >> 5, BEARDS - 1), attr[4] & 3, attr[1] >> 1 & 7,
            min(attr[2] >> 1 & 7, len(BEARD_COLORS) - 1))


def rating(player):
    """Preço corrigido pelo organizador: a conta errou o nível do jogador, então a nota acompanha o preço."""
    worth = player["price"] * 99 / catalog.MAX_PRICE if player["price_fixed"] else catalog.worth(player)
    middle, best = SCALE[player["position"]]
    return max(LOW, min(HIGH, round(65 + (worth - middle) * 20 / (best - middle))))


def kind(player, note, limits, legends):
    """(classes, nome) do card. limits: trade.cutoffs; legends: a ISO é de lendas."""
    if note >= STAR:
        return ("k-lenda", "Lenda") if legends else ("k-craque", "Craque")
    metal, rare = (("k-ouro", "Ouro raro") if note >= GOLD else ("k-prata", "Prata rara") if note >= SILVER else ("k-bronze", "Bronze raro"))
    if player["source"] != starters.SOURCE and trade.is_elite(player, limits):
        return f"{metal} k-elite", "Alto nível"
    # Raro: uma habilidade 19 ou duas 18 (os valores guardados são de 0 a 7).
    if max(player["skills"]) == 7 or sum(value >= 6 for value in player["skills"]) >= 2:
        return f"{metal} k-raro", rare
    return metal, rare.split()[0]


class Deck:
    """O que os cards de uma página precisam saber: quem é de alto nível, as ISOs de lendas e as camisas dos times."""

    def __init__(self, db, organizer_id, season=None):
        self.limits = trade.cutoffs(db, season) if season else {}
        self.legends = {row[0] for row in db.execute("SELECT key FROM editor_sources WHERE organizer_id = ? AND legends = 1", (organizer_id,))}
        self.shirts = {row[0]: (row[1], row[2]) for row in db.execute(
            # No Modo IA, as cores são as que saíram da foto.
            "SELECT id, COALESCE(CASE json_extract(kit_design, '$.home.mode') WHEN 'ai' THEN json_extract(kit_design, '$.home.ai.colors.shirt') END, "
            "json_extract(kit_design, '$.home.shirt')), "
            # $.home.keeper: os uniformes salvos quando o goleiro só tinha uma cor.
            "COALESCE(CASE json_extract(kit_design, '$.home.gk.mode') WHEN 'ai' THEN json_extract(kit_design, '$.home.gk.ai.colors.shirt') END, "
            "json_extract(kit_design, '$.home.gk.shirt'), json_extract(kit_design, '$.home.keeper')) FROM editor_teams "
            "WHERE season_id = ? AND kit_design != ''", (season["id"],))} if season else {}
        self._db, self._nations, self._flags = db, None, {}

    def card(self, player):
        """{note, css, kind, face (o código de png), flag} de um jogador de store.roster."""
        note, legends = rating(player), player["source"] in self.legends
        css, name = kind(player, note, self.limits, legends)
        owner = next((player[key] for key in ("owner_id", "seller_id", "team_id") if player.get(key)), None)
        shirt = (self.shirts.get(owner) or (None, None))[player["position"] == 0] or ""
        shirt = shirt[1:].lower() if re.fullmatch("#[0-9a-fA-F]{6}", shirt) else PLAIN
        return {"note": note, "css": css, "kind": name, "flag": self.flag(player["teams"]),
                "face": "-".join(map(str, look(bytes.fromhex(player["attr"])))) + "-" + shirt}

    def flag(self, teams):
        """A bandeira (static/flags) da seleção em que a versão aparece, ou None. Clube fica sem escudo: o nome
        curto da ISO serve a clubes diferentes (Liverpool, América)."""
        if teams not in self._flags:
            if self._nations is None:
                self._nations = base.national_keys(self._db)
            names = (re.sub(r" *(\(.*\)|\d{4}|\d\d/\d\d)$", "", team) for team in teams.split(" · "))
            rows = (base.find_national(self._db, name, self._nations) for name in names if base.plain_name(name) != "america")
            self._flags[teams] = next((row["flag"] for row in rows if row and row["flag"]), None)
        return self._flags[teams]


# --- A foto ------------------------------------------------------------------

@functools.lru_cache(maxsize=1)
def _pieces():
    data, out, at = zlib.decompress(PIECES.read_bytes()), [], 0
    for width, height in (BASE, *[HAIR] * HAIRS, *[BEARD] * BEARDS):
        out.append(data[at:at + width * height])
        at += width * height
    return out


@functools.lru_cache(maxsize=HAIRS * BEARDS)
def _drawing(hair, beard):
    """Os pontos do rosto com esse cabelo e essa barba, prontos para o PNG (só a paleta muda de um jogador para outro)."""
    pieces = _pieces()
    face = bytearray(pieces[0])
    for piece, (width, height), (x, y) in ((pieces[1 + hair], HAIR, HAIR_AT), (pieces[1 + HAIRS + beard], BEARD, BEARD_AT)):
        for line in range(height):
            at, row = (y + line) * BASE[0] + x, piece[line * width:(line + 1) * width]
            if piece is not pieces[1 + hair]:      # o cabelo comprido passa por cima do rosto: a barba não o apaga
                row = bytes(old if 26 <= old <= 30 else new for old, new in zip(face[at:at + width], row))
            face[at:at + width] = row
    return zlib.compress(b"".join(b"\0" + face[y * BASE[0] + LEFT:y * BASE[0] + LEFT + WIDTH] for y in range(TOP, TOP + HEIGHT)), 9)


def png(code):
    """A foto de um código de card ("20-0-3-0-0-46566b"), ou None se ele não existe."""
    found = re.fullmatch(r"(\d{1,2})-(\d)-(\d)-(\d)-(\d)-([0-9a-f]{6})", code, re.ASCII)
    hair, beard, skin, hair_color, beard_color = map(int, found.groups()[:5]) if found else (HAIRS, 0, 0, 0, 0)
    if hair >= HAIRS or beard >= BEARDS or skin >= len(SKINS) or hair_color >= len(HAIR_COLORS) or beard_color >= len(BEARD_COLORS):
        return None
    shirt = bytes.fromhex(found[6])
    palette = bytes(6) + bytes(round(value * shade) for shade in SHIRT for value in shirt) + bytes.fromhex(
        SKINS[skin] + HAIR_COLORS[hair_color] + BEARD_COLORS[beard_color])
    chunks = ((b"IHDR", struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 3, 0, 0, 0)), (b"PLTE", palette), (b"tRNS", b"\0\0"),
              (b"IDAT", _drawing(hair, beard)), (b"IEND", b""))
    return b"\x89PNG\r\n\x1a\n" + b"".join(struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data)) for name, data in chunks)
