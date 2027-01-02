"""Páginas da temporada: /temporada (jogadores) e /admin/temporadas (administração). As de quem cria e
administra as temporadas estão em organizer.py."""
import json
import re
import threading
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

from flask import (Blueprint, Response, abort, current_app, flash, g, jsonify, redirect, render_template, request,
                   send_file, session, url_for)

from ..db import get_db, now
from ..listing import cap, like
from ..players import current_player, player_required
from ..security import login_required, safe_next, validate_csrf
from ..tournament import iso, notify, store as tournaments
from ..wallet import format_cents
from . import cards, catalog, championship, contracts, formation, kit, kit_ai, market as isos, notices, starters, store, trade
from .disc import MIN_KEEPERS, SLOTS, SQUAD_MAX

bp = Blueprint("team_editor", __name__, url_prefix="/temporada")
admin_bp = Blueprint("team_editor_admin", __name__, url_prefix="/admin/temporadas")
MARKET_LIMIT = 100             # cards por grupo de posição no mercado
LISTED = 60                    # temporadas na lista


@bp.context_processor
@admin_bp.context_processor
def _labels():
    return {"positions": catalog.POSITIONS, "position_names": catalog.POSITION_NAMES, "skill_names": catalog.SKILLS,
            "sources": g.get("editor_sources", {}), "team_flags": g.get("editor_flags", {}), "slots": SLOTS, "squad_max": SQUAD_MAX,
            "position_groups": catalog.POSITION_GROUPS, "cap_rules": store.CAPS, "feet": catalog.FEET, "game_order": catalog.GAME_ORDER,
            "auction_days": trade.AUCTION_DAYS, "contract_deadline": contracts.deadline, "min_keepers": MIN_KEEPERS, "skill_base": catalog.SKILL_BASE,
            "prices": (catalog.MIN_PRICE, catalog.MAX_PRICE), "card_of": card_of}


def card_of(player):
    """A nota, o tipo e a foto do card (cards.Deck.card), com o endereço da foto em "src"."""
    if "editor_deck" not in g:
        g.editor_deck = cards.Deck(get_db(), g.editor_season["organizer_id"], g.editor_season)
    card = g.editor_deck.card(player)
    return dict(card, src=url_for("team_editor.face", code=card["face"], v=cards.VERSION))


def _season(db, season_id):
    season = store.season(db, season_id) or abort(404)
    over = trade.settle(db, season_id)
    if over:
        notices.auctions_over(db, over)
    contracts.settle(db, season)
    g.editor_season = season
    g.pop("editor_deck", None)      # card_of monta o desta temporada
    g.editor_sources = {**isos.names(db, season["organizer_id"]), starters.SOURCE: starters.ORIGIN}
    g.editor_flags = dict(db.execute("SELECT id, updated_at FROM editor_teams WHERE season_id = ? AND flag IS NOT NULL", (season_id,)).fetchall())
    return season


def can_manage(season):
    """Quem administra a temporada: o organizador e a administração do site."""
    return "user_id" in session or session.get("player_id") == season["organizer_id"]


def _mine(db, season_id):
    """(temporada, meu time) - quem não se inscreveu volta para a página da temporada."""
    season, player = _season(db, season_id), current_player() or abort(403)
    team = store.team_of(db, season_id, player["id"])
    if not team:
        abort(redirect(url_for("team_editor.season_page", season_id=season_id)))
    return season, team


def _screen(page, season, team, info, **data):
    """Uma aba do time. visitor: é o time de outra pessoa, só para ver; editing: dá para mudar."""
    visitor = team["player_id"] != session.get("player_id")
    return render_template(f"team_editor/{page}.html", season=season, team=team, info=info, visitor=visitor,
                           editing=season["status"] == "open" and not visitor, **data)


def _back(default):
    return redirect(safe_next(request.form.get("voltar", "")) or default)


def _attempt(action, success):
    try:
        result = action()
    except store.EditorError as error:
        flash(str(error), "error")
        return None
    flash(success(result) if callable(success) else success, "success")
    return result if result is not None else True


