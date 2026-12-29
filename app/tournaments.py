"""Portal de torneios (/torneios) e a administração dele (/admin/torneios).

Qualquer jogador logado cria um torneio e vira o organizador dele: abre as
inscrições, sorteia, lança e corrige resultados, gera as fases e encerra. O
Admin WE Camp (tabela `users`) pode tudo em qualquer torneio e mantém os
valores do W$ (app/wallet.py). Os jogos são fixos (app/tournament/games.py).

Regras dos formatos em app/tournament/ (engine/formats/store).
"""
import hashlib
import json
import re
import secrets
import sqlite3
import time
from datetime import date, datetime
from functools import wraps
from pathlib import Path
from unicodedata import normalize
from urllib.parse import urlsplit

from flask import (abort, Blueprint, current_app, flash, g, jsonify, redirect, render_template, request,
                   send_from_directory, session, url_for)
from markupsafe import Markup

from . import images
from .accounts import absolute_url
from .db import get_db, now
from .players import player_required
from .public import SHARE_IMAGE
from .security import deny, login_required, validate_csrf
from .storage import attachment_header
from .timeutil import format_local
from .tournament import (changes, editors, engine, formats, free, friendly, friends, games as game_catalog, iso,
                         iso_catalog, messages, notify, reports, result_card, stats, store, xp)
from .tournament.store import TournamentError
from .tournament.teams import KINDS as TEAM_KINDS, TEAM_MODES, generated_badge
from .wallet import (KINDS, MONEY_SETTINGS, SETTING_LABELS, SIGNED_SETTINGS, InsufficientFunds, ensure_wallet,
                     format_cents, parse_cents, post, setting)

bp = Blueprint("tournaments", __name__, url_prefix="/torneios")
admin_bp = Blueprint("tournaments_admin", __name__, url_prefix="/admin/torneios")

STATUS_LABELS = {"draft": "Rascunho", "registration": "Inscrições abertas", "running": "Em andamento",
                 "finished": "Encerrado", "cancelled": "Cancelado"}
PRIZE_SPLITS = ("60,30,10", "50,30,20", "70,20,10", "100,0,0")


def slugify(value):
    value = normalize("NFKD", value).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", value).strip("-")[:60] or "torneio"


def _int_or_none(value):
    value = (value or "").strip()
    if value == "":
        return None
    try:
        return int(value)
    except ValueError:
        raise TournamentError("Use só números no placar.")


def is_admin():
    return "user_id" in session


def _dates(form):
    """Datas prováveis de início e fim (AAAA-MM-DD do <input type=date>), opcionais."""
    values = []
    for key, label in (("starts_on", "início"), ("ends_on", "fim")):
        raw = (form.get(key) or "").strip()
        try:
            values.append(date.fromisoformat(raw).isoformat() if raw else None)
        except ValueError:
            raise TournamentError(f"Data provável de {label} inválida.")
    if values[0] and values[1] and values[1] < values[0]:
        raise TournamentError("O fim provável não pode ser antes do início.")
    return values


@bp.app_template_filter("date_br")
def date_br(value):
    """AAAA-MM-DD -> DD/MM/AAAA."""
    return f"{value[8:10]}/{value[5:7]}/{value[:4]}" if value else ""


# Jogo decidido por WO (desistência - store.withdraw_running): o quadradinho
# escreve "WO" na cor do V (WV, venceu) ou do D (WD, perdeu) - engine.form_letter.
_WO_TITLES = {engine.WO_WIN: "Vitória por WO", engine.WO_LOSS: "Derrota por WO"}


@bp.app_template_filter("ved_label")
def ved_label(letter):
    """O texto do quadradinho V/E/D: "WO" no jogo decidido por WO."""
    return "WO" if letter in _WO_TITLES else letter


@bp.app_template_filter("ved_title")
def ved_title(letter):
    """O balão do quadradinho de WO ("Vitória por WO" / "Derrota por WO"), ou ""."""
    return _WO_TITLES.get(letter, "")


SCORE_TIPS = {
    "scheduled": "Ainda sem resultado",
    "reported": "Placar reportado por um jogador: aguardando a confirmação do adversário",
    "confirmed": "Resultado confirmado",
    "disputed": "Placar contestado: aguardando quem reportou aceitar a correção ou o organizador decidir",
    "partial": "Agregado parcial: os 2 jogos ainda não foram confirmados",
    "live": "Ao vivo: placar lido do jogo pelo RetroArch TIERES, ainda precisa ser confirmado entre os jogadores",
}


# Global (e não context processor): os macros importados com {% from %} só
# enxergam os globais do Jinja.
bp.record_once(lambda state: state.app.jinja_env.globals.update(
    score_tips=SCORE_TIPS, game_cover=game_catalog.cover_url,
    # Convite para a partida (tournament/messages.py, templates/tournaments/_messages.html).
    invite_period=messages.period_text,
    invite_rules={"min": messages.TEXT_MIN, "max": messages.TEXT_MAX, "hours": messages.RESEND_HOURS}))


@bp.app_template_global()
def player_rank(player_id):
    """Rank (F a A), XP e barra até o próximo rank do jogador (tournament/xp.py)."""
    return xp.info(player_id)


@bp.app_template_global()
def match_xp(match_id, player_id):
    """XP que o jogador ganhou (+) ou perdeu (-) numa partida confirmada, ou None."""
    return xp.match_deltas(match_id).get(player_id)


@bp.app_template_global()
def match_tripled(match_id):
    """Na partida, quem saiu no meio perdeu o triplo de XP?"""
    return xp.match_tripled(match_id)


@bp.app_template_global()
def friendly_xp(friendly_id):
    """XP do amistoso que valeu (a soma dos jogos - xp.friendly_deltas), ou None."""
    return xp.friendly_deltas(friendly_id)


@bp.app_template_global()
def history_url(row):
    """Link de uma linha do histórico (stats.history / all_history): o jogo do
    torneio, o amistoso ou a partida livre - a página do placar final para os
    dois jogadores de uma interrompida, o card do Ao vivo para os outros."""
    if row["kind"] == "a":
        return url_for("tournaments.friendly_show", friendly_id=row["match_id"])
    if row["kind"] == free.KIND:
        if row["interrupted"] and session.get("player_id") in (row["player_id"], row["opponent_id"]):
            return url_for("tournaments.free_match", live_id=row["match_id"])
        return url_for("live.index", partida=row["match_id"])
    return url_for("tournaments.match", slug=row["slug"], match_id=row["match_id"])


@bp.app_template_global()
def friendly_tiebreak(row):
    """A regra do desempate do amistoso (formats.TIEBREAKS), ou None sem ela."""
    return friendly.tiebreak_choice(row)


@bp.app_template_global()
def friendly_tie_notice(row):
    """O amistoso aceito com regra do desempate ainda sem vencedor, entre uma
    sessão e outra: os jogos combinados que faltam ("Jogos: 1 de 3 - faltam 2.")
    ou a soma empatada esperando o desempate (como fica a decisão). None fora disso."""
    from . import live
    choice = friendly.tiebreak_choice(row)
    if not choice or row["status"] != "accepted":
        return None
    games = live._friendly_pending_games(get_db(), row["id"])
    if not games or any(g["status"] == "live" for g in games):
        return None
    nicks = (row["home_name"], row["away_name"])
    scores, _ = live._friendly_game_scores(get_db(), nicks, games)
    plan = live._friendly_plan(games, scores, nicks, choice, friendly.games_count(row))
    if plan["decided"] or not plan["played"]:
        return None
    if plan["next"]:
        return live.friendly_tie_notice(choice, plan["total"]) + " Joguem o desempate na próxima partida."
    left = plan["count"] - plan["played"]
    return "Jogos: %d de %d (soma %d x %d) - %s." % (plan["played"], plan["count"], plan["total"][0], plan["total"][1],
                                                    "falta 1 jogo" if left == 1 else "faltam %d jogos" % left)


@bp.app_template_global()
def friendly_deadline(row):
    """Até quando o placar de amistoso lido do jogo espera os jogadores."""
    return friendly.deadline(get_db(), row)


@bp.app_template_global()
def reported_score(match):
    """Último placar reportado de um jogo ainda não confirmado (para exibir
    antes da confirmação), com cache por requisição."""
    if match["status"] not in ("reported", "disputed"):
        return None
    cache = g.setdefault("reported_scores", {})
    if match["id"] not in cache:
        cache[match["id"]] = reports.last_report(get_db(), match["id"])
    return cache[match["id"]]


def can_manage(tournament):
    return is_admin() or session.get("player_id") == tournament["organizer_id"]


def can_edit(tournament):
    """Quem gerencia e os ajudantes do campeonato (tournament/editors.py), que
    mexem só nos dados, na imagem e na ISO."""
    return can_manage(tournament) or editors.is_helper(get_db(), "tournament", tournament["id"],
                                                       session.get("player_id"))


def _load(slug, private_ok=False):
    """O campeonato da URL, ou 404. "Somente para amigos" só existe para quem pode
    vê-lo (can_view); com private_ok ele vem assim mesmo, e quem chama cuida do
    que mostra a quem não é amigo (a página do campeonato - show)."""
    db = get_db()
    tournament = db.execute(
        "SELECT t.*, g.name AS game_name, g.platform, g.code AS game_code, p.username AS organizer_name "
        "FROM tournaments t "
        "JOIN game_titles g ON g.id = t.game_title_id JOIN players p ON p.id = t.organizer_id WHERE t.slug = ?",
        (slug,)).fetchone()
    if tournament is None:
        abort(404)
    # Escondido (rascunho de outro, "Somente para amigos" de quem não é amigo):
    # sem login, pede o login (o organizador ou o amigo pode só não ter entrado).
    if tournament["status"] == "draft" and not can_manage(tournament):
        deny(404)
    if tournament["friends_only"] and not private_ok and not can_view(db, tournament):
        deny(404)
    return tournament


def can_view(db, tournament):
    """Torneio privado ("Somente para amigos" ou "Somente convidados"): só o organizador (e o
    admin), os ajudantes, quem já está inscrito e os amigos dele (ou, no Somente convidados,
    os convidados) entram nele - store.private_member. Os outros não o veem nas listas; com o
    link, veem só o aviso de campeonato privado e os dados da Visão geral (show)."""
    me = session.get("player_id")
    if not tournament["friends_only"] or can_manage(tournament):
        return True
    return bool(me) and (store.private_member(db, tournament, me)
                         or editors.is_helper(db, "tournament", tournament["id"], me))


_FRIEND_OF_ORGANIZER = ("EXISTS (SELECT 1 FROM friendships f WHERE f.status = 'accepted' AND "
                        "((f.requester_id = t.organizer_id AND f.addressee_id = ?) "
                        "OR (f.addressee_id = t.organizer_id AND f.requester_id = ?)))")
_ENROLLED = "t.id IN (SELECT tournament_id FROM tournament_entries WHERE ? IN (player_id, partner_id))"
_HELPER = "t.id IN (SELECT tournament_id FROM tournament_editors WHERE player_id = ?)"
_INVITED = "t.id IN (SELECT tournament_id FROM tournament_invites WHERE player_id = ?)"
# Quem vê o privado nas listas além de quem criou, dos inscritos e dos ajudantes (can_view): os amigos
# de quem criou (Somente amigos) ou os convidados (Somente convidados). Dois parâmetros: o jogador.
_PRIVATE_GUEST = f"((t.invite_only = 0 AND {_FRIEND_OF_ORGANIZER}) OR (t.invite_only = 1 AND {_INVITED}))"


def manager_required(view):
    @wraps(view)
    def wrapped(slug, *args, **kwargs):
        tournament = _load(slug)
        if not can_manage(tournament):
            deny(403)
        if request.method == "POST":
            validate_csrf()
        return view(tournament, *args, **kwargs)
    return wrapped


def editor_required(view):
    """Como manager_required, mas também para os ajudantes (can_edit)."""
    @wraps(view)
    def wrapped(slug, *args, **kwargs):
        tournament = _load(slug)
        if not can_edit(tournament):
            deny(403)
        if request.method == "POST":
            validate_csrf()
        return view(tournament, *args, **kwargs)
    return wrapped


def _run(action, tournament, success, *args):
    """Executa uma ação do store com commit/rollback e mensagem."""
    db = get_db()
    try:
        action(db, store.get_tournament(db, tournament["id"]), *args)
        db.commit()
        if success:
            flash(success, "success")
        return True
    except (TournamentError, InsufficientFunds, ValueError) as error:
        db.rollback()
        flash(str(error), "error")
        return False


# --- Telas de leitura ---------------------------------------------------------

def team_image(team):
    """URL da imagem de um time (linha de `teams`): seleção com a bandeira, clube
    com o escudo (da base ou enviado pelo admin), ou o escudo gerado."""
    if team is None:
        return generated_badge("?")
    if team["flag"]:
        return url_for("static", filename="flags/" + team["flag"])
    logo = team["logo"] or ""
    if logo.startswith("base:"):
        return url_for("static", filename="teams/" + logo[5:])
    if logo.startswith("upload:"):
        return url_for("tournaments.team_logo", filename=logo[7:])
    if team["flag"]:
        return url_for("static", filename="flags/" + team["flag"])
    return generated_badge(team["name"])


def _crests(names):
    """entry_id -> só o escudo (para as linhas curtas da chave)."""
    crests = {}
    for entry_id, label in names.items():
        match = re.search(r'<img class="crest" src="([^"]+)"', str(label))
        crests[entry_id] = Markup('<img class="crest" src="{}" alt="" loading="lazy">').format(match.group(1)) \
            if match else label
    return crests


def _entry_html(username, gave_up, team_name="", team=None):
    """Escudo, time e jogador embaixo (ou só o jogador, sem time). team: a linha
    de teams (nome, escudo e bandeira) ou None - time digitado fora da base."""
    if not team_name:
        return Markup('<span class="entry"><span class="entry-name">{}{}</span></span>').format(username, gave_up)
    image = team_image(team) if team is not None and team["name"] else generated_badge(team_name)
    return Markup('<span class="entry"><img class="crest" src="{}" alt="" loading="lazy">'
                  '<span class="entry-name"><span>{}</span><small>{}{}</small></span></span>').format(image, team_name, username,
                                                                                       gave_up)


def _names(db, tournament):
    """entry_id -> HTML com escudo, time e jogador (ou só o jogador). Quem
    desistiu (store.withdraw_running) leva a marca "desistiu".
    Campeonato com um time diferente a cada rodada (team_mode 'round'): a
    inscrição é só o jogador, e cada lado de jogo com o time já conhecido
    (store.set_match_teams) tem o seu, "m<jogo>h"/"m<jogo>a" -> HTML com o time
    daquele jogo (side_name)."""
    rows = db.execute(
        "SELECT e.id, e.team_name, e.withdrawn_at, p.username, pp.username AS partner_username, t.name, t.logo, t.flag "
        "FROM tournament_entries e JOIN players p ON p.id = e.player_id LEFT JOIN players pp ON pp.id = e.partner_id "
        "LEFT JOIN teams t ON t.id = e.team_id WHERE e.tournament_id = ?",
        (tournament["id"],)).fetchall()
    names, players = {}, {}
    for row in rows:
        gave_up = Markup(' <span class="gave-up" title="Desistiu do campeonato">desistiu</span>') \
            if row["withdrawn_at"] else ""
        # Campeonato de duplas: os dois jogadores da equipe ("A & B").
        username = store.players_label(row["username"], row["partner_username"])
        players[row["id"]] = (username, gave_up)
        names[row["id"]] = _entry_html(username, gave_up, row["team_name"], row)
    # Dupla do grupo (Fase em duplas só no mata-mata): "p<inscrição da dupla>" -> o grupo com os dois
    # ("Nordeste" e "A & B" embaixo); os jogos dela, com o time de cada partida, como no modo 'round'.
    pair_rows = _pair_names(db, tournament)
    for entry_id, (group_name, label) in pair_rows.items():
        players[entry_id] = (label, players.get(entry_id, ("", ""))[1])
        names[f"p{entry_id}"] = _entry_html(label, players[entry_id][1], group_name)
    if tournament["team_mode"] == "round" or pair_rows:
        for row in db.execute(
                "SELECT m.id, m.home_entry_id, m.away_entry_id, m.home_team_name, m.away_team_name, "
                "m.home_mate_id, m.away_mate_id, "
                "ht.name AS home_name, ht.logo AS home_logo, ht.flag AS home_flag, "
                "at.name AS away_name, at.logo AS away_logo, at.flag AS away_flag FROM tournament_matches m "
                "JOIN tournament_stages s ON s.id = m.stage_id LEFT JOIN teams ht ON ht.id = m.home_team_id "
                "LEFT JOIN teams at ON at.id = m.away_team_id "
                "WHERE s.tournament_id = ? AND (m.home_team_name != '' OR m.away_team_name != '')",
                (tournament["id"],)):
            if tournament["team_mode"] != "round" and not store.has_mates(row):
                continue
            for side in ("home", "away"):
                player = players.get(row[side + "_entry_id"])
                if player and row[side + "_team_name"]:
                    team = {key: row[f"{side}_{key}"] for key in ("name", "logo", "flag")}
                    names[f"m{row['id']}{side[0]}"] = _entry_html(*player, row[side + "_team_name"], team)
    return names


def _pair_names(db, tournament):
    """As duplas do grupo do mata-mata: {inscrição da dupla: (nome do grupo, "A & B")}
    - as inscrições dos confrontos do mata-mata, com o grupo delas na fase de grupos."""
    if not store.has_ko_pairs(tournament):
        return {}
    rows = db.execute(
        "SELECT DISTINCT e.id, g.name AS group_name, p.username, mp.username AS mate FROM tournament_stages k "
        "JOIN tournament_ties t ON t.stage_id = k.id JOIN tournament_entries e ON e.id IN (t.entry_a, t.entry_b) "
        "JOIN players p ON p.id = e.player_id LEFT JOIN tournament_entries m ON m.pair_entry_id = e.id "
        "LEFT JOIN players mp ON mp.id = m.player_id "
        "LEFT JOIN tournament_group_members gm ON gm.entry_id = e.id "
        "LEFT JOIN tournament_groups g ON g.id = gm.group_id "
        "WHERE k.tournament_id = ? AND k.kind = 'knockout'", (tournament["id"],)).fetchall()
    return {row["id"]: (row["group_name"] or "", store.players_label(row["username"], row["mate"])) for row in rows}


@bp.app_template_global()
def side_name(names, m, side):
    """Um lado do jogo (side 'home'/'away') como _names o monta: no campeonato
    com um time diferente a cada rodada (e nos jogos da dupla do grupo), com o
    time usado nele; a dupla do grupo, com o grupo e os dois jogadores."""
    entry_id = m[side + "_entry_id"]
    # (A dupla só no mata-mata: nos jogos de grupo, o 1º é ele sozinho.)
    knockout = "tie_id" in m.keys() and m["tie_id"]
    return (names.get(f"m{m['id']}{side[0]}") or (names.get(f"p{entry_id}") if knockout else None)
            or names.get(entry_id, ""))


@bp.app_template_global()
def entry_name(names, entry_id):
    """Uma inscrição na chave do mata-mata: a dupla do grupo (Fase em duplas só
    no mata-mata) ou a inscrição como _names a monta."""
    return names.get(f"p{entry_id}") or names.get(entry_id, "")


def _provisional(db, tournament, live_table):
    """Placares ainda não confirmados que a tabela soma (marcados como tal):
    jogos rolando agora (Ao vivo) e placares reportados esperando confirmação
    (pelos jogadores ou lidos do jogo). {jogo: (gols do mandante, do visitante)}"""
    scores = {}
    for row in db.execute(
            "SELECT m.id FROM tournament_matches m JOIN tournament_stages s ON s.id = m.stage_id "
            "WHERE s.tournament_id = ? AND s.status = 'running' AND m.status = 'reported'", (tournament["id"],)):
        reported = reports.last_report(db, row["id"])
        if reported and reported["home_goals"] is not None:
            scores[row["id"]] = (reported["home_goals"], reported["away_goals"])
    scores.update(live_table["matches"])
    return scores


def _live_table_view(db, tournament):
    """A aba Tabela de campeonato em andamento: os jogos ao vivo (app/live.py)
    e as fases com os placares não confirmados somados."""
    from . import live
    live_table = live.tournament_live(db, tournament["id"])
    return live_table, _stage_views(db, tournament, _provisional(db, tournament, live_table))


def _stage_views(db, tournament, provisional=None):
    """Fases com tabelas, jogos por rodada e chaves, prontas para o template.
    provisional: placares não confirmados que as tabelas somam (_provisional)."""
    views = []
    for stage in store.stages_of(db, tournament["id"]):
        matches = db.execute("SELECT * FROM tournament_matches WHERE stage_id = ? ORDER BY round, tie_id, leg, id",
                             (stage["id"],)).fetchall()
        view = {"stage": stage, "settings": store.settings_of(stage), "rounds": [], "groups": [], "bracket": [],
                "highlight": 0, "playoff": 0, "match_ids": [m["id"] for m in matches], "round_cards": None,
                # Quem joga na fase (o filtro por jogador ou time da aba Jogos, um por fase).
                "entry_ids": {e for m in matches for e in (m["home_entry_id"], m["away_entry_id"])},
                "tie_trophies": {}, "match_trophies": {},
                "pending": any(m["status"] in ("reported", "disputed") for m in matches)}
        rounds = {}
        for match in matches:
            rounds.setdefault(match["round"], []).append(match)
        if stage["kind"] == "knockout":
            ties = db.execute("SELECT * FROM tournament_ties WHERE stage_id = ? ORDER BY round, is_third_place, "
                              "position", (stage["id"],)).fetchall()
            last = max(t["round"] for t in ties)
            # Campeonato encerrado: os troféus (1º, 2º e 3º lugar) ao lado dos times na final e
            # na disputa de 3º lugar - na chave (por confronto) e na aba Jogos (por jogo).
            if tournament["status"] == "finished":
                places = {row["id"]: row["final_position"] for row in store.entries_of(db, tournament["id"])
                          if row["final_position"]}
                for tie in ties:
                    won = {e: places[e] for e in (tie["entry_a"], tie["entry_b"]) if e and places.get(e)}
                    if tie["round"] == last and won:
                        view["tie_trophies"][tie["id"]] = won
                        for match in matches:
                            if match["tie_id"] == tie["id"]:
                                view["match_trophies"][match["id"]] = won
            # Repescagem: confronto que recebe o perdedor de outro (fora a disputa de 3º).
            feeders = {t["loser_next_tie_id"]: t for t in ties if t["loser_next_tie_id"]}
            # Confrontos vazios (Ordem dinâmica do mata-mata - store._build_bracket): os da 1ª rodada
            # sem ninguém e os que só eles alimentam; o lado que vem de um deles é "vaga vazia".
            empty, empty_slots = set(), {}
            for tie in sorted((t for t in ties if not t["is_third_place"]), key=lambda t: t["round"]):
                if tie["round"] == 1:
                    if tie["is_bye"] and not tie["entry_a"] and not tie["entry_b"]:
                        empty.add(tie["id"])
                        empty_slots[tie["id"]] = {"a", "b"}
                    continue
                sides = {t["next_slot"] for t in ties if t["next_tie_id"] == tie["id"] and t["id"] in empty}
                if sides:
                    empty_slots[tie["id"]] = sides
                    if sides == {"a", "b"}:
                        empty.add(tie["id"])
            # Quem passa direto por não ter adversário (confronto is_bye com um jogador só): o card aparece
            # com "Sem adversário" e o aviso de que ele segue para a fase seguinte.
            usernames = {row["id"]: row["username"] for row in store.entries_of(db, tournament["id"])}
            per_round = {}
            for tie in ties:
                per_round.setdefault(tie["round"], []).append(tie)
            for round_no in sorted(per_round):
                main = [t for t in per_round[round_no] if not t["is_third_place"]]
                name = engine.round_name(len(main), view["settings"].get("first_round_name"), round_no == 1)
                items = []
                for tie in per_round[round_no]:
                    # Os jogos de desempate (store._sync_deciders) ficam à parte, abaixo do confronto.
                    legs = [m for m in matches if m["tie_id"] == tie["id"] and not m["decider"]]
                    deciders = [m for m in matches if m["tie_id"] == tie["id"] and m["decider"]]
                    aggregate = None
                    if tie["legs"] == 2 and legs and all(m["status"] == "confirmed" for m in legs):
                        aggregate = {tie["entry_a"]: 0, tie["entry_b"]: 0}
                        for m in legs:
                            aggregate[m["home_entry_id"]] += m["home_goals"]
                            aggregate[m["away_entry_id"]] += m["away_goals"]
                    feeder = None if tie["is_third_place"] else feeders.get(tie["id"])
                    alone = [e for e in (tie["entry_a"], tie["entry_b"]) if e]
                    items.append({"tie": tie, "legs": legs, "aggregate": aggregate, "deciders": deciders,
                                  "passes": usernames.get(alone[0]) if tie["is_bye"] and len(alone) == 1 else None,
                                  "empty_slots": empty_slots.get(tie["id"], set()),
                                  "label": "Disputa de 3º lugar" if tie["is_third_place"] else
                                  "Repescagem" if feeder else "Confronto vazio" if tie["id"] in empty else None,
                                  "waits_for": None if not feeder else "perdedor do confronto " + (
                                      "abaixo" if feeder["position"] > tie["position"] else "acima")})
                view["bracket"].append({"name": name, "round": round_no, "items": items, "is_last": round_no == last})
            names = {r["round"]: r["name"] for r in view["bracket"]}
            # Jogos da repescagem num bloco próprio, logo depois da rodada deles.
            repechage = {tid for tid in feeders if not any(t["id"] == tid and t["is_third_place"] for t in ties)}
            for round_no in list(rounds):
                waiting = [m for m in rounds[round_no] if m["tie_id"] in repechage]
                if waiting:
                    rounds[round_no] = [m for m in rounds[round_no] if m["tie_id"] not in repechage]
                    rounds[round_no + 0.5] = waiting
                    names[round_no + 0.5] = "Repescagem"
                    if not rounds[round_no]:
                        del rounds[round_no]
            # Os jogos de desempate num bloco próprio, logo depois da rodada (ou da repescagem) deles.
            for round_no in list(rounds):
                extra = [m for m in rounds[round_no] if m["decider"]]
                if extra:
                    rounds[round_no] = [m for m in rounds[round_no] if not m["decider"]]
                    rounds[round_no + 0.1] = extra
                    names[round_no + 0.1] = names.get(round_no, f"Rodada {round_no}") + " · Desempate"
                    if not rounds[round_no]:
                        del rounds[round_no]
            # A disputa de 3º lugar num bloco próprio, logo antes da final: o bloco "Final" só com a final.
            third = {t["id"] for t in ties if t["is_third_place"]}
            for round_no in list(rounds):
                playoff = [m for m in rounds[round_no] if m["tie_id"] in third]
                if playoff:
                    rounds[round_no] = [m for m in rounds[round_no] if m["tie_id"] not in third]
                    rounds[round_no - 0.25] = playoff
                    names[round_no - 0.25] = "Disputa de 3º lugar" + (" · Desempate" if playoff[0]["decider"] else "")
                    if not rounds[round_no]:
                        del rounds[round_no]
        else:
            for group, table in store.group_tables(db, stage["id"], provisional):
                view["groups"].append({"group": group, "table": table})
            names = {r: f"Rodada {r}" for r in rounds}
            two_legs = view["settings"].get("legs") == 2 and stage["kind"] in ("league", "groups")
            # Aba Jogos: um card por rodada (ninguém joga duas vezes na mesma - engine.round_robin/
            # schedule); em ida e volta, cada card com a rodada do turno e a mesma do returno
            # (mando invertido) nos botões Ida/Volta. O Gerenciar continua com view["rounds"].
            # A volta é o 2º jogo do mesmo par (mando invertido), e vai no card da rodada da
            # ida: não dá para supor "returno = 2ª metade das rodadas", porque os jogos de
            # quem entrou com o campeonato em andamento antes de store._late_join_rounds
            # ficaram em rodadas novas (ida e depois volta) depois da última.
            back_of, card_of, first = {}, {}, {}
            for match in sorted(matches, key=lambda m: (m["round"], m["id"])):
                pair = (match["group_id"], frozenset((match["home_entry_id"], match["away_entry_id"])))
                if two_legs and pair in first:
                    back_of[match["id"]], card_of[match["id"]] = True, first.pop(pair)
                else:
                    back_of[match["id"]], card_of[match["id"]] = False, match["round"]
                    first[pair] = match["round"]
            cards = {}
            for match in matches:
                cards.setdefault(card_of[match["id"]], [[], []])[back_of[match["id"]]].append(match)
            # Em ida e volta os cards são numerados em sequência (essas rodadas novas vêm
            # logo após as do turno, e não depois das do returno).
            view["round_cards"] = [{"name": f"Rodada {i if two_legs else r}", "matches": cards[r][0] + cards[r][1],
                                    "legs": cards[r] if two_legs else None}
                                   for i, r in enumerate(sorted(cards), 1)]
            if two_legs:
                # Ida e volta: um bloco por turno em vez de um por rodada.
                rounds = {1: [], 2: []}
                for match in matches:
                    rounds[2 if back_of[match["id"]] else 1].append(match)
                names = {1: "Ida", 2: "Volta"}
            config = store.settings_of(tournament)
            if stage["kind"] == "groups":
                view["highlight"] = config.get("qualifiers", 0)
                # Somar pontos do grupo: a classificação dos grupos (a soma dos jogadores de cada um).
                if config.get("group_points"):
                    view["group_ranking"] = store.group_ranking([(g["group"], g["table"]) for g in view["groups"]])
            elif stage["kind"] == "league" and tournament["format"] == "league_knockout":
                view["highlight"] = config.get("playoff_qualifiers", 0)
            elif stage["kind"] == "swiss":
                view["highlight"], view["playoff"] = config.get("direct", 0), config.get("direct", 0) * 2
        view["rounds"] = [{"name": names.get(r, f"Rodada {r}"), "matches": rounds[r]} for r in sorted(rounds)]
        # Ida e volta: "legs" = [jogos de ida, jogos de volta], para os botões
        # Ida/Volta das telas girarem entre os dois (macro leg_flip).
        if stage["kind"] == "knockout":
            tie_legs = {t["id"]: t["legs"] for t in ties}
            for rnd in view["rounds"]:
                ms = rnd["matches"]
                if ms and all(tie_legs.get(m["tie_id"]) == 2 and not m["decider"] for m in ms):
                    rnd["legs"] = [[m for m in ms if m["leg"] == 1], [m for m in ms if m["leg"] == 2]]
        elif names.get(1) == "Ida" and len(view["rounds"]) == 2:
            ida, volta = view["rounds"]
            view["rounds"] = [{"name": "Turno e returno", "matches": ida["matches"] + volta["matches"],
                               "legs": [ida["matches"], volta["matches"]]}]
        # Quem está na fase mesmo sem jogo ainda: os das tabelas e os dos confrontos do mata-mata.
        view["entry_ids"] |= {row["entry_id"] for g in view["groups"] for row in g["table"]}
        if stage["kind"] == "knockout":
            view["entry_ids"] |= {e for t in ties for e in (t["entry_a"], t["entry_b"]) if e}
        views.append(view)
    return views


