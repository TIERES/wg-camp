"""Banco da temporada: inscrição, mercado e o que o dono edita no time."""
import json
import re
import secrets
import sqlite3
from contextlib import contextmanager

from .. import wallet
from ..db import now
from . import catalog, flags, formation, kit
from .disc import MIN_KEEPERS, SLOTS
from .pixels import PngError, read_png

DDL = """
CREATE TABLE IF NOT EXISTS editor_players (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    name TEXT NOT NULL,
    search TEXT NOT NULL,
    person_key TEXT NOT NULL,
    position INTEGER NOT NULL,
    skills TEXT NOT NULL,
    attr TEXT NOT NULL,
    price INTEGER NOT NULL,
    teams TEXT NOT NULL DEFAULT '',
    UNIQUE (source, name, attr)
);
CREATE INDEX IF NOT EXISTS editor_players_person_idx ON editor_players (person_key);
CREATE TABLE IF NOT EXISTS editor_seasons (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    max_teams INTEGER NOT NULL,
    elite_percent INTEGER NOT NULL DEFAULT 10,
    bonus INTEGER NOT NULL DEFAULT 500,             -- W$ para quem participa pela primeira vez
    entry_fee INTEGER NOT NULL DEFAULT 0,           -- inscrição (W$) da segunda participação em diante
    renew_percent INTEGER NOT NULL DEFAULT 20,      -- renovação do contrato, sobre o preço de tabela
    discount_percent INTEGER NOT NULL DEFAULT 30,   -- venda de quem não renova, sobre o que foi pago
    quick_percent INTEGER NOT NULL DEFAULT 80,      -- venda rápida ao mercado, sobre o que foi pago
    renew_days INTEGER NOT NULL DEFAULT 7,          -- prazo da renovação, contado de created_at
    iso_status TEXT NOT NULL DEFAULT '',
    iso_percent INTEGER NOT NULL DEFAULT 0,
    iso_text TEXT NOT NULL DEFAULT '',
    iso_name TEXT NOT NULL DEFAULT '',
    iso_teams INTEGER NOT NULL DEFAULT 0,
    iso_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS editor_teams (
    id INTEGER PRIMARY KEY,
    season_id INTEGER NOT NULL REFERENCES editor_seasons(id) ON DELETE CASCADE,
    player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    abbr TEXT NOT NULL,
    flag BLOB,
    flag_design TEXT NOT NULL DEFAULT '',
    home BLOB,
    away BLOB,
    kit_design TEXT NOT NULL DEFAULT '',
    tactics TEXT NOT NULL DEFAULT '',
    fee_due INTEGER NOT NULL DEFAULT 0,             -- inscrição ainda não paga (centavos)
    fee_paid INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (season_id, player_id),
    UNIQUE (season_id, name),
    UNIQUE (season_id, abbr)
);
-- Um dono por versão do jogador (o Ronaldo de 94 e o de 2002 podem ter donos diferentes),
-- mas nunca duas versões da mesma pessoa no mesmo time.
CREATE TABLE IF NOT EXISTS editor_squad (
    season_id INTEGER NOT NULL REFERENCES editor_seasons(id) ON DELETE CASCADE,
    person_key TEXT NOT NULL,
    team_id INTEGER NOT NULL REFERENCES editor_teams(id) ON DELETE CASCADE,
    catalog_id INTEGER NOT NULL REFERENCES editor_players(id),
    bought_at TEXT NOT NULL,
    paid INTEGER NOT NULL,                          -- W$ que o dono pagou por ele
    pending INTEGER NOT NULL DEFAULT 0,             -- contrato da temporada anterior, a renovar (contracts.py)
    PRIMARY KEY (season_id, catalog_id),
    UNIQUE (team_id, person_key)
);
CREATE INDEX IF NOT EXISTS editor_squad_team_idx ON editor_squad (team_id);
-- Tudo o que cada time pagou e recebeu na temporada. O dinheiro é o da Carteira W$ (wallet_entries).
-- seller_id vazio = comprou do mercado; buyer_id vazio = vendeu ao mercado (venda rápida).
CREATE TABLE IF NOT EXISTS editor_deals (
    id INTEGER PRIMARY KEY,
    season_id INTEGER NOT NULL REFERENCES editor_seasons(id) ON DELETE CASCADE,
    catalog_id INTEGER NOT NULL REFERENCES editor_players(id),
    seller_id INTEGER REFERENCES editor_teams(id) ON DELETE SET NULL,
    buyer_id INTEGER REFERENCES editor_teams(id) ON DELETE SET NULL,
    cents INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('market', 'fixed', 'auction', 'renewal')),
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS editor_deals_season_idx ON editor_deals (season_id);
-- Jogadores à venda pelos times. value: preço fixo ou preço inicial do leilão.
CREATE TABLE IF NOT EXISTS editor_listings (
    id INTEGER PRIMARY KEY,
    season_id INTEGER NOT NULL REFERENCES editor_seasons(id) ON DELETE CASCADE,
    catalog_id INTEGER NOT NULL REFERENCES editor_players(id),
    seller_id INTEGER NOT NULL REFERENCES editor_teams(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('fixed', 'auction')),
    value INTEGER NOT NULL,
    top_id INTEGER REFERENCES editor_teams(id) ON DELETE SET NULL,
    top_bid INTEGER,
    bids INTEGER NOT NULL DEFAULT 0,
    ends_at TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (season_id, catalog_id)
);
-- Sorteios dos jogadores de alto nível e quem está liberado por eles.
CREATE TABLE IF NOT EXISTS editor_draws (
    id INTEGER PRIMARY KEY,
    season_id INTEGER NOT NULL REFERENCES editor_seasons(id) ON DELETE CASCADE,
    team_id INTEGER NOT NULL REFERENCES editor_teams(id) ON DELETE CASCADE,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS editor_releases (
    season_id INTEGER NOT NULL REFERENCES editor_seasons(id) ON DELETE CASCADE,
    catalog_id INTEGER NOT NULL REFERENCES editor_players(id),
    draw_id INTEGER NOT NULL REFERENCES editor_draws(id) ON DELETE CASCADE,
    PRIMARY KEY (season_id, catalog_id)
);
"""
# O que a administração ajusta em cada temporada: (coluna, nome na mensagem, menor, maior).
RULES = (("max_teams", "Vagas", 2, flags.MAX_TEAMS), ("elite_percent", "Alto nível (%)", 0, 50), ("bonus", "Ajuda da primeira participação (W$)", 0, 5000),
         ("entry_fee", "Inscrição (W$)", 0, 5000), ("renew_percent", "Taxa de renovação (%)", 0, 100),
         ("discount_percent", "Desconto na venda de quem não renova (%)", 0, 90), ("quick_percent", "Venda rápida (%)", 1, 100), ("renew_days", "Prazo da renovação (dias)", 1, 60))