@bp.get("/")
def index():
    """As temporadas que a pessoa pode ver; quando é uma só, a página dela."""
    db, player_id = get_db(), session.get("player_id")
    rows = [row for row in db.execute(
        "SELECT s.*, p.username AS organizer, (SELECT COUNT(*) FROM editor_teams t WHERE t.season_id = s.id) AS teams, "
        "(SELECT name FROM editor_teams t WHERE t.season_id = s.id AND t.player_id = ?) AS my_team, "
        "(SELECT 1 FROM editor_invites i WHERE i.season_id = s.id AND i.player_id = ?) AS invited, "
        "(SELECT slug FROM tournaments c WHERE c.id = s.tournament_id) AS slug FROM editor_seasons s JOIN players p ON p.id = s.organizer_id "
        # Encerrada só enquanto for a última do organizador: as outras já passaram.
        "WHERE s.status = 'open' OR s.id = (SELECT MAX(id) FROM editor_seasons o WHERE o.organizer_id = s.organizer_id) "
        "ORDER BY s.status = 'open' DESC, s.id DESC LIMIT ?", (player_id, player_id, LISTED))
        if "user_id" in session or store.visible(db, row, player_id)]
    permit = isos.organizer(db, player_id) if player_id else None
    if len(rows) == 1 and not permit:
        return season_page(rows[0]["id"])
    return render_template("team_editor/index.html", seasons=rows, permit=permit)


@bp.get("/<int:season_id>")
def season_page(season_id):
    db, player = get_db(), current_player()
    season = _season(db, season_id)
    teams = store.teams(db, season_id)
    mine = next((t for t in teams if player and t[0]["player_id"] == player["id"]), None)
    organizer = db.execute("SELECT username FROM players WHERE id = ?", (season["organizer_id"],)).fetchone()
    championship_row = db.execute("SELECT slug FROM tournaments WHERE id = ?", (season["tournament_id"],)).fetchone()
    return render_template("team_editor/season.html", season=season, teams=teams, mine=mine, player=player, manager=can_manage(season),
                           organizer=organizer[0], slug=championship_row and championship_row[0],
                           no_entry=store.access_error(db, season, player["id"] if player else None),
                           returning=bool(player) and store.joined_before(db, season["organizer_id"], player["id"]))


@bp.post("/<int:season_id>/participar")
@player_required
def join(season_id):
    validate_csrf()
    player = current_player() or abort(403)
    done = _attempt(lambda: store.join(get_db(), season_id, player["id"], request.form.get("nome"), request.form.get("sigla")),
                    lambda bonus: "Inscrição feita. O seu time já tem o elenco padrão da Master League."
                    + (f" Você ganhou {format_cents(bonus)} para comprar jogadores." if bonus and bonus is not True else ""))
    return redirect(url_for("team_editor.market" if done else "team_editor.season_page", season_id=season_id))


@bp.get("/<int:season_id>/elenco")
@player_required
def squad(season_id):
    db = get_db()
    return _squad(db, *_mine(db, season_id))


def _squad(db, season, team):
    players = store.squad(db, team["id"])
    return _screen("squad", season, team, store.summary(db, team, players), players=store.roster(players), tab="elenco",
                   selling={row["catalog_id"]: row for row in trade.listings(db, season["id"]) if row["seller_id"] == team["id"]},
                   contract_fee=lambda p: contracts.fee(season, p), contract_sale=lambda p: contracts.sale_price(season, p),
                   quick=lambda p: trade.quick_cents(season, p), late=contracts.expired(season))


ORDERS = {"preco": "p.price DESC, p.name", "barato": "p.price, p.name", "nome": "p.name COLLATE NOCASE, p.price DESC"}


