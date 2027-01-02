"""Banco da temporada: inscrição, mercado e o que o dono edita no time."""
import json
import re
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from .. import wallet
from ..db import now
from ..tournament.store import are_friends
from . import catalog, flags, formation, kit, starters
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
    price_fixed INTEGER NOT NULL DEFAULT 0,         -- corrigido pelo organizador (set_price): ler a ISO de novo não muda
    teams TEXT NOT NULL DEFAULT '',
    gone INTEGER NOT NULL DEFAULT 0,                -- saiu das ISOs: só continua com quem o tem
    UNIQUE (source, name, attr)
);
-- As ISOs de mercado (market.py): de onde vêm os jogadores. O arquivo fica em EDITOR_DIR/mercado até o broadcaster escolhido guardá-lo.
CREATE TABLE IF NOT EXISTS editor_sources (
    key TEXT PRIMARY KEY,                           -- editor_players.source
    organizer_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    name TEXT NOT NULL,                             -- a origem que aparece no card do jogador
    legends INTEGER NOT NULL DEFAULT 0,             -- o mesmo nome é sempre o mesmo jogador, em épocas diferentes
    original_filename TEXT NOT NULL DEFAULT '',
    file_size INTEGER NOT NULL DEFAULT 0,
    md5 TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ready' CHECK (status IN ('uploading', 'reading', 'ready', 'error', 'removed')),
    error TEXT NOT NULL DEFAULT '',
    players INTEGER NOT NULL DEFAULT 0,
    agent_id INTEGER REFERENCES broadcast_agents(id) ON DELETE SET NULL,
    agent_state TEXT NOT NULL DEFAULT '' CHECK (agent_state IN ('', 'waiting', 'stored', 'error')),
    agent_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS editor_sources_organizer_idx ON editor_sources (organizer_id);
-- Quem a administração liberou para criar temporadas (Jogadores cadastrados).
CREATE TABLE IF NOT EXISTS editor_organizers (
    player_id INTEGER PRIMARY KEY REFERENCES players(id) ON DELETE CASCADE,
    active INTEGER NOT NULL DEFAULT 1,
    max_isos INTEGER NOT NULL DEFAULT 3 CHECK (max_isos BETWEEN 1 AND 3),
    agent_id INTEGER REFERENCES broadcast_agents(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS editor_players_person_idx ON editor_players (person_key);
CREATE TABLE IF NOT EXISTS editor_seasons (
    id INTEGER PRIMARY KEY,
    organizer_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    max_teams INTEGER NOT NULL,
    elite_percent INTEGER NOT NULL DEFAULT 10,
    draws INTEGER NOT NULL DEFAULT 3,               -- sorteios de alto nível de cada time
    draw_size INTEGER NOT NULL DEFAULT 10,          -- jogadores em cada sorteio
    bonus INTEGER NOT NULL DEFAULT 500,             -- W$ para quem participa pela primeira vez com este organizador
    entry_fee INTEGER NOT NULL DEFAULT 0,           -- inscrição (W$): a soma delas é o prêmio
    renew_percent INTEGER NOT NULL DEFAULT 20,      -- renovação do contrato, sobre o preço de tabela
    discount_percent INTEGER NOT NULL DEFAULT 30,   -- venda de quem não renova, sobre o que foi pago
    quick_percent INTEGER NOT NULL DEFAULT 80,      -- venda rápida ao mercado, sobre o que foi pago
    renew_days INTEGER NOT NULL DEFAULT 7,          -- prazo da renovação, contado de created_at
    iso_status TEXT NOT NULL DEFAULT '',
    iso_percent INTEGER NOT NULL DEFAULT 0,
    iso_text TEXT NOT NULL DEFAULT '',
    iso_teams INTEGER NOT NULL DEFAULT 0,
    iso_at TEXT,
    -- Ao fechar o mercado, a temporada vira um campeonato de pontos corridos (championship.py) com estes dados.
    image TEXT,
    starts_on TEXT,
    ends_on TEXT,
    access TEXT NOT NULL DEFAULT 'public' CHECK (access IN ('public', 'friends', 'invited')),
    legs INTEGER NOT NULL DEFAULT 2 CHECK (legs IN (1, 2)),
    prize_split TEXT NOT NULL DEFAULT '60,30,10',
    scorer_prize INTEGER NOT NULL DEFAULT 0,
    shared_players INTEGER NOT NULL DEFAULT 0,      -- 1: a mesma versão de um jogador pode estar em vários times
    squad_caps TEXT NOT NULL DEFAULT '',            -- máximo de jogadores por time (CAPS) em cada catalog.POSITION_GROUPS: "2,5,,3;,,2,2;,,," (vazio = sem limite)
    tournament_id INTEGER REFERENCES tournaments(id) ON DELETE SET NULL,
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
-- Um dono por versão do jogador (o Ronaldo de 94 e o de 2002 podem ter donos diferentes), a não ser com
-- shared_players: quem confere é trade._without_owner, dentro de exclusive(). Nunca duas versões da mesma pessoa
-- no mesmo time. Os do elenco inicial (starters.py) cada time tem os seus.
CREATE TABLE IF NOT EXISTS editor_squad (
    season_id INTEGER NOT NULL REFERENCES editor_seasons(id) ON DELETE CASCADE,
    person_key TEXT NOT NULL,
    team_id INTEGER NOT NULL REFERENCES editor_teams(id) ON DELETE CASCADE,
    catalog_id INTEGER NOT NULL REFERENCES editor_players(id),
    bought_at TEXT NOT NULL,
    paid INTEGER NOT NULL,                          -- W$ que o dono pagou por ele
    pending INTEGER NOT NULL DEFAULT 0,             -- contrato da temporada anterior, a renovar (contracts.py)
    starter INTEGER NOT NULL DEFAULT 0,             -- do elenco inicial: não se vende nem se renova
    PRIMARY KEY (team_id, catalog_id),
    UNIQUE (team_id, person_key)
);
CREATE INDEX IF NOT EXISTS editor_squad_owner_idx ON editor_squad (season_id, catalog_id);
CREATE INDEX IF NOT EXISTS editor_squad_team_idx ON editor_squad (team_id);
-- Tudo o que cada time pagou e recebeu na temporada. O dinheiro é o da Carteira W$ (wallet_entries).
-- seller_id vazio = comprou do mercado; buyer_id vazio = vendeu ao mercado (venda rápida). organizer: quem
-- administra a temporada incluiu o jogador de graça (cents = 0) ou tirou do time (cents = o que voltou ao dono).
CREATE TABLE IF NOT EXISTS editor_deals (
    id INTEGER PRIMARY KEY,
    season_id INTEGER NOT NULL REFERENCES editor_seasons(id) ON DELETE CASCADE,
    catalog_id INTEGER NOT NULL REFERENCES editor_players(id),
    seller_id INTEGER REFERENCES editor_teams(id) ON DELETE SET NULL,
    buyer_id INTEGER REFERENCES editor_teams(id) ON DELETE SET NULL,
    cents INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('market', 'fixed', 'auction', 'renewal', 'organizer')),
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
    UNIQUE (seller_id, catalog_id)
);
-- Sorteios dos jogadores de alto nível: o que cada um libera é só para o time que sorteou.
CREATE TABLE IF NOT EXISTS editor_draws (
    id INTEGER PRIMARY KEY,
    season_id INTEGER NOT NULL REFERENCES editor_seasons(id) ON DELETE CASCADE,
    team_id INTEGER NOT NULL REFERENCES editor_teams(id) ON DELETE CASCADE,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS editor_releases (
    draw_id INTEGER NOT NULL REFERENCES editor_draws(id) ON DELETE CASCADE,
    catalog_id INTEGER NOT NULL REFERENCES editor_players(id),
    PRIMARY KEY (draw_id, catalog_id)
);
CREATE TABLE IF NOT EXISTS editor_invites (
    season_id INTEGER NOT NULL REFERENCES editor_seasons(id) ON DELETE CASCADE,
    player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY (season_id, player_id)
);
-- Modo IA dos uniformes (kit_ai.py): os pedidos da última hora, sem a foto, e as fotos dos uniformes salvos. A chave do Google não fica aqui.
CREATE TABLE IF NOT EXISTS editor_kit_ai (
    id INTEGER PRIMARY KEY,
    season_id INTEGER NOT NULL REFERENCES editor_seasons(id) ON DELETE CASCADE,
    player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    side TEXT NOT NULL CHECK (side IN ('home', 'away', 'home_gk', 'away_gk')),      -- _gk: o goleiro
    status TEXT NOT NULL CHECK (status IN ('running', 'done', 'failed')),      -- failed: a IA não respondeu
    photo BLOB,
    result TEXT NOT NULL DEFAULT '',
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS editor_kit_ai_player_idx ON editor_kit_ai (player_id, season_id);
"""
# Os jogadores do mercado de uma temporada (p = editor_players); o parâmetro é o organizer_id dela.
MARKET = "p.source IN (SELECT key FROM editor_sources WHERE organizer_id = ?)"
# As Configurações, que a administração muda em cada temporada: (coluna, nome na mensagem, menor, maior).
RULES = (("max_teams", "Vagas", 2, flags.MAX_TEAMS), ("elite_percent", "Alto nível (%)", 0, 50), ("draws", "Sorteios por time", 1, 10),
         ("draw_size", "Jogadores por sorteio", 1, 30), ("bonus", "Ajuda de estreia (W$)", 0, 5000),
         ("renew_percent", "Renovação (%)", 0, 100), ("discount_percent", "Desconto sem renovar (%)", 0, 90),
         ("quick_percent", "Venda rápida (%)", 1, 100), ("renew_days", "Prazo da renovação (dias)", 1, 60))
NAME_RE = re.compile(r"^[A-Z0-9](?:[A-Z0-9 .\-]{0,10}[A-Z0-9.])?$")
ABBR_RE = re.compile(r"^[A-Z0-9]{3}$")
COLOR_RE = re.compile(r"^#[0-9a-f]{6}$")
DESIGN_MAX = 600_000
STALLED = timedelta(minutes=5)
PNG_MAX = 400_000


def ensure_schema(db):
    _older_databases(db)
    db.executescript(DDL)
    _repair_names(db)
    from . import kit_ai
    kit_ai.sweep(db)      # as fotos de uniformes que não foram salvos, guardadas até 02/01/2027, e as de times que saíram
    db.commit()


def _older_databases(db):
    """As colunas novas das temporadas. Os bancos de antes de shared_players só aceitavam um dono e uma venda de cada versão em toda a temporada. O
    índice novo tem o mesmo nome: voltar à versão anterior do site não tenta recriar o antigo sobre jogadores repetidos."""
    db.commit()
    with exclusive(db):
        columns = {row[1] for row in db.execute("PRAGMA table_info(editor_seasons)")}
        for column, kind in (("shared_players", "INTEGER NOT NULL DEFAULT 0"), ("squad_caps", "TEXT NOT NULL DEFAULT ''")):
            if columns and column not in columns:
                db.execute(f"ALTER TABLE editor_seasons ADD COLUMN {column} {kind}")
        old = dict(tuple(row) for row in db.execute("SELECT name, sql FROM sqlite_master WHERE name IN ('editor_squad_owner_idx', 'editor_listings')"))
        if "UNIQUE" in old.get("editor_squad_owner_idx", ""):
            db.execute("DROP INDEX editor_squad_owner_idx")
        table = old.get("editor_listings", "")
        if "UNIQUE (season_id, catalog_id)" in table:
            db.execute("ALTER TABLE editor_listings RENAME TO editor_listings_old")
            db.execute(table.replace("UNIQUE (season_id, catalog_id)", "UNIQUE (seller_id, catalog_id)"))
            db.execute("INSERT INTO editor_listings SELECT * FROM editor_listings_old")
            db.execute("DROP TABLE editor_listings_old")


def _repair_names(db):
    """Os jogadores lidos antes de catalog.clean_name ficam com o mesmo nome que a leitura da ISO dá hoje."""
    for player in db.execute("SELECT id, name, search, person_key FROM editor_players").fetchall():
        name = catalog.clean_name(player["name"])
        if not name or name == player["name"]:
            continue
        search, key = catalog.normal(name), player["person_key"]
        if search != player["search"] and key.split("#")[0] == player["search"]:
            try:
                _rekey(db, player, search + key[len(player["search"]):])
            except EditorError:      # o time já tem outro com esse nome: continuam duas pessoas
                pass
        db.execute("UPDATE OR IGNORE editor_players SET name = ?, search = ? WHERE id = ?", (name, search, player["id"]))
    db.commit()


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


def squad_caps(season):
    """O máximo de jogadores por time: para cada um de CAPS, o de cada catalog.POSITION_GROUPS. None = sem limite."""
    empty = ";".join(["," * (len(catalog.POSITION_GROUPS) - 1)] * len(CAPS))
    return [[int(value) if value else None for value in values.split(",")] for values in (season["squad_caps"] or empty).split(";")]


def team_of(db, season_id, player_id):
    return db.execute("SELECT * FROM editor_teams WHERE season_id = ? AND player_id = ?", (season_id, player_id)).fetchone()


# listed: None, "fixed" ou "auction" (à venda, por asking). Quem está à venda não joga.
_SQUAD = ("SELECT p.*, s.team_id, s.bought_at, s.paid, s.pending, s.starter, l.kind AS listed, COALESCE(l.top_bid, l.value) AS asking "
          "FROM editor_squad s JOIN editor_players p ON p.id = s.catalog_id "
          "LEFT JOIN editor_listings l ON l.seller_id = s.team_id AND l.catalog_id = s.catalog_id ")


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


def _bonus_ref(organizer_id, player_id):
    return f"temporada:bonus:{player_id}:{organizer_id}"


def joined_before(db, organizer_id, player_id):
    """Já participou de alguma temporada deste organizador? (ou já ganhou a ajuda dele, mesmo que o time tenha sido removido)"""
    return bool(db.execute("SELECT 1 FROM editor_teams t JOIN editor_seasons s ON s.id = t.season_id WHERE s.organizer_id = ? AND t.player_id = ? "
                           "UNION ALL SELECT 1 FROM wallet_entries WHERE ref_key = ?",
                           (organizer_id, player_id, _bonus_ref(organizer_id, player_id))).fetchone())


def access_error(db, season, player_id):
    """Por que a pessoa não pode se inscrever nesta temporada (None se pode)."""
    if player_id == season["organizer_id"] or season["access"] == "public":
        return None
    if season["access"] == "invited":
        invited = db.execute("SELECT 1 FROM editor_invites WHERE season_id = ? AND player_id = ?", (season["id"], player_id)).fetchone()
        return None if invited else "Esta temporada é somente para convidados de quem a criou."
    return None if are_friends(db, player_id, season["organizer_id"]) else "Esta temporada é somente para amigos de quem a criou."


def visible(db, season, player_id):
    """A temporada aparece na lista desta pessoa? (com o link, todos veem a página dela)"""
    return (season["access"] == "public" or bool(player_id)
            and (access_error(db, season, player_id) is None or team_of(db, season["id"], player_id) is not None))


def join(db, season_id, player_id, name, abbr):
    """O time nasce com o elenco inicial (starters.py). Na primeira vez com este organizador a pessoa ganha a
    ajuda, porque o time dela é novo; da temporada seguinte em diante, ele vem com os jogadores (contracts.carry).
    A inscrição todos pagam: ela forma o prêmio. Devolve o que ganhou, em centavos."""
    name, abbr = clean_name(name, abbr)
    with exclusive(db):
        row = editable(db, season_id)
        if team_of(db, season_id, player_id):
            raise EditorError("Você já está inscrito nesta temporada.")
        if db.execute("SELECT COUNT(*) FROM editor_teams WHERE season_id = ?", (season_id,)).fetchone()[0] >= row["max_teams"]:
            raise EditorError("Todas as vagas desta temporada já foram preenchidas.")
        why = access_error(db, row, player_id)
        if why:
            raise EditorError(why)
        _taken(db, season_id, name, abbr)
        wallet.ensure_wallet(db, player_id)
        first = not joined_before(db, row["organizer_id"], player_id)
        fee = row["entry_fee"] * 100
        if first and row["bonus"]:
            wallet.post(db, player_id, row["bonus"] * 100, "temporada_bonus", _bonus_ref(row["organizer_id"], player_id), note=row["name"])
        if fee:
            move(db, player_id, -fee, "temporada_inscricao", row["name"], f"Saldo insuficiente: a inscrição custa {wallet.format_cents(fee)}.")
        team_id = db.execute("INSERT INTO editor_teams (season_id, player_id, name, abbr, fee_paid, created_at, updated_at) "
                             "VALUES (?, ?, ?, ?, ?, ?, ?)", (season_id, player_id, name, abbr, fee, now(), now())).lastrowid
        starters.enroll(db, season_id, team_id)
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


def save_kits(db, team, home, away, design, photos=None):
    """photos: {lado: foto nova do Modo IA}, como em kit_ai.SIDES."""
    from . import kit_ai
    editable(db, team["season_id"])
    value = _design(design)
    for side in ("home", "away"):
        if not isinstance(value.get(side), dict) or not COLOR_RE.match(str(value[side].get("number", ""))):
            raise EditorError("Escolha a cor do número dos dois uniformes.")
        keeper = value[side].get("gk", {"number": "#ffffff"})
        if not isinstance(keeper, dict) or not COLOR_RE.match(str(keeper.get("number", ""))):
            raise EditorError("Escolha a cor do número dos dois goleiros.")
    home, away = _png(home, kit.SIZE, "Uniforme 1"), _png(away, kit.SIZE, "Uniforme 2")
    with exclusive(db):
        kit_ai.keep(db, team, value, photos or {})
        db.execute("UPDATE editor_teams SET home = ?, away = ?, kit_design = ?, updated_at = ? WHERE id = ?",
                   (home, away, json.dumps(value), now(), team["id"]))
        kit_ai.sweep(db, team["player_id"])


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
            # Um uniforme salvo antes de o goleiro ter as suas cores: o número dele é o do jogo, branco.
            numbers = {side: (color(design[side]["number"]), color(design[side].get("gk", {}).get("number", "#ffffff"))) for side in ("home", "away")}
            out.append({"id": team["id"], "name": team["name"], "abbr": team["abbr"], "flag": team["flag"], "home": team["home"],
                        "away": team["away"], "home_numbers": numbers["home"], "away_numbers": numbers["away"],
                        "tactics": tactics})
    return out


def _rules(values):
    """As configurações conferidas, na ordem de RULES."""
    for key, label, low, high in RULES:
        if values.get(key) is None or not low <= values[key] <= high:
            raise EditorError(f"{label}: de {low} a {high}.")
    return [values[key] for key, *_rest in RULES]


DETAILS = ("name", "image", "starts_on", "ends_on", "access", "legs", "entry_fee", "prize_split", "scorer_prize", "shared_players", "squad_caps")
# O que pode ter limite por time (squad_caps): (nome, índice em catalog.SKILLS de quem tem 19 nela; None = os de alto nível).
CAPS = (("alto nível", None), ("velocidade 19", 4), ("potência do chute 19", 7))


def generating(row):
    """A ISO da temporada está sendo gerada agora? Sem avanço por STALLED, a geração parou (servidor reiniciado)."""
    return bool(row["iso_status"] == "running" and row["iso_at"]
                and datetime.now(timezone.utc) - datetime.fromisoformat(row["iso_at"]) <= STALLED)


def locked(row):
    """O mercado da temporada já fechou de vez: virou campeonato, ou está virando."""
    return bool(row["tournament_id"] or generating(row))


def _name(name):
    name = " ".join((name or "").split())
    if not 3 <= len(name) <= 60:
        raise EditorError("Nome da temporada: de 3 a 60 letras.")
    return name


def _one_owner_each(db, season_id, how):
    """Sem shared_players, cada versão tem um dono só: a opção não sai enquanto houver jogador em mais de um time."""
    names = [row[0] for row in db.execute("SELECT p.name FROM editor_squad s JOIN editor_players p ON p.id = s.catalog_id "
                                          "WHERE s.season_id = ? AND s.starter = 0 GROUP BY p.id HAVING COUNT(*) > 1 ORDER BY p.price DESC, p.name",
                                          (season_id,))]
    if names:
        shown = ", ".join(names[:3]) + (f" e mais {len(names) - 3}" if len(names) > 3 else "")
        raise EditorError(f"Já há jogador em mais de um time ({shown}). {how}")


def create_season(db, organizer_id, details):
    """Abre a temporada com as configurações e os times da anterior do mesmo organizador, que assim fica
    finalizada: os elencos vêm com os contratos a renovar. details: os campos de DETAILS, já conferidos.
    Devolve (id, times trazidos)."""
    from . import contracts
    details = dict(details, name=_name(details["name"]))
    with exclusive(db):
        old = db.execute("SELECT * FROM editor_seasons WHERE organizer_id = ? ORDER BY id DESC LIMIT 1", (organizer_id,)).fetchone()
        if old and (old["status"] == "open" or generating(old)):
            raise EditorError("Encerre a temporada aberta antes de criar outra.")
        done = db.execute("INSERT INTO editor_seasons (name, max_teams, organizer_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                          (details["name"], flags.MAX_TEAMS, organizer_id, now(), now())).lastrowid
        _write_details(db, done, details)
        if not old:
            return done, 0
        rules = dict(old, max_teams=flags.MAX_TEAMS)
        db.execute(f"UPDATE editor_seasons SET {', '.join(f'{key} = ?' for key, *_rest in RULES)} WHERE id = ?", (*_rules(rules), done))
        contracts.carry(db, old["id"], done, not rules["renew_percent"])
        if not details.get("shared_players"):
            _one_owner_each(db, done, "Crie a temporada com \"O mesmo jogador em vários times\" marcado. Para desmarcar depois, "
                                      "deixe cada um em um time só, em Gerenciar elenco.")
        return done, db.execute("SELECT COUNT(*) FROM editor_teams WHERE season_id = ?", (done,)).fetchone()[0]


def _write_details(db, season_id, details):
    keys = [key for key in DETAILS if key in details]
    db.execute(f"UPDATE editor_seasons SET {', '.join(f'{key} = ?' for key in keys)}, updated_at = ? WHERE id = ?",
               (*(details[key] for key in keys), now(), season_id))


def update_details(db, season_id, details):
    """O que o organizador muda na temporada aberta. A inscrição não muda depois que alguém pagou ou veio
    da temporada anterior com ela a pagar."""
    details = dict(details, name=_name(details["name"]))
    with exclusive(db):
        row = editable(db, season_id)
        if details["entry_fee"] != row["entry_fee"] and db.execute("SELECT 1 FROM editor_teams WHERE season_id = ?", (season_id,)).fetchone():
            raise EditorError("Já há times inscritos: o valor da inscrição não pode mais mudar.")
        if row["shared_players"] and not details.get("shared_players", 1):
            _one_owner_each(db, season_id, "Para desmarcar \"O mesmo jogador em vários times\", deixe cada um em um time só, em Gerenciar elenco.")
        _write_details(db, season_id, details)


def invite(db, season, player_ids):
    """Convida amigos do organizador. Devolve [(nick, e-mail)] dos convidados agora."""
    out = []
    for player_id in player_ids:
        if not are_friends(db, player_id, season["organizer_id"]) or team_of(db, season["id"], player_id):
            continue
        if db.execute("INSERT OR IGNORE INTO editor_invites (season_id, player_id, created_at) VALUES (?, ?, ?)",
                      (season["id"], player_id, now())).rowcount:
            out.append(tuple(db.execute("SELECT username, email FROM players WHERE id = ?", (player_id,)).fetchone()))
    db.commit()
    return out


def update_season(db, season_id, status=None, **values):
    """values: as configurações de RULES. status None: continua como está. Encerrar as edições cancela as vendas e os leilões que ainda não
    terminaram, e solta quem ficou sem renovar."""
    from . import contracts
    if status not in (None, "open", "closed"):
        raise EditorError("Situação inválida.")
    with exclusive(db):
        current = season(db, season_id)
        if not current:
            raise EditorError("Temporada não encontrada.")
        status = status or current["status"]
        rules = _rules({**dict(current), **values})
        if status == "open" and current["status"] != "open":
            if locked(current):
                raise EditorError("O mercado desta temporada já fechou: ela não pode ser reaberta.")
            if db.execute("SELECT 1 FROM editor_seasons WHERE organizer_id = ? AND id > ?", (current["organizer_id"], season_id)).fetchone():
                raise EditorError("Já existe uma temporada mais nova: esta não pode ser reaberta.")
        count = db.execute("SELECT COUNT(*) FROM editor_teams WHERE season_id = ?", (season_id,)).fetchone()[0]
        if count > rules[0]:
            raise EditorError(f"Já há {count} times inscritos.")
        db.execute(f"UPDATE editor_seasons SET {', '.join(f'{key} = ?' for key, *_rest in RULES)}, status = ?, updated_at = ? WHERE id = ?",
                   (*rules, status, now(), season_id))
        if status == "closed" and current["status"] == "open":
            contracts.close(db, season_id)


def remove_team(db, season_id, team_id):
    """O elenco volta para o mercado e o dono recebe de volta o que gastou nesta temporada. O leilão em
    que o maior lance era dele recomeça do preço inicial."""
    with exclusive(db):
        team = db.execute("SELECT * FROM editor_teams WHERE id = ? AND season_id = ?", (team_id, season_id)).fetchone()
        if not team:
            return 0
        if locked(season(db, season_id)):
            raise EditorError("O mercado desta temporada já fechou: os times não mudam mais.")
        info = summary(db, team, squad(db, team_id))
        back = max(info["spent"], 0) + team["fee_paid"] + info["reserved"] * 100
        move(db, team["player_id"], back, "temporada_devolucao", f"time removido: {team['name']}")
        db.execute("UPDATE editor_listings SET top_id = NULL, top_bid = NULL, bids = 0, ends_at = NULL WHERE season_id = ? AND top_id = ?",
                   (season_id, team_id))
        drop_listings(db, "seller_id = ?", (team_id,))
        return db.execute("DELETE FROM editor_teams WHERE id = ?", (team_id,)).rowcount


def _namesake(db, organizer_id, catalog_id):
    player = db.execute(f"SELECT p.* FROM editor_players p WHERE p.id = ? AND {MARKET}", (catalog_id, organizer_id)).fetchone()
    if not player:
        raise EditorError("Jogador não encontrado.")
    return player


def set_price(db, organizer_id, catalog_id, value):
    """O organizador corrige o preço de tabela. Vale nas temporadas dele daqui para a frente; o que já foi pago
    não muda. Igual ao calculado, o preço volta a seguir a régua (catalog.price)."""
    player = _namesake(db, organizer_id, catalog_id)
    if value is None or not catalog.MIN_PRICE <= value <= catalog.MAX_PRICE:
        raise EditorError(f"Informe um preço inteiro de {catalog.MIN_PRICE} a {catalog.MAX_PRICE}.")
    rule = catalog.price({"position": player["position"], "skills": json.loads(player["skills"])})
    db.execute("UPDATE editor_players SET price = ?, price_fixed = ? WHERE id = ?", (value, int(value != rule), catalog_id))
    db.commit()
    return player


def separate(db, catalog_id, organizer_id):
    """O jogador passa a ser outra pessoa (homônimo). organizer_id: de quem é o mercado."""
    player = _namesake(db, organizer_id, catalog_id)
    _rekey(db, player, f"{player['search']}#{player['id']}")


def unite(db, catalog_id, organizer_id):
    """O jogador volta a ser a pessoa que leva o nome."""
    player = _namesake(db, organizer_id, catalog_id)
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