NAME_RE = re.compile(r"^[A-Z0-9](?:[A-Z0-9 .\-]{0,10}[A-Z0-9.])?$")
ABBR_RE = re.compile(r"^[A-Z0-9]{3}$")
COLOR_RE = re.compile(r"^#[0-9a-f]{6}$")
DESIGN_MAX = 600_000
PNG_MAX = 400_000


class EditorError(ValueError):
    """Mensagem pronta para mostrar a quem está editando."""


@contextmanager
def exclusive(db):
    """Dois times mexendo no elenco ou no dinheiro juntos: um de cada vez."""
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def move(db, player_id, cents, kind, note, error="Saldo insuficiente."):
    """Lança na Carteira W$, dentro de exclusive(): quem evita a repetição é o estado do elenco, não a ref_key."""
    if not cents:
        return
    try:
        wallet.post(db, player_id, cents, kind, f"temporada:{secrets.token_hex(12)}", note=note)
    except wallet.InsufficientFunds as short:
        raise EditorError(error) from short


def drop_listings(db, where, args):
    """Apaga vendas abertas e devolve o dinheiro de quem liderava os leilões."""
    for row in db.execute("SELECT l.top_bid, t.player_id, p.name FROM editor_listings l JOIN editor_teams t ON t.id = l.top_id "
                          f"JOIN editor_players p ON p.id = l.catalog_id WHERE l.{where}", args).fetchall():
        move(db, row["player_id"], row["top_bid"] * 100, "temporada_devolucao", f"leilão cancelado: {row['name']}")
    db.execute(f"DELETE FROM editor_listings WHERE {where}", args)


