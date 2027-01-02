"""Catálogo de jogadores, lido das ISOs de mercado que os organizadores enviam (market.py). Cada um tem o
seu mercado. A ISO base, de onde sai a de todas as temporadas, fica na pasta do servidor (prepare)."""
import json
import re
import unicodedata
from pathlib import Path

from ..db import now
from . import origins
from .disc import NAMES_BASE, SKILLS_BASE, SLOTS, Disc, name_offset, skills_offset

BASE_ISO = "WE2002 - WE Camp.bin"
BASE_CHD = "base.chd"        # a mesma ISO pelo "chdman createcd", em EDITOR_DIR: ver chd.py
STADIUM_ISO = "EU27.bin"     # opcional, na mesma pasta: ver prepare
MIN_PLAYERS = 500            # menos que isto numa ISO: não é de Winning Eleven 2002
POSITIONS = ("GOL", "ZAG", "LAT", "VOL", "MEI", "MAT", "ATA", "PON")
POSITION_NAMES = ("Goleiro", "Zagueiro", "Lateral", "Volante", "Meia", "Meia-atacante", "Atacante", "Ponta")
# Os grupos do Elenco: (nome, posições).
POSITION_GROUPS = (("Goleiros", (0,)), ("Zagueiros e laterais", (1, 2)), ("Volantes e meias", (3, 4, 5)), ("Atacantes e pontas", (6, 7)))
FEET = ("Direito", "Esquerdo", "Ambos")
SKILLS = (("ATA", "Ataque"), ("DEF", "Defesa"), ("FOR", "Força"), ("RES", "Resistência"), ("VEL", "Velocidade"),
          ("ACE", "Aceleração"), ("PAS", "Precisão do passe"), ("PCH", "Potência do chute"),
          ("CHU", "Precisão do chute"), ("SAL", "Salto"), ("CAB", "Cabeceio"), ("TEC", "Técnica"),
          ("DRI", "Drible"), ("CUR", "Curva"), ("AGR", "Agressividade"), ("REA", "Reação"))
GAME_ORDER = (0, 1, 2, 3, 4, 5, 15, 9, 10, 11, 6, 7, 8, 12, 13, 14)     # como a tela de substituição do jogo lista
_BITS = ((7, 5), (8, 0), (5, 6), (6, 1), (6, 7), (7, 2), (9, 1), (8, 3), (8, 6), (10, 2), (9, 7), (9, 4), (6, 4),
         (10, 5), (11, 0), (5, 2))
SKILL_BASE, SKILL_TOP = 12, 7      # o jogo mostra de 12 a 19 (SKILL_BASE + SKILL_TOP)
MIN_PRICE, MAX_PRICE = 3, 50  # W$ do jogador mais barato e do mais caro (price)
EXCLUSIVE = 462              # jogadores que só existem nos clubes
# Quanto custa escalar a posição da coluna no lugar da linha (GK, CB, SB, DH, SH, OH, CF, WG).
FIT = ((0, 90, 90, 90, 90, 90, 90, 90),
        (90, 0, 2, 3, 6, 7, 8, 8), (90, 2, 0, 3, 3, 6, 8, 5), (90, 2, 3, 0, 3, 3, 7, 6),
        (90, 6, 2, 3, 0, 2, 5, 1), (90, 7, 6, 2, 2, 0, 3, 3), (90, 8, 8, 7, 5, 3, 0, 2), (90, 8, 5, 6, 1, 3, 2, 0))
# Diferença somada das 16 habilidades até onde o homônimo é o mesmo jogador (dois ao acaso da
# mesma posição: 15); com posições vizinhas, a folga é maior.
SAME_PERSON, SAME_PERSON_NEAR = 7, 12
# Quem montou a ISO perdeu letras destes nomes (o í de Aït, o ð e o Þ dos islandeses); cabem 10 no jogo.
LOST_LETTERS = {"A??t-Nouri": "Ait-Nouri", "Sigursson": "Sigurdsson", "Gumundsson": "Gudmundson", "J.Gumundso": "J.Gudmunds",
                "J.Orsteins": "J.Thorstei"}