# A consulta dos cards de torneio (tournaments/_cards.html) e a ordem deles:
# inscrições abertas, em andamento, encerrados e cancelados; os mais mexidos antes.
_CARDS_SQL = ("SELECT t.*, g.name AS game_name, g.code AS game_code, p.username AS organizer_name, "
              "(SELECT COUNT(*) FROM tournament_entries e WHERE e.tournament_id = t.id) AS entries, "
              # Nos de duplas: quem criou a equipe e o parceiro (o card mostra "n/x times, y/z jogadores").
              "(SELECT COUNT(*) + COUNT(e.partner_id) FROM tournament_entries e WHERE e.tournament_id = t.id) AS players, "
              "i.original_filename AS iso_name, i.archive_url AS iso_archive_url, i.local_removed_at AS iso_removed "
              "FROM tournaments t JOIN game_titles g ON g.id = t.game_title_id JOIN players p ON p.id = t.organizer_id "
              "LEFT JOIN tournament_isos i ON i.tournament_id = t.id WHERE t.status != 'draft'")
_CARDS_ORDER = (" ORDER BY CASE t.status WHEN 'registration' THEN 0 WHEN 'running' THEN 1 WHEN 'finished' THEN 2 "
                "ELSE 3 END, t.updated_at DESC")
_CARDS_LIMIT = 200


def _public_scope():
    """O filtro SQL (trecho, parâmetros) da lista pública: tudo para a administração;
    para os outros, os torneios abertos a todos e os privados que a pessoa pode ver
    (can_view: quem criou, os inscritos, os ajudantes e os amigos de quem criou ou, no
    Somente convidados, os convidados)."""
    if is_admin():
        return "", []
    me = session.get("player_id") or 0
    return (f" AND (t.friends_only = 0 OR t.organizer_id = ? OR {_ENROLLED} OR {_HELPER} OR {_PRIVATE_GUEST})",
            [me] * 6)


def _card_context(tournaments):
    """O contexto dos cards de torneio (tournaments/_cards.html) para a lista `tournaments`."""
    db = get_db()
    # Rodapé do card: "Download ISO" só quando a ISO já pode ser baixada (a mesma regra da página do torneio).
    iso_ready = {t["id"] for t in tournaments if t["iso_name"] and iso.downloadable(
        {"archive_url": t["iso_archive_url"], "local_removed_at": t["iso_removed"]}, current_app)}
    # Campeonatos que o jogador ajuda a editar: o card leva o botão para os dados e a ISO.
    helping = {row[0] for row in db.execute("SELECT tournament_id FROM tournament_editors WHERE player_id = ?",
                                            (session.get("player_id") or 0,))}
    # Alteração esperando confirmação (tournament/changes.py): o selo no card de quem é responsável,
    # "Confirme a alteração" para quem pode confirmar e "Alteração em análise" para quem a fez.
    me = session.get("player_id")
    pending_changes = {}
    for row in db.execute("SELECT tournament_id, requested_by FROM tournament_changes").fetchall():
        tournament = next((t for t in tournaments if t["id"] == row["tournament_id"]), None)
        if tournament is None or not (is_admin() or me == tournament["organizer_id"] or row["tournament_id"] in helping):
            continue
        pending_changes[row["tournament_id"]] = "confirm" if is_admin() or row["requested_by"] != me else "mine"
    return {"tournaments": tournaments, "iso_ready": iso_ready, "helping": helping,
            "pending_changes": pending_changes, "status_labels": STATUS_LABELS, "format_labels": formats.FORMATS}


def active_tournament_cards():
    """Os campeonatos ativos da página inicial (public.index): os com inscrições
    abertas e em andamento que a lista pública (/torneios) mostra a quem está
    vendo, na mesma ordem e sem os filtros - o contexto de tournaments/_cards.html."""
    scope, params = _public_scope()
    tournaments = get_db().execute(_CARDS_SQL + scope + " AND t.status IN ('registration', 'running')" + _CARDS_ORDER,
                                   params).fetchall()
    return _card_context(tournaments[:_CARDS_LIMIT])


def _tournament_list(template, player_id=None, **extra):
    """Cards de torneios com os filtros de status, jogo, nome e organizador.
    Com `player_id` (Meus campeonatos), só os torneios em que esse jogador está
    inscrito, que ele criou, que ajuda a editar ou, se forem "Somente para amigos", de um amigo dele
    (no "Somente convidados", os que o convidaram);
    sem escolher o status, só os com inscrições abertas e em andamento.
    Sem `player_id` (lista pública), os "Somente para amigos" só aparecem para
    quem pode vê-los (can_view)."""
    db = get_db()
    status = request.args.get("status", "")
    game = request.args.get("jogo", type=int)
    if player_id:
        scope = (f" AND (t.organizer_id = ? OR {_ENROLLED} OR {_HELPER} "
                 f"OR (t.friends_only = 1 AND {_PRIVATE_GUEST}))")
        scope_params = [player_id] * 6
    else:
        scope, scope_params = _public_scope()
    sql = _CARDS_SQL + scope
    params = list(scope_params)
    if status in STATUS_LABELS:
        sql += " AND t.status = ?"
        params.append(status)
    elif player_id and status != "todos":
        # Meus campeonatos: ao abrir, só inscrições abertas e em andamento; "Todos os status" traz tudo.
        sql += " AND t.status IN ('registration', 'running')"
    if game:
        sql += " AND t.game_title_id = ?"
        params.append(game)
    tournaments = db.execute(sql + _CARDS_ORDER, params).fetchall()
    # Nome e organizador: trecho do texto, sem diferenciar acentos nem maiúsculas
    # (o LIKE do SQLite só ignora maiúsculas sem acento), por isso o filtro é aqui.
    name = request.args.get("nome", "").strip()
    organizer = request.args.get("organizador", "").strip()
    suggestions = db.execute(
        "SELECT DISTINCT t.name, p.id AS player_id, p.username FROM tournaments t JOIN players p ON p.id = t.organizer_id "
        "WHERE t.status != 'draft'" + scope, scope_params).fetchall()
    if name or organizer:
        # Organizador escolhido na lista (nome exato) não traz quem só começa igual (TIERES x TIERES1).
        exact = any(_plain(r["username"]) == _plain(organizer) for r in suggestions)
        tournaments = [t for t in tournaments if _plain(name) in _plain(t["name"]) and (
            _plain(organizer) == _plain(t["organizer_name"]) if exact else _plain(organizer) in _plain(t["organizer_name"]))]
    games = db.execute("SELECT id, name, code FROM game_titles WHERE is_active = 1 ORDER BY year, name").fetchall()
    return render_template(template, games=games, status=status, game=game, name=name, organizer=organizer,
                           name_options=sorted({r["name"] for r in suggestions}, key=_plain),
                           organizer_options=sorted({r["player_id"]: {"id": r["player_id"], "username": r["username"]}
                                                     for r in suggestions}.values(), key=lambda p: _plain(p["username"])),
                           **_card_context(tournaments[:_CARDS_LIMIT]), **extra)


@bp.get("/")
def index():
    return _tournament_list("tournaments/index.html", list_endpoint="tournaments.index")


@bp.get("/meus-campeonatos")
@player_required
def my_tournaments():
    return _tournament_list("tournaments/mine.html", session["player_id"], list_endpoint="tournaments.my_tournaments",
                            invites=friends.my_invites(get_db(), session["player_id"]))


# --- Amigos e convites (app/tournament/friends.py) ----------------------------

def _back(default):
    """Volta para a página de onde veio o formulário (só caminhos do próprio site)."""
    target = request.form.get("voltar", "")
    return redirect(target if target.startswith("/torneios") else default)


@bp.get("/amigos")
@player_required
def friends_page():
    db = get_db()
    me = session["player_id"]
    my_friends = friends.friends(db, me)
    # Sugestões do "Adicionar amigo": quem tem conta confirmada e ainda não é amigo.
    taken = {me} | {p["id"] for p in my_friends}
    others = [p for p in db.execute("SELECT id, username FROM players WHERE email_verified_at IS NOT NULL "
                                    "ORDER BY username COLLATE NOCASE").fetchall() if p["id"] not in taken]
    from .listing import cap
    search = request.args.get("busca", "").strip()
    shown = [p for p in my_friends if search.lower() in p["username"].lower()] if search else my_friends
    shown, shown_total = cap(shown)
    return render_template("tournaments/friends.html", friends=my_friends, others=others, shown=shown,
                           shown_total=shown_total, search=search,
                           received=friends.pending_received(db, me), sent=friends.pending_sent(db, me))


@bp.post("/amigos/adicionar")
@player_required
def friend_add():
    validate_csrf()
    db = get_db()
    me = session["player_id"]
    other = friends.find_player(db, request.form.get("nome"))
    try:
        if other is None:
            raise TournamentError("Jogador não encontrado.")
        result = friends.request(db, me, other["id"])
        db.commit()
    except TournamentError as error:
        db.rollback()
        flash(str(error), "error")
    else:
        if result == "accepted":
            flash(f"Agora você e {other['username']} são amigos!", "success")
        else:
            flash(f"Pedido de amizade enviado para {other['username']}.", "success")
        notify.friend_request(db, me, other["id"], accepted=result == "accepted")
    return _back(url_for("tournaments.friends_page"))


@bp.post("/amigos/<int:player_id>/<acao>")
@player_required
def friend_action(player_id, acao):
    validate_csrf()
    db = get_db()
    me = session["player_id"]
    try:
        if acao in ("aceitar", "recusar"):
            friends.respond(db, me, player_id, acao == "aceitar")
        elif acao == "remover":
            friends.remove(db, me, player_id)
        else:
            abort(404)
        db.commit()
    except TournamentError as error:
        db.rollback()
        flash(str(error), "error")
    else:
        flash({"aceitar": "Pedido de amizade aceito!", "recusar": "Pedido de amizade recusado.",
               "remover": "Pronto."}[acao], "success")
        if acao == "aceitar":
            notify.friend_request(db, me, player_id, accepted=True)
    return _back(url_for("tournaments.friends_page"))


# --- Amistosos (app/tournament/friendly.py) -----------------------------------

# Amistosos anteriores na lista: os mais recentes; os outros, pelo filtro.
FRIENDLIES_HISTORY_LIMIT = 20


def _friendly_in_filters(row, me, filters):
    """O amistoso passa no filtro da lista (nome do adversário, data e hora
    do jogo - o placar informado - entre "de" e "até", no horário local)?"""
    from .timeutil import to_local
    opponent = row["away_name"] if row["home_id"] == me else row["home_name"]
    if filters["opponent"] and filters["opponent"].casefold() not in (opponent or "").casefold():
        return False
    when = to_local(row["reported_at"] or row["confirmed_at"] or row["updated_at"])
    when = when.replace(tzinfo=None) if when else None
    for key, after in (("date_from", True), ("date_to", False)):
        try:
            limit = datetime.fromisoformat(filters[key]) if filters[key] else None
        except ValueError:
            limit = None
        if limit and (when is None or (when < limit if after else when > limit)):
            return False
    return True


@bp.get("/amistosos")
@player_required
def friendlies():  # noqa: C901 - a lista, os filtros e as partidas de cada amistoso
    db = get_db()
    me = session["player_id"]
    rows = friendly.for_player(db, me)
    # No topo, em destaque: placar para eu confirmar e convite para eu aceitar.
    respond = [r for r in rows if (r["status"] == "reported" and friendly.needs_me(r, me))
               or (r["status"] == "invited" and r["away_id"] == me)]
    # Em aberto (também no topo) e Anteriores: filtro por adversário e data/hora,
    # cada lista com o seu (aberto_* e adversario/de/ate).
    def read_filters(prefix):
        return {"opponent": request.args.get(prefix + "adversario", "").strip()[:32],
                "date_from": request.args.get(prefix + "de", "")[:16],
                "date_to": request.args.get(prefix + "ate", "")[:16]}
    open_filters, filters = read_filters("aberto_"), read_filters("")
    open_all = [r for r in rows if r["status"] in friendly.OPEN and r not in respond]
    open_all.sort(key=lambda r: not friendly.needs_me(r, me))  # aguardando o meu placar primeiro
    pending = [r for r in open_all if _friendly_in_filters(r, me, open_filters)]
    # Anteriores: no máximo os 20 mais recentes; os outros, pelo filtro.
    history = [r for r in rows if r["status"] not in friendly.OPEN]
    done = [r for r in history if _friendly_in_filters(r, me, filters)]
    from . import live
    shown = respond + pending + done[:FRIENDLIES_HISTORY_LIMIT]
    games = {r["id"]: _friendly_card_games(db, r) for r in shown
             if r["status"] in ("reported", "suspended", "confirmed")}
    # Convite: o amigo vem já escolhido com ?com=<nick> (link "Chamar para amistoso").
    my_friends = friends.friends(db, me)
    chosen = request.args.get("com", "").strip()
    chosen_friend = next((p for p in my_friends if chosen and p["username"].casefold() == chosen.casefold()), None)
    # Sugestões do filtro "Adversário" de cada lista: quem aparece nela.
    def opponents(items):
        found = {}
        for r in items:
            other = (r["away_id"], r["away_name"]) if r["home_id"] == me else (r["home_id"], r["home_name"])
            found.setdefault(other[0], {"id": other[0], "username": other[1]})
        return sorted(found.values(), key=lambda p: (p["username"] or "").casefold())
    # "Rankeado" no convite: só com os dois já liberados (Rank E em campeonatos - friendly.unlocked).
    peaks = xp.tournament_peaks(db)
    me_unlocked = peaks.get(me, 0) >= friendly.MIN_XP
    ranked_ids = [p["id"] for p in my_friends if peaks.get(p["id"], 0) >= friendly.MIN_XP] if me_unlocked else []
    return render_template("tournaments/friendlies.html", pending=pending, respond=respond, friendly_games=games,
                           free_waiting=free.waiting_for(db, me), me_unlocked=me_unlocked, ranked_ids=ranked_ids,
                           tiebreaks=formats.TIEBREAKS, default_tiebreak=formats.DEFAULT_TIEBREAK,
                           max_games=friendly.MAX_GAMES, default_games=friendly.DEFAULT_GAMES,
                           open_total=len(open_all), open_filters=open_filters,
                           done=done[:FRIENDLIES_HISTORY_LIMIT], done_total=len(done), has_history=bool(history),
                           filters=filters,
                           friends=my_friends, chosen=chosen, chosen_friend=chosen_friend,
                           open_opponents=opponents(open_all), history_opponents=opponents(history),
                           iso_options=iso_catalog.options(db, me),
                           max_helpers=editors.MAX_HELPERS,
                           auto_approve_at=iso_catalog.auto_approve_at,
                           auto_approve_hours=iso_catalog.AUTO_APPROVE_HOURS,
                           games=game_catalog.iso_games(db), **_iso_limits(),
                           rules={"min_xp": friendly.MIN_XP, "limit": friendly.PAIR_DAILY_LIMIT,
                                  "rank": xp.RANKS[xp.level(friendly.MIN_XP)],
                                  "my_peak": xp.tournament_peaks(db).get(me, 0)},
                           labels=friendly.STATUS_LABELS, needs_me=friendly.needs_me)


@bp.post("/amistosos/novo")
@player_required
def friendly_new():
    validate_csrf()
    db = get_db()
    me = session["player_id"]
    try:
        friendly_id = friendly.invite(db, me, request.form.get("amigo", type=int), request.form.get("iso"),
                                      request.form.get("mensagem"), aggregate=request.form.get("agregado") == "1",
                                      ranked=request.form.get("rankeado") == "1",
                                      youtube=request.form.get("youtube") == "1",
                                      team_id=request.form.get("time", type=int),
                                      tiebreak=request.form.get("desempate"), games=request.form.get("jogos"))
        db.commit()
    except TournamentError as error:
        db.rollback()
        flash(str(error), "error")
        return redirect(url_for("tournaments.friendlies", com=request.form.get("com", "")))
    row = friendly.get(db, friendly_id)
    notify.friendly_event(db, row, row["away_id"], f"{row['home_name']} chamou você para um amistoso",
                          f"{row['home_name']} chamou você para um amistoso"
                          + (f" de {row['game_name']}" if row["game_name"] else "") + "."
                          + (f"\nISO: {row['iso_title']} ({row['iso_filename']}). Se você não tem, baixe na página "
                             "do amistoso." if row["iso_title"] else "")
                          + "\n\nConfigurações do amistoso:\n"
                          + "\n".join("  - " + line for line in friendly.settings_lines(row))
                          + (f"\n  - Time de {row['home_name']}: {row['home_team_name']}" if row["home_team_name"]
                             else "")
                          + (f"\n\nRecado: {row['message']}" if row["message"] else "")
                          + "\n\nAceite ou recuse em:")
    flash(f"Convite de amistoso enviado para {row['away_name']}.", "success")
    return redirect(url_for("tournaments.friendly_show", friendly_id=friendly_id))


@bp.get("/amistosos/<int:friendly_id>")
def friendly_show(friendly_id):
    """O amistoso: os dois jogadores (e o admin) veem sempre; os outros, só depois de confirmado."""
    db = get_db()
    row = friendly.get(db, friendly_id)
    me = session.get("player_id")
    if row is None:
        abort(404)
    if row["status"] != "confirmed" and me not in (row["home_id"], row["away_id"]) and not is_admin():
        deny(404)
    # Os artilheiros ficam no verso do card (a bola do título).
    return render_template("tournaments/friendly.html", f=row, labels=friendly.STATUS_LABELS,
                           needs_me=friendly.needs_me, card_games=_friendly_card_games(db, row))


def _friendly_card_games(db, row):
    """O que o card do amistoso mostra das partidas: (jogos, soma, artilharia
    do verso do card - com um jogo na soma já vale)."""
    from . import live
    games, total = live.friendly_games(db, row)
    return games, total, live.friendly_scorers(db, row, games)


def _send_iso_file(stored_name, original_filename, archive_url, local_removed_at, protected=False):
    """Entrega uma ISO: do archive.org depois de confirmada lá; antes, deste
    servidor (teste local, ou pelo Nginx - X-Accel - nas ISOs dos Campeonatos)."""
    if not local_removed_at and stored_name and current_app.config["SERVE_DOWNLOADS_LOCALLY"]:
        return send_from_directory(current_app.config["DOWNLOADS_DIR"], stored_name, as_attachment=True,
                                   download_name=original_filename)
    if archive_url:
        return redirect(archive_url)
    if protected and stored_name and not local_removed_at:
        response = current_app.response_class()
        response.headers["X-Accel-Redirect"] = f"/_protected_downloads/{stored_name}"
        response.headers["Content-Disposition"] = attachment_header(original_filename)
        return response
    return None


def _catalog_iso_response(found):
    """Entrega o arquivo de uma ISO do cadastro (None se ainda não dá para baixar)."""
    if found and found["file_id"]:
        return _send_iso_file(found["file_stored_name"], found["file_filename"], found["file_archive_url"],
                              found["file_local_removed_at"], protected=True)
    if found and iso.downloadable(found, current_app):
        return _send_iso_file(found["stored_name"], found["original_filename"], found["archive_url"],
                              found["local_removed_at"])
    return None


def _my_isos(db, me):
    """As ISOs de que o jogador é responsável (em Jogos em ISO: as que enviou e as
    que ajuda a editar) e, de cada uma (pelo id): se foi ele quem enviou, os
    ajudantes, se a alteração pendente é dele e se ele pode confirmá-la (o selo
    do card; o antes e o depois ficam na página da ISO)."""
    rows = iso_catalog.mine(db, me)
    info = {}
    for row in rows:
        people = iso_catalog.responsible(db, row)
        info[row["id"]] = {
            "owner": row["requested_by"] == me,
            "helpers": [{"id": p["id"], "username": p["username"]} for p in people if p["id"] != row["requested_by"]],
            "others": [p["username"] for p in people if p["id"] != me],
            "my_change": bool(row["rev_id"]) and row["rev_requested_by"] == me,
            "can_confirm": iso_catalog.can_confirm(db, row, me),
            "page": absolute_url(url_for("tournaments.iso_page", catalog_id=row["id"])),
        }
    return rows, info


@bp.get("/amistosos/<int:friendly_id>/iso")
@player_required
def friendly_iso(friendly_id):
    """A ISO do amistoso, para os dois jogadores (e o admin)."""
    db = get_db()
    row = friendly.get(db, friendly_id)
    if row is None or (session["player_id"] not in (row["home_id"], row["away_id"]) and not is_admin()):
        abort(404)
    response = None
    if row["iso_tournament_id"]:
        found = iso.get(db, row["iso_tournament_id"])
        if found and iso.downloadable(found, current_app):
            response = _send_iso_file(found["stored_name"], found["original_filename"], found["archive_url"],
                                      found["local_removed_at"])
    elif row["iso_catalog_id"]:
        response = _catalog_iso_response(iso_catalog.get(db, row["iso_catalog_id"]))
    else:
        abort(404)
    if response is None:
        flash("A ISO ainda está sendo enviada para o archive.org. Tente de novo em alguns minutos.", "error")
        return redirect(url_for("tournaments.friendly_show", friendly_id=friendly_id))
    return response


def _iso_back():
    """O envio/edição de ISO (de Amistosos ou de Jogos em ISO) volta para Jogos em ISO,
    só com as minhas (#minhas), onde está a ISO enviada."""
    return redirect(url_for("tournaments.isos_page", _anchor="minhas"))


@bp.post("/amistosos/isos/enviar")
def friendly_iso_upload():
    """O jogador envia a ISO que não achou na lista, com a imagem e os amigos
    que vão ajudar a editar (opcionais): vai para o archive.org e fica esperando
    a administração do WE Camp liberar."""
    # Sem @player_required + CSRF antes: o tamanho é conferido antes de ler o
    # formulário (pode ter centenas de MB), como no envio da ISO do torneio.
    if "player_id" not in session:
        return redirect(url_for("players.login", next=url_for("tournaments.friendlies")))
    back = _iso_back()
    try:
        iso.check_size(request, current_app.config["TOURNAMENT_ISO_MAX_BYTES"], extra=images.KINDS["torneio"][1])
    except TournamentError as error:
        flash(str(error), "error")
        return back
    validate_csrf()
    db = get_db()
    me = session["player_id"]
    upload = request.files.get("iso")
    image = request.files.get("image")
    new_image = None
    try:
        # Antes de guardar a ISO (centenas de MB): os ajudantes valem?
        helper_ids, _ = editors.check(db, "iso", me, editors.parse_ids(request.form.getlist("helper_ids")))
        if image and image.filename:
            new_image = images.save("torneio", image)
        catalog_id = iso_catalog.request_upload(db, me, request.form.get("name"),
                                                request.form.get("game_title_id", type=int),
                                                upload if upload and upload.filename else None, image=new_image)
        added, _ = editors.set_helpers(db, "iso", catalog_id, me, helper_ids, me)
        db.commit()
    except (TournamentError, images.ImageError) as error:
        db.rollback()
        images.delete("torneio", new_image)
        flash(f"A ISO não foi enviada: {error}", "error")
        return back
    app = current_app._get_current_object()
    iso.start_archive(app, catalog_id, "catalog_isos")
    row = iso_catalog.get(db, catalog_id)
    notify.iso_request(db, row)
    notify.helpers_changed(db, "iso", row, me, added, [])
    flash("ISO recebida! Ela está indo para o archive.org e a administração do WE Camp vai conferir e liberar. "
          "Acompanhe em \"Jogos em ISO\".", "success")
    return back