def market_groups(db, season, team=None, state=""):
    """Os jogadores do mercado com o filtro da página (macro market_filter), por grupo de posições: (grupos, os que só
    saem por sorteio, situação). team: quem vai comprar - o que ele não pode vem por último. state: a situação
    enquanto ninguém filtra (vazio = sem dono). Com shared_players ninguém é o dono: só conta se team já tem o jogador."""
    where, args = [store.MARKET], [season["id"], team["id"] if team else 0, season["shared_players"], season["organizer_id"]]
    if team:
        where.append("(p.gone = 0 OR s.team_id IS NOT NULL)")
    else:
        where.append("(p.gone = 0 OR p.id IN (SELECT catalog_id FROM editor_squad WHERE season_id = ?))")
        args.append(season["id"])
    name = catalog.normal(request.args.get("nome", "")) if request.args.get("nome", "").strip() else ""
    if name:
        where.append("p.search LIKE ? ESCAPE '\\'")
        args.append(like(name))
    if request.args.get("posicao", type=int) in range(8):
        where.append("p.position = ?")
        args.append(request.args.get("posicao", type=int))
    if request.args.get("origem") in g.editor_sources:
        where.append("p.source = ?")
        args.append(request.args["origem"])
    top = request.args.get("ate", type=int)
    if top:
        where.append("p.price <= ?")
        args.append(top)
    state = request.args.get("situacao", state)
    if state != "todos":
        where.append("s.team_id IS NOT NULL" if state == "donos" else "s.team_id IS NULL")
    order = request.args.get("ordem", "preco")
    skill = next((i for i, (short, _n) in enumerate(catalog.SKILLS) if short == order), None)
    order_sql = f"json_extract(p.skills, '$[{skill}]') DESC, p.price DESC, p.name" if skill is not None else ORDERS.get(order, ORDERS["preco"])
    rows = db.execute(
        "SELECT p.*, t.name AS owner, t.id AS owner_id, l.kind AS listed FROM editor_players p "
        "LEFT JOIN editor_squad s ON s.season_id = ? AND s.catalog_id = p.id AND (s.team_id = ? OR NOT ?) "
        "LEFT JOIN editor_teams t ON t.id = s.team_id "
        "LEFT JOIN editor_listings l ON l.seller_id = s.team_id AND l.catalog_id = p.id "
        f"WHERE {' AND '.join(where)} ORDER BY {order_sql}", args).fetchall()
    # De alto nível e não sorteado por este time: aparece na busca, depois dos que dá para comprar.
    limits, free, groups = trade.cutoffs(db, season), trade.released(db, team) if team else (), []
    locked = {row["id"] for row in rows if not row["owner_id"] and row["id"] not in free and trade.is_elite(row, limits)}
    if state == "sorteio":
        rows = [row for row in rows if row["id"] in locked]
    if team:
        rows.sort(key=lambda row: row["id"] in locked)
    for number, (title, inside) in enumerate(catalog.POSITION_GROUPS, 1):
        chosen = [row for row in rows if row["position"] in inside]
        if chosen:
            groups.append({"number": number, "title": title, "total": len(chosen), "players": store.roster(chosen[:MARKET_LIMIT])})
    return groups, locked, state


def market_states(season, team=None):
    """As situações do filtro do mercado: [(valor, nome)]."""
    free, owned = ("Fora do elenco", "No elenco") if season["shared_players"] else ("Sem dono", "Com dono")
    states = (("", free), ("sorteio", "Somente por sorteio"), ("donos", owned), ("todos", "Todas as situações"))
    return states if team or not season["shared_players"] else states[1::2]


def market_origins(db, season):
    return [(row["key"], row["name"]) for row in isos.sources(db, season["organizer_id"])]


@bp.get("/<int:season_id>/mercado")
@player_required
def market(season_id):
    db = get_db()
    season, team = _mine(db, season_id)
    groups, locked, state = market_groups(db, season, team)
    info, caps = store.summary(db, team, store.squad(db, team["id"])), trade.capped(db, season, team)
    return _screen("market", season, team, info, groups=groups, limit=MARKET_LIMIT, state=state, states=market_states(season, team),
                   origins=market_origins(db, season), locked=locked, variants=trade.variants(db, team), draws_left=trade.draws_left(db, season, team),
                   drawn=store.roster(db.execute(
                       "SELECT p.*, NULL AS owner, NULL AS owner_id FROM editor_releases r JOIN editor_players p ON p.id = r.catalog_id "
                       "JOIN editor_draws d ON d.id = r.draw_id "
                       "WHERE d.team_id = ? AND NOT EXISTS (SELECT 1 FROM editor_squad s WHERE s.season_id = d.season_id "
                       "AND s.catalog_id = p.id AND (s.team_id = d.team_id OR NOT ?)) ORDER BY p.position, p.price DESC",
                       (team["id"], season["shared_players"]))),
                   why=lambda p, value: trade.blocked(team, info, p, value, caps), caps=caps, tab="mercado")


