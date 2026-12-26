"""Partidas ao vivo (/ao-vivo): o placar que o RetroArch TIERES lê da RAM do
Winning Eleven e o kailleraclient.dll manda para cá durante a partida.

O fork (retroarch-k3, kaillera/kaillera_sync.c) acompanha a partida - times,
quem controla cada lado, placar, tempo e autores dos gols - e o DLL de cada PC
envia o estado (POST /api/live/match) a cada gol, troca de tempo, fim de jogo
e a cada ~15 s. Os PCs da mesma partida veem a mesma RAM (o jogo roda em
sincronia), então a partida é uma só: a chave junta a ISO, os jogadores e o
frame do pontapé inicial, que é igual em todos eles.

Cada PC tem o seu informe (live_match_reports); a partida mostra o mais
adiantado e, no fim, diz se os PCs concordaram no placar.

Contexto: com cada lado controlado por uma conta do site, a partida vai para o
próximo jogo ainda sem placar entre os dois num campeonato em andamento (ida,
depois volta); sem jogo de campeonato, para um amistoso aceito entre eles; sem
nenhum dos dois, é uma partida livre.

Nomes dos times: o jogo só tem o número do time (slot) na tabela da ISO, e os
patches nem sempre renomeiam a tabela (no CAN 2025 o slot 16 ainda se chama
FINLAND e é Camarões). Ordem: o time da inscrição de quem controla o lado
(jogo de campeonato - e a ISO aprende o slot), o cadastro por ISO
(iso_team_slots: aprendido ou do admin), o nome da RAM e, por fim, "Time N".

Reconectar (o botão do Kaillera que retoma uma partida que caiu a partir do
replay do Stream ao vivo): quando o host escolhe o replay, o DLL de cada PC
avisa (POST /api/live/reconnect) e a partida interrompida daquele replay
volta, em primeiro na lista, como "Reconectando"; quando o host libera os
controles, o fork volta a mandar o placar (com resume = a sessão do replay) e
ela segue "Ao vivo" no mesmo card, valendo para o mesmo jogo.
"""
import hashlib
from pathlib import Path
import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone

from flask import Blueprint, abort, flash, get_flashed_messages, jsonify, redirect, render_template, request, session, url_for
from markupsafe import Markup

from .db import get_db, now
from .memcards import _api_key_ok, _api_player, _error, _reply
from .security import login_redirect, login_required, validate_csrf
from .tournament.teams import generated_badge

api_bp = Blueprint("live_api", __name__, url_prefix="/api/live")
bp = Blueprint("live", __name__)

# Sem informe há mais que isso: o card diz "sem sinal"; bem mais: a partida fecha.
STALE = timedelta(minutes=2)
GONE = timedelta(minutes=20)
# Partidas encerradas que ainda aparecem nos cards.
RECENT = timedelta(hours=6)
# Um PC que entrou no meio da partida (sem o pontapé inicial) junta-se à
# partida ao vivo dos mesmos jogadores/ISO atualizada há menos que isso.
JOIN_WINDOW = timedelta(minutes=10)
MAX_PLAYERS = 8
# Disputa de pênaltis no card: as cobranças de cada lado antes das alternadas
# (as bolas brancas que esperam a vez) e o máximo guardado de um lado.
PK_ROUND = 5
PK_MAX = 30
# Motor do jogo (executável que o fork lê na RAM) -> jogo base (game_titles.code):
# o logo do jogo base mesmo com uma ISO que o site não conhece.
ENGINE_GAMES = {"SLPM_870.56": "we2002", "SLPM_862.91": "we4", "SLPM_861.62": "we3fv",
                "SLPM_868.35": "we2001", "SLPM_866.00": "we2000u23"}
NAME_RE = re.compile(r"^[A-Za-z0-9 .'&/-]{2,24}$")
# Jogos quase sem patch (WE3, WE4, WE2000, WE2001 - todos menos o WE2002): o nome do
# time que o jogo mostra é o da seleção, e vira a da base, com a bandeira (learn_base_teams).
BASE_NAME_ENGINES = frozenset(engine for engine, code in ENGINE_GAMES.items() if code != "we2002")


def _ago(delta):
    return (datetime.now(timezone.utc) - delta).isoformat(timespec="seconds")


def _is_admin():
    return "user_id" in session


# --- Estado que chega do DLL --------------------------------------------------

def _int(value, low, high):
    value = int(value)
    if not low <= value <= high:
        raise ValueError(value)
    return value


def _text(value, cap):
    return str(value or "").strip()[:cap]


# WE 2002 (fork): estatísticas da tela RESULT do fim da partida, na ordem do card,
# e se o maior número é o melhor (o card destaca o melhor de cada linha).
STATS = (("shots", "Chutes ao gol", True), ("fouls", "Faltas", False), ("yellow", "Cartões amarelos", False),
         ("red", "Cartões vermelhos", False), ("offsides", "Impedimentos", False), ("corners", "Escanteios", True))
# Cartão: amarelo, 2º amarelo (expulso) e vermelho direto. Contusão: cruz
# amarela (segue em campo) e vermelha (sai e não volta).
CARD_KINDS = {"y": "Cartão amarelo", "y2": "2º amarelo (expulso)", "r": "Cartão vermelho"}
INJURY_KINDS = {"y": "Contusão leve (cruz amarela): seguiu em campo", "r": "Contusão grave (cruz vermelha): saiu de campo"}


def _team_extras(team):
    """Estatísticas, cartões e contusões de um time (só o WE 2002 manda): só
    as chaves que vieram, para o estado dos outros motores ficar como era.
    Item de tipo desconhecido (fork mais novo) fica de fora."""
    extras = {}
    stats = team.get("stats")
    if isinstance(stats, dict):
        extras["stats"] = {key: _int(stats.get(key) or 0, 0, 255) for key, _, _ in STATS}
    for field, kinds in (("cards", CARD_KINDS), ("injuries", INJURY_KINDS)):
        items = team.get(field)
        if isinstance(items, list):
            extras[field] = [[_text(item[0], 24), _int(item[1], 0, 200), item[2]] for item in items[:32]
                             if isinstance(item, list) and len(item) >= 3 and item[2] in kinds]
    return extras


def parse_state(raw):
    """JSON do fork -> dict validado (ValueError se não serve). Do v2 em
    diante o nome de cada time vem da tela de seleção de times (o que os
    jogadores viram, ex. "PAL99"), com o código de 3 letras; no v1 vinha de
    uma tabela que muitos patches não renomeiam - não vale."""
    data = json.loads(raw)
    version = _int(data.get("v") or 1, 1, 99)
    teams = []
    for team in data["teams"][:2]:
        scorers = []
        for item in team.get("scorers", [])[:32]:
            scorer = [_text(item[0], 24), _int(item[1], 0, 200), _text(item[2] if len(item) > 2 else "", 24)]
            # 4º item (fork): "og" = gol contra, com o autor no lugar da assistência; "pen" = de pênalti.
            if len(item) > 3 and item[3] in ("og", "pen"):
                scorer.append(item[3])
            scorers.append(scorer)
        entry = {"id": _int(team["id"], 0, 255), "name": _text(team.get("name"), 24) if version >= 2 else "",
                 "code": _text(team.get("code"), 3), "goals": _int(team["goals"], 0, 99), "scorers": scorers}
        entry.update(_team_extras(team))
        teams.append(entry)
    if len(teams) != 2:
        raise ValueError("teams")
    pens = data.get("pens")
    pens = [_int(pens[0], 0, 99), _int(pens[1], 0, 99)] if isinstance(pens, list) and len(pens) == 2 else None
    # Cada cobrança da disputa, na ordem, por lado (fork novo): 1 convertida, 0 perdida.
    pk = data.get("pk")
    pk = ([[1 if kick else 0 for kick in side[:PK_MAX]] for side in pk]
          if pens and isinstance(pk, list) and len(pk) == 2 and all(isinstance(side, list) for side in pk) else None)
    return {
        "v": version,
        "engine": _text(data.get("engine"), 16),
        "content": _text(data["content"], 32),
        "kickoff": _int(data.get("kickoff") or 0, 0, 2 ** 31),
        "frame": _int(data.get("frame") or 0, 0, 2 ** 31),
        "period": _int(data.get("period") or 0, 0, 9),
        "clock": _int(data.get("clock") or 0, 0, 65535),
        "half": _int(data.get("half") or 18000, 1, 65535),
        "final": bool(data.get("final")),
        "teams": teams,
        "pads": [_int(p, 0, 255) for p in data.get("pads", [])[:MAX_PLAYERS]],
        # Disputa de pênaltis (LOCAL, VISITA): o período vem 4; prorrogação = 2 e 3.
        "pens": pens,
        "pk": pk,
        # O juiz encerrou o tempo (fim do 1º/2º tempo, da prorrogação...): None
        # para o fork que não manda - aí o "Intervalo" vem do relógio em 0.
        "over": bool(data["over"]) if "over" in data else None,
        # Saiu pelo menu de pausa do jogo (EXIT MATCH): o controle (1-4) de quem
        # abriu a pausa - o último estado da partida; 0 = não.
        "quit": _int(data.get("quit") or 0, 0, MAX_PLAYERS),
        # Fork novo: o começo do card (tela de configuração da partida, "Repeat"
        # ou pontapé - a chave dele), a espera pelo pontapé (1 início, 2 reinício),
        # o quadro do apito inicial e "cancel" (esperou demais: descartado).
        "setup": _int(data.get("setup") or 0, 0, 2 ** 31),
        "waiting": _int(data.get("waiting") or 0, 0, 2),
        "whistle": _int(data.get("whistle") or 0, 0, 2 ** 31),
        "cancel": bool(data.get("cancel")),
        # Fork novo: as opções da partida no jogo (Prorrogação 1, Gol de ouro 2, Pênaltis 4)
        # e o modo Pênaltis ("pk") - o desempate do mata-mata (_decider_mismatch).
        **({"settings": _int(data["settings"], 0, 255)} if "settings" in data else {}),
        **({"mode": "pk"} if data.get("mode") == "pk" else {}),
    }


def match_key(content, players, kickoff):
    """A chave do card: o jogo, os jogadores e o começo dele - o quadro do
    pontapé (fork antigo) ou o "setup" do fork novo (o mesmo do pontapé
    quando o card começou nele)."""
    raw = "%s|%s|%d" % (content, ",".join(p.lower() for p in players), kickoff)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


# Saíram da partida até 2 minutos (tempo real, 60 quadros/s) depois do apito
# inicial, com 0x0: não é partida interrompida (Walter, 2026-11-22) - o fork
# devolve o card ao "Aguardando o reinício da partida"; se saíram da sala (a
# DLL avisa "left") ou o card ficou sem sinal, ele é descartado.
EARLY_FRAMES = 2 * 60 * 60
# Card esperando o pontapé sem sinal (o fork manda a cada 15 s): descartado.
WAITING_GONE = timedelta(minutes=5)
DISCARDED_PREFIX = "descartada"


def is_early(state):
    """O estado é de um card do fork novo que ainda não vale como partida:
    esperando o pontapé ou com menos de EARLY_FRAMES desde o apito e 0x0."""
    if not state.get("setup"):
        return False  # fork antigo: a regra de antes
    if state.get("waiting"):
        return True
    goals = [team.get("goals") or 0 for team in state.get("teams", [])[:2]]
    # (O modo Pênaltis do jogo fica 0x0 nos gols: um pênalti convertido já vale.)
    if any(goals) or any(state.get("pens") or []):
        return False
    whistle = state.get("whistle") or 0
    return not whistle or (state.get("frame") or 0) - whistle < EARLY_FRAMES


def discard(db, live_id, reason):
    """O card que não valeu (is_early): sai do site e não vale nada - sem
    campeonato nem amistoso, sem placar, sem quem saiu. Fica para o
    administrador (oculto, "Descartado"). A transmissão dele, se houver, para
    com o vídeo "interrompida" (broadcaster: status != live)."""
    stamp = now()
    db.execute("UPDATE live_matches SET status = 'abandoned', waiting = 0, hidden = 1, deleted_at = COALESCE(deleted_at, ?), "
               "game_report = ?, tournament_match_id = NULL, friendly_id = NULL, reconnecting_at = NULL, "
               "finished_at = COALESCE(finished_at, ?), updated_at = ? WHERE id = ?",
               (stamp, "%s: %s" % (DISCARDED_PREFIX, reason), stamp, stamp, live_id))


def _discarded(match):
    return (match["game_report"] or "").startswith(DISCARDED_PREFIX)


@api_bp.post("/match")
def api_match():
    """Estado da partida mandado pelo DLL: form com state (JSON do fork),
    players (nicks em ordem 1P, 2P...), room (o jogo da sala) e test=1.
    Só com o token da conta WE Camp de um dos jogadores (o DLL não manda sem
    login); a chave do DLL só vale para as simulações (test=1, só o admin vê,
    reporter = o nick)."""
    player = _api_player()
    is_test = request.form.get("test") == "1"
    if player is None and not (is_test and _api_key_ok()):
        return _error(401, "invalid_token", "Entre na sua conta WE Camp (botao Conta WE Camp) para o placar ao vivo.")
    try:
        state = parse_state(request.form.get("state", ""))
    except (KeyError, TypeError, ValueError, IndexError):
        return _error(400, "bad_state", "Estado da partida invalido.")
    players = [p.strip()[:32] for p in request.form.get("players", "").split(",") if p.strip()][:MAX_PLAYERS]
    reporter = player["username"] if player else _text(request.form.get("reporter"), 32)
    if not players or not reporter or not state["content"]:
        return _error(400, "bad_state", "Faltam jogadores ou o jogo.")
    if player and reporter.casefold() not in {nick.casefold() for nick in players}:
        return _error(400, "not_a_player", "O seu nick no Kaillera tem que ser o usuario da sua conta WE Camp.")
    db = get_db()
    # Partida retomada pelo Reconectar: resume = o session_id do replay escolhido pelo host.
    live_id = ingest(db, state, players, reporter, player["id"] if player else None,
                     _text(request.form.get("room"), 120), is_test, _text(request.form.get("resume"), 64))
    if request.form.get("left") == "1" and live_id:
        # A DLL avisa que o jogador saiu (Leave, fechou o Kaillera) com o último
        # estado que mandou: a partida que ainda corria fica interrompida na
        # hora (sem esperar o tempo sem sinal) - um fim que chegue depois, do PC
        # de quem ficou, ainda a encerra. A que ainda não valia (esperando o
        # pontapé, ou menos de 2 minutos com 0x0 - is_early) é descartada.
        row = db.execute("SELECT status, state_json FROM live_matches WHERE id = ?", (live_id,)).fetchone()
        if row is not None and row["status"] == "live" and is_early(_match_state(row)):
            discard(db, live_id, "saíram antes de a partida valer")
        else:
            db.execute("UPDATE live_matches SET status = 'abandoned', waiting = 0, finished_at = COALESCE(finished_at, ?), "
                       "updated_at = ? WHERE id = ? AND status = 'live'", (now(), now(), live_id))
    db.commit()
    if not is_test:
        # O broadcaster desligado não consulta o site: a partida que vai ao YouTube é que o liga.
        from .broadcaster import wake_for_queue
        wake_for_queue(db)
    # Avisos na tela do jogo (o DLL 0.38+ mostra notice1, notice2... 15 s, como "WE Camp"):
    # o que a partida vale, quando ela fica ligada a um campeonato/amistoso, e o fim
    # que deixa o confronto empatado (o que jogar agora).
    notice = []
    if live_id and request.form.get("left") != "1":
        notice = (tie_screen_notice(db, live_id) if state["final"]
                  else context_screen_notice(db, live_id, reporter))
    return _reply(ok=1, id=live_id, **{"notice%d" % number: line for number, line in enumerate(notice, 1)})


def resume_key(content, players, session_id):
    """Chave da partida retomada pelo Reconectar: a ISO, os jogadores (em
    qualquer ordem - a sala nova pode trocar 1P e 2P) e a sessão do replay."""
    raw = "resume|%s|%s|%s" % (content, ",".join(sorted(p.casefold() for p in players)), session_id)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def ingest(db, state, players, reporter, player_id, room, is_test=False, resume=""):
    if resume and not is_test:
        row = _resumed_match(db, state, players, resume)
        if row is not None:
            return _store_report(db, row["id"], state, reporter, player_id, row["frame_base"])
    # Retomada sem partida para continuar: um card novo, com a chave da sessão (o
    # pontapé vem 0 - sem ela, todas as retomadas dos dois nesta ISO teriam a mesma).
    # Fork novo: a chave é o começo do card ("setup" - a tela de configuração, o
    # "Repeat" ou o pontapé), o mesmo do "Aguardando" ao fim.
    start = state["setup"] or state["kickoff"]
    key = resume_key(state["content"], players, resume) if resume else match_key(state["content"], players, start)
    row = db.execute("SELECT * FROM live_matches WHERE match_key = ?", (key,)).fetchone()
    if row is None and not start:
        row = db.execute(
            "SELECT * FROM live_matches WHERE content_id = ? AND players_json = ? AND status = 'live' "
            "AND updated_at >= ? ORDER BY updated_at DESC LIMIT 1",
            (state["content"], json.dumps(players), _ago(JOIN_WINDOW))).fetchone()
    if row is not None and _discarded(row):
        return row["id"]  # descartado (o outro PC ainda mandando o card): fica como está
    if state["cancel"]:
        # O card esperou demais pelo pontapé (o fork desistiu dele).
        if row is not None:
            discard(db, row["id"], "esperou o pontapé inicial por muito tempo")
            return row["id"]
        return 0
    stamp = now()
    if row is None and start:
        # Partida nova dos mesmos jogadores e ISO: a anterior que ficou aberta foi
        # abandonada (WE4: saíram pelo menu de pausa; o fork não manda o fim dela;
        # ou um saiu/caiu e voltaram a jogar - com 1P e 2P em qualquer ordem). A que
        # ainda não valia (esperando o pontapé, ou menos de 2 minutos com 0x0) é descartada.
        same = sorted(nick.casefold() for nick in players)
        for old in db.execute("SELECT id, players_json, state_json FROM live_matches WHERE status = 'live' "
                              "AND content_id = ? AND match_key != ?", (state["content"], key)).fetchall():
            if sorted(nick.casefold() for nick in json.loads(old["players_json"])) == same:
                if is_early(_match_state(old)):
                    discard(db, old["id"], "começaram outra partida antes de esta valer")
                    continue
                # (Também a que estava "Reconectando": em vez de retomar, começaram outra.)
                db.execute("UPDATE live_matches SET status = 'abandoned', reconnecting_at = NULL, waiting = 0, "
                           "finished_at = COALESCE(finished_at, ?) WHERE id = ?", (stamp, old["id"]))
    if row is None:
        live_id = db.execute(
            "INSERT INTO live_matches (match_key, content_id, room, players_json, kickoff_frame, setup_frame, is_test, "
            "started_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (key, state["content"], room, json.dumps(players), state["kickoff"], state["setup"], int(is_test),
             stamp, stamp)).lastrowid
    else:
        live_id = row["id"]
    return _store_report(db, live_id, state, reporter, player_id)


def _store_report(db, live_id, state, reporter, player_id, frame_base=0):
    """Grava o informe deste PC e recalcula a partida. frame_base: a partida
    retomada pelo Reconectar conta os quadros de novo do 1 - somado a eles o
    maior quadro de antes, o informe novo é sempre o mais adiantado."""
    db.execute(
        "INSERT INTO live_match_reports (live_match_id, reporter, player_id, frame, final, state_json, "
        "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (live_match_id, reporter) DO UPDATE SET "
        "player_id = excluded.player_id, frame = excluded.frame, final = excluded.final, "
        "state_json = excluded.state_json, updated_at = excluded.updated_at",
        (live_id, reporter, player_id, (frame_base or 0) + state["frame"], int(state["final"]), json.dumps(state), now()))
    refresh(db, live_id)
    return live_id


# --- Reconectar ------------------------------------------------------------------

RECONNECT_NOTE = ("Reconectaram a partida no RetroArch TIERES (Ao vivo nº %d): o placar de quando ela parou "
                  "foi retirado - vale o fim da partida retomada.")
REPLAYED_NOTE = ("Jogaram de novo no RetroArch TIERES (Ao vivo nº %d): o placar de quando a partida anterior "
                 "parou foi retirado - vale a partida nova.")
REPLAYED_OUTCOME = "jogaram de novo: vale a partida seguinte"


def _nickset(nicks):
    return {nick.strip().casefold() for nick in nicks if nick and nick.strip()}


def _reconnect_target(db, session_id, players=None, content=None):
    """A partida que o Reconectar retoma: a que ele já reabriu com esta sessão
    ou a última partida (não de teste, com os dois logados) jogada no replay
    escolhido (live_sessions.session_id) - entre os jogadores dele e, com
    players/content, dos mesmos jogadores e ISO. None sem nenhuma.

    O replay de uma partida retomada (live_sessions.resume_of, o 2º Reconectar
    da mesma partida) leva à partida que o replay de antes reabriu: segue a
    corrente. Abria outro card - o de antes guardava o replay do 1º Reconectar,
    e o fim da retomada anterior ficava fora da janela de tempo abaixo
    (TUTORIAL x TIERES, 03/12/2026)."""
    sid, seen, replay_chain = session_id, set(), []
    while sid and sid not in seen and len(seen) < 20:
        seen.add(sid)
        row = db.execute("SELECT * FROM live_matches WHERE reconnect_session = ? AND is_test = 0 "
                         "ORDER BY id DESC LIMIT 1", (sid,)).fetchone()
        if row is not None:
            return row
        replay = db.execute("SELECT * FROM live_sessions WHERE session_id = ?", (sid,)).fetchone()
        if replay is None:
            break
        replay_chain.append(replay)
        sid = replay["resume_of"]

    # Um Reconectar pode começar depois do fim do card interrompido. Nesse caso,
    # a janela da sessão retomada não cruza a partida original; use a sessão de
    # origem da cadeia (a mais antiga) para achar a última partida jogada nela.
    for replay in reversed(replay_chain):
        names = _nickset((replay["player_names"] or "").split(","))
        until = replay["ended_at"] or now()
        for row in db.execute(
                "SELECT * FROM live_matches WHERE is_test = 0 AND verified = 1 AND started_at <= ? "
                "AND COALESCE(finished_at, updated_at) >= ? "
                "ORDER BY COALESCE(finished_at, updated_at) DESC, id DESC",
                (until, replay["started_at"])):
            nicks = _nickset(json.loads(row["players_json"]))
            if not nicks or not nicks <= names:
                continue
            if players is not None and nicks != _nickset(players):
                continue
            if content is not None and row["content_id"] != content:
                continue
            return row
    return None


def _reported_friendly_reopenable(db, match):
    """Um placar do amistoso ainda não confirmado pode voltar à sessão para
    terminar a mesma partida. O jogo precisa estar na soma e ser o mais recente."""
    if not (match["game_report"] or "").startswith("reportado"):
        return False
    friendly = db.execute(
        "SELECT status, game_report, reported_by, first_confirmed_by, confirmed_at "
        "FROM friendly_matches WHERE id = ?", (match["friendly_id"],)).fetchone()
    if (friendly is None or friendly["status"] != "reported" or friendly["game_report"] != 1
            or friendly["reported_by"] is not None or friendly["first_confirmed_by"] is not None
            or friendly["confirmed_at"] is not None):
        return False
    if db.execute("SELECT 1 FROM friendly_game_confirms WHERE friendly_id = ? LIMIT 1",
                  (match["friendly_id"],)).fetchone():
        return False
    if db.execute("SELECT 1 FROM friendly_games WHERE friendly_id = ? AND live_match_id = ?",
                  (match["friendly_id"], match["id"])).fetchone() is None:
        return False
    return db.execute("SELECT 1 FROM live_matches WHERE friendly_id = ? AND is_test = 0 AND id > ? LIMIT 1",
                      (match["friendly_id"], match["id"])).fetchone() is None