@bp.post("/amistosos/isos/<int:catalog_id>/editar")
def friendly_iso_edit(catalog_id):
    """Um responsável pela ISO (quem enviou ou um ajudante) altera o nome, o jogo
    base, a imagem e/ou envia um arquivo novo (iso_catalog.request_edit); quem
    enviou também escolhe os ajudantes. Os outros responsáveis recebem o e-mail
    com o antes e o depois para confirmar; a administração, para conferir."""
    # Como no envio: o tamanho é conferido antes de ler o formulário.
    if "player_id" not in session:
        return redirect(url_for("players.login", next=url_for("tournaments.friendlies")))
    back = _iso_back()
    try:
        iso.check_size(request, current_app.config["TOURNAMENT_ISO_MAX_BYTES"], extra=images.KINDS["torneio"][1])
    except TournamentError as error:
        flash(str(error), "error")
        return back
    validate_csrf()
    db = get_db()
    me = session["player_id"]
    upload = request.files.get("iso")
    image = request.files.get("image")
    row = iso_catalog.get(db, catalog_id)
    new_image, added, removed, result = None, [], [], None
    try:
        if row is None or not iso_catalog.can_edit(db, row, me):
            raise TournamentError("ISO não encontrada.")
        # Só quem enviou mexe nos ajudantes (o campo só vai no formulário dele).
        if row["requested_by"] == me and "helpers_sent" in request.form:
            added, removed = editors.set_helpers(db, "iso", catalog_id, me,
                                                 editors.parse_ids(request.form.getlist("helper_ids")), me)
        if image and image.filename:
            new_image = images.save("torneio", image)
        try:
            result = iso_catalog.request_edit(db, me, catalog_id, request.form.get("name"),
                                              request.form.get("game_title_id", type=int),
                                              upload if upload and upload.filename else None, image=new_image,
                                              remove_image="remove_image" in request.form)
        except iso_catalog.NothingChanged:
            if not (added or removed):
                raise  # nem os ajudantes mudaram
        db.commit()
    except (TournamentError, images.ImageError) as error:
        db.rollback()
        images.delete("torneio", new_image)
        flash(f"A ISO não foi alterada: {error}", "error")
        return back
    row = iso_catalog.get(db, catalog_id)
    notify.helpers_changed(db, "iso", row, me, added, removed)
    if result is None:
        flash("Ajudantes da ISO atualizados.", "success")
        return back
    if result["mode"] == "cancelled":
        flash("Tudo ficou igual à versão atual: a alteração que esperava aprovação foi descartada.", "success")
        return back
    app = current_app._get_current_object()
    if result["uploaded"]:
        if result["mode"] == "direct":
            iso.start_archive(app, catalog_id, "catalog_isos")
        else:
            iso.start_archive(app, row["rev_id"], iso_catalog.REVISIONS)
    row = iso_catalog.get(db, catalog_id)
    notify.iso_edit_request(db, row, result, me)
    others = [p["username"] for p in iso_catalog.responsible(db, row) if p["id"] != me]
    if result["mode"] == "direct":
        flash("ISO alterada. Ela continua aguardando a liberação da administração do WE Camp.", "success")
    elif others:
        one = len(others) == 1
        flash(f"Alteração enviada. {', '.join(others)} {'recebeu' if one else 'receberam'} o e-mail com o antes e o "
              f"depois: assim que {'ele' if one else 'um deles'} confirmar, a ISO é atualizada. Sem confirmação, vale "
              "a aprovação da administração do WE Camp ou, sem resposta em "
              f"{iso_catalog.AUTO_APPROVE_HOURS} h, a automática.", "success")
    else:
        flash("Alteração enviada para a administração do WE Camp aprovar. Até lá, os amistosos continuam com a versão "
              f"atual. Sem resposta em {iso_catalog.AUTO_APPROVE_HOURS} h, ela é aprovada automaticamente.", "success")
    return back


@bp.post("/amistosos/isos/<int:catalog_id>/cancelar-alteracao")
@player_required
def friendly_iso_edit_cancel(catalog_id):
    """Quem fez a alteração que esperava aprovação desiste dela."""
    validate_csrf()
    db = get_db()
    try:
        iso_catalog.cancel_edit(db, session["player_id"], catalog_id)
        db.commit()
        flash("Alteração cancelada: a ISO continua como estava.", "success")
    except TournamentError as error:
        db.rollback()
        flash(str(error), "error")
    return _back(url_for("tournaments.isos_page", _anchor="minhas"))


@bp.post("/isos/<int:catalog_id>/alteracao/<acao>")
@player_required
def iso_change_action(catalog_id, acao):
    """Outro responsável pela ISO confirma ou recusa a alteração pendente
    (iso_catalog.confirm_edit / refuse_edit): confirmada, ela entra na hora (ou
    quando o arquivo novo terminar de ir para o archive.org)."""
    validate_csrf()
    if acao not in ("confirmar", "recusar"):
        abort(404)
    db = get_db()
    me = session["player_id"]
    back = _back(url_for("tournaments.iso_page", catalog_id=catalog_id))
    applied = False
    try:
        if acao == "confirmar":
            applied, rev = iso_catalog.confirm_edit(db, me, catalog_id)
        else:
            rev = iso_catalog.refuse_edit(db, me, catalog_id)
        db.commit()
    except TournamentError as error:
        db.rollback()
        flash(str(error), "error")
        return back
    row = iso_catalog.get(db, catalog_id)
    if acao == "recusar":
        notify.iso_edit_rejected(db, row, rev, request.form.get("motivo"), by_id=me)
        flash("Alteração recusada: a ISO continua como estava.", "success")
    elif applied:
        notify.iso_edit_approved(db, row, rev=rev)
        flash("Alteração confirmada: a ISO já está atualizada nos amistosos.", "success")
    else:
        flash("Alteração confirmada. O arquivo novo ainda está indo para o archive.org: a ISO é atualizada assim que "
              "o envio terminar.", "success")
    return back


@bp.get("/isos/<int:catalog_id>/alteracao")
@player_required
def iso_change(catalog_id):
    """O link do e-mail "confirme a alteração": pede o login e abre a página da
    ISO, que mostra o antes e o depois com os botões para o responsável."""
    return redirect(url_for("tournaments.iso_page", catalog_id=catalog_id, _anchor="alteracao"))


def _catalog_iso_allowed(row):
    return is_admin() or iso_catalog.can_edit(get_db(), row, session.get("player_id"))


def _iso_visible(row):
    """A página (e o download) da ISO: liberada e ativa, todos veem; aguardando
    liberação ou desativada, só os responsáveis e a administração."""
    return row is not None and ((row["approved_at"] and row["is_active"]) or _catalog_iso_allowed(row))


def _iso_share(row):
    """Como o link da página da ISO aparece ao ser compartilhado (as tags og: -
    templates/_share.html). A imagem é o cartão JPEG 1200 x 630 (iso_share_image);
    sem ele, a imagem como foi enviada ou a capa do jogo base."""
    image = row["share_image"] or row["image"]
    return {
        "url": absolute_url(url_for("tournaments.iso_page", catalog_id=row["id"])),
        "title": row["name"],
        "description": f"ISO do {row['game_name']} para jogar online no WE Camp. Cadastre-se, baixe a ISO e chame "
                       "seus amigos para um amistoso!",
        "image": absolute_url(images.url("torneio", image) if image else game_catalog.cover_url(row["game_code"])),
        "image_alt": f"Imagem da ISO {row['name']}",
        "card": bool(row["share_image"]),
    }


@bp.get("/isos")
@player_required
def isos_page():
    """Jogos em ISO (menu do jogador): as ISOs do cadastro - as liberadas, de todos, e
    as minhas ainda aguardando liberação - num carrossel de 2 linhas, com o envio de
    ISO e o "Editar" nas de que o jogador é responsável (quem enviou ou ajudante -
    iso_catalog.can_edit). As minhas primeiro; depois, as mais recentes."""
    db = get_db()
    me = session["player_id"]
    _, info = _my_isos(db, me)
    rows = [row for row in iso_catalog.all_rows(db) if (row["approved_at"] and row["is_active"]) or row["id"] in info]
    rows.sort(key=lambda row: row["approved_at"] or row["created_at"] or "", reverse=True)
    rows.sort(key=lambda row: row["id"] not in info)  # estável: as minhas primeiro, cada grupo das mais recentes
    pages = {row["id"]: absolute_url(url_for("tournaments.iso_page", catalog_id=row["id"])) for row in rows}
    return render_template("tournaments/isos.html", isos=rows, iso_info=info, iso_pages=pages,
                           friends=friends.friends(db, me),
                           games=game_catalog.iso_games(db), max_helpers=editors.MAX_HELPERS,
                           auto_approve_hours=iso_catalog.AUTO_APPROVE_HOURS, **_iso_limits())


@bp.get("/isos/<int:catalog_id>")
def iso_page(catalog_id):
    """A página da ISO dos amistosos, com o link para compartilhar: as imagens (a
    da ISO no maior tamanho que couber), as informações e o download, só para
    quem está logado. Os responsáveis veem aqui a alteração pendente, com o
    antes e o depois, para confirmar ou recusar."""
    db = get_db()
    row = iso_catalog.get(db, catalog_id)
    if row is None:
        abort(404)
    if not _iso_visible(row):
        deny(404)
    me = session.get("player_id")
    responsible = iso_catalog.can_edit(db, row, me)
    return render_template(
        "tournaments/iso.html", iso=row, share=_iso_share(row), filename=iso_catalog.filename(row),
        file_size=row["file_size"] or row["file_file_size"], helpers=editors.helpers(db, "iso", catalog_id),
        ready=bool(row["file_id"]) or iso.downloadable(row, current_app), responsible=responsible,
        can_card=_catalog_iso_allowed(row),
        changes=iso_catalog.pending_changes(row) if responsible or is_admin() else [],
        can_confirm=iso_catalog.can_confirm(db, row, me),
        my_change=bool(row["rev_id"]) and row["rev_requested_by"] == me,
        auto_approve_at=iso_catalog.auto_approve_at(row["rev_submitted_at"]) if row["rev_id"] else None,
        iso_only=game_catalog.is_iso_only(row["game_code"]))


@bp.get("/isos/<int:catalog_id>/baixar")
def iso_page_download(catalog_id):
    """O download da página da ISO: só para quem está logado (cadastrado)."""
    page = url_for("tournaments.iso_page", catalog_id=catalog_id)
    row = iso_catalog.get(get_db(), catalog_id)
    if row is None:
        abort(404)
    if not _iso_visible(row):
        deny(404)
    if "player_id" not in session and not is_admin():
        return redirect(url_for("players.login", next=page))
    response = _catalog_iso_response(row)
    if response is None:
        flash("A ISO ainda está sendo enviada para o archive.org. Tente de novo em alguns minutos.", "error")
        return redirect(page)
    return response


@bp.get("/isos/<int:catalog_id>/alteracao/arquivo")
@player_required
def iso_change_file(catalog_id):
    """O arquivo novo da alteração pendente, para os responsáveis conferirem
    antes de confirmar."""
    db = get_db()
    row = iso_catalog.get(db, catalog_id)
    rev = iso_catalog.revision(db, catalog_id)
    if row is None or rev is None or not rev["stored_name"] or not iso_catalog.can_edit(db, row, session["player_id"]):
        abort(404)
    response = _send_iso_file(rev["stored_name"], rev["original_filename"], rev["archive_url"],
                              rev["local_removed_at"], protected=True)
    if response is None:
        abort(404)
    return response


@bp.post("/isos/<int:catalog_id>/imagem-compartilhar")
def iso_share_image(catalog_id):
    """Guarda a imagem da ISO como ela aparece no link compartilhado: o JPEG
    1200 x 630 que o navegador de um responsável (ou da administração) monta a
    partir da imagem (static/js/share-image.js), como no campeonato
    (tournament_share_image). `origem` é a imagem de que o cartão saiu."""
    validate_csrf()
    db = get_db()
    row = iso_catalog.get(db, catalog_id)
    if row is None or not _catalog_iso_allowed(row):
        abort(404)
    if not row["image"] or request.form.get("origem") != row["image"]:
        return "", 409
    upload = request.files.get("image")
    try:
        if not upload or not upload.filename:
            raise images.ImageError("Faltou a imagem.")
        new_name = images.save("torneio", upload, only=(".jpg",))
    except images.ImageError as error:
        return str(error), 400
    db.execute("UPDATE catalog_isos SET share_image = ? WHERE id = ?", (new_name, catalog_id))
    db.commit()
    images.delete("torneio", row["share_image"])
    return "", 204


@bp.get("/isos/<int:catalog_id>/status")
def catalog_iso_status(catalog_id):
    """Situação do envio para o archive.org (barra de progresso) - admin ou um responsável."""
    row = iso_catalog.get(get_db(), catalog_id)
    if row is None or not _catalog_iso_allowed(row):
        abort(404)
    if row["file_id"]:
        return jsonify({"state": "done", "progress": 100})
    row = iso.heal(current_app._get_current_object(), "catalog_isos", row)
    return jsonify(iso.status(row, current_app))


@bp.get("/isos/<int:catalog_id>/alteracao/status")
def catalog_iso_revision_status(catalog_id):
    """Situação do envio do arquivo novo da alteração pendente. Depois de
    aplicada, a do arquivo da ISO (a barra não fica consultando um 404)."""
    db = get_db()
    row = iso_catalog.get(db, catalog_id)
    if row is None or not _catalog_iso_allowed(row):
        abort(404)
    rev = iso_catalog.revision(db, catalog_id)
    if rev is None:
        return catalog_iso_status(catalog_id)
    rev = iso.heal(current_app._get_current_object(), iso_catalog.REVISIONS, rev)
    return jsonify(iso.status(rev, current_app))


_FRIENDLY_MESSAGES = {
    "aceitar": "Amistoso aceito! Depois do jogo, um de vocês informa o placar.",
    "recusar": "Convite recusado.", "cancelar": "Amistoso cancelado.",
    "placar": "Placar enviado. Agora o adversário precisa confirmar.",
    "rejeitar": "Você não aceitou o placar: o amistoso fica suspenso até vocês chegarem a um placar.",
}


@bp.post("/amistosos/<int:friendly_id>/<acao>")
@player_required
def friendly_action(friendly_id, acao):
    validate_csrf()
    db = get_db()
    me = session["player_id"]
    form = request.form
    try:
        if acao in ("aceitar", "recusar"):
            row = friendly.respond(db, friendly_id, me, acao == "aceitar", form.get("time", type=int))
        elif acao == "cancelar":
            row = friendly.cancel(db, friendly_id, me)
        elif acao == "placar":
            row = friendly.report(db, friendly_id, me, form.get("home_goals"), form.get("away_goals"))
        elif acao == "confirmar":
            # O adversário de quem saiu no meio de um jogo: a caixa "perde o triplo de XP".
            seen = form.get("quem_saiu", "")
            row = friendly.confirm(db, friendly_id, me, penalize=(form.get("penalizar") == "1") if seen else None,
                                   quitter_seen=int(seen) if seen.isdigit() else None)
        elif acao == "rejeitar":
            row = friendly.reject(db, friendly_id, me, form.get("motivo"))
        elif acao == "confirmar-jogo":
            # Sem "Placar agregado": um jogo lido do Ao vivo (com a caixa de quem saiu, no jogo dele).
            seen = form.get("quem_saiu", "")
            row = friendly.confirm_game(db, friendly_id, me, form.get("jogo", type=int),
                                        penalize=(form.get("penalizar") == "1") if seen else None,
                                        quitter_seen=int(seen) if seen.isdigit() else None)
        else:
            abort(404)
        db.commit()
    except TournamentError as error:
        db.rollback()
        flash(str(error), "error")
        return _back(url_for("tournaments.friendly_show", friendly_id=friendly_id))
    row = friendly.get(db, friendly_id)
    other = friendly.opponent_id(row, me)
    my_name = row["home_name"] if row["home_id"] == me else row["away_name"]
    score = friendly.score_text(row)
    mails = {
        "aceitar": (f"{my_name} aceitou o amistoso", f"{my_name} aceitou o amistoso de {row['game_name']}. " + (
                    "Joguem logados na Conta WE Camp: cada jogo entra sozinho, lido do Ao vivo, e vale o placar com "
                    "que terminou - vocês só confirmam cada jogo em:" if friendly.per_game(row)
                    else "Depois do jogo, informe o placar em:")),
        "placar": (f"{my_name} informou o placar do amistoso", f"{my_name} informou o placar do amistoso: "
                   f"{score}.\n\nConfirme ou não aceite em:"),
        "rejeitar": (f"{my_name} não aceitou o placar do amistoso",
                     f"{my_name} não aceitou o placar {score}."
                     + (f"\nMotivo: {row['rejected_note']}" if row["rejected_note"] else "")
                     + "\n\nO amistoso fica suspenso até um de vocês propor um placar que o outro aceite:"),
    }
    if acao in mails:
        notify.friendly_event(db, row, other, *mails[acao])
    if acao == "confirmar-jogo":
        if row["status"] == "confirmed":
            flash("Todos os jogos confirmados pelos dois: amistoso fechado! " + (
                "Ele vale para o Ranking e o XP." if row["ranked"] else f"Não vale para o Ranking: {row['unranked_reason']}."),
                "success" if row["ranked"] else "info")
        else:
            flash("Jogo confirmado.", "success")
    elif acao == "confirmar" and row["status"] != "confirmed":
        flash("Confirmação registrada: falta o adversário confirmar (ou o prazo acabar).", "success")
    elif acao == "confirmar":
        flash("Placar confirmado! " + ("O amistoso vale para o Ranking e o XP." if row["ranked"]
                                       else f"Não vale para o Ranking: {row['unranked_reason']}."),
              "success" if row["ranked"] else "info")
    elif acao == "aceitar" and friendly.per_game(row):
        flash("Amistoso aceito! Joguem logados na Conta WE Camp: cada jogo entra sozinho, lido do Ao vivo, e vocês "
              "só confirmam cada jogo.", "success")
    else:
        flash(_FRIENDLY_MESSAGES[acao], "success")
    return _back(url_for("tournaments.friendly_show", friendly_id=friendly_id))


# --- Partidas livres interrompidas: o placar final (app/tournament/free.py) -----

@bp.get("/partidas-livres/<int:live_id>")
@player_required
def free_match(live_id):
    """A partida livre (o card do Ao vivo) e, se foi interrompida, o placar
    final que os dois combinam. Só os dois jogadores (e o admin)."""
    db = get_db()
    match = free.get(db, live_id)
    me = session["player_id"]
    if match is None or (free.side_of(match, me) is None and not is_admin()):
        abort(404)
    from . import live
    row = db.execute("SELECT * FROM live_matches WHERE id = ?", (live_id,)).fetchone()
    return render_template("tournaments/free_match.html", m=match, c=live.card(db, row), me=me,
                           mine=free.side_of(match, me) is not None)


_FREE_MESSAGES = {"informar": "Placar final informado: falta o adversário confirmar.",
                  "confirmar": "Placar final confirmado! A partida já conta nas Partidas livres do perfil.",
                  "rejeitar": "Placar final não aceito: qualquer um de vocês pode propor outro."}


@bp.post("/partidas-livres/<int:live_id>/<acao>")
@player_required
def free_match_action(live_id, acao):
    validate_csrf()
    if acao not in _FREE_MESSAGES:
        abort(404)
    db = get_db()
    me = session["player_id"]
    form = request.form
    try:
        if acao == "informar":
            match = free.report(db, live_id, me, form.get("local_goals"), form.get("visita_goals"))
        elif acao == "confirmar":
            match = free.confirm(db, live_id, me)
        else:
            match = free.reject(db, live_id, me, form.get("motivo"))
        db.commit()
    except TournamentError as error:
        db.rollback()
        flash(str(error), "error")
        return _back(url_for("tournaments.free_match", live_id=live_id))
    other_id = free.opponent_of(match, me)[0]
    my_name = match["local_name"] if other_id == match["visita_id"] else match["visita_name"]
    score = f"{match['local_name']} {match['score'][0]} x {match['score'][1]} {match['visita_name']}"
    mails = {
        "informar": (f"{my_name} informou o placar final da partida interrompida",
                     f"A partida livre entre vocês foi interrompida e {my_name} informou o placar final: {score}."
                     "\n\nConfirme ou não aceite em:"),
        "confirmar": (f"{my_name} confirmou o placar final", f"{my_name} confirmou o placar final {score}: "
                      "a partida já conta nas Partidas livres do perfil de vocês."),
        "rejeitar": (f"{my_name} não aceitou o placar final", f"{my_name} não aceitou o placar final {score}."
                     + (f"\nMotivo: {match['rejected_note']}" if match["rejected_note"] else "")
                     + "\n\nQualquer um de vocês pode propor outro placar em:"),
    }
    notify.free_score_event(db, live_id, other_id, *mails[acao])
    flash(_FREE_MESSAGES[acao], "success")
    return _back(url_for("tournaments.free_match", live_id=live_id))


def _send_invites(db, tournament, player_ids):
    """Grava os convites e manda os e-mails; devolve quantos foram convidados."""
    me = session.get("player_id")
    invited = friends.invite(db, tournament, me, player_ids)
    db.commit()
    if invited:
        inviter = db.execute("SELECT username FROM players WHERE id = ?", (me,)).fetchone() if me else None
        notify.tournament_invites(db, tournament, inviter[0] if inviter else "O organizador", invited)
    return len(invited)


def _invite_ids():
    return [int(v) for v in request.form.getlist("invite_ids") if v.isdigit()]


@bp.post("/<slug>/convidar")
@manager_required
def invite(tournament):
    db = get_db()
    try:
        count = _send_invites(db, tournament, _invite_ids())
    except TournamentError as error:
        db.rollback()
        flash(str(error), "error")
    else:
        flash(f"{count} convite{'s' if count != 1 else ''} enviado{'s' if count != 1 else ''}." if count
              else "Marque pelo menos um jogador que ainda não foi convidado.", "success" if count else "error")
    return redirect(url_for("tournaments.manage", slug=tournament["slug"], _anchor="convidar"))


@bp.post("/<slug>/convite/recusar")
@player_required
def invite_decline(slug):
    validate_csrf()
    tournament = _load(slug)
    db = get_db()
    friends.decline(db, tournament["id"], session["player_id"])
    db.commit()
    flash("Convite recusado.", "success")
    return _back(url_for("tournaments.my_tournaments"))


def _plain(value):
    return normalize("NFKD", value or "").encode("ascii", "ignore").decode().casefold()


def _share(tournament, enrolled):
    """Como o link do campeonato aparece ao ser compartilhado (WhatsApp, Telegram,
    Discord...): as tags og: da página (templates/_share.html) e o link que o
    botão de compartilhar copia. A descrição traz o convite para se cadastrar,
    as datas prováveis, as vagas preenchidas, a inscrição e se há prêmio (o
    prêmio sai das inscrições: sem inscrição paga não há; o valor não entra,
    porque muda a cada inscrito e os aplicativos guardam a prévia). A imagem é o
    cartão JPEG 1200 x 630 (tournament_share_image); enquanto ele não existe,
    vale a imagem como foi enviada (WebP, que nem todo aplicativo mostra)."""
    parts = []
    start, end = date_br(tournament["starts_on"]), date_br(tournament["ends_on"])
    if start and end:
        parts.append(f"Datas prováveis: {start} a {end}")
    elif start or end:
        parts.append("Datas prováveis: " + (f"início em {start}" if start else f"fim em {end}"))
    parts.append(f"Vagas Preenchidas: {enrolled} de {tournament['max_players']}")
    fee = tournament["entry_fee_cents"]
    parts.append("Inscrição: " + (format_cents(fee) if fee else "Grátis"))
    parts.append("Prêmio: " + ("Moeda W$ entre os primeiros colocados." if fee else "Não possui."))
    image = tournament["share_image"] or tournament["image"]
    return {
        "url": absolute_url(url_for("tournaments.show", slug=tournament["slug"])),
        "title": tournament["name"],
        # O convite na frente: o WhatsApp corta o fim da descrição quando ela não cabe.
        "description": "Cadastre-se, participe, ganhe W$ e suba seu Rank! " + " · ".join(parts),
        # Sem imagem do campeonato: o cartão da logo do WE Camp (a prévia padrão - public.site_share).
        "image": absolute_url(images.url("torneio", image) if image else url_for("static", filename=SHARE_IMAGE)),
        "image_alt": f"Imagem do campeonato {tournament['name']}" if image else "Logo do WE Camp - Winning Eleven",
        "card": bool(tournament["share_image"]) or not image,
    }


@bp.get("/<slug>")
def show(slug):
    db = get_db()
    tournament = _load(slug, private_ok=True)
    # Privado aberto por quem não é amigo ou convidado (o link compartilhado): a página avisa
    # que o campeonato é privado e mostra só a Visão geral - sem as outras abas, a ISO e
    # a inscrição (que o store.enroll também recusa). O resto do campeonato continua 404.
    outsider = not can_view(db, tournament)
    entries = store.entries_of(db, tournament["id"])
    player_id = session.get("player_id")
    # (Campeonato de duplas: também o parceiro da equipe.)
    my_entry = next((e for e in entries if player_id and player_id in (e["player_id"], e["partner_id"])), None)
    # A inscrição com que ele joga agora: no mata-mata da dupla do grupo, o 2º joga pela do 1º.
    play = store.play_entry(db, my_entry)
    stages = [] if outsider else _stage_views(db, tournament)
    config = store.settings_of(tournament)
    # Aba Tabela (pontos corridos, grupos, fase de liga) e aba Chaves (o mata-mata - também antes de
    # ele ser montado, nos formatos que têm).
    has_table = any(view["stage"]["kind"] != "knockout" for view in stages)
    has_bracket = bool(stages) and tournament["format"] != "league"
    # Encerrado abre na Visão geral, com os vencedores; em andamento, na fase atual (tabela ou chaves).
    current_tab = "chaves" if stages and stages[-1]["stage"]["kind"] == "knockout" else "tabela"
    tab = request.args.get("aba", current_tab if stages and tournament["status"] != "finished" else "geral")
    if tab == "tabela" and not has_table and has_bracket:
        tab = "chaves"  # (links antigos de "Tabela e chaves" das Eliminatórias)
    # Central de mensagens: os inscritos (as conversas deles) e quem gerencia (todas).
    manager = can_manage(tournament)
    talks = bool(stages) and (my_entry is not None or manager)
    if tab == "mensagens" and stages and not outsider and not (player_id or is_admin()):
        deny(403)  # o link do e-mail do convite, sem login: entra e volta para cá
    if (outsider or tab not in ("geral", "tabela", "chaves", "jogos", "artilharia", "mensagens")
            or (tab == "artilharia" and not stages) or (tab == "mensagens" and not talks)
            or (tab == "tabela" and not has_table) or (tab == "chaves" and not has_bracket)):
        tab = "geral"
    pool = store.prize_pool(db, tournament["id"])
    split = engine.parse_split(tournament["prize_split"])
    names = _names(db, tournament)
    # Seus jogos pendentes: um bloco por confronto (a ida e a volta juntas), com o
    # convite para a partida (tournament/messages.py).
    my_threads = []
    if my_entry and tournament["status"] == "running":
        my_threads = messages.pending_threads(db, tournament, play["id"])
    threads = messages.threads(db, tournament, play["id"] if play else None, everyone=manager) \
        if tab == "mensagens" else None
    talk_summary = messages.summary(db, tournament) if tab == "mensagens" and manager else None
    # Filtro "Jogador ou time" da Central: quem está nas conversas (o próprio jogador fica de fora,
    # menos para quem gerencia, que vê as de todos).
    talk_entries = None
    if threads:
        ids = {e for th in threads for e in (th["a"], th["b"])}
        if play and not manager:
            ids.discard(play["id"])
        talk_entries = [e for e in entries if e["id"] in ids]
    waiting = sum(1 for th in my_threads if th["waiting_me"])
    # Aba Jogos com mais de uma fase: uma aba por fase (?fase=<seq>); abre na fase em andamento.
    phase = None
    if tab == "jogos" and len(stages) > 1:
        running = [v["stage"]["seq"] for v in stages if v["stage"]["status"] == "running"]
        phase = request.args.get("fase", type=int)
        if phase not in [v["stage"]["seq"] for v in stages]:
            phase = running[-1] if running else stages[-1]["stage"]["seq"]
    # Times da lista (modos choose/draw): todos, com o dono quando já tem.
    team_list = [dict(row, image=team_image(row), owner=store.players_label(row["owner"], row["partner"])
                      if row["owner"] else None) for row in db.execute(
        "SELECT t.*, p.username AS owner, pp.username AS partner FROM tournament_teams tt JOIN teams t ON t.id = tt.team_id "
        "LEFT JOIN tournament_entries e ON e.tournament_id = tt.tournament_id AND e.team_id = t.id "
        "LEFT JOIN players p ON p.id = e.player_id LEFT JOIN players pp ON pp.id = e.partner_id "
        "WHERE tt.tournament_id = ? ORDER BY t.name COLLATE NOCASE", (tournament["id"],))]
    # Modo livre: a base de times vira sugestão do campo, e o nome digitado que
    # bate com um time da base usa esse time (store._entry_team).
    free_teams = []
    # (Também para o inscrito sem time: store.choose_team.)
    if (tournament["team_mode"] == "free" and tournament["status"] in ("registration", "running") and player_id
            and not outsider
            and (not my_entry or not my_entry["team_name"])):
        free_teams = [{"name": row["name"], "image": team_image(row)} for row in db.execute(
            "SELECT * FROM teams WHERE is_active = 1 ORDER BY name COLLATE NOCASE")]
    iso_row = None if outsider else iso.get(db, tournament["id"])
    # Campeonato em andamento: na aba Tabela, "Ao vivo", o placar dos jogos
    # rolando agora e a classificação com os placares ainda não confirmados;
    # na aba Jogos, o link "Ao vivo" no jogo que está rolando.
    live_table = None
    if tab == "tabela" and tournament["status"] == "running":
        live_table, stages = _live_table_view(db, tournament)
    elif tab == "jogos" and tournament["status"] == "running":
        from . import live
        live_table = live.tournament_live(db, tournament["id"])
    scorers = None
    if tab == "artilharia":
        from . import live
        # "Um time diferente a cada rodada": por jogador do WE Camp, como os pontos.
        scorers = live.tournament_scorers(db, tournament["id"], by_player=tournament["team_mode"] == "round")
    # Premiação para artilheiro e assistência: o bônus acumulado e quem leva (ou
    # levaria, com o campeonato em andamento) - store.scorer_prize_plan.
    scorer_prize = None
    if tournament["scorer_prize"] and stages and tab in ("geral", "artilharia"):
        plan = store.scorer_prize_plan(db, tournament)
        nick = {e["id"]: store.players_label(e["username"], e["partner_username"]) for e in entries}
        scorer_prize = dict(plan, paid=tournament["status"] == "finished",
                            scorers=[(nick.get(e, "?"), amount) for e, amount in plan["scorers"]],
                            assists=[(nick.get(e, "?"), amount) for e, amount in plan["assists"]])
    # "Desistir" (campeonato em andamento, inscrito ainda na disputa): a janela
    # mostra o que acontece com os jogos dele (store.withdraw_preview).
    withdraw = None
    if my_entry and store.withdraw_error(db, tournament, my_entry) is None:
        withdraw = _withdraw_view(db, tournament, my_entry)
    # Grupos dinâmicos: os grupos com os inscritos e as vagas (escolha na inscrição e troca).
    groups = store.group_views(db, tournament, entries) if store.is_dynamic(tournament) else None
    # Campeonato de duplas: as equipes esperando o 2º jogador (a inscrição pode entrar numa delas).
    doubles = store.is_doubles(tournament)
    open_teams = [dict(row, label=store.team_label(row)) for row in store.open_teams(db, tournament)] if doubles and tournament["status"] == "registration" and not my_entry and not outsider else []
    # Pódio: uma posição por inscrição; a dupla do grupo aparece uma vez, com os dois (o 2º sai da lista).
    mates = store.pair_mates(db, tournament["id"]) if store.has_ko_pairs(tournament) else {}
    podium = [dict(e, partner_id=mates[e["id"]]["player_id"], partner_username=mates[e["id"]]["username"])
              if e["id"] in mates else e
              for e in sorted((e for e in entries if e["final_position"]), key=lambda e: e["final_position"])
              if not e["pair_entry_id"]]
    return render_template(
        "tournaments/show.html", t=tournament, entries=entries, my_entry=my_entry, play_entry=play, stages=stages,
        tab=tab, has_table=has_table, has_bracket=has_bracket, ko_pairs=store.has_ko_pairs(tournament),
        groups=groups, doubles=doubles, open_teams=open_teams,
        teams_full=len(entries) >= tournament["max_players"],
        live_table=live_table, confirm_hours=setting(db, "torneios_confirmacao_horas"), scorers=scorers,
        scorer_prize=scorer_prize,
        team_list=team_list, free_teams=free_teams, team_modes=TEAM_MODES, crests=_crests(names),
        my_threads=my_threads, threads=threads, talk_summary=talk_summary, talks=talks and not outsider,
        talk_entries=talk_entries,
        waiting=waiting, phase=phase, invite_dates=messages.date_bounds(tournament),
        names=names, can_manage=manager, can_edit=can_edit(tournament), iso=iso_row,
        iso_ready=iso.downloadable(iso_row, current_app),
        format_label=formats.FORMATS[tournament["format"]], summary=formats.describe(tournament["format"], config),
        status_labels=STATUS_LABELS, pool=pool, split=split, share=_share(tournament, len(entries)),
        outsider=outsider, prizes=engine.split_prize(pool, split, 3) if pool else [],
        podium=podium,
        invite=(friends.my_invite(db, tournament["id"], player_id)
                if player_id and not my_entry and not outsider else None), withdraw=withdraw)