def clean_name(name, abbr):
    name, abbr = " ".join((name or "").upper().split()), (abbr or "").strip().upper()
    if not NAME_RE.match(name):
        raise EditorError("Nome do time: até 12 letras sem acento ou números (também valem espaço, ponto e hífen).")
    if not ABBR_RE.match(abbr):
        raise EditorError("Sigla: 3 letras sem acento ou números.")
    return name, abbr


def season(db, season_id):
    return db.execute("SELECT * FROM editor_seasons WHERE id = ?", (season_id,)).fetchone()


def team_of(db, season_id, player_id):
    return db.execute("SELECT * FROM editor_teams WHERE season_id = ? AND player_id = ?", (season_id, player_id)).fetchone()


# listed: None, "fixed" ou "auction" (à venda, por asking). Quem está à venda não joga.
_SQUAD = ("SELECT p.*, s.team_id, s.bought_at, s.paid, s.pending, l.kind AS listed, COALESCE(l.top_bid, l.value) AS asking "
          "FROM editor_squad s JOIN editor_players p ON p.id = s.catalog_id "
          "LEFT JOIN editor_listings l ON l.season_id = s.season_id AND l.catalog_id = s.catalog_id ")


def squad(db, team_id):
    return db.execute(_SQUAD + "WHERE s.team_id = ? ORDER BY p.position, p.price DESC, p.name", (team_id,)).fetchall()


def active(players):
    """Quem pode ser escalado: todos menos os que estão à venda."""
    return [p for p in players if not p["listed"]]


def summary(db, team, players):
    """O que falta para o time entrar na ISO e o dinheiro do dono. count conta todo o elenco; signed, só
    quem tem contrato e não está à venda. leading: leilões em que o maior lance é dele (o valor já saiu da carteira: reserved)."""
    signed = [p for p in active(players) if not p["pending"]]
    spent = db.execute("SELECT COALESCE(SUM(CASE WHEN buyer_id = ? THEN cents ELSE -cents END), 0) FROM editor_deals "
                       "WHERE season_id = ? AND (buyer_id = ? OR seller_id = ?)",
                       (team["id"], team["season_id"], team["id"], team["id"])).fetchone()[0]
    leads = db.execute("SELECT l.top_bid, p.position FROM editor_listings l JOIN editor_players p ON p.id = l.catalog_id "
                       "WHERE l.season_id = ? AND l.top_id = ?", (team["season_id"], team["id"])).fetchall()
    cents = wallet.balance(db, team["player_id"])
    signed_keepers = sum(p["position"] == 0 for p in signed)
    steps = {"squad": len(signed) >= SLOTS and signed_keepers >= MIN_KEEPERS, "flag": bool(team["flag"]),
             "kits": bool(team["home"] and team["away"])}
    return {"count": len(players), "keepers": sum(p["position"] == 0 for p in players), "signed": len(signed),
            "signed_keepers": signed_keepers, "selling": len(players) - len(active(players)),
            "pending": sum(p["pending"] for p in players), "spent": spent, "reserved": sum(row["top_bid"] for row in leads),
            "wallet": cents, "left": max(cents, 0) // 100,      # os preços são W$ inteiros
            "leading": len(leads), "leading_keepers": sum(row["position"] == 0 for row in leads), "steps": steps,
            "ready": all(steps.values()) and not team["fee_due"]}


def editable(db, season_id):
    row = season(db, season_id)
    if not row or row["status"] != "open":
        raise EditorError("As edições desta temporada estão encerradas.")
    return row


def _taken(db, season_id, name, abbr, team_id=0):
    row = db.execute("SELECT name FROM editor_teams WHERE season_id = ? AND id != ? AND (name = ? OR abbr = ?)",
                     (season_id, team_id, name, abbr)).fetchone()
    if row:
        raise EditorError("Já existe um time com esse nome." if row["name"] == name else "Já existe um time com essa sigla.")


def joined_before(db, player_id):
    """Já participou de alguma temporada? (ou já ganhou a ajuda, mesmo que o time tenha sido removido)"""
    return bool(db.execute("SELECT 1 FROM editor_teams WHERE player_id = ? UNION ALL SELECT 1 FROM wallet_entries WHERE ref_key = ?",
                           (player_id, f"temporada:bonus:{player_id}")).fetchone())