_CLOSEST = str.maketrans({"ð": "d", "Ð": "D", "đ": "d", "Đ": "D", "þ": "th", "Þ": "Th", "ø": "o", "Ø": "O", "æ": "ae", "Æ": "Ae",
                          "œ": "oe", "Œ": "Oe", "ß": "ss", "ł": "l", "Ł": "L", "ı": "i", ",": "."})


def skills(attr):
    value = int.from_bytes(attr, "little")
    return [value >> (byte * 8 + shift) & 7 for byte, shift in _BITS]


def body(attr):
    """{height (cm), foot (índice de FEET)} dos 12 bytes do jogador."""
    value = int.from_bytes(attr, "little")
    return {"height": (value >> 20 & 63) + 148, "foot": min(value >> 94 & 3, 2)}


def _decode(raw):
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def clean_name(name):
    """O nome só com o que a letra do jogo tem: acento vira a letra mais próxima, e o símbolo que sobrou sai."""
    text = unicodedata.normalize("NFKD", LOST_LETTERS.get(name, name).translate(_CLOSEST)).encode("ascii", "ignore").decode()
    return " ".join(re.sub(r"[^A-Za-z0-9 .'-]", "", text).split())[:10].strip()


def spots(disc):
    """[(nome, attr, vaga)] de quem existe mesmo. vaga: (time, posição no elenco) ou o número do exclusivo."""
    raw = [(disc.linear(NAMES_BASE, name_offset(t, i), 10), disc.linear(SKILLS_BASE, skills_offset(t, i), 12), (t, i)) for t in range(63) for i in range(SLOTS)]
    raw += [(disc.linear(SKILLS_BASE, 0x1808 + n * 10, 10), disc.linear(SKILLS_BASE, 0x2B908 + n * 12, 12), n) for n in range(EXCLUSIVE)]
    named = [(_decode(name.split(b"\0")[0]).strip(), attr, spot) for name, attr, spot in raw]
    named = [(clean_name(name), attr, spot) for name, attr, spot in named if name.isprintable()]
    return [(name, attr, spot) for name, attr, spot in named if name and not name.lower().startswith("no usar") and any(attr)]


def read(path, source="", legends=False):
    """[{name, attr (hex), position, skills, price, teams}] sem repetidos nem vagas vazias. teams: os times
    em que essa mesma versão aparece. source e legends: ver origins.labels."""
    seen = {}
    with Disc(path) as disc:
        found, teams = spots(disc), origins.places(disc, source, legends)
    for name, attr, spot in found:
        player = seen.setdefault((name, attr), {"name": name, "attr": attr.hex(), "position": attr[0] & 7,
                                                "skills": skills(attr), "teams": []})
        player["teams"] += [team for team in teams.get(spot, ()) if team not in player["teams"]]
    for player in seen.values():
        player["price"] = price(player)
    return list(seen.values())


