"""Páginas da temporada: /temporada (jogadores) e /admin/temporadas (administração)."""
import json
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import (Blueprint, Response, abort, current_app, flash, jsonify, redirect, render_template, request,
                   send_file, url_for)

from ..db import get_db, now
from ..listing import cap, like
from ..players import current_player, player_required
from ..security import login_required, safe_next, validate_csrf
from ..wallet import format_cents
from . import catalog, contracts, flags, formation, notices, store, trade
from .disc import MIN_KEEPERS, SLOTS, SQUAD_MAX

bp = Blueprint("team_editor", __name__, url_prefix="/temporada")
admin_bp = Blueprint("team_editor_admin", __name__, url_prefix="/admin/temporadas")
MARKET_LIMIT = 100             # cards por grupo de posição no mercado
STALLED = timedelta(minutes=5)     # geração sem avanço por mais que isto parou (servidor reiniciado)


@bp.context_processor
@admin_bp.context_processor
def _labels():
    return {"positions": catalog.POSITIONS, "position_names": catalog.POSITION_NAMES, "skill_names": catalog.SKILLS,
            "sources": {key: label for key, (label, _file) in catalog.SOURCES.items()}, "slots": SLOTS, "squad_max": SQUAD_MAX,
            "position_groups": catalog.POSITION_GROUPS, "feet": catalog.FEET, "game_order": catalog.GAME_ORDER,
            "bid_hours": trade.BID_HOURS, "contract_deadline": contracts.deadline, "min_keepers": MIN_KEEPERS, "skill_base": catalog.SKILL_BASE}


def _open_season(db):
    return db.execute("SELECT * FROM editor_seasons ORDER BY status = 'open' DESC, id DESC LIMIT 1").fetchone()


def _season(db, season_id):
    season = store.season(db, season_id) or abort(404)
    trade.settle(db, season_id)
    contracts.settle(db, season)
    return season


def _mine(db, season_id):
    """(temporada, meu time) - quem não se inscreveu volta para a página da temporada."""
    season, player = _season(db, season_id), current_player() or abort(403)
    team = store.team_of(db, season_id, player["id"])
    if not team:
        abort(redirect(url_for("team_editor.index")))
    return season, team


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
    db, player = get_db(), current_player()
    season = _open_season(db)
    if season:
        season = _season(db, season["id"])
    teams = store.teams(db, season["id"]) if season else []
    mine = next((t for t in teams if player and t[0]["player_id"] == player["id"]), None)
    return render_template("team_editor/index.html", season=season, teams=teams, mine=mine, player=player,
                           returning=bool(player) and store.joined_before(db, player["id"]))


@bp.post("/<int:season_id>/participar")
@player_required
def join(season_id):
    validate_csrf()
    player = current_player() or abort(403)
    done = _attempt(lambda: store.join(get_db(), season_id, player["id"], request.form.get("nome"), request.form.get("sigla")),
                    lambda bonus: "Inscrição feita. " + (f"Você ganhou {format_cents(bonus)} para montar o elenco." if bonus and bonus is not True
                                                         else "Agora monte o seu time."))
    return redirect(url_for("team_editor.market", season_id=season_id) if done else url_for("team_editor.index"))


@bp.get("/<int:season_id>/elenco")
@player_required
def squad(season_id):
    db = get_db()
    season, team = _mine(db, season_id)
    players = store.squad(db, team["id"])
    return render_template("team_editor/squad.html", season=season, team=team, players=store.roster(players),
                           selling={row["catalog_id"]: row for row in trade.listings(db, season_id) if row["seller_id"] == team["id"]},
                           info=store.summary(db, team, players), tab="elenco",
                           contract_fee=lambda p: contracts.fee(season, p), contract_sale=lambda p: contracts.sale_price(season, p),
                           quick=lambda p: trade.quick_cents(season, p), late=contracts.expired(season))


ORDERS = {"preco": "p.price DESC, p.name", "barato": "p.price, p.name", "nome": "p.name COLLATE NOCASE, p.price DESC"}