def join(db, season_id, player_id, name, abbr):
    """Na primeira participação, em vez de pagar, a pessoa ganha a ajuda. Devolve o que ganhou, em centavos."""
    name, abbr = clean_name(name, abbr)
    with exclusive(db):
        row = editable(db, season_id)
        if team_of(db, season_id, player_id):
            raise EditorError("Você já está inscrito nesta temporada.")
        if db.execute("SELECT COUNT(*) FROM editor_teams WHERE season_id = ?", (season_id,)).fetchone()[0] >= row["max_teams"]:
            raise EditorError("Todas as vagas desta temporada já foram preenchidas.")
        _taken(db, season_id, name, abbr)
        wallet.ensure_wallet(db, player_id)
        first, fee = not joined_before(db, player_id), row["entry_fee"] * 100
        if first and row["bonus"]:
            wallet.post(db, player_id, row["bonus"] * 100, "temporada_bonus", f"temporada:bonus:{player_id}", note=row["name"])
        elif not first:
            move(db, player_id, -fee, "temporada_inscricao", row["name"], f"Saldo insuficiente: a inscrição custa {wallet.format_cents(fee)}.")
        db.execute("INSERT INTO editor_teams (season_id, player_id, name, abbr, fee_paid, created_at, updated_at) "
                   "VALUES (?, ?, ?, ?, ?, ?, ?)", (season_id, player_id, name, abbr, 0 if first else fee, now(), now()))
        return row["bonus"] * 100 if first else 0


def pay_fee(db, team):
    """A inscrição do time que veio da temporada anterior."""
    with exclusive(db):
        row = editable(db, team["season_id"])
        due = db.execute("SELECT fee_due FROM editor_teams WHERE id = ?", (team["id"],)).fetchone()[0]
        if not due:
            raise EditorError("A inscrição já está paga.")
        move(db, team["player_id"], -due, "temporada_inscricao", row["name"], f"Saldo insuficiente: a inscrição custa {wallet.format_cents(due)}.")
        db.execute("UPDATE editor_teams SET fee_due = 0, fee_paid = ?, updated_at = ? WHERE id = ?", (due, now(), team["id"]))


def rename(db, team, name, abbr):
    name, abbr = clean_name(name, abbr)
    editable(db, team["season_id"])
    _taken(db, team["season_id"], name, abbr, team["id"])
    db.execute("UPDATE editor_teams SET name = ?, abbr = ?, updated_at = ? WHERE id = ?", (name, abbr, now(), team["id"]))
    db.commit()


def _png(upload, size, what):
    data = upload.read(PNG_MAX + 1) if upload else b""
    if not data or len(data) > PNG_MAX:
        raise EditorError(f"{what}: imagem não recebida. Recarregue a página e salve de novo.")
    try:
        read_png(data, size)
    except PngError as error:
        raise EditorError(f"{what}: {error}") from error
    return data


def _design(text):
    """O que a pessoa escolheu na tela, para reabrir igual. O servidor não desenha a partir disto."""
    if len(text or "") > DESIGN_MAX:
        raise EditorError("As imagens escolhidas são grandes demais.")
    try:
        value = json.loads(text or "")
    except ValueError as error:
        raise EditorError("Formulário inválido. Recarregue a página e salve de novo.") from error
    if not isinstance(value, dict):
        raise EditorError("Formulário inválido. Recarregue a página e salve de novo.")
    return value


def save_flag(db, team, upload, design):
    editable(db, team["season_id"])
    value, data = _design(design), _png(upload, flags.SHEET, "Bandeira")
    db.execute("UPDATE editor_teams SET flag = ?, flag_design = ?, updated_at = ? WHERE id = ?",
               (data, json.dumps(value), now(), team["id"]))
    db.commit()


def save_kits(db, team, home, away, design):
    editable(db, team["season_id"])
    value = _design(design)
    for side in ("home", "away"):
        if not isinstance(value.get(side), dict) or not COLOR_RE.match(str(value[side].get("number", ""))):
            raise EditorError("Escolha a cor do número dos dois uniformes.")
    home, away = _png(home, kit.SIZE, "Uniforme 1"), _png(away, kit.SIZE, "Uniforme 2")
    db.execute("UPDATE editor_teams SET home = ?, away = ?, kit_design = ?, updated_at = ? WHERE id = ?",
               (home, away, json.dumps(value), now(), team["id"]))
    db.commit()