# Uma régua só para todas as ISOs, para o mesmo jogador custar parecido em qualquer mercado: por
# posição, o peso de cada uma das 16 habilidades e a constante, ajustados aos preços da ISO "Europa".
RULE = (
    (-0.19352, 1.10588, 2.2781, 0.74467, -3.77723, 1.5443, -0.41684, 1.46202, -10.2532, 2.13737, 7.81557, -3.65645, -2.43763, 0.85233, 0.70703, 0.90666, 8.50122),
    (1.77277, 1.59912, 0.22067, 0.42203, 0.59419, 1.13654, 0.31297, 0.79038, 0.79274, 0.5565, 2.64407, 0.42381, 0.92679, 1.01721, -1.49506, 0.69198, -2.59534),
    (0.75808, 1.30412, 1.27935, 1.27716, 1.14726, 0.33339, 0.67997, 0.64071, 0.44814, 0.74081, 0.40186, -0.00804, 1.59174, 0.80331, 1.26463, 0.12827, -5.29616),
    (0.76063, 1.38933, 0.74096, 0.95631, 1.4242, -0.18587, 0.20125, 0.81095, 0.05557, 1.01311, -0.09418, 0.4881, 1.95546, 0.20501, 3.1295, 1.2406, -5.73734),
    (-0.41019, 0.97766, 0.72129, 1.4111, 1.29876, 0.03503, -0.11937, 0.91532, 2.81502, 0.66083, 0.66223, 2.54419, -0.62721, 0.67845, 0.63576, 0.63576, 3.261),
    (4.8066, 0.82976, -0.42016, 0.14717, 1.89298, 0.25979, 1.3859, 2.20096, 1.31316, -0.12784, 1.72514, 2.2954, 1.30244, 0.65255, -1.08446, 0.13513, -4.80437),
    (-0.29807, 1.73, 0.73491, 0.73385, 0.60386, 0.59396, 3.19626, 2.28455, 3.01851, 2.8358, -0.8594, 1.93312, -1.46471, 1.2144, 1.05733, 0.33638, -3.57816),
    (2.69108, 0.92542, 0.44656, 0.93617, 0.67891, 1.39757, 1.83711, 0.48779, 2.04382, 1.9909, 0.12164, 1.14671, 1.66863, -0.21027, 0.02656, 0.02656, -0.09163),
)


def worth(player):
    """O valor do jogador na régua, sem os limites. Só se compara dentro da mesma posição."""
    return sum(c * v for c, v in zip(RULE[player["position"]], player["skills"] + [1]))


def price(player):
    """A régua vai de 5 a 99; o preço é ela reduzida na mesma proporção, para o mais caro custar MAX_PRICE."""
    return round(max(5, min(99, worth(player))) * MAX_PRICE / 99)


def normal(name):
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]", "", text) or name.lower()


def person_keys(by_source, legends):
    """Marca em cada jogador a pessoa que ele é ("key"): um elenco não pode ter duas versões da mesma pessoa.

    Mesmo nome = mesma pessoa entre as ISOs, menos nos homônimos (vários "Silva"
    na mesma ISO, com habilidades bem diferentes): aí o mais caro fica com o nome
    e cada um dos outros é outra pessoa. Nas de lendas (legends), mesmo nome é sempre
    o mesmo jogador em épocas diferentes. O organizador corrige o que escapar (Homônimos)."""
    for source, players in by_source.items():
        groups = {}
        for player in sorted(players, key=lambda p: (-p["price"], p["attr"])):
            clusters = groups.setdefault(normal(player["name"]), [])
            for cluster in clusters:
                first = cluster[0]
                gap = sum(abs(a - b) for a, b in zip(first["skills"], player["skills"]))
                distance = FIT[first["position"]][player["position"]]
                if distance < 90 and (source in legends or gap <= (SAME_PERSON_NEAR if distance <= 3 else SAME_PERSON)):
                    cluster.append(player)
                    break
            else:
                clusters.append([player])
        for name, clusters in groups.items():
            for number, cluster in enumerate(clusters):
                for player in cluster:
                    player["key"] = name if not number else f"{name}#{source}{number + 1}"
    join_same_body([p for players in by_source.values() for p in players])


def join_same_body(players):
    """Mesmo nome, altura e pé, em posições próximas: é a mesma pessoa, mesmo com habilidades bem
    diferentes (a mesma ISO traz o jogador no clube e numa seleção de craques)."""
    def body_of(player):
        return tuple(body(bytes.fromhex(player["attr"])).values())
    names, moved = {}, {}
    for player in players:
        if player["key"] == normal(player["name"]):
            names.setdefault((player["key"], body_of(player)), []).append(player["position"])
    for player in players:
        name = normal(player["name"])
        near = names.get((name, body_of(player)), ())
        if player["key"] != name and any(FIT[player["position"]][position] <= 6 for position in near):
            moved[player["key"]] = name
    for player in players:
        player["key"] = moved.get(player["key"], player["key"])