def _can_reopen(db, match):
    """A partida ainda pode voltar a valer? Não terminada e, no jogo de
    campeonato, sem placar liberado (só o de quando parou, sem confirmação) e
    sem outra partida dos dois para o mesmo jogo depois dela; no amistoso,
    antes da sessão fechar a soma, ou com a soma reportada sem confirmação."""
    if match["status"] == "finished" or match["is_test"] or match["deleted_at"]:
        return False  # (o card que os jogadores excluíram não volta: o Reconectar abre outro)
    if match["quit_nick"]:
        return False  # abandonada pelo menu do jogo: vale o placar de quando ele saiu
    if match["tournament_match_id"]:
        game = db.execute("SELECT status, interrupted, reported_by_entry_id FROM tournament_matches WHERE id = ?",
                          (match["tournament_match_id"],)).fetchone()
        if game is None:
            return False
        pending = game["status"] == "reported" and game["interrupted"] and not game["reported_by_entry_id"]
        if game["status"] != "scheduled" and not pending:
            return False
        return db.execute("SELECT 1 FROM live_matches WHERE tournament_match_id = ? AND is_test = 0 AND id > ?",
                          (match["tournament_match_id"], match["id"])).fetchone() is None
    if match["friendly_id"]:
        # Ainda fora do placar do amistoso - ou só esperando os outros jogos / o
        # desempate dele (_report_friendlies, quando a sessão acaba): o amistoso
        # segue aberto e a partida retomada continua este jogo. Sem isso, o jogo 1
        # interrompido de um amistoso de 2 jogos virava o jogo 2 no Reconectar
        # depois de os dois saírem da sala (TIERES x JeffersonCoimbra, 30/11/2026).
        if match["status"] == "live" or not match["game_report"]:
            return True
        if match["game_report"] in (FRIENDLY_WAITING_NOTE, FRIENDLY_PENDING_NOTE):
            friendly = db.execute("SELECT status FROM friendly_matches WHERE id = ?",
                                  (match["friendly_id"],)).fetchone()
            return friendly is not None and friendly["status"] == "accepted"
        return _reported_friendly_reopenable(db, match)
    return True


def reopen(db, match, session_id):
    """O host escolheu o replay no Reconectar: a partida interrompida volta,
    em primeiro na lista, como "Reconectando" (até o placar da partida
    retomada chegar - refresh). No jogo de campeonato, o placar de quando ela
    parou (sem confirmação) é retirado: vale o fim da partida retomada.
    O fim da partida (finished_at) e o último informe (updated_at) ficam: se o
    Reconectar não for adiante, ela volta a ser a interrompida que era."""
    from .tournament import reports
    if match["status"] == "live" and match["reconnect_session"] == session_id and not match["reconnecting_at"]:
        return False  # já retomada: o aviso do outro PC chegou depois do placar
    if not _can_reopen(db, match):
        return False
    clear = False
    reported_friendly = bool(match["friendly_id"] and _reported_friendly_reopenable(db, match))
    if match["tournament_match_id"]:
        if (match["game_report"] or "").startswith("reportado"):
            reports.withdraw_interrupted(db, match["tournament_match_id"], RECONNECT_NOTE % match["id"])
        clear = True  # sem placar no jogo: a partida retomada reporta no fim (ou ao parar de novo)
    elif match["friendly_id"] and match["game_report"]:
        if reported_friendly:
            # A soma ainda não confirmada volta a ficar aberta. Recoloca na fila
            # todos os jogos que formavam o agregado para recalculá-lo ao fim
            # da sessão, com o resultado da partida retomada.
            db.execute("UPDATE live_matches SET game_report = NULL WHERE id IN "
                       "(SELECT live_match_id FROM friendly_games WHERE friendly_id = ? AND live_match_id IS NOT NULL)",
                       (match["friendly_id"],))
            db.execute(
                "UPDATE friendly_matches SET status = 'accepted', home_goals = 0, away_goals = 0, "
                "home_pens = NULL, away_pens = NULL, reported_by = NULL, reported_at = NULL, game_report = 0, "
                "first_confirmed_by = NULL, quitter_id = NULL, confirmed_at = NULL, updated_at = ? WHERE id = ?",
                (now(), match["friendly_id"]))
        clear = True
    db.execute("UPDATE live_matches SET status = 'live', reconnecting_at = ?, reconnect_session = ?, "
               "game_report = CASE WHEN ? THEN NULL ELSE game_report END WHERE id = ?",
               (now(), session_id, int(clear), match["id"]))
    return True


def cancel_reconnect(db, match, session_id):
    """O jogo do Reconectar acabou antes de o host liberar os controles: a
    partida volta a ser a interrompida (e o placar de quando parou volta a
    valer da mesma forma: _report_abandoned)."""
    if match["reconnect_session"] != session_id or not match["reconnecting_at"] or match["status"] != "live":
        return False
    db.execute("UPDATE live_matches SET status = 'abandoned', reconnecting_at = NULL, "
               "finished_at = COALESCE(finished_at, updated_at) WHERE id = ?", (match["id"],))
    return True


def _resumed_match(db, state, players, session_id):
    """A partida que o placar retomado (resume) continua: a que já recebeu
    informes desta sessão (resume_key) ou a do replay (_reconnect_target) -
    reaberta aqui mesmo se o aviso do Reconectar não chegou. Ela volta a ser
    "Ao vivo" (refresh), sem o fim de antes, e os quadros novos somam o maior
    quadro de antes (frame_base). None: não há o que continuar (card novo)."""
    key = resume_key(state["content"], players, session_id)
    row = db.execute("SELECT * FROM live_matches WHERE resume_key = ?", (key,)).fetchone()
    if row is not None:
        return row
    target = _reconnect_target(db, session_id, players, state["content"])
    if target is None:
        return None
    if not target["reconnecting_at"] and not reopen(db, target, session_id):
        return None
    base = db.execute("SELECT COALESCE(MAX(frame), 0) AS frame FROM live_match_reports WHERE live_match_id = ?",
                      (target["id"],)).fetchone()["frame"]
    # Os jogadores na ordem da sala nova (1P, 2P...): os controles do placar retomado são os dela.
    db.execute("UPDATE live_matches SET status = 'live', resume_key = ?, frame_base = ?, finished_at = NULL, "
               "players_json = ? WHERE id = ?", (key, base, json.dumps(players), target["id"]))
    return db.execute("SELECT * FROM live_matches WHERE id = ?", (target["id"],)).fetchone()


@api_bp.post("/reconnect")
def api_reconnect():
    """Reconectar do Kaillera, mandado pelo DLL de cada PC: phase=start logo
    depois que o host escolhe o replay (session = o session_id dele no Stream
    ao vivo) - a partida interrompida daquele replay volta como "Reconectando";
    phase=cancel se o jogo acabar antes de o host liberar os controles. Só com
    o token da conta WE Camp de um dos jogadores da partida."""
    player = _api_player()
    if player is None:
        return _error(401, "invalid_token", "Entre na sua conta WE Camp (botao Conta WE Camp) para o placar ao vivo.")
    session_id = _text(request.form.get("session"), 64)
    phase = request.form.get("phase") or "start"
    if not session_id or phase not in ("start", "cancel"):
        return _error(400, "bad_request", "Faltam dados do Reconectar.")
    db = get_db()
    target = _reconnect_target(db, session_id)
    if target is None or player["username"].casefold() not in _nickset(json.loads(target["players_json"])):
        return _reply(ok=1, id=0)  # nada a reabrir
    done = reopen(db, target, session_id) if phase == "start" else cancel_reconnect(db, target, session_id)
    db.commit()
    return _reply(ok=1, id=target["id"] if done else 0)


def _sides(players, pads):
    """Nicks que controlam o LOCAL (0) e o VISITA (1): controle i = jogador i+1."""
    sides = ([], [])
    for i, side in enumerate(pads):
        if side in (0, 1) and i < len(players):
            sides[side].append(players[i])
    return sides


def _all_logged_in(db, players, reports):
    """Cada jogador da partida mandou o placar do próprio PC, logado na conta
    dele (o nick dele é o usuário dessa conta)?"""
    senders = {r["player_id"] for r in reports if r["player_id"]}
    return bool(players) and all(_player_id(db, nick) in senders for nick in players)


def refresh(db, live_id):
    """Recalcula a partida a partir dos informes dos PCs."""
    match = db.execute("SELECT * FROM live_matches WHERE id = ?", (live_id,)).fetchone()
    reports = db.execute("SELECT * FROM live_match_reports WHERE live_match_id = ? ORDER BY frame DESC, updated_at DESC",
                         (live_id,)).fetchall()
    best = json.loads(reports[0]["state_json"])
    finals = [json.loads(r["state_json"]) for r in reports if r["final"]]
    scores = {(s["teams"][0]["goals"], s["teams"][1]["goals"]) for s in finals}
    players = json.loads(match["players_json"])
    local, visita = _sides(players, best["pads"])
    finished = bool(finals)
    # Saiu pelo menu do jogo: o controle de quem abriu a pausa é o do jogador
    # nessa ordem (controle i = jogador i, como em _sides). A partida para na hora.
    pad = next((s.get("quit") for s in (json.loads(r["state_json"]) for r in reports) if s.get("quit")), 0)
    quit_nick = match["quit_nick"] or (players[pad - 1] if 0 < pad <= len(players) else None)
    stopped = bool(quit_nick) or match["status"] == "abandoned"
    verified = 1 if match["is_test"] else int(_all_logged_in(db, players, reports))
    # Fork novo: antes do pontapé o card espera (1 início, 2 reinício); o pontapé e o
    # apito da partida que está valendo (o reinício traz outros).
    waiting = 0 if finished or stopped else best.get("waiting") or 0
    # Um informe novo: a partida está rolando - a que estava "Reconectando" segue "Ao vivo".
    db.execute(
        "UPDATE live_matches SET status = ?, period = ?, clock_left = ?, half_frames = ?, local_slot = ?, visita_slot = ?, "
        "local_goals = ?, visita_goals = ?, state_json = ?, local_players_json = ?, visita_players_json = ?, "
        "reporters = ?, agreed = ?, verified = ?, updated_at = ?, finished_at = COALESCE(finished_at, ?), "
        "reconnecting_at = NULL, quit_nick = ?, waiting = ?, "
        "kickoff_frame = CASE WHEN ? > 0 THEN ? ELSE kickoff_frame END, "
        "setup_frame = CASE WHEN ? > 0 THEN ? ELSE setup_frame END, whistle_frame = ? WHERE id = ?",
        ("finished" if finished else ("abandoned" if stopped else "live"), best["period"], best["clock"], best["half"], best["teams"][0]["id"],
         best["teams"][1]["id"], best["teams"][0]["goals"], best["teams"][1]["goals"], json.dumps(best),
         json.dumps(local), json.dumps(visita), len(reports), int(len(finals) >= 2 and len(scores) == 1), verified,
         now(), now() if finished or quit_nick else None, quit_nick, waiting,
         best.get("kickoff") or 0, best.get("kickoff") or 0, best.get("setup") or 0, best.get("setup") or 0,
         0 if waiting else best.get("whistle") or 0, live_id))
    for side, team in enumerate(best["teams"]):
        ram_name = team["name"] if NAME_RE.match(team["name"]) else ""
        db.execute("INSERT OR IGNORE INTO iso_team_slots (content_id, slot, updated_at) VALUES (?, ?, ?)",
                   (match["content_id"], team["id"], now()))
        db.execute("UPDATE iso_team_slots SET room = ?, ram_name = CASE WHEN ? != '' THEN ? ELSE ram_name END "
                   "WHERE content_id = ? AND slot = ?",
                   (match["room"], ram_name, ram_name, match["content_id"], team["id"]))
    if best.get("engine") in BASE_NAME_ENGINES:
        learn_base_teams(db, match["content_id"])
    match = db.execute("SELECT * FROM live_matches WHERE id = ?", (live_id,)).fetchone()
    if verified and match["tournament_match_id"] is None and match["friendly_id"] is None:
        if len(local) == 1 and len(visita) == 1:
            detect_context(db, match, local[0], visita[0])
        elif len(local) == 2 and len(visita) == 2:
            # 2 x 2 com o MultiTap: jogo de campeonato de duplas.
            detect_doubles_context(db, match, local, visita)
        match = db.execute("SELECT * FROM live_matches WHERE id = ?", (live_id,)).fetchone()
    if match["tournament_match_id"] and not match["is_test"] and match["status"] == "live" and not is_early(best):
        _replace_interrupted(db, match)


def _replace_interrupted(db, match):
    """Jogaram de novo o jogo de campeonato com o placar de quando a partida
    anterior parou ainda sem liberar: ele sai, e quem reporta é esta partida -
    só quando ela vale (passou dos 2 minutos ou saiu gol: is_early), para um
    card que só esperou o pontapé e foi descartado não levar o placar junto."""
    from .tournament import reports
    if reports.withdraw_interrupted(db, match["tournament_match_id"], REPLAYED_NOTE % match["id"]):
        db.execute("UPDATE live_matches SET game_report = ? WHERE tournament_match_id = ? AND id != ? "
                   "AND status = 'abandoned' AND game_report LIKE 'reportado%'",
                   (REPLAYED_OUTCOME, match["tournament_match_id"], match["id"]))


# --- Campeonato, amistoso ou partida livre ------------------------------------

def _player_id(db, nick):
    row = db.execute("SELECT id FROM players WHERE username = ? COLLATE NOCASE", (nick,)).fetchone()
    return row["id"] if row else None


def detect_context(db, match, local_nick, visita_nick):
    """Liga a partida a um amistoso aceito entre os dois (prioridade: com
    amistoso marcado, as partidas vão para ele, mesmo com jogo de campeonato
    em aberto - todas as da sessão, somadas no fim, _report_friendlies) ou ao
    próximo jogo de campeonato entre eles (ainda sem placar e sem outra
    partida ao vivo ligada). A ISO tem que ser a do amistoso/campeonato. As
    simulações (is_test) só disputam os jogos entre si e não ensinam slots."""
    a, b = _player_id(db, local_nick), _player_id(db, visita_nick)
    if not a or not b or a == b:
        return
    content = match["content_id"]
    # A partida do modo Pênaltis do jogo ("mode": "pk") só vale para o desempate por
    # pênaltis: o do mata-mata (tournament_matches.decider 'pk') ou o do amistoso com
    # essa regra do desempate (tiebreak 1 - _friendly_plan confere se é a vez dele).
    pk_game = _match_state(match).get("mode") == "pk"
    # Amistoso: a ISO escolhida no convite (a de um campeonato ou uma do
    # cadastro) tem que bater; sem ISO escolhida ou sem identificação, vale.
    row = db.execute(
        "SELECT f.id FROM friendly_matches f LEFT JOIN tournament_isos ti ON ti.tournament_id = f.iso_tournament_id "
        "LEFT JOIN catalog_isos ci ON ci.id = f.iso_catalog_id "
        "WHERE f.status = 'accepted' " + ("AND f.tiebreak = 1 " if pk_game else "") +
        "AND ((f.home_id = ? AND f.away_id = ?) OR (f.home_id = ? AND f.away_id = ?)) "
        "AND (COALESCE(ti.content_id, ci.content_id) IS NULL OR COALESCE(ti.content_id, ci.content_id) = ? COLLATE NOCASE "
        "OR EXISTS (SELECT 1 FROM iso_profiles p WHERE p.content_id = ? COLLATE NOCASE "
        "AND (p.tournament_id = f.iso_tournament_id OR p.catalog_iso_id = f.iso_catalog_id))) "
        # Mais de um amistoso aceito entre os dois (cada um com uma ISO - friendly.invite): o da
        # ISO exata, depois o de uma ISO ligada a ela (iso_profiles), por último o sem ISO.
        "ORDER BY CASE WHEN COALESCE(ti.content_id, ci.content_id) = ? COLLATE NOCASE THEN 0 "
        "WHEN COALESCE(ti.content_id, ci.content_id) IS NULL THEN 2 ELSE 1 END, f.created_at LIMIT 1",
        (a, b, b, a, content, content, content)).fetchone()
    if row:
        db.execute("UPDATE live_matches SET friendly_id = ? WHERE id = ?", (row["id"], match["id"]))
        return
    _link_tournament_match(db, match, "((he.player_id = ? AND ae.player_id = ?) OR (he.player_id = ? AND ae.player_id = ?))",
                           (a, b, b, a), doubles=False)


def detect_doubles_context(db, match, local, visita):
    """Partida 2 x 2 (MultiTap, 4 jogadores): liga ao próximo jogo de campeonato
    de duplas entre as duas equipes - cada lado do jogo com os dois jogadores de
    uma equipe (em qualquer ordem dos controles). Amistoso em dupla ainda não há."""
    sides = [sorted(_player_id(db, nick) or 0 for nick in side) for side in (local, visita)]
    if any(0 in side for side in sides) or len({pid for side in sides for pid in side}) != 4:
        return
    (a1, a2), (b1, b2) = sides
    # (O 2º de cada lado: o parceiro da equipe ou, no mata-mata da dupla do grupo, o mate_id do jogo.)
    home2, away2 = "COALESCE(he.partner_id, m.home_mate_id, 0)", "COALESCE(ae.partner_id, m.away_mate_id, 0)"
    pair = (f"min(he.player_id, {home2}) = ? AND max(he.player_id, {home2}) = ? "
            f"AND min(ae.player_id, {away2}) = ? AND max(ae.player_id, {away2}) = ?")
    _link_tournament_match(db, match, f"(({pair}) OR ({pair}))", (a1, a2, b1, b2, b1, b2, a1, a2), doubles=True)


def _link_tournament_match(db, match, players_sql, params, doubles):
    """Liga a partida ao próximo jogo de campeonato (individual ou de duplas)
    entre os inscritos que players_sql acha (he/ae = as inscrições do mandante
    e do visitante), ainda sem placar e sem outra partida ao vivo ligada."""
    content = match["content_id"]
    pk_game = _match_state(match).get("mode") == "pk"
    # Uma partida interrompida não prende o jogo enquanto o placar de quando
    # ela parou não for liberado (um dos dois confirma ou o organizador):
    # voltaram e jogaram de novo - vale a partida nova (_report_abandoned).
    # A abandonada pelo menu do jogo (quit_nick) prende: a revanche não a substitui
    # (só a exclusão do card pelos jogadores a solta).
    taken = ("SELECT tournament_match_id FROM live_matches WHERE tournament_match_id IS NOT NULL AND id != ? "
             "AND is_test = ? AND (status != 'abandoned' OR (quit_nick IS NOT NULL AND deleted_at IS NULL) "
             "OR (game_report LIKE 'reportado%' AND tournament_match_id "
             "NOT IN (SELECT id FROM tournament_matches WHERE status = 'reported' AND interrupted = 1 "
             "AND reported_by_entry_id IS NULL)))")
    # A ISO tem que ser a do campeonato (content_id dela ou uma ligada pelo
    # admin/aprendida em iso_profiles); campeonato sem ISO identificada vale.
    row = db.execute(
        "SELECT m.id FROM tournament_matches m JOIN tournament_stages s ON s.id = m.stage_id "
        "JOIN tournaments t ON t.id = s.tournament_id LEFT JOIN tournament_isos ti ON ti.tournament_id = t.id "
        "JOIN tournament_entries he ON he.id = m.home_entry_id JOIN tournament_entries ae ON ae.id = m.away_entry_id "
        "WHERE t.status = 'running' AND s.status = 'running' AND m.status != 'confirmed' "
        # O 1 x 1 não vale no campeonato de duplas (nem no jogo da dupla do grupo), nem o 2 x 2 no individual.
        + ("AND (t.doubles = 1 OR m.home_mate_id IS NOT NULL OR m.away_mate_id IS NOT NULL) " if doubles else
           "AND t.doubles = 0 AND m.home_mate_id IS NULL AND m.away_mate_id IS NULL ")
        + f"AND {players_sql} "
        "AND (ti.content_id IS NULL OR ti.content_id = ? COLLATE NOCASE OR t.id IN "
        "(SELECT tournament_id FROM iso_profiles WHERE content_id = ? COLLATE NOCASE)) "
        + ("AND m.decider = 'pk' " if pk_game else "")
        + f"AND m.id NOT IN ({taken}) ORDER BY s.seq, m.round, m.leg, m.id LIMIT 1",
        (*params, content, content, match["id"], match["is_test"])).fetchone()
    if row:
        db.execute("UPDATE live_matches SET tournament_match_id = ? WHERE id = ?", (row["id"], match["id"]))
        if not match["is_test"]:
            learn_slots(db, match["id"])
            # (Jogaram de novo com o placar de quando a anterior parou ainda sem
            # liberar: refresh -> _replace_interrupted, quando esta partida vale.)


def _entry_team(db, match, nick):
    """Time inscrito no campeonato por quem controla um lado: (nome, linha de teams).
    No jogo da dupla do grupo o time é o escolhido na partida (como no modo 'round'): nenhum."""
    row = db.execute(
        "SELECT e.team_name, e.team_id FROM tournament_matches m JOIN tournament_entries e "
        "ON e.id IN (m.home_entry_id, m.away_entry_id) JOIN players p ON p.id IN (e.player_id, e.partner_id) "
        "WHERE m.id = ? AND p.username = ? COLLATE NOCASE AND m.home_mate_id IS NULL AND m.away_mate_id IS NULL",
        (match["tournament_match_id"], nick)).fetchone()
    if not row or not row["team_name"]:
        return None, None
    team = db.execute("SELECT * FROM teams WHERE id = ?", (row["team_id"],)).fetchone() if row["team_id"] else None
    return row["team_name"], team


def _friendly_team(db, match, nick):
    """Time vinculado ao amistoso por quem controla um lado (friendly.team_choice):
    (nome, linha de teams) ou (None, None)."""
    row = db.execute(
        "SELECT t.* FROM friendly_matches f JOIN players p ON p.username = ? COLLATE NOCASE "
        "JOIN teams t ON t.id = CASE WHEN p.id = f.home_id THEN f.home_team_id "
        "WHEN p.id = f.away_id THEN f.away_team_id END WHERE f.id = ?", (nick, match["friendly_id"])).fetchone()
    return (row["name"], row) if row else (None, None)


def learn_base_teams(db, content_id=None):
    """Jogos quase sem patch (BASE_NAME_ENGINES): o slot da ISO ainda sem time
    (nem do admin nem aprendido) com o nome que o jogo mostra de uma seleção da
    base ("Germany", "Croacia", "United Arab Emir") fica com essa seleção - o nome
    da base e a bandeira, no card e nas partidas que já passaram (o card lê o slot).
    Sem content_id: todas as ISOs que já jogaram nesses jogos (migrate_db)."""
    from .tournament.teams import find_national
    if content_id is None:
        contents = {row["content_id"] for row in db.execute("SELECT content_id, state_json FROM live_matches")
                    if row["content_id"] and json.loads(row["state_json"] or "{}").get("engine") in BASE_NAME_ENGINES}
    else:
        contents = {content_id}
    learned = 0
    for content in contents:
        for row in db.execute("SELECT * FROM iso_team_slots WHERE content_id = ? AND name = '' AND team_id IS NULL "
                              "AND source != 'admin' AND ram_name != ''", (content,)).fetchall():
            team = find_national(db, row["ram_name"])
            if team is not None:
                db.execute("UPDATE iso_team_slots SET name = ?, team_id = ?, source = 'aprendido', updated_at = ? "
                           "WHERE content_id = ? AND slot = ?", (team["name"], team["id"], now(), content, row["slot"]))
                learned += 1
    return learned


def learn_slots(db, live_id):
    """Jogo de campeonato: o time inscrito de quem controla cada lado ensina o
    nome do slot desta ISO, e o campeonato ensina o jogo base e o campeonato
    da ISO (sem mexer no que o admin cadastrou)."""
    match = db.execute("SELECT * FROM live_matches WHERE id = ?", (live_id,)).fetchone()
    for slot, nicks in ((match["local_slot"], json.loads(match["local_players_json"])),
                        (match["visita_slot"], json.loads(match["visita_players_json"]))):
        if slot is None or not nicks:
            continue  # (na dupla, os dois do lado são da mesma equipe: detect_doubles_context)
        name, team = _entry_team(db, match, nicks[0])
        if name:
            db.execute("UPDATE iso_team_slots SET name = ?, team_id = ?, source = 'aprendido', updated_at = ? "
                       "WHERE content_id = ? AND slot = ? AND source != 'admin'",
                       (name, team["id"] if team else None, now(), match["content_id"], slot))
    tournament = db.execute(
        "SELECT t.id, t.game_title_id FROM tournament_matches m JOIN tournament_stages s ON s.id = m.stage_id "
        "JOIN tournaments t ON t.id = s.tournament_id WHERE m.id = ?", (match["tournament_match_id"],)).fetchone()
    if tournament:
        db.execute("INSERT OR IGNORE INTO iso_profiles (content_id, updated_at) VALUES (?, ?)",
                   (match["content_id"], now()))
        db.execute("UPDATE iso_profiles SET game_title_id = ?, tournament_id = ?, source = 'aprendido', updated_at = ? "
                   "WHERE content_id = ? AND source != 'admin'",
                   (tournament["game_title_id"], tournament["id"], now(), match["content_id"]))


