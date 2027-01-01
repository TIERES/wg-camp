"""Base de times dos torneios (clubes, seleções e times criados pelo admin).

A base inicial vem de teams_seed.json (gerado a partir do football-logos.cc,
Arena17 e flag-icons - ver "source" no arquivo) e é carregada por seed_teams() no
migrate_db/init_db: só insere o que falta, então nomes e escudos editados
pelo admin não são sobrescritos.

teams.logo:  "base:<caminho>"  -> app/static/teams/<caminho>
             "upload:<arquivo>" -> TEAM_LOGOS_DIR (enviado pelo admin)
teams.flag:  arquivo em app/static/flags (só seleções). Seleção aparece sempre
             com a bandeira; escudo de federação só nas 3 sem bandeira no
             flag-icons (Catalunha, Curdistão, Zanzibar)
"""
import base64
import hashlib
import json
import re
import unicodedata
from pathlib import Path

from ..db import now

SEED_PATH = Path(__file__).with_name("teams_seed.json")
SEED_SETTING = "teams_seed_version"

TEAM_MODES = {
    "free": "Livre: cada jogador digita o nome do seu time",
    # Sem time fixo: cada um escolhe o time no próprio jogo, a cada partida. Os pontos
    # ficam com o jogador; o time usado em cada jogo fica no jogo (tournament_matches
    # home_team_name/away_team_name - store.set_match_teams).
    "round": "Livre: um time diferente a cada rodada",
    "choose": "Lista: cada jogador escolhe um time da lista",
    "draw": "Lista: os times são sorteados entre os jogadores",
}
KINDS = {"club": "Clube", "national": "Seleção", "custom": "Fictício"}


def seed_teams(db):
    """Carrega a base inicial (idempotente; só roda quando o arquivo muda)."""
    data = SEED_PATH.read_bytes()
    version = hashlib.sha1(data).hexdigest()[:12]
    row = db.execute("SELECT value FROM site_settings WHERE key = ?", (SEED_SETTING,)).fetchone()
    if row and row["value"] == version:
        return False
    seed = json.loads(data.decode("utf-8"))
    stamp = now()
    for team in seed["teams"]:
        db.execute(
            "INSERT OR IGNORE INTO teams (name, kind, country, logo, flag, source_key, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (team["name"], team["kind"], team.get("country") or "", _base_logo(team), team.get("flag"),
             team["key"], stamp, stamp))
    for seq, group in enumerate(seed["groups"]):
        db.execute("INSERT OR IGNORE INTO team_groups (slug, name, seq, created_at) VALUES (?, ?, ?, ?)",
                   (group["slug"], group["name"], seq, stamp))
        # Atualiza o rótulo e a posição do catálogo, sem apagar membros antigos.
        db.execute("UPDATE team_groups SET name = ?, seq = ? WHERE slug = ?",
                   (group["name"], seq, group["slug"]))
        group_id = db.execute("SELECT id FROM team_groups WHERE slug = ?", (group["slug"],)).fetchone()[0]
        for key in group["teams"]:
            db.execute("INSERT OR IGNORE INTO team_group_members (group_id, team_id) "
                       "SELECT ?, id FROM teams WHERE source_key = ?", (group_id, key))
    _merge_old_groups(db, seed)
    _fix_national_duplicates(db, seed, stamp)
    # Escudos de federação saíram da base (seleção = bandeira): limpa os que o banco ainda aponta.
    db.execute("UPDATE teams SET logo = NULL, updated_at = ? WHERE kind = 'national' AND flag IS NOT NULL "
               "AND logo LIKE 'base:national/%'", (stamp,))
    db.execute("INSERT OR REPLACE INTO site_settings (key, value, updated_at) VALUES (?, ?, ?)",
               (SEED_SETTING, version, stamp))
    return True


