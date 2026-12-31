"""Catálogo de jogadores: lido das ISOs de origem (uma vez, pela administração)."""
import json
import re
import unicodedata
from pathlib import Path

from . import origins
from .disc import NAMES_BASE, SKILLS_BASE, SLOTS, Disc, name_offset, price_raw, skills_offset

BASE_ISO = "WE2002 - WE Camp.bin"
# chave -> (nome no site, arquivo)
SOURCES = {
    "lendas": ("Lendas", "Lendas.bin"),
    "europa": ("Europa", "EU27.bin"),
    "brasil": ("Brasil", "Brasileirao 2026.bin"),
}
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
SKILL_BASE = 12              # o jogo mostra de 12 a 19
EXCLUSIVE = 462              # jogadores que só existem nos clubes
# Quanto custa escalar a posição da coluna no lugar da linha (GK, CB, SB, DH, SH, OH, CF, WG).
FIT = ((0, 90, 90, 90, 90, 90, 90, 90),
        (90, 0, 2, 3, 6, 7, 8, 8), (90, 2, 0, 3, 3, 6, 8, 5), (90, 2, 3, 0, 3, 3, 7, 6),
        (90, 6, 2, 3, 0, 2, 5, 1), (90, 7, 6, 2, 2, 0, 3, 3), (90, 8, 8, 7, 5, 3, 0, 2), (90, 8, 5, 6, 1, 3, 2, 0))
# Diferença somada das 16 habilidades até onde o homônimo é o mesmo jogador (dois ao acaso da
# mesma posição: 15); com posições vizinhas, a folga é maior.
SAME_PERSON, SAME_PERSON_NEAR = 7, 12


def skills(attr):
    value = int.from_bytes(attr, "little")
    return [value >> (byte * 8 + shift) & 7 for byte, shift in _BITS]


def body(attr):
    """{height (cm), foot (índice de FEET)} dos 12 bytes do jogador."""
    value = int.from_bytes(attr, "little")
    return {"height": (value >> 20 & 63) + 148, "foot": min(value >> 94 & 3, 2)}


def read(path, source):
    """[{name, attr (hex), position, skills, cost, teams}] sem repetidos nem vagas vazias. teams: os times
    em que essa mesma versão aparece."""
    seen = {}
    with Disc(path) as disc:
        spots = [(disc.linear(NAMES_BASE, name_offset(t, i), 10), disc.linear(SKILLS_BASE, skills_offset(t, i), 12),
                  None if t in (54, 55) else disc.m[price_raw(t, i)], (t, i)) for t in range(63) for i in range(SLOTS)]
        spots += [(disc.linear(SKILLS_BASE, 0x1808 + n * 10, 10), disc.linear(SKILLS_BASE, 0x2B908 + n * 12, 12),
                   disc.m[0x2ED648 + n], n) for n in range(EXCLUSIVE)]
        teams = origins.places(disc, source)
    for raw, attr, cost, spot in spots:
        name = raw.split(b"\0")[0].decode("latin-1").strip()
        if (not name or not name.isprintable() or name.lower().startswith("no usar") or not any(attr)):
            continue
        player = seen.setdefault((name, attr), {"name": name, "attr": attr.hex(), "position": attr[0] & 7,
                                                "skills": skills(attr), "cost": cost, "teams": []})
        player["teams"] += [team for team in teams.get(spot, ()) if team not in player["teams"]]
    return list(seen.values())


def _solve(matrix, values):
    rows, n = [list(r) + [v] for r, v in zip(matrix, values)], len(values)
    for i in range(n):
        pivot = max(range(i, n), key=lambda r: abs(rows[r][i]))
        rows[i], rows[pivot] = rows[pivot], rows[i]
        for r in range(n):
            if r != i:
                factor = rows[r][i] / rows[i][i]
                rows[r] = [a - factor * b for a, b in zip(rows[r], rows[i])]
    return [rows[i][n] / rows[i][i] for i in range(n)]