@bp.post("/<int:season_id>/comprar")
@player_required
def buy(season_id):
    validate_csrf()
    db = get_db()
    _s, team = _mine(db, season_id)
    _attempt(lambda: trade.buy(db, team, request.form.get("jogador", type=int), request.form.get("preco", type=int)),
             lambda p: f"{trade.label(p)} é do {team['name']}.")
    return _back(url_for("team_editor.market", season_id=season_id))


@bp.post("/<int:season_id>/vender")
@player_required
def sell(season_id):
    validate_csrf()
    db = get_db()
    _s, team = _mine(db, season_id)
    kind = {"fixa": "fixed", "leilao": "auction"}.get(request.form.get("tipo"))
    if request.form.get("tipo") == "rapida":
        _attempt(lambda: trade.quick_sell(db, team, request.form.get("jogador", type=int)),
                 lambda sold: f"{trade.label(sold[0])} voltou ao mercado. Você recebeu {format_cents(sold[1])}.")
    else:
        _attempt(lambda: trade.offer(db, team, request.form.get("jogador", type=int), kind, request.form.get("valor", type=int)),
                 "Leilão aberto." if kind == "auction" else "Jogador à venda.")
    return _back(url_for("team_editor.squad", season_id=season_id))


@bp.post("/<int:season_id>/contrato/<action>")
@player_required
def contract(season_id, action):
    """Contrato vencido: renovar (um ou todos), vender com desconto ou dispensar. Do elenco inicial, só dispensar."""
    validate_csrf()
    db, chosen = get_db(), request.form.get("jogador", type=int)
    _s, team = _mine(db, season_id)
    if action == "inscricao":
        _attempt(lambda: store.pay_fee(db, team), "Inscrição paga.")
    elif action == "renovar-todos":
        _attempt(lambda: contracts.renew(db, team), lambda done: f"{done[0]} contrato{'s renovados' if done[0] != 1 else ' renovado'} por {format_cents(done[1])}.")
    elif action not in ("renovar", "vender", "dispensar") or not chosen:
        abort(404)
    elif action == "renovar":
        _attempt(lambda: contracts.renew(db, team, chosen), lambda done: f"Contrato renovado por {format_cents(done[1])}.")
    elif action == "vender":
        _attempt(lambda: contracts.sell(db, team, chosen), lambda price: f"Jogador à venda por W$ {price}.")
    else:
        _attempt(lambda: contracts.release(db, team, chosen), lambda p: f"{p['name']} saiu do seu elenco." if p["starter"] else f"{trade.label(p)} voltou ao mercado.")
    return _back(url_for("team_editor.squad", season_id=season_id))


@bp.get("/<int:season_id>/negocios")
@player_required
def deals(season_id):
    """As vendas dos times: leilões, vendas fixas e os últimos negócios."""
    db = get_db()
    season, team = _mine(db, season_id)
    rows, info = store.roster(trade.listings(db, season_id)), store.summary(db, team, store.squad(db, team["id"]))
    caps = trade.capped(db, season, team)
    return _screen("deals", season, team, info, tab="negocios",
                   auctions=[r for r in rows if r["kind"] == "auction"], sales=[r for r in rows if r["kind"] == "fixed"],
                   history=trade.history(db, season_id), variants=trade.variants(db, team),
                   why=lambda p, value: trade.blocked(team, info, p, value, caps))