@bp.get("/<int:season_id>/mercado")
@player_required
def market(season_id):
    db = get_db()
    season, team = _mine(db, season_id)
    where, args = ["1 = 1"], [season_id]
    name = catalog.normal(request.args.get("nome", "")) if request.args.get("nome", "").strip() else ""
    if name:
        where.append("p.search LIKE ? ESCAPE '\\'")
        args.append(like(name))
    if request.args.get("posicao", type=int) in range(8):
        where.append("p.position = ?")
        args.append(request.args.get("posicao", type=int))
    if request.args.get("origem") in catalog.SOURCES:
        where.append("p.source = ?")
        args.append(request.args["origem"])
    top = request.args.get("ate", type=int)
    if top:
        where.append("p.price <= ?")
        args.append(top)
    state = request.args.get("situacao", "")          # vazio = sem dono
    if state != "todos":
        where.append("s.team_id IS NOT NULL" if state == "donos" else "s.team_id IS NULL")
    order = request.args.get("ordem", "preco")
    skill = next((i for i, (short, _n) in enumerate(catalog.SKILLS) if short == order), None)
    order_sql = f"json_extract(p.skills, '$[{skill}]') DESC, p.price DESC, p.name" if skill is not None else ORDERS.get(order, ORDERS["preco"])
    rows = db.execute(
        "SELECT p.*, t.name AS owner, t.id AS owner_id, l.kind AS listed FROM editor_players p "
        "LEFT JOIN editor_squad s ON s.season_id = ? AND s.catalog_id = p.id "
        "LEFT JOIN editor_teams t ON t.id = s.team_id "
        "LEFT JOIN editor_listings l ON l.season_id = s.season_id AND l.catalog_id = p.id "
        f"WHERE {' AND '.join(where)} ORDER BY {order_sql}", args).fetchall()
    # De alto nível e ainda não sorteado: aparece na busca, depois dos que dá para comprar.
    limits, free, groups = trade.cutoffs(db, season), trade.released(db, season_id), []
    locked = {row["id"] for row in rows if not row["owner_id"] and row["id"] not in free and trade.is_elite(row, limits)}
    if state == "sorteio":
        rows = [row for row in rows if row["id"] in locked]
    rows.sort(key=lambda row: row["id"] in locked)
    for number, (title, inside) in enumerate(catalog.POSITION_GROUPS, 1):
        chosen = [row for row in rows if row["position"] in inside]
        if chosen:
            groups.append({"number": number, "title": title, "total": len(chosen), "players": store.roster(chosen[:MARKET_LIMIT])})
    info = store.summary(db, team, store.squad(db, team["id"]))
    return render_template("team_editor/market.html", season=season, team=team, groups=groups, limit=MARKET_LIMIT,
                           locked=locked, variants=trade.variants(db, team), draws_left=trade.draws_left(db, team), draws=trade.DRAWS, draw_size=trade.DRAW_SIZE,
                           drawn=store.roster(db.execute(
                               "SELECT p.*, t.name AS drawer, NULL AS owner, NULL AS owner_id FROM editor_releases r JOIN editor_players p ON p.id = r.catalog_id "
                               "JOIN editor_draws d ON d.id = r.draw_id JOIN editor_teams t ON t.id = d.team_id "
                               "WHERE r.season_id = ? AND NOT EXISTS (SELECT 1 FROM editor_squad s WHERE s.season_id = r.season_id "
                               "AND s.catalog_id = p.id) ORDER BY p.position, p.price DESC", (season_id,))),
                           info=info, why=lambda p, value: trade.blocked(team, info, p, value), tab="mercado")