def price_rule(players):
    """Uma régua só para as três ISOs: por posição, a reta que melhor explica o
    preço que a ISO "Europa" dá a partir das 16 habilidades."""
    rule = {}
    for position in range(8):
        chosen = [p for p in players if p["position"] == position and p["cost"] is not None]
        rows, costs = [p["skills"] + [1] for p in chosen], [p["cost"] for p in chosen]
        matrix = [[sum(r[i] * r[j] for r in rows) + (1e-3 if i == j else 0) for j in range(17)] for i in range(17)]
        rule[position] = _solve(matrix, [sum(r[i] * c for r, c in zip(rows, costs)) for i in range(17)])

    def price(player):
        value = sum(c * v for c, v in zip(rule[player["position"]], player["skills"] + [1]))
        return max(5, min(99, round(value)))
    return price


def normal(name):
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]", "", text) or name.lower()


def person_keys(by_source):
    """Marca em cada jogador a pessoa que ele é ("key"): um elenco não pode ter duas versões da mesma pessoa.

    Mesmo nome = mesma pessoa entre as ISOs, menos nos homônimos (vários "Silva"
    na mesma ISO, com habilidades bem diferentes): aí o mais caro fica com o nome
    e cada um dos outros é outra pessoa. Na das Lendas, mesmo nome é sempre o
    mesmo jogador em épocas diferentes. A administração corrige o que escapar."""
    for source, players in by_source.items():
        groups = {}
        for player in sorted(players, key=lambda p: (-p["price"], p["attr"])):
            clusters = groups.setdefault(normal(player["name"]), [])
            for cluster in clusters:
                first = cluster[0]
                gap = sum(abs(a - b) for a, b in zip(first["skills"], player["skills"]))
                distance = FIT[first["position"]][player["position"]]
                if distance < 90 and (source == "lendas" or gap <= (SAME_PERSON_NEAR if distance <= 3 else SAME_PERSON)):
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


def import_all(db, folder, assets, echo=lambda text: None):
    """Lê as ISOs da pasta e grava o catálogo e o que o editor tira da ISO base.
    Pode repetir: o jogador que já existe mantém o número (e o dono)."""
    from . import flags, kit
    folder, assets = Path(folder), Path(assets)
    paths = {key: folder / name for key, (_label, name) in SOURCES.items()}
    base = folder / BASE_ISO
    missing = [p.name for p in (base, *paths.values()) if not p.exists()]
    if missing:
        raise ValueError("Faltam ISOs em " + str(folder) + ": " + ", ".join(missing))
    assets.mkdir(parents=True, exist_ok=True)
    with Disc(base) as disc:
        (assets / "kit-map.bin").write_bytes(kit.browser_map(disc))
        size = disc.files[flags.STADIUM_BROKEN + ";1"][1]
    with Disc(paths["europa"]) as disc:
        stadium = disc.file(flags.STADIUM_BROKEN)
        if len(stadium) == size:
            (assets / "stadium.bin").write_bytes(stadium)
    by_source = {}
    for key, path in paths.items():
        by_source[key] = read(path, key)
        echo(f"{SOURCES[key][0]}: {len(by_source[key])} jogadores")
    price = price_rule(by_source["europa"])
    for players in by_source.values():
        for player in players:
            player["price"] = price(player)
    person_keys(by_source)
    for key, players in by_source.items():
        for p in players:
            db.execute("INSERT INTO editor_players (source, name, search, person_key, position, skills, attr, price, teams) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (source, name, attr) "
                       "DO UPDATE SET price = excluded.price, teams = excluded.teams",
                       (key, p["name"], normal(p["name"]), p["key"], p["position"], json.dumps(p["skills"]), p["attr"], p["price"],
                        " · ".join(p["teams"])))
    db.commit()
    return {key: len(players) for key, players in by_source.items()}