@bp.post("/<int:season_id>/negocios/<int:listing_id>/<action>")
@player_required
def deal(season_id, listing_id, action):
    validate_csrf()
    db, value = get_db(), request.form.get("valor", type=int)
    _s, team = _mine(db, season_id)
    if action == "comprar":
        sale = _attempt(lambda: trade.take(db, team, listing_id, value), lambda p: f"{trade.label(p)} é do {team['name']}.")
        if sale:
            notices.sold(db, sale, team)
    elif action == "lance":
        sale = _attempt(lambda: trade.bid(db, team, listing_id, value), lambda p: f"Lance de W$ {value} por {trade.label(p)}. O maior lance é seu.")
        if sale:
            (notices.outbid if sale["top_id"] else notices.first_bid)(db, sale, team, value)
    elif action == "cancelar":
        _attempt(lambda: trade.withdraw(db, team, listing_id), "Venda cancelada: o jogador continua no seu elenco.")
    else:
        abort(404)
    return _back(url_for("team_editor.deals", season_id=season_id))


@bp.post("/<int:season_id>/sortear")
@player_required
def draw(season_id):
    validate_csrf()
    db = get_db()
    _s, team = _mine(db, season_id)
    _attempt(lambda: trade.draw(db, team), lambda count: f"Sorteio feito: {count} jogador{'es' if count != 1 else ''} de alto nível para você escolher.")
    return redirect(url_for("team_editor.market", season_id=season_id))


def _tactics(season_id, part):
    """As duas páginas da tática do meu time: salvar ou mostrar."""
    db = get_db()
    season, team = _mine(db, season_id)
    if request.method == "POST":
        validate_csrf()
        try:      # a página salva sozinha a cada mudança (teamSave)
            store.save_tactics(db, team, request.form.get(part), part)
        except store.EditorError as error:
            return jsonify(error=str(error))
        return jsonify(ok=True)
    return _tactics_screen(db, season, team, part)


def _schemes(count):
    return {"fit": catalog.FIT, "schemes": [{"name": name, "roles": (1, *line), "spots": spots, "numbers": formation.shirt_numbers(i, count)}
                                            for i, (name, line, spots) in enumerate(formation.SCHEMES)]}


def _kickers(_count):
    return {"lineRoles": [formation.roles(i) for i in range(len(formation.SCHEMES))], "uses": formation.KICKER_SKILLS}


def _tactics_screen(db, season, team, part):
    everyone, data = store.roster(store.squad(db, team["id"])), None
    players = store.active(everyone)
    if formation.ready(players):
        current = formation.resolve(formation.load(team["tactics"]), players)
        data = {"current": dict(current, lineup=[p["id"] for p in current["lineup"]]), "roles": formation.ROLES,
                "positions": catalog.POSITIONS, "skills": [(catalog.SKILLS[i][1], i) for i in catalog.GAME_ORDER],
                "base": catalog.SKILL_BASE, "feet": catalog.FEET,
                "players": [dict({k: p[k] for k in ("id", "name", "position", "price", "height", "foot", "skills")}, card=card_of(p)) for p in players],
                **{"formacao": _schemes, "estrategia": _kickers}[part](len(players))}
    return _screen(part, season, team, store.summary(db, team, everyone), tab=part, data=data, rules=formation,
                   selling=[p for p in everyone if p["listed"]],
                   radar=[(i, name, "#" + "".join(f"{(color >> s & 31) * 255 // 31:02x}" for s in (0, 5, 10)))
                          for i, (name, color) in enumerate(formation.RADAR)])


@bp.route("/<int:season_id>/formacao", methods=("GET", "POST"))
@player_required
def tactics(season_id):
    return _tactics(season_id, "formacao")


@bp.route("/<int:season_id>/estrategia", methods=("GET", "POST"))
@player_required
def plan(season_id):
    return _tactics(season_id, "estrategia")


@bp.route("/<int:season_id>/bandeira", methods=("GET", "POST"))
@player_required
def flag(season_id):
    db = get_db()
    season, team = _mine(db, season_id)
    if request.method == "POST":
        validate_csrf()

        def save():
            store.rename(db, team, request.form.get("nome"), request.form.get("sigla"))
            store.save_flag(db, team, request.files.get("bandeira"), request.form.get("desenho"))
        _attempt(save, "Nome e bandeira salvos.")
        return redirect(url_for("team_editor.flag", season_id=season_id))
    return _screen("flag", season, team, store.summary(db, team, store.squad(db, team["id"])), tab="bandeira",
                   design=json.loads(team["flag_design"] or "null"))