def _merge_old_groups(db, seed):
    """Os times da base são agrupados por país, sem separar 1ª e 2ª divisão (que
    mudam a cada ano: os times novos, como os que sobem da 3ª, entram no grupo do
    país). Os grupos por divisão de antes (Brasileirão Série A e B, Premier League
    e Championship...) estão em merged_groups (slug antigo -> o do país): os times
    deles - os da base e os que a administração pôs neles - passam para o grupo
    do país, e o antigo sai. Listas históricas (MLS 2000, "historic") ficam à parte."""
    for old, new in (seed.get("merged_groups") or {}).items():
        source = db.execute("SELECT id FROM team_groups WHERE slug = ?", (old,)).fetchone()
        target = db.execute("SELECT id FROM team_groups WHERE slug = ?", (new,)).fetchone()
        if source is None or target is None:
            continue
        db.execute("INSERT OR IGNORE INTO team_group_members (group_id, team_id) "
                   "SELECT ?, team_id FROM team_group_members WHERE group_id = ?", (target["id"], source["id"]))
        db.execute("DELETE FROM team_group_members WHERE group_id = ?", (source["id"],))
        db.execute("DELETE FROM team_groups WHERE id = ?", (source["id"],))


def _base_logo(team):
    return "base:" + team["logo"] if team.get("logo") else None


def _fix_national_duplicates(db, seed, stamp):
    """A primeira base trazia 6 seleções sul-americanas também como clube da liga
    do país (mesmo source_key, nome em inglês, sem bandeira): o banco ficou com o
    "clube" e o time aparecia em dois grupos. Corrige o time (mantém o id, então
    os torneios que já o usam continuam certos) e o tira dos grupos da base que
    não o listam mais."""
    slugs = [g["slug"] for g in seed["groups"]]
    for team in seed["teams"]:
        if team["kind"] != "national":
            continue
        db.execute("UPDATE teams SET name = ?, kind = 'national', country = ?, logo = ?, flag = ?, updated_at = ? "
                   "WHERE source_key = ? AND kind = 'club' AND logo LIKE 'base:%'",
                   (team["name"], team.get("country") or "", _base_logo(team), team.get("flag"), stamp,
                    team["key"]))
        others = [s for s, g in zip(slugs, seed["groups"]) if team["key"] not in g["teams"]]
        if others:
            db.execute(f"DELETE FROM team_group_members WHERE team_id IN (SELECT id FROM teams WHERE source_key = ?) "
                       f"AND group_id IN (SELECT id FROM team_groups WHERE slug IN ({','.join('?' * len(others))}))",
                       [team["key"]] + others)


def plain_name(value):
    """Nome para comparar sem acentos, maiúsculas nem espaços repetidos."""
    return " ".join(unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode().casefold().split())


def find_by_name(db, name):
    """Time ativo da base com esse nome (ignorando acentos/maiúsculas), ou None."""
    wanted = plain_name(name)
    if not wanted:
        return None
    return next((row for row in db.execute("SELECT * FROM teams WHERE is_active = 1 ORDER BY id")
                 if plain_name(row["name"]) == wanted), None)