def prepare(folder, assets):
    """O que o editor tira da ISO base: o mapa do uniforme e, se a STADIUM_ISO estiver na pasta, o estádio
    (o da base veio com defeito)."""
    from . import flags, kit
    folder, assets = Path(folder), Path(assets)
    base, europe = folder / BASE_ISO, folder / STADIUM_ISO
    if not base.exists():
        raise ValueError(f"Falta a ISO base em {folder}: {BASE_ISO}")
    assets.mkdir(parents=True, exist_ok=True)
    with Disc(base) as disc:
        partial = assets / (kit.MAP_FILE + ".part")
        partial.write_bytes(kit.browser_map(disc))
        partial.replace(assets / kit.MAP_FILE)
        size = disc.files[flags.STADIUM_BROKEN + ";1"][1]
    if europe.exists():
        with Disc(europe) as disc:
            stadium = disc.file(flags.STADIUM_BROKEN)
            if len(stadium) == size:
                (assets / "stadium.bin").write_bytes(stadium)


def _save(db, key, players):
    """Grava os jogadores de uma ISO. O que já existe mantém o número (e o dono); o que saiu da ISO deixa o
    mercado, mas continua com quem o tem."""
    db.execute("UPDATE editor_players SET gone = 1 WHERE source = ?", (key,))
    db.executemany("INSERT INTO editor_players (source, name, search, person_key, position, skills, attr, price, teams) "
                   "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (source, name, attr) "
                   "DO UPDATE SET price = CASE WHEN price_fixed THEN price ELSE excluded.price END, teams = excluded.teams, gone = 0",
                   [(key, p["name"], normal(p["name"]), p["key"], p["position"], json.dumps(p["skills"]), p["attr"], p["price"],
                     " · ".join(p["teams"])) for p in players])
    db.execute("UPDATE editor_sources SET status = 'ready', error = '', players = ?, updated_at = ? WHERE key = ?", (len(players), now(), key))


def import_source(db, source, path, known=""):
    """Põe no mercado do organizador os jogadores de uma ISO que ele enviou (source: a linha de
    editor_sources). known: ver origins.KNOWN. Devolve quantos são. O commit fica com quem chama."""
    players = read(path, known, source["legends"])
    if len(players) < MIN_PLAYERS:
        raise ValueError(f"só {len(players)} jogadores")
    by_source, legends = {}, {source["key"]} if source["legends"] else set()
    for row in db.execute("SELECT p.*, s.legends FROM editor_players p JOIN editor_sources s ON s.key = p.source "
                          "WHERE s.organizer_id = ? AND s.key != ? AND p.gone = 0", (source["organizer_id"], source["key"])):
        by_source.setdefault(row["source"], []).append(dict(row, skills=json.loads(row["skills"])))
        if row["legends"]:
            legends.add(row["source"])
    by_source[source["key"]] = players
    person_keys(by_source, legends)
    # Quem ficou de uma ISO excluída e é igual na nova é o mesmo jogador: continua com o dono dele.
    old = {(row["name"], row["attr"]): row["id"] for row in db.execute(
        "SELECT p.id, p.name, p.attr FROM editor_players p JOIN editor_sources s ON s.key = p.source "
        "WHERE s.organizer_id = ? AND s.status = 'removed' AND p.gone = 1", (source["organizer_id"],))}
    db.executemany("UPDATE OR IGNORE editor_players SET source = ? WHERE id = ?",
                   [(source["key"], old[p["name"], p["attr"]]) for p in players if (p["name"], p["attr"]) in old])
    _save(db, source["key"], players)
    return len(players)
