"""As páginas de quem a administração liberou para criar temporadas: as ISOs de mercado, a temporada e o
fechamento do mercado, que gera a ISO e o campeonato."""
import re
from functools import wraps

from flask import abort, current_app, flash, g, jsonify, redirect, render_template, request, session, url_for

from .. import images
from ..db import get_db
from ..players import player_required
from ..security import deny, validate_csrf
from ..tournament import friends, store as tournaments
from ..tournaments import PRIZE_SPLITS
from ..wallet import format_cents, setting
from . import cards, catalog, championship, market, notices, store, trade, voice
from .disc import SQUAD_MAX
from .flags import MAX_TEAMS
from .pages import (MARKET_LIMIT, _attempt, _back, _iso_state, _season, admin_bp, bp, can_manage, card_of, change_namesake, check_base, market_groups, market_origins,
                    market_states, namesake_groups, start_generation)

__all__ = ("admin_bp", "bp")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def permit_required(view):
    """Só quem está liberado (editor_organizers); a view recebe a liberação."""
    @wraps(view)
    @player_required
    def wrapped(*args, **kwargs):
        permit = market.organizer(get_db(), session["player_id"])
        if not permit:
            deny(403)
        return view(permit, *args, **kwargs)
    return wrapped


def manager_required(view):
    """O organizador da temporada ou a administração do site; a view recebe a temporada."""
    @wraps(view)
    def wrapped(season_id, *args, **kwargs):
        season = _season(get_db(), season_id)
        if not can_manage(season):
            deny(403)
        if request.method == "POST":
            validate_csrf()
        return view(season, *args, **kwargs)
    return wrapped


@bp.get("/minhas")
@permit_required
def mine(permit):
    db, me = get_db(), permit["player_id"]
    market.heal(db, current_app._get_current_object(), me)
    seasons = db.execute("SELECT s.*, (SELECT COUNT(*) FROM editor_teams t WHERE t.season_id = s.id) AS teams, "
                         "(SELECT slug FROM tournaments c WHERE c.id = s.tournament_id) AS slug FROM editor_seasons s "
                         "WHERE s.organizer_id = ? ORDER BY s.id DESC", (me,)).fetchall()
    rows = market.sources(db, me)
    return render_template("team_editor/mine.html", permit=permit, seasons=seasons, isos=rows, part=market.PART,
                           has_market=any(row["status"] == "ready" for row in rows),
                           voices={row["key"]: voice.count(market.voice_of(current_app, row["key"])) for row in rows},
                           received={row["key"]: market.received(current_app, row) for row in rows if row["status"] == "uploading"})


# --- ISOs de mercado ---------------------------------------------------------

@bp.post("/mercado/enviar")
@permit_required
def iso_start(permit):
    """Começa ou continua um envio (static/js/market-upload.js): {key, received}."""
    validate_csrf()
    form = request.form
    try:
        row = market.start(get_db(), current_app, permit, form.get("nome"), int(form.get("lendas") == "1"), form.get("arquivo"), form.get("tamanho", type=int))
    except store.EditorError as error:
        return jsonify(error=str(error))
    return jsonify(key=row["key"], received=market.received(current_app, row))


@bp.post("/mercado/<key>/parte")
@permit_required
def iso_part(permit, key):
    validate_csrf()
    db, part = get_db(), request.files.get("parte")
    try:
        done = market.add_part(db, current_app._get_current_object(), market.mine(db, permit["player_id"], key),
                               request.form.get("pos", -1, type=int), part.read(market.PART + 1) if part else b"")
    except store.EditorError as error:
        return jsonify(error=str(error))
    return jsonify(received=done)


@bp.get("/mercado/situacao")
@permit_required
def iso_states(permit):
    db = get_db()
    market.heal(db, current_app._get_current_object(), permit["player_id"])
    return jsonify({row["key"]: row["status"] + row["agent_state"] for row in market.sources(db, permit["player_id"])})


@bp.post("/mercado/<key>/excluir")
@permit_required
def iso_remove(permit, key):
    validate_csrf()
    _attempt(lambda: market.remove(get_db(), current_app, permit["player_id"], key), "ISO excluída.")
    return redirect(url_for("team_editor.mine"))