# --- Cards ----------------------------------------------------------------------

UNKNOWN_TEAM = "Não identificado"
CARDS_LIMIT = 10


def reap(db):
    """Partidas sem informe há muito tempo: encerradas (se paradas no fim do
    2º tempo) ou abandonadas - a "Reconectando", contado do Reconectar (o
    host não liberou os controles: volta a ser a interrompida). As que ainda
    não valiam (is_early: esperando o pontapé - sem sinal há WAITING_GONE -,
    ou menos de 2 minutos com 0x0) são descartadas."""
    for row in db.execute("SELECT id, waiting, state_json, updated_at FROM live_matches WHERE status = 'live' "
                          "AND reconnecting_at IS NULL AND updated_at < ?", (_ago(WAITING_GONE),)).fetchall():
        if is_early(_match_state(row)) and (row["waiting"] or row["updated_at"] < _ago(GONE)):
            discard(db, row["id"], "ficou sem sinal antes de a partida valer")
    db.execute("UPDATE live_matches SET status = CASE WHEN period = 1 AND clock_left = 0 THEN 'finished' "
               "ELSE 'abandoned' END, finished_at = COALESCE(finished_at, updated_at), reconnecting_at = NULL "
               "WHERE status = 'live' AND updated_at < ? AND (reconnecting_at IS NULL OR reconnecting_at < ?)",
               (_ago(GONE), _ago(GONE)))
    db.commit()
    report_finished(db)


def _team_view(db, match, side, team_state, nicks):
    """Time de um lado: o da inscrição (jogo de campeonato), o vinculado ao
    amistoso (Rank E - não ensina o slot), o cadastrado para o slot desta ISO
    ou o nome da tela de seleção de times (estado v2, ou o último visto deste
    slot); sem nenhum, "Não identificado"."""
    from .tournaments import team_image
    slot = team_state.get("id")
    name, team = (None, None)
    if match["tournament_match_id"] and nicks and (len(nicks) == 1 or len(nicks) == 2):
        # (No 2 x 2 do campeonato de duplas, os dois do lado são da mesma equipe.)
        name, team = _entry_team(db, match, nicks[0])
    elif "friendly_id" in match.keys() and match["friendly_id"] and len(nicks) == 1:
        name, team = _friendly_team(db, match, nicks[0])
    if not name:
        row = db.execute("SELECT s.*, t.name AS team_name FROM iso_team_slots s LEFT JOIN teams t ON t.id = s.team_id "
                         "WHERE s.content_id = ? AND s.slot = ?", (match["content_id"], slot)).fetchone()
        if row and (row["name"] or row["team_id"]):
            name = row["name"] or row["team_name"]
            team = db.execute("SELECT * FROM teams WHERE id = ?", (row["team_id"],)).fetchone() if row["team_id"] else None
        elif NAME_RE.match(team_state.get("name") or ""):
            name = team_state["name"]
        elif row and row["ram_name"]:
            name = row["ram_name"]
    image = team_image(team) if team else generated_badge(name or "?")
    return {"name": name or UNKNOWN_TEAM, "known": bool(name), "image": image, "team_id": team["id"] if team else None,
            "goals": team_state.get("goals", 0),
            "players": list(nicks), "scorers": team_state.get("scorers", []),
            # Os grupos do card, abaixo dos gols: expulsos (vermelho direto e 2º amarelo),
            # amarelos (o 2º também, na linha do jogador: "Casemiro 1',37'") e as contusões
            # de cruz vermelha e de cruz amarela.
            "reds": [c for c in team_state.get("cards") or [] if c[2] in ("r", "y2")],
            "yellows": _by_player(c for c in team_state.get("cards") or [] if c[2] in ("y", "y2")),
            "injuries_red": [c for c in team_state.get("injuries") or [] if c[2] == "r"],
            "injuries_yellow": [c for c in team_state.get("injuries") or [] if c[2] == "y"]}


def _stats_view(match, teams):
    """As estatísticas do fim da partida (WE 2002), para o botão Gols/Estatísticas
    do card: [(rótulo, LOCAL, VISITA, o lado do melhor número - 0, 1 ou None no
    empate)] - só com a partida encerrada e as dos dois times."""
    if match["status"] != "finished" or len(teams) < 2 or not all(isinstance(t.get("stats"), dict) for t in teams[:2]):
        return None
    rows = []
    for key, label, more_is_better in STATS:
        a, b = teams[0]["stats"].get(key, 0), teams[1]["stats"].get(key, 0)
        rows.append((label, a, b, None if a == b else int((b > a) == more_is_better)))
    return rows


# WE3: o relógio fica em 0 durante o acréscimo (não é o intervalo).
_ADDED_TIME_AT_ZERO = {"SLPM_861.62"}


def _match_state(match):
    try:
        return json.loads(match["state_json"] or "{}")
    except ValueError:
        return {}


# Jogo de campeonato (fora o desempate do mata-mata): só os 90 minutos valem. A
# prorrogação e os pênaltis ligados no menu do jogo não contam - o confronto
# empatado ganha o jogo de desempate (store._sync_deciders), e na liga o empate
# vale. Os gols da prorrogação vêm na lista do fork com o minuto 90-119 (no
# tempo normal, 0-89: os gols dos acréscimos ficam no 44/89).
EXTRA_TIME_MINUTE = 90


def extra_time_goals(state):
    """Gols da prorrogação de cada lado (LOCAL, VISITA) no estado do jogo."""
    teams = state.get("teams") or []
    return tuple(sum(1 for item in (teams[side].get("scorers") or []) if len(item) > 1
                     and (item[1] or 0) >= EXTRA_TIME_MINUTE) if side < len(teams) else 0 for side in (0, 1))


def regulation_goals(goals, state):
    """(LOCAL, VISITA) dos 90 minutos: `goals` sem os gols da prorrogação do estado."""
    extra = extra_time_goals(state)
    return tuple(max(0, (goals[side] or 0) - extra[side]) for side in (0, 1))


def ninety_only(db, match):
    """A partida está ligada a um jogo de campeonato que não é o desempate do
    mata-mata: só os 90 minutos valem nele."""
    if not match["tournament_match_id"]:
        return False
    row = db.execute("SELECT decider FROM tournament_matches WHERE id = ?", (match["tournament_match_id"],)).fetchone()
    return row is not None and not row["decider"]


def counted_goals(db, match, ninety=None):
    """(LOCAL, VISITA) da partida que vale no jogo de campeonato: o placar dela
    ou, no jogo que não é o desempate (ninety_only, ou `ninety` dado), o dos
    90 minutos."""
    goals = (match["local_goals"] or 0, match["visita_goals"] or 0)
    if ninety is None:
        ninety = ninety_only(db, match)
    return regulation_goals(goals, _match_state(match)) if ninety else goals


def _ninety_view(db, match, state):
    """O aviso do card do jogo de campeonato que foi além dos 90 minutos
    (prorrogação ou pênaltis ligados no menu do jogo) sem ser o desempate:
    {"label": "Vale o placar dos 90 minutos: 1 x 1", "notice": ...}, ou None.
    A partida do modo Pênaltis fora do desempate já tem o aviso dela (wrong)."""
    if state.get("mode") == "pk" or not ninety_only(db, match):
        return None
    if (match["period"] or 0) < 2 and not any(extra_time_goals(state)) and not state.get("pens"):
        return None
    goals = counted_goals(db, match, ninety=True)
    return {"label": "Vale o placar dos 90 minutos: %d x %d" % goals,
            "notice": "A prorrogação e os pênaltis não contam neste jogo do campeonato."}


def _interval(match):
    """Entre dois tempos: o juiz apitou o fim do 1º tempo (ou do 1º da
    prorrogação) ou o seguinte ainda não começou (relógio cheio), até o fork
    mandar o relógio andando. Fork sem o "over": o relógio em 0 (o WE 2002
    ainda joga um pouco depois dele - um gol nesse tempo aparecia no
    "Intervalo")."""
    if match["status"] != "live":
        return False
    period, left, half = match["period"], match["clock_left"], match["half_frames"] or 18000
    if 1 <= period <= 3 and left >= half:
        return True
    if period in (0, 2) and left == 0:
        state = _match_state(match)
        if state.get("over") is not None:
            return bool(state["over"])
        return state.get("engine") not in _ADDED_TIME_AT_ZERO
    return False


def _period_over(match):
    """O juiz apitou o fim do 2º tempo ou da prorrogação e a partida segue
    (empate: prorrogação ou pênaltis a seguir) - o fim, de fato, vem no final."""
    return match["status"] == "live" and match["period"] in (1, 3) and bool(_match_state(match).get("over"))


def _reconnecting(match):
    """Reaberta pelo Reconectar, esperando o host liberar os controles."""
    return match["status"] == "live" and bool(match["reconnecting_at"])


# O card antes do pontapé (fork novo: a tela de configuração da partida ou o "Repeat").
WAITING_LABELS = {1: "Aguardando o início da partida", 2: "Aguardando o reinício da partida"}


def _clock_label(match):
    period, left, half = match["period"], match["clock_left"], match["half_frames"] or 18000
    if match["status"] != "live":
        return "Encerrado" if match["status"] == "finished" else "Interrompido"
    if _reconnecting(match):
        return "Reconectando"
    if match["waiting"]:
        return WAITING_LABELS.get(match["waiting"], WAITING_LABELS[1])
    if period >= 4:
        return "Pênaltis"
    if _interval(match):
        return "Intervalo"
    if _period_over(match):
        return "Fim do tempo normal" if period == 1 else "Fim da prorrogação"
    if period > 1:  # prorrogação: 2 tempos de 15 minutos
        half_no = period - 1
        if left == 0:
            return "Prorrogação · %dº tempo · %d+'" % (half_no, 90 + 15 * half_no)
        return "Prorrogação · %dº tempo · %d'" % (half_no, 90 + 15 * (half_no - 1) + int(15 * (1 - left / half)))
    if left == 0:
        return "%dº tempo · %d+'" % (period + 1, 45 * (period + 1))
    return "%dº tempo · %d'" % (period + 1, int(45 * (1 - left / half)) + 45 * period)


def _context(db, match):
    """(linhas, link) do campeonato/amistoso da partida: no jogo de campeonato,
    o campeonato numa linha e, na outra, a fase com a rodada e a ida/volta."""
    if match["tournament_match_id"]:
        row = db.execute(
            "SELECT m.round, m.leg, m.id, m.decider, s.name AS stage_name, s.kind, t.name, t.slug, tie.legs "
            "FROM tournament_matches m "
            "JOIN tournament_stages s ON s.id = m.stage_id JOIN tournaments t ON t.id = s.tournament_id "
            "LEFT JOIN tournament_ties tie ON tie.id = m.tie_id WHERE m.id = ?", (match["tournament_match_id"],)).fetchone()
        if row:
            # 2 linhas: o campeonato e "Fase de grupos: Rodada 6" (mata-mata de ida e volta: "Final: Ida").
            detail = []
            if row["kind"] != "knockout":
                detail.append("Rodada %d" % row["round"])
            if row["decider"]:
                # O jogo de desempate do confronto empatado (store._sync_deciders).
                detail.append("Desempate por pênaltis" if row["decider"] == "pk" else "Desempate")
            elif row["legs"] == 2:
                detail.append("Ida" if row["leg"] == 1 else "Volta")
            stage = row["stage_name"] or ""
            second = "%s: %s" % (stage, " · ".join(detail)) if stage and detail else stage or " · ".join(detail)
            return [p for p in (row["name"], second) if p], url_for("tournaments.show", slug=row["slug"], aba="tabela")
    if match["friendly_id"]:
        # A página do amistoso é só dos dois jogadores: o link, só para eles.
        row = db.execute("SELECT home_id, away_id FROM friendly_matches WHERE id = ?", (match["friendly_id"],)).fetchone()
        mine = row is not None and session.get("player_id") in (row["home_id"], row["away_id"])
        return ["Amistoso"], url_for("tournaments.friendly_show", friendly_id=match["friendly_id"]) if mine else None
    return ["Partida livre"], None


def _tie_view(db, match, sides, goals):
    """Mata-mata de ida e volta: "Final · Jogo 2 de 2" e, no jogo de volta, o
    total somando o jogo de ida, na ordem do card (LOCAL, VISITA). O placar da
    ida vale confirmado ou, enquanto não, o reportado (provisional).
    Confronto empatado que ganhou desempate: "notice" = como fica a decisão
    (store.tie_notice), no card da volta (ou do jogo único) e no do desempate,
    que tem o rótulo "Final · Desempate". Amistoso com regra do desempate:
    _friendly_tie_view."""
    if not match["tournament_match_id"]:
        return _friendly_tie_view(db, match) if match["friendly_id"] else None
    from .tournament import store
    row = db.execute(
        "SELECT m.*, s.name AS stage_name, tie.legs, "
        "hp.username AS home_nick, ap.username AS away_nick FROM tournament_matches m "
        "JOIN tournament_stages s ON s.id = m.stage_id LEFT JOIN tournament_ties tie ON tie.id = m.tie_id "
        "JOIN tournament_entries he ON he.id = m.home_entry_id JOIN players hp ON hp.id = he.player_id "
        "JOIN tournament_entries ae ON ae.id = m.away_entry_id JOIN players ap ON ap.id = ae.player_id "
        "WHERE m.id = ?", (match["tournament_match_id"],)).fetchone()
    if row is None or not row["tie_id"]:
        return None
    notice = store.tie_notice(db, row)
    if row["decider"]:
        return {"label": "%s · %s" % (row["stage_name"], "Desempate por pênaltis" if row["decider"] == "pk"
                                      else "Desempate"),
                "aggregate": None, "provisional": False, "notice": notice["text"] if notice else None}
    if row["legs"] != 2:
        return {"label": row["stage_name"], "aggregate": None, "provisional": False,
                "notice": notice["text"]} if notice else None
    view = {"label": "%s · Jogo %d de 2" % (row["stage_name"], row["leg"]), "aggregate": None, "provisional": False,
            "notice": notice["text"] if notice and row["leg"] == 2 else None}
    if row["leg"] != 2:
        return view
    first = db.execute("SELECT * FROM tournament_matches WHERE tie_id = ? AND leg = 1", (row["tie_id"],)).fetchone()
    score = None
    if first is not None and first["status"] == "confirmed":
        score = (first["home_goals"], first["away_goals"])
    elif first is not None and first["status"] in ("reported", "disputed"):
        from .tournament.reports import last_report
        reported = last_report(db, first["id"])
        if reported and reported["home_goals"] is not None:
            score, view["provisional"] = (reported["home_goals"], reported["away_goals"]), True
    entry_of = {row["home_nick"].casefold(): row["home_entry_id"], row["away_nick"].casefold(): row["away_entry_id"]}
    entries = [next((entry_of[n.casefold()] for n in nicks if n.casefold() in entry_of), None) for nicks in sides]
    if score is None or None in entries or entries[0] == entries[1]:
        return view
    first_goals = {first["home_entry_id"]: score[0], first["away_entry_id"]: score[1]}
    view["aggregate"] = (goals[0] + first_goals.get(entries[0], 0), goals[1] + first_goals.get(entries[1], 0))
    return view


def _file_name(match):
    return re.sub(r"^PCSX ReARMed:\s*", "", match["room"] or "")


def _catalog_iso(db, match):
    """A ISO do cadastro de amistosos da partida (a imagem do card quando não
    há campeonato com imagem): a do perfil da ISO (admin), a mesma ISO
    (CRC32:TAMANHO) ou, sem identificação, o mesmo nome de arquivo."""
    row = db.execute("SELECT catalog_iso_id FROM iso_profiles WHERE content_id = ? COLLATE NOCASE "
                     "AND catalog_iso_id IS NOT NULL", (match["content_id"],)).fetchone()
    if row:
        return row["catalog_iso_id"]
    for column, value in (("content_id", match["content_id"]), ("original_filename", _file_name(match))):
        row = db.execute(f"SELECT id FROM catalog_isos WHERE {column} = ? COLLATE NOCASE AND is_active = 1 "
                         "ORDER BY approved_at IS NULL, id DESC LIMIT 1", (value,)).fetchone() if value else None
        if row:
            return row["id"]
    return None


def _profile(db, match):
    """Jogo base, campeonato e ISO do cadastro da partida (os logos do card):
    o do jogo de campeonato ligado, o do amistoso (com a ISO escolhida no
    convite), o cadastrado/aprendido para a ISO ou o da ISO de
    campeonato/amistoso com o mesmo nome de arquivo. O card mostra a imagem do
    campeonato ou, sem ela, a da ISO do cadastro."""
    game_id = tournament_id = catalog_id = None
    if match["tournament_match_id"]:
        row = db.execute("SELECT t.id, t.game_title_id FROM tournament_matches m JOIN tournament_stages s "
                         "ON s.id = m.stage_id JOIN tournaments t ON t.id = s.tournament_id WHERE m.id = ?",
                         (match["tournament_match_id"],)).fetchone()
        if row:
            game_id, tournament_id = row["game_title_id"], row["id"]
    if game_id is None and match["friendly_id"]:
        row = db.execute("SELECT game_title_id, iso_tournament_id, iso_catalog_id FROM friendly_matches WHERE id = ?",
                         (match["friendly_id"],)).fetchone()
        if row:
            game_id, tournament_id, catalog_id = row["game_title_id"], row["iso_tournament_id"], row["iso_catalog_id"]
    if game_id is None:
        row = db.execute("SELECT * FROM iso_profiles WHERE content_id = ?", (match["content_id"],)).fetchone()
        if row:
            game_id, tournament_id = row["game_title_id"], row["tournament_id"]
            if game_id is None and row["catalog_iso_id"]:
                catalog = db.execute("SELECT game_title_id FROM catalog_isos WHERE id = ?",
                                     (row["catalog_iso_id"],)).fetchone()
                game_id = catalog["game_title_id"] if catalog else None
    if game_id is None:
        # A ISO exata (CRC32:TAMANHO) de um campeonato ou do cadastro de amistosos. A de um
        # campeonato que a escolheu na lista dos amistosos (i.source) fica com a original.
        row = db.execute("SELECT t.id, t.game_title_id FROM tournament_isos i JOIN tournaments t ON t.id = i.tournament_id "
                         "WHERE i.content_id = ? COLLATE NOCASE AND t.status != 'cancelled' AND i.source IS NULL "
                         "ORDER BY t.updated_at DESC LIMIT 1", (match["content_id"],)).fetchone()
        if row:
            game_id, tournament_id = row["game_title_id"], row["id"]
        else:
            row = db.execute("SELECT game_title_id FROM catalog_isos WHERE content_id = ? COLLATE NOCASE "
                             "AND is_active = 1 LIMIT 1", (match["content_id"],)).fetchone()
            game_id = row["game_title_id"] if row else None
    if game_id is None:
        engine = json.loads(match["state_json"] or "{}").get("engine")
        row = db.execute("SELECT id FROM game_titles WHERE code = ?", (ENGINE_GAMES.get(engine),)).fetchone()
        game_id = row["id"] if row else None
    file_name = _file_name(match)
    if game_id is None and file_name:
        row = db.execute("SELECT t.id, t.game_title_id FROM tournament_isos i JOIN tournaments t ON t.id = i.tournament_id "
                         "WHERE i.original_filename = ? COLLATE NOCASE AND t.status != 'cancelled' AND i.source IS NULL "
                         "ORDER BY t.updated_at DESC LIMIT 1", (file_name,)).fetchone()
        if row:
            game_id, tournament_id = row["game_title_id"], row["id"]
        else:
            row = db.execute("SELECT game_title_id FROM catalog_isos WHERE original_filename = ? COLLATE NOCASE "
                             "AND is_active = 1 LIMIT 1", (file_name,)).fetchone()
            game_id = row["game_title_id"] if row else None
    game = db.execute("SELECT name, code FROM game_titles WHERE id = ?", (game_id,)).fetchone() if game_id else None
    tournament = db.execute("SELECT name, slug, image FROM tournaments WHERE id = ?",
                            (tournament_id,)).fetchone() if tournament_id else None
    catalog = None
    if not (tournament and tournament["image"]):
        catalog_id = catalog_id or _catalog_iso(db, match)
        catalog = db.execute("SELECT id, name, image, approved_at, is_active FROM catalog_isos WHERE id = ?",
                             (catalog_id,)).fetchone() if catalog_id else None
    return game, tournament, catalog


def _confirmation(db, match, views):
    """"Confirmar" e "Contestar" no card e quem já confirmou o placar dele - o
    jogo de campeonato reportado ou confirmado (só no card da partida que deu
    esse placar), o jogo do amistoso sem "Placar agregado" (friendly.confirm_game)
    ou o amistoso com placar agregado já reportado (friendly.confirm, o amistoso
    inteiro). confirmed_by = os nomes de quem já confirmou (o selo verde
    "TIERES confirmou" embaixo do status, para todos); state, para quem está
    logado e joga a partida: "pending" (os dois botões), "done" (já confirmou: só
    o selo) ou None (não joga, ou o jogo já fechou). None sem nada a mostrar."""
    from .tournament import friendly, reports, store
    if match["is_test"] or match["status"] == "live":
        return None
    me = session.get("player_id")
    # Time não identificado: os nicks daquele lado (o card também não mostra o nome).
    label = "%s x %s" % tuple(v["name"] if v["known"] or not v["players"] else " / ".join(v["players"])
                              for v in views[:2])
    info = {"label": label, "confirm_url": url_for("live.confirm", live_id=match["id"])}
    if match["tournament_match_id"]:
        row = db.execute(
            "SELECT m.*, t.slug, t.id AS tournament_id, hp.username AS home_nick, ap.username AS away_nick, "
            "he.player_id AS home_player, ae.player_id AS away_player, "
            "COALESCE(he.partner_id, m.home_mate_id) AS home_partner, COALESCE(ae.partner_id, m.away_mate_id) AS "
            "away_partner, hp2.username AS home_nick2, ap2.username AS away_nick2 "
            "FROM tournament_matches m "
            "JOIN tournament_stages s ON s.id = m.stage_id JOIN tournaments t ON t.id = s.tournament_id "
            "JOIN tournament_entries he ON he.id = m.home_entry_id JOIN players hp ON hp.id = he.player_id "
            "JOIN tournament_entries ae ON ae.id = m.away_entry_id JOIN players ap ON ap.id = ae.player_id "
            "LEFT JOIN players hp2 ON hp2.id = COALESCE(he.partner_id, m.home_mate_id) "
            "LEFT JOIN players ap2 ON ap2.id = COALESCE(ae.partner_id, m.away_mate_id) "
            "WHERE m.id = ?", (match["tournament_match_id"],)).fetchone()
        if row is None or row["status"] not in ("reported", "confirmed"):
            return None
        if row["status"] == "reported":
            reported = reports.last_report(db, row["id"])
            score = (reported["home_goals"], reported["away_goals"]) if reported else None
        else:
            score = (row["home_goals"], row["away_goals"])
        sides = dict(match, home_nick=row["home_nick"], away_nick=row["away_nick"])
        if score is None or _home_away(sides, counted_goals(db, match)) != score:
            return None  # outra partida do mesmo jogo (jogaram de novo): o placar é de outra
        # Quem confirmou o último placar reportado (ou o informou ele mesmo), na ordem.
        # (Partida interrompida: a confirmação de um já libera o placar - nunca fica esperando o outro.)
        order = [row["reported_by_entry_id"]] if row["reported_by_entry_id"] else []
        order += reports.confirmed_by(db, row["id"])
        by_entry = {row["home_entry_id"]: row["home_player"], row["away_entry_id"]: row["away_player"]}
        # Campeonato de duplas: a equipe confirma uma vez (qualquer um dos dois) - "A & B" no selo.
        players = {row["home_player"]: store.players_label(row["home_nick"], row["home_nick2"]),
                   row["away_player"]: store.players_label(row["away_nick"], row["away_nick2"])}
        if me is not None and me in (row["home_partner"], row["away_partner"]):
            me = row["home_player"] if row["home_partner"] == me else row["away_player"]
        done = list(dict.fromkeys(by_entry[entry] for entry in order if entry in by_entry))
        open_ = row["status"] == "reported"
        url = url_for("tournaments.match", slug=row["slug"], match_id=row["id"])
        info.update(kind="tournament", tournament_id=row["tournament_id"], match_id=row["id"], url=url,
                    dispute_url=url + "#contestar", what="a partida " + label)
    elif match["friendly_id"]:
        row = friendly.get(db, match["friendly_id"])
        if row is None:
            return None
        players = {row["home_id"]: row["home_name"], row["away_id"]: row["away_name"]}
        url = url_for("tournaments.friendly_show", friendly_id=row["id"])
        if friendly.per_game(row):
            if row["status"] == "accepted":
                if (match["game_report"] or "").startswith(_NOT_SUMMED):
                    return None
            elif row["status"] != "reported" or not row["game_report"] or db.execute(
                    "SELECT 1 FROM friendly_games WHERE friendly_id = ? AND live_match_id = ?",
                    (row["id"], match["id"])).fetchone() is None:
                return None
            confirms = friendly.game_confirms(db, row["id"]).get(match["id"], ())
            done = [pid for pid in players if pid in confirms or (
                row["status"] == "reported" and row["first_confirmed_by"] == pid)]
            what = "a partida " + label
        else:
            if row["status"] != "reported":
                return None
            done = [pid for pid in players if row["reported_by"] == pid or bool(
                row["game_report"] and row["first_confirmed_by"] == pid)]
            what = "o amistoso %s x %s" % (row["home_name"], row["away_name"])
        open_ = True
        # "Não aceitar o placar" só existe depois do fim da sessão (amistoso reportado).
        info.update(kind="friendly", friendly_id=row["id"], per_game=friendly.per_game(row), url=url,
                    dispute_url=url + ("#rejeitar-%d" % row["id"] if row["status"] == "reported" else ""),
                    what=what)
    else:
        return None
    info["confirmed_by"] = [players[pid] for pid in done]
    info["state"] = ("done" if me in done else "pending") if open_ and me in players else None
    if not info["confirmed_by"] and info["state"] is None:
        return None
    return info