def roster(rows):
    return [dict(row, skills=json.loads(row["skills"]), **catalog.body(bytes.fromhex(row["attr"]))) for row in rows]


def save_tactics(db, team, text, part):
    """part: "formacao" ou "estrategia" - cada página grava só a sua metade."""
    editable(db, team["season_id"])
    saved, players = formation.load(team["tactics"]) or {}, roster(active(squad(db, team["id"])))
    try:
        if part == "formacao":
            value = formation.clean(_design(text), players)
        else:
            if not formation.ready(players):
                raise formation.FormationError("Tenha pelo menos 11 jogadores que não estejam à venda, um deles goleiro.")
            value = formation.clean_plan(_design(text), formation.resolve(saved, players)["lineup"][:11])
    except formation.FormationError as error:
        raise EditorError(str(error)) from error
    db.execute("UPDATE editor_teams SET tactics = ?, updated_at = ? WHERE id = ?", (json.dumps({**saved, **value}), now(), team["id"]))
    db.commit()


def teams(db, season_id):
    """[(time, dono, resumo, elenco)] na ordem de inscrição (a mesma do Match Mode)."""
    rosters = {}
    for player in db.execute(_SQUAD + "WHERE s.season_id = ? ORDER BY p.price DESC", (season_id,)):
        rosters.setdefault(player["team_id"], []).append(player)
    return [(team, summary(db, team, rosters.get(team["id"], [])), rosters.get(team["id"], []))
            for team in db.execute("SELECT t.*, p.username AS owner FROM editor_teams t JOIN players p ON p.id = t.player_id "
                                   "WHERE t.season_id = ? ORDER BY t.id", (season_id,))]


def for_build(db, season_id):
    """Os times completos, no formato de build.build()."""
    def color(value):
        return tuple(int(value[i:i + 2], 16) for i in (1, 3, 5))
    out = []
    for team, info, players in teams(db, season_id):
        if info["ready"]:
            tactics = formation.resolve(formation.load(team["tactics"]), roster(p for p in active(players) if not p["pending"]))
            tactics.update({key: tactics[key][:SLOTS] for key in ("lineup", "numbers")})      # os outros ficam fora da ISO
            design = json.loads(team["kit_design"])
            out.append({"name": team["name"], "abbr": team["abbr"], "flag": team["flag"], "home": team["home"],
                        "away": team["away"], "home_number": color(design["home"]["number"]),
                        "away_number": color(design["away"]["number"]),
                        "tactics": tactics})
    return out


def _rules(values):
    """Os ajustes conferidos, na ordem de RULES."""
    for key, label, low, high in RULES:
        if values.get(key) is None or not low <= values[key] <= high:
            raise EditorError(f"{label}: de {low} a {high}.")
    return [values[key] for key, *_rest in RULES]


def create_season(db, name, max_teams):
    """Abre a temporada com os ajustes e os times da anterior, que assim fica finalizada: os elencos vêm
    com os contratos a renovar. Devolve (id, times trazidos)."""
    from . import contracts
    name = " ".join((name or "").split())
    if not 3 <= len(name) <= 60:
        raise EditorError("Nome da temporada: de 3 a 60 letras.")
    with exclusive(db):
        if db.execute("SELECT 1 FROM editor_seasons WHERE status = 'open'").fetchone():
            raise EditorError("Encerre a temporada aberta antes de criar outra.")
        old = db.execute("SELECT * FROM editor_seasons ORDER BY id DESC LIMIT 1").fetchone()
        done = db.execute("INSERT INTO editor_seasons (name, max_teams, created_at, updated_at) VALUES (?, ?, ?, ?)",
                          (name, max_teams or 0, now(), now())).lastrowid
        values = dict(old or season(db, done), max_teams=max_teams)
        db.execute(f"UPDATE editor_seasons SET {', '.join(f'{key} = ?' for key, *_rest in RULES)} WHERE id = ?", (*_rules(values), done))
        count = db.execute("SELECT COUNT(*) FROM editor_teams WHERE season_id = ?", (old["id"],)).fetchone()[0] if old else 0
        if count > max_teams:
            raise EditorError(f"A temporada anterior tem {count} times: abra pelo menos {count} vagas.")
        if old:
            contracts.carry(db, old["id"], done, not values["renew_percent"])
        return done, count