@bp.route("/<int:season_id>/uniformes", methods=("GET", "POST"))
@player_required
def kits(season_id):
    db = get_db()
    season, team = _mine(db, season_id)
    if request.method == "POST":
        validate_csrf()
        _attempt(lambda: store.save_kits(db, team, request.files.get("uniforme1"), request.files.get("uniforme2"),
                                         request.form.get("desenho"), {side: request.files.get(f"foto_{side}") for side in kit_ai.SIDES}), "Uniformes salvos.")
        return redirect(url_for("team_editor.kits", season_id=season_id))
    return _kits(db, season, team)


def _kits(db, season, team):
    return _screen("kits", season, team, store.summary(db, team, store.squad(db, team["id"])), tab="uniformes",
                   design=json.loads(team["kit_design"] or "null"), flag_design=json.loads(team["flag_design"] or "null"))


@bp.post("/<int:season_id>/uniformes/ia")
@player_required
def kit_ai_start(season_id):
    """Começa a leitura de uma foto no Modo IA. A página acompanha por kit_ai_status."""
    validate_csrf()
    db = get_db()
    _season_row, team = _mine(db, season_id)
    try:
        new_id = kit_ai.start(current_app._get_current_object(), db, team, request.form.get("lado"), request.files.get("foto"), (request.form.get("chave") or "").strip())
    except store.EditorError as error:
        return jsonify(error=str(error)), 400
    return jsonify(id=new_id)


@bp.get("/uniformes/ia/<int:try_id>")
@player_required
def kit_ai_status(try_id):
    status, result = kit_ai.status(get_db(), session["player_id"], try_id) or abort(404)
    return jsonify(status=status, result=result)


@bp.get("/uniformes/ia/<int:try_id>.jpg")
@player_required
def kit_ai_photo(try_id):
    """A foto do uniforme salvo, só para o dono."""
    data = kit_ai.photo(get_db(), session["player_id"], try_id) or abort(404)
    return Response(data, mimetype="image/jpeg", headers={"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"})


# As abas que os outros veem (as do dono têm também cobranças, vendas e mercado).
VISIT = {"elenco": (_squad, squad), "formacao": (lambda db, season, team: _tactics_screen(db, season, team, "formacao"), tactics),
         "uniformes": (_kits, kits)}


@bp.get("/<int:season_id>/time/<int:team_id>/")
@bp.get("/<int:season_id>/time/<int:team_id>/<page>")
def team_page(season_id, team_id, page="elenco"):
    """O time de outra pessoa, só para ver. O próprio dono vai para as abas dele."""
    show, own = VISIT.get(page) or abort(404)
    db = get_db()
    season = _season(db, season_id)
    team = db.execute("SELECT t.*, p.username AS owner FROM editor_teams t JOIN players p ON p.id = t.player_id "
                      "WHERE t.id = ? AND t.season_id = ?", (team_id, season_id)).fetchone() or abort(404)
    if team["player_id"] == session.get("player_id"):
        return redirect(url_for(f"team_editor.{own.__name__}", season_id=season_id))
    return show(db, season, team)


@bp.get("/mapa-uniforme.bin")
def kit_map():
    path = Path(current_app.config["EDITOR_DIR"]) / kit.MAP_FILE
    if not path.exists():      # o mapa mudou de versão: refaz uma vez, da ISO base
        try:
            catalog.prepare(current_app.config["EDITOR_ISOS_DIR"], current_app.config["EDITOR_DIR"])
        except (ValueError, OSError):
            abort(404)
    return send_file(path, mimetype="application/octet-stream", max_age=3600)


@bp.get("/rosto/<code>.png")
def face(code):
    """A foto de um jogador. O endereço diz tudo o que ela tem: pode ficar guardada no navegador."""
    return Response(cards.png(code) or abort(404), mimetype="image/png", headers={"Cache-Control": "public, max-age=31536000, immutable"})