@bp.post("/ao-vivo/<int:live_id>/confirmar")
def confirm(live_id):
    """O "Confirmar" do card (static/js/live-confirm.js): confirma por quem está
    logado o jogo de campeonato, o jogo do amistoso ou o amistoso (_confirmation)
    e responde em JSON {ok, message, url} - url = a página do jogo/amistoso."""
    from .tournament import friendly, notify, reports, store
    from .tournament.store import TournamentError
    if "player_id" not in session:
        # live-confirm.js leva para o login (e volta para esta página).
        return jsonify(ok=0, message="Entre na sua conta para confirmar.",
                       login=login_redirect().location), 401
    validate_csrf()
    db = get_db()
    match = db.execute("SELECT * FROM live_matches WHERE id = ?", (live_id,)).fetchone()
    info = card(db, match)["confirm"] if match else None
    if not info or info["state"] != "pending":
        return jsonify(ok=0, message="Esta partida não está esperando a sua confirmação.",
                       url=info["url"] if info else None), 400
    me, tournament = session["player_id"], None
    try:
        if info["kind"] == "tournament":
            tournament = store.get_tournament(db, info["tournament_id"])
            reports.confirm(db, tournament, info["match_id"], me)
        elif info["per_game"]:
            friendly.confirm_game(db, info["friendly_id"], me, live_id)
        else:
            friendly.confirm(db, info["friendly_id"], me)
        db.commit()
    except TournamentError as error:
        db.rollback()
        return jsonify(ok=0, message=str(error), url=info["url"]), 400
    if tournament is not None:
        notify.check_completion(db, tournament)  # o aviso de fim do campeonato, como na página do jogo
    # Quem já confirmou: os selos verdes "TIERES confirmou" que entram no lugar dos botões (live-confirm.js).
    after = card(db, db.execute("SELECT * FROM live_matches WHERE id = ?", (live_id,)).fetchone())["confirm"]
    return jsonify(ok=1, message="Obrigado por confirmar %s" % info["what"], url=info["url"],
                   confirmed_by=after["confirmed_by"] if after else [])


def card(db, match):
    from .images import url as image_url
    from .timeutil import format_local
    from .tournament.games import cover_url
    state = json.loads(match["state_json"] or "{}")
    teams = state.get("teams") or [{}, {}]
    sides = (json.loads(match["local_players_json"]), json.loads(match["visita_players_json"]))
    label, link = _context(db, match)
    reconnecting = _reconnecting(match)
    # "Reconectando": sem informe até o host liberar os controles - não é "Sem sinal".
    stale = match["status"] == "live" and not reconnecting and match["updated_at"] < _ago(STALE)
    game, tournament, catalog = _profile(db, match)
    # Clicar nos logos, no nome ou na descrição da partida: a página do
    # campeonato da ISO ou, sem ele, a página da ISO do cadastro (só a liberada).
    tournament_url = url_for("tournaments.show", slug=tournament["slug"], aba="tabela") if tournament else None
    iso_url = (url_for("tournaments.iso_page", catalog_id=catalog["id"])
               if catalog and catalog["approved_at"] and catalog["is_active"] else None)
    views = [_team_view(db, match, i, teams[i] if i < len(teams) else {}, sides[i]) for i in (0, 1)]
    # Lado sem controle: a CPU (o outro lado tem jogador) ou, sem a tabela de controles, "Player N".
    nobody = not any(view["players"] for view in views)
    for number, view in enumerate(views, 1):
        view["people"] = _people(db, view["players"])
        if not view["players"]:
            view["players"] = ["Player %d" % number] if nobody else ["CPU"]
            view["people"] = [{"id": None, "name": view["players"][0]}]
        view["crest_people"] = [] if view["known"] else _crest_people(view["people"])
    from .broadcaster import card_view as broadcast_view
    return {"id": match["id"], "status": match["status"], "stale": stale, "is_test": match["is_test"],
            "reconnecting": reconnecting,
            # Antes do pontapé ("Aguardando o início/reinício da partida"): sem placar nem o risco animado.
            "waiting": bool(match["waiting"]),
            # Transmissão no YouTube (app/broadcaster.py): o link e, para o administrador, Transmitir/Parar.
            "broadcast": broadcast_view(db, match["id"]),
            "hidden": bool(match["hidden"]),  # ocultado pelo administrador (só ele vê, com "Mostrar")
            "deleted": bool(match["deleted_at"]),  # excluído pelos jogadores (só o administrador vê)
            "discarded": _discarded(match),  # não chegou a valer (discard - só o administrador vê)
            # "Excluir" o card da partida interrompida, para quem a jogou (_deletion).
            "delete": _deletion(db, match),
            # Quem já excluiu (o selo embaixo do "Interrompido", para todos).
            "deleted_by": _deleted_by(db, match),
            # Quem saiu da partida pelo menu do jogo (o selo embaixo do "Interrompido").
            "quit": match["quit_nick"],
            "clock": "Sem sinal" if stale else _clock_label(match),
            # sem o risco animado (no "Reconectando", com ele)
            "interval": not reconnecting and (bool(match["waiting"]) or _interval(match) or _period_over(match)),
            "context": label, "link": link,
            # Confirmar/Contestar no card, para quem joga a partida e ainda precisa responder.
            "confirm": _confirmation(db, match, views),
            # Jogo de campeonato: o nome dele já está no título (_context); nos outros (amistoso com a
            # ISO de um campeonato, partida livre) ele vai embaixo do título.
            "championship": bool(match["tournament_match_id"]),
            "agreed": match["agreed"], "reporters": match["reporters"], "file": _file_name(match),
            "when": format_local(match["started_at"], "%d/%m/%Y %H:%M"),
            "game": {"name": game["name"], "cover": cover_url(game["code"], mini=True)} if game else None,
            "tournament": {"name": tournament["name"], "image": image_url("torneio", tournament["image"]),
                           "url": tournament_url} if tournament else None,
            # Sem campeonato com imagem: a ISO do cadastro (a do amistoso ou a mesma ISO).
            "iso": {"name": catalog["name"], "image": image_url("torneio", catalog["image"]), "url": iso_url}
            if catalog else None,
            "target": tournament_url or iso_url,
            "pens": state.get("pens"), "pk": _shootout_view(state), "pk_winner": _shootout_winner(match, state),
            "teams": views, "stats": _stats_view(match, teams),
            # O agregado do mata-mata soma o placar que vale no jogo (o dos 90 minutos: counted_goals).
            "tie": _tie_view(db, match, sides, counted_goals(db, match)),
            "ninety": _ninety_view(db, match, state),
            # Desempate jogado com outras opções do jogo: o aviso enquanto rola e, no fim, que não valeu.
            "wrong": (match["game_report"] or "")[len(WRONG_SETTINGS_PREFIX):]
            if (match["game_report"] or "").startswith(WRONG_SETTINGS_PREFIX)
            else _decider_mismatch(db, match) if match["status"] == "live" else None,
            "final": _free_final(db, match)}


def _shootout_view(state):
    """As bolas da disputa de pênaltis no card, por lado (LOCAL, VISITA):
    "goal" (verde), "miss" (vermelha) e, as que ainda faltam, "todo" (branca)
    - 5 de cada lado e, nas alternadas, uma a mais por rodada (os dois lados
    com o mesmo número). Fork sem a lista de cobranças: None (só o placar)."""
    pk = state.get("pk")
    if not state.get("pens") or not pk:
        return None
    slots = max(PK_ROUND, len(pk[0]), len(pk[1]))
    return [["goal" if kick else "miss" for kick in side] + ["todo"] * (slots - len(side)) for side in pk]


def _shootout_winner(match, state):
    """Partida encerrada nos pênaltis: o lado que ganhou a disputa (0 LOCAL, 1
    VISITA) - o placar dele vai em verde no card. None sem vencedor (ao vivo,
    interrompida ou sem disputa)."""
    pens = state.get("pens")
    if match["status"] != "finished" or not pens or pens[0] == pens[1]:
        return None
    return 0 if pens[0] > pens[1] else 1


def _people(db, nicks):
    """Quem controla um lado do card: a conta de cada nick (id e o nome dela -
    a foto com o rank, _avatar.html, e o link do perfil) ou só o nick."""
    people = []
    for nick in nicks:
        row = db.execute("SELECT id, username FROM players WHERE username = ? COLLATE NOCASE", (nick,)).fetchone()
        people.append({"id": row["id"], "name": row["username"]} if row else {"id": None, "name": nick})
    return people


def _crest_people(people):
    """Time não identificado: no lugar do escudo, as fotos de quem joga o lado
    (2 x 2: lado a lado, uma sobre a outra), na ordem dos jogadores no lado.
    Sem conta (CPU, "Player N", nick sem cadastro): nenhuma - fica o escudo."""
    return [person for person in people if person["id"]]


def _free_final(db, match):
    """Partida livre interrompida (tournament/free.py): o placar final que os
    dois combinam - {"text", "url"} para o rodapé do card (o link, só para os
    dois jogadores), ou None."""
    if match["status"] != "abandoned" or match["tournament_match_id"] or match["friendly_id"] or match["is_test"]:
        return None
    from .tournament import free
    found = free.get(db, match["id"])
    if found is None:
        return None
    me = session.get("player_id")
    mine = free.side_of(found, me) is not None
    url = url_for("tournaments.free_match", live_id=match["id"]) if mine else None
    if found["score_status"] == "confirmed":
        return {"text": "Placar final combinado: %d x %d" % found["score"], "url": url, "pending": False}
    if not mine:
        return None
    # Pendente: um botão na linha de botões do card - action = o rótulo dele.
    if found["score_status"] == "reported" and found["reported_by"] == me:
        text, action = "Placar final informado: falta o adversário confirmar", "wait"
    elif found["score_status"] == "reported":
        text, action = "O adversário informou o placar final: confirme ou não aceite", "confirm"
    else:
        text, action = "Registrar o placar final da partida interrompida", "report"
    return {"text": text, "url": url, "pending": True, "action": action}


# --- Excluir o card de uma partida interrompida ----------------------------------
#
# Partida que parou logo (conexão ruim, desistiram): cada jogador clica em
# "Excluir" no card (live_match_deletions); o primeiro avisa os outros por
# e-mail (notify.live_card_deleted) e, com todos, o card sai do site (deleted_at,
# hidden) e a partida não vale mais nada. Os que o jogador ainda pode excluir
# ficam em Meus jogos e no número do menu (deletable_cards).

DELETED_OUTCOME = "excluída pelos jogadores"
DELETED_NOTE = ("Os jogadores excluíram o card da partida interrompida no Ao vivo (nº %d): o placar de quando "
                "ela parou foi retirado - o jogo volta a ficar sem placar.")


def _card_players(db, match):
    """[(id, nome)] das contas dos jogadores da partida, na ordem da sala; None
    se algum nick não tem conta (então ninguém exclui)."""
    people = []
    for nick in json.loads(match["players_json"] or "[]"):
        row = db.execute("SELECT id, username FROM players WHERE username = ? COLLATE NOCASE", (nick,)).fetchone()
        if row is None:
            return None
        if all(row["id"] != pid for pid, _ in people):
            people.append((row["id"], row["username"]))
    return people


def _pending_score(db, match):
    """O placar de quando a partida parou, ainda sem confirmação, é o do jogo de
    campeonato dela? (Excluindo o card, ele é retirado, e quem saiu não perde
    mais o triplo de XP.) A interrompida (um confirma) ou a abandonada pelo
    menu do jogo (quit_nick: os dois confirmam, ou o prazo)."""
    if not match["tournament_match_id"] or not (match["game_report"] or "").startswith("reportado"):
        return False
    game = db.execute("SELECT status, interrupted, reported_by_entry_id FROM tournament_matches WHERE id = ?",
                      (match["tournament_match_id"],)).fetchone()
    return bool(game and game["status"] == "reported" and (game["interrupted"] or match["quit_nick"])
                and not game["reported_by_entry_id"])


def undeletable(db, match):
    """Por que o card não pode ser excluído pelos jogadores (o texto), ou None
    se pode: só o de uma partida interrompida (não de teste, com todos
    logados) que não vale nada - não de amistoso (as partidas dele fazem o
    placar do amistoso), partida livre sem o placar final combinado e, no
    jogo de campeonato, sem placar valendo por ela (o de quando parou ainda
    sem confirmação sai junto: _pending_score)."""
    if match["status"] != "abandoned" or match["is_test"] or not match["verified"] or match["deleted_at"]:
        return "Só o card de uma partida interrompida pode ser excluído."
    if match["friendly_id"]:
        return "O card de um jogo de amistoso não pode ser excluído: ele faz parte do placar do amistoso."
    if match["tournament_match_id"]:
        if (match["game_report"] or "").startswith("reportado") and not _pending_score(db, match):
            game = db.execute("SELECT status FROM tournament_matches WHERE id = ?",
                              (match["tournament_match_id"],)).fetchone()
            if game and game["status"] != "scheduled":
                return "O placar desta partida já vale no jogo do campeonato: o card não pode ser excluído."
    else:
        score = db.execute("SELECT status FROM free_match_scores WHERE live_match_id = ?", (match["id"],)).fetchone()
        if score and score["status"] == "confirmed":
            return "O placar final desta partida já foi combinado: o card não pode ser excluído."
    if not _card_players(db, match):
        return "Só dá para excluir o card quando todos os jogadores da partida têm conta no WE Camp."
    return None


def deletion_requests(db, live_id):
    """Ids de quem já excluiu o card."""
    return {row["player_id"] for row in db.execute(
        "SELECT player_id FROM live_match_deletions WHERE live_match_id = ?", (live_id,))}


def _names_text(names):
    names = list(names)
    return " e ".join([", ".join(names[:-1]), names[-1]]) if len(names) > 1 else (names[0] if names else "")


def _deleted_by(db, match):
    """Os nomes de quem já excluiu o card da partida interrompida, enquanto
    falta alguém (o selo "tassio excluiu" embaixo do "Interrompido")."""
    if match["status"] != "abandoned" or match["deleted_at"]:
        return []
    return [row["username"] for row in db.execute(
        "SELECT p.username FROM live_match_deletions d JOIN players p ON p.id = d.player_id "
        "WHERE d.live_match_id = ? ORDER BY d.created_at, p.username COLLATE NOCASE", (match["id"],))]


def _deletion(db, match):
    """O "Excluir" no card para quem está logado e jogou a partida
    (undeletable): state "pending" (ainda não excluiu) ou "done" (já excluiu,
    falta outro); by/waiting = os nomes de quem já excluiu e de quem falta;
    score = o placar de quando parou que sai do jogo de campeonato (texto) ou
    None; free = há placar final proposto (sai junto). None: nada a mostrar."""
    me = session.get("player_id")
    if not me or match["status"] != "abandoned" or match["deleted_at"]:
        return None
    people = _card_players(db, match)
    if not people or all(pid != me for pid, _ in people) or undeletable(db, match):
        return None
    done = deletion_requests(db, match["id"])
    score = quitter = None
    if _pending_score(db, match):
        score = "%d x %d" % counted_goals(db, match)
        # Quem saiu (pela queda ou pelo menu do jogo) deixa de perder o triplo de XP.
        row = db.execute("SELECT p.username FROM tournament_matches m JOIN players p ON p.id = m.quitter_id "
                         "WHERE m.id = ?", (match["tournament_match_id"],)).fetchone()
        quitter = row["username"] if row else None
    free_score = None if match["tournament_match_id"] else db.execute(
        "SELECT 1 FROM free_match_scores WHERE live_match_id = ?", (match["id"],)).fetchone()
    return {"state": "done" if me in done else "pending",
            "by": [name for pid, name in people if pid in done and pid != me],
            "waiting": _names_text(name for pid, name in people if pid not in done and pid != me),
            "url": url_for("live.delete_card", live_id=match["id"]), "score": score, "quitter": quitter,
            "free": bool(free_score)}


def deletable_cards(db, player_id):
    """As partidas interrompidas cujo card o jogador ainda pode excluir (sem o
    pedido dele), da mais recente: Meus jogos e o número do menu. A partida
    livre com o placar final sendo combinado (free.py: informado ou não
    aceito) fica de fora - ela já está lá pelo placar; o card ainda exclui."""
    from .listing import like
    row = db.execute("SELECT username FROM players WHERE id = ?", (player_id,)).fetchone()
    if row is None:
        return []
    found = []
    for match in db.execute(
            "SELECT * FROM live_matches m WHERE m.status = 'abandoned' AND m.is_test = 0 AND m.verified = 1 "
            "AND m.deleted_at IS NULL AND m.friendly_id IS NULL AND m.players_json LIKE ? ESCAPE '\\' "
            "AND NOT EXISTS (SELECT 1 FROM live_match_deletions d WHERE d.live_match_id = m.id AND d.player_id = ?) "
            "AND NOT EXISTS (SELECT 1 FROM free_match_scores s WHERE s.live_match_id = m.id) "
            "ORDER BY m.started_at DESC, m.id DESC", (like('"%s"' % row["username"]), player_id)).fetchall():
        people = _card_players(db, match)
        if people and any(pid == player_id for pid, _ in people) and not undeletable(db, match):
            found.append(match)
    return found


def _delete_card(db, match):
    """Todos os jogadores excluíram: o card sai do site e a partida não vale
    mais - o placar de quando parou sai do jogo de campeonato (sem
    confirmação: _pending_score) e a partida livre some do perfil (free.py)."""
    from .tournament import reports
    if _pending_score(db, match):
        reports.withdraw_game_report(db, match["tournament_match_id"], DELETED_NOTE % match["id"])
    db.execute("UPDATE live_matches SET deleted_at = ?, hidden = 1, game_report = ? WHERE id = ?",
               (now(), DELETED_OUTCOME, match["id"]))


def _local_day(value, end=False):
    """AAAA-MM-DD (dia em São Paulo) -> início do dia (ou do dia seguinte) em UTC ISO."""
    from .timeutil import LOCAL_TZ
    try:
        day = datetime.strptime(value, "%Y-%m-%d")
    except (TypeError, ValueError):
        return None
    moment = day.replace(tzinfo=LOCAL_TZ) + (timedelta(days=1) if end else timedelta())
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


# Amistosos que valem para o Ranking: o "Rankeado" do convite enquanto em
# aberto; depois de confirmado, o que valeu de fato (friendly.py).
_RANKED_FRIENDLIES = ("SELECT id FROM friendly_matches "
                      "WHERE (CASE WHEN status = 'confirmed' THEN ranked ELSE ranked_requested END) = 1")
# O filtro "Campeonato" nas opções fixas (stats.KIND_FILTERS): os três cards do perfil.
_KIND_WHERE = {
    "ranked": f"(m.tournament_match_id IS NOT NULL OR m.friendly_id IN ({_RANKED_FRIENDLIES}))",
    "friendly": ("(m.tournament_match_id IS NULL AND m.friendly_id IS NOT NULL "
                 f"AND m.friendly_id NOT IN ({_RANKED_FRIENDLIES}))"),
    "free": "(m.tournament_match_id IS NULL AND m.friendly_id IS NULL)",
}
# Campeonatos com partidas no Ao vivo (as sugestões do filtro "Campeonato").
_LIVE_TOURNAMENTS = (
    "SELECT t.id, t.name FROM tournaments t WHERE t.id IN ("
    "SELECT s.tournament_id FROM live_matches m JOIN tournament_matches tm ON tm.id = m.tournament_match_id "
    "JOIN tournament_stages s ON s.id = tm.stage_id) ORDER BY t.name COLLATE NOCASE")


def _plain(value):
    from unicodedata import normalize
    return " ".join(normalize("NFKD", value or "").encode("ascii", "ignore").decode().casefold().split())


def tournaments_named(db, text):
    """Campeonatos com partidas no Ao vivo pelo nome digitado no filtro: o nome
    exato (sem acento/maiúscula) ou, sem ele, os que contêm o texto."""
    rows = db.execute(_LIVE_TOURNAMENTS).fetchall()
    typed = _plain(text)
    exact = [row["id"] for row in rows if _plain(row["name"]) == typed]
    return exact or [row["id"] for row in rows if typed in _plain(row["name"])]


# Filtro "ISO" do Ao vivo: a ISO de cada partida como o card a identifica
# (_profile, _catalog_iso) - a do cadastro de amistosos ou a de um campeonato.
NO_ISO = "Sem ISO"
# O nome do arquivo da partida no SQL (_file_name): a sala sem o "PCSX ReARMed: ".
_ROOM_FILE = "(CASE WHEN m.room LIKE 'PCSX ReARMed:%' THEN ltrim(substr(m.room, 14)) ELSE m.room END)"
# As ISOs que valem: as ativas do cadastro e as enviadas nos campeonatos (não cancelados).
_CATALOG_ISO_IDS = "SELECT id FROM catalog_isos WHERE is_active = 1"
_TOURNAMENT_ISO_IDS = ("SELECT i.tournament_id FROM tournament_isos i JOIN tournaments t ON t.id = i.tournament_id "
                       "WHERE t.status != 'cancelled'")
# A partida tem o CRC32:TAMANHO de alguma ISO cadastrada (ou ligada a uma no perfil
# da ISO): sem isso, o card cai no nome do arquivo.
_KNOWN_CONTENT = (
    "m.content_id COLLATE NOCASE IN (SELECT content_id FROM catalog_isos WHERE is_active = 1 "
    "AND COALESCE(content_id, '') != '' UNION SELECT content_id FROM tournament_isos "
    f"WHERE tournament_id IN ({_TOURNAMENT_ISO_IDS}) AND COALESCE(content_id, '') != '' "
    "UNION SELECT content_id FROM iso_profiles WHERE catalog_iso_id IS NOT NULL OR tournament_id IS NOT NULL)")