@bp.route("/homonimos", methods=("GET", "POST"))
@permit_required
def namesakes(permit):
    db = get_db()
    if request.method == "POST":
        validate_csrf()
        change_namesake(db, permit["player_id"])
        return _back(url_for("team_editor.namesakes"))
    rows, total = namesake_groups(db, permit["player_id"])
    g.editor_deck = cards.Deck(db, permit["player_id"])
    return render_template("team_editor/namesakes.html", groups=rows, total=total, data={
        "positions": catalog.POSITIONS, "skills": [name for _short, name in catalog.SKILLS], "order": catalog.GAME_ORDER,
        "base": catalog.SKILL_BASE, "feet": catalog.FEET,
        "players": {p["id"]: dict({k: p[k] for k in ("name", "teams", "position", "price", "height", "foot", "skills")}, card=card_of(p))
                    for group in rows for p in store.roster(group)}})


# --- A temporada -------------------------------------------------------------

def _max_fee(db):
    return setting(db, "torneios_inscricao_max") // 100


def _caps(form):
    """Os limites por time (limite_<store.CAPS>_<catalog.POSITION_GROUPS>), como ficam em squad_caps. Os de habilidade não valem para goleiros."""
    rows = []
    for number, (rule, skill) in enumerate(store.CAPS):
        values = ["" if skill is not None and 0 in positions else form.get(f"limite_{number}_{group}", "").strip()
                  for group, (_title, positions) in enumerate(catalog.POSITION_GROUPS)]
        for value, (title, _positions) in zip(values, catalog.POSITION_GROUPS):
            if value and not (value.isascii() and value.isdigit() and 1 <= int(value) <= SQUAD_MAX):
                raise store.EditorError(f"Limite de {rule} em {title}: de 1 a {SQUAD_MAX}, ou vazio para não ter limite.")
        rows.append([str(int(value)) if value else "" for value in values])
    return ";".join(map(",".join, rows)) if any(map(any, rows)) else ""


def _caps_form(season):
    """squad_caps de volta nos campos do formulário."""
    return {f"limite_{number}_{group}": cap or "" for number, caps in enumerate(store.squad_caps(season)) for group, cap in enumerate(caps)}


def _details(db, form):
    """O formulário da temporada conferido (store.DETAILS), sem a imagem."""
    start, end = form.get("inicio", ""), form.get("fim", "")
    if not DATE_RE.match(start) or not DATE_RE.match(end):
        raise store.EditorError("Informe a data de início e a de fim.")
    if end < start:
        raise store.EditorError("A data de fim não pode ser antes da de início.")
    if form.get("acesso") not in tournaments.ACCESS_MODES:
        raise store.EditorError("Escolha quem pode se inscrever.")
    fee, limit = form.get("inscricao", 0, type=int), _max_fee(db)
    if not 0 <= fee <= limit:
        raise store.EditorError(f"Inscrição: de W$ 0 a W$ {limit}.")
    split = form.get("premio") if fee else PRIZE_SPLITS[0]      # sem inscrição não há o que dividir
    if split not in PRIZE_SPLITS:
        raise store.EditorError("Escolha a divisão do prêmio.")
    return {"name": form.get("nome"), "starts_on": start, "ends_on": end, "access": form["acesso"], "legs": 2 if form.get("volta") else 1,
            "entry_fee": fee, "prize_split": split, "scorer_prize": int(bool(form.get("artilheiros"))),
            "shared_players": int(bool(form.get("repetidos"))), "squad_caps": _caps(form)}


def _image():
    upload = request.files.get("imagem")
    try:
        return images.save("torneio", upload) if upload and upload.filename else None
    except images.ImageError as error:
        raise store.EditorError(str(error)) from error


def _form_context(db, organizer_id):
    return {"max_fee": _max_fee(db), "splits": PRIZE_SPLITS, "access_modes": tournaments.ACCESS_MODES,
            "candidates": friends.candidates(db, organizer_id, friends_only=True)}