@bp.get("/time/<int:team_id>/<kind>.png")
def image(team_id, kind):
    if kind not in ("flag", "home", "away"):
        abort(404)
    row = get_db().execute(f"SELECT {kind} AS data FROM editor_teams WHERE id = ?", (team_id,)).fetchone()
    if not row or not row["data"]:
        abort(404)
    return Response(row["data"], mimetype="image/png", headers={"Cache-Control": "no-cache"})


# --- Administração -----------------------------------------------------------

def _iso_state(season):
    """'' | running | done | error, com a geração que parou no meio virando erro."""
    if season["iso_status"] == "running" and not store.generating(season):
        return "error", "A geração parou no meio. Gere de novo."
    return season["iso_status"], season["iso_text"]


@admin_bp.get("/")
@login_required
def home():
    db, config = get_db(), current_app.config
    seasons = db.execute("SELECT s.*, p.username AS organizer, (SELECT COUNT(*) FROM editor_teams t WHERE t.season_id = s.id) AS teams, "
                         "(SELECT slug FROM tournaments c WHERE c.id = s.tournament_id) AS slug "
                         "FROM editor_seasons s JOIN players p ON p.id = s.organizer_id ORDER BY s.id DESC").fetchall()
    organizers = db.execute("SELECT o.*, p.username, a.name AS agent FROM editor_organizers o JOIN players p ON p.id = o.player_id "
                            "LEFT JOIN broadcast_agents a ON a.id = o.agent_id ORDER BY p.username COLLATE NOCASE").fetchall()
    return render_template("team_editor/admin_home.html", seasons=seasons, organizers=organizers,
                           market={o["player_id"]: isos.sources(db, o["player_id"]) for o in organizers},
                           base=catalog.BASE_ISO, folder=config["EDITOR_ISOS_DIR"], found=(Path(config["EDITOR_ISOS_DIR"]) / catalog.BASE_ISO).exists(),
                           chd=catalog.BASE_CHD, chd_folder=config["EDITOR_DIR"], chd_found=(Path(config["EDITOR_DIR"]) / catalog.BASE_CHD).exists())


@admin_bp.post("/iso-base")
@login_required
def read_base():
    """Depois de trocar a ISO base (a primeira leitura é sozinha, no envio da primeira ISO de mercado)."""
    validate_csrf()
    try:
        catalog.prepare(current_app.config["EDITOR_ISOS_DIR"], current_app.config["EDITOR_DIR"])
        flash("ISO base lida.", "success")
    except (ValueError, OSError) as error:
        flash(str(error), "error")
    return redirect(url_for("team_editor_admin.home"))


@admin_bp.post("/<int:season_id>/configuracoes")
@login_required
def update(season_id):
    """As Configurações da temporada, na página de gerenciar (organizer.manage)."""
    validate_csrf()
    _season(get_db(), season_id)
    form = request.form
    _attempt(lambda: store.update_season(get_db(), season_id, form.get("situacao"),
                                         **{key: form.get(key, type=int) for key, *_rest in store.RULES}), "Configurações salvas.")
    return redirect(url_for("team_editor.manage", season_id=season_id))


def _iso_label(season):
    plain = unicodedata.normalize("NFKD", season["name"]).encode("ascii", "ignore").decode("ascii")
    return "WE Camp - " + (re.sub(r"[^A-Za-z0-9 ._-]", "", plain).strip() or f"Temporada {season['id']}") + ".chd"


def check_base():
    """Antes de fechar o mercado, que não reabre: o que a geração precisa está no servidor?"""
    config = current_app.config
    if not (Path(config["EDITOR_ISOS_DIR"]) / catalog.BASE_ISO).exists() or not (Path(config["EDITOR_DIR"]) / catalog.BASE_CHD).exists():
        raise store.EditorError("O mercado ainda não pode fechar: falta a ISO base no servidor. Avise a administração do WE Camp.")