def _iso_where(catalog_in=None, tournament_in=None):
    """SQL de "a partida m foi jogada com uma destas ISOs": catalog_in e
    tournament_in vão no IN (...) - ids do cadastro e de campeonatos com ISO
    (só números) ou uma subconsulta; None = nenhuma. Vale a ISO escolhida no
    amistoso, o jogo do campeonato, o perfil da ISO (admin/aprendido), a mesma
    ISO (CRC32:TAMANHO) ou, sem o CRC32 de nenhuma ISO cadastrada, o mesmo
    nome de arquivo. Sempre 0 ou 1, nunca NULL (o "Sem ISO" é o NOT dela)."""
    parts, files = [], []
    if catalog_in:
        catalog = f"SELECT id FROM catalog_isos WHERE is_active = 1 AND id IN ({catalog_in})"
        parts += [f"m.friendly_id IN (SELECT id FROM friendly_matches WHERE iso_catalog_id IN ({catalog}))",
                  f"m.content_id COLLATE NOCASE IN (SELECT content_id FROM iso_profiles WHERE catalog_iso_id IN ({catalog}))",
                  f"m.content_id COLLATE NOCASE IN (SELECT content_id FROM catalog_isos WHERE id IN ({catalog}) "
                  "AND COALESCE(content_id, '') != '')"]
        files.append(f"SELECT original_filename FROM catalog_isos WHERE id IN ({catalog}) "
                     "AND COALESCE(original_filename, '') != ''")
    if tournament_in:
        tournaments = f"SELECT tournament_id FROM tournament_isos WHERE tournament_id IN ({tournament_in}) " \
                      f"AND tournament_id IN ({_TOURNAMENT_ISO_IDS})"
        parts += ["m.tournament_match_id IN (SELECT tm.id FROM tournament_matches tm JOIN tournament_stages ts "
                  f"ON ts.id = tm.stage_id WHERE ts.tournament_id IN ({tournaments}))",
                  f"m.friendly_id IN (SELECT id FROM friendly_matches WHERE iso_tournament_id IN ({tournaments}))",
                  f"m.content_id COLLATE NOCASE IN (SELECT content_id FROM iso_profiles WHERE tournament_id IN ({tournaments}))",
                  f"m.content_id COLLATE NOCASE IN (SELECT content_id FROM tournament_isos "
                  f"WHERE tournament_id IN ({tournaments}) AND COALESCE(content_id, '') != '')"]
        files.append(f"SELECT original_filename FROM tournament_isos WHERE tournament_id IN ({tournaments}) "
                     "AND COALESCE(original_filename, '') != ''")
    if files:
        parts.append(f"(NOT {_KNOWN_CONTENT} AND {_ROOM_FILE} COLLATE NOCASE IN ({' UNION '.join(files)}))")
    return "COALESCE(%s, 0)" % " OR ".join(parts) if parts else "0"


def _isos(db):
    """As ISOs que o filtro conhece: [(nome, "c" do cadastro / "t" do campeonato, id)]."""
    rows = db.execute("SELECT id, name FROM catalog_isos WHERE is_active = 1").fetchall()
    result = [(row["name"], "c", row["id"]) for row in rows]
    rows = db.execute(f"SELECT id, name FROM tournaments WHERE id IN ({_TOURNAMENT_ISO_IDS})").fetchall()
    return result + [(row["name"], "t", row["id"]) for row in rows]


def iso_options(db):
    """Sugestões do filtro "ISO": as ISOs do cadastro de amistosos e as dos
    campeonatos (o nome do campeonato) com partidas no Ao vivo, por nome."""
    visible = "m.verified = 1" + ("" if _is_admin() else " AND m.is_test = 0 AND m.hidden = 0")
    names = set()
    for name, kind, iso_id in _isos(db):
        where = _iso_where(**{"catalog_in" if kind == "c" else "tournament_in": str(int(iso_id))})
        if name not in names and db.execute(f"SELECT 1 FROM live_matches m WHERE {visible} AND {where} LIMIT 1").fetchone():
            names.add(name)
    return sorted(names, key=_plain)


def iso_filter(db, text):
    """(SQL, parâmetros) do filtro "ISO" pelo texto do campo: "Sem ISO" (as
    partidas sem nenhuma ISO cadastrada - o card só com o nome do arquivo), o
    nome exato de uma ISO (sem acento/maiúscula) ou, sem ele, as ISOs que
    contêm o texto e as partidas com ele no nome do arquivo (o rodapé do card)."""
    typed = _plain(text)
    if typed == _plain(NO_ISO):
        return f"NOT {_iso_where(_CATALOG_ISO_IDS, _TOURNAMENT_ISO_IDS)}", []
    isos = _isos(db)
    chosen = [(kind, iso_id) for name, kind, iso_id in isos if _plain(name) == typed]
    partial = not chosen
    if partial:
        chosen = [(kind, iso_id) for name, kind, iso_id in isos if typed in _plain(name)]
    ids = {kind: ",".join(str(int(i)) for k, i in chosen if k == kind) or None for kind in ("c", "t")}
    where = _iso_where(ids["c"], ids["t"])
    if not partial:
        return where, []
    from .listing import like
    return f"({where} OR {_ROOM_FILE} LIKE ? ESCAPE '\\')", [like(text)]


def list_cards(db, tournament_id=None, kind=None, tournament_query="", only_live=False, recent_only=False, player="",
               date_from="", date_to="", match_id=None, iso_query="", interrupted=False, limit=CARDS_LIMIT,
               count=False, player2="", pickable=False, iso_sql=None, unsent=False):
    """As últimas partidas (ao vivo primeiro), com os filtros da página:
    tournament_id = os jogos daquele campeonato (o link "Ao vivo" da tabela);
    kind = Rankeado, Amistoso ou Partida livre (_KIND_WHERE); tournament_query =
    o nome digitado de um campeonato (tournaments_named); match_id = só aquela
    partida (o placar ao lado do time na tabela do campeonato); iso_query = o
    texto do filtro "ISO" (iso_filter); interrupted = só as interrompidas (a
    caixa "Partidas interrompidas"); player2 = um segundo jogador, que também
    jogou a partida (o "Jogador 2": as partidas entre os dois, em qualquer
    lado); pickable = só as que o organizador pode escolher para um jogo de
    campeonato (_PICKABLE - o "Selecionar placar"); iso_sql = o SQL de uma ISO
    (_iso_where - a do campeonato, tournament_iso_where); unsent = só as que
    deram erro no envio a alguma rede social (social.unsent_where)."""
    reap(db)
    where, params = ["m.verified = 1"], []  # só com os dois jogadores logados (refresh)
    if only_live:
        where.append("m.status = 'live'")
    elif recent_only:
        where.append("(m.status = 'live' OR m.finished_at >= ?)")
        params.append(_ago(RECENT))
    if not _is_admin():
        where.append("m.is_test = 0")
        where.append("m.hidden = 0")  # card ocultado pelo administrador (hide)
    ids = [tournament_id] if tournament_id else (tournaments_named(db, tournament_query) if tournament_query else None)
    if ids is not None:
        marks = ",".join("?" * len(ids)) or "NULL"  # nenhum campeonato com esse nome: nada
        where.append("m.tournament_match_id IN (SELECT tm.id FROM tournament_matches tm JOIN tournament_stages ts "
                     f"ON ts.id = tm.stage_id WHERE ts.tournament_id IN ({marks}))")
        params.extend(ids)
    elif kind in _KIND_WHERE:
        where.append(_KIND_WHERE[kind])
    if match_id:
        where.append("m.id = ?")
        params.append(match_id)
    if iso_query:
        sql, values = iso_filter(db, iso_query)
        where.append(sql)
        params.extend(values)
    if interrupted:
        where.append("m.status = 'abandoned'")
    if unsent:
        from .social import unsent_where
        sql, values = unsent_where()
        where.append(sql)
        params.extend(values)
    if pickable:
        where.append(_PICKABLE)
    if iso_sql:
        where.append(iso_sql)
    for nick in (player, player2):
        if not nick:
            continue
        # O nick de uma conta (o que a sugestão do campo preenche): só as
        # partidas dele ("TIERES" não traz as do TIERES_ART); um pedaço do
        # nick procura em todos. "_" e "%" valem como letras (listing.like).
        from .listing import like
        exact = db.execute("SELECT 1 FROM players WHERE username = ? COLLATE NOCASE", (nick,)).fetchone()
        where.append("m.players_json LIKE ? ESCAPE '\\'")
        params.append(like('"%s"' % nick if exact else nick))
    start, end = _local_day(date_from), _local_day(date_to, end=True)
    if start:
        where.append("m.started_at >= ?")
        params.append(start)
    if end:
        where.append("m.started_at < ?")
        params.append(end)
    where_sql = "WHERE " + " AND ".join(where) if where else ""
    if count:
        return db.execute("SELECT COUNT(*) FROM live_matches m " + where_sql, params).fetchone()[0]
    # A que está "Reconectando" em primeiro, depois as ao vivo e as mais novas.
    rows = db.execute(
        "SELECT m.* FROM live_matches m %s ORDER BY (m.status = 'live' AND m.reconnecting_at IS NOT NULL) DESC, "
        "m.status = 'live' DESC, m.started_at DESC LIMIT ?" % where_sql, (*params, limit)).fetchall()
    return [card(db, row) for row in rows]


_TOURNAMENT_LIVE_SQL = (
    "SELECT m.*, tm.group_id, tm.stage_id AS tm_stage_id, tm.home_entry_id, tm.away_entry_id, hp.username AS home_nick, "
    "ap.username AS away_nick, hp2.username AS home_nick2, ap2.username AS away_nick2, s.tournament_id FROM live_matches m "
    "JOIN tournament_matches tm ON tm.id = m.tournament_match_id JOIN tournament_stages s ON s.id = tm.stage_id "
    "JOIN tournament_entries he ON he.id = tm.home_entry_id JOIN players hp ON hp.id = he.player_id "
    "JOIN tournament_entries ae ON ae.id = tm.away_entry_id JOIN players ap ON ap.id = ae.player_id "
    # Campeonato de duplas: o 2º jogador de cada equipe; mata-mata da dupla do grupo: o mate_id do jogo
    # (NULL no individual).
    "LEFT JOIN players hp2 ON hp2.id = COALESCE(he.partner_id, tm.home_mate_id) "
    "LEFT JOIN players ap2 ON ap2.id = COALESCE(ae.partner_id, tm.away_mate_id) ")


def _home_side(row):
    """(lado do mandante, do visitante) - 0 LOCAL, 1 VISITA - pelo que cada
    um controla no jogo, ou None."""
    sides = [{nick.casefold() for nick in json.loads(row[key] or "[]")}
             for key in ("local_players_json", "visita_players_json")]
    home = next((i for i in (0, 1) if row["home_nick"].casefold() in sides[i]), None)
    away = next((i for i in (0, 1) if row["away_nick"].casefold() in sides[i]), None)
    if home is None or away is None or home == away:
        return None
    return home, away


def _home_away(row, goals):
    """(gols do mandante, do visitante) do jogo de campeonato a partir dos gols
    (LOCAL, VISITA) do jogo e de quem controla cada lado, ou None."""
    sides = _home_side(row)
    return (goals[sides[0]], goals[sides[1]]) if sides else None


def tournament_live(db, tournament_id):
    """Jogos do campeonato rolando agora (com sinal), para a tabela: os grupos
    com jogo ao vivo, por inscrição o placar do ponto de vista do time ("1-0",
    ganhando/perdendo/empatando, link para a partida no Ao vivo) e, por jogo,
    o placar (mandante, visitante) que a tabela soma como não confirmado e o
    link da partida no Ao vivo (aba Jogos).
    As simulações só aparecem para o admin, como nos cards."""
    rows = db.execute(
        _TOURNAMENT_LIVE_SQL + "WHERE s.tournament_id = ? AND m.status = 'live' AND m.waiting = 0 AND m.verified = 1 "
        "AND m.updated_at >= ?"
        + ("" if _is_admin() else " AND m.is_test = 0 AND m.hidden = 0"), (tournament_id, _ago(STALE))).fetchall()
    groups, entries, matches, match_urls, live_ids = set(), {}, {}, {}, {}
    for row in rows:
        score = _home_away(row, counted_goals(db, row))
        if score is None:
            continue
        matches[row["tournament_match_id"]] = score
        link = url_for("live.index", partida=row["id"])
        match_urls[row["tournament_match_id"]] = link
        live_ids[row["tournament_match_id"]] = row["id"]
        for entry, mine, theirs in ((row["home_entry_id"], score[0], score[1]), (row["away_entry_id"], score[1], score[0])):
            entries[entry] = {"score": "%d-%d" % (mine, theirs), "url": link,
                              "result": "win" if mine > theirs else "loss" if mine < theirs else "draw"}
        # Os grupos dos dois lados (o jogo pode ser entre grupos: confronto entre outros grupos ou entre todos).
        groups.update(r[0] for r in db.execute(
            "SELECT gm.group_id FROM tournament_group_members gm JOIN tournament_groups g ON g.id = gm.group_id "
            "WHERE g.stage_id = ? AND gm.entry_id IN (?, ?)",
            (row["tm_stage_id"], row["home_entry_id"], row["away_entry_id"])))
    return {"groups": groups, "entries": entries, "matches": matches, "match_urls": match_urls, "live_ids": live_ids}


# --- "Selecionar placar" (Gerenciar e página do jogo) --------------------------
#
# O jogo de campeonato jogado sem a ligação automática (detect_context) - por
# exemplo, antes de o organizador sortear o campeonato: a partida ficou como
# "Partida livre". O organizador escolhe o card dela e o placar vira o
# resultado do jogo, como se ele o tivesse lançado (reports.resolve); o card
# passa a ser do jogo (artilharia, cartões, página do jogo).

# Os cards que podem ser escolhidos: partida livre (sem campeonato e sem
# amistoso - as do amistoso já fazem o placar dele) que já terminou ou parou,
# com todos logados, que não é simulação nem foi excluída ou descartada.
_PICKABLE = ("(m.status != 'live' AND m.is_test = 0 AND m.verified = 1 AND m.deleted_at IS NULL "
             "AND m.tournament_match_id IS NULL AND m.friendly_id IS NULL)")
PICKED_NOTE = "Placar do card nº %d do Ao vivo, escolhido pelo organizador."
# (Começa com "reportado": o card vale no jogo - não volta pelo Reconectar nem é excluído pelos jogadores.)
PICKED_OUTCOME = "reportado: card escolhido pelo organizador"


def picked_score(db, row, ninety=False):
    """(gols do mandante, do visitante, pênaltis do mandante, do visitante) que
    o card `row` (com home_nick e away_nick do jogo) dá ao jogo de campeonato,
    ou None se os dois do jogo não estão um de cada lado dele. Na partida
    interrompida com o placar final combinado pelos dois (free.py), vale ele;
    os pênaltis, só da partida que terminou. ninety: o jogo não é o desempate
    do mata-mata - vale o placar dos 90 minutos, sem pênaltis (counted_goals)."""
    sides = _home_side(row)
    if sides is None:
        return None
    goals = counted_goals(db, row, ninety=ninety)
    if row["status"] == "abandoned":
        agreed = db.execute("SELECT local_goals, visita_goals FROM free_match_scores WHERE live_match_id = ? "
                            "AND status = 'confirmed'", (row["id"],)).fetchone()
        if agreed is not None:
            goals = (agreed["local_goals"], agreed["visita_goals"])
    pens = () if ninety else _match_state(row).get("pens") or ()
    pens = (pens[sides[0]], pens[sides[1]]) if row["status"] == "finished" and len(pens) == 2 else (None, None)
    return (goals[sides[0]], goals[sides[1]], *pens)


def tournament_iso_where(db, tournament_id):
    """SQL de "a partida m foi jogada com a ISO do campeonato" (_iso_where): a
    ISO dele e, se ela foi escolhida na lista, a de origem (do cadastro de
    amistosos ou de outro campeonato). None: campeonato sem ISO."""
    row = db.execute("SELECT * FROM tournament_isos WHERE tournament_id = ?", (tournament_id,)).fetchone()
    if row is None:
        return None
    tournaments, catalog = [str(int(tournament_id))], None
    kind, _, raw = ((row["source"] if "source" in row.keys() else None) or "").partition(":")
    if raw.isdigit():
        if kind == "c":
            catalog = raw
        elif kind == "t":
            tournaments.append(raw)
    return _iso_where(catalog, ",".join(tournaments))


def pick_cards(db, tournament_id, home_nick, away_nick, limit=CARDS_LIMIT, ninety=False):
    """Os cards que o organizador pode escolher para o jogo entre home_nick e
    away_nick (_PICKABLE): as partidas entre os dois (em qualquer lado) com a
    ISO do campeonato (sem ISO, qualquer uma), e o placar que cada uma dá ao
    jogo: (cards, {id do card: picked_score ou None}). ninety: o jogo não é o
    desempate do mata-mata (picked_score)."""
    cards = list_cards(db, player=home_nick, player2=away_nick, pickable=True,
                       iso_sql=tournament_iso_where(db, tournament_id), limit=limit)
    scores = {}
    for c in cards:
        row = db.execute("SELECT * FROM live_matches WHERE id = ?", (c["id"],)).fetchone()
        scores[c["id"]] = picked_score(db, dict(row, home_nick=home_nick, away_nick=away_nick), ninety=ninety)
    return cards, scores


def pick_card(db, tournament, match_id, live_id, user_id=None, entry=None):
    """O organizador escolheu o card `live_id` para o jogo `match_id`: o card
    passa a ser do jogo e o placar dele vira o resultado (reports.resolve, com
    o W$ e o mata-mata). No campeonato com um time diferente a cada rodada,
    os times que cada um usou vão para o jogo; com a ISO do campeonato, o card
    ensina os times e o campeonato da ISO, como na ligação automática.
    Devolve o placar; TournamentError se o card ou o jogo não servem."""
    from .tournament import reports, store
    from .tournament.store import TournamentError
    row = db.execute("SELECT * FROM live_matches m WHERE m.id = ? AND %s%s" % (
        _PICKABLE, "" if _is_admin() else " AND m.hidden = 0"), (live_id,)).fetchone()
    if row is None:
        raise TournamentError("Este card não pode ser escolhido: só o de uma partida livre que já terminou "
                              "(sem campeonato nem amistoso).")
    game = db.execute(
        "SELECT m.id, m.decider, s.tournament_id, hp.username AS home_nick, ap.username AS away_nick "
        "FROM tournament_matches m JOIN tournament_stages s ON s.id = m.stage_id "
        "JOIN tournament_entries he ON he.id = m.home_entry_id JOIN players hp ON hp.id = he.player_id "
        "JOIN tournament_entries ae ON ae.id = m.away_entry_id JOIN players ap ON ap.id = ae.player_id "
        "WHERE m.id = ?", (match_id,)).fetchone()
    if game is None or game["tournament_id"] != tournament["id"]:
        raise TournamentError("Jogo não encontrado.")
    score = picked_score(db, dict(row, home_nick=game["home_nick"], away_nick=game["away_nick"]),
                         ninety=not game["decider"])
    if score is None:
        raise TournamentError("%s e %s precisam estar um de cada lado no card escolhido."
                              % (game["home_nick"], game["away_nick"]))
    db.execute("UPDATE live_matches SET tournament_match_id = ?, game_report = ? WHERE id = ?",
               (match_id, PICKED_OUTCOME, live_id))
    reports.resolve(db, tournament, match_id, score, user_id=user_id, entry=entry, comment=PICKED_NOTE % live_id)
    # Um time diferente a cada rodada / dupla do grupo: o time de cada lado, lido do jogo.
    if store.picks_team(tournament, db.execute("SELECT * FROM tournament_matches WHERE id = ?", (match_id,)).fetchone()):
        linked = db.execute(_TOURNAMENT_LIVE_SQL + "WHERE m.id = ?", (live_id,)).fetchone()
        store.set_match_teams(db, tournament, match_id, *_game_teams(db, linked))
    # A ISO do campeonato (ou ele sem ISO identificada), como em detect_context.
    if db.execute("SELECT 1 FROM tournaments t LEFT JOIN tournament_isos ti ON ti.tournament_id = t.id WHERE t.id = ? "
                  "AND (ti.content_id IS NULL OR ti.content_id = ? COLLATE NOCASE OR t.id IN "
                  "(SELECT tournament_id FROM iso_profiles WHERE content_id = ? COLLATE NOCASE))",
                  (tournament["id"], row["content_id"], row["content_id"])).fetchone():
        learn_slots(db, live_id)
    return score


def linked_cards(db, match_ids):
    """{jogo de campeonato: endereço do card dele no Ao vivo} - o "Ver placar"
    do Gerenciar e da página do jogo: o card rolando agora ou o mais recente.
    Simulações, excluídos e descartados nunca; o ocultado pelo administrador,
    só para ele."""
    ids = [int(i) for i in match_ids]
    if not ids:
        return {}
    rows = db.execute(
        "SELECT id, tournament_match_id FROM live_matches WHERE tournament_match_id IN (%s) AND is_test = 0 "
        "AND verified = 1 AND deleted_at IS NULL%s ORDER BY status = 'live', started_at, id"
        % (",".join("?" * len(ids)), "" if _is_admin() else " AND hidden = 0"), ids).fetchall()
    # Em ordem: o último de cada jogo (a partida rolando, ou a mais recente) fica.
    return {row["tournament_match_id"]: url_for("live.index", partida=row["id"]) for row in rows}


# O desempate do mata-mata (tournament_matches.decider) jogado como o campeonato
# pede (formats.TIEBREAKS): o RetroArch TIERES manda as opções do jogo no estado
# ("settings": Prorrogação 1, Gol de ouro 2, Pênaltis 4) e "mode": "pk" na partida
# do modo Pênaltis. Fork sem elas: não confere.
WRONG_SETTINGS_PREFIX = "Não valeu para o desempate: "


def _mismatch(state, kind, want=None):
    """Por que a partida não vale como foi jogada, ou None: kind = o que ela
    devia ser - 'pk' (o desempate por pênaltis: o modo Pênaltis do jogo),
    'match' (o desempate numa nova partida com as opções `want`) ou None (um
    jogo normal: o modo Pênaltis não vale). Fork sem as opções: não confere."""
    from .tournament import formats
    if "settings" not in state and "mode" not in state:
        return None
    pk_game = state.get("mode") == "pk"
    if kind == "pk":
        return None if pk_game else "o desempate é só de pênaltis (no jogo, a opção Pênaltis), e a partida foi normal"
    if pk_game:
        return ("a partida foi no modo Pênaltis, e o desempate é uma nova partida" if kind
                else "a partida foi no modo Pênaltis, que só vale para o desempate por pênaltis")
    if not kind or "settings" not in state:
        return None
    got = int(state.get("settings") or 0) & 7
    if got != want:
        return "jogado com %s; o desempate pede %s" % (formats.settings_text(got), formats.settings_text(want))
    return None


def _decider_mismatch(db, match):
    """Por que a partida (ligada a um jogo de campeonato ou a um amistoso com
    regra do desempate) não vale como foi jogada, ou None: o desempate com
    outras opções do jogo ou fora do modo Pênaltis pedido, ou a partida do
    modo Pênaltis num jogo que não é o desempate por pênaltis."""
    from .tournament import store
    state = _match_state(match)
    if "settings" not in state and "mode" not in state:
        return None
    if match["friendly_id"] and not match["tournament_match_id"]:
        return _friendly_mismatch(db, match)
    if not match["tournament_match_id"]:
        return None
    game = db.execute("SELECT decider, stage_id FROM tournament_matches WHERE id = ?",
                      (match["tournament_match_id"],)).fetchone()
    if game is None:
        return None
    want = store.stage_tiebreak(db, game["stage_id"])["settings"] if game["decider"] == "match" else None
    return _mismatch(state, game["decider"], want)


def _screen_text(text):
    """O texto sem acentos: a tela do jogo e a janela do Kaillera."""
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")