# Seleções pelo nome que os jogos antigos (WE3, WE4, WE2000, WE2001 - quase sem patch)
# mostram: além do nome da base (português) e do nome em inglês do source_key
# ("united-arab-emirates/..."), os apelidos dos jogos e em espanhol -> o source_key.
NATIONAL_ALIASES = {
    "holland": "netherlands", "the netherlands": "netherlands",
    "korea": "south-korea", "korea rep": "south-korea", "korea republic": "south-korea", "s korea": "south-korea",
    "rep of korea": "south-korea", "republic of korea": "south-korea", "corea": "south-korea",
    "corea del sur": "south-korea", "n korea": "north-korea", "korea dpr": "north-korea", "dpr korea": "north-korea",
    "corea del norte": "north-korea",
    "ireland": "republic-of-ireland", "rep of ireland": "republic-of-ireland", "eire": "republic-of-ireland",
    "n ireland": "northern-ireland",
    "united states": "usa", "united states of america": "usa", "us": "usa", "america": "usa", "eeuu": "usa",
    "united arab emirates": "uae", "emirates": "uae", "u a e": "uae",
    "ivory coast": "cote-d-ivoire", "cote divoire": "cote-d-ivoire", "costa de marfil": "cote-d-ivoire",
    "czech": "czech-republic", "czech rep": "czech-republic", "czechia": "czech-republic",
    "bosnia": "bosnia-and-herzegovina", "macedonia": "north-macedonia", "fyr macedonia": "north-macedonia",
    "trinidad": "trinidad-and-tobago", "s africa": "south-africa", "sudafrica": "south-africa",
    "china pr": "china", "pr china": "china", "saudi": "saudi-arabia", "arabia saudi": "saudi-arabia",
    "alemania": "germany", "japon": "japan", "francia": "france", "espana": "spain", "suiza": "switzerland",
    "gales": "wales", "camerun": "cameroon", "marruecos": "morocco", "rumania": "romania", "rusia": "russia",
    "belgique": "belgium", "deutschland": "germany", "nippon": "japan", "brasil": "brazil",
    "turkiye": "turkey", "cape verde": "cabo-verde", "dr congo": "congo-dr", "fiji island": "fiji", "new zeland": "new-zealand",
    "caledonia": "new-caledonia", "papua n gui": "papua-new-guinea", "saud arabia": "saudi-arabia", "southafrica": "south-africa",
}
_TRUNCATED_MIN = 10  # nome cortado pelo jogo ("United Arab Emir"): vale o começo, se só uma seleção bater


def national_keys(db):
    """{nome comparável: linha da seleção} - o da base, o do source_key e os apelidos."""
    rows = db.execute("SELECT * FROM teams WHERE kind = 'national' AND is_active = 1 ORDER BY id").fetchall()
    by_slug, keys = {}, {}
    for row in rows:
        slug = (row["source_key"] or "").split("/")[0]
        if slug:
            by_slug.setdefault(slug, row)
            english = slug.replace("-", " ")
            for key in (english, english.replace(" and ", " ")):
                keys.setdefault(key, row)
        keys.setdefault(plain_name(row["name"]), row)
    for alias, slug in NATIONAL_ALIASES.items():
        if slug in by_slug:
            keys.setdefault(alias, by_slug[slug])
    return keys


def find_national(db, name, keys=None):
    """A seleção da base com o nome que o jogo mostra (português, inglês, espanhol ou
    apelido; sem acentos, maiúsculas e pontuação), ou None. Nome cortado pelo jogo
    (a partir de _TRUNCATED_MIN letras) vale pelo começo, quando só uma seleção bate.
    keys: national_keys, para quem procura vários nomes de uma vez."""
    wanted = " ".join(re.sub(r"[^a-z0-9 ]", " ", plain_name(name)).split())
    if len(wanted) < 2:
        return None
    keys = keys or national_keys(db)
    if wanted in keys:
        return keys[wanted]
    if len(wanted) >= _TRUNCATED_MIN:
        found = {row["id"]: row for key, row in keys.items() if key.startswith(wanted)}
        if len(found) == 1:
            return next(iter(found.values()))
    return None


_COLORS = ("#2563eb", "#dc2626", "#16a34a", "#9333ea", "#ea580c", "#0891b2", "#be185d", "#ca8a04", "#4f46e5",
           "#059669")


def generated_badge(name):
    """Escudo genérico (SVG em data URI) com as iniciais, para time sem imagem."""
    words = [w for w in (name or "?").replace("-", " ").split() if w[:1].isalnum()]
    initials = ("".join(w[0] for w in words[:3]) if len(words) > 1 else (name or "?")[:3]).upper()
    color = _COLORS[int(hashlib.md5((name or "").encode("utf-8")).hexdigest(), 16) % len(_COLORS)]
    size = 30 if len(initials) <= 2 else 24
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
           f'<path d="M50 4 L90 16 V48 C90 74 72 89 50 97 C28 89 10 74 10 48 V16 Z" fill="{color}" '
           f'stroke="#fff" stroke-width="5"/><text x="50" y="60" font-family="Arial,sans-serif" font-weight="700" '
           f'font-size="{size}" fill="#fff" text-anchor="middle">{_xml(initials)}</text></svg>')
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode("ascii")


def _xml(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