def _invite(db, season_id):
    season = store.season(db, season_id)
    people = store.invite(db, season, [int(v) for v in request.form.getlist("invite_ids") if v.isdigit()])
    organizer = db.execute("SELECT username FROM players WHERE id = ?", (season["organizer_id"],)).fetchone()[0]
    notices.invites(season, organizer, people)
    return len(people)


@bp.route("/nova", methods=("GET", "POST"))
@permit_required
def new(permit):
    db, me = get_db(), permit["player_id"]
    if not any(row["status"] == "ready" for row in market.sources(db, me)):
        flash("Envie pelo menos uma ISO de mercado antes de criar a temporada.", "error")
        return redirect(url_for("team_editor.mine"))
    if request.method == "POST":
        validate_csrf()

        def create():
            details = _details(db, request.form)
            details["image"] = _image()
            try:
                return store.create_season(db, me, details)
            except store.EditorError:
                images.delete("torneio", details["image"])
                raise
        done = _attempt(create, lambda made: "Temporada criada e aberta para inscrições."
                        + (f" {made[1]} times vieram da anterior." if made[1] else ""))
        if done:
            if done[1]:
                notices.renewals(db, store.season(db, done[0]))
            _invite(db, done[0])
            return redirect(url_for("team_editor.manage", season_id=done[0]))
    old = db.execute("SELECT s.*, (SELECT COUNT(*) FROM editor_teams t WHERE t.season_id = s.id) AS teams FROM editor_seasons s "
                     "WHERE s.organizer_id = ? ORDER BY s.id DESC LIMIT 1", (me,)).fetchone()
    form = request.form or {"volta": 1, **({"repetidos": old["shared_players"], **_caps_form(old)} if old else {})}
    return render_template("team_editor/new.html", form=form, old=old, invited=set(request.form.getlist("invite_ids", type=int)),
                           **_form_context(db, me))


@bp.get("/<int:season_id>/gerenciar")
@manager_required
def manage(season):
    db = get_db()
    state, text = _iso_state(season)
    teams, ready, out = store.teams(db, season["id"]), [], []
    if not season["tournament_id"] and state != "running":
        ready, out = championship.preview(db, season["id"])
    invited = {row[0]: "pending" for row in db.execute("SELECT player_id FROM editor_invites WHERE season_id = ?", (season["id"],))}
    invited.update({team["player_id"]: "enrolled" for team, _i, _r in teams})
    slug = db.execute("SELECT slug FROM tournaments WHERE id = ?", (season["tournament_id"],)).fetchone()
    form = {"nome": season["name"], "inicio": season["starts_on"], "fim": season["ends_on"], "acesso": season["access"],
            "volta": season["legs"] == 2, "inscricao": season["entry_fee"], "premio": season["prize_split"], "artilheiros": season["scorer_prize"],
            "repetidos": season["shared_players"], **_caps_form(season)}
    return render_template("team_editor/manage.html", season=season, teams=teams, ready=ready, out=out, state=state, state_text=text,
                           invited=invited, slug=slug and slug[0], form=form, max_teams=MAX_TEAMS, locked=store.locked(season), **_form_context(db, season["organizer_id"]))


def _to_manage(season):
    return redirect(url_for("team_editor.manage", season_id=season["id"]))


@bp.post("/<int:season_id>/editar")
@manager_required
def edit(season):
    db = get_db()

    def change():
        details = _details(db, request.form)
        image = _image()
        if image:
            details["image"] = image
        try:
            store.update_details(db, season["id"], details)
        except store.EditorError:
            images.delete("torneio", image)
            raise
        if image:
            images.delete("torneio", season["image"])
    _attempt(change, "Temporada atualizada.")
    return _to_manage(season)


@bp.post("/<int:season_id>/convidar")
@manager_required
def invite(season):
    if season["status"] != "open":
        abort(400)
    count = _invite(get_db(), season["id"])
    flash(f"{count} convite{'s enviados' if count != 1 else ' enviado'}." if count else "Marque pelo menos um amigo que ainda não foi convidado.",
          "success" if count else "error")
    return _to_manage(season)