def _screen_how(choice, whose):
    """As linhas do aviso na tela com o que jogar agora (a regra `choice`, formats.TIEBREAKS)."""
    from .tournament import formats
    if choice["pk"]:
        return ["Pela regra %s, voltem ao menu e iniciem a disputa de penaltis:" % whose,
                "a 2a opcao da partida (Penaltis / Penales / Penalti)."]
    return ["Pela regra %s, voltem ao menu e iniciem uma nova partida com:" % whose,
            formats.settings_text(choice["settings"]) + "."]


def _friendly_screen_notice(db, match):
    """O aviso na tela do fim da partida do amistoso com regra do desempate
    (tie_screen_notice): a soma empatada sem vencedor ou o desempate que não
    valeu - o que jogar agora. [] sem aviso."""
    context = _friendly_context(db, match, through=True)
    if context is None:
        return []
    f, choice, plan = context
    how = _screen_how(choice, "do amistoso")
    wrong = plan["notes"].get(match["id"], "")
    if wrong.startswith(WRONG_SETTINGS_PREFIX):
        before = _friendly_context(db, match)[2]
        if before["next"]:
            return [_screen_text(line) for line in ["Este desempate NAO valeu: foi jogado de outro jeito."] + how]
        return [_screen_text("Esta partida no modo Penaltis NAO valeu: ele so vale para o desempate.")]
    if wrong:
        return [_screen_text("Esta partida NAO conta: o amistoso ja estava decidido.")]
    if not plan["next"] or match["id"] not in plan["scores"]:
        return []  # decidido, ou faltam jogos combinados
    first = "Amistoso empatado no agregado (%d x %d)" % plan["total"]
    state = _match_state(match)
    if not plan["scores"][match["id"]][3] and (
            (match["period"] or 0) >= 2 or any(extra_time_goals(state)) or state.get("pens")):
        first += " - so valem os 90 minutos"
    return [_screen_text(line) for line in [first + "."] + how]


PHASE_TEXT = {"groups": "fase de grupos", "league": "fase de liga", "swiss": "fase de liga"}


def _context_lines(db, match):
    """O que a partida vale: "Partida valida pelo campeonato X - fase de
    grupos" (mata-mata: jogo único, de ida, de volta ou o desempate) ou
    "Partida valida pelo amistoso cadastrado no portal (jogo 2 de 3)". []
    sem jogo ligado."""
    if match["tournament_match_id"]:
        game = db.execute(
            "SELECT m.decider, m.leg, m.tie_id, t.name AS tournament, s.kind, tie.legs FROM tournament_matches m "
            "JOIN tournament_stages s ON s.id = m.stage_id JOIN tournaments t ON t.id = s.tournament_id "
            "LEFT JOIN tournament_ties tie ON tie.id = m.tie_id WHERE m.id = ?",
            (match["tournament_match_id"],)).fetchone()
        if game is None:
            return []
        if game["decider"]:
            phase = "mata-mata, desempate" + (" por penaltis" if game["decider"] == "pk" else "")
        elif game["tie_id"]:
            legs, leg = game["legs"] or 1, game["leg"] or 1
            phase = "mata-mata, " + ("jogo unico" if legs == 1 else "jogo de ida" if leg == 1
                                     else "jogo de volta" if leg == legs else "jogo %d de %d" % (leg, legs))
        else:
            phase = PHASE_TEXT.get(game["kind"], "")
        head = "Partida valida pelo campeonato %s" % game["tournament"]
        line = head + (" - " + phase if phase else "")
        lines = [line] if len(line) <= 80 or not phase else [head, phase[0].upper() + phase[1:] + "."]
    elif match["friendly_id"]:
        line = "Partida valida pelo amistoso cadastrado no portal"
        context = _friendly_context(db, match)
        if context is not None:
            before = context[2]
            if before["decided"]:
                return [_screen_text("Esta partida NAO conta: o amistoso ja esta decidido.")]
            if before["next"]:
                line += " (desempate por penaltis)" if before["next"] == "pk" else " (desempate)"
            elif before["count"]:
                line += " (jogo %d de %d)" % (before["played"] + 1, before["count"])
        lines = [line]
    else:
        return []
    return [_screen_text(line) for line in lines]


def context_screen_notice(db, live_id, reporter):
    """O aviso na tela do jogo, uma vez por PC e por partida, quando ela fica
    ligada a um jogo de campeonato ou a um amistoso (detect_context - desde a
    tela de configuração da partida, depois da seleção dos times): o que ela
    vale (_context_lines). [] sem aviso (ou já dado a este PC)."""
    match = db.execute("SELECT * FROM live_matches WHERE id = ?", (live_id,)).fetchone()
    if match is None or not (match["tournament_match_id"] or match["friendly_id"]):
        return []
    row = db.execute("SELECT context_noticed FROM live_match_reports WHERE live_match_id = ? AND reporter = ?",
                     (live_id, reporter)).fetchone()
    if row is None or row["context_noticed"]:
        return []
    lines = _context_lines(db, match)
    if lines:
        db.execute("UPDATE live_match_reports SET context_noticed = 1 WHERE live_match_id = ? AND reporter = ?",
                   (live_id, reporter))
        db.commit()
    return lines


def tie_screen_notice(db, live_id):
    """O aviso na tela do jogo quando o fim desta partida (o estado final que o
    PC mandou) deixa o confronto do mata-mata empatado - a volta empatada no
    agregado, o jogo único empatado ou o desempate empatado sem vencedor: vem o
    jogo de desempate (store._sync_deciders) - ou o desempate não valeu
    (_decider_mismatch): o que os jogadores fazem agora, pela regra do
    campeonato. O DLL mostra as linhas 15 s na tela do jogo (como "WE Camp") e
    na janela da sala. Linhas sem acento, até 80 caracteres; [] sem aviso."""
    from .tournament import store
    row = db.execute(_TOURNAMENT_LIVE_SQL + "WHERE m.id = ?", (live_id,)).fetchone()
    if row is None:
        match = db.execute("SELECT * FROM live_matches WHERE id = ?", (live_id,)).fetchone()
        return _friendly_screen_notice(db, match) if match is not None and match["friendly_id"] else []
    game = db.execute("SELECT m.*, t.legs FROM tournament_matches m JOIN tournament_ties t ON t.id = m.tie_id "
                      "WHERE m.id = ?", (row["tournament_match_id"],)).fetchone()
    if game is None:
        return []
    choice = store.stage_tiebreak(db, game["stage_id"])
    how = _screen_how(choice, "do campeonato")
    if game["decider"] and _decider_mismatch(db, row):
        return [_screen_text(line) for line in ["Este desempate NAO valeu: foi jogado de outro jeito."] + how]
    goals = _home_away(row, counted_goals(db, row, ninety=not game["decider"]))
    if goals is None:
        return []
    state = _match_state(row)
    if game["decider"]:
        if game["decider"] == "pk" or goals[0] != goals[1]:
            return []
        pens = state.get("pens") or ()
        if choice["pens"] and len(pens) == 2 and pens[0] != pens[1]:
            return []
        first = "Desempate empatado (%d x %d): vai ter outro desempate." % goals
    else:
        if game["leg"] < game["legs"]:
            return []  # a ida: falta a volta
        home, away = goals
        for other in store.tie_matches(db, game["tie_id"]):
            if other["decider"] or other["id"] == game["id"]:
                continue
            result = store._effective(db, other)
            if result is None or result == "disputed":
                return []  # sem o placar da ida (ou contestado): o site decide depois
            same = other["home_entry_id"] == game["home_entry_id"]
            home += result.home_goals if same else result.away_goals
            away += result.away_goals if same else result.home_goals
        if home != away:
            return []
        first = ("Mata-mata empatado no agregado (%d x %d)" if game["legs"] > 1
                 else "Jogo do mata-mata empatado (%d x %d)") % (home, away)
        # Prorrogação/pênaltis ligados no menu do jogo: não contam (counted_goals).
        if (row["period"] or 0) >= 2 or any(extra_time_goals(state)) or state.get("pens"):
            first += " - so valem os 90 minutos"
        first += "."
    return [_screen_text(line) for line in [first] + how]


# O 2º PC manda o fim logo depois do 1º: espera isso antes de reportar.
REPORT_SETTLE = timedelta(minutes=1)
GAME_REPORT_NOTE = "Placar lido do jogo pelo RetroArch TIERES (Ao vivo nº %d)."


def report_finished(db):
    """Jogo de campeonato que terminou no RetroArch TIERES (algum PC mandou o
    fim, e os que mandaram concordam): o placar lido vira o reporte do jogo
    (tournament/reports.py report_from_game). Os jogadores confirmam ou
    contestam; sem resposta, confirma sozinho no prazo (torneios_confirmacao_horas,
    24 h, contado do fim do jogo). Simulações nunca."""
    from .tournament import notify, reports, store
    from .tournament.store import TournamentError
    rows = db.execute(_TOURNAMENT_LIVE_SQL + "WHERE m.status = 'finished' AND m.is_test = 0 AND m.verified = 1 "
                      "AND m.game_report IS NULL AND m.finished_at <= ?", (_ago(REPORT_SETTLE),)).fetchall()
    for row in rows:
        # Jogo que não é o desempate do mata-mata: o placar dos 90 minutos, sem pênaltis (ninety_only).
        ninety = ninety_only(db, row)
        finals = {(*(regulation_goals((s["teams"][0]["goals"], s["teams"][1]["goals"]), s) if ninety
                     else (s["teams"][0]["goals"], s["teams"][1]["goals"])),
                   () if ninety else tuple(s.get("pens") or ())) for s in (
            json.loads(r["state_json"]) for r in db.execute(
                "SELECT state_json FROM live_match_reports WHERE live_match_id = ? AND final = 1", (row["id"],)))}
        final_state = next(iter(finals)) if len(finals) == 1 else None
        score = _home_away(row, final_state[:2]) if final_state else None
        pens = (_home_away(row, final_state[2]) if final_state and len(final_state[2]) == 2 else None) or (None, None)
        outcome = ("sem o fim mandado pelos PCs" if not finals else "os PCs discordam do placar" if len(finals) > 1
                   else "não deu para saber quem é o mandante" if score is None else None)
        tournament = store.get_tournament(db, row["tournament_id"])
        wrong = _decider_mismatch(db, row) if outcome is None else None
        if wrong:
            # Desempate jogado de outro jeito (ou o modo Pênaltis fora do desempate): não
            # reporta e solta o jogo, para a próxima partida dos dois valer.
            outcome = WRONG_SETTINGS_PREFIX + wrong
            db.execute("UPDATE live_matches SET tournament_match_id = NULL WHERE id = ?", (row["id"],))
        if outcome is None:
            # Modo Server: quem ficou segue jogando e o PC dele manda o fim sozinho.
            outcome = _report_game(db, tournament, row, (*score, *pens), GAME_REPORT_NOTE % row["id"])
        db.execute("UPDATE live_matches SET game_report = ? WHERE id = ?", (outcome, row["id"]))
        db.commit()
        if outcome.startswith("reportado"):
            notify.score_from_game(db, tournament, row["tournament_match_id"])
    _report_abandoned(db)
    _report_friendlies(db)


# (O começo "Partida interrompida no RetroArch TIERES" marca, em db.ensure_live_columns,
# os placares de antes da coluna tournament_matches.interrupted.)
ABANDONED_NOTE = ("Partida interrompida no RetroArch TIERES (Ao vivo nº %d): o placar de quando parou vale se "
                  "um dos jogadores confirmar - até lá, dá para reconectar ou jogar de novo.")
MENU_QUIT_NOTE = "Partida abandonada pelo menu do jogo no RetroArch TIERES (Ao vivo nº %d): vale o placar de quando ela parou."


def _report_game(db, tournament, row, score, note, interrupted=False):
    """Reporta o placar lido do jogo de campeonato (reports.report_from_game)
    com quem saiu no meio dele (_game_quitter); devolve a anotação da partida.
    interrupted: o placar de quando a partida parou (sem prazo, um confirma).
    Campeonato com um time diferente a cada rodada: o time que cada um usou
    vai para o jogo (store.set_match_teams)."""
    from .tournament import reports, store
    from .tournament.store import TournamentError
    # (Campeonato de duplas: os 4 jogadores.)
    quitter = _game_quitter(db, tuple(nick for nick in (row["home_nick"], row["home_nick2"], row["away_nick"],
                                                        row["away_nick2"]) if nick), row)
    left = ("%s saiu da partida pelo menu do jogo" if row["quit_nick"] else "%s saiu no meio do jogo") % quitter
    if quitter:
        note += " %s: perde o triplo de XP se este placar valer." % left
    try:
        reports.report_from_game(db, tournament, row["tournament_match_id"], score,
                                 row["finished_at"] or row["updated_at"], note,
                                 _player_id(db, quitter) if quitter else None, interrupted)
    except TournamentError as error:
        return str(error)[:200]
    if store.picks_team(tournament, db.execute("SELECT * FROM tournament_matches WHERE id = ?",
                                               (row["tournament_match_id"],)).fetchone()):
        store.set_match_teams(db, tournament, row["tournament_match_id"], *_game_teams(db, row))
    return "reportado" + ("; " + left if quitter else "")


def _game_teams(db, row):
    """(mandante, visitante) = (nome, team_id) do time que cada um usou no jogo
    de campeonato, como o card os mostra (_team_view: o slot da ISO ou o nome
    da tela de seleção; o nome que bate com um time da base vira esse time,
    com o escudo) - para o campeonato com um time diferente a cada rodada;
    None no lado não identificado."""
    from .tournament import store
    sides = _home_side(row)
    if sides is None:
        return None, None
    states = json.loads(row["state_json"] or "{}").get("teams") or []
    nicks = (json.loads(row["local_players_json"] or "[]"), json.loads(row["visita_players_json"] or "[]"))
    teams = []
    for side in sides:
        view = _team_view(db, row, side, states[side] if side < len(states) else {}, nicks[side])
        teams.append(None if not view["known"] else (view["name"], view["team_id"]) if view["team_id"]
                     else store.match_team(db, view["name"]))
    return teams


def _report_abandoned(db):
    """Jogo de campeonato interrompido (alguém saiu ou caiu: reap, ou partida
    nova dos dois no ingest): o placar de quando parou vira o reporte do jogo,
    mas sem prazo - vale quando UM dos jogadores confirma ou o organizador
    decide (reports.report_from_game interrupted) -, e quem saiu no meio perde
    o triplo de XP se ele valer. Até ser liberado, reconectar (reopen) ou
    jogar de novo o mesmo jogo (detect_context) o retira: vale a partida nova."""
    from .tournament import notify, store
    rows = db.execute(_TOURNAMENT_LIVE_SQL + "WHERE m.status = 'abandoned' AND m.is_test = 0 AND m.verified = 1 "
                      "AND m.game_report IS NULL AND COALESCE(m.finished_at, m.updated_at) <= ?",
                      (_ago(REPORT_SETTLE),)).fetchall()
    for row in rows:
        # Abandonada pelo menu do jogo: vale o placar de quando ela parou, como
        # um jogo terminado (os dois confirmam ou o prazo) - jogar de novo não a substitui.
        newer = [] if row["quit_nick"] else db.execute(
            "SELECT status FROM live_matches WHERE tournament_match_id = ? AND is_test = 0 AND id > ?",
            (row["tournament_match_id"], row["id"])).fetchall()
        if any(n["status"] == "live" for n in newer):
            continue  # jogando de novo
        tournament = store.get_tournament(db, row["tournament_id"])
        score = _home_away(row, counted_goals(db, row))
        if newer:
            outcome = REPLAYED_OUTCOME
        elif score is None:
            outcome = "não deu para saber quem é o mandante"
        elif row["quit_nick"]:
            outcome = _report_game(db, tournament, row, (*score, None, None), MENU_QUIT_NOTE % row["id"])
        else:
            outcome = _report_game(db, tournament, row, (*score, None, None), ABANDONED_NOTE % row["id"],
                                   interrupted=True)
        db.execute("UPDATE live_matches SET game_report = ? WHERE id = ?", (outcome, row["id"]))
        db.commit()
        if outcome.startswith("reportado"):
            notify.score_from_game(db, tournament, row["tournament_match_id"])


# Sem a transmissão do Stream ao vivo para dizer que a sessão do Kaillera
# acabou, ela acaba depois disso sem um jogo novo entre os dois.
SESSION_GAP = timedelta(minutes=20)


def _session_over(db, nicks, last_finished):
    """A sessão do Kaillera em que os dois jogaram já acabou (um deles saiu)?
    A transmissão do Stream ao vivo dos dois terminou depois do último jogo,
    ou passou SESSION_GAP sem jogo novo."""
    if last_finished <= _ago(SESSION_GAP):
        return True
    for row in db.execute("SELECT player_names FROM live_sessions WHERE status = 'finished' AND ended_at >= ?",
                          (last_finished,)):
        names = {n.strip().casefold() for n in (row["player_names"] or "").split(",")}
        if all(nick.casefold() in names for nick in nicks):
            return True
    return False


def _krec_drops(path):
    """(nick, quadro) de quem saiu da partida, em ordem, no replay (.krec) da
    transmissão: registros 0x14 (ver kaillera-client tools/krec_harness/krec.py).
    O quadro é o número de registros de controles (0x12, um por quadro) antes
    dele - o mesmo "frame" que o fork manda no placar ao vivo (os dois contam
    do início do jogo no Kaillera)."""
    import struct
    try:
        data = Path(path).read_bytes()
    except OSError:
        return []
    pos, drops, frame = (400 if data[:4] == b"KRC1" else 272), [], 0
    while pos < len(data):
        kind = data[pos]
        pos += 1
        try:
            if kind == 0x12:
                (size,) = struct.unpack_from("<h", data, pos)
                if size < 0:
                    break
                pos += 2 + size
                frame += 1
            elif kind == 0x08:
                pos = data.index(b"\0", data.index(b"\0", pos) + 1) + 1
            elif kind == 0x14:
                end = data.index(b"\0", pos)
                drops.append((data[pos:end].decode("latin-1"), frame))
                pos = end + 1 + 4
            else:
                break
        except (ValueError, struct.error):
            break
    return drops


# Interrompido: a saída pode vir até um informe do fork depois do último
# (ele manda a cada mudança e pelo menos a cada 15 s), com folga.
QUIT_MARGIN_FRAMES = 1200


def _resumed_from(db, game):
    """Os replays (live_sessions.session_id) de onde o Reconectar retomou a
    partida - o escolhido (reconnect_session) e os anteriores da corrente
    (resume_of) -, só se ela foi mesmo retomada (resume_key: chegou o placar
    retomado; o Reconectar cancelado não conta). A saída que a interrompeu
    neles não é "saiu no meio do jogo": os dois voltaram e terminaram. Sem
    isso, a sessão de antes ainda aberta (o PC caiu e ela não fechou) ou
    fechada no mesmo segundo do fim punia quem reconectou."""
    if not game["resume_key"] or not game["reconnect_session"]:
        return set()
    chain, sid = set(), game["reconnect_session"]
    while sid and sid not in chain and len(chain) < 20:
        chain.add(sid)
        row = db.execute("SELECT resume_of FROM live_sessions WHERE session_id = ?", (sid,)).fetchone()
        sid = row["resume_of"] if row else None
    return chain


def _game_quitter(db, nicks, game):
    """Quem saiu deste jogo: pelo menu do jogo (quit_nick) ou da sessão do
    Kaillera no meio dele - o primeiro dos dois com saída no replay da
    transmissão do Stream ao vivo (obrigatório com 2+ logados) entre o
    pontapé inicial e o fim - o apito final (no modo Server o jogo segue no
    PC de quem ficou, que manda o fim sozinho) ou, sem fim, o último informe
    dos PCs. None sem a transmissão."""
    from flask import current_app
    wanted = {nick.casefold(): nick for nick in nicks}
    # Saiu pelo menu do jogo (o fork disse quem abriu a pausa).
    if game["quit_nick"] and game["quit_nick"].casefold() in wanted:
        return wanted[game["quit_nick"].casefold()]
    finals = [r["frame"] for r in db.execute(
        "SELECT frame FROM live_match_reports WHERE live_match_id = ? AND final = 1", (game["id"],))]
    if finals:
        until = min(finals) - 1
    else:
        last = db.execute("SELECT MAX(frame) AS frame FROM live_match_reports WHERE live_match_id = ?",
                          (game["id"],)).fetchone()["frame"] or 0
        until = last + QUIT_MARGIN_FRAMES
    healed = _resumed_from(db, game)
    for row in db.execute("SELECT session_id, player_names, stored_name FROM live_sessions WHERE started_at <= ? "
                          "AND (status = 'live' OR ended_at >= ?) ORDER BY started_at DESC",
                          (game["started_at"], game["updated_at"])):
        names = {n.strip().casefold() for n in (row["player_names"] or "").split(",")}
        if not all(nick in names for nick in wanted) or row["session_id"] in healed:
            continue
        for nick, frame in _krec_drops(Path(current_app.config["LIVE_DIR"]) / row["stored_name"]):
            if nick.casefold() in wanted and game["kickoff_frame"] <= frame <= until:
                return wanted[nick.casefold()]
        return None  # a transmissão desta sessão: ninguém saiu no meio
    return None


def _friendly_numbers(db, friendly_id):
    """{id da partida: nº do jogo no amistoso} - a ordem da lista de partidas
    (friendly_games) e da chave do XP de cada jogo (friendly_games da tabela)."""
    rows = db.execute("SELECT id FROM live_matches WHERE friendly_id = ? AND is_test = 0 AND verified = 1 "
                      "ORDER BY started_at, id", (friendly_id,)).fetchall()
    return {row["id"]: number for number, row in enumerate(rows, 1)}


def _friendly_game_scores(db, nicks, games):
    """O placar de cada partida do amistoso do ponto de vista dele: os
    terminados com o placar final de acordo nos PCs e os interrompidos com o
    de quando pararam. Devolve ({id: (gols do mandante, do visitante, pênaltis
    ou None)}, {id: motivo de não contar})."""
    scores, notes = {}, {}
    for g in games:
        row = dict(g, home_nick=nicks[0], away_nick=nicks[1])
        if g["status"] == "abandoned":
            # Interrompido: vale o placar de quando parou.
            finals = {(g["local_goals"], g["visita_goals"])}
        else:
            finals = {(s["teams"][0]["goals"], s["teams"][1]["goals"]) for s in (
                json.loads(r["state_json"]) for r in db.execute(
                    "SELECT state_json FROM live_match_reports WHERE live_match_id = ? AND final = 1", (g["id"],)))}
        score = _home_away(row, next(iter(finals))) if len(finals) == 1 else None
        if score is None:
            notes[g["id"]] = ("sem o fim mandado pelos PCs" if not finals else "os PCs discordam do placar"
                              if len(finals) > 1 else "não deu para saber quem é o mandante")
            continue
        pens = json.loads(g["state_json"] or "{}").get("pens") if (g["period"] or 0) >= 4 else None
        scores[g["id"]] = (*score, _home_away(row, pens) if pens and len(pens) == 2 else None)
    return scores, notes


def _store_friendly_games(db, friendly_id, games, scores, quit_game_id=None):
    """Grava os jogos que contam (friendly.set_games): cada um vale sozinho no XP.
    scores: {id: (mandante, visitante, pênaltis ou None[, desempate 'pk'/'match'])}."""
    from .tournament import friendly
    numbers = _friendly_numbers(db, friendly_id)
    friendly.set_games(db, friendly_id, [
        {"number": numbers.get(g["id"], index), "live_match_id": g["id"], "home_goals": scores[g["id"]][0],
         "away_goals": scores[g["id"]][1], "home_pens": (scores[g["id"]][2] or (None, None))[0],
         "away_pens": (scores[g["id"]][2] or (None, None))[1], "quit": g["id"] == quit_game_id,
         "decider": scores[g["id"]][3] if len(scores[g["id"]]) > 3 else None}
        for index, g in enumerate(games, 1) if g["id"] in scores])