def start_generation(season_id, teams):
    """Gera a ISO em segundo plano (na hora, em testes). teams: store.for_build()."""
    name = f"temporada-{season_id}-{datetime.now(timezone.utc):%Y%m%d%H%M%S}.chd"
    app = current_app._get_current_object()
    if app.config.get("TESTING"):
        _generate(app, season_id, teams, name)
    else:
        threading.Thread(target=_generate, args=(app, season_id, teams, name), daemon=True).start()


def _generate(app, season_id, teams, name):
    """A ISO leva cerca de um minuto na primeira vez. Com ela pronta, nasce o campeonato."""
    from .build import build
    # Com requisição, por causa dos links dos e-mails.
    with app.test_request_context(base_url=app.config.get("PUBLIC_URL") or None):
        db = get_db()

        def note(status, percent, text):
            db.execute("UPDATE editor_seasons SET iso_status = ?, iso_percent = ?, iso_text = ?, iso_at = ? WHERE id = ?",
                       (status, percent, text, now(), season_id))
            db.commit()
        target = Path(app.config["EDITOR_DIR"]) / "isos" / name
        try:
            folder = Path(app.config["EDITOR_DIR"])
            target.parent.mkdir(parents=True, exist_ok=True)
            stadium = folder / "stadium.bin"
            build(Path(app.config["EDITOR_ISOS_DIR"]) / catalog.BASE_ISO, folder / catalog.BASE_CHD, target, teams, folder / "cache", folder / "mercado",
                  stadium.read_bytes() if stadium.exists() else None,
                  lambda percent, text: note("running", percent, text))
            season = store.season(db, season_id)
            note("running", 95, "Criando o campeonato")
            tournament_id, out = championship.create(db, app, season_id, [team["id"] for team in teams], target, _iso_label(season))
            note("done", 100, "Pronta")
            iso.start_archive(app, tournament_id)
            notify.tournament_started(db, tournaments.get_tournament(db, tournament_id))
            notices.left_out(db, season, out)
        except Exception as error:  # noqa: BLE001 - o motivo aparece na página
            db.rollback()
            app.logger.exception("temporada %s: a ISO não foi gerada", season_id)
            if store.season(db, season_id)["tournament_id"]:
                return      # o campeonato já existe: só um aviso falhou
            target.unlink(missing_ok=True)
            note("error", 0, str(error) or type(error).__name__)


def namesake_groups(db, organizer_id):
    """Quem divide o mesmo nome no mercado: o que é tratado como o mesmo jogador e o que não é."""
    name = catalog.normal(request.args.get("nome", "")) if request.args.get("nome", "").strip() else ""
    g.editor_sources = isos.names(db, organizer_id)
    groups = {}
    for row in db.execute(f"SELECT p.* FROM editor_players p WHERE p.gone = 0 AND {store.MARKET} AND p.search IN (SELECT p.search FROM editor_players p "
                          f"WHERE p.gone = 0 AND {store.MARKET} AND p.search LIKE ? ESCAPE '\\' GROUP BY p.search HAVING COUNT(*) > 1) "
                          "ORDER BY p.search, p.person_key, p.price DESC", (organizer_id, organizer_id, like(name))):
        groups.setdefault(row["search"], []).append(row)
    return cap(sorted(groups.values(), key=lambda group: -max(p["price"] for p in group)))


def change_namesake(db, organizer_id):
    change = store.separate if request.form.get("acao") == "separar" else store.unite
    _attempt(lambda: change(db, request.form.get("jogador", type=int), organizer_id), "Homônimo atualizado.")


@admin_bp.post("/organizador/<int:player_id>")
@login_required
def allow(player_id):
    """Jogadores cadastrados > Temporada: libera o jogador para criar temporadas, ou deixa de liberar."""
    validate_csrf()
    form, active = request.form, request.form.get("acao") == "liberar"
    if _attempt(lambda: isos.allow(get_db(), player_id, active, form.get("isos", type=int), form.get("broadcaster", type=int)),
                "Jogador liberado para criar temporadas." if active else "O jogador não pode mais criar temporadas.") and active:
        notices.allowed(get_db(), player_id)
    return _back(url_for("admin.players_list"))