def update_season(db, season_id, status, **values):
    """values: os ajustes de RULES. Encerrar as edições cancela as vendas e os leilões que ainda não
    terminaram, e solta quem ficou sem renovar."""
    from . import contracts
    if status not in ("open", "closed"):
        raise EditorError("Situação inválida.")
    with exclusive(db):
        current = season(db, season_id)
        if not current:
            raise EditorError("Temporada não encontrada.")
        rules = _rules({**dict(current), **values})
        if status == "open" and db.execute("SELECT 1 FROM editor_seasons WHERE id > ? OR (status = 'open' AND id != ?)", (season_id, season_id)).fetchone():
            raise EditorError("Já existe uma temporada mais nova: esta não pode ser reaberta.")
        count = db.execute("SELECT COUNT(*) FROM editor_teams WHERE season_id = ?", (season_id,)).fetchone()[0]
        if count > rules[0]:
            raise EditorError(f"Já há {count} times inscritos.")
        db.execute(f"UPDATE editor_seasons SET {', '.join(f'{key} = ?' for key, *_rest in RULES)}, status = ?, updated_at = ? WHERE id = ?",
                   (*rules, status, now(), season_id))
        if status == "closed":
            contracts.close(db, season_id)


def remove_team(db, season_id, team_id):
    """O elenco volta para o mercado e o dono recebe de volta o que gastou nesta temporada. O leilão em
    que o maior lance era dele recomeça do preço inicial."""
    with exclusive(db):
        team = db.execute("SELECT * FROM editor_teams WHERE id = ? AND season_id = ?", (team_id, season_id)).fetchone()
        if not team:
            return 0
        info = summary(db, team, squad(db, team_id))
        back = max(info["spent"], 0) + team["fee_paid"] + info["reserved"] * 100
        move(db, team["player_id"], back, "temporada_devolucao", f"time removido: {team['name']}")
        db.execute("UPDATE editor_listings SET top_id = NULL, top_bid = NULL, bids = 0, ends_at = NULL WHERE season_id = ? AND top_id = ?",
                   (season_id, team_id))
        drop_listings(db, "seller_id = ?", (team_id,))
        return db.execute("DELETE FROM editor_teams WHERE id = ?", (team_id,)).rowcount


def separate(db, catalog_id):
    """O jogador passa a ser outra pessoa (homônimo)."""
    player = db.execute("SELECT * FROM editor_players WHERE id = ?", (catalog_id,)).fetchone()
    if not player:
        raise EditorError("Jogador não encontrado.")
    _rekey(db, player, f"{player['search']}#{player['id']}")


def unite(db, catalog_id):
    """O jogador volta a ser a pessoa que leva o nome."""
    player = db.execute("SELECT * FROM editor_players WHERE id = ?", (catalog_id,)).fetchone()
    if not player:
        raise EditorError("Jogador não encontrado.")
    _rekey(db, player, player["search"])


def _rekey(db, player, key):
    try:
        db.execute("UPDATE editor_players SET person_key = ? WHERE id = ?", (key, player["id"]))
        db.execute("UPDATE editor_squad SET person_key = ? WHERE catalog_id = ?", (key, player["id"]))
        # O leilão que o time está ganhando também conta: na entrega, seriam duas versões no elenco.
        if db.execute("SELECT 1 FROM (SELECT team_id, person_key FROM editor_squad UNION ALL SELECT l.top_id, p.person_key "
                      "FROM editor_listings l JOIN editor_players p ON p.id = l.catalog_id WHERE l.top_id IS NOT NULL) "
                      "WHERE person_key = ? GROUP BY team_id HAVING COUNT(*) > 1", (key,)).fetchone():
            raise sqlite3.IntegrityError("duas versões no mesmo time")
        db.commit()
    except sqlite3.IntegrityError as error:
        db.rollback()
        raise EditorError(f"{player['name']}: um time já tem duas dessas versões (ou está ganhando o leilão de uma delas). "
                          "Ele precisa vender uma antes.") from error