# Amistoso com "Regra do desempate" (friendly_matches.tiebreak - friendly.py):
# os jogos, em ordem, como um confronto do mata-mata (_friendly_plan).
FRIENDLY_WAITING_NOTE = "empate no agregado: esperando o jogo de desempate"
FRIENDLY_PENDING_NOTE = "esperando os outros jogos do amistoso"
FRIENDLY_DECIDED_NOTE = "Não valeu: o amistoso já tinha sido decidido nos pênaltis do desempate"
FRIENDLY_FINISHED_NOTE = "Não valeu: o amistoso já tinha terminado (os jogos combinados já foram jogados)"


def _friendly_plan(games, scores, nicks, choice, count=None):
    """Os jogos do amistoso com regra do desempate (choice, formats.TIEBREAKS)
    como um confronto do mata-mata: os `count` jogos combinados (sem ele, os
    de antes da opção: até a soma empatar) são jogos normais - só os 90
    minutos valem (sem os gols da prorrogação nem os pênaltis) e o modo
    Pênaltis não vale. Jogados eles com a soma empatada, o próximo é o
    desempate: no modo Pênaltis (regra 1: 0 x 0, só os pênaltis) ou uma nova
    partida com as opções da regra (todos os gols valem; nas regras com
    pênaltis, eles decidem a soma que continuar empatada). Jogado de outro
    jeito, o jogo fica fora da soma, com o motivo; com o amistoso decidido,
    mais nenhum jogo conta.
    games: as partidas em ordem; scores: {id: (mandante, visitante, pênaltis
    ou None)} das que têm placar (_friendly_game_scores); nicks: (mandante,
    visitante) do amistoso. Devolve {"scores": {id: (mandante, visitante,
    pênaltis, 'pk'/'match'/None)} dos que somam, "notes": {id: motivo} dos
    que ficam fora, "total", "pens" (os do desempate que decidiu, ou None),
    "decided" (há vencedor), "played" (jogos somados), "count" e "next" (o
    próximo jogo é o desempate: 'pk' ou 'match'; None)}."""
    total, pens, played, out, notes = [0, 0], None, 0, {}, {}
    for g in games:
        if g["id"] not in scores:
            continue
        if pens is not None:
            notes[g["id"]] = FRIENDLY_DECIDED_NOTE
            continue
        if count and played >= count and total[0] != total[1]:
            notes[g["id"]] = FRIENDLY_FINISHED_NOTE
            continue
        home, away, game_pens = scores[g["id"]][:3]
        state = _match_state(g)
        kind = (("pk" if choice["pk"] else "match")
                if played and total[0] == total[1] and played >= (count or 1) else None)
        wrong = _mismatch(state, kind, choice["settings"])
        if wrong:
            notes[g["id"]] = WRONG_SETTINGS_PREFIX + wrong
            continue
        if kind == "pk":
            home = away = 0
        elif kind is None:
            sides = _home_side(dict(g, home_nick=nicks[0], away_nick=nicks[1]))
            extra = extra_time_goals(state)
            if sides:
                home, away = max(0, home - extra[sides[0]]), max(0, away - extra[sides[1]])
            game_pens = None
        out[g["id"]] = (home, away, game_pens, kind)
        total[0] += home
        total[1] += away
        played += 1
        if (kind and total[0] == total[1] and choice["pens"] and game_pens and len(game_pens) == 2
                and game_pens[0] != game_pens[1]):
            pens = tuple(game_pens)
    complete = played >= (count or 1)
    decided = complete and (total[0] != total[1] or pens is not None)
    return {"scores": out, "notes": notes, "total": tuple(total), "pens": pens, "decided": decided,
            "played": played, "count": count,
            "next": None if decided or not complete else ("pk" if choice["pk"] else "match")}


def _friendly_pending_games(db, friendly_id):
    """As partidas do amistoso que ainda entram na soma: as da sessão e as das
    anteriores que terminaram sem fechar o amistoso (faltando jogos ou o
    desempate), em ordem."""
    return db.execute("SELECT * FROM live_matches WHERE friendly_id = ? AND is_test = 0 AND verified = 1 "
                      "AND (game_report IS NULL OR game_report IN (?, ?)) ORDER BY started_at, id",
                      (friendly_id, FRIENDLY_WAITING_NOTE, FRIENDLY_PENDING_NOTE)).fetchall()


def _friendly_context(db, match, through=False):
    """O amistoso aceito com regra do desempate da partida: (amistoso, regra,
    plano dos jogos terminados antes dela - ou até ela, com through) ou None."""
    from .tournament import friendly
    if not match["friendly_id"]:
        return None
    f = db.execute("SELECT f.*, hp.username AS home_name, ap.username AS away_name FROM friendly_matches f "
                   "JOIN players hp ON hp.id = f.home_id JOIN players ap ON ap.id = f.away_id WHERE f.id = ?",
                   (match["friendly_id"],)).fetchone()
    choice = friendly.tiebreak_choice(f) if f is not None and f["status"] == "accepted" else None
    if not choice:
        return None
    key = (match["started_at"], match["id"])
    games = [g for g in _friendly_pending_games(db, f["id"])
             if ((g["started_at"], g["id"]) <= key if through else (g["started_at"], g["id"]) < key)
             and (g["status"] != "live" or (through and g["id"] == match["id"]))]
    nicks = (f["home_name"], f["away_name"])
    scores, _ = _friendly_game_scores(db, nicks, games)
    return f, choice, _friendly_plan(games, scores, nicks, choice, friendly.games_count(f))


def _friendly_mismatch(db, match):
    """A partida do amistoso com regra do desempate não vale como está sendo
    jogada (_mismatch: o desempate de outro jeito, ou o modo Pênaltis fora
    dele) - o aviso do card enquanto ela rola. None sem aviso."""
    context = _friendly_context(db, match)
    if context is None:
        return None
    f, choice, plan = context
    if plan["pens"] is not None:
        return None
    return _mismatch(_match_state(match), plan["next"], choice["settings"])


def friendly_tie_notice(choice, total):
    """O aviso do amistoso empatado esperando o desempate: "Empate no agregado
    (2 x 2): decisão por ... - no jogo: ...", ou None sem regra."""
    from .tournament import store
    if not choice:
        return None
    label = choice["label"][0].lower() + choice["label"][1:]
    return "Empate no agregado (%d x %d): %s - %s." % (total[0], total[1], label, store.decider_instructions(choice))


def _friendly_tie_view(db, match):
    """O amistoso com regra do desempate no card do Ao vivo: "Amistoso · Jogo
    2 de 3" nos jogos combinados, "Amistoso · Desempate" no jogo de desempate
    e, depois do jogo que deixa a soma empatada, como fica a decisão. None
    fora disso."""
    context = _friendly_context(db, match)
    if context is None:
        return None
    f, choice, before = context
    kind = before["next"] if before["pens"] is None else None
    count = before["count"]
    label = ("Amistoso · Desempate por pênaltis" if kind == "pk" else "Amistoso · Desempate" if kind
             else "Amistoso · Jogo %d de %d" % (before["played"] + 1, count)
             if count and not before["decided"] and before["played"] < count else None)
    notice = None
    if match["status"] != "live":
        after = _friendly_context(db, match, through=True)
        if after and after[2]["next"] and match["id"] in after[2]["scores"]:
            notice = friendly_tie_notice(choice, after[2]["total"])
    if not label and not notice:
        return None
    return {"label": label or "Amistoso", "aggregate": None, "provisional": False, "notice": notice}


def _report_friendlies(db):
    """Amistoso: as partidas da sessão (cada uma com o seu card) entram juntas
    quando a sessão acaba - um dos jogadores saiu. Contam os jogos terminados
    (placar final de acordo nos PCs) e os interrompidos, com o placar de quando
    pararam: cada um vale sozinho no XP e no V/E/D (friendly_games) e a soma
    vira o placar do amistoso (friendly.report_from_game - mostrada só com
    "Placar agregado"). Quem saiu no meio do último jogo fica marcado e perde
    o triplo de XP nele se o amistoso for confirmado (xp.QUIT_FACTOR). Os dois
    confirmam ou ele vale sozinho no prazo, contado do fim do último jogo.
    Com a regra do desempate (_friendly_plan): a soma empatada sem vencedor
    não fecha o amistoso - os jogos ficam esperando o desempate
    (FRIENDLY_WAITING_NOTE) e entram de novo na soma da próxima sessão."""
    from .tournament import friendly
    from .tournament.store import TournamentError
    for f in db.execute(
            "SELECT f.*, hp.username AS home_nick, ap.username AS away_nick FROM friendly_matches f "
            "JOIN players hp ON hp.id = f.home_id JOIN players ap ON ap.id = f.away_id WHERE f.status = 'accepted' "
            "AND EXISTS (SELECT 1 FROM live_matches m WHERE m.friendly_id = f.id AND m.is_test = 0 AND m.verified = 1 "
            "AND m.game_report IS NULL)").fetchall():
        games = _friendly_pending_games(db, f["id"])
        if any(g["status"] == "live" for g in games):
            continue  # ainda jogando
        last = max((g["finished_at"] or g["updated_at"] for g in games), default=None)
        nicks = (f["home_nick"], f["away_nick"])
        if not last or last > _ago(REPORT_SETTLE) or not _session_over(db, nicks, last):
            continue
        # Quem saiu pelo menu do jogo (o último jogo abandonado assim - a revanche
        # não o substitui) ou, sem isso, quem saiu no meio do último jogo
        # (terminado no PC de quem ficou, ou interrompido).
        scores, notes = _friendly_game_scores(db, nicks, games)
        choice = friendly.tiebreak_choice(f)
        plan = _friendly_plan(games, scores, nicks, choice, friendly.games_count(f)) if choice else None
        if plan:
            scores = plan["scores"]
            notes.update(plan["notes"])
        total = [sum(score[0] for score in scores.values()), sum(score[1] for score in scores.values())]
        counted = len(scores)
        outcome = "nenhum jogo para somar"
        if counted and plan and not plan["decided"]:
            # Faltam jogos, ou empatado sem vencedor: o amistoso continua aceito, esperando o resto.
            waiting = FRIENDLY_WAITING_NOTE if plan["next"] else FRIENDLY_PENDING_NOTE
            for g in games:
                db.execute("UPDATE live_matches SET game_report = ? WHERE id = ?",
                           (notes.get(g["id"]) or waiting, g["id"]))
            db.commit()
            continue
        quit_game = next((g for g in reversed(games) if g["quit_nick"]), games[-1])
        quitter = _game_quitter(db, nicks, quit_game) if counted else None
        if counted:
            quitter_id = _player_id(db, quitter) if quitter else None
            try:
                friendly.report_from_game(db, f["id"], total[0], total[1], last, quitter_id,
                                          plan["pens"] if plan else None)
                _store_friendly_games(db, f["id"], games, scores, quit_game["id"] if quitter_id else None)
                # Sem "Placar agregado": os jogos já confirmados pelos dois durante a sessão fecham o amistoso.
                friendly.settle_games(db, f["id"])
                outcome = "reportado (soma de %d jogo%s)" % (counted, "s" if counted > 1 else "")
                if quitter:
                    outcome += ("; %s saiu de um jogo pelo menu do jogo" if quit_game["quit_nick"]
                                else "; %s saiu no meio do último jogo") % quitter
            except TournamentError as error:
                outcome = str(error)[:200]
        for g in games:
            db.execute("UPDATE live_matches SET game_report = ? WHERE id = ?", (notes.get(g["id"]) or outcome, g["id"]))
        db.commit()


def backfill_friendly_games(db):
    """Amistosos com placar lido do jogo de antes da tabela friendly_games:
    grava os jogos deles (refeitos das partidas, como em _report_friendlies;
    quem saiu, no último). Roda a cada início (db.migrate_db) e só mexe nos
    que ainda não têm jogos gravados."""
    for f in db.execute(
            "SELECT f.id, f.quitter_id, hp.username AS home_nick, ap.username AS away_nick FROM friendly_matches f "
            "JOIN players hp ON hp.id = f.home_id JOIN players ap ON ap.id = f.away_id "
            "WHERE f.game_report = 1 AND NOT EXISTS (SELECT 1 FROM friendly_games fg WHERE fg.friendly_id = f.id) "
            "AND EXISTS (SELECT 1 FROM live_matches m WHERE m.friendly_id = f.id AND m.is_test = 0 "
            "AND m.verified = 1 AND m.status != 'live')").fetchall():
        games = db.execute("SELECT * FROM live_matches WHERE friendly_id = ? AND is_test = 0 AND verified = 1 "
                           "AND status != 'live' ORDER BY started_at, id", (f["id"],)).fetchall()
        scores, _ = _friendly_game_scores(db, (f["home_nick"], f["away_nick"]), games)
        _store_friendly_games(db, f["id"], games, scores, games[-1]["id"] if f["quitter_id"] else None)


# Anotações de _report_friendlies de um jogo que ficou fora da soma.
_NOT_SUMMED = ("sem o fim mandado pelos PCs", "os PCs discordam do placar", "não deu para saber quem é o mandante")
# ... e as da regra do desempate (_friendly_plan: WRONG_SETTINGS_PREFIX, FRIENDLY_DECIDED_NOTE).
_NOT_COUNTED = _NOT_SUMMED + ("Não valeu",)


def friendly_games(db, friendly_row):
    """As partidas do amistoso (cada uma com o seu card no Ao vivo), em ordem,
    do ponto de vista dele (mandante x visitante): times, placar (o final, ou
    o de quando parou), pênaltis, situação, se entrou na soma e, nas que
    valem sozinhas no XP (friendly_games, com o placar lido do jogo), a chave
    do XP (xp_key, 'a<id>-<nº>') e se foi a de que quem saiu no meio saiu
    (quit) - para os jogadores conferirem. Devolve (jogos, soma)."""
    from .timeutil import format_local
    from .tournament.friendly import game_confirms, games_count, tiebreak_choice
    nicks = {"home_nick": friendly_row["home_name"], "away_nick": friendly_row["away_name"]}
    games, total = [], [0, 0]
    confirms = game_confirms(db, friendly_row["id"])
    rows = db.execute("SELECT * FROM live_matches WHERE friendly_id = ? AND is_test = 0 AND verified = 1 "
                      "ORDER BY started_at, id", (friendly_row["id"],)).fetchall()
    # Regra do desempate: o que soma (e com quanto: só os 90 minutos fora do desempate) vem de _friendly_plan.
    choice = tiebreak_choice(friendly_row)
    plan = None
    if choice:
        eligible = [r for r in rows if r["status"] != "live" and not (r["game_report"] or "").startswith(_NOT_COUNTED)]
        scores, _ = _friendly_game_scores(db, (friendly_row["home_name"], friendly_row["away_name"]), eligible)
        plan = _friendly_plan(eligible, scores, (friendly_row["home_name"], friendly_row["away_name"]), choice,
                              games_count(friendly_row))
    # O placar informado pelos jogadores (game_report = 0) vale como um jogo só: os jogos não têm XP próprio.
    stored = {row["live_match_id"]: row for row in db.execute(
        "SELECT * FROM friendly_games WHERE friendly_id = ?", (friendly_row["id"],))} if friendly_row["game_report"] else {}
    for number, match in enumerate(rows, 1):
        sides = _home_side(dict(match, **nicks))
        state = json.loads(match["state_json"] or "{}")
        teams = state.get("teams") or []
        players = [json.loads(match[key] or "[]") for key in ("local_players_json", "visita_players_json")]
        views = [_team_view(db, match, i, teams[i] if i < len(teams) else {}, players[i]) for i in (0, 1)]
        # Time não identificado (como no card do Ao vivo): o nick no lugar do nome e
        # a foto de quem joga, com o rank, no lugar do escudo.
        for i, view in enumerate(views):
            people = [] if view["known"] else _people(db, players[i])
            view["crest_people"] = _crest_people(people)
            if people:
                view["name"] = " / ".join(person["name"] for person in people)
        goals = (match["local_goals"] or 0, match["visita_goals"] or 0)
        pens = state.get("pens") if (match["period"] or 0) >= 4 else None
        note = match["game_report"] or ""
        summed = sides is not None and match["status"] != "live" and not note.startswith(_NOT_COUNTED)
        decider = None
        if plan is not None and match["status"] != "live":
            if match["id"] in plan["notes"]:
                summed, note = False, plan["notes"][match["id"]]
            elif match["id"] in plan["scores"] and sides:
                counted = plan["scores"][match["id"]]
                decider = counted[3]
                if not decider:
                    pens = None  # os pênaltis só valem no desempate
                # O placar que soma, do lado de cada um no card (LOCAL, VISITA).
                goals = tuple(counted[0] if side == sides[0] else counted[1] for side in (0, 1))
        game = {"number": number, "id": match["id"], "url": url_for("live.index", partida=match["id"]),
                "when": format_local(match["started_at"], "%d/%m/%Y %H:%M"),
                "date": format_local(match["started_at"], "%d/%m/%Y"),
                "time": format_local(match["started_at"], "%H:%M"),
                "status": {"finished": "Encerrado", "abandoned": "Interrompido"}.get(match["status"], "Ao vivo"),
                "summed": summed, "note": note if note.startswith(_NOT_COUNTED) else "",
                "xp_key": None, "quit": False, "decider": decider,
                # Sem "Placar agregado": quem já confirmou este jogo (friendly.confirm_game) - e,
                # depois do fim da sessão, quem já confirmou todos (first_confirmed_by; também
                # quem confirmou o placar inteiro pelo botão de antes).
                "confirmed_by": confirms.get(match["id"], set()) | (
                    {friendly_row["first_confirmed_by"]} if friendly_row["status"] == "reported"
                    and friendly_row["first_confirmed_by"] and summed else set()),
                "live": match["status"] == "live"}
        if match["id"] in stored:
            game.update(xp_key="a%d-%d" % (friendly_row["id"], stored[match["id"]]["number"]),
                        quit=bool(stored[match["id"]]["quit"]))
        if sides:
            home, away = sides
            game.update(home_team=views[home]["name"], away_team=views[away]["name"],
                        home_image=views[home]["image"], away_image=views[away]["image"],
                        home_people=views[home]["crest_people"], away_people=views[away]["crest_people"],
                        home_goals=goals[home], away_goals=goals[away],
                        pens=(pens[home], pens[away]) if pens and len(pens) == 2 else None)
            if summed:
                total[0] += goals[home]
                total[1] += goals[away]
        else:
            game.update(home_team=views[0]["name"], away_team=views[1]["name"], home_image=views[0]["image"],
                        away_image=views[1]["image"], home_people=views[0]["crest_people"],
                        away_people=views[1]["crest_people"], home_goals=goals[0],
                        away_goals=goals[1], pens=None)
        games.append(game)
    return games, tuple(total)


# Artilharia e assistências (campeonato; amistoso com mais de um jogo): os gols
# que o fork lê da RAM - [autor, minuto, assistência, "og"/"pen"] por time -
# das partidas que contam. Gol contra não entra (nem quem o fez, que vem no
# lugar da assistência); gol de pênalti conta (e aparece à parte). Os pênaltis
# da disputa não estão na lista de gols. O mesmo jogador do jogo controlado
# por dois jogadores do WE Camp (ex.: os dois de Brasil no amistoso) são dois.
OWN_GOAL_NAME = "Gol contra"


def goal_events(db, match, ninety=False):
    """Os gols da partida para a artilharia, em ordem: quem fez, quem deu a
    assistência, se foi de pênalti e o lado (nicks, time e escudo do card).
    ninety: jogo de campeonato que não é o desempate - sem os gols da prorrogação."""
    state = _match_state(match)
    teams = state.get("teams") or []
    events = []
    for side, team in enumerate(teams[:2]):
        nicks = json.loads(match[("local_players_json", "visita_players_json")[side]] or "[]")
        view = None
        for item in team.get("scorers") or []:
            name = (item[0] or "").strip()
            kind = item[3] if len(item) > 3 else ""
            # Japoneses em Shift-JIS saem sem nome; o fork antigo mandava o gol contra só pelo nome.
            if kind == "og" or not name or name == OWN_GOAL_NAME:
                continue
            if ninety and (item[1] or 0) >= EXTRA_TIME_MINUTE:
                continue
            if view is None:
                view = _team_view(db, match, side, team, nicks)
                # Time não identificado (como no card do Ao vivo): o nick de quem jogou no lugar
                # do nome e a foto dele, com o rank, no lugar do escudo.
                people = [] if view["known"] else _people(db, nicks)
                view["crest_people"] = _crest_people(people)
                if people:
                    view["name"] = " / ".join(person["name"] for person in people)
            events.append({"name": name, "assist": ((item[2] if len(item) > 2 else "") or "").strip(),
                           "pen": kind == "pen", "nick": " / ".join(nicks), "team": view["name"],
                           "image": view["image"], "people": view["crest_people"], "match_id": match["id"],
                           "side": side})
    return events


def leaderboard(events, owners=None):
    """Artilharia e assistências dos gols (goal_events, em ordem dos jogos):
    por jogador do jogo e quem o controlou, com o time do último gol; empate
    no número fica na mesma posição. Os gols de jogo ainda não confirmado
    (pending) somam e ficam contados à parte (pending_goals/pending_assists).
    Com `owners` ({inscrição: nick}, campeonato "um time diferente a cada
    rodada"), uma linha por jogador do WE Camp, como os pontos: name = o nick
    dele e "parts" = os jogadores do jogo/times com que fez os gols (ou as
    assistências), do que mais fez para o que menos fez; "teams" = os times,
    na mesma ordem. Devolve {"scorers": [...], "assists": [...]}."""
    tables = ({}, {})
    for e in events:
        for table, name, field in ((tables[0], e["name"], "goals"), (tables[1], e["assist"], "assists")):
            if not name:
                continue
            owner = owners.get(e.get("entry_id")) if owners is not None else None
            if owners is not None:
                owner = owner or e["nick"]  # lado sem inscrição conhecida: o nick do Kaillera
                key = ("entry", e.get("entry_id")) if e.get("entry_id") in owners else ("nick", owner.casefold())
                fresh = {"name": owner, "nick": ""}
            else:
                key = (name.casefold(), e["nick"].casefold())
                fresh = {"name": name, "nick": e["nick"]}
            row = table.setdefault(key, dict(fresh, goals=0, assists=0, pens=0, pending_goals=0,
                                             pending_assists=0, games=set(), parts={}))
            row.update(team=e["team"], image=e["image"], people=e.get("people") or [])
            if e.get("entry_id"):
                row["entry_id"] = e["entry_id"]  # a inscrição de quem controlou (campeonato)
            row[field] += 1
            row["pending_" + field] += int(bool(e.get("pending")))
            row["games"].add(e["match_id"])
            if field == "goals" and e["pen"]:
                row["pens"] += 1
            part = row["parts"].setdefault((name.casefold(), e["team"]), {
                "name": name, "team": e["team"], "image": e["image"], "people": e.get("people") or [],
                "count": 0, "pending": 0})
            part["count"] += 1
            part["pending"] += int(bool(e.get("pending")))

    def ranked(table, field):
        rows = sorted(table.values(), key=lambda r: (-r[field], r["pens"] if field == "goals" else 0,
                                                     len(r["games"]), r["name"].casefold()))
        position, last = 0, None
        for index, row in enumerate(rows, 1):
            if row[field] != last:
                position, last = index, row[field]
            parts = sorted(row["parts"].values(), key=lambda p: (-p["count"], p["name"].casefold()))
            teams = {}
            for part in parts:
                team = teams.setdefault(part["team"], {"name": part["team"], "image": part["image"],
                                                       "people": part["people"], "count": 0})
                team["count"] += part["count"]
            row.update(position=position, games=len(row["games"]), parts=parts,
                       teams=sorted(teams.values(), key=lambda t: (-t["count"], (t["name"] or "").casefold())))
        return rows
    return {"scorers": ranked(tables[0], "goals"), "assists": ranked(tables[1], "assists")}