@bp.post("/<int:season_id>/time/<int:team_id>/remover")
@manager_required
def team_remove(season, team_id):
    _attempt(lambda: store.remove_team(get_db(), season["id"], team_id), "Time removido: os jogadores dele voltaram para o mercado.")
    return _to_manage(season)


# --- O elenco dos outros e os preços -------------------------------------------

def _players(season, team=None):
    """O mercado visto por quem administra: com team, para mexer no elenco dele; sem, só para corrigir preços."""
    db = get_db()
    groups, locked, state = market_groups(db, season, state="" if team else "todos")
    squad = store.squad(db, team["id"]) if team else []
    info = store.summary(db, team, squad) if team else None
    return render_template(
        "team_editor/players.html", season=season, team=team, info=info, players=store.roster(squad), groups=groups, locked=locked, state=state,
        states=market_states(season, team), limit=MARKET_LIMIT, origins=market_origins(db, season), variants=trade.variants(db, team) if team else {},
        selling={row["catalog_id"]: row for row in trade.listings(db, season["id"]) if row["seller_id"] == team["id"]} if team else {},
        why=lambda p: trade.no_place(info, p), rule=catalog.price)


def _other_team(season, team_id):
    """O time que o organizador vai mexer. O dele não entra: ele compra e vende como todo mundo."""
    team = get_db().execute("SELECT t.*, p.username AS owner FROM editor_teams t JOIN players p ON p.id = t.player_id "
                            "WHERE t.id = ? AND t.season_id = ?", (team_id, season["id"])).fetchone() or abort(404)
    if "user_id" not in session and team["player_id"] == session.get("player_id"):
        flash("No seu próprio time, use o Mercado e a aba Elenco, como os outros participantes.", "error")
        abort(redirect(url_for("team_editor.squad", season_id=season["id"])))
    return team


@bp.get("/<int:season_id>/gerenciar/jogadores")
@manager_required
def prices(season):
    return _players(season)


@bp.get("/<int:season_id>/gerenciar/time/<int:team_id>")
@manager_required
def team_players(season, team_id):
    team = _other_team(season, team_id)
    if season["status"] != "open":
        return redirect(url_for("team_editor.team_page", season_id=season["id"], team_id=team_id))
    return _players(season, team)


@bp.post("/<int:season_id>/gerenciar/time/<int:team_id>/<any(incluir, remover):action>")
@manager_required
def team_player(season, team_id, action):
    db, team, chosen = get_db(), _other_team(season, team_id), request.form.get("jogador", type=int)
    if action == "incluir":
        _attempt(lambda: trade.give(db, team, chosen), lambda p: f"{trade.label(p)} entrou no {team['name']}, sem custo.")
    else:
        _attempt(lambda: trade.take_out(db, team, chosen), lambda done: f"{trade.label(done[0])} saiu do {team['name']}. "
                 + (f"{team['owner']} recebeu {format_cents(done[1])} de volta." if done[1] else "Não havia valor a devolver."))
    return _back(url_for("team_editor.team_players", season_id=season["id"], team_id=team_id))


@bp.post("/<int:season_id>/gerenciar/preco")
@manager_required
def price(season):
    value = request.form.get("valor", type=int)
    _attempt(lambda: store.set_price(get_db(), season["organizer_id"], request.form.get("jogador", type=int), value),
             lambda p: f"{trade.label(p)} agora custa W$ {value}.")
    return _back(url_for("team_editor.prices", season_id=season["id"]))


@bp.post("/<int:season_id>/fechar")
@manager_required
def close(season):
    """Fecha o mercado: a ISO é gerada em segundo plano e, com ela pronta, nasce o campeonato."""
    def shut():
        check_base()
        return championship.close(get_db(), season["id"])
    teams = _attempt(shut, "Mercado fechado. A ISO está sendo gerada, e depois o campeonato é criado.")
    if teams:
        start_generation(season["id"], teams)
    return _to_manage(season)


@bp.get("/<int:season_id>/progresso")
@manager_required
def progress(season):
    state, text = _iso_state(season)
    return jsonify(state=state, percent=season["iso_percent"], text=text)