def _withdraw_view(db, tournament, entry):
    """A janela "Desistir": os jogos que ele perde (com o placar que fica) e a estimativa do que ele
    perde - cada jogo que falta é uma derrota (xp.loss, uma atrás da outra, e o
    débito por derrota, se a administração o configurou, até zerar o saldo)."""
    preview = store.withdraw_preview(db, tournament, entry)
    losses = preview["walkovers"] + preview["kept"]
    # (Campeonato de duplas: a equipe toda desiste - a estimativa é a de quem está vendo.)
    me = session.get("player_id") if session.get("player_id") in store.entry_players(entry) else entry["player_id"]
    points = player_xp = xp.player_xp(me)
    for _ in range(losses):
        points -= min(xp.loss(points), points)
    debit = setting(db, "torneios_derrota")
    balance = db.execute("SELECT wallet_cents FROM players WHERE id = ?", (me,)).fetchone()[0]
    partner = None
    if entry["partner_id"]:
        partner = store.entry_usernames(db, entry["id"])[1 if me == entry["player_id"] else 0]
    else:
        partner = store.pair_partner(db, entry)  # dupla do grupo, no mata-mata: a dupla toda desiste
    mine, games = store.play_entry(db, entry)["id"], []
    for match, score in store.withdraw_matches(db, tournament, entry):
        wo = (0, store.WALKOVER_GOALS) if match["home_entry_id"] == mine else (store.WALKOVER_GOALS, 0)
        games.append({"match": match, "score": score or wo, "wo": not score})
    return dict(preview, losses=losses, games=games, xp_loss=player_xp - points, partner=partner,
                wcash_loss=min(-debit * losses, balance) if debit < 0 else 0,
                pays=setting(db, "torneios_vitoria") > 0 and not tournament["scorer_prize"],
                reason_min=store.WITHDRAW_REASON_MIN, reason_max=store.WITHDRAW_REASON_MAX)


@bp.get("/<slug>/tabela-ao-vivo")
def live_tables(slug):
    """As tabelas de grupos/pontos corridos da aba Tabela, que ela recarrega a
    cada poucos segundos (static/js/live-table.js) enquanto o campeonato anda."""
    db = get_db()
    tournament = _load(slug)
    if tournament["status"] != "running":
        return ""
    live_table, stages = _live_table_view(db, tournament)
    return render_template("tournaments/_live_tables.html", t=tournament, stages=stages, live_table=live_table,
                           names=_names(db, tournament), confirm_hours=setting(db, "torneios_confirmacao_horas"))


# --- Jogador: criar, inscrever-se, carteira -----------------------------------

def _team_catalog(db):
    """Grupos de times ativos com as imagens, para escolher os times do torneio."""
    groups = []
    for group in db.execute("SELECT * FROM team_groups ORDER BY seq, name"):
        teams = [dict(row, image=team_image(row)) for row in db.execute(
            "SELECT t.* FROM team_group_members m JOIN teams t ON t.id = m.team_id "
            "WHERE m.group_id = ? AND t.is_active = 1 ORDER BY t.name COLLATE NOCASE", (group["id"],))]
        if teams:
            groups.append({"group": group, "teams": teams})
    return groups


LOOSE_GROUP_SLUG = "avulsos"


def _loose_group(db):
    """Grupo "Times avulsos": times criados por quem monta um torneio (fora da base)."""
    db.execute("INSERT OR IGNORE INTO team_groups (slug, name, seq, created_at) VALUES (?, 'Times avulsos', 900, ?)",
               (LOOSE_GROUP_SLUG, now()))
    return db.execute("SELECT id FROM team_groups WHERE slug = ?", (LOOSE_GROUP_SLUG,)).fetchone()[0]


@bp.post("/times-avulsos")
@player_required
def loose_team_new():
    """Cria (ou reaproveita, se o nome já existe) um time avulso; usado pelo Criar torneio.
    Fica na base para os próximos torneios; a administração corrige nome e escudo em Times."""
    validate_csrf()
    db = get_db()
    name = " ".join(request.form.get("name", "").split())[:60]
    if len(name) < 2:
        return {"error": "Digite o nome do time (pelo menos 2 letras)."}, 400
    existing = next((row for row in db.execute("SELECT * FROM teams WHERE is_active = 1")
                     if _plain(row["name"]) == _plain(name)), None)
    if existing:
        team_id = existing["id"]
        # Time ativo fora de qualquer grupo não aparece na lista: entra nos avulsos.
        if not db.execute("SELECT 1 FROM team_group_members WHERE team_id = ?", (team_id,)).fetchone():
            db.execute("INSERT INTO team_group_members (group_id, team_id) VALUES (?, ?)", (_loose_group(db), team_id))
            db.commit()
    else:
        team_id = db.execute("INSERT INTO teams (name, kind, created_at, updated_at) VALUES (?, 'custom', ?, ?)",
                             (name, now(), now())).lastrowid
        db.execute("INSERT INTO team_group_members (group_id, team_id) VALUES (?, ?)", (_loose_group(db), team_id))
        db.commit()
    team = db.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    return {"id": team["id"], "name": team["name"], "image": team_image(team), "existing": bool(existing)}


# --- Times dos amistosos (Rank E - friendly.team_choice) ------------------------

PLAYER_TEAMS_GROUP_SLUG = "jogadores"


def _player_teams_group(db):
    """Grupo "Times dos jogadores": os cadastrados no convite de amistoso (a administração
    edita e exclui em Times)."""
    db.execute("INSERT OR IGNORE INTO team_groups (slug, name, seq, created_at) VALUES (?, 'Times dos jogadores', "
               "950, ?)", (PLAYER_TEAMS_GROUP_SLUG, now()))
    return db.execute("SELECT id FROM team_groups WHERE slug = ?", (PLAYER_TEAMS_GROUP_SLUG,)).fetchone()[0]


def _friendly_team(f, side):
    """O time vinculado por um lado do amistoso (side = 'home' ou 'away'): nome e
    escudo, ou None."""
    name = f[side + "_team_name"]
    if not name:
        return None
    return {"name": name, "image": team_image({"name": name, "logo": f[side + "_team_logo"],
                                               "flag": f[side + "_team_flag"]})}


@bp.app_template_global()
def friendly_team(f, side):
    return _friendly_team(f, side)


@bp.app_template_global()
def friendly_team_options():
    """Os times ativos (nome e escudo) para o seletor do time do amistoso - uma vez por
    requisição. Vazio para quem ainda não chegou ao Rank E (friendly.unlocked)."""
    key = "wecamp.friendly_team_options"  # na requisição (o g dos testes atravessa as requisições)
    if key not in request.environ:
        me = session.get("player_id")
        db = get_db()
        request.environ[key] = [dict(id=row["id"], name=row["name"], image=team_image(row)) for row in db.execute(
            "SELECT * FROM teams WHERE is_active = 1 ORDER BY name COLLATE NOCASE")] \
            if me and friendly.unlocked(db, me) else []
    return request.environ[key]


def _save_logo(data):
    """Grava o escudo enviado (PNG, JPEG ou WebP até MAX_LOGO_BYTES) em TEAM_LOGOS_DIR:
    o valor de teams.logo ("upload:<arquivo>") ou None se o arquivo não serve."""
    ext = _logo_extension(data)
    if len(data) > MAX_LOGO_BYTES or not ext:
        return None
    filename = hashlib.sha256(data).hexdigest()[:24] + ext
    Path(current_app.config["TEAM_LOGOS_DIR"], filename).write_bytes(data)
    return "upload:" + filename


@bp.post("/amistosos/times")
@player_required
def friendly_team_new():
    """O jogador (Rank E) cadastra o time dele, com o escudo recortado no navegador no
    tamanho dos da base (96 x 96 - image-resize.js). Nome igual ao de um time ativo:
    devolve esse (para escolher na lista). JSON {id, name, image, existing} ou {error}."""
    validate_csrf()
    db = get_db()
    me = session["player_id"]
    if not friendly.unlocked(db, me):
        return {"error": f"O time do amistoso fica liberado quando você chegar ao Rank E ({friendly.MIN_XP} XP) "
                         "em campeonatos."}, 403
    name = " ".join(request.form.get("name", "").split())[:60]
    if len(name) < 2:
        return {"error": "Digite o nome do time (pelo menos 2 letras)."}, 400
    existing = next((row for row in db.execute("SELECT * FROM teams WHERE is_active = 1")
                     if _plain(row["name"]) == _plain(name)), None)
    if existing:
        return {"id": existing["id"], "name": existing["name"], "image": team_image(existing), "existing": True}
    upload = request.files.get("logo")
    if not upload or not upload.filename:
        return {"error": "Escolha o escudo do time."}, 400
    logo = _save_logo(upload.read(MAX_LOGO_BYTES + 1))
    if not logo:
        return {"error": "Escudo inválido: envie PNG, JPG ou WebP de até 512 KB."}, 400
    team_id = db.execute("INSERT INTO teams (name, kind, logo, created_by, created_at, updated_at) "
                         "VALUES (?, 'custom', ?, ?, ?, ?)", (name, logo, me, now(), now())).lastrowid
    db.execute("INSERT INTO team_group_members (group_id, team_id) VALUES (?, ?)", (_player_teams_group(db), team_id))
    db.commit()
    team = db.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    return {"id": team["id"], "name": team["name"], "image": team_image(team), "existing": False}


def _form_config(form, fmt):
    raw = {key: form.get(key) for key in formats.DEFAULTS[fmt] if form.get(key) is not None}
    if fmt == "dynamic_groups":
        # Um campo "group_name" por grupo (_tournament_fields.html).
        raw["group_names"] = form.getlist("group_name") if hasattr(form, "getlist") else form.get("group_names", [])
    raw["_form"] = "1"
    return formats.normalize(fmt, raw)


def _games(db):
    return db.execute("SELECT * FROM game_titles WHERE is_active = 1 ORDER BY year, name").fetchall()


def _tournament_form(db, form, games, max_fee, keep_team_ids=()):
    """O formulário de criar campeonato (e o de editar antes do início) validado:
    dict com os valores ou TournamentError/ValueError com a mensagem.
    keep_team_ids: times que já estão no campeonato valem mesmo inativos."""
    name = form.get("name", "").strip()
    if not 3 <= len(name) <= 80:
        raise TournamentError("O nome precisa ter entre 3 e 80 caracteres.")
    game_id = int(form.get("game_title_id") or 0)
    if not any(g["id"] == game_id for g in games):
        raise TournamentError("Escolha o jogo base.")
    fmt = form.get("format", "")
    if fmt not in formats.FORMATS:
        raise TournamentError("Escolha um formato.")
    max_players = int(form.get("max_players") or 0)
    if max_players < 2:
        raise TournamentError("O campeonato precisa de pelo menos 2 vagas.")
    fee = parse_cents(form.get("entry_fee") or "0")
    if fee > max_fee:
        raise TournamentError(f"A inscrição pode ser de no máximo {format_cents(max_fee)}.")
    # Sem inscrição não há prêmio para dividir: o campo nem aparece.
    split = form.get("prize_split", "") if fee else PRIZE_SPLITS[0]
    if split not in PRIZE_SPLITS:
        raise TournamentError("Escolha a divisão do prêmio.")
    config = _form_config(form, fmt)
    # Fase em duplas (aba Formato): a caixa da 1ª fase e a do Mata-mata (formats.doubles_choice).
    doubles, config["ko_pairs"] = formats.doubles_choice(fmt, form.get("doubles"), form.get("ko_doubles"))
    if fmt not in formats.GROUPED:
        config.pop("ko_pairs")
    formats.apply_doubles(fmt, config, doubles)
    error = formats.config_error(fmt, config, max_players)
    if error:
        raise TournamentError(f"Com {max_players} vagas: {error}")
    starts_on, ends_on = _dates(form)
    if not starts_on:
        raise TournamentError("Informe o início provável.")
    rules = form.get("rules", "").strip()
    if not rules:
        raise TournamentError("Escreva o regulamento / observações.")
    team_mode = form.get("team_mode", "free")
    if team_mode not in TEAM_MODES:
        raise TournamentError("Escolha como serão os times.")
    team_ids = []
    if team_mode not in ("free", "round"):
        wanted = {int(v) for v in form.getlist("team_ids") if v.isdigit()}
        if wanted:
            keep = [i for i in keep_team_ids if i in wanted]
            team_ids = [row[0] for row in db.execute(
                f"SELECT id FROM teams WHERE (is_active = 1 OR id IN ({','.join('?' * len(keep)) or 'NULL'})) "
                f"AND id IN ({','.join('?' * len(wanted))}) ORDER BY id", [*keep, *wanted])]
        if len(team_ids) < max_players:
            raise TournamentError(f"Marque pelo menos {max_players} times na lista (um por vaga); "
                                  f"há {len(team_ids)} marcados.")
    return {"name": name, "game_id": game_id, "format": fmt, "max_players": max_players, "fee": fee, "split": split,
            "config": config, "starts_on": starts_on, "ends_on": ends_on, "rules": rules[:5000],
            "team_mode": team_mode, **_form_access(form), "team_ids": team_ids,
            # Fase em duplas desde a 1ª fase: cada inscrição é uma equipe de 2 jogadores (store.is_doubles).
            "doubles": 1 if doubles else 0,
            # Só com time fixo (o jogador escolhe ou recebe um time): no "um time diferente a cada
            # rodada" a opção fica desligada.
            "scorer_prize": 1 if form.get("scorer_prize") and team_mode != "round" else 0}


def _form_access(form):
    """Quem se inscreve (a combobox "access" - store.ACCESS_MODES): {"friends_only", "invite_only"}.
    Sem ela, a caixa "friends_only" de antes."""
    return store.access_values(form.get("access") or ("friends" if form.get("friends_only") else "public"))


def _form_values(db, tournament):
    """Os dados do campeonato como o formulário de criar os manda (strings), para
    editar antes do início com o mesmo formulário."""
    values = {"name": tournament["name"], "starts_on": tournament["starts_on"] or "",
              "ends_on": tournament["ends_on"] or "", "game_title_id": str(tournament["game_title_id"]),
              "format": tournament["format"], "max_players": str(tournament["max_players"]),
              "entry_fee": format_cents(tournament["entry_fee_cents"]), "prize_split": tournament["prize_split"],
              "team_mode": tournament["team_mode"], "rules": tournament["rules"] or "",
              "access": store.access_of(tournament),
              "scorer_prize": "on" if tournament["scorer_prize"] else "",
              "doubles": "on" if store.is_doubles(tournament) else ""}
    for key, value in store.settings_of(tournament).items():
        values[key] = _form_value(value)
    # A caixa "Fase em duplas" do Mata-mata: marcada com a inscrição em dupla ou só no mata-mata (ko_pairs).
    values["ko_doubles"] = "on" if values["doubles"] or values.get("ko_pairs") == "on" else ""
    return values


def _form_value(value):
    """Um valor da configuração do formato como o formulário o manda: checkbox
    "on"/"", lista (os nomes dos grupos dinâmicos) como lista, o resto texto."""
    if isinstance(value, bool):
        return "on" if value else ""
    return list(value) if isinstance(value, list) else str(value)


@bp.route("/novo", methods=("GET", "POST"))
@player_required
def new():
    db = get_db()
    games = _games(db)
    max_fee = setting(db, "torneios_inscricao_max")
    form = request.form if request.method == "POST" else {}
    if request.method == "POST":
        # A ISO pode vir junto (etapa Patch): o tamanho é conferido antes de ler o
        # corpo, como no envio em Gerenciar (iso_upload); a imagem vai junto.
        try:
            iso.check_size(request, current_app.config["TOURNAMENT_ISO_MAX_BYTES"], extra=8 * 1024 ** 2)
        except TournamentError as error:
            flash(str(error), "error")
            return redirect(url_for("tournaments.new"))
        validate_csrf()
        try:
            values = _tournament_form(db, form, games, max_fee)
            name, game_id, fmt, max_players, fee, split, config, starts_on, ends_on, rules, team_mode, \
                friends_only, team_ids = (values[key] for key in (
                    "name", "game_id", "format", "max_players", "fee", "split", "config", "starts_on", "ends_on",
                    "rules", "team_mode", "friends_only", "team_ids"))
            invite_only = values["invite_only"]
            if not is_admin():
                open_count = db.execute("SELECT COUNT(*) FROM tournaments WHERE organizer_id = ? AND status IN "
                                        "('draft', 'registration', 'running')", (session["player_id"],)).fetchone()[0]
                limit = setting(db, "torneios_abertos_por_jogador")
                if open_count >= limit:
                    raise TournamentError(f"Você já tem {open_count} campeonato(s) em aberto (o limite é {limit}). "
                                          "Encerre ou cancele um antes de criar outro.")
            helper_ids, _ = editors.check(db, "tournament", session["player_id"],
                                          editors.parse_ids(form.getlist("helper_ids")))
            # A ISO já enviada, escolhida na lista dos amistosos (opcional): do mesmo jogo base.
            iso_value = form.get("iso", "").strip()
            chosen_iso = iso_catalog.chosen_file(db, session["player_id"], iso_value, current_app,
                                                 game_id=game_id) if iso_value else None
            # Ou o arquivo da ISO, enviado agora (vai para o archive.org depois de criar).
            iso_upload = request.files.get("iso")
            if iso_upload is not None and not iso_upload.filename:
                iso_upload = None
            if iso_upload is not None:
                if chosen_iso:
                    raise TournamentError("Escolha uma ISO da lista ou envie o arquivo da ISO, não os dois.")
                iso.check_upload(iso_upload)
            # Por último: só grava o arquivo quando o resto do formulário passou.
            upload = request.files.get("image")
            image_name = images.save("torneio", upload) if upload and upload.filename else None
        except (TournamentError, images.ImageError, ValueError) as error:
            flash(str(error), "error")
        else:
            tournament_id = db.execute(
                "INSERT INTO tournaments (slug, name, game_title_id, organizer_id, format, status, max_players, "
                "entry_fee_cents, prize_split, settings_json, rules, team_mode, team_display, starts_on, ends_on, "
                "image, friends_only, invite_only, scorer_prize, doubles, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'registration', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (f"tmp-{now()}-{session['player_id']}", name, game_id, session["player_id"], fmt, max_players, fee,
                 split, json.dumps(config), rules[:5000], team_mode, "flag", starts_on,
                 ends_on, image_name, friends_only, invite_only, values["scorer_prize"], values["doubles"], now(),
                 now())).lastrowid
            slug = f"{slugify(name)}-{tournament_id}"
            db.execute("UPDATE tournaments SET slug = ? WHERE id = ?", (slug, tournament_id))
            db.executemany("INSERT INTO tournament_teams (tournament_id, team_id) VALUES (?, ?)",
                           [(tournament_id, team_id) for team_id in team_ids])
            helpers, _ = editors.set_helpers(db, "tournament", tournament_id, session["player_id"], helper_ids,
                                             session["player_id"])
            if chosen_iso:
                iso.link(db, tournament_id, chosen_iso, session["player_id"])
            if iso_upload is not None:
                iso.save(db, store.get_tournament(db, tournament_id), iso_upload, session["player_id"])
            db.commit()
            if iso_upload is not None:
                iso.start_archive(current_app._get_current_object(), tournament_id)
            notify.helpers_changed(db, "tournament", store.get_tournament(db, tournament_id), session["player_id"],
                                   helpers, [])
            invited = _send_invites(db, store.get_tournament(db, tournament_id), _invite_ids())
            created = "Campeonato criado com inscrições abertas" + (
                f" e {invited} convite(s) enviado(s)" if invited else "")
            if iso_upload is not None:
                where = ("está sendo enviada para o archive.org; o download fica disponível quando o envio terminar"
                         if iso.archive_configured(current_app) else "fica só neste servidor (o archive.org não está "
                         "configurado aqui)")
                flash(f"{created}. A ISO foi recebida e {where}.", "success")
            elif chosen_iso:
                flash(f"{created}. A ISO \"{chosen_iso['title']}\" já está na página do campeonato; dá para trocar "
                      "quando quiser, aqui em Gerenciar.", "success")
            else:
                flash(f"{created}. Agora envie a ISO do jogo (com o patch do campeonato) ou escolha uma já enviada, "
                      "aqui em Gerenciar; dá para trocar quando quiser.", "success")
            if invite_only and not invited:
                flash("Campeonato Somente convidados: só quem você convidar se inscreve. Convide os participantes "
                      "na aba Participantes, em Convidar jogadores.", "success")
            return redirect(url_for("tournaments.manage", slug=slug, _anchor="iso"))
    selected = {int(v) for v in form.getlist("team_ids") if v.isdigit()} if form else set()
    return render_template("tournaments/new.html", games=games, form=form, max_fee=max_fee,
                           format_labels=formats.FORMATS, defaults=formats.DEFAULTS, splits=PRIZE_SPLITS,
                           matchup_labels=formats.MATCHUPS, tiebreaks=formats.TIEBREAKS,
                           min_players=formats.MIN_PLAYERS, max_players=formats.MAX_PLAYERS,
                           team_modes=TEAM_MODES, catalog=_team_catalog(db), selected=selected,
                           access_modes=store.ACCESS_MODES,
                           friends=friends.friends(db, session["player_id"]), max_helpers=editors.MAX_HELPERS,
                           helper_selected=set(editors.parse_ids(form.getlist("helper_ids"))) if form else set(),
                           candidates=friends.candidates(db, session["player_id"]), invite_selected=set(_invite_ids()),
                           iso_options=iso_catalog.tournament_options(db, session["player_id"], current_app,
                                                                      game_ids={g["id"] for g in games}),
                           iso_value=form.get("iso", "") if form else "", **_iso_limits())


def _late_enroll(tournament, team_id):
    """O convidado aceita o convite do campeonato em andamento (store.late_join):
    os outros inscritos e o organizador recebem um e-mail com os jogos novos."""
    db = get_db()
    me = session["player_id"]
    try:
        entry_id = store.late_join(db, store.get_tournament(db, tournament["id"]), me,
                                   request.form.get("team_name", ""), team_id)
        db.commit()
    except (TournamentError, InsufficientFunds, ValueError) as error:
        db.rollback()
        flash(str(error), "error")
        return
    games = db.execute("SELECT COUNT(*) FROM tournament_matches WHERE ? IN (home_entry_id, away_entry_id)",
                       (entry_id,)).fetchone()[0]
    flash(f"Você entrou no campeonato! Seus {games} jogos já estão em Meus jogos.", "success")
    nick = db.execute("SELECT username FROM players WHERE id = ?", (me,)).fetchone()[0]
    others = {row[0] for row in db.execute("SELECT player_id FROM tournament_entries WHERE tournament_id = ? "
                                           "AND withdrawn_at IS NULL AND player_id != ?", (tournament["id"], me))}
    others.add(tournament["organizer_id"])
    others.discard(me)
    subject = f"{nick} entrou no campeonato {tournament['name']}"
    text = (f"{nick} aceitou o convite e entrou no campeonato {tournament['name']}, que já está em andamento. "
            "Os jogos contra ele foram incluídos na tabela e já aparecem nos seus jogos pendentes.")
    notify.entry_notices(db, tournament, [(pid, subject, text) for pid in sorted(others)])


@bp.post("/<slug>/inscrever")
@player_required
def enroll(slug):
    validate_csrf()
    tournament = _load(slug)
    team_id = request.form.get("team_id", type=int)
    group_slot = request.form.get("group_slot", type=int)
    # Campeonato de duplas: a equipe (que espera o 2º jogador) escolhida para entrar; sem ela, uma equipe nova.
    join = request.form.get("equipe", type=int) if store.is_doubles(tournament) else None
    if tournament["status"] == "running":
        _late_enroll(tournament, team_id)
        return redirect(url_for("tournaments.show", slug=slug, aba="geral"))
    _run(lambda db, t: store.enroll(db, t, session["player_id"], request.form.get("team_name", ""), team_id,
                                    group_slot, join),
         tournament, "Inscrição feita! Você entrou na equipe." if join else
         "Inscrição feita! Agora a sua equipe espera o 2º jogador." if store.is_doubles(tournament)
         else "Inscrição feita!")
    return redirect(url_for("tournaments.show", slug=slug, aba="geral"))