def tournament_scorers(db, tournament_id, by_player=False):
    """Artilharia do campeonato: os jogos confirmados cuja partida lida do jogo
    (a mais recente desse jogo, se jogaram de novo) tem o mesmo placar do
    resultado oficial - um placar corrigido à mão não traz gols de outro jogo.
    Os reportados/contestados ainda sem confirmação entram pelo placar
    reportado, com os gols marcados como a confirmar (pending). Simulações
    nunca. by_player (campeonato "um time diferente a cada rodada"): uma linha
    por inscrito, como os pontos (leaderboard com owners). Devolve o
    leaderboard com "games" (confirmados que contaram) e "pending_games"."""
    rows = db.execute(
        "SELECT m.*, tm.status AS tm_status, tm.home_goals AS official_home, tm.away_goals AS official_away, "
        "(SELECT r.home_goals FROM match_reports r WHERE r.match_id = tm.id AND r.action = 'report' "
        "ORDER BY r.id DESC LIMIT 1) AS reported_home, "
        "(SELECT r.away_goals FROM match_reports r WHERE r.match_id = tm.id AND r.action = 'report' "
        "ORDER BY r.id DESC LIMIT 1) AS reported_away, hp.username AS home_nick, ap.username AS away_nick, "
        "tm.home_entry_id, tm.away_entry_id, tm.home_team_name, tm.home_team_id, tm.away_team_name, "
        "tm.away_team_id, tm.decider AS tm_decider FROM live_matches m "
        "JOIN tournament_matches tm ON tm.id = m.tournament_match_id "
        "JOIN tournament_stages s ON s.id = tm.stage_id "
        "JOIN tournament_entries he ON he.id = tm.home_entry_id JOIN players hp ON hp.id = he.player_id "
        "JOIN tournament_entries ae ON ae.id = tm.away_entry_id JOIN players ap ON ap.id = ae.player_id "
        "WHERE s.tournament_id = ? AND tm.status IN ('confirmed', 'reported', 'disputed') AND m.is_test = 0 "
        "AND m.verified = 1 AND m.status != 'live' ORDER BY m.started_at DESC, m.id DESC", (tournament_id,)).fetchall()
    seen, counted = set(), []
    for row in rows:
        if row["tournament_match_id"] in seen:
            continue
        confirmed = row["tm_status"] == "confirmed"
        score = ((row["official_home"], row["official_away"]) if confirmed
                 else (row["reported_home"], row["reported_away"]))
        if _home_away(row, counted_goals(db, row, ninety=not row["tm_decider"])) == score:
            seen.add(row["tournament_match_id"])
            counted.append((row, not confirmed))
    counted.reverse()
    owners = None
    if by_player:
        owners = {row["id"]: row["username"] for row in db.execute(
            "SELECT e.id, p.username FROM tournament_entries e JOIN players p ON p.id = e.player_id "
            "WHERE e.tournament_id = ?", (tournament_id,))}
    events = []
    for row, pending in counted:
        for e in goal_events(db, row, ninety=not row["tm_decider"]):
            e.update(pending=pending, entry_id=_side_entry(row, e["side"]))
            if by_player:
                e.update(_round_team(db, row, e["entry_id"]) or {})
            events.append(e)
    board = leaderboard(events, owners)
    board["pending_games"] = sum(1 for _, pending in counted if pending)
    board["games"] = len(counted) - board["pending_games"]
    return board


def _round_team(db, row, entry_id):
    """O time que a inscrição usou no jogo ("um time diferente a cada rodada":
    tournament_matches.home/away_team_*, o da base com a bandeira ou o que o
    organizador escreveu): {"team", "image", "people": []} (sem as fotos do time
    não identificado), ou None sem ele (fica o do card)."""
    from .tournaments import team_image
    if not entry_id:
        return None
    prefix = "home" if entry_id == row["home_entry_id"] else "away"
    name, team_id = row[prefix + "_team_name"], row[prefix + "_team_id"]
    if not name:
        return None
    team = db.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone() if team_id else None
    return {"team": name, "image": team_image(team) if team else generated_badge(name), "people": []}


def _side_entry(row, side):
    """A inscrição do campeonato que controla o lado (0 LOCAL, 1 VISITA) do jogo, ou None."""
    sides = _home_side(row)
    if not sides:
        return None
    return row["home_entry_id"] if side == sides[0] else row["away_entry_id"]


def stage_cards(db, stage_id):
    """Cartões de cada inscrição nos jogos confirmados de uma fase - o
    desempate da classificação (engine.standings). Como na artilharia, vale a
    partida lida do jogo (a mais recente, se jogaram de novo) com o placar
    oficial; jogo sem ela (placar lançado à mão, PC sem o RetroArch TIERES que
    manda os cartões) não soma. Simulações nunca.
    Devolve {inscrição: {"yellow": amarelos, "red": expulsões, "points": pontos}}."""
    from .tournament.engine import card_points
    rows = db.execute(
        "SELECT m.*, tm.home_entry_id, tm.away_entry_id, tm.home_goals AS official_home, "
        "tm.away_goals AS official_away, tm.decider AS tm_decider, hp.username AS home_nick, "
        "ap.username AS away_nick FROM live_matches m "
        "JOIN tournament_matches tm ON tm.id = m.tournament_match_id "
        "JOIN tournament_entries he ON he.id = tm.home_entry_id JOIN players hp ON hp.id = he.player_id "
        "JOIN tournament_entries ae ON ae.id = tm.away_entry_id JOIN players ap ON ap.id = ae.player_id "
        "WHERE tm.stage_id = ? AND tm.status = 'confirmed' AND m.is_test = 0 AND m.verified = 1 "
        "AND m.status != 'live' ORDER BY m.started_at DESC, m.id DESC", (stage_id,)).fetchall()
    seen, totals = set(), {}
    for row in rows:
        if row["tournament_match_id"] in seen:
            continue
        sides = _home_side(row)
        if not sides or _home_away(row, counted_goals(db, row, ninety=not row["tm_decider"])) != (
                row["official_home"], row["official_away"]):
            continue
        seen.add(row["tournament_match_id"])
        teams = _match_state(row).get("teams") or []
        for entry, side in ((row["home_entry_id"], sides[0]), (row["away_entry_id"], sides[1])):
            kinds = [item[2] for item in (teams[side].get("cards") or []) if len(item) > 2] if side < len(teams) else []
            total = totals.setdefault(entry, {"yellow": 0, "red": 0, "points": 0})
            total["yellow"] += sum(kind in ("y", "y2") for kind in kinds)
            total["red"] += sum(kind in ("y2", "r") for kind in kinds)
            total["points"] += card_points(kinds)
    return totals


def match_goals(db, match, score, live_id=None):
    """A partida do Ao vivo do jogo de campeonato (página do jogo), do ponto de
    vista dele: {"home": [gols], "away": [gols], "url": card no Ao vivo,
    "live": rolando agora}. A que está rolando (live_id, de tournament_live)
    ou a lida do jogo mais recente com o placar `score` (mandante, visitante:
    o confirmado ou o reportado), como na artilharia. None sem ela."""
    if live_id is None and (not score or score[0] is None):
        return None
    rows = db.execute(
        "SELECT m.*, hp.username AS home_nick, ap.username AS away_nick FROM live_matches m "
        "JOIN tournament_entries he ON he.id = ? JOIN players hp ON hp.id = he.player_id "
        "JOIN tournament_entries ae ON ae.id = ? JOIN players ap ON ap.id = ae.player_id "
        "WHERE m.tournament_match_id = ? AND m.is_test = 0 AND m.verified = 1 "
        + ("AND m.id = ? " if live_id is not None else "AND m.status != 'live' ")
        + "ORDER BY m.started_at DESC, m.id DESC",
        (match["home_entry_id"], match["away_entry_id"], match["id"], *([live_id] if live_id is not None else []))
    ).fetchall()
    ninety = not match["decider"]  # fora o desempate: os gols dos 90 minutos (counted_goals)
    for row in rows:
        sides = _home_side(row)
        if sides and (live_id is not None
                      or _home_away(row, counted_goals(db, row, ninety=ninety)) == tuple(score)):
            teams = _match_state(row).get("teams") or [{}, {}]
            goals = [[item for item in (teams[side].get("scorers") or [])
                      if not ninety or (item[1] or 0) < EXTRA_TIME_MINUTE] if side < len(teams) else []
                     for side in sides]
            # Card ocultado pelo administrador: os gols ficam, sem o botão do card.
            url = url_for("live.index", partida=row["id"]) if _is_admin() or not row["hidden"] else None
            return {"home": goals[0], "away": goals[1], "url": url, "live": row["status"] == "live"}
    return None


def friendly_scorers(db, friendly_row, games):
    """Artilharia do amistoso (verso do card): os jogos que entram na soma
    (friendly_games: summed). None sem nenhum."""
    ids = [g["id"] for g in games if g["summed"]]
    if not ids:
        return None
    rows = db.execute("SELECT * FROM live_matches WHERE id IN (%s) ORDER BY started_at, id" % ",".join("?" * len(ids)),
                      ids).fetchall()
    # Amistoso ainda não confirmado: todos os gols dele estão a confirmar.
    pending = friendly_row["status"] != "confirmed"
    board = leaderboard([dict(e, pending=pending) for row in rows for e in goal_events(db, row)])
    board["games"], board["pending_games"] = (0, len(rows)) if pending else (len(rows), 0)
    return board


def _filters():
    """Filtros da página. Jogador 1 (jogador) e Jogador 2 (jogador2): as
    partidas de um, ou entre os dois, em qualquer lado. Campeonato
    (autocompletar): Rankeado, Amistoso ou Partida livre (stats.kind_filter),
    o nome de um campeonato ou o id dele (o link "Ao vivo" da tabela do
    campeonato); interrompidas=1 = só as partidas interrompidas; nao_enviados=1
    (só o administrador) = só as com erro no envio a alguma rede social."""
    from .tournament.stats import kind_filter
    args = request.args
    championship = args.get("campeonato", "").strip()[:120]
    kind = kind_filter(championship)
    return {"player": args.get("jogador", "").strip()[:32], "player2": args.get("jogador2", "").strip()[:32],
            "kind": kind,
            "tournament_id": int(championship) if championship.isdigit() else None,
            "tournament_query": championship if championship and not kind and not championship.isdigit() else "",
            "match_id": int(args["partida"]) if args.get("partida", "").isdigit() else None,
            "interrupted": args.get("interrompidas") == "1",
            "unsent": args.get("nao_enviados") == "1" and _is_admin(),
            "date_from": args.get("de", ""), "date_to": args.get("ate", ""),
            "iso_query": args.get("iso", "").strip()[:120]}


@bp.get("/ao-vivo")
def index():
    db = get_db()
    filters = _filters()
    tournaments = db.execute(_LIVE_TOURNAMENTS).fetchall()
    # O que aparece no campo Campeonato: o texto digitado ou, pelo id (link da tabela), o nome.
    from .tournament.stats import KIND_FILTERS
    championship = request.args.get("campeonato", "").strip()[:120]
    if filters["tournament_id"]:
        championship = next((t["name"] for t in tournaments if t["id"] == filters["tournament_id"]), championship)
    # Sugestões do filtro "Jogador": quem já mandou placar logado (aparece nos cards).
    players = db.execute("SELECT DISTINCT p.id, p.username FROM live_match_reports r JOIN players p ON p.id = r.player_id "
                         "ORDER BY p.username COLLATE NOCASE").fetchall()
    # Quantas: 20, 50 ou 100 (o "1–3 de [20 ▾]" do carrossel - app/listing.py).
    from .listing import page_size
    limit = page_size()
    return render_template("live/index.html", cards=list_cards(db, limit=limit, **filters),
                           total=list_cards(db, count=True, **filters), filters=filters, players=players,
                           tournaments=tournaments, is_admin=_is_admin(), limit=limit, championship=championship,
                           kind_options=[label for label, _ in KIND_FILTERS], iso_options=iso_options(db), no_iso=NO_ISO,
                           cards_url=url_for("live.cards_fragment", **dict(request.args.to_dict(), mostrar=limit)))


@bp.get("/ao-vivo/cards")
def cards_fragment():
    """Só os cards (as páginas atualizam com isto a cada poucos segundos): a
    inicial pede so_ao_vivo=1, a do campeonato as recentes dele (recentes=1)."""
    from .listing import page_size
    recent = request.args.get("recentes") == "1"
    # A página Ao vivo manda o "mostrar" dela (cards_url): a recarga traz a mesma quantidade.
    cards = list_cards(get_db(), only_live=request.args.get("so_ao_vivo") == "1", recent_only=recent,
                       limit=4 if recent else (page_size() if request.args.get("mostrar") else CARDS_LIMIT),
                       **_filters())
    return render_template("live/_cards.html", cards=cards)


@bp.post("/ao-vivo/<int:live_id>/ocultar")
@login_required
def hide(live_id):
    """Administrador: oculta o card (ocultar=1) do Ao vivo e do placar ao vivo
    da tabela para jogadores e visitantes, ou volta a mostrar (ocultar=0). Só
    a visualização: o placar e os resultados da partida não mudam. Mostrar o
    card que os jogadores excluíram desfaz a exclusão (o placar retirado do
    jogo de campeonato não volta)."""
    validate_csrf()
    db = get_db()
    hidden = request.form.get("ocultar") == "1"
    if db.execute("UPDATE live_matches SET hidden = ?, deleted_at = CASE WHEN ? THEN deleted_at END WHERE id = ?",
                  (int(hidden), int(hidden), live_id)).rowcount:
        if not hidden:
            db.execute("DELETE FROM live_match_deletions WHERE live_match_id = ?", (live_id,))
        db.commit()
        flash("Card ocultado: jogadores e visitantes não o veem mais." if hidden
              else "Card visível de novo para todos.", "success")
    return _redirect_back()


def _redirect_back():
    """De volta à página do card: "voltar" do formulário (meus-jogos = Meus
    jogos) ou, sem ele (o card recarregado sozinho pela página não traz), a de
    onde veio - só deste site; senão, o Ao vivo. Pedido pelo JavaScript da
    página (live-cards.js, os envios às redes), as mensagens vão em JSON e a
    página fica onde está."""
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify(messages=get_flashed_messages(with_categories=True))
    target = request.form.get("voltar") or ""
    if target == "meus-jogos":
        return redirect(url_for("tournaments.my_matches"))
    if not target and request.referrer:
        from urllib.parse import urlsplit
        ref = urlsplit(request.referrer)
        target = (ref.path + ("?" + ref.query if ref.query else "")) if ref.netloc == request.host else ""
    return redirect(target if target.startswith("/") and not target.startswith("//") else url_for("live.index"))


@bp.post("/ao-vivo/<int:live_id>/excluir")
def delete_card(live_id):
    """Um jogador exclui o card da partida interrompida (undeletable): o
    primeiro avisa os outros por e-mail (com o link do card); com todos, o
    card sai do site e a partida não vale mais (_delete_card)."""
    from .tournament import notify
    if "player_id" not in session:
        flash("Entre na sua conta para excluir o card.", "error")
        return login_redirect()
    validate_csrf()
    db = get_db()
    match = db.execute("SELECT * FROM live_matches WHERE id = ?", (live_id,)).fetchone()
    if match is None:
        abort(404)
    me = session["player_id"]
    people = _card_players(db, match) or []
    reason = undeletable(db, match)
    if not reason and all(pid != me for pid, _ in people):
        reason = "Só quem jogou a partida pode excluir o card."
    if reason:
        flash(reason, "error")
        return _redirect_back()
    new = db.execute("INSERT OR IGNORE INTO live_match_deletions (live_match_id, player_id, created_at) "
                     "VALUES (?, ?, ?)", (live_id, me, now())).rowcount
    done = deletion_requests(db, live_id)
    waiting = [(pid, name) for pid, name in people if pid not in done]
    if not waiting:
        _delete_card(db, match)
        db.commit()
        flash("Card excluído: ele saiu do site.", "success")
        return _redirect_back()
    db.commit()
    if new:
        info = card(db, match)
        # "Time (jogador)"; sem o time identificado, só o jogador.
        sides = [(view["name"] if view["known"] else "", ", ".join(p["name"] for p in view["people"]))
                 for view in info["teams"]]
        label = " x ".join("%s (%s)" % side if side[0] else side[1] for side in sides)
        notify.live_card_deleted(db, match["id"], dict(people)[me], [pid for pid, _ in waiting], label,
                                 info["when"], len(people), _pending_score(db, match))
    flash("Você excluiu o card: ele sai do site quando %s excluir também. Avisamos por e-mail."
          % _names_text(name for _, name in waiting), "success")
    return _redirect_back()


@bp.post("/ao-vivo/limpar-testes")
@login_required
def clear_tests():
    validate_csrf()
    db = get_db()
    count = db.execute("DELETE FROM live_matches WHERE is_test = 1").rowcount
    db.commit()
    flash("%d partida(s) de teste apagada(s)." % count, "success")
    return redirect(url_for("live.index"))


# --- Admin: times, jogo base e campeonato de cada ISO ----------------------------

def _save_slot(db, content_id, slot, name):
    """Nome de um slot: um time da base (com escudo/bandeira) ou um nome livre; vazio apaga."""
    team = db.execute("SELECT id, name FROM teams WHERE name = ? COLLATE NOCASE", (name,)).fetchone() if name else None
    db.execute("UPDATE iso_team_slots SET name = ?, team_id = ?, source = ?, updated_at = ? "
               "WHERE content_id = ? AND slot = ?",
               (team["name"] if team else name, team["id"] if team else None, "admin" if name else "", now(),
                content_id, slot))


@bp.route("/admin/ao-vivo/times", methods=("GET", "POST"))
@login_required
def admin_slots():
    db = get_db()
    if request.method == "POST":
        validate_csrf()
        content_id, action = request.form.get("content_id", ""), request.form.get("acao", "slot")
        if action == "perfil":
            game_id = request.form.get("game_title_id", type=int) or None
            tournament_id = request.form.get("tournament_id", type=int) or None
            catalog_id = request.form.get("catalog_iso_id", type=int) or None
            db.execute("INSERT OR IGNORE INTO iso_profiles (content_id, updated_at) VALUES (?, ?)", (content_id, now()))
            db.execute("UPDATE iso_profiles SET game_title_id = ?, tournament_id = ?, catalog_iso_id = ?, source = ?, "
                       "updated_at = ? WHERE content_id = ?",
                       (game_id, tournament_id, catalog_id, "admin" if game_id or tournament_id or catalog_id else "",
                        now(), content_id))
            flash("Jogo base e campeonato da ISO salvos.", "success")
        elif action == "nomes_do_jogo":
            rows = db.execute("SELECT slot, ram_name FROM iso_team_slots WHERE content_id = ? AND ram_name != '' "
                              "AND name = '' AND team_id IS NULL", (content_id,)).fetchall()
            for row in rows:
                _save_slot(db, content_id, row["slot"], row["ram_name"].title())
            flash("%d slot(s) com o nome do jogo." % len(rows), "success")
        else:
            _save_slot(db, content_id, request.form.get("slot", type=int), request.form.get("name", "").strip()[:40])
            flash("Time salvo.", "success")
        db.commit()
        return redirect(url_for("live.admin_slots"))
    rows = db.execute("SELECT s.*, t.name AS team_name FROM iso_team_slots s LEFT JOIN teams t ON t.id = s.team_id "
                      "ORDER BY s.room, s.content_id, s.slot").fetchall()
    groups = {}
    for row in rows:
        groups.setdefault((row["content_id"], re.sub(r"^PCSX ReARMed:\s*", "", row["room"] or "")), []).append(row)
    profiles = {row["content_id"]: row for row in db.execute("SELECT * FROM iso_profiles")}
    teams = [r["name"] for r in db.execute("SELECT DISTINCT name FROM teams WHERE is_active = 1 ORDER BY name")]
    games = db.execute("SELECT id, name FROM game_titles WHERE is_active = 1 ORDER BY year, name").fetchall()
    tournaments = db.execute("SELECT id, name FROM tournaments WHERE status != 'cancelled' "
                             "ORDER BY name COLLATE NOCASE").fetchall()
    catalog = db.execute("SELECT id, name FROM catalog_isos WHERE is_active = 1 ORDER BY name COLLATE NOCASE").fetchall()
    # Qual ISO cadastrada tem cada content_id visto (a do campeonato ou a do cadastro de amistosos).
    known = {}
    for row in db.execute("SELECT i.content_id, t.name FROM tournament_isos i JOIN tournaments t ON t.id = i.tournament_id "
                          "WHERE i.content_id IS NOT NULL"):
        known.setdefault(row["content_id"].upper(), []).append("ISO do campeonato " + row["name"])
    for row in db.execute("SELECT content_id, name FROM catalog_isos WHERE content_id IS NOT NULL"):
        known.setdefault(row["content_id"].upper(), []).append("ISO de amistoso " + row["name"])
    unidentified = db.execute("SELECT (SELECT COUNT(*) FROM tournament_isos WHERE content_id IS NULL) + "
                              "(SELECT COUNT(*) FROM catalog_isos WHERE content_id IS NULL "
                              "AND (file_id IS NOT NULL OR original_filename IS NOT NULL))").fetchone()[0]
    # Filtro pelo nome do jogo/ISO ou identificador, e no máximo page_size() ISOs na tela.
    from .listing import cap
    search = request.args.get("iso", "").strip().lower()
    if search:
        groups = {key: rows for key, rows in groups.items()
                  if search in key[0].lower() or search in key[1].lower()
                  or any(search in name.lower() for name in known.get(key[0].upper(), []))}
    shown, total = cap(groups.items())
    groups = dict(shown)
    return render_template("live/admin_slots.html", groups=groups, total=total, search=search,
                           teams=teams, profiles=profiles, games=games,
                           tournaments=tournaments, catalog=catalog, known=known, unidentified=unidentified)


@bp.post("/admin/ao-vivo/identificar-isos")
@login_required
def identify_isos():
    """CRC32:TAMANHO das ISOs de campeonato/amistoso que ainda não têm (o
    mesmo botão de "Jogos do Memory Card online" - app/admin.py)."""
    from flask import current_app
    import threading
    from .admin import _identify_isos, _identify_isos_lock
    validate_csrf()
    app = current_app._get_current_object()
    if app.config.get("TESTING"):
        found, missing = _identify_isos(app) or (0, [])
        flash("%d ISO(s) identificada(s).%s" % (found, " Sem identificação: " + ", ".join(missing) if missing else ""),
              "success" if not missing else "error")
    elif _identify_isos_lock.locked():
        flash("A identificação das ISOs já está em andamento.", "error")
    else:
        threading.Thread(target=_identify_isos, args=(app,), daemon=True).start()
        flash("Identificando as ISOs (pelo archive.org ou pela cópia deste servidor). Recarregue em alguns segundos.",
              "success")
    return redirect(url_for("live.admin_slots"))


@bp.app_template_filter("scorer")
def scorer_line(item):
    name, minute, assist = player_label(item[0]), item[1], player_label(item[2] if len(item) > 2 else "")
    kind = item[3] if len(item) > 3 else ""
    if kind == "og":  # o autor do gol contra (no lugar da assistência), entre parênteses
        return Markup("Gol contra {}' <small>({})</small>").format(minute, assist or name)
    if kind == "pen":
        return Markup("{} {}' <small>(Pênalti)</small>").format(name, minute)
    # A assistência entre parênteses, só o nome: "J.Alvarez 1' (L.Messi)".
    return Markup("{} {}'{}").format(name, minute, Markup(' <small>({})</small>').format(assist) if assist else "")


@bp.app_template_filter("event")
def event_line(item):
    """Cartão ou contusão do card ([nome, minuto ou [minutos], tipo] - _team_view):
    o grupo (o ícone no meio) já diz o tipo."""
    minutes = item[1] if isinstance(item[1], list) else [item[1]]
    return Markup("{} {}").format(player_label(item[0]) or "?",
                                  Markup(", ").join(Markup("{}'").format(m) for m in minutes))


_SHIRT = re.compile(r"^#(\d{1,2})$")


@bp.app_template_filter("player")
def player_label(name):
    """O jogador como o card mostra: o fork manda "#8" quando não consegue ler o
    nome (os japoneses do WE3, em Shift-JIS) - aqui vira "Número 8"."""
    match = _SHIRT.match(name or "")
    return "Número %s" % match.group(1) if match else (name or "")


def _by_player(cards):
    """Os cartões de cada jogador numa linha só, na ordem do primeiro: [nome, [minutos], tipo]."""
    lines = {}
    for name, minute, kind in cards:
        lines.setdefault(name, [name, [], kind])[1].append(minute)
    return list(lines.values())