@bp.post("/<int:season_id>/comprar")
@player_required
def buy(season_id):
    validate_csrf()
    db = get_db()
    _s, team = _mine(db, season_id)
    _attempt(lambda: trade.buy(db, team, request.form.get("jogador", type=int)),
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
    """Contrato vencido: renovar (um ou todos), vender com desconto ou dispensar."""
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
        _attempt(lambda: contracts.release(db, team, chosen), lambda p: f"{trade.label(p)} voltou ao mercado.")
    return _back(url_for("team_editor.squad", season_id=season_id))


@bp.get("/<int:season_id>/negocios")
@player_required
def deals(season_id):
    """As vendas dos times: leilões, vendas fixas e os últimos negócios."""
    db = get_db()
    season, team = _mine(db, season_id)
    rows, info = store.roster(trade.listings(db, season_id)), store.summary(db, team, store.squad(db, team["id"]))
    return render_template("team_editor/deals.html", season=season, team=team, tab="negocios",
                           auctions=[r for r in rows if r["kind"] == "auction"], sales=[r for r in rows if r["kind"] == "fixed"],
                           history=trade.history(db, season_id), variants=trade.variants(db, team),
                           info=info, why=lambda p, value: trade.blocked(team, info, p, value))


@bp.post("/<int:season_id>/negocios/<int:listing_id>/<action>")
@player_required
def deal(season_id, listing_id, action):
    validate_csrf()
    db, value = get_db(), request.form.get("valor", type=int)
    _s, team = _mine(db, season_id)
    if action == "comprar":
        _attempt(lambda: trade.take(db, team, listing_id, value), lambda p: f"{trade.label(p)} é do {team['name']}.")
    elif action == "lance":
        sale = _attempt(lambda: trade.bid(db, team, listing_id, value), lambda p: f"Lance de W$ {value} por {trade.label(p)}. O maior lance é seu.")
        if sale and sale["top_id"]:
            notices.outbid(db, sale, team, value)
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
    _attempt(lambda: trade.draw(db, team), lambda count: f"Sorteio feito: {count} jogador{'es' if count != 1 else ''} de alto nível à venda.")
    return redirect(url_for("team_editor.market", season_id=season_id))


def _tactics(season_id, part, build):
    """As duas páginas da tática: salvar, ou mostrar com o que build(formação, elenco) preparou."""
    db = get_db()
    season, team = _mine(db, season_id)
    if request.method == "POST":
        validate_csrf()
        try:      # a página salva sozinha a cada mudança (teamSave)
            store.save_tactics(db, team, request.form.get(part), part)
        except store.EditorError as error:
            return jsonify(error=str(error))
        return jsonify(ok=True)
    everyone, data = store.roster(store.squad(db, team["id"])), None
    players = store.active(everyone)
    if formation.ready(players):
        current = formation.resolve(formation.load(team["tactics"]), players)
        data = {"current": dict(current, lineup=[p["id"] for p in current["lineup"]]), "roles": formation.ROLES,
                "positions": catalog.POSITIONS, "skills": [(catalog.SKILLS[i][1], i) for i in catalog.GAME_ORDER],
                "base": catalog.SKILL_BASE, "feet": catalog.FEET,
                "players": [{k: p[k] for k in ("id", "name", "position", "price", "height", "foot", "skills")} for p in players],
                **build(len(players))}
    return render_template(f"team_editor/{part}.html", season=season, team=team, tab=part, data=data,
                           selling=[p for p in everyone if p["listed"]], info=store.summary(db, team, everyone), rules=formation,
                           radar=[(i, name, "#" + "".join(f"{(color >> s & 31) * 255 // 31:02x}" for s in (0, 5, 10)))
                                  for i, (name, color) in enumerate(formation.RADAR)])


@bp.route("/<int:season_id>/formacao", methods=("GET", "POST"))
@player_required
def tactics(season_id):
    return _tactics(season_id, "formacao", lambda count: {
        "fit": catalog.FIT,
        "schemes": [{"name": name, "roles": (1, *line), "spots": spots, "numbers": formation.shirt_numbers(i, count)}
                    for i, (name, line, spots) in enumerate(formation.SCHEMES)]})


@bp.route("/<int:season_id>/estrategia", methods=("GET", "POST"))
@player_required
def plan(season_id):
    return _tactics(season_id, "estrategia", lambda count: {
        "lineRoles": [formation.roles(i) for i in range(len(formation.SCHEMES))], "uses": formation.KICKER_SKILLS})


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
    return render_template("team_editor/flag.html", season=season, team=team, tab="bandeira",
                           design=json.loads(team["flag_design"] or "null"),
                           info=store.summary(db, team, store.squad(db, team["id"])))


@bp.route("/<int:season_id>/uniformes", methods=("GET", "POST"))
@player_required
def kits(season_id):
    db = get_db()
    season, team = _mine(db, season_id)
    if request.method == "POST":
        validate_csrf()
        _attempt(lambda: store.save_kits(db, team, request.files.get("uniforme1"), request.files.get("uniforme2"),
                                         request.form.get("desenho")), "Uniformes salvos.")
        return redirect(url_for("team_editor.kits", season_id=season_id))
    return render_template("team_editor/kits.html", season=season, team=team, tab="uniformes",
                           design=json.loads(team["kit_design"] or "null"),
                           flag_design=json.loads(team["flag_design"] or "null"),
                           info=store.summary(db, team, store.squad(db, team["id"])))


@bp.get("/mapa-uniforme.bin")
def kit_map():
    path = Path(current_app.config["EDITOR_DIR"]) / "kit-map.bin"
    if not path.exists():
        abort(404)
    return send_file(path, mimetype="application/octet-stream", max_age=3600)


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
    if season["iso_status"] == "running" and season["iso_at"]:
        if datetime.now(timezone.utc) - datetime.fromisoformat(season["iso_at"]) > STALLED:
            return "error", "A geração parou no meio. Gere de novo."
    return season["iso_status"], season["iso_text"]


@admin_bp.get("/")
@login_required
def home():
    db = get_db()
    seasons = db.execute("SELECT s.*, (SELECT COUNT(*) FROM editor_teams t WHERE t.season_id = s.id) AS teams "
                         "FROM editor_seasons s ORDER BY s.id DESC").fetchall()
    counts = {row[0]: row[1] for row in db.execute("SELECT source, COUNT(*) FROM editor_players GROUP BY source")}
    return render_template("team_editor/admin_home.html", seasons=seasons, counts=counts,
                           folder=current_app.config["EDITOR_ISOS_DIR"], max_teams=flags.MAX_TEAMS)


@admin_bp.post("/catalogo")
@login_required
def import_catalog():
    validate_csrf()
    try:
        counts = catalog.import_all(get_db(), current_app.config["EDITOR_ISOS_DIR"], current_app.config["EDITOR_DIR"])
        flash(f"Catálogo lido: {sum(counts.values())} jogadores.", "success")
    except (ValueError, OSError) as error:
        flash(str(error), "error")
    return redirect(url_for("team_editor_admin.home"))


@admin_bp.post("/nova")
@login_required
def create():
    validate_csrf()
    form = request.form
    db = get_db()
    done = _attempt(lambda: store.create_season(db, form.get("nome"), form.get("vagas", type=int)),
                    lambda made: "Temporada criada e aberta para inscrições." + (f" {made[1]} times vieram da anterior." if made[1] else ""))
    if done and done[1]:
        notices.renewals(db, store.season(db, done[0]))
    return redirect(url_for("team_editor_admin.show", season_id=done[0]) if done else url_for("team_editor_admin.home"))


@admin_bp.get("/<int:season_id>")
@login_required
def show(season_id):
    db = get_db()
    season = _season(db, season_id)
    teams = store.teams(db, season_id)
    state, text = _iso_state(season)
    changed = season["iso_status"] == "done" and any(t["updated_at"] > season["iso_at"] for t, _i, _r in teams)
    return render_template("team_editor/admin_season.html", season=season, teams=teams, state=state, state_text=text,
                           ready=sum(info["ready"] for _t, info, _r in teams), changed=changed, max_teams=flags.MAX_TEAMS)


@admin_bp.post("/<int:season_id>/ajustes")
@login_required
def update(season_id):
    validate_csrf()
    form = request.form
    _attempt(lambda: store.update_season(get_db(), season_id, form.get("situacao"),
                                         **{key: form.get(key, type=int) for key, *_rest in store.RULES}), "Temporada atualizada.")
    return redirect(url_for("team_editor_admin.show", season_id=season_id))


@admin_bp.post("/<int:season_id>/time/<int:team_id>/remover")
@login_required
def remove_team(season_id, team_id):
    validate_csrf()
    db = get_db()
    done = store.remove_team(db, season_id, team_id)
    flash("Time removido: os jogadores dele voltaram para o mercado." if done else "Time não encontrado.",
          "success" if done else "error")
    return redirect(url_for("team_editor_admin.show", season_id=season_id))


def _iso_path(app, name):
    return Path(app.config["EDITOR_DIR"]) / "isos" / name


def _generate(app, season_id, teams, name):
    """Roda numa thread: a ISO leva cerca de um minuto na primeira vez."""
    from .build import build
    with app.app_context():
        db = get_db()

        def note(status, percent, text):
            db.execute("UPDATE editor_seasons SET iso_status = ?, iso_percent = ?, iso_text = ?, iso_at = ? WHERE id = ?",
                       (status, percent, text, now(), season_id))
            db.commit()
        try:
            folder, target = Path(app.config["EDITOR_DIR"]), _iso_path(app, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            stadium = folder / "stadium.bin"
            build(Path(app.config["EDITOR_ISOS_DIR"]) / catalog.BASE_ISO, target, teams, folder / "cache",
                  stadium.read_bytes() if stadium.exists() else None,
                  lambda percent, text: note("running", percent, text))
            old = store.season(db, season_id)["iso_name"]
            db.execute("UPDATE editor_seasons SET iso_name = ?, iso_teams = ? WHERE id = ?", (name, len(teams), season_id))
            note("done", 100, "Pronta")
            if old and old != name:
                _iso_path(app, old).unlink(missing_ok=True)
        except Exception as error:  # noqa: BLE001 - o motivo aparece na página
            app.logger.exception("temporada %s: a ISO não foi gerada", season_id)
            note("error", 0, str(error) or type(error).__name__)


@admin_bp.post("/<int:season_id>/gerar")
@login_required
def generate(season_id):
    validate_csrf()
    db = get_db()
    season = _season(db, season_id)
    teams = store.for_build(db, season_id)
    if len(teams) < 2:
        flash("A ISO precisa de pelo menos 2 times completos.", "error")
    elif _iso_state(season)[0] == "running":
        flash("A ISO já está sendo gerada.", "error")
    else:
        db.execute("UPDATE editor_seasons SET iso_status = 'running', iso_percent = 0, iso_text = 'Começando', iso_at = ? "
                   "WHERE id = ?", (now(), season_id))
        db.commit()
        name = f"temporada-{season_id}-{datetime.now(timezone.utc):%Y%m%d%H%M%S}.bin"
        threading.Thread(target=_generate, args=(current_app._get_current_object(), season_id, teams, name), daemon=True).start()
    return redirect(url_for("team_editor_admin.show", season_id=season_id))


@admin_bp.get("/<int:season_id>/progresso")
@login_required
def progress(season_id):
    season = _season(get_db(), season_id)
    state, text = _iso_state(season)
    return jsonify(state=state, percent=season["iso_percent"], text=text)


@admin_bp.get("/<int:season_id>/iso")
@login_required
def download(season_id):
    season = _season(get_db(), season_id)
    path = _iso_path(current_app, season["iso_name"]) if season["iso_name"] else None
    if not path or not path.exists():
        abort(404)
    label = re.sub(r"[^A-Za-z0-9 ._-]", "", season["name"]).strip() or f"Temporada {season_id}"
    return send_file(path, as_attachment=True, download_name=f"WE Camp - {label}.bin", mimetype="application/octet-stream")


@admin_bp.get("/homonimos")
@login_required
def namesakes():
    """Quem divide o mesmo nome: o que é tratado como o mesmo jogador e o que não é."""
    name = catalog.normal(request.args.get("nome", "")) if request.args.get("nome", "").strip() else ""
    groups = {}
    for row in get_db().execute(
            "SELECT * FROM editor_players WHERE search IN (SELECT search FROM editor_players WHERE search LIKE ? ESCAPE '\\' "
            "GROUP BY search HAVING COUNT(*) > 1) ORDER BY search, person_key, price DESC", (like(name),)):
        groups.setdefault(row["search"], []).append(dict(row, skills=json.loads(row["skills"])))
    rows, total = cap(sorted(groups.values(), key=lambda g: -max(p["price"] for p in g)))
    return render_template("team_editor/admin_namesakes.html", groups=rows, total=total)


@admin_bp.post("/homonimos")
@login_required
def namesakes_change():
    validate_csrf()
    change = store.separate if request.form.get("acao") == "separar" else store.unite
    _attempt(lambda: change(get_db(), request.form.get("jogador", type=int)), "Homônimo atualizado.")
    return _back(url_for("team_editor_admin.namesakes"))