@bp.post("/<slug>/meu-grupo")
@player_required
def choose_group(slug):
    """Grupos dinâmicos: o inscrito escolhe (ou troca) o seu grupo antes do início, se houver vaga."""
    validate_csrf()
    tournament = _load(slug)
    entry = store.entry_of(get_db(), tournament["id"], session["player_id"])
    if entry:
        slot = request.form.get("group_slot", type=int)
        _run(lambda db, t: store.choose_group(db, t, entry, slot), tournament, "Grupo escolhido!")
    return redirect(url_for("tournaments.show", slug=slug, aba="geral"))


@bp.post("/<slug>/meu-time")
@player_required
def choose_team(slug):
    """O inscrito sem time (o dele saiu da lista ou o modo de times mudou) escolhe outro."""
    validate_csrf()
    tournament = _load(slug)
    entry = store.entry_of(get_db(), tournament["id"], session["player_id"])
    if entry:
        team_id = request.form.get("team_id", type=int)
        _run(lambda db, t: store.choose_team(db, t, entry, request.form.get("team_name", ""), team_id),
             tournament, "Time escolhido!")
    return redirect(url_for("tournaments.show", slug=slug, aba="geral"))


@bp.post("/<slug>/sair")
@player_required
def leave(slug):
    validate_csrf()
    tournament = _load(slug)
    entry = store.entry_of(get_db(), tournament["id"], session["player_id"])
    if entry:
        # (Campeonato de duplas: sai só quem pediu; a equipe fica com o parceiro, esperando outro.)
        _run(lambda db, t: store.withdraw(db, t, entry, session["player_id"]), tournament,
             "Você saiu do campeonato; a inscrição foi devolvida.")
    return redirect(url_for("tournaments.show", slug=slug, aba="geral"))


WITHDRAW_WORD = "DESISTIR"


@bp.post("/<slug>/desistir")
@player_required
def give_up(slug):
    """Desistência com o campeonato em andamento (store.withdraw_running): o
    jogador digita DESISTIR e conta o motivo, que vai por e-mail aos organizadores."""
    validate_csrf()
    db = get_db()
    tournament = _load(slug)
    entry = store.entry_of(db, tournament["id"], session["player_id"])
    back = redirect(url_for("tournaments.show", slug=slug))
    if request.form.get("confirmar", "").strip().upper() != WITHDRAW_WORD:
        flash(f"Para desistir, digite {WITHDRAW_WORD} no campo de confirmação.", "error")
        return back
    reason = request.form.get("motivo", "")
    try:
        result = store.withdraw_running(db, store.get_tournament(db, tournament["id"]), entry, reason)
        db.commit()
    except (TournamentError, InsufficientFunds) as error:
        db.rollback()
        flash(str(error), "error")
        return back
    current = store.get_tournament(db, tournament["id"])
    entry = db.execute("SELECT * FROM tournament_entries WHERE id = ?", (entry["id"],)).fetchone()
    notify.withdrawal(db, current, entry, result)
    notify.check_completion(db, current)
    flash("Você desistiu do campeonato. Os organizadores foram avisados.", "info")
    return back


@bp.get("/carteira")
@player_required
def wallet():
    db = get_db()
    if ensure_wallet(db, session["player_id"]):
        db.commit()
    player = db.execute("SELECT username, wallet_cents FROM players WHERE id = ?", (session["player_id"],)).fetchone()
    entries = db.execute(
        "SELECT w.*, t.name AS tournament_name, t.slug FROM wallet_entries w "
        "LEFT JOIN tournaments t ON t.id = w.tournament_id WHERE w.player_id = ? ORDER BY w.id DESC LIMIT 200",
        (session["player_id"],)).fetchall()
    return render_template("tournaments/wallet.html", player=player, entries=entries, kinds=KINDS,
                           values={key: setting(db, key) for key in MONEY_SETTINGS},
                           chart=_wallet_chart(player["wallet_cents"], entries))


def _wallet_chart(current, entries):
    """Saldo depois de cada movimento do extrato (gráfico da Carteira W$), do mais
    antigo ao mais recente. `entries` vem do mais recente para o mais antigo: o
    saldo é refeito de trás para frente a partir do saldo atual. O eixo vai do
    menor ao maior saldo (com marcações redondas), não do zero: perto do saldo
    inicial de W$1.000, os movimentos de centavos sumiriam."""
    running, points = current, []
    for e in entries:
        description = KINDS.get(e["kind"], e["kind"])
        if e["tournament_name"]:
            description += f" · {e['tournament_name']}"
        elif e["note"]:
            description += f" · {e['note']}"
        amount = e["amount_cents"]
        points.append({"balance": running, "balance_label": format_cents(running),
                       "amount_label": ("+" if amount > 0 else "") + format_cents(amount), "positive": amount > 0,
                       "description": description, "date": format_local(e["created_at"])})
        running -= amount
    points.reverse()
    if not points:
        return {"points": []}
    low, high = min(p["balance"] for p in points), max(p["balance"] for p in points)
    # Passo "redondo" (1, 2, 2,5 ou 5 x 10^n centavos) para umas 4 faixas.
    raw = max((high - low) / 4, 25)
    magnitude = 10 ** (len(str(int(raw))) - 1)
    step = next(m * magnitude for m in (1, 2, 2.5, 5, 10) if m * magnitude >= raw)
    low, high = (low // step) * step, -(-high // step) * step
    if high == low:
        high = low + step
    ticks, value = [], low
    while value <= high + 1e-9:
        ticks.append({"value": value, "label": format_cents(round(value))})
        value += step
    return {"points": points, "low": low, "high": high, "ticks": ticks}


# --- Organizador --------------------------------------------------------------

def _pending_form_values(values):
    """Os dados de uma alteração que espera confirmação (changes.values_of, o
    formulário validado) de volta como o formulário os manda (strings), para o
    Gerenciar abrir já com ela."""
    form = {"name": values["name"], "starts_on": values["starts_on"] or "", "ends_on": values["ends_on"] or "",
            "game_title_id": str(values["game_id"]), "format": values["format"],
            "max_players": str(values["max_players"]), "entry_fee": format_cents(values["fee"]),
            "prize_split": values["split"], "team_mode": values["team_mode"], "rules": values["rules"] or "",
            "access": store.access_of(values),
            "scorer_prize": "on" if values.get("scorer_prize") else "",
            "doubles": "on" if values.get("doubles") else ""}
    for key, value in values["config"].items():
        form[key] = _form_value(value)
    form["ko_doubles"] = "on" if form["doubles"] or form.get("ko_pairs") == "on" else ""
    return form


def _needs_confirmation(db, tournament):
    """Com ajudantes, o que um responsável muda espera a confirmação de outro
    (tournament/changes.py). A administração do WE Camp edita direto."""
    return not is_admin() and changes.needs_confirmation(db, tournament)


def _change_proposed(db, tournament, change):
    """Depois de guardar uma parte da alteração: os outros responsáveis recebem
    o e-mail com o antes e o depois, e quem alterou fica sabendo o que falta."""
    if change is None:
        flash("Ficou igual ao que já vale no campeonato: não há o que confirmar.", "info")
        return
    current = store.get_tournament(db, tournament["id"])
    items = changes.diff(db, current, change)
    notify.tournament_change_request(db, current, change, items, changes.preview(db, current, change)["effects"])
    others = [p["username"] for p in changes.responsible(db, current) if p["id"] != change["requested_by"]]
    flash("Alteração guardada: ela entra quando outro responsável confirmar. "
          f"{', '.join(others)} {'recebeu' if len(others) == 1 else 'receberam'} o e-mail com o antes e o depois.",
          "success")


@bp.get("/<slug>/gerenciar")
def manage(slug):
    tournament = _load(slug)
    if not can_edit(tournament):
        deny(403)
    db = get_db()
    me = session.get("player_id")
    # Os ajudantes (tournament/editors.py) só veem os dados, a imagem e a ISO.
    full = can_manage(tournament)
    stages = _stage_views(db, tournament)
    current = stages[-1] if stages else None
    # Jogos com pênaltis -> gols dos outros jogos (os campos só aparecem com empate): o jogo
    # de desempate (store.needs_pens), que conta sozinho - (0, 0).
    decisive = {}
    if current and current["stage"]["kind"] == "knockout":
        for rnd in current["bracket"]:
            for item in rnd["items"]:
                for decider in item["deciders"]:
                    if store.needs_pens(db, decider):
                        decisive[decider["id"]] = (0, 0)
    can_advance = can_finish = next_stage = False
    if current and tournament["status"] == "running":
        complete = store.stage_complete(db, current["stage"])
        next_stage = store.has_next_stage(tournament, current["stage"])
        can_advance, can_finish = complete and next_stage, complete and not next_stage
    # Empate em jogos restantes (draw_remaining): os jogos sem resultado da fase de tabela atual.
    draw_rest = _remaining_matches(db, tournament, current) if full else None
    # Reabrir as inscrições (store.reopen_registration): só sem nenhum jogo disputado.
    reopen_block = store.reopen_block(db, tournament) if tournament["status"] == "running" else None
    # Desfazer o mata-mata (store.undo_advance): gerado e sem nenhum jogo dele disputado.
    undo_advance_from = None
    if tournament["status"] == "running" and not store.undo_advance_block(db, tournament):
        undo_advance_from = PREVIOUS_STAGE.get(stages[-2]["stage"]["kind"], "fase anterior")
    # Convidar jogador novo com o campeonato em andamento (store.late_join): antes do mata-mata.
    late_join = tournament["status"] == "running" and store.late_join_block(db, tournament) is None
    open_reports = db.execute(
        "SELECT m.* FROM tournament_matches m JOIN tournament_stages s ON s.id = m.stage_id "
        "WHERE s.tournament_id = ? AND m.status IN ('disputed', 'reported') ORDER BY m.status = 'reported', m.id",
        (tournament["id"],)).fetchall()
    iso_row = iso.get(db, tournament["id"])
    entries = store.entries_of(db, tournament["id"])
    # Ajudantes e a alteração que espera a confirmação de outro responsável
    # (tournament/changes.py): o antes e o depois e o que acontece ao confirmar.
    helpers = editors.helpers(db, "tournament", tournament["id"])
    change = changes.get(db, tournament["id"])
    pending_values = changes.values_of(change)
    change_view = None
    if change is not None:
        change_view = {"row": change, "diff": changes.diff(db, tournament, change),
                       "preview": changes.preview(db, tournament, change),
                       "mine": bool(me) and change["requested_by"] == me,
                       "can_confirm": changes.can_confirm(db, tournament, change, me, is_admin()),
                       # De quem a alteração espera a confirmação: os outros responsáveis.
                       "waiting": [p["username"] for p in changes.responsible(db, tournament)
                                   if p["id"] != change["requested_by"]]}
    # Quem o organizador pode pôr de ajudante: os amigos dele (e quem já é ajudante).
    helper_options = []
    if full:
        helper_options = [dict(p) for p in friends.friends(db, tournament["organizer_id"])]
        known = {p["id"] for p in helper_options}
        helper_options += [{"id": p["id"], "username": p["username"]} for p in helpers if p["id"] not in known]
    # Antes do início: o formulário de criar, com os dados atuais (edit). Os times do
    # campeonato fora dos grupos da base (inativos) aparecem num grupo à parte.
    edit_form = None
    if tournament["status"] == "registration":
        selected = {row[0] for row in db.execute("SELECT team_id FROM tournament_teams WHERE tournament_id = ?",
                                                 (tournament["id"],))}
        form_values = _form_values(db, tournament)
        # Com os dados de uma alteração esperando confirmação, o formulário já abre com ela.
        if pending_values and pending_values.get("kind") == "full":
            selected, form_values = set(pending_values["team_ids"]), _pending_form_values(pending_values)
        catalog = _team_catalog(db)
        shown = {team["id"] for group in catalog for team in group["teams"]}
        extra = [dict(row, image=team_image(row)) for row in db.execute(
            "SELECT t.* FROM tournament_teams tt JOIN teams t ON t.id = tt.team_id WHERE tt.tournament_id = ? "
            "ORDER BY t.name COLLATE NOCASE", (tournament["id"],)) if row["id"] not in shown]
        if extra:
            catalog.append({"group": {"name": "Outros times deste campeonato", "slug": "outros"}, "teams": extra})
        organizer = tournament["organizer_id"]
        edit_form = {"games": _games(db), "max_fee": setting(db, "torneios_inscricao_max"),
                     "form": form_values, "catalog": catalog, "selected": selected,
                     # O aviso antes de salvar (quantos inscritos saem ou ficam sem time).
                     "edit_entries": [{"team": e["team_id"], "named": bool(e["team_name"]),
                                  "friend": e["player_id"] == organizer or store.are_friends(db, e["player_id"], organizer),
                                  "invited": store.is_invited(db, tournament["id"], e["player_id"])}
                                 for e in entries]}
    # Depois do início: o formulário curto, com os dados atuais ou os da alteração pendente.
    basic = pending_values if pending_values and pending_values.get("kind") == "basic" else {
        "name": tournament["name"], "starts_on": tournament["starts_on"], "ends_on": tournament["ends_on"],
        "rules": tournament["rules"], "friends_only": tournament["friends_only"],
        "invite_only": tournament["invite_only"]}
    entry_search = request.args.get("inscrito", "").strip()
    shown_entries = [e for e in entries if entry_search.lower() in " ".join(
        str(e[key] or "") for key in ("username", "partner_username", "team_name")).lower()] if entry_search else entries
    groups = store.group_views(db, tournament, entries) if store.is_dynamic(tournament) else None
    # Ordem dinâmica do mata-mata: a chave em rascunho, para o organizador arrastar e confirmar.
    bracket_board = None
    arranging = store.arranging_stage(db, tournament) if full else None
    if arranging is not None and current and current["bracket"]:
        by_id = {e["id"]: e for e in entries}
        # Dupla do grupo: o chip mostra "A & B" e o grupo (no lugar do time).
        for entry_id, (group_name, label) in _pair_names(db, tournament).items():
            if entry_id in by_id:
                by_id[entry_id] = dict(by_id[entry_id], username=label, team_name=group_name)
        bracket_board = {"round_name": current["bracket"][0]["name"],
                         "repechage": store.settings_of(arranging).get("repechage", True),
                         "pairs": [[by_id.get(a), by_id.get(b)] for a, b in store.bracket_pairs(db, arranging["id"])]}

    # Times dos inscritos por arrastar e soltar (store.assign_teams): antes do início, quem criou;
    # nos modos com lista, os times sem dono ficam à parte para arrastar.
    team_board = None
    if full and tournament["status"] == "registration" and tournament["team_mode"] != "round":
        def crest(team_id, name):
            row = db.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone() if team_id else None
            return team_image(row) if row is not None else generated_badge(name or "?")
        team_board = {
            "pool": [dict(row, image=team_image(row)) for row in store.available_teams(db, tournament["id"])]
            if tournament["team_mode"] in ("choose", "draw") else None,
            "crests": {e["id"]: crest(e["team_id"], e["team_name"]) for e in entries if e["team_name"]}}
    # "Ver placar" (o card do jogo no Ao vivo) ou "Selecionar placar" (a janela com os cards sem jogo).
    live_cards = {}
    if full and current and tournament["status"] == "running":
        from . import live
        live_cards = live.linked_cards(db, [row[0] for row in db.execute(
            "SELECT m.id FROM tournament_matches m JOIN tournament_stages s ON s.id = m.stage_id "
            "WHERE s.tournament_id = ?", (tournament["id"],))])
    # Quem desistiu: por que não pode voltar agora (store.return_error), ou None = o botão "Voltar ao campeonato".
    return_blocks = {e["id"]: store.return_error(db, tournament, e) for e in entries if e["withdrawn_at"]} \
        if full and tournament["status"] == "running" else {}
    return render_template("tournaments/manage.html", t=tournament, entries=entries, shown_entries=shown_entries,
                           return_blocks=return_blocks,
                           live_cards=live_cards,
                           entry_nicks={e["id"]: store.players_label(e["username"], e["partner_username"])
                                        for e in entries},
                           doubles=store.is_doubles(tournament), incomplete=store.incomplete_teams(db, tournament),
                           groups=groups, bracket_board=bracket_board, team_board=team_board, steps=STEPS,
                           format_label=formats.FORMATS.get(tournament["format"], tournament["format"]),
                           summary=formats.describe(tournament["format"], store.settings_of(tournament))
                           if tournament["format"] in formats.FORMATS else "",
                           doubles_text=formats.doubles_text(tournament["format"], store.settings_of(tournament),
                                                             store.is_doubles(tournament)),
                           entry_search=entry_search, editing=edit_form is not None, **(edit_form or {}),
                           full=full, helpers=helpers, helper_options=helper_options,
                           max_helpers=editors.MAX_HELPERS, change=change_view, basic=basic,
                           needs_confirmation=_needs_confirmation(db, tournament),
                           format_labels=formats.FORMATS, matchup_labels=formats.MATCHUPS, tiebreaks=formats.TIEBREAKS,
                           defaults=formats.DEFAULTS, splits=PRIZE_SPLITS, min_players=formats.MIN_PLAYERS,
                           max_players=formats.MAX_PLAYERS, team_modes=TEAM_MODES,
                           access_modes=store.ACCESS_MODES, access=store.access_of(tournament),
                           basic_access=store.access_of(basic),
                           open_reports=open_reports,
                           current=current, stages=stages, names=_names(db, tournament), decisive=decisive,
                           auto_finish_at=notify.auto_finish_at(tournament),
                           can_advance=can_advance, can_finish=can_finish, is_admin=is_admin(), reopen_block=reopen_block,
                           draw_rest=draw_rest, draw_next=next_stage,
                           undo_advance_from=undo_advance_from, status_labels=STATUS_LABELS, iso=iso_row, iso_uploading=iso.uploading(iso_row),
                           iso_source=iso_catalog.source_view(db, iso_row["source"]) if iso.chosen(iso_row) else None,
                           iso_options=iso_catalog.tournament_options(db, me, current_app,
                                                                      game_ids={tournament["game_title_id"]},
                                                                      exclude_tournament=tournament["id"]),
                           archive_configured=iso.archive_configured(current_app), **_iso_limits(),
                           candidates=friends.candidates(db, tournament["organizer_id"], tournament["id"],
                                                         tournament["friends_only"])
                           if full and (tournament["status"] == "registration" or late_join) else None,
                           late_join=late_join,
                           invited=friends.invite_status(db, tournament["id"]), invite_labels=friends.INVITE_LABELS)


@bp.post("/<slug>/ajudantes")
@manager_required
def helpers_save(tournament):
    """O organizador escolhe os amigos que ajudam a editar os dados, a imagem e
    a ISO do campeonato (tournament/editors.py). Quem entra ou sai é avisado."""
    db = get_db()
    try:
        added, removed = editors.set_helpers(db, "tournament", tournament["id"], tournament["organizer_id"],
                                             editors.parse_ids(request.form.getlist("helper_ids")),
                                             session.get("player_id"))
        db.commit()
    except TournamentError as error:
        db.rollback()
        flash(str(error), "error")
    else:
        notify.helpers_changed(db, "tournament", tournament, session.get("player_id"), added, removed)
        flash("Ajudantes atualizados. " + (
            "O que um responsável alterar nos dados, na imagem ou na ISO espera a confirmação de outro."
            if changes.needs_confirmation(db, tournament) else "Sem ajudantes, as alterações entram direto."), "success")
    return redirect(url_for("tournaments.manage", slug=tournament["slug"], _anchor="ajudantes"))


@bp.post("/<slug>/alteracao/<acao>")
@editor_required
def change_action(tournament, acao):
    """Confirma, recusa ou cancela a alteração do campeonato que espera
    confirmação (tournament/changes.py): confirmar e recusar, só outro
    responsável (ou a administração); cancelar, só quem a fez."""
    if acao not in ("confirmar", "recusar", "cancelar"):
        abort(404)
    db = get_db()
    me = session.get("player_id")
    back = redirect(url_for("tournaments.manage", slug=tournament["slug"], _anchor="alteracao"))
    current = store.get_tournament(db, tournament["id"])
    change = changes.get(db, tournament["id"])
    if change is None:
        flash("Não há alteração esperando confirmação.", "error")
        return back
    items = changes.diff(db, current, change)  # o antes e o depois, enquanto ainda é "antes"
    if acao == "cancelar":
        if not me or change["requested_by"] != me:
            flash("Só quem fez a alteração pode cancelá-la; os outros responsáveis podem recusar.", "error")
            return back
        changes.discard(db, change)
        db.commit()
        notify.tournament_change_done(db, current, change, items, "cancelled", by_id=me)
        flash("Alteração cancelada: o campeonato continua como estava.", "success")
        return back
    if not changes.can_confirm(db, current, change, me, is_admin()):
        flash("A alteração precisa ser confirmada por outro responsável pelo campeonato, não por quem a fez.", "error")
        return back
    if acao == "recusar":
        changes.discard(db, change)
        db.commit()
        notify.tournament_change_done(db, current, change, items, "refused", by_id=me,
                                      reason=request.form.get("motivo"))
        flash("Alteração recusada: o campeonato continua como estava.", "success")
        return back
    try:
        result = changes.confirm(db, current, change)
        db.commit()
    except (TournamentError, InsufficientFunds, ValueError) as error:
        db.rollback()
        flash(f"A alteração não pôde ser confirmada: {error}", "error")
        return back
    if result["iso"]:
        iso.start_archive(current_app._get_current_object(), tournament["id"])
    updated = store.get_tournament(db, tournament["id"])
    notify.entry_notices(db, updated, result["notices"])
    notify.tournament_change_done(db, updated, change, items, "confirmed", by_id=me)
    players = len({player for player, _, _ in result["notices"]})
    flash("Alteração confirmada: o campeonato já está atualizado."
          + (f" {players} inscrito(s) avisado(s) por e-mail." if players else ""), "success")
    return back


@bp.get("/<slug>/alteracao/iso")
@editor_required
def change_file(tournament):
    """A ISO nova da alteração que espera confirmação, para os responsáveis
    conferirem antes de confirmar (ela ainda está só neste servidor)."""
    db = get_db()
    change = changes.get(db, tournament["id"])
    if change is None or not change["stored_name"]:
        abort(404)
    source = iso_catalog.source_file(db, change["iso_source"]) if change["iso_source"] else None
    if source is not None:
        response = _send_iso_file(source["stored_name"], source["original_filename"], source["archive_url"],
                                  source["local_removed_at"], protected=True)
    else:
        response = _send_iso_file(change["stored_name"], change["original_filename"], None, None, protected=True)
    if response is None:
        abort(404)
    return response


# As abas do Gerenciar (as etapas do cadastro - tournaments/manage.html, static/js/steps.js).
STEPS = ("basico", "patch", "formato", "participantes", "premiacao", "administradores")


def _step_anchor(default="dados"):
    """A aba de onde o formulário foi salvo (campo "etapa"), para voltar a ela."""
    step = request.form.get("etapa", "")
    return f"etapa-{step}" if step in STEPS else default


@bp.post("/<slug>/editar")
@editor_required
def edit(tournament):
    db = get_db()
    me = session.get("player_id")
    pending = _needs_confirmation(db, tournament)
    if tournament["status"] == "registration":
        # Antes do início: tudo o que se escolheu ao criar (store.update_before_start
        # cuida de quem já está inscrito e manda os avisos). Com ajudantes, a
        # alteração fica guardada até outro responsável confirmar (changes.py).
        current = store.get_tournament(db, tournament["id"])
        keep = [row[0] for row in db.execute("SELECT team_id FROM tournament_teams WHERE tournament_id = ?",
                                             (tournament["id"],))]
        change, notices = None, []
        try:
            values = _tournament_form(db, request.form, _games(db), setting(db, "torneios_inscricao_max"), keep)
            if pending:
                change = changes.propose_values(db, current, me, values)
            else:
                notices = store.update_before_start(db, current, values, me)
        except (TournamentError, InsufficientFunds, ValueError) as error:
            db.rollback()
            flash(str(error), "error")
            return redirect(url_for("tournaments.manage", slug=tournament["slug"], _anchor=_step_anchor()))
        db.commit()
        if pending:
            _change_proposed(db, tournament, change)
            return redirect(url_for("tournaments.manage", slug=tournament["slug"], _anchor="alteracao"))
        notify.entry_notices(db, store.get_tournament(db, tournament["id"]), notices)
        players = len({player for player, _, _ in notices})
        flash("Campeonato atualizado." + (f" {players} inscrito(s) avisado(s) por e-mail." if players else ""),
              "success")
        return redirect(url_for("tournaments.manage", slug=tournament["slug"], _anchor=_step_anchor()))
    name = request.form.get("name", "").strip()
    try:
        if not 3 <= len(name) <= 80:
            raise TournamentError("O nome precisa ter entre 3 e 80 caracteres.")
        starts_on, ends_on = _dates(request.form)
        values = {"name": name, "rules": request.form.get("rules", "").strip()[:5000], "starts_on": starts_on,
                  "ends_on": ends_on, **_form_access(request.form)}
        change = changes.propose_values(db, store.get_tournament(db, tournament["id"]), me, values, "basic") \
            if pending else None
    except TournamentError as error:
        db.rollback()
        flash(str(error), "error")
    else:
        if pending:
            db.commit()
            _change_proposed(db, tournament, change)
            return redirect(url_for("tournaments.manage", slug=tournament["slug"], _anchor="alteracao"))
        db.execute("UPDATE tournaments SET name = ?, rules = ?, starts_on = ?, ends_on = ?, friends_only = ?, "
                   "invite_only = ?, updated_at = ? WHERE id = ?",
                   (values["name"], values["rules"], starts_on, ends_on, values["friends_only"],
                    values["invite_only"], now(), tournament["id"]))
        db.commit()
        flash("Campeonato atualizado.", "success")
    return redirect(url_for("tournaments.manage", slug=tournament["slug"], _anchor=_step_anchor(None)))


@bp.post("/<slug>/imagem")
@editor_required
def tournament_image(tournament):
    """Envia, troca ou remove a imagem do torneio (organizador, ajudante ou admin).
    Com ajudantes, a imagem nova espera a confirmação de outro responsável."""
    db = get_db()
    old = tournament["image"]
    if request.form.get("acao") == "remover":
        new_name, message = None, "Imagem do campeonato removida."
    else:
        upload = request.files.get("image")
        if not upload or not upload.filename:
            flash("Escolha uma imagem.", "error")
            return redirect(url_for("tournaments.manage", slug=tournament["slug"], _anchor="imagem"))
        try:
            new_name = images.save("torneio", upload)
        except images.ImageError as error:
            flash(str(error), "error")
            return redirect(url_for("tournaments.manage", slug=tournament["slug"], _anchor="imagem"))
        message = "Imagem do campeonato salva."
    if _needs_confirmation(db, tournament):
        change = changes.propose_image(db, store.get_tournament(db, tournament["id"]), session.get("player_id"),
                                       new_name)
        db.commit()
        _change_proposed(db, tournament, change)
        return redirect(url_for("tournaments.manage", slug=tournament["slug"], _anchor="alteracao"))
    # O cartão do link compartilhado era da imagem antiga: o navegador monta o da
    # nova ao voltar para Gerenciar (tournament_share_image).
    db.execute("UPDATE tournaments SET image = ?, share_image = NULL, updated_at = ? WHERE id = ?",
               (new_name, now(), tournament["id"]))
    db.commit()
    images.delete("torneio", old)
    images.delete("torneio", tournament["share_image"])
    flash(message, "success")
    return redirect(url_for("tournaments.manage", slug=tournament["slug"], _anchor="imagem"))


@bp.post("/<slug>/imagem-compartilhar")
@editor_required
def tournament_share_image(tournament):
    """Guarda a imagem do campeonato como ela aparece no link compartilhado: um
    JPEG 1200 x 630 que o navegador de quem gerencia monta a partir da imagem
    (static/js/share-image.js) ao abrir o campeonato ou o Gerenciar. A imagem é
    guardada em WebP, que WhatsApp e Telegram não mostram, e o servidor não
    mexe em imagem (app/images.py). `origem` é a imagem de que o cartão saiu:
    se ela já foi trocada, o cartão não serve mais."""
    if not tournament["image"] or request.form.get("origem") != tournament["image"]:
        return "", 409
    upload = request.files.get("image")
    try:
        if not upload or not upload.filename:
            raise images.ImageError("Faltou a imagem.")
        new_name = images.save("torneio", upload, only=(".jpg",))
    except images.ImageError as error:
        return str(error), 400
    db = get_db()
    db.execute("UPDATE tournaments SET share_image = ? WHERE id = ?", (new_name, tournament["id"]))
    db.commit()
    images.delete("torneio", tournament["share_image"])
    return "", 204


# --- ISO do torneio (app/tournament/iso.py) ----------------------------------

def _iso_limits():
    return {"iso_max_bytes": current_app.config["TOURNAMENT_ISO_MAX_BYTES"],
            "iso_accept": ",".join(f".{e}" for e in sorted(iso.EXTENSIONS))}


def _save_iso(tournament, upload):
    """Guarda a ISO e começa o envio para o archive.org (mensagem nos dois casos).
    Com ajudantes, a ISO nova fica guardada até outro responsável confirmar
    (changes.propose_iso). Devolve a âncora do Gerenciar para onde voltar."""
    db = get_db()
    pending = _needs_confirmation(db, tournament)
    change = None
    try:
        iso.check_upload(upload)
        if pending:
            change = changes.propose_iso(db, store.get_tournament(db, tournament["id"]), session.get("player_id"),
                                         upload)
        else:
            iso.save(db, tournament, upload, session.get("player_id"))
        db.commit()
    except TournamentError as error:
        db.rollback()
        flash(f"A ISO não foi aceita: {error}", "error")
        return "iso"
    if pending:
        _change_proposed(db, tournament, change)
        return "alteracao"
    app = current_app._get_current_object()
    if iso.archive_configured(app):
        flash("ISO recebida. Ela está sendo enviada para o archive.org; o download fica disponível quando o envio "
              "terminar.", "success")
    else:
        flash("ISO recebida. O archive.org não está configurado neste servidor: a ISO fica só aqui.", "success")
    iso.start_archive(app, tournament["id"])
    return None


@bp.post("/<slug>/iso")
def iso_upload(slug):
    # Sem @editor_required: o tamanho é conferido antes de ler o formulário
    # (o CSRF lê o corpo inteiro, que pode ter centenas de MB).
    tournament = _load(slug)
    if not can_edit(tournament):
        deny(403)
    anchor = None
    try:
        iso.check_size(request, current_app.config["TOURNAMENT_ISO_MAX_BYTES"])
    except TournamentError as error:
        flash(str(error), "error")
    else:
        validate_csrf()
        upload = request.files.get("iso")
        if upload is None or not upload.filename:
            flash("Selecione o arquivo da ISO.", "error")
        else:
            anchor = _save_iso(tournament, upload)
    return redirect(url_for("tournaments.manage", slug=slug, _anchor=anchor))


@bp.post("/<slug>/iso/escolher")
@editor_required
def iso_choose(tournament):
    """A ISO do campeonato escolhida na lista dos amistosos (as já enviadas -
    iso_catalog.chosen_file), em vez de enviar o arquivo. Com ajudantes, ela
    espera a confirmação de outro responsável, como a ISO enviada."""
    db = get_db()
    me = session.get("player_id")
    pending = _needs_confirmation(db, tournament)
    try:
        file = iso_catalog.chosen_file(db, me, request.form.get("iso", ""), current_app,
                                       game_id=tournament["game_title_id"], exclude_tournament=tournament["id"])
        if pending:
            change = changes.propose_iso_choice(db, store.get_tournament(db, tournament["id"]), me, file)
        else:
            iso.link(db, tournament["id"], file, me)
        db.commit()
    except TournamentError as error:
        db.rollback()
        flash(f"A ISO não foi trocada: {error}", "error")
        return redirect(url_for("tournaments.manage", slug=tournament["slug"], _anchor="iso"))
    if pending:
        _change_proposed(db, tournament, change)
        return redirect(url_for("tournaments.manage", slug=tournament["slug"],
                                _anchor="alteracao" if change else "iso"))
    flash(f"Pronto: a ISO do campeonato agora é \"{file['title']}\" ({file['original_filename']}).", "success")
    return redirect(url_for("tournaments.manage", slug=tournament["slug"], _anchor="iso"))


@bp.post("/<slug>/iso/archive-org")
@editor_required
def iso_retry(tournament):
    row = iso.get(get_db(), tournament["id"])
    if row is None or row["local_removed_at"] or iso.chosen(row):
        flash("A ISO já está no archive.org.", "error")
    elif iso.uploading(row):
        flash("O envio para o archive.org já está em andamento.", "error")
    elif not iso.archive_configured(current_app):
        flash("O archive.org não está configurado neste servidor.", "error")
    else:
        iso.start_archive(current_app._get_current_object(), tournament["id"])
        flash("Enviando a ISO para o archive.org de novo.", "success")
    return redirect(url_for("tournaments.manage", slug=tournament["slug"]))


@bp.get("/<slug>/iso/status")
def iso_status(slug):
    """Situação do envio da ISO do torneio para o archive.org (barra de progresso em Gerenciar)."""
    tournament = _load(slug)
    if not can_edit(tournament):
        abort(403)
    row = iso.heal(current_app._get_current_object(), "tournament_isos", iso.get(get_db(), tournament["id"]))
    return jsonify(iso.status(row, current_app))


@bp.get("/<slug>/iso")
def iso_download(slug):
    """Só para quem está logado. Depois de confirmada no archive.org, a cópia
    deste servidor não existe mais: redireciona para lá."""
    tournament = _load(slug)
    if "player_id" not in session and not is_admin():
        return redirect(url_for("players.login", next=request.path))
    row = iso.get(get_db(), tournament["id"])
    if row is None:
        abort(404)
    if not iso.downloadable(row, current_app):
        flash("A ISO ainda está sendo enviada para o archive.org. Tente de novo em alguns minutos.", "error")
        return redirect(url_for("tournaments.show", slug=slug, aba="geral"))
    if not row["local_removed_at"] and current_app.config["SERVE_DOWNLOADS_LOCALLY"]:
        return send_from_directory(current_app.config["DOWNLOADS_DIR"], row["stored_name"], as_attachment=True,
                                   download_name=row["original_filename"])
    return redirect(row["archive_url"])


@bp.post("/<slug>/iniciar")
@manager_required
def start(tournament):
    # Os dados do campeonato (formato, vagas, times...) com uma alteração esperando confirmação: o
    # sorteio espera. Só a imagem ou a ISO pendentes não atrapalham (dá para confirmar depois).
    pending = changes.get(get_db(), tournament["id"])
    if pending is not None and pending["values_json"]:
        flash("Há uma alteração dos dados do campeonato esperando confirmação: confirme, recuse ou cancele antes "
              "de sortear.", "error")
        return redirect(url_for("tournaments.manage", slug=tournament["slug"], _anchor="alteracao"))
    ok = _run(store.start, tournament, None)
    if ok:
        db = get_db()
        started = store.get_tournament(db, tournament["id"])
        if store.arranging_stage(db, started):
            # Ordem dinâmica do mata-mata: os e-mails dos jogos saem quando a chave for confirmada.
            flash("Sorteio feito: o campeonato começou! Confira as chaves do mata-mata, arraste os jogadores se "
                  "quiser e confirme o chaveamento para liberar os jogos.", "success")
            return redirect(url_for("tournaments.manage", slug=tournament["slug"], _anchor="chaveamento"))
        flash("Sorteio feito: o campeonato começou!", "success")
        notify.tournament_started(db, started)
    return redirect(url_for("tournaments.show", slug=tournament["slug"]) if ok
                    else url_for("tournaments.manage", slug=tournament["slug"]))


@bp.post("/<slug>/reabrir-inscricoes")
@manager_required
def reopen_registration(tournament):
    """Desfaz o sorteio de um campeonato iniciado sem nenhum jogo disputado
    (store.reopen_registration): as inscrições voltam a ficar abertas. Quem já
    recebeu o "está valendo" por e-mail recebe o aviso de que o sorteio será
    refeito (com a chave do mata-mata ainda em rascunho, ninguém foi avisado)."""
    db = get_db()
    draft = store.arranging_stage(db, tournament) is not None
    players = [row["player_id"] for row in store.entries_of(db, tournament["id"])]
    ok = _run(store.reopen_registration, tournament,
              "Inscrições reabertas: o sorteio foi desfeito. Inclua quem faltou e inicie de novo para sortear.")
    if ok and not draft:
        text = (f"As inscrições de {tournament['name']} foram reabertas pela organização para a entrada de novos "
                "participantes. O sorteio feito antes foi desfeito: os jogos que você recebeu não valem mais.\n\n"
                "Sua inscrição continua garantida" + (", com o mesmo time" if tournament["team_mode"] != "round" else "")
                + ". Quando o campeonato iniciar de novo, você recebe por e-mail os jogos do novo sorteio.")
        notify.entry_notices(db, tournament, [(player_id, f"🔄 {tournament['name']}: inscrições reabertas", text)
                                              for player_id in players])
    return redirect(url_for("tournaments.manage", slug=tournament["slug"]))


# A fase antes do mata-mata, para os textos de Desfazer o mata-mata.
PREVIOUS_STAGE = {"groups": "fase de grupos", "league": "tabela dos pontos corridos", "swiss": "fase de liga"}


@bp.post("/<slug>/desfazer-mata-mata")
@manager_required
def undo_advance(tournament):
    """Desfaz o mata-mata gerado sem nenhum jogo disputado (store.undo_advance):
    a fase anterior volta a ficar completa e o mata-mata é sorteado de novo em
    "Gerar próxima fase". Com a chave já liberada (fora do rascunho da Ordem
    dinâmica), todos os inscritos recebem o aviso de que o sorteio será refeito."""
    db = get_db()
    draft = store.arranging_stage(db, tournament) is not None
    stages = store.stages_of(db, tournament["id"])
    previous = PREVIOUS_STAGE.get(stages[-2]["kind"], "fase anterior") if len(stages) > 1 else "fase anterior"
    players = [row["player_id"] for row in store.entries_of(db, tournament["id"]) if not row["withdrawn_at"]]
    ok = _run(store.undo_advance, tournament, f"Mata-mata desfeito: a {previous} voltou a ficar completa. Use "
              "Gerar próxima fase para sortear o mata-mata de novo" + ("." if draft else
                                                                       "; os inscritos foram avisados por e-mail."))
    if ok and not draft:
        text = (f"Houve uma discordância no sorteio do mata-mata de {tournament['name']} e esse sorteio será refeito. "
                "Os confrontos do mata-mata que você recebeu não valem mais.\n\n"
                f"A classificação e os resultados da {previous} continuam os mesmos. Quando o novo sorteio for "
                "feito, os classificados recebem por e-mail os jogos do mata-mata.")
        notify.entry_notices(db, tournament, [(player_id, f"🔄 {tournament['name']}: o mata-mata será sorteado de novo",
                                               text) for player_id in players])
    return redirect(url_for("tournaments.manage", slug=tournament["slug"]))


@bp.post("/<slug>/chaveamento")
@manager_required
def arrange_bracket(tournament):
    """Ordem dinâmica do mata-mata (store.arrange_bracket): as posições das chaves
    iniciais (um campo posicao_<n> por posição, com a inscrição ou vazio) salvas
    ou confirmadas (acao=confirmar). Na confirmação os jogos saem e os jogadores
    recebem os e-mails, como no sorteio/geração da fase."""
    db = get_db()
    stage = store.arranging_stage(db, tournament)
    slots = None
    if stage is not None:
        slots = [int(value) if value.isdigit() else None for value in (
            request.form.get(f"posicao_{index}", "").strip()
            for index in range(len(store.bracket_pairs(db, stage["id"])) * 2))]
    confirm = request.form.get("acao") == "confirmar"
    ok = _run(store.arrange_bracket, tournament, "Chaveamento confirmado: os jogos do mata-mata foram liberados e "
              "os jogadores avisados por e-mail." if confirm else "Chaveamento salvo.", slots, confirm)
    if ok and confirm:
        updated = store.get_tournament(db, tournament["id"])
        if stage["seq"] == 1:
            notify.tournament_started(db, updated)  # Eliminatórias: o campeonato começa de verdade agora
        else:
            notify.stage_started(db, updated)
        return redirect(url_for("tournaments.show", slug=tournament["slug"], aba="chaves"))
    return redirect(url_for("tournaments.manage", slug=tournament["slug"], _anchor="chaveamento"))


@bp.post("/<slug>/grupos")
@manager_required
def arrange_groups(tournament):
    """Grupos dinâmicos: o organizador põe os inscritos nos grupos antes do início
    (um campo grupo_<inscrição> por inscrito); quem mudou de grupo é avisado por e-mail."""
    slots = {}
    for key, value in request.form.items():
        if key.startswith("grupo_") and key[6:].isdigit() and value.lstrip("-").isdigit():
            slots[int(key[6:])] = int(value)
    db = get_db()
    notices = []

    def arrange(db, t):
        notices.extend(store.arrange_groups(db, t, slots, session.get("player_id")))
    if _run(arrange, tournament, None):
        notify.entry_notices(db, store.get_tournament(db, tournament["id"]), notices)
        moved = len(notices)
        flash("Grupos salvos." + (f" {moved} jogador(es) avisado(s) por e-mail." if moved else ""), "success")
    return redirect(url_for("tournaments.manage", slug=tournament["slug"], _anchor="grupos"))


@bp.post("/<slug>/times")
@manager_required
def assign_teams(tournament):
    """O organizador põe os times nos inscritos antes do início (um campo
    time_<inscrição> por inscrito - store.assign_teams); quem teve o time
    mudado é avisado por e-mail."""
    tokens = {int(key[5:]): value for key, value in request.form.items()
              if key.startswith("time_") and key[5:].isdigit()}
    db = get_db()
    notices = []

    def assign(db, t):
        notices.extend(store.assign_teams(db, t, tokens, session.get("player_id")))
    if _run(assign, tournament, None):
        notify.entry_notices(db, store.get_tournament(db, tournament["id"]), notices)
        warned = len({player for player, _, _ in notices})
        flash("Times salvos." + (f" {warned} jogador(es) avisado(s) por e-mail." if warned else ""), "success")
    return redirect(url_for("tournaments.manage", slug=tournament["slug"], _anchor="inscritos"))


@bp.post("/<slug>/inscritos/<int:entry_id>/remover")
@manager_required
def remove_entry(tournament, entry_id):
    entry = get_db().execute("SELECT * FROM tournament_entries WHERE id = ? AND tournament_id = ?",
                             (entry_id, tournament["id"])).fetchone()
    if entry:
        # Campeonato de duplas: jogador=<id> tira só esse jogador da equipe (o outro continua,
        # esperando outro parceiro); sem ele, sai a equipe toda (os dois recebem a inscrição de volta).
        player_id = request.form.get("jogador", type=int)
        player_id = player_id if entry["partner_id"] and player_id in store.entry_players(entry) else None
        gone = [player_id] if player_id else store.entry_players(entry)

        # O convite sai junto: o jogador volta a aparecer sem marcação em "Convidar jogadores"
        # e o organizador pode convidá-lo de novo se quiser.
        def remove(db, t):
            store.withdraw(db, t, entry, player_id)
            for gone_id in gone:
                friends.remove_invite(db, t["id"], gone_id)
        _run(remove, tournament, "Jogador tirado da equipe; a inscrição dele foi devolvida." if player_id else
             "Inscrição removida e devolvida ao jogador." if len(gone) == 1 else
             "Equipe removida; a inscrição foi devolvida aos dois jogadores.")
    return redirect(url_for("tournaments.manage", slug=tournament["slug"]))


@bp.post("/<slug>/inscritos/<int:entry_id>/voltar")
@manager_required
def return_entry(tournament, entry_id):
    """Quem desistiu volta ao campeonato, na mesma fase da desistência
    (store.return_to_running); todos os inscritos são avisados por e-mail."""
    db = get_db()
    entry = db.execute("SELECT * FROM tournament_entries WHERE id = ? AND tournament_id = ?",
                       (entry_id, tournament["id"])).fetchone()
    if entry is None:
        abort(404)
    result = {}
    if _run(lambda db, t: result.update(store.return_to_running(db, t, entry)), tournament,
            "O jogador voltou ao campeonato. Os participantes foram avisados por e-mail."):
        current = store.get_tournament(db, tournament["id"])
        notify.returned(db, current, result)
        notify.check_completion(db, current)
    return redirect(url_for("tournaments.manage", slug=tournament["slug"], _anchor="inscritos"))


def _score_form():
    return tuple(_int_or_none(request.form.get(key)) for key in ("home_goals", "away_goals", "home_pens", "away_pens"))


def _save_match_teams(db, tournament, match_id):
    """Os times do jogo informados no formulário (campeonato com um time
    diferente a cada rodada - match.html): campo ausente mantém o que está."""
    store.set_match_teams(db, tournament, match_id, *(
        store.match_team(db, request.form[key]) if key in request.form else None
        for key in ("home_team", "away_team")))


def _result_target(tournament, match_id):
    """Para onde voltar depois de lançar o resultado: a página do jogo (voltar=jogo) ou o jogo no Gerenciar."""
    if request.form.get("voltar") == "jogo":
        return url_for("tournaments.match", slug=tournament["slug"], match_id=match_id)
    return url_for("tournaments.manage", slug=tournament["slug"]) + f"#jogo-{match_id}"


def _result_actor(db, tournament):
    """Quem lança o resultado: a conta da administração ou a inscrição do
    organizador, inclusive quando ele joga a partida."""
    user_id = session.get("user_id") if is_admin() else None
    organizer = None if user_id else store.entry_of(db, tournament["id"], session.get("player_id"))
    if organizer is not None and organizer["partner_id"]:
        organizer = dict(organizer, player_id=session.get("player_id"))  # (na dupla: quem lançou, para o histórico)
    return user_id, organizer


@bp.post("/<slug>/partidas/<int:match_id>")
@manager_required
def result(tournament, match_id):
    """Organizador/admin define, corrige ou apaga o resultado."""
    db = get_db()
    target = _result_target(tournament, match_id)
    match = db.execute("SELECT * FROM tournament_matches WHERE id = ?", (match_id,)).fetchone()
    actor = _result_actor(db, tournament)
    if actor is None:
        return redirect(target)
    user_id, organizer = actor
    comment = request.form.get("comment", "")
    if request.form.get("acao") == "apagar":
        _run(lambda db, t: reports.clear(db, t, match_id, user_id=user_id, entry=organizer), tournament,
             "Resultado apagado." if match and match["status"] == "confirmed"
             else "Reporte descartado: os jogadores podem enviar um novo placar.")
    else:
        try:
            score = _score_form()
        except TournamentError as error:
            flash(str(error), "error")
        else:
            def save(db, t):
                reports.resolve(db, t, match_id, score, user_id=user_id, entry=organizer, comment=comment)
                _save_match_teams(db, t, match_id)
            _run(save, tournament, "Resultado salvo.")
    notify.check_completion(db, tournament)
    return redirect(target)


# --- Gerenciar > Resultados: os placares de todos os jogos da fase de uma vez ---

_SCORE_KEYS = ("home_goals", "away_goals", "home_pens", "away_pens")


def _batch_label(db, match):
    return " x ".join(_match_nicks(db, match))


@bp.post("/<slug>/resultados")
@manager_required
def results_batch(tournament):
    """Salvar placares (manage.html): o formulário com todos os jogos da fase
    (home_goals_<jogo>...). Grava só os jogos preenchidos e diferentes do que já
    vale; em branco, o jogo fica como está (apagar é o Apagar de cada jogo). Na
    ordem da fase (a ida antes da volta, o confronto antes do desempate) e cada
    jogo à parte (SAVEPOINT): um placar recusado não impede os outros."""
    db = get_db()
    target = url_for("tournaments.manage", slug=tournament["slug"], _anchor="resultados")
    user_id, organizer = _result_actor(db, tournament)
    ids = {int(value) for value in request.form.getlist("jogo") if value.isdigit()}
    rows = db.execute(
        f"SELECT m.id FROM tournament_matches m JOIN tournament_stages s ON s.id = m.stage_id "
        f"WHERE s.tournament_id = ? AND m.id IN ({','.join('?' * len(ids))}) ORDER BY s.seq, m.round, m.leg, m.id",
        (tournament["id"], *ids)).fetchall() if ids else []
    current = store.get_tournament(db, tournament["id"])
    saved, errors = 0, []
    for (match_id,) in rows:
        # Lido de novo a cada jogo: o placar de um jogo pode criar ou apagar o desempate do confronto.
        match = db.execute("SELECT * FROM tournament_matches WHERE id = ?", (match_id,)).fetchone()
        if match is None:
            continue
        try:
            score = tuple(_int_or_none(request.form.get(f"{key}_{match_id}")) for key in _SCORE_KEYS)
        except TournamentError as error:
            errors.append(f"{_batch_label(db, match)}: {error}")
            continue
        # Desempate no modo Pênaltis: o placar fica 0 x 0 (campos escondidos), só os pênaltis são digitados.
        typed = score[2:] if match["decider"] == "pk" else score[:2]
        if all(value is None for value in typed):
            continue
        if any(value is None for value in typed):
            errors.append(f"{_batch_label(db, match)}: informe os dois lados do placar.")
            continue
        if match["status"] == "confirmed" and score[:2] == (match["home_goals"], match["away_goals"]) and (
                f"home_pens_{match_id}" not in request.form
                or score[2:] == (match["home_pens"], match["away_pens"])):
            continue  # igual ao que já vale
        db.execute("SAVEPOINT batch_result")
        try:
            reports.resolve(db, current, match_id, score, user_id=user_id, entry=organizer)
        except (TournamentError, InsufficientFunds, ValueError) as error:
            db.execute("ROLLBACK TO batch_result")
            errors.append(f"{_batch_label(db, match)}: {error}")
        else:
            saved += 1
        db.execute("RELEASE batch_result")
    db.commit()
    if saved:
        flash(f"{saved} placar{'es' if saved != 1 else ''} salvo{'s' if saved != 1 else ''}.", "success")
    if errors:
        flash("Não foram salvos: " + " · ".join(errors), "error")
    if not saved and not errors:
        flash("Nenhum placar foi alterado.", "info")
    notify.check_completion(db, tournament)
    return redirect(target)


def _remaining_matches(db, tournament, view):
    """"Empate em jogos restantes": os jogos sem resultado confirmado da fase de
    tabela atual (view: a última de _stage_views), por card de rodada - [{"label":
    "Rodada 3 · Volta", "matches": [...]}] -, ou None fora dela (mata-mata, fase
    encerrada, campeonato parado)."""
    if (tournament["status"] != "running" or view is None or view["stage"]["kind"] == "knockout"
            or view["stage"]["status"] != "running" or not view["round_cards"]):
        return None
    blocks = []
    for rnd in view["round_cards"]:
        parts = [(" · Ida", rnd["legs"][0]), (" · Volta", rnd["legs"][1])] if rnd["legs"] else [("", rnd["matches"])]
        for suffix, matches in parts:
            open_ = [m for m in matches if m["status"] != "confirmed"]
            if open_:
                blocks.append({"label": rnd["name"] + suffix, "matches": open_})
    return blocks


def _after_advance(db, tournament, done=""):
    """Depois de gerar a próxima fase (store.advance): na Ordem dinâmica do
    mata-mata, a chave em rascunho para conferir (os e-mails saem ao confirmar);
    senão, os e-mails da fase nova. done: o que veio antes, no começo do aviso."""
    updated = store.get_tournament(db, tournament["id"])
    if store.arranging_stage(db, updated):
        flash(done + "Mata-mata montado: confira as chaves, arraste os jogadores se quiser e confirme o chaveamento "
              "para liberar os jogos.", "success")
        return redirect(url_for("tournaments.manage", slug=tournament["slug"], _anchor="chaveamento"))
    flash(done + "Próxima fase gerada.", "success")
    notify.stage_started(db, updated)
    return redirect(url_for("tournaments.manage", slug=tournament["slug"]))


@bp.post("/<slug>/empate-restantes")
@manager_required
def draw_remaining(tournament):
    """Empate em jogos restantes: 0 x 0 em todos os jogos sem resultado confirmado
    da fase de tabela atual (os que a janela de confirmação mostrou, em "jogo") e o
    fluxo segue - gera a próxima fase (store.advance) ou, na última, encerra o
    campeonato e paga o prêmio (store.finish). Tudo numa transação: se a fase
    seguinte ou o encerramento falhar, nenhum placar fica gravado."""
    db = get_db()
    back = url_for("tournaments.manage", slug=tournament["slug"])
    stages = _stage_views(db, tournament)
    blocks = _remaining_matches(db, tournament, stages[-1] if stages else None)
    if not blocks:
        flash("Não há jogos restantes para empatar nesta fase.", "error")
        return redirect(back)
    remaining = [m["id"] for block in blocks for m in block["matches"]]
    asked = sorted(int(value) for value in request.form.getlist("jogo") if value.isdigit())
    if asked != sorted(remaining):
        flash("Os jogos restantes mudaram desde que a página foi aberta (alguém lançou um placar): "
              "confira a lista de novo.", "error")
        return redirect(back)
    user_id, organizer = _result_actor(db, tournament)
    next_stage = store.has_next_stage(tournament, stages[-1]["stage"])

    def run(db, t):
        for match_id in remaining:
            reports.resolve(db, t, match_id, (0, 0, None, None), user_id=user_id, entry=organizer,
                            comment="Empate em jogos restantes, definido no Gerenciar.")
        (store.advance if next_stage else store.finish)(db, store.get_tournament(db, t["id"]))
    if not _run(run, tournament, None):
        return redirect(back)
    done = f"{len(remaining)} jogo{'s' if len(remaining) != 1 else ''} empatado{'s' if len(remaining) != 1 else ''} em 0 x 0. "
    if next_stage:
        return _after_advance(db, tournament, done)
    flash(done + "Campeonato encerrado e prêmio distribuído!", "success")
    return redirect(url_for("tournaments.show", slug=tournament["slug"], aba="geral"))


# --- "Selecionar placar": o card do Ao vivo de um jogo jogado sem a ligação automática ---

def _match_nicks(db, match):
    """(nick do mandante, do visitante) do jogo."""
    rows = {row["id"]: row["username"] for row in db.execute(
        "SELECT e.id, p.username FROM tournament_entries e JOIN players p ON p.id = e.player_id WHERE e.id IN (?, ?)",
        (match["home_entry_id"], match["away_entry_id"]))}
    return rows.get(match["home_entry_id"], ""), rows.get(match["away_entry_id"], "")


@bp.get("/<slug>/partidas/<int:match_id>/placares")
@manager_required
def pick_scores(tournament, match_id):
    """Os cards da janela "Selecionar placar" (static/js/pick-score.js), já
    filtrados: as partidas livres entre os dois jogadores do jogo, com a ISO do
    campeonato (live.pick_cards)."""
    db = get_db()
    m = _match_or_404(db, tournament, match_id)
    home, away = _match_nicks(db, m)
    from . import live
    cards, scores = live.pick_cards(db, tournament["id"], home, away, limit=20, ninety=not m["decider"])
    return render_template("tournaments/_pick_cards.html", t=tournament, m=m, cards=cards, scores=scores,
                           home=home, away=away, back=request.args.get("voltar") == "jogo")


@bp.post("/<slug>/partidas/<int:match_id>/placar-ao-vivo")
@manager_required
def pick_score(tournament, match_id):
    """O card escolhido na janela "Selecionar placar" passa a ser do jogo, e o
    placar dele vira o resultado (live.pick_card)."""
    db = get_db()
    target = _result_target(tournament, match_id)
    actor = _result_actor(db, tournament)
    live_id = request.form.get("partida", "")
    if actor is None:
        return redirect(target)
    if not live_id.isdigit():
        flash("Escolha um card do Ao vivo.", "error")
        return redirect(target)
    from . import live
    user_id, organizer = actor
    picked = []
    _run(lambda db, t: picked.append(live.pick_card(db, t, match_id, int(live_id), user_id=user_id, entry=organizer)),
         tournament, None)
    if picked:
        home, away = _match_nicks(db, db.execute("SELECT * FROM tournament_matches WHERE id = ?", (match_id,)).fetchone())
        score = picked[0]
        pens = f" ({score[2]} x {score[3]} nos pênaltis)" if score[2] is not None else ""
        flash(f"Placar do card nº {live_id} salvo: {home} {score[0]} x {score[1]} {away}{pens}.", "success")
    notify.check_completion(db, tournament)
    return redirect(target)


# --- Jogador: reportar, confirmar, contestar ----------------------------------

def _match_or_404(db, tournament, match_id):
    match = db.execute(
        "SELECT m.*, s.name AS stage_name, s.status AS stage_status, s.kind AS stage_kind, s.tournament_id "
        "FROM tournament_matches m JOIN tournament_stages s ON s.id = m.stage_id WHERE m.id = ?",
        (match_id,)).fetchone()
    if match is None or match["tournament_id"] != tournament["id"]:
        abort(404)
    return match


@bp.get("/<slug>/jogos/<int:match_id>")
def match(slug, match_id):
    db = get_db()
    tournament = _load(slug)
    m = _match_or_404(db, tournament, match_id)
    names = _names(db, tournament)
    me = reports.player_entry(db, tournament, m, session.get("player_id")) if session.get("player_id") else None
    manager = can_manage(tournament) and (is_admin() or me is None)
    sides = {row["id"]: row for row in db.execute(
        "SELECT e.id, p.id AS player_id, p.username FROM tournament_entries e JOIN players p ON p.id = e.player_id "
        "WHERE e.id IN (?, ?)", (m["home_entry_id"], m["away_entry_id"]))}
    home, away = sides.get(m["home_entry_id"]), sides.get(m["away_entry_id"])
    quitter = next((s["username"] for s in sides.values() if m["quitter_id"] and s["player_id"] == m["quitter_id"]), None)
    # WO (store.withdraw_running): quem desistiu do campeonato.
    walkover = sides[m["walkover_entry_id"]]["username"] if m["walkover_entry_id"] in sides else None
    h2h = {"home": home["username"], "away": away["username"],
           "record": stats.player_record(db, home["player_id"], opponent_id=away["player_id"])} if home and away else None
    if h2h:  # "Comparar os dois": só para quem está logado e pode comparar os dois (ele mesmo ou amigos)
        allowed = {row["id"] for row in comparable(db, session.get("player_id"))}
        h2h["can_compare"] = home["player_id"] in allowed and away["player_id"] in allowed
    live_now = None
    if tournament["status"] == "running" and m["status"] != "confirmed":
        from . import live
        rolling = live.tournament_live(db, tournament["id"])
        if match_id in rolling["matches"]:
            live_now = {"score": rolling["matches"][match_id], "url": rolling["match_urls"][match_id],
                        "id": rolling["live_ids"][match_id]}
    # Quem fez os gols e deu as assistências e o card no Ao vivo: da partida
    # rolando agora ou da lida do jogo com o placar confirmado (ou o reportado,
    # ainda esperando a confirmação).
    reported = reports.last_report(db, match_id) if m["status"] in ("reported", "disputed") else None
    from . import live
    goals = live.match_goals(db, m, (m["home_goals"], m["away_goals"]) if m["status"] == "confirmed"
                             else (reported["home_goals"], reported["away_goals"]) if reported else None,
                             live_now["id"] if live_now else None)
    open_ = tournament["status"] == "running" and m["stage_status"] == "running"
    # "Ver placar" (o card do jogo no Ao vivo) ou, para o organizador, "Selecionar placar".
    card_url = live.linked_cards(db, [match_id]).get(match_id)
    # Combinar a partida: o convite do confronto (a ida e a volta juntas - tournament/messages.py).
    talk = messages.thread_for_match(db, tournament, m, me["id"]) if me and home and away else None
    return render_template(
        "tournaments/match.html", t=tournament, m=m, names=names, me=me, manager=manager, h2h=h2h, live_now=live_now,
        quitter=quitter, goals=goals, walkover=walkover, card_url=card_url,
        talk=talk if talk and talk["active"] else None, invite_dates=messages.date_bounds(tournament),
        can_pick=manager and open_ and not card_url and bool(home and away),
        confirm_hours=setting(db, "torneios_confirmacao_horas"),
        history=reports.history(db, match_id), labels=reports.ACTION_LABELS,
        disputer=reports.disputer(db, match_id) if m["status"] == "disputed" else None,
        reported=reported,
        confirmed_by=reports.confirmed_by(db, match_id) if m["status"] == "reported" else [],
        dispute=reports.last_dispute(db, match_id) if m["status"] == "disputed" else None,
        deadline=reports.deadline(db, m) if m["status"] == "reported" else None,
        decisive=store.needs_pens(db, m), pens_agg=store.other_legs_goals(db, m), open=open_,
        # Confronto do mata-mata empatado: o aviso do desempate (store.tie_notice).
        tie_notice=store.tie_notice(db, m),
        # Um time diferente a cada rodada (e o jogo da dupla do grupo): os campos "Time de ..." no reporte e
        # no resultado do organizador.
        round_teams=[row["name"] for row in db.execute(
            "SELECT name FROM teams WHERE is_active = 1 ORDER BY name COLLATE NOCASE")]
        if store.picks_team(tournament, m) else None,
        players=(home["username"] if home else "", away["username"] if away else ""))


def _player_action(slug, match_id, action, success, after=None):
    """Ação do jogador num jogo; depois do commit, os e-mails (`after`) e o aviso de fim do torneio."""
    tournament = _load(slug)
    validate_csrf()
    if _run(lambda db, t: action(db, t), tournament, success):
        if after:
            after(get_db(), tournament)
        notify.check_completion(get_db(), tournament)
    if request.form.get("voltar") == "meus-jogos":
        return redirect(url_for("tournaments.my_matches"))  # o "Esperando você" sem o jogo resolvido
    return redirect(url_for("tournaments.match", slug=slug, match_id=match_id))


@bp.post("/<slug>/jogos/<int:match_id>/reportar")
@player_required
def match_report(slug, match_id):
    try:
        score = _score_form()
    except TournamentError as error:
        flash(str(error), "error")
        return redirect(url_for("tournaments.match", slug=slug, match_id=match_id))
    def action(db, t):
        reports.report(db, t, match_id, session["player_id"], score, request.form.get("comment", ""))
        _save_match_teams(db, t, match_id)
    return _player_action(slug, match_id, action, "Placar enviado. Agora o adversário confirma ou contesta.",
        after=lambda db, t: notify.score_reported(db, t, match_id))


@bp.post("/<slug>/jogos/<int:match_id>/confirmar")
@player_required
def match_confirm(slug, match_id):
    def action(db, t):
        # Placar lido do jogo: a 1ª confirmação só marca a do jogador (falta o adversário).
        if not reports.confirm(db, t, match_id, session["player_id"]):
            flash("Confirmação registrada: falta o adversário confirmar (ou o prazo acabar).", "success")
        else:
            flash("Resultado confirmado!", "success")
    return _player_action(slug, match_id, action, None)


@bp.post("/<slug>/jogos/<int:match_id>/aceitar")
@player_required
def match_accept(slug, match_id):
    return _player_action(slug, match_id, lambda db, t: reports.accept_dispute(db, t, match_id, session["player_id"]),
                          "Placar da contestação aceito: resultado confirmado!")


@bp.post("/<slug>/jogos/<int:match_id>/contestar")
@player_required
def match_dispute(slug, match_id):
    try:
        score = _score_form()
    except TournamentError as error:
        flash(str(error), "error")
        return redirect(url_for("tournaments.match", slug=slug, match_id=match_id))
    if score[0] is None or score[1] is None:
        score = None
    return _player_action(slug, match_id, lambda db, t: reports.dispute(
        db, t, match_id, session["player_id"], request.form.get("comment", ""), score),
        "Contestação enviada ao organizador.",
        after=lambda db, t: notify.score_disputed(db, t, match_id))


# --- Convite para a partida (Central de mensagens - tournament/messages.py) --------

def _talk_back(slug, match_id, key):
    """Para onde volta depois do convite: a página do campeonato (Seus jogos
    pendentes), a do jogo ou a conversa na Central de mensagens."""
    back = request.form.get("voltar")
    if back == "pendentes":
        return url_for("tournaments.show", slug=slug)
    if back == "mensagens":
        return url_for("tournaments.show", slug=slug, aba="mensagens", _anchor=f"conversa-{key}")
    return url_for("tournaments.match", slug=slug, match_id=match_id)


def _talk_action(slug, match_id, action, success):
    tournament = _load(slug)
    validate_csrf()
    db = get_db()
    match = db.execute("SELECT * FROM tournament_matches WHERE id = ?", (match_id,)).fetchone()
    # A inscrição com que ele joga este jogo (no mata-mata da dupla do grupo, o 2º fala pela dupla).
    entry = (reports.player_entry(db, tournament, match, session["player_id"]) if match else None) \
        or store.entry_of(db, tournament["id"], session["player_id"])
    key = messages.thread_key(match["stage_id"], match["home_entry_id"], match["away_entry_id"]) if match else ""
    try:
        message_id = action(db, tournament, entry)
        db.commit()
    except TournamentError as error:
        db.rollback()
        flash(str(error), "error")
    else:
        notify.match_message(db, tournament, message_id)
        flash(success, "success")
    return redirect(_talk_back(slug, match_id, key))


@bp.post("/<slug>/jogos/<int:match_id>/convidar")
@player_required
def match_invite(slug, match_id):
    return _talk_action(slug, match_id, lambda db, t, entry: messages.invite(
        db, t, match_id, entry, request.form.get("data_inicio"), request.form.get("data_fim"),
        request.form.get("mensagem", "")), "Convite enviado: o adversário recebeu um e-mail para responder.")


@bp.post("/<slug>/jogos/<int:match_id>/confirmar-convite")
@player_required
def match_invite_accept(slug, match_id):
    return _talk_action(slug, match_id, lambda db, t, entry: messages.accept(
        db, t, match_id, entry, request.form.get("mensagem", "")),
        "Partida confirmada: o adversário recebeu um e-mail avisando.")


@bp.get("/meus-jogos")
@player_required
def my_matches():
    """Meus jogos: "Esperando você" - os jogos de campeonato (em andamento, na
    fase em andamento) com uma ação minha: informar o placar ("report"),
    confirmar o do adversário ("confirm") ou aceitar o placar de uma
    contestação ("accept"), as mesmas regras do número do menu (inject_wallet);
    os amistosos com placar para eu confirmar, as partidas livres
    interrompidas com o placar final do adversário (free.py) e os cards de
    partidas interrompidas que eu posso excluir (live.deletable_cards) - e,
    embaixo, o Histórico de partidas (filtros + gráfico, _history.html)."""
    db = get_db()
    me = session["player_id"]
    pending = []
    for row in reports.matches_for_player(db, session["player_id"]):
        if row["tournament_status"] != "running" or row["stage_status"] != "running":
            continue
        if row["status"] == "scheduled":
            pending.append((row, "report"))
        elif row["status"] == "reported" and not row["waiting_other"]:
            pending.append((row, "confirm"))
        elif row["status"] == "disputed":
            dispute = reports.last_dispute(db, row["id"])
            if dispute and (row["reported_by_entry_id"] == row["my_entry_id"] or (
                    row["reported_by_entry_id"] is None and dispute["entry_id"] != row["my_entry_id"])):
                pending.append((row, "accept"))
    names = {}
    for tournament_id in {row["tournament_id"] for row, _ in pending}:
        names.update(_names(db, store.get_tournament(db, tournament_id)))
    # Jogo a informar: o convite para a partida do confronto (tournament/messages.py).
    talks, by_key = {}, {}
    for row, action in pending:
        if action == "report":
            key = messages.thread_key(row["stage_id"], row["home_entry_id"], row["away_entry_id"])
            if key not in by_key:
                by_key[key] = messages.thread_for_match(db, store.get_tournament(db, row["tournament_id"]), row,
                                                        row["my_entry_id"])
            if by_key[key]["active"]:
                talks[row["id"]] = by_key[key]
    # Amistosos com o placar esperando a minha confirmação (os outros pendentes -
    # convite, placar a informar - ficam na página de Amistosos).
    friendlies_pending = [{"row": row, "total": friendly.shows_total(row), "deadline": friendly.deadline(db, row)}
                          for row in friendly.for_player(db, me)
                          if row["status"] == "reported" and friendly.needs_me(row, me)]
    history = _history_context(db, me)
    history.pop("everything")
    # Partidas interrompidas cujo card eu ainda posso excluir (live.deletable_cards).
    from . import live
    deletable = [live.card(db, match) for match in live.deletable_cards(db, me)]
    free_pending = free.waiting_for(db, me)
    people, rivals = _waiting_people(db, me, pending, friendlies_pending, free_pending, deletable)
    return render_template("tournaments/my_matches.html", pending=pending, names=names, game=None, **history,
                           deletable=deletable, talks=talks, people=people, rivals=rivals,
                           rival_names={r["id"]: _rival_html(r) for r in rivals},
                           friendlies_pending=friendlies_pending, free_pending=free_pending,
                           deadlines={row["id"]: reports.deadline(db, row) for row, action in pending
                                      if action == "confirm"})


def _waiting_people(db, me, pending, friendlies_pending, free_pending, deletable):
    """O filtro "Jogador ou time" do Esperando você (Meus jogos): os adversários de cada
    card ({id do card: [nick em minúsculas]}) e a lista deles para o entry_picker (id =
    nick em minúsculas, com os times dos jogos de campeonato para a busca)."""
    row = db.execute("SELECT username FROM players WHERE id = ?", (me,)).fetchone()
    mine = row["username"].casefold() if row else ""
    people, rivals = {}, {}

    def add(card, nick, team="", player_id=None):
        if not nick or nick.casefold() == mine:
            return
        key = nick.casefold()
        if key not in people.setdefault(card, []):
            people[card].append(key)
        rival = rivals.setdefault(key, {"id": key, "username": nick, "player_id": None, "teams": set()})
        rival["player_id"] = rival["player_id"] or player_id
        if team:
            rival["teams"].add(team)

    entry_ids = sorted({e for row, _ in pending for e in (row["home_entry_id"], row["away_entry_id"])})
    sides = {r["id"]: r for r in db.execute(
        "SELECT e.id, e.team_name, p.id AS player_id, p.username FROM tournament_entries e "
        f"JOIN players p ON p.id = e.player_id WHERE e.id IN ({','.join('?' * len(entry_ids))})",
        entry_ids)} if entry_ids else {}
    for row, _ in pending:
        side = "away" if row["home_entry_id"] == row["my_entry_id"] else "home"
        other = sides.get(row[side + "_entry_id"])
        if other:  # (no "time diferente a cada rodada", o time do jogo)
            add(f"jogo-{row['id']}", other["username"], row[side + "_team_name"] or other["team_name"],
                other["player_id"])
    for item in friendlies_pending:
        f = item["row"]
        add(f"amistoso-{f['id']}", f["home_name"], "", f["home_id"])
        add(f"amistoso-{f['id']}", f["away_name"], "", f["away_id"])
    for m in free_pending:
        add(f"partida-livre-{m['id']}", m["local_name"], "", m["local_id"])
        add(f"partida-livre-{m['id']}", m["visita_name"], "", m["visita_id"])
    for card in deletable:
        for team in card["teams"]:
            for person in team["people"]:
                if person["id"] or person["name"] != "CPU" and not person["name"].startswith("Player "):
                    add(f"card-{card['id']}", person["name"], team["name"] if team.get("known") else "",
                        person["id"])
    found = [dict(r, team_name=", ".join(sorted(r.pop("teams"), key=str.casefold))) for r in rivals.values()]
    return people, sorted(found, key=lambda r: r["username"].casefold())


def _rival_html(rival):
    """A opção do filtro de adversário: o nick e, embaixo, os times dele nos jogos."""
    if not rival["team_name"]:
        return Markup('<span class="entry"><span class="entry-name"><span>{}</span></span></span>').format(
            rival["username"])
    return Markup('<span class="entry"><span class="entry-name"><span>{}</span><small>{}</small></span></span>').format(
        rival["username"], rival["team_name"])



@bp.get("/status")
@player_required
def my_status():
    """O antigo "Status": hoje tudo está na página do jogador (cards, troféus,
    últimos jogos e o gráfico de evolução no Histórico) - links antigos vão para ela."""
    row = get_db().execute("SELECT username FROM players WHERE id = ?", (session["player_id"],)).fetchone()
    if row is None:
        abort(404)
    return redirect(url_for("tournaments.player", nome=row["username"]))

# --- Ranking, histórico e comparação (app/tournament/stats.py) ----------------

def _game_filter(db):
    """Jogo escolhido no filtro (?jogo=) e os jogos do filtro: só os liberados
    para campeonato (games.GAMES), na ordem de lançamento, com o código da capa
    (os cards do filtro - _stats_macros.html: game_filter)."""
    games = db.execute("SELECT id, name, code FROM game_titles WHERE is_active = 1 ORDER BY year, name").fetchall()
    game = request.args.get("jogo", type=int)
    return (game if any(g["id"] == game for g in games) else None), games


def _trophies(db, player_id, game=None):
    """Galeria de troféus do jogador (stats.trophies) com o escudo do time de
    cada campeonato e a contagem de 1º, 2º e 3º lugares."""
    items = []
    for row in stats.trophies(db, player_id, game):
        item = dict(row)
        if row["team_db_name"]:
            item["crest"] = team_image({"name": row["team_db_name"], "logo": row["logo"], "flag": row["flag"]})
        elif row["team_name"]:
            item["crest"] = generated_badge(row["team_name"])
        items.append(item)
    return {"items": items, "counts": {place: sum(1 for i in items if i["final_position"] == place)
                                       for place in (1, 2, 3)}}


def _player_by_name(db, username):
    return db.execute("SELECT id, username, created_at FROM players WHERE username = ?",
                      ((username or "").strip(),)).fetchone()


@bp.get("/ranking")
def ranking():
    db = get_db()
    game, games = _game_filter(db)
    me = session.get("player_id")
    my_name = db.execute("SELECT username FROM players WHERE id = ?", (me,)).fetchone() if me else None
    return render_template("tournaments/ranking.html", rows=stats.ranking(db, game), games=games, game=game,
                           xp_table=xp.table(), xp_rules={"base": xp.BASE, "step": xp.STEP, "min": xp.MIN_POINTS},
                           my_position=stats.position(db, me, game) if my_name else None,
                           my_name=my_name[0] if my_name else None,
                           my_record=stats.player_record(db, me, game) if me else None)


# Histórico de partidas (o gráfico) da página do jogador para quem não está logado: só as últimas.
HISTORY_PUBLIC_LIMIT = 10
# Filtros do Histórico de partidas da página do jogador: parâmetro -> chave.
HISTORY_FILTERS = {"adversario": "opponent", "de": "date_from", "ate": "date_to", "campeonato": "tournament"}


def _history_filters():
    """Filtros do Histórico (?adversario=&de=&ate=&campeonato=), já limpos."""
    sizes = {"adversario": 32, "de": 10, "ate": 10, "campeonato": 120}
    return {key: request.args.get(arg, "").strip()[:sizes[arg]] for arg, key in HISTORY_FILTERS.items()}


def _history_matches(row, filters, exact_opponent):
    """A partida passa nos filtros do Histórico? Adversário: o nick escolhido na
    lista (exato) ou um trecho dele; data do jogo (horário local) entre "de" e
    "até"; campeonato: uma das opções fixas - Rankeado, Amistoso ou Partida
    livre, os três cards (stats.kind_filter) - ou um trecho do nome do
    campeonato - sem diferenciar acentos e maiúsculas."""
    from .timeutil import to_local
    if filters["opponent"]:
        typed, name = _plain(filters["opponent"]), _plain(row["opponent_name"])
        if (typed != name) if exact_opponent else (typed not in name):
            return False
    kind = stats.kind_filter(filters["tournament"])
    if kind and row["scope"] != kind:
        return False
    if filters["tournament"] and not kind and (row["kind"] != "t" or
                                               _plain(filters["tournament"]) not in _plain(row["tournament_name"])):
        return False
    played = to_local(row["played_at"])
    for key, after in (("date_from", True), ("date_to", False)):
        try:
            limit = date.fromisoformat(filters[key]) if filters[key] else None
        except ValueError:
            limit = None
        if limit and (played is None or (played.date() < limit if after else played.date() > limit)):
            return False
    return True


@bp.get("/jogadores/<nome>")
def player(nome):
    db = get_db()
    target = _player_by_name(db, nome)
    if target is None:
        abort(404)
    game, games = _game_filter(db)
    history = _history_context(db, target["id"], game)
    return render_template("tournaments/player.html", p=target, games=games, game=game,
                           summary=stats.summary(db, target["id"], game),
                           recent=history.pop("everything")[:PLAYER_CARD_RESULTS], **history,
                           opponents=stats.opponents(db, target["id"], game), outcome=stats.outcome,
                           relation=friends.relation(db, session.get("player_id"), target["id"]),
                           trophies=_trophies(db, target["id"], game))


def _history_context(db, player_id, game=None):
    """O Histórico de partidas (tournaments/_history.html - a página do jogador
    e Meus jogos): os jogos dos três cards juntos (stats.all_history), os
    filtros da URL (adversário, datas, campeonato) e o gráfico da evolução com
    os jogos filtrados, em páginas de 50, 30 ou 20 conforme a tela (EVOLUTION_PAGE_SIZES). Sem login:
    só as últimas HISTORY_PUBLIC_LIMIT partidas, sem filtros. "everything" = todos
    os jogos, do mais recente."""
    everything = stats.all_history(db, player_id, game)
    logged = bool(session.get("player_id")) or is_admin()
    filters = _history_filters() if logged else dict.fromkeys(HISTORY_FILTERS.values(), "")
    faced = sorted({row["opponent_id"]: {"player_id": row["opponent_id"], "username": row["opponent_name"]}
                    for row in everything}.values(), key=lambda o: _plain(o["username"]))
    exact = any(_plain(o["username"]) == _plain(filters["opponent"]) for o in faced)
    filtered = [row for row in everything if _history_matches(row, filters, exact)]
    evolution, evolution_total = _evolution(filtered, player_id, None if logged else HISTORY_PUBLIC_LIMIT)
    return {"everything": everything, "has_history": bool(everything), "logged": logged,
            "evolution": evolution, "evolution_total": evolution_total,
            "evolution_pages": [(screen, size, _evolution_pages(len(evolution), size))
                                for screen, size in EVOLUTION_PAGE_SIZES],
            "history_filters": filters, "history_filtered": any(filters.values()),
            "history_args": {arg: filters[key] for arg, key in HISTORY_FILTERS.items() if filters[key]},
            "opponent_options": [{"id": o["player_id"], "username": o["username"]} for o in faced],
            "tournament_options": sorted({row["tournament_name"] for row in everything if row["kind"] == "t"},
                                         key=_plain),
            "kind_options": [label for label, _ in stats.KIND_FILTERS]}


# Últimos resultados (V/E/D clicáveis) do popup do jogador e da página dele.
PLAYER_CARD_RESULTS = 10
# Partidas por página no gráfico de evolução do Histórico, conforme a largura da
# tela (as classes evo-size-<tela> do site.css: wide a partir de 860 px, mid de 600
# a 859 px, narrow abaixo de 600 - os mesmos cortes dos cards). Abre nas últimas e
# as setas (carrossel) vão para as anteriores, até a primeira (o aproveitamento é
# sempre o acumulado desde a primeira partida).
EVOLUTION_PAGE_SIZES = (("wide", 50), ("mid", 30), ("narrow", 20))


def _evolution_pages(count, size):
    """As páginas do gráfico de evolução: [início, fim) nos `count` pontos, da mais
    antiga à mais recente. A última tem as `size` partidas mais recentes e cada
    uma antes dela, as `size` anteriores; a mais antiga começa na 1ª partida e,
    quando sobram menos de `size`, completa com as seguintes (como a última tela
    do carrossel) - toda página tem `size` partidas (ou todas, se forem menos)."""
    pages, end = [], count
    while end > 0:
        start = max(0, end - size)
        pages.append((start, min(count, size) if start == 0 else end))
        end = start
    return pages[::-1]


def _evolution(rows, player_id, limit=None):
    """O gráfico de evolução do aproveitamento do Histórico de partidas, com os
    filtros da página: os jogos filtrados que contam (sem as partidas livres
    interrompidas ainda sem placar final), do mais antigo ao mais recente (os
    últimos `limit`, ou todos) - cada ponto com a data, de onde é o jogo, o XP que
    ele deu (rankeados) e o link da partida. Devolve (pontos, quantos jogos no total)."""
    points = stats.evolution([row for row in rows if not row["pending"]])
    origin = {stats.row_key(row): row for row in rows}
    for point in points:
        row = origin[point["key"]]
        point["when"] = format_local(row["played_at"], "%d/%m/%Y %H:%M")
        point["origin"] = (("Amistoso rankeado" if row["scope"] == "ranked" else "Amistoso")
                           + (f" · jogo {row['game_number']}" if row["game_number"] else "")
                           if row["kind"] == "a" else row["tournament_name"])
        delta = xp.match_deltas(row["match_key"]).get(player_id) if row["scope"] == "ranked" else None
        point["xp"] = "%+d XP" % delta if delta is not None else ""
        point["url"] = history_url(row)
    return (points[-limit:] if limit else points), len(points)


@bp.get("/jogadores/<nome>/resumo")
def player_card(nome):
    """Resumo do jogador para o popup das listas (miniatura da foto - _avatar.html)."""
    db = get_db()
    target = _player_by_name(db, nome)
    if target is None:
        abort(404)
    # Depois de "Adicionar amigo" no popup, volta para a página onde ele foi aberto.
    referrer = urlsplit(request.referrer or "")
    back = referrer.path + (f"?{referrer.query}" if referrer.query else "")
    if not back.startswith("/torneios"):
        back = url_for("tournaments.player", nome=target["username"])
    return render_template("tournaments/_player_card.html", p=target, summary=stats.summary(db, target["id"]),
                           rows=stats.all_history(db, target["id"], limit=PLAYER_CARD_RESULTS),
                           outcome=stats.outcome, relation=friends.relation(db, session.get("player_id"), target["id"]),
                           back=back)


@bp.post("/jogadores/<int:player_id>/foto/remover")
def player_avatar_remove(player_id):
    """Moderação: o admin tira a foto de um jogador."""
    if not is_admin():
        abort(403)
    validate_csrf()
    db = get_db()
    row = db.execute("SELECT username, avatar FROM players WHERE id = ?", (player_id,)).fetchone()
    if row is None:
        abort(404)
    db.execute("UPDATE players SET avatar = NULL, updated_at = ? WHERE id = ?", (now(), player_id))
    db.commit()
    images.delete("avatar", row["avatar"])
    flash("Foto removida.", "success")
    return redirect(url_for("tournaments.player", nome=row["username"]))


def comparable(db, me):
    """Quem o jogador logado pode comparar: ele mesmo (primeiro) e os amigos."""
    if not me:
        return []
    own = db.execute("SELECT id, username FROM players WHERE id = ?", (me,)).fetchone()
    return ([own] if own else []) + list(friends.friends(db, me))


# A modalidade do Comparar (?modalidade=): os três cards do perfil (stats.SCOPES).
COMPARE_SCOPES = {"ranked": "Campeonato/Amistoso Rankeado", "friendly": "Amistosos", "free": "Partidas livres"}


@bp.get("/comparar")
def compare():
    """Só para quem está logado, entre ele mesmo e os amigos (a escolha de
    usuário padrão só com eles); nunca o mesmo jogador dos dois lados. Os
    números são de uma modalidade por vez (COMPARE_SCOPES, padrão a rankeada)."""
    if "player_id" not in session:
        return redirect(url_for("players.login", next=request.full_path.rstrip("?")))
    db = get_db()
    me_id = session["player_id"]
    game, games = _game_filter(db)
    scope = request.args.get("modalidade")
    if scope not in COMPARE_SCOPES:
        scope = "ranked"
    players = comparable(db, me_id)
    allowed = {row["username"].casefold(): row for row in players}
    names = (request.args.get("a", "").strip(), request.args.get("b", "").strip())
    a, b = (allowed.get(name.casefold()) if name else None for name in names)
    if not names[0]:  # sem escolha: começa por quem está logado
        a = players[0]
    result = None
    refused = [name for name, row in zip(names, (a, b)) if name and row is None]
    if refused:
        flash("Jogador não encontrado." if any(_player_by_name(db, name) is None for name in refused)
              else "Só dá para comparar você e os seus amigos.", "error")
    elif a and b and a["id"] == b["id"]:
        flash("Escolha dois jogadores diferentes.", "error")
    elif a and b:
        result = stats.compare(db, a["id"], b["id"], game, scope)
    # Os últimos jogos de quem está logado contra cada jogador escolhido (menos
    # ele mesmo), das três modalidades juntas - sem as partidas livres
    # interrompidas ainda sem placar final -, com o popup de cada um
    # (result_card: jogo base, campeonato/ISO, times, fotos e o XP).
    mine = []
    if result:
        everything = [row for row in stats.all_history(db, me_id, game) if not row["pending"]]
        mine = [{"opponent": other, "matches": [row for row in everything if row["opponent_id"] == other["id"]][:5]}
                for other in (a, b) if other["id"] != me_id]
    popups = {row["match_key"]: result_card.build(db, row) for card in mine for row in card["matches"]}
    return render_template("tournaments/compare.html", a=a, b=b, result=result, games=games, game=game,
                           players=players, outcome=stats.outcome, mine=mine, popups=popups,
                           scope=scope, scopes=COMPARE_SCOPES)


_last_auto_confirm = [0.0]


@bp.before_app_request
def _auto_confirm_reports():
    """Confirma placares sem resposta no prazo - no máximo uma vez por minuto,
    a partir das páginas de torneio (não há cron no servidor)."""
    if not (request.path.startswith("/torneios") or request.path.startswith("/admin/torneios")):
        return
    try:
        notify.empty_wallets(get_db())  # saldo zerado por débito: avisa logo (barato: só lê uma flag)
    except sqlite3.OperationalError:
        return  # banco sem as colunas/tabelas ainda
    if time.monotonic() - _last_auto_confirm[0] < 60:
        return
    _last_auto_confirm[0] = time.monotonic()
    try:
        db = get_db()
        disputed = []
        from . import live
        live.reap(db)  # jogos do Ao vivo encerrados viram reporte (live.report_finished)
        reports.auto_confirm(db, disputed=disputed)
        friendly.auto_confirm(db)  # placares de amistoso lidos do jogo, sem resposta no prazo
        for tournament_id, match_id in disputed:
            notify.score_disputed(db, store.get_tournament(db, tournament_id), match_id)
        notify.sweep(db)  # avisa o fim dos jogos e encerra quem passou do prazo
        # Alterações de ISO confirmadas ou aprovadas (esperando o arquivo novo) ou sem resposta em 24 h.
        for row, auto, rev in iso_catalog.apply_due(db, current_app._get_current_object()):
            notify.iso_edit_approved(db, row, auto=auto, rev=rev)
    except sqlite3.OperationalError:
        pass  # banco sem as tabelas ainda


@bp.post("/<slug>/proxima-fase")
@manager_required
def advance(tournament):
    if _run(store.advance, tournament, None):
        return _after_advance(get_db(), tournament)
    return redirect(url_for("tournaments.manage", slug=tournament["slug"]))


@bp.post("/<slug>/encerrar")
@manager_required
def finish(tournament):
    ok = _run(store.finish, tournament, "Campeonato encerrado e prêmio distribuído!")
    return redirect(url_for("tournaments.show", slug=tournament["slug"], aba="geral") if ok
                    else url_for("tournaments.manage", slug=tournament["slug"]))


@bp.post("/<slug>/cancelar")
@manager_required
def cancel(tournament):
    if tournament["status"] == "running" and not is_admin():
        flash("Campeonato em andamento só pode ser cancelado pela administração do WE Camp.", "error")
    elif request.form.get("confirmar") != "CANCELAR":
        flash('Para cancelar, digite CANCELAR no campo de confirmação.', "error")
    elif _run(store.cancel, tournament, "Campeonato cancelado; as inscrições foram devolvidas."):
        db = get_db()
        changes.discard(db, changes.get(db, tournament["id"]))  # a alteração que esperava confirmação
        db.commit()
    return redirect(url_for("tournaments.manage", slug=tournament["slug"]))


# --- Administração WE Camp ----------------------------------------------------

@admin_bp.get("/")
@login_required
def admin_home():
    db = get_db()
    values = {key: setting(db, key) for key in SETTING_LABELS}
    from .listing import cap, like
    recent_player = request.args.get("ajuste_jogador", "").strip()
    recent, recent_total = cap(db.execute(
        "SELECT w.*, p.username FROM wallet_entries w JOIN players p ON p.id = w.player_id "
        "WHERE w.kind = 'ajuste_admin' AND p.username LIKE ? ESCAPE '\\' ORDER BY w.id DESC",
        (like(recent_player),)).fetchall())
    players = db.execute("SELECT id, username FROM players ORDER BY username COLLATE NOCASE").fetchall()
    return render_template("tournaments/admin.html", values=values, labels=SETTING_LABELS, money=MONEY_SETTINGS,
                           players=players, recent_player=recent_player, recent_total=recent_total,
                           recent=recent, admin_emails=", ".join(notify.admin_emails(db)))


@admin_bp.post("/ajustes")
@login_required
def admin_settings():
    validate_csrf()
    db = get_db()
    try:
        updates = {}
        for key in SETTING_LABELS:
            raw = request.form.get(key, "")
            if key in MONEY_SETTINGS:
                try:
                    updates[key] = parse_cents(raw, allow_negative=key in SIGNED_SETTINGS)
                except ValueError as error:
                    raise ValueError(f"{SETTING_LABELS[key]}: {error}")
            else:
                try:
                    updates[key] = int(raw)
                except ValueError:
                    raise ValueError(f"{SETTING_LABELS[key]}: use um número inteiro.")
                if updates[key] < 1:
                    raise ValueError(f"{SETTING_LABELS[key]}: precisa ser pelo menos 1.")
    except ValueError as error:
        flash(f"{error}", "error")
    else:
        for key, value in updates.items():
            db.execute("INSERT OR REPLACE INTO site_settings (key, value, updated_at) VALUES (?, ?, ?)",
                       (key, str(value), now()))
        db.commit()
        flash("Valores do W$ salvos.", "success")
    return redirect(url_for("tournaments_admin.admin_home"))


@admin_bp.post("/email")
@login_required
def admin_email():
    """E-mail(s) da administração do WE Camp: recebem as contestações que ela decide."""
    validate_csrf()
    emails = notify.parse_emails(request.form.get("emails", ""))
    if emails is None:
        flash("E-mail inválido. Separe vários endereços por vírgula.", "error")
    else:
        db = get_db()
        db.execute("INSERT OR REPLACE INTO site_settings (key, value, updated_at) VALUES (?, ?, ?)",
                   (notify.ADMIN_EMAIL_SETTING, ", ".join(emails), now()))
        db.commit()
        flash("E-mail da administração salvo." if emails else "E-mail da administração removido.", "success")
    return redirect(url_for("tournaments_admin.admin_home"))


@admin_bp.post("/carteira")
@login_required
def admin_wallet_adjust():
    validate_csrf()
    db = get_db()
    player = db.execute("SELECT id, username FROM players WHERE username = ? COLLATE NOCASE",
                        (request.form.get("username", "").strip(),)).fetchone()
    note = request.form.get("note", "").strip()[:200]
    try:
        if player is None:
            raise ValueError("Jogador não encontrado.")
        if not note:
            raise ValueError("Informe o motivo do ajuste.")
        amount = parse_cents(request.form.get("amount", ""))
        if request.form.get("direction") == "debito":
            amount = -amount
        if amount == 0:
            raise ValueError("Informe um valor maior que zero.")
        ensure_wallet(db, player["id"])
        post(db, player["id"], amount, "ajuste_admin", f"ajuste:{player['id']}:{secrets.token_hex(8)}",
             note=note, user_id=session["user_id"], allow_negative=True)
        db.commit()
        flash(f"{format_cents(amount)} lançado na carteira de {player['username']}.", "success")
    except ValueError as error:
        db.rollback()
        flash(str(error), "error")
    return redirect(url_for("tournaments_admin.admin_home"))


# --- Times: escudos enviados e administração ---------------------------------

LOGO_TYPES = {b"\x89PNG": ".png", b"\xff\xd8\xff": ".jpg", b"RIFF": ".webp"}
MAX_LOGO_BYTES = 512 * 1024


@bp.get("/escudos/<path:filename>")
def team_logo(filename):
    response = send_from_directory(current_app.config["TEAM_LOGOS_DIR"], filename, max_age=86400)
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def _logo_extension(data):
    """Só PNG, JPEG e WebP (SVG enviado poderia levar script)."""
    for magic, ext in LOGO_TYPES.items():
        if data.startswith(magic) and (ext != ".webp" or data[8:12] == b"WEBP"):
            return ext
    return None


@admin_bp.get("/times")
@login_required
def admin_teams():
    db = get_db()
    query = request.args.get("q", "").strip()
    group_id = request.args.get("grupo", type=int)
    sql = ("SELECT t.*, (SELECT GROUP_CONCAT(g.name, ', ') FROM team_group_members m JOIN team_groups g "
           "ON g.id = m.group_id WHERE m.team_id = t.id) AS groups FROM teams t WHERE 1 = 1")
    params = []
    from .listing import cap, like
    if query:
        sql += " AND t.name LIKE ? ESCAPE '\\'"
        params.append(like(query))
    if group_id:
        sql += " AND t.id IN (SELECT team_id FROM team_group_members WHERE group_id = ?)"
        params.append(group_id)
    teams, total = cap(db.execute(sql + " ORDER BY t.name COLLATE NOCASE", params).fetchall())
    teams = [dict(row, image=team_image(row)) for row in teams]
    groups = db.execute("SELECT g.*, (SELECT COUNT(*) FROM team_group_members m WHERE m.group_id = g.id) AS size "
                        "FROM team_groups g ORDER BY g.seq, g.name").fetchall()
    return render_template("tournaments/admin_teams.html", teams=teams, total=total, groups=groups, query=query,
                           group_id=group_id, kinds=TEAM_KINDS)


@admin_bp.route("/times/novo", methods=("GET", "POST"))
@admin_bp.route("/times/<int:team_id>", methods=("GET", "POST"))
@login_required
def admin_team_edit(team_id=None):
    db = get_db()
    team = db.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone() if team_id else None
    if team_id and team is None:
        abort(404)
    if request.method == "POST":
        validate_csrf()
        name = " ".join(request.form.get("name", "").split())[:60]
        kind = request.form.get("kind", "custom")
        if len(name) < 2 or kind not in TEAM_KINDS:
            flash("Informe o nome (pelo menos 2 letras) e o tipo do time.", "error")
            return redirect(request.url)
        logo = team["logo"] if team else None
        upload = request.files.get("logo")
        if upload and upload.filename:
            data = upload.read(MAX_LOGO_BYTES + 1)
            ext = _logo_extension(data)
            if len(data) > MAX_LOGO_BYTES or not ext:
                flash("Escudo inválido: envie PNG, JPG ou WebP de até 512 KB.", "error")
                return redirect(request.url)
            filename = hashlib.sha256(data).hexdigest()[:24] + ext
            Path(current_app.config["TEAM_LOGOS_DIR"], filename).write_bytes(data)
            logo = "upload:" + filename
        elif request.form.get("remove_logo") == "on":
            logo = None
        country = request.form.get("country", "").strip().lower()[:10]
        active = 1 if request.form.get("is_active") == "on" else 0
        if team:
            db.execute("UPDATE teams SET name = ?, kind = ?, country = ?, logo = ?, is_active = ?, updated_at = ? "
                       "WHERE id = ?", (name, kind, country, logo, active, now(), team_id))
        else:
            team_id = db.execute("INSERT INTO teams (name, kind, country, logo, is_active, created_at, updated_at) "
                                 "VALUES (?, ?, ?, ?, ?, ?, ?)", (name, kind, country, logo, active, now(),
                                                                  now())).lastrowid
        db.execute("DELETE FROM team_group_members WHERE team_id = ?", (team_id,))
        db.executemany("INSERT OR IGNORE INTO team_group_members (group_id, team_id) VALUES (?, ?)",
                       [(int(g), team_id) for g in request.form.getlist("groups") if g.isdigit()])
        db.commit()
        flash("Time salvo.", "success")
        return redirect(url_for("tournaments_admin.admin_team_edit", team_id=team_id))
    groups = db.execute("SELECT * FROM team_groups ORDER BY seq, name").fetchall()
    member_of = {row[0] for row in db.execute("SELECT group_id FROM team_group_members WHERE team_id = ?",
                                              (team_id,))} if team else set()
    creator = db.execute("SELECT username FROM players WHERE id = ?", (team["created_by"],)).fetchone() \
        if team and team["created_by"] else None
    return render_template("tournaments/admin_team_edit.html", team=team, groups=groups, member_of=member_of,
                           kinds=TEAM_KINDS, image=team_image(team) if team else None,
                           creator=creator["username"] if creator else None,
                           usage=_team_usage(db, team_id) if team else None)


def _team_usage(db, team_id):
    """Onde o time aparece (o que muda ao excluí-lo): campeonatos com ele na lista,
    inscrições com ele e amistosos com ele vinculado."""
    one = lambda sql: db.execute(sql, (team_id,) * sql.count("?")).fetchone()[0]  # noqa: E731
    return {"tournaments": one("SELECT COUNT(*) FROM tournament_teams WHERE team_id = ?"),
            "entries": one("SELECT COUNT(*) FROM tournament_entries WHERE team_id = ?"),
            "friendlies": one("SELECT COUNT(*) FROM friendly_matches WHERE home_team_id = ? OR away_team_id = ?")}


@admin_bp.post("/times/<int:team_id>/excluir")
@login_required
def admin_team_delete(team_id):
    """Exclui o time (ex.: um time de jogador com nome ou escudo impróprio). Sai das listas
    dos campeonatos; as inscrições ficam com o nome digitado e os amistosos sem o time."""
    validate_csrf()
    db = get_db()
    team = db.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    if team is None:
        abort(404)
    db.execute("DELETE FROM teams WHERE id = ?", (team_id,))
    db.commit()
    logo = team["logo"] or ""
    if logo.startswith("upload:") and not db.execute("SELECT 1 FROM teams WHERE logo = ?", (logo,)).fetchone():
        Path(current_app.config["TEAM_LOGOS_DIR"], logo[7:]).unlink(missing_ok=True)
    flash(f"Time {team['name']} excluído.", "success")
    return redirect(url_for("tournaments_admin.admin_teams"))


@admin_bp.post("/times/grupos")
@login_required
def admin_team_group_new():
    validate_csrf()
    db = get_db()
    name = " ".join(request.form.get("name", "").split())[:60]
    if len(name) < 2:
        flash("Informe o nome do grupo.", "error")
    else:
        try:
            db.execute("INSERT INTO team_groups (slug, name, seq, created_at) VALUES (?, ?, 1000, ?)",
                       (slugify(name), name, now()))
            db.commit()
            flash("Grupo criado. Adicione times a ele na página de cada time.", "success")
        except sqlite3.IntegrityError:
            db.rollback()
            flash("Já existe um grupo com esse nome.", "error")
    return redirect(url_for("tournaments_admin.admin_teams"))


# --- Cadastro de ISOs para os amistosos (app/tournament/iso_catalog.py) --------

@admin_bp.get("/isos")
@login_required
def admin_isos():
    from .listing import cap
    db = get_db()
    rows = iso_catalog.all_rows(db)
    filters = {"name": request.args.get("nome", "").strip(), "status": request.args.get("ativa", "")}
    pending = [row for row in rows if not row["approved_at"]]
    approved = [row for row in rows if row["approved_at"]]
    # Alterações pedidas por quem enviou a ISO: as esperando aprovação primeiro.
    revisions = sorted((row for row in approved if row["rev_id"]),
                       key=lambda row: (row["rev_approved_at"] is not None, row["rev_submitted_at"]))
    if filters["name"]:
        text = filters["name"].lower()
        approved = [row for row in approved if text in " ".join(
            str(row[key] or "") for key in ("name", "game_name", "requester_name")).lower()
            or text in (iso_catalog.filename(row) or "").lower()]
    if filters["status"] in ("sim", "nao"):
        approved = [row for row in approved if bool(row["is_active"]) == (filters["status"] == "sim")]
    approved, approved_total = cap(approved)
    return render_template("tournaments/admin_isos.html", pending=pending, approved=approved, revisions=revisions,
                           revisions_waiting=sum(1 for row in revisions if not row["rev_approved_at"]),
                           approved_total=approved_total, filters=filters, filtered=any(filters.values()),
                           uploading=iso.uploading, filename=iso_catalog.filename,
                           auto_approve_at=iso_catalog.auto_approve_at,
                           auto_approve_hours=iso_catalog.AUTO_APPROVE_HOURS)


def _iso_form_context(db, row=None):
    revision = iso_catalog.revision(db, row["id"]) if row else None
    return {"games": game_catalog.iso_games(db),
            "files": iso_catalog.championship_files(db), "revision": revision,
            "helpers": editors.helpers(db, "iso", row["id"]) if row else [],
            "changes": iso_catalog.pending_changes(row) if row else [],
            "revision_busy": iso_catalog.busy(revision), "revision_uploading": iso.uploading(revision),
            "auto_approve_at": iso_catalog.auto_approve_at(revision["submitted_at"]) if revision else None,
            **_iso_limits()}


@admin_bp.route("/isos/nova", methods=("GET", "POST"))
@admin_bp.route("/isos/<int:catalog_id>", methods=("GET", "POST"))
def admin_iso_edit(catalog_id=None):
    # Sem @login_required: o tamanho é conferido antes de ler o formulário
    # (o CSRF lê o corpo inteiro, que pode ter centenas de MB), como no envio
    # da ISO do torneio.
    if not is_admin():
        return redirect(url_for("admin.login", next=request.path))
    db = get_db()
    row = iso_catalog.get(db, catalog_id) if catalog_id else None
    if catalog_id and row is None:
        abort(404)
    if request.method == "POST":
        try:
            iso.check_size(request, current_app.config["TOURNAMENT_ISO_MAX_BYTES"])
        except TournamentError as error:
            flash(str(error), "error")
            return redirect(request.path)
        validate_csrf()
        form = request.form
        upload = request.files.get("iso")
        upload = upload if upload and upload.filename else None
        image = request.files.get("image")
        new_image = None
        try:
            if image and image.filename:
                new_image = images.save("torneio", image)
            pending = bool(row and not row["approved_at"])
            releasing = pending and "liberar" in form
            saved_id = iso_catalog.save(db, catalog_id, form.get("name"), form.get("game_title_id", type=int),
                                        form.get("file_id", type=int), upload,
                                        ("is_active" in form) and (not pending or releasing))
            if releasing:
                iso_catalog.approve(db, saved_id)
            if new_image or "remove_image" in form:
                db.execute("UPDATE catalog_isos SET image = ?, share_image = NULL WHERE id = ?", (new_image, saved_id))
            db.commit()
        except (TournamentError, images.ImageError) as error:
            db.rollback()
            images.delete("torneio", new_image)
            flash(str(error), "error")
            return render_template("tournaments/admin_iso_edit.html", row=row, form=form, **_iso_form_context(db, row))
        if row and (new_image or "remove_image" in form):
            images.delete("torneio", row["image"])
            images.delete("torneio", row["share_image"])
        if releasing:
            notify.iso_approved(db, iso_catalog.get(db, saved_id))
            flash("ISO liberada: ela já aparece para os jogadores escolherem no amistoso.", "success")
        app = current_app._get_current_object()
        if upload is not None:
            iso.start_archive(app, saved_id, "catalog_isos")
            flash("ISO salva. " + ("Ela está sendo enviada para o archive.org; o download fica disponível quando o "
                                   "envio terminar." if iso.archive_configured(app)
                                   else "O archive.org não está configurado neste servidor: a ISO fica só aqui."),
                  "success")
        elif not releasing:
            flash("ISO salva.", "success")
        return redirect(url_for("tournaments_admin.admin_isos"))
    return render_template("tournaments/admin_iso_edit.html", row=row, form={}, **_iso_form_context(db, row))


@admin_bp.post("/isos/<int:catalog_id>/recusar")
@login_required
def admin_iso_reject(catalog_id):
    validate_csrf()
    db = get_db()
    try:
        row = iso_catalog.reject(db, catalog_id)
        db.commit()
    except TournamentError as error:
        db.rollback()
        flash(str(error), "error")
        return redirect(url_for("tournaments_admin.admin_iso_edit", catalog_id=catalog_id))
    images.delete("torneio", row["image"])
    images.delete("torneio", row["share_image"])
    notify.iso_rejected(db, row, request.form.get("motivo"))
    flash("ISO recusada e removida.", "success")
    return redirect(url_for("tournaments_admin.admin_isos"))


@admin_bp.post("/isos/<int:catalog_id>/archive-org")
@login_required
def admin_iso_retry(catalog_id):
    validate_csrf()
    db = get_db()
    row = iso_catalog.get(db, catalog_id)
    if row is None or not row["stored_name"] or row["local_removed_at"]:
        flash("Esta ISO não tem cópia neste servidor para enviar.", "error")
    elif iso.uploading(row):
        flash("O envio para o archive.org já está em andamento.", "error")
    elif not iso.archive_configured(current_app):
        flash("O archive.org não está configurado neste servidor.", "error")
    else:
        iso.start_archive(current_app._get_current_object(), catalog_id, "catalog_isos")
        flash("Enviando a ISO para o archive.org de novo.", "success")
    return redirect(url_for("tournaments_admin.admin_isos"))


@admin_bp.post("/isos/<int:catalog_id>/alteracao/aprovar")
@login_required
def admin_iso_edit_approve(catalog_id):
    """Aprova a alteração pedida por quem enviou a ISO (iso_catalog.approve_edit)."""
    validate_csrf()
    db = get_db()
    try:
        applied, rev = iso_catalog.approve_edit(db, catalog_id)
        db.commit()
    except TournamentError as error:
        db.rollback()
        flash(str(error), "error")
        return redirect(url_for("tournaments_admin.admin_iso_edit", catalog_id=catalog_id))
    if applied:
        notify.iso_edit_approved(db, iso_catalog.get(db, catalog_id), auto=False, rev=rev)
        flash("Alteração aprovada: a ISO já está atualizada para os jogadores.", "success")
    else:
        flash("Alteração aprovada. O arquivo novo ainda está indo para o archive.org: a ISO é atualizada assim que o "
              "envio terminar (quem enviou recebe o e-mail nessa hora).", "success")
    return redirect(url_for("tournaments_admin.admin_isos"))


@admin_bp.get("/isos/<int:catalog_id>/alteracao/arquivo")
@login_required
def admin_iso_revision_file(catalog_id):
    """O arquivo novo da alteração, para a administração conferir antes de aprovar."""
    rev = iso_catalog.revision(get_db(), catalog_id)
    if rev is None or not rev["stored_name"]:
        abort(404)
    response = _send_iso_file(rev["stored_name"], rev["original_filename"], rev["archive_url"],
                              rev["local_removed_at"], protected=True)
    if response is None:
        abort(404)
    return response


@admin_bp.post("/isos/<int:catalog_id>/alteracao/recusar")
@login_required
def admin_iso_edit_reject(catalog_id):
    """Recusa a alteração: a ISO continua como está, quem enviou recebe o motivo."""
    validate_csrf()
    db = get_db()
    try:
        rev = iso_catalog.reject_edit(db, catalog_id)
        db.commit()
    except TournamentError as error:
        db.rollback()
        flash(str(error), "error")
        return redirect(url_for("tournaments_admin.admin_iso_edit", catalog_id=catalog_id))
    notify.iso_edit_rejected(db, iso_catalog.get(db, catalog_id), rev, request.form.get("motivo"))
    flash("Alteração recusada: a ISO continua como estava.", "success")
    return redirect(url_for("tournaments_admin.admin_isos"))


# --- Template helpers ---------------------------------------------------------

@admin_bp.app_context_processor
def inject_admin_todo():
    """Selo no menu da administração: ISOs enviadas por jogadores esperando a
    liberação + alterações de ISO esperando aprovação."""
    if "user_id" not in session:
        return {}
    try:
        return {"isos_todo": iso_catalog.pending_count(get_db())}
    except sqlite3.OperationalError:
        return {}  # banco sem as tabelas ainda

@bp.app_context_processor
def inject_wallet():
    """Saldo W$ no menu (e abre a carteira na primeira página vista depois do login)."""
    player_id = session.get("player_id")
    if not player_id:
        return {}
    db = get_db()
    try:
        if ensure_wallet(db, player_id):
            db.commit()
        row = db.execute("SELECT wallet_cents FROM players WHERE id = ?", (player_id,)).fetchone()
        # Jogos esperando uma ação do jogador: sem placar, com placar do adversário
        # para confirmar, ou com o próprio placar contestado com outro placar para aceitar.
        todo = db.execute(
            "SELECT COUNT(*) FROM tournament_entries e JOIN tournaments t ON t.id = e.tournament_id "
            "JOIN tournament_stages s ON s.tournament_id = t.id AND s.status = 'running' "
            "JOIN tournament_matches m ON m.stage_id = s.id AND (m.home_entry_id = e.id OR m.away_entry_id = e.id) "
            "WHERE e.player_id = ? AND t.status = 'running' AND (m.status = 'scheduled' OR "
            "(m.status = 'reported' AND (m.reported_by_entry_id != e.id OR (m.reported_by_entry_id IS NULL "
            "AND (m.interrupted = 1 OR NOT EXISTS (SELECT 1 FROM match_reports c WHERE c.match_id = m.id AND c.action = 'confirm' AND c.entry_id = e.id AND c.id > (SELECT MAX(r2.id) FROM match_reports r2 WHERE r2.match_id = m.id AND r2.action = 'report')))))) OR "
            "(m.status = 'disputed' AND EXISTS (SELECT 1 FROM match_reports r WHERE r.match_id = m.id "
            "AND r.action = 'dispute' AND r.home_goals IS NOT NULL AND (m.reported_by_entry_id = e.id OR "
            "(m.reported_by_entry_id IS NULL AND r.entry_id != e.id)))))",
            (player_id,)).fetchone()[0]
        # E os cards de partidas interrompidas que ele pode excluir (Meus jogos).
        from . import live
        todo += len(live.deletable_cards(db, player_id))
        friends_todo = friends.pending_count(db, player_id)
        invites_todo = len(friends.my_invites(db, player_id))
        # Amistosos e, junto, as partidas livres interrompidas com o placar final do adversário para confirmar.
        friendlies_todo = friendly.todo_count(db, player_id) + free.todo_count(db, player_id)
    except sqlite3.OperationalError:
        return {}  # banco ainda sem as colunas da carteira
    return {"wallet_balance": row["wallet_cents"] if row else None, "matches_todo": todo,
            "friends_todo": friends_todo, "invites_todo": invites_todo, "friendlies_todo": friendlies_todo}
