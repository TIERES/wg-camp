"""Transmissão das partidas no YouTube (o broadcaster).

O broadcaster é um PC (hoje o notebook do WE Camp) com o RetroArch TIERES em
modo broadcaster (kaillera-client: tools/broadcaster). Ele assiste a partida
pelo Watch Live, sem janela, e manda o jogo para o YouTube. Quem decide o que
transmitir é o site:

- os jogos de campeonato, sozinhos (ajuste "broadcast_auto", ligado por padrão);
- as partidas dos amistosos com "Transmissão com o YouTube" (marcada no convite
  por quem está no Rank E - tournament/friendly.py): todas as ligadas ao
  amistoso enquanto ele está aceito, até alguém sair da sala (a sessão acaba e
  o placar vai para confirmar). Não dependem do "broadcast_auto";
- as partidas que o administrador marca no card do Ao vivo ("Transmitir").

O agente do PC pergunta a cada poucos segundos (POST /api/broadcaster/poll,
com o token dele - broadcast_agents): conta o que está rodando e recebe o que
começar e o que parar. A live no YouTube é ele que cria, com o título e a
descrição daqui (_meta): as credenciais do Google ficam só no PC. Ele devolve o
link, que aparece no card ("Assistir no YouTube").

O card (live_matches) e o Stream ao vivo (live_sessions) são coisas diferentes:
a sessão começa nos menus, o card na tela de configuração da partida, no
"Repeat" (a revanche) ou - jogos sem elas, fork antigo - no pontapé inicial. A
transmissão assiste a sessão dos mesmos jogadores e do mesmo jogo
(find_session) e começa no começo do card (live_matches.setup_frame): o PC do
host manda o state save dali (spectate.upload_checkpoint) e o RetroArch do
broadcaster o carrega, sem avançar a sessão desde o quadro 0 (o agente recebe
"checkpoint"). Sem ele (fork antigo, ou não chegou em CHECKPOINT_WAIT), avança
rápido até lá, sem transmitir - LEAD_FRAMES antes do pontapé, no card sem
começo. Quando o card termina, ela para TAIL_FRAMES depois do último quadro
informado - a sala pode seguir com outra partida.

A partida retomada pelo Reconectar fica numa sessão nova (live_sessions.resume_of
= o replay retomado), que começa no boot do jogo, passa por quadros do replay e
só então carrega o ponto salvo - sem marca de onde. Do quadro 0 o broadcaster
mostrava a abertura e os menus do jogo com os comandos da partida. Por isso ela
começa pelo state que o PC do host manda no 1º quadro ao vivo (o card
RECONNECT_CARD da sessão nova); sem ele em RECONNECT_WAIT, não é transmitida.
A transmissão que acabou com a queda volta para a fila quando a partida
retomada aparece (requeue_reconnected): uma live nova no YouTube.

A reprise (card encerrado, "Transmitir" do administrador) é só o trecho do card
no replay da sessão (replay_frames) - a sala pode ter jogado várias partidas na
mesma sessão: começa pelo state do começo do card, se ainda estiver no servidor
(spectate.CHECKPOINT_KEEP), ou avança rápido até lá, e para TAIL_FRAMES depois do
último quadro informado.

Antes do jogo o agente põe no ar um vídeo de espera e, no fim, um de
encerramento: "fim" quando a partida terminou no apito, "interrompida" quando
alguém saiu antes, a transmissão foi cancelada ou o Stream ao vivo acabou antes
(o anfitrião saiu). O tipo vai em "ending" (_ending) com o quadro da parada.

Melhores momentos (2026-12-21): o RetroArch do broadcaster grava, junto com a live,
uma cópia local e marca cada gol (o placar lido da memória do jogo); quando ele sai, o
agente corta cada gol de 20 s antes até a saída de bola seguinte, junta os cortes num
vídeo vertical (1080x1920, para o TikTok / Instagram) e o envia (POST
/api/broadcaster/destaques/<id>). O vídeo fica HIGHLIGHT_KEEP em HIGHLIGHTS_DIR e
aparece para o administrador no card ("Melhores momentos"); o que vai para o vídeo
(os jogadores, o contexto, os times) vem daqui, no "highlight" do trabalho.
"""
import hashlib
import json
import re
import secrets
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from urllib.parse import urlparse

from flask import (Blueprint, Response, abort, current_app, flash, jsonify, redirect, render_template, request, send_from_directory,
                   url_for)

from .db import get_db, get_setting, now, set_setting
from .security import login_required, validate_csrf
from .team_editor import market

api_bp = Blueprint("broadcaster_api", __name__, url_prefix="/api/broadcaster")
bp = Blueprint("broadcaster", __name__)

FPS = 60
LEAD_FRAMES = 10 * FPS        # a live começa 10 s antes do pontapé
TAIL_FRAMES = 10 * FPS        # e acaba 10 s depois do último quadro informado (o placar final na tela)
QUEUE_WINDOW = timedelta(hours=3)  # card de campeonato mais antigo que isso não entra na fila sozinho
LOST = timedelta(minutes=2)   # dada a um agente que não falou dela por esse tempo: perdida
# O state do começo do card ainda não chegou (alguns MB subindo do PC do host):
# a transmissão espera por ele esse tempo, contado do card; depois avança rápido.
CHECKPOINT_WAIT = timedelta(seconds=90)
# O card do state do 1º quadro ao vivo de um Reconectar (o fork: KAILLERA_RECONNECT_CARD);
# o começo de um card de verdade nunca é o quadro 1 (a sessão começa no boot do jogo).
RECONNECT_CARD = 1
# Esse state chega com a partida retomada já rolando; sem ele, a transmissão falha.
RECONNECT_WAIT = timedelta(seconds=180)
# A transmissão da queda só volta para a fila depois que o agente a esqueceu
# (ele guarda o trabalho até contar o fim duas vezes - agent.ps1).
REQUEUE_AFTER = timedelta(seconds=60)
ONLINE = timedelta(seconds=60)
POLL_SECONDS = 5
TITLE_MAX = 100
ACTIVE = ("assigned", "live")
PRIVACY = {"unlisted": "Não listado", "public": "Público", "private": "Privado"}
STATUS_LABELS = {"queued": "Na fila", "assigned": "Começando", "live": "Ao vivo", "done": "Encerrada",
                 "failed": "Falhou", "cancelled": "Cancelada"}
REASON_LABELS = {"campeonato": "Jogo de campeonato", "admin": "Marcada pelo administrador",
                 "amistoso": "Amistoso com transmissão"}
HIGHLIGHT_KEEP = timedelta(hours=48)   # os melhores momentos ficam no site esse tempo
HIGHLIGHT_MAX_BYTES = 512 * 1024 ** 2
HIGHLIGHT_TEXT = 80                    # cada texto que vai escrito no vídeo


def _ago(delta):
    return (datetime.now(timezone.utc) - delta).isoformat(timespec="seconds")


def _shift(stamp, delta):
    return (datetime.fromisoformat(stamp) + delta).isoformat(timespec="seconds")


def _hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _nicks(names):
    return {name.strip().casefold() for name in names if name and name.strip()}


def _clean(text, cap):
    """O YouTube recusa "<" e ">" no título e na descrição."""
    return str(text or "").replace("<", "").replace(">", "").strip()[:cap]


def retroarch_version():
    """A versão do RetroArch TIERES da descrição das lives: a do último pacote publicado
    no atualizador (PACOTE_DIR/x64.txt, linha "pacote RetroArch-1.16.0.FFW.TIERES.0.15"
    - app/updates.py), a mesma da página inicial. Sem o manifesto, o último ajuste salvo."""
    try:
        lines = (Path(current_app.config["PACOTE_DIR"]) / "x64.txt").read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        key, _, value = line.partition("\t")
        match = re.search(r"TIERES\.(\d+(?:\.\d+)*)$", value.strip()) if key == "pacote" else None
        if match:
            return match.group(1)
    return get_setting("broadcast_retroarch_version", "0.13")


def settings():
    return {"auto": get_setting("broadcast_auto", "1") == "1",
            "privacy": get_setting("broadcast_privacy", "unlisted"),
            "version": retroarch_version()}


# --- Fila --------------------------------------------------------------------------

def _insert(db, live_id, reason, replay=0):
    stamp = now()
    return db.execute("INSERT OR IGNORE INTO broadcasts (live_match_id, reason, replay, created_at, updated_at) "
                      "VALUES (?, ?, ?, ?, ?)", (live_id, reason, replay, stamp, stamp)).rowcount


_UNQUEUED = ("SELECT m.id FROM live_matches m WHERE m.status = 'live' AND m.verified = 1 AND m.is_test = 0 "
             "AND m.hidden = 0 AND m.started_at >= ? AND NOT EXISTS (SELECT 1 FROM broadcasts b "
             "WHERE b.live_match_id = m.id) ")


def queue_matches(db):
    """Entram na fila sozinhas as partidas ao vivo (verificadas, visíveis): os jogos
    de campeonato (com o "broadcast_auto") e as dos amistosos com "Transmissão com o
    YouTube" ainda aceitos (as partidas ficam ligadas a eles até alguém sair da sala)."""
    if get_setting("broadcast_auto", "1") == "1":
        for row in db.execute(_UNQUEUED + "AND m.tournament_match_id IS NOT NULL", (_ago(QUEUE_WINDOW),)).fetchall():
            _insert(db, row["id"], "campeonato")
    for row in db.execute(_UNQUEUED + "AND m.friendly_id IN (SELECT id FROM friendly_matches "
                          "WHERE youtube = 1 AND status = 'accepted')", (_ago(QUEUE_WINDOW),)).fetchall():
        _insert(db, row["id"], "amistoso")


def get_for_match(db, live_id):
    return db.execute("SELECT * FROM broadcasts WHERE live_match_id = ?", (live_id,)).fetchone()


def request_broadcast(db, live_id):
    """Administrador: "Transmitir" no card. Ao vivo, a partida vai ao vivo; encerrada
    (campeonato que não foi ao ar, amistoso, partida livre), vai como reprise: o
    trecho do card no replay do Stream ao vivo (replay_frames), se ele ainda
    estiver no servidor. (ok, mensagem)."""
    match = db.execute("SELECT * FROM live_matches WHERE id = ?", (live_id,)).fetchone()
    if match is None:
        return False, "Partida não encontrada."
    if match["status"] not in ("live", "finished"):
        return False, "Só dá para transmitir uma partida ao vivo ou encerrada."
    replay = int(match["status"] == "finished")
    if replay and find_session(db, match) is None:
        return False, "O replay desta partida não está no servidor: não dá para transmitir a reprise."
    row = get_for_match(db, live_id)
    if row is None:
        _insert(db, live_id, "admin", replay)
    elif row["status"] in ("cancelled", "failed"):
        db.execute("UPDATE broadcasts SET status = 'queued', reason = 'admin', replay = ?, agent_id = NULL, "
                   "session_id = NULL, start_frame = NULL, stop_frame = NULL, youtube_id = NULL, youtube_url = NULL, "
                   "error = '', assigned_at = NULL, started_at = NULL, ended_at = NULL, updated_at = ? WHERE id = ?",
                   (replay, now(), row["id"]))
    else:
        return False, "Esta partida já está na transmissão (%s)." % STATUS_LABELS[row["status"]].lower()
    return True, ("Reprise da partida na fila da transmissão no YouTube" if replay else
                  "Partida na fila da transmissão no YouTube") + ": começa em alguns segundos, se houver um broadcaster livre."


def cancel_broadcast(db, broadcast_id):
    """Para a transmissão: a da fila sai dela; a que está rodando para já (stop_frame 0)."""
    row = db.execute("SELECT * FROM broadcasts WHERE id = ?", (broadcast_id,)).fetchone()
    if row is None or row["status"] not in ("queued",) + ACTIVE:
        return False
    db.execute("UPDATE broadcasts SET status = 'cancelled', stop_frame = CASE WHEN ? THEN 0 ELSE stop_frame END, "
               "ended_at = CASE WHEN ? THEN ? ELSE ended_at END, updated_at = ? WHERE id = ?",
               (int(row["status"] in ACTIVE), int(row["status"] == "queued"), now(), now(), row["id"]))
    return True


# --- O que o agente precisa --------------------------------------------------------

def find_session(db, match):
    """O Stream ao vivo que tem a partida: começado antes do card (com 1 min de
    folga), com o mesmo jogo da sala e todos os jogadores do card. Partida ao
    vivo: a sessão ao vivo (None enquanto não aparecer - o cabeçalho com os nomes
    chega no 1º envio). Encerrada (reprise): a que ainda estava no ar quando a
    partida começou, com o replay ainda no servidor."""
    players = _nicks(json.loads(match["players_json"] or "[]"))
    if not players:
        return None
    replay = match["status"] != "live"
    if not replay and match["reconnect_session"]:
        # Reaberta pelo Reconectar: a sessão nova começou depois do card - a que
        # continua o replay escolhido (live_sessions.resume_of).
        for row in db.execute("SELECT session_id, game_name, player_names FROM live_sessions "
                              "WHERE resume_of = ? AND status = 'live' ORDER BY started_at DESC LIMIT 5",
                              (match["reconnect_session"],)).fetchall():
            if _session_fits(row, match, players):
                return row["session_id"]
    for row in db.execute("SELECT session_id, game_name, player_names, status, stored_name, ended_at FROM live_sessions "
                          "WHERE started_at <= ? %s ORDER BY started_at DESC LIMIT 20"
                          % ("" if replay else "AND status = 'live'"),
                          (_shift(match["started_at"], timedelta(minutes=1)),)).fetchall():
        if not row["game_name"]:
            continue
        if replay:
            if row["status"] != "live" and (row["ended_at"] or "") < match["started_at"]:
                continue  # terminou antes da partida
            if not (Path(current_app.config["LIVE_DIR"]) / row["stored_name"]).is_file():
                continue  # replay apagado (limpeza dos replays antigos)
        if _session_fits(row, match, players):
            return row["session_id"]
    return None


def _session_fits(row, match, players):
    """A sessão é do mesmo jogo da sala e tem todos os jogadores do card?"""
    if not row["game_name"]:
        return False
    if match["room"] and row["game_name"].casefold() != match["room"].casefold():
        return False
    return players <= _nicks((row["player_names"] or "").split(","))


def reconnected(db, match, session_id):
    """A transmissão desta partida é a de uma partida retomada pelo Reconectar na
    sessão session_id (ela continua um replay) - não um card novo jogado nela
    depois, que tem o próprio começo (setup_frame)?"""
    if not session_id:
        return False
    row = db.execute("SELECT resume_of FROM live_sessions WHERE session_id = ?", (session_id,)).fetchone()
    if row is None or not row["resume_of"]:
        return False
    return bool(match["reconnect_session"] or match["frame_base"] or not match["setup_frame"])


def start_frame(match):
    """O começo do card (fork novo: a tela de configuração, o "Repeat" ou o
    pontapé - o state save do host é dali) ou LEAD_FRAMES antes do pontapé; a
    partida retomada pelo Reconectar, 0: ela só vai ao ar pelo state do 1º quadro
    ao vivo (_checkpoint), que o broadcaster carrega no lugar do avanço."""
    if match["frame_base"] or match["reconnect_session"]:
        return 0
    if match["setup_frame"]:
        return match["setup_frame"]
    return max(0, (match["kickoff_frame"] or 0) - LEAD_FRAMES)


def replay_frames(db, match):
    """A reprise só do card (o replay pode ter várias partidas da mesma sala -
    Walter, 2026-12-15): (começo, parada) no replay da sessão em que ele começou.
    O começo é o do card (setup_frame, ou LEAD_FRAMES antes do pontapé); a parada,
    TAIL_FRAMES depois do último quadro informado. Partida que caiu e foi retomada
    pelo Reconectar (frame_base/reconnect_session): os quadros depois da queda são
    de outra sessão - vai até o fim do replay (a queda), sem parada."""
    start = match["setup_frame"] or max(0, (match["kickoff_frame"] or 0) - LEAD_FRAMES)
    if match["frame_base"] or match["reconnect_session"]:
        return start, None
    stop = stop_frame(db, match)
    return start, (stop if stop - TAIL_FRAMES > start else None)


def _checkpoint(db, broadcast, match):
    """O state save do começo do card que o broadcaster carrega (o quadro dele,
    a chave em /spectate/<sessão>/checkpoint) - 0: avança rápido até start_frame.
    A partida retomada pelo Reconectar: o do 1º quadro ao vivo (RECONNECT_CARD).
    A reprise: o do começo do card, se ainda estiver no servidor (CHECKPOINT_KEEP)."""
    from .spectate import has_checkpoint
    if broadcast["replay"]:
        card = match["setup_frame"]
        return card if card and broadcast["start_frame"] == card and has_checkpoint(
            broadcast["session_id"], card) else 0
    if reconnected(db, match, broadcast["session_id"]):
        return RECONNECT_CARD if has_checkpoint(broadcast["session_id"], RECONNECT_CARD) else 0
    if not match["setup_frame"] or broadcast["start_frame"] != match["setup_frame"]:
        return 0
    return match["setup_frame"] if has_checkpoint(broadcast["session_id"], match["setup_frame"]) else 0


def _ending(match):
    """O vídeo de encerramento: "fim" só para a partida que terminou no apito."""
    return "fim" if match is not None and match["status"] == "finished" else "interrompida"


def stop_frame(db, match):
    top = db.execute("SELECT COALESCE(MAX(frame), 0) AS frame FROM live_match_reports WHERE live_match_id = ?",
                     (match["id"],)).fetchone()["frame"]
    return max(0, top - (match["frame_base"] or 0)) + TAIL_FRAMES


def _iso_entry(ref, name, filename, md5, size, url, content_id):
    if not (md5 and url and filename):
        return None  # ainda sem o archive.org (ou sem conferência): o agente espera
    return {"ref": ref, "name": name, "file": filename, "md5": md5.lower(), "size": size or 0, "url": url,
            "content_id": content_id or ""}


def _tournament_iso(db, tournament_id):
    row = db.execute("SELECT i.*, t.name FROM tournament_isos i JOIN tournaments t ON t.id = i.tournament_id "
                     "WHERE i.tournament_id = ?", (tournament_id,)).fetchone()
    if row is None:
        return None
    return _iso_entry("torneio:%d" % tournament_id, row["name"], row["original_filename"], row["md5"],
                      row["file_size"], row["archive_url"], row["content_id"])


def _catalog_iso(db, catalog_id):
    row = db.execute("SELECT c.*, f.md5 AS f_md5, f.archive_url AS f_url, f.original_filename AS f_name, "
                     "f.file_size AS f_size, f.content_id AS f_content FROM catalog_isos c "
                     "LEFT JOIN files f ON f.id = c.file_id WHERE c.id = ?", (catalog_id,)).fetchone()
    if row is None:
        return None
    if row["file_id"]:
        return _iso_entry("cadastro:%d" % catalog_id, row["name"], row["f_name"], row["f_md5"], row["f_size"],
                          row["f_url"], row["f_content"])
    return _iso_entry("cadastro:%d" % catalog_id, row["name"], row["original_filename"], row["md5"],
                      row["file_size"], row["archive_url"], row["content_id"])


def iso_for_match(db, match):
    """A ISO da partida, do cadastro (campeonato ou amistosos): a do jogo de
    campeonato, a do amistoso, a ligada pelo admin/aprendida (iso_profiles), a
    do cadastro com a mesma ISO ou nome de arquivo, ou a de campeonato com a
    mesma ISO. None: o agente usa a que tiver com o nome da sala."""
    from .live import _catalog_iso as catalog_of
    if match["tournament_match_id"]:
        row = db.execute("SELECT s.tournament_id FROM tournament_matches m JOIN tournament_stages s ON s.id = m.stage_id "
                         "WHERE m.id = ?", (match["tournament_match_id"],)).fetchone()
        found = row and _tournament_iso(db, row["tournament_id"])
        if found:
            return found
    if match["friendly_id"]:
        row = db.execute("SELECT iso_tournament_id, iso_catalog_id FROM friendly_matches WHERE id = ?",
                         (match["friendly_id"],)).fetchone()
        if row and row["iso_tournament_id"]:
            found = _tournament_iso(db, row["iso_tournament_id"])
            if found:
                return found
        if row and row["iso_catalog_id"]:
            found = _catalog_iso(db, row["iso_catalog_id"])
            if found:
                return found
    profile = db.execute("SELECT tournament_id, catalog_iso_id FROM iso_profiles WHERE content_id = ? COLLATE NOCASE",
                         (match["content_id"],)).fetchone()
    if profile and profile["catalog_iso_id"]:
        found = _catalog_iso(db, profile["catalog_iso_id"])
        if found:
            return found
    catalog_id = catalog_of(db, match)
    if catalog_id:
        found = _catalog_iso(db, catalog_id)
        if found:
            return found
    if profile and profile["tournament_id"]:
        found = _tournament_iso(db, profile["tournament_id"])
        if found:
            return found
    row = db.execute("SELECT tournament_id FROM tournament_isos WHERE content_id = ? COLLATE NOCASE LIMIT 1",
                     (match["content_id"],)).fetchone() if match["content_id"] else None
    return _tournament_iso(db, row["tournament_id"]) if row else None


def all_isos(db):
    """O cadastro inteiro (campeonatos e amistosos liberados), para o agente
    manter as ISOs atualizadas: a mesma referência com outro MD5 = arquivo novo."""
    found = [_tournament_iso(db, row["tournament_id"]) for row in db.execute("SELECT tournament_id FROM tournament_isos")]
    found += [_catalog_iso(db, row["id"]) for row in db.execute(
        "SELECT id FROM catalog_isos WHERE is_active = 1 AND approved_at IS NOT NULL")]
    return [iso for iso in found if iso]


def _meta(db, match, replay=False):
    """Título, descrição e o link do card para a live no YouTube (reprise: a
    partida já encerrada, com "Reprise" e a data dela), e o que vai escrito nos
    melhores momentos (_highlight_meta)."""
    from .accounts import absolute_url
    from .live import card
    info = card(db, match)
    sides = [" / ".join(person["name"] for person in view["people"]) for view in info["teams"]]
    players = " x ".join(sides)
    context = " - ".join(info["context"])
    highlight = {"title": _clean(players, HIGHLIGHT_TEXT), "context": _clean(context, HIGHLIGHT_TEXT),
                 # LOCAL, VISITA (a ordem do placar que o RetroArch marca); "" = time desconhecido
                 "teams": [_clean(view["name"], 40) if view["known"] else "" for view in info["teams"]],
                 # os jogadores de cada lado: no lugar do time desconhecido
                 "players": [_clean(side, 40) for side in sides],
                 "site": urlparse(absolute_url("/")).netloc}
    version = settings()["version"]
    title = ("Reprise: " if replay else "") + players
    for extra in (context, "WE Camp"):
        if extra and len(title) + 3 + len(extra) <= TITLE_MAX:
            title += " | " + extra
    card_url = absolute_url(url_for("live.index", partida=match["id"]))
    if replay:
        lines = ["Reprise da partida de %s: %s%s" % (info["when"], players, " - " + context if context else ""), "",
                 "Partida do portal WE Camp, jogada no emulador RetroArch TIERES V.%s com Kaillera Netplay." % version,
                 "", "Portal WE Camp: " + absolute_url("/"), "Placar da partida: " + card_url]
    else:
        lines = [players + (" - " + context if context else ""), "",
                 "Partida transmitida ao vivo pelo portal WE Camp, jogada no emulador RetroArch TIERES V.%s "
                 "com Kaillera Netplay." % version, "",
                 "Portal WE Camp: " + absolute_url("/"),
                 "Placar ao vivo da partida: " + card_url]
    return _clean(title, TITLE_MAX), _clean("\n".join(lines), 4900), card_url, highlight


def _start_job(db, broadcast, match):
    title, description, card_url, highlight = _meta(db, match, bool(broadcast["replay"]))
    return {"id": broadcast["id"], "action": "start", "session_id": broadcast["session_id"], "room": match["room"],
            "game_file": _file_name(match), "start_frame": broadcast["start_frame"],
            # O state save do começo do card (0 = sem ele: avançar até start_frame).
            "checkpoint": _checkpoint(db, broadcast, match),
            # Partida que terminou antes de o agente confirmar, ou a reprise: o quadro do fim
            # já vem aqui (reprise sem ele - Reconectar: vai até o fim do replay).
            "stop_frame": broadcast["stop_frame"], "replay": bool(broadcast["replay"]), "title": title,
            # Os nicks na ordem da sala (P1, P2...: os números em cima dos jogadores no jogo),
            # para o agente escrever no overlay do vídeo.
            "players": json.loads(match["players_json"] or "[]"),
            # Já se sabe como acabou (a reprise, ou a partida que terminou antes): o vídeo do fim.
            "ending": _ending(match) if broadcast["replay"] or match["status"] != "live" else None,
            "description": description, "privacy": settings()["privacy"], "card_url": card_url,
            "iso": iso_for_match(db, match),
            # Melhores momentos: o agente grava a partida e corta os gols (o que vai escrito no vídeo).
            "highlight": highlight}


def _file_name(match):
    from .live import _file_name as file_name
    return file_name(match)


# --- API do agente -----------------------------------------------------------------

def _agent():
    header = request.headers.get("Authorization", "")
    token = header[7:].strip() if header.startswith("Bearer ") else ""
    if not token:
        return None
    return get_db().execute("SELECT * FROM broadcast_agents WHERE token_hash = ?", (_hash(token),)).fetchone()


def _apply_reports(db, agent, jobs):
    """O que o agente conta das transmissões dele: começou (live, com o link
    do YouTube), acabou (ended) ou deu erro (failed)."""
    reported = set()
    for job in jobs:
        try:
            job_id = int(job.get("id"))
        except (TypeError, ValueError):
            continue
        row = db.execute("SELECT * FROM broadcasts WHERE id = ? AND agent_id = ?", (job_id, agent["id"])).fetchone()
        if row is None:
            continue
        reported.add(job_id)
        state = str(job.get("state") or "")
        youtube_id = str(job.get("youtube_id") or "")[:32] or row["youtube_id"]
        youtube_url = str(job.get("youtube_url") or "")[:200] or row["youtube_url"]
        error = str(job.get("error") or "")[:1000]
        stamp = now()
        if state in ("starting", "live") and row["status"] in ACTIVE:
            db.execute("UPDATE broadcasts SET status = ?, youtube_id = ?, youtube_url = ?, "
                       "started_at = CASE WHEN ? = 'live' THEN COALESCE(started_at, ?) ELSE started_at END, "
                       "updated_at = ? WHERE id = ?",
                       ("live" if state == "live" else row["status"], youtube_id, youtube_url, state, stamp, stamp,
                        job_id))
        elif state in ("ended", "failed"):
            status = row["status"] if row["status"] in ("cancelled", "done", "failed") else (
                "done" if state == "ended" else "failed")
            db.execute("UPDATE broadcasts SET status = ?, youtube_id = ?, youtube_url = ?, error = ?, "
                       "ended_at = COALESCE(ended_at, ?), updated_at = ? WHERE id = ?",
                       (status, youtube_id, youtube_url, error or row["error"], stamp, stamp, job_id))
        else:
            db.execute("UPDATE broadcasts SET youtube_id = ?, youtube_url = ?, updated_at = ? WHERE id = ?",
                       (youtube_id, youtube_url, stamp, job_id))
    return reported


def _stop_at(db, row, match):
    """O quadro em que a transmissão para (guardado na 1ª vez)."""
    if row["stop_frame"] is not None:
        return row["stop_frame"]
    stop = stop_frame(db, match) if match is not None else 0
    db.execute("UPDATE broadcasts SET stop_frame = ?, updated_at = ? WHERE id = ?", (stop, now(), row["id"]))
    return stop


def _live_waiting(db):
    """Uma partida ao vivo esperando vaga, já com o Stream ao vivo dela."""
    for row in db.execute("SELECT m.* FROM broadcasts b JOIN live_matches m ON m.id = b.live_match_id "
                          "WHERE b.status = 'queued' AND b.replay = 0 AND m.status = 'live'").fetchall():
        if find_session(db, row):
            return True
    return False


def _actions(db, agent, reported):
    """Para cada transmissão do agente: parar (o card terminou ou foi cancelada);
    as perdidas (não falou delas há LOST) falham; uma reprise dá a vaga a uma
    partida ao vivo; e, com vaga, as próximas da fila (as ao vivo antes das reprises)."""
    actions = []
    running = []
    for row in db.execute("SELECT * FROM broadcasts WHERE agent_id = ? AND status IN ('assigned', 'live', 'cancelled') "
                          "AND ended_at IS NULL ORDER BY id", (agent["id"],)).fetchall():
        lost = row["id"] not in reported and (row["updated_at"] or "") < _ago(LOST)
        if row["status"] == "cancelled":
            if row["id"] in reported:
                actions.append({"id": row["id"], "action": "stop", "stop_frame": 0, "ending": "interrompida"})
            elif lost:
                db.execute("UPDATE broadcasts SET ended_at = ?, updated_at = ? WHERE id = ?", (now(), now(), row["id"]))
            continue
        if lost:
            db.execute("UPDATE broadcasts SET status = 'failed', error = 'O broadcaster deixou de informar esta "
                       "transmissão.', ended_at = ?, updated_at = ? WHERE id = ?", (now(), now(), row["id"]))
            continue
        running.append(row)
        match = db.execute("SELECT * FROM live_matches WHERE id = ?", (row["live_match_id"],)).fetchone()
        if match is not None and row["id"] not in reported:
            # Dada há pouco e o agente ainda não confirmou: manda de novo (a resposta pode ter se perdido).
            actions.append(_start_job(db, row, match))
        if (match is None or match["status"] != "live") and not row["replay"]:
            # (A reprise já recebeu a parada no start - replay_frames; sem ela, o RetroArch
            # sai sozinho quando o replay acaba.)
            actions.append({"id": row["id"], "action": "stop", "stop_frame": _stop_at(db, row, match),
                            "ending": _ending(match)})
    slots = agent["slots"] if agent["slots"] is not None else 1
    free = max(0, slots - len(running))
    if not free and _live_waiting(db):
        # Uma vaga só e uma partida ao vivo esperando: a reprise em andamento para.
        replays = [row for row in running if row["replay"]]
        if replays:
            row = replays[0]
            db.execute("UPDATE broadcasts SET status = 'cancelled', stop_frame = 0, error = 'Interrompida para "
                       "transmitir uma partida ao vivo.', updated_at = ? WHERE id = ?", (now(), row["id"]))
            actions = [a for a in actions if a["id"] != row["id"]]
            actions.append({"id": row["id"], "action": "stop", "stop_frame": 0, "ending": "interrompida"})
    for row in db.execute("SELECT * FROM broadcasts WHERE status = 'queued' "
                          "ORDER BY replay, reason = 'admin' DESC, created_at, id").fetchall():
        match = db.execute("SELECT * FROM live_matches WHERE id = ?", (row["live_match_id"],)).fetchone()
        if match is None or (match["status"] != "live" and not row["replay"]):
            db.execute("UPDATE broadcasts SET status = 'cancelled', error = 'A partida terminou antes de a transmissão "
                       "começar.', ended_at = ?, updated_at = ? WHERE id = ?", (now(), now(), row["id"]))
            continue
        if not free:
            continue
        session_id = find_session(db, match)
        if session_id is None:
            if row["replay"]:
                db.execute("UPDATE broadcasts SET status = 'failed', error = 'O replay da partida não está mais no "
                           "servidor.', ended_at = ?, updated_at = ? WHERE id = ?", (now(), now(), row["id"]))
            continue  # ao vivo: o Stream ao vivo da partida ainda não chegou - fica na fila
        if not row["replay"] and reconnected(db, match, session_id):
            from .spectate import has_checkpoint
            if not has_checkpoint(session_id, RECONNECT_CARD):
                if (row["updated_at"] or "") >= _ago(RECONNECT_WAIT):
                    continue  # o state do 1º quadro ao vivo ainda subindo do PC do host
                # Sem ele, do quadro 0 sairia o boot e os menus do jogo com os comandos da partida.
                db.execute("UPDATE broadcasts SET status = 'failed', session_id = ?, error = 'O PC do host não "
                           "mandou o state da partida retomada pelo Reconectar (RetroArch TIERES antigo?): sem ele "
                           "o vídeo sairia errado.', ended_at = ?, updated_at = ? WHERE id = ?",
                           (session_id, now(), now(), row["id"]))
                continue
        elif not row["replay"] and _waits_checkpoint(match, session_id):
            continue  # o state save do começo do card ainda subindo do PC do host
        stamp = now()
        # Reprise: só o card, do começo dele (state save ou avanço rápido) até o fim (replay_frames).
        first, stop = replay_frames(db, match) if row["replay"] else (start_frame(match), row["stop_frame"])
        db.execute("UPDATE broadcasts SET status = 'assigned', agent_id = ?, session_id = ?, start_frame = ?, "
                   "stop_frame = ?, assigned_at = ?, updated_at = ? WHERE id = ?",
                   (agent["id"], session_id, first, stop, stamp, stamp, row["id"]))
        actions.append(_start_job(db, db.execute("SELECT * FROM broadcasts WHERE id = ?", (row["id"],)).fetchone(), match))
        free -= 1
    return actions


def _waits_checkpoint(match, session_id):
    """Card com começo (fork novo) cujo state save ainda não chegou, há menos de CHECKPOINT_WAIT."""
    from .spectate import has_checkpoint
    if not match["setup_frame"] or match["frame_base"] or match["reconnect_session"]:
        return False
    return not has_checkpoint(session_id, match["setup_frame"]) and match["started_at"] >= _ago(CHECKPOINT_WAIT)


def requeue_reconnected(db):
    """A transmissão que acabou com a queda (o Stream ao vivo do host terminou)
    volta para a fila quando a partida retomada pelo Reconectar aparece na
    sessão nova: o agente cria outra live e o broadcaster começa pelo state do
    1º quadro ao vivo. A cancelada pelo administrador fica cancelada."""
    for row in db.execute(
            "SELECT b.id AS broadcast_id, b.session_id AS broadcast_session, m.* FROM broadcasts b "
            "JOIN live_matches m ON m.id = b.live_match_id WHERE b.status IN ('done', 'failed') AND b.replay = 0 "
            "AND b.ended_at IS NOT NULL AND b.ended_at < ? AND m.status = 'live' AND m.reconnect_session IS NOT NULL "
            "AND m.reconnecting_at IS NULL AND m.is_test = 0 AND m.hidden = 0",
            (_ago(REQUEUE_AFTER),)).fetchall():
        session_id = find_session(db, row)
        if session_id is None or session_id == row["broadcast_session"] or not reconnected(db, row, session_id):
            continue
        db.execute("UPDATE broadcasts SET status = 'queued', agent_id = NULL, session_id = NULL, start_frame = NULL, "
                   "stop_frame = NULL, youtube_id = NULL, youtube_url = NULL, error = '', assigned_at = NULL, "
                   "started_at = NULL, ended_at = NULL, updated_at = ? WHERE id = ?", (now(), row["broadcast_id"]))


# --- Ligar e desligar o broadcaster sozinho -------------------------------------------
#
# Cada broadcaster tem o próprio cadastro (Walter, 2026-12-17): com "power_auto", o site
# manda o PC desligar depois de idle_minutes sem nada para transmitir (a resposta do
# poll, "power": "shutdown") e o liga de novo com o pacote mágico (Wake on LAN pela
# porta do roteador) quando entra uma partida na fila. Desligado, ele não consulta o
# site: quem monta a fila e acorda o PC é o placar que chega (live.api_match).
# O agente diz em "ocupado" o que não pode ser interrompido (Jenkins, downloads...).

WAKE_EVERY = 30       # segundos entre os pacotes, até o agente consultar o site...
WAKE_TRIES = 10       # ... no máximo 5 minutos (o PC pode ainda estar desligando)
WAKE_RUNNING = timedelta(seconds=2 * WAKE_EVERY)  # já há um envio em andamento
WAKE_BURST = 10       # pacotes por vez (UDP: um pode se perder)
IDLE_MINUTES = (10, 24 * 60)


def parse_mac(text):
    """"f0:00:00:00:00:01" (ou com "-", ou sem nada) -> em minúsculas com ":"; None se não é um MAC."""
    digits = re.sub(r"[\s:.-]", "", text or "").lower()
    if not re.fullmatch(r"[0-9a-f]{12}", digits):
        return None
    return ":".join(digits[i:i + 2] for i in range(0, 12, 2))


def magic_packet(mac):
    return b"\xff" * 6 + bytes.fromhex(mac.replace(":", "")) * 16


def send_wake(mac, host, port):
    """Manda a rajada do pacote mágico ao roteador. OSError se o endereço não resolve."""
    address = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM)[0][4]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for _ in range(WAKE_BURST):
            sock.sendto(magic_packet(mac), address)


def _awake(agent):
    return bool(agent["last_seen_at"]) and agent["last_seen_at"] >= _ago(ONLINE) and not agent["shutdown_at"]


def _can_wake(agent):
    return bool(agent["wol_mac"] and agent["wol_host"] and agent["wol_port"])


def _wake_loop(app, agent_id):
    """Pacotes a cada WAKE_EVERY até o broadcaster consultar o site."""
    for attempt in range(WAKE_TRIES):
        if attempt:
            time.sleep(WAKE_EVERY)
        with app.app_context():
            db = get_db()
            agent = db.execute("SELECT * FROM broadcast_agents WHERE id = ?", (agent_id,)).fetchone()
            if agent is None or _awake(agent) or not _can_wake(agent):
                return
            db.execute("UPDATE broadcast_agents SET wake_sent_at = ? WHERE id = ?", (now(), agent_id))
            db.commit()
            try:
                send_wake(agent["wol_mac"], agent["wol_host"], agent["wol_port"])
            except OSError as error:
                app.logger.warning("Wake on LAN do broadcaster %s: %s", agent["name"], error)


def start_wake(db, agent):
    """Começa a acordar o broadcaster (em segundo plano). False: já está nisso."""
    if agent["wake_sent_at"] and agent["wake_sent_at"] >= _ago(WAKE_RUNNING):
        return False
    db.execute("UPDATE broadcast_agents SET wake_sent_at = ? WHERE id = ?", (now(), agent["id"]))
    db.commit()
    threading.Thread(target=_wake_loop, args=(current_app._get_current_object(), agent["id"]), daemon=True,
                     name="broadcaster-wake").start()
    return True


def wake_for_queue(db):
    """Há partida na fila sem broadcaster ligado com vaga: acorda um dos desligados."""
    agents = db.execute("SELECT * FROM broadcast_agents").fetchall()
    asleep = [agent for agent in agents if agent["power_auto"] and _can_wake(agent) and not _awake(agent)]
    if not asleep:
        return False
    queue_matches(db)
    requeue_reconnected(db)
    db.commit()
    if not db.execute("SELECT 1 FROM broadcasts b JOIN live_matches m ON m.id = b.live_match_id "
                      "WHERE b.status = 'queued' AND (b.replay = 1 OR m.status = 'live') LIMIT 1").fetchone():
        return False
    awake = [agent for agent in agents if _awake(agent)]
    running = sum(db.execute("SELECT COUNT(*) FROM broadcasts WHERE agent_id = ? AND status IN ('assigned', 'live')",
                             (agent["id"],)).fetchone()[0] for agent in awake)
    if sum(agent["slots"] for agent in awake) > running:
        return False
    # (Mais de um: o que foi chamado há mais tempo - se um não responde, o próximo tenta.)
    return start_wake(db, min(asleep, key=lambda agent: agent["wake_sent_at"] or ""))


def wake_for_market(db):
    """Há ISO de mercado (team_editor/market.py) esperando um broadcaster desligado: acorda o PC."""
    for agent in db.execute("SELECT * FROM broadcast_agents WHERE power_auto = 1 AND id IN (SELECT agent_id FROM editor_sources "
                            "WHERE status = 'ready' AND agent_state = 'waiting')").fetchall():
        if _can_wake(agent) and not _awake(agent):
            start_wake(db, agent)


def _shutdown_due(db, agent, status, jobs, actions):
    """Atualiza desde quando o broadcaster está à toa; True: passou do tempo dele, pode desligar."""
    busy = bool(jobs or actions or status.get("ocupado")) or db.execute(
        "SELECT 1 FROM broadcasts WHERE status IN ('queued', 'assigned', 'live') LIMIT 1").fetchone() is not None
    if busy or not agent["idle_since"]:
        db.execute("UPDATE broadcast_agents SET idle_since = ? WHERE id = ?", (now(), agent["id"]))
        return False
    # Sem o Wake on LAN cadastrado ele não voltaria; o agente antigo não sabe desligar.
    if not agent["power_auto"] or not _can_wake(agent) or status.get("desliga") is not True:
        return False
    if agent["idle_since"] > _ago(timedelta(minutes=agent["idle_minutes"])):
        return False
    db.execute("UPDATE broadcast_agents SET shutdown_at = ?, idle_since = NULL WHERE id = ?", (now(), agent["id"]))
    return True


def _power_form(form):
    """Os campos de energia do cadastro -> (valores, erro)."""
    auto = int(form.get("power_auto") == "1")
    raw_mac, host = (form.get("wol_mac") or "").strip(), (form.get("wol_host") or "").strip()
    mac = parse_mac(raw_mac) if raw_mac else ""
    if mac is None:
        return None, "O endereço MAC precisa ter 12 dígitos hexadecimais, como f0:00:00:00:00:01."
    if host and not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?", host):
        return None, "Endereço do roteador inválido: informe só o domínio ou o IP, sem http:// nem porta."
    try:
        port, minutes = int(form.get("wol_port") or 9), int(form.get("idle_minutes") or 60)
    except ValueError:
        return None, "A porta e os minutos precisam ser números."
    if not 1 <= port <= 65535:
        return None, "A porta precisa estar entre 1 e 65535."
    if not IDLE_MINUTES[0] <= minutes <= IDLE_MINUTES[1]:
        return None, "O tempo sem partidas precisa ficar entre %d minutos e 24 horas." % IDLE_MINUTES[0]
    if auto and not (mac and host):
        return None, "Para desligar sozinho, informe o MAC e o endereço do roteador: sem eles o site não consegue ligar o PC de novo."
    return (auto, minutes, mac, host, port), None


def _save_power(db, agent_id, values):
    db.execute("UPDATE broadcast_agents SET power_auto = ?, idle_minutes = ?, wol_mac = ?, wol_host = ?, wol_port = ?, "
               "idle_since = ? WHERE id = ?", (*values, now(), agent_id))


@api_bp.post("/poll")
def api_poll():
    """O agente, a cada POLL_SECONDS: JSON {version, slots, status, jobs: [{id,
    state, youtube_id, youtube_url, error}]} -> {jobs: [start/stop], power: "shutdown"
    quando é para desligar o PC (_shutdown_due)}."""
    agent = _agent()
    if agent is None:
        return jsonify(ok=0, error="invalid_token"), 401
    data = request.get_json(silent=True) or {}
    db = get_db()
    slots = data.get("slots")
    slots = slots if isinstance(slots, int) and 0 <= slots <= 8 else agent["slots"]
    status = data.get("status") if isinstance(data.get("status"), dict) else {}
    if not _awake(agent):  # ligou agora (ou voltou): o tempo à toa conta daqui
        db.execute("UPDATE broadcast_agents SET idle_since = ?, shutdown_at = NULL WHERE id = ?", (now(), agent["id"]))
    db.execute("UPDATE broadcast_agents SET last_seen_at = ?, version = ?, slots = ?, status_json = ? WHERE id = ?",
               (now(), str(data.get("version") or "")[:40], slots, json.dumps(status)[:4000], agent["id"]))
    agent = db.execute("SELECT * FROM broadcast_agents WHERE id = ?", (agent["id"],)).fetchone()
    jobs = data.get("jobs") if isinstance(data.get("jobs"), list) else []
    reported = _apply_reports(db, agent, [job for job in jobs if isinstance(job, dict)])
    expire_highlights(db)
    queue_matches(db)
    requeue_reconnected(db)
    actions = _actions(db, agent, reported)
    # O agente antigo não sabe guardar as ISOs de mercado: elas esperam no site.
    market_isos = market.for_agent(db, agent["id"]) if status.get("mercado") is True else []
    shutdown = _shutdown_due(db, agent, status, jobs, actions or market_isos)
    db.commit()
    return jsonify(ok=1, jobs=actions, market=market_isos, poll_seconds=POLL_SECONDS, **({"power": "shutdown"} if shutdown else {}))


# --- ISOs de mercado (team_editor/market.py) ----------------------------------------

@api_bp.get("/mercado/<key>")
def api_market_part(key):
    """Uma parte (market.PART bytes a partir de "pos") da ISO de mercado que este broadcaster vai guardar."""
    agent = _agent()
    if agent is None:
        return jsonify(ok=0, error="invalid_token"), 401
    path = market.path_of(current_app, key)
    if key not in {item["key"] for item in market.for_agent(get_db(), agent["id"]) if item["action"] == "store"} or not path.exists():
        return jsonify(ok=0, error="unknown_iso"), 404
    with path.open("rb") as file:
        file.seek(max(request.args.get("pos", 0, type=int), 0))
        return Response(file.read(market.PART), mimetype="application/octet-stream")


@api_bp.post("/mercado/<key>")
def api_market_report(key):
    """O agente conta o que fez: {state: "stored", md5} | {state: "dropped"} | {state: "error", error}."""
    agent = _agent()
    if agent is None:
        return jsonify(ok=0, error="invalid_token"), 401
    data = request.get_json(silent=True) or {}
    if not market.agent_report(get_db(), current_app, agent["id"], key, data.get("state"), str(data.get("md5") or "").lower(),
                               data.get("error") or ""):
        return jsonify(ok=0, error="unknown_iso"), 404
    return jsonify(ok=1)


@api_bp.get("/isos")
def api_isos():
    if _agent() is None:
        return jsonify(ok=0, error="invalid_token"), 401
    return jsonify(ok=1, isos=all_isos(get_db()))


# --- Melhores momentos ---------------------------------------------------------------

def _highlights_dir():
    return Path(current_app.config["HIGHLIGHTS_DIR"])


def _drop_highlight_file(name):
    if name:
        (_highlights_dir() / name).unlink(missing_ok=True)


def expire_highlights(db):
    """Apaga os melhores momentos vencidos (HIGHLIGHT_KEEP): o vídeo e a linha. A cada
    consulta do agente e a cada envio - sem o broadcaster ligado, na próxima vez que ele ligar.
    Publicado no Instagram, no Threads ou no Facebook, a linha fica (sem o vídeo): o "Ver no ..." do card continua."""
    for row in db.execute("SELECT id, stored_name, instagram_url, threads_url, facebook_url FROM broadcast_highlights "
                          "WHERE expires_at <= ? AND (stored_name != '' OR (instagram_url = '' AND threads_url = '' "
                          "AND facebook_url = ''))", (now(),)).fetchall():
        _drop_highlight_file(row["stored_name"])
        if row["instagram_url"] or row["threads_url"] or row["facebook_url"]:
            db.execute("UPDATE broadcast_highlights SET stored_name = '', size = 0, public_token = '' WHERE id = ?",
                       (row["id"],))
        else:
            db.execute("DELETE FROM broadcast_highlights WHERE id = ?", (row["id"],))


def _store_highlight(upload):
    """O MP4 do agente em HIGHLIGHTS_DIR, sem passar de HIGHLIGHT_MAX_BYTES. Devolve
    (nome, tamanho) ou (None, motivo)."""
    folder = _highlights_dir()
    folder.mkdir(parents=True, exist_ok=True)
    name = "%s.mp4" % secrets.token_hex(12)
    path = folder / name
    size = 0
    head = b""
    try:
        with open(path, "wb") as out:
            while chunk := upload.stream.read(1024 * 1024):
                size += len(chunk)
                if size > HIGHLIGHT_MAX_BYTES:
                    raise ValueError("o vídeo passou de %d MB" % (HIGHLIGHT_MAX_BYTES // 1024 ** 2))
                if len(head) < 12:
                    head += chunk[:12]
                out.write(chunk)
        if head[4:8] != b"ftyp":
            raise ValueError("não é um MP4")
    except (OSError, ValueError) as error:
        path.unlink(missing_ok=True)
        return None, str(error)
    return name, size


@api_bp.get("/destaques/<int:broadcast_id>/gols")
def api_highlight_goals(broadcast_id):
    """Os gols da partida para as legendas dos melhores momentos (o agente pede na montagem,
    depois do fim): {"sides": [[gol, ...] do local, [...] do visitante]}, cada lado na ordem
    dos gols (o n-ésimo gol do lado = o placar n dele no marks), cada gol {"scorer": "Rivaldo 28'",
    "assist": "Assistência: Redonda" ou ""} - gol contra: "Gol contra de X"; pênalti: "(pênalti)" -
    e "pens": o placar da disputa de pênaltis [LOCAL, VISITA] (null sem ela); "score": o placar
    final [LOCAL, VISITA] (a abertura do vídeo)."""
    from .live import player_label
    if _agent() is None:
        return jsonify(ok=0, error="invalid_token"), 401
    db = get_db()
    row = db.execute("SELECT m.state_json FROM broadcasts b JOIN live_matches m ON m.id = b.live_match_id "
                     "WHERE b.id = ?", (broadcast_id,)).fetchone()
    if row is None:
        return jsonify(ok=0, error="unknown_broadcast"), 404
    try:
        state = json.loads(row["state_json"] or "{}")
    except ValueError:
        state = {}
    sides = []
    teams = (state.get("teams") or [])[:2]
    score = [int(team.get("goals") or 0) for team in teams] if len(teams) == 2 else None
    for team in teams:
        goals = []
        for item in (team.get("scorers") or [])[:99]:
            name = player_label(item[0] if item else "")
            minute = item[1] if len(item) > 1 else ""
            other = player_label(item[2] if len(item) > 2 else "")
            kind = item[3] if len(item) > 3 else ""
            when = " %s'" % minute if minute not in ("", None) else ""
            if kind == "og":  # o autor do gol contra vem no lugar da assistência
                goals.append({"scorer": "Gol contra de %s%s" % (other or name, when) if (other or name) else "Gol contra" + when,
                              "assist": ""})
            elif kind == "pen":
                goals.append({"scorer": "%s%s (pênalti)" % (name, when), "assist": ""})
            else:
                goals.append({"scorer": (name + when) if name else "", "assist": "Assistência: " + other if other else ""})
        sides.append(goals)
    while len(sides) < 2:
        sides.append([])
    # A disputa de pênaltis: o placar dela (LOCAL, VISITA) - null sem disputa.
    pens = state.get("pens")
    pens = [int(pens[0]), int(pens[1])] if isinstance(pens, list) and len(pens) == 2 else None
    return jsonify(ok=1, sides=sides, pens=pens, score=score)


@api_bp.post("/destaques/<int:broadcast_id>")
def api_highlights(broadcast_id):
    """O agente envia os melhores momentos da transmissão: multipart com "meta" (JSON:
    {goals, duration, cuts} - ou {error} quando a montagem falhou) e "video" (o MP4).
    Um por partida: o vídeo novo substitui o anterior; um erro não apaga um vídeo que já veio."""
    agent = _agent()
    if agent is None:
        return jsonify(ok=0, error="invalid_token"), 401
    db = get_db()
    expire_highlights(db)
    broadcast = db.execute("SELECT * FROM broadcasts WHERE id = ?", (broadcast_id,)).fetchone()
    if broadcast is None:
        db.commit()
        return jsonify(ok=0, error="unknown_broadcast"), 404
    try:
        # O agente (PowerShell 5.1, Set-Content -Encoding UTF8) grava o JSON com BOM.
        meta = json.loads((request.form.get("meta") or "{}").lstrip("\ufeff"))
    except ValueError:
        meta = {}
    meta = meta if isinstance(meta, dict) else {}
    live_id = broadcast["live_match_id"]
    old = db.execute("SELECT * FROM broadcast_highlights WHERE live_match_id = ?", (live_id,)).fetchone()
    upload = request.files.get("video")
    name, size, error = "", 0, _clean(meta.get("error"), 500)
    if upload is not None and upload.filename:
        stored, result = _store_highlight(upload)
        if stored is None:
            error = "O vídeo enviado foi recusado: %s." % result
        else:
            name, size, error = stored, result, ""
    elif not error:
        error = "O agente não enviou o vídeo."
    if not name and old is not None and old["stored_name"]:
        # Já há um vídeo desta partida (outra parte, ou a transmissão antes da reprise): fica.
        db.commit()
        return jsonify(ok=1, kept=1)
    try:
        goals = max(0, min(99, int(meta.get("goals") or 0)))
        duration = max(0.0, min(3600.0, float(meta.get("duration") or 0)))
    except (TypeError, ValueError):
        goals, duration = 0, 0.0
    stamp = now()
    expires = _shift(stamp, HIGHLIGHT_KEEP)
    from . import facebook, instagram, threads, tiktok
    match = db.execute("SELECT * FROM live_matches WHERE id = ?", (live_id,)).fetchone()
    caption = ""
    if match is not None:
        info = _meta(db, match, bool(broadcast["replay"]))[3]
        caption = tiktok.caption(info["title"], info["context"])
    if old is not None:
        _drop_highlight_file(old["stored_name"])
        # (as redes ficam como estavam: um vídeo já publicado não vai de novo sozinho)
        db.execute("UPDATE broadcast_highlights SET broadcast_id = ?, stored_name = ?, size = ?, duration = ?, goals = ?, "
                   "error = ?, created_at = ?, expires_at = ?, tiktok_caption = ?, public_token = ? WHERE id = ?",
                   (broadcast_id, name, size, duration, goals, error, stamp, expires, caption,
                    secrets.token_urlsafe(24) if name else "", old["id"]))
        highlight_id = old["id"]
    else:
        highlight_id = db.execute(
            "INSERT INTO broadcast_highlights (live_match_id, broadcast_id, stored_name, size, duration, goals, "
            "error, created_at, expires_at, tiktok_caption, public_token) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (live_id, broadcast_id, name, size, duration, goals, error, stamp, expires, caption,
             secrets.token_urlsafe(24) if name else "")).lastrowid
    db.commit()
    # Vai sozinho às redes (uma vez por partida) com a conta conectada e o envio automático ligado.
    if name and tiktok.auto_send() and (old is None or not old["tiktok_status"]):
        tiktok.start_send(db, highlight_id)
    if name and instagram.auto_send() and (old is None or not old["instagram_status"]):
        instagram.start_send(db, highlight_id)
    if name and threads.auto_send() and (old is None or not old["threads_status"]):
        threads.start_send(db, highlight_id)
    if name and facebook.auto_send() and (old is None or not old["facebook_status"]):
        facebook.start_send(db, highlight_id)
    return jsonify(ok=1)


def highlight_view(db, live_id):
    """Os melhores momentos no card (só o administrador vê): o vídeo, ou o erro da montagem."""
    from . import facebook, instagram, threads, tiktok
    from .storage import human_size
    from .timeutil import format_local
    row = db.execute("SELECT * FROM broadcast_highlights WHERE live_match_id = ? AND expires_at > ?",
                     (live_id, now())).fetchone()
    if row is None:
        return None
    seconds = int(round(row["duration"]))
    return {"ok": bool(row["stored_name"]), "error": row["error"], "goals": row["goals"],
            "duration": "%d:%02d" % (seconds // 60, seconds % 60), "size": human_size(row["size"]),
            "expires": format_local(row["expires_at"], "%d/%m %H:%M"),
            "url": url_for("broadcaster.highlight_video", live_id=live_id) if row["stored_name"] else None,
            # as redes (TikTok, Instagram, Threads, Facebook): como foi o envio, e o botão para enviar (de novo)
            "social": [tiktok.status_view(row), instagram.status_view(row), threads.status_view(row),
                       facebook.status_view(row)]
            if row["stored_name"] else []}


@bp.get("/ao-vivo/<int:live_id>/melhores-momentos")
@login_required
def highlight_video(live_id):
    """Administrador: o vídeo dos melhores momentos (?baixar=1: como arquivo)."""
    db = get_db()
    row = db.execute("SELECT * FROM broadcast_highlights WHERE live_match_id = ? AND expires_at > ?",
                     (live_id, now())).fetchone()
    if row is None or not row["stored_name"]:
        abort(404)
    return send_from_directory(_highlights_dir(), row["stored_name"], mimetype="video/mp4",
                               as_attachment=request.args.get("baixar") == "1",
                               download_name="melhores-momentos-%d.mp4" % live_id)


# --- Card e administração ------------------------------------------------------------

def card_view(db, live_id):
    """O link do YouTube no card: ao vivo (Assistir) ou já encerrada (a gravação)."""
    from . import tiktok
    row = get_for_match(db, live_id)
    if row is None:
        return None
    return {"id": row["id"], "status": row["status"], "label": STATUS_LABELS[row["status"]],
            "url": row["youtube_url"] if row["status"] in ("assigned", "live", "done") else None,
            "live": row["status"] == "live", "replay": bool(row["replay"]),
            "active": row["status"] in ("queued",) + ACTIVE,
            # Melhores momentos (só o administrador vê, no card).
            "highlight": highlight_view(db, live_id),
            # Os posts dos melhores momentos nas redes (para todos, mesmo depois das 48 h do vídeo).
            "posts": public_posts(db, live_id),
            # O jogador da partida com o TikTok vinculado: "Enviar ao meu TikTok" (como rascunho).
            "my_tiktok": tiktok.draft_view(db, live_id)}


def public_posts(db, live_id):
    """[{name, url}]: os melhores momentos publicados (Instagram, Threads e Facebook - o TikTok não dá o link)."""
    row = db.execute("SELECT instagram_status, instagram_url, threads_status, threads_url, facebook_status, facebook_url "
                     "FROM broadcast_highlights WHERE live_match_id = ?", (live_id,)).fetchone()
    if row is None:
        return []
    return [{"name": name, "url": row[key + "_url"]}
            for key, name in (("instagram", "Instagram"), ("threads", "Threads"), ("facebook", "Facebook"))
            if row[key + "_status"] == "sent" and row[key + "_url"]]


@bp.post("/ao-vivo/<int:live_id>/transmitir")
@login_required
def toggle(live_id):
    """Administrador: "Transmitir" (transmitir=1) ou "Parar transmissão" (0) no card."""
    from .live import _redirect_back
    validate_csrf()
    db = get_db()
    if request.form.get("transmitir") == "1":
        ok, message = request_broadcast(db, live_id)
        if ok and wake_for_queue(db):
            message += " O broadcaster está desligado: ligando agora (leva cerca de 1 minuto)."
    else:
        row = get_for_match(db, live_id)
        ok = bool(row) and cancel_broadcast(db, row["id"])
        message = "Transmissão parada." if ok else "Esta partida não está sendo transmitida."
    db.commit()
    flash(message, "success" if ok else "error")
    return _redirect_back()


def _agent_views(db):
    views = []
    for row in db.execute("SELECT * FROM broadcast_agents ORDER BY name COLLATE NOCASE").fetchall():
        status = json.loads(row["status_json"] or "{}")
        views.append({"row": row, "status": status,
                      "online": _awake(row), "can_wake": _can_wake(row),
                      "waking": not _awake(row) and bool(row["wake_sent_at"]) and row["wake_sent_at"] >= _ago(WAKE_RUNNING),
                      "off": not _awake(row) and bool(row["shutdown_at"])})
    return views


@bp.route("/admin/transmissoes", methods=("GET", "POST"))
@login_required
def admin_page():
    from .timeutil import format_local
    db = get_db()
    if request.method == "POST":
        validate_csrf()
        action = request.form.get("acao")
        if action == "ajustes":
            set_setting("broadcast_auto", "1" if request.form.get("auto") == "1" else "0")
            privacy = request.form.get("privacidade")
            if privacy in PRIVACY:
                set_setting("broadcast_privacy", privacy)
            flash("Ajustes da transmissão salvos.", "success")
        elif action == "agente":
            # Da lista dos cadastrados ou, em "Novo broadcaster...", o campo do nome.
            name = ((request.form.get("nome") or "").strip() or (request.form.get("novo") or "").strip())[:40]
            # (A energia vem só no cadastro de um novo; os da lista mudam no formulário de cada um.)
            power, error = _power_form(request.form) if not (request.form.get("nome") or "").strip() else (None, None)
            if not name:
                flash("Dê um nome ao broadcaster.", "error")
            elif error:
                flash(error, "error")
            else:
                token = secrets.token_urlsafe(32)
                existing = db.execute("SELECT id FROM broadcast_agents WHERE name = ? COLLATE NOCASE", (name,)).fetchone()
                if existing:
                    db.execute("UPDATE broadcast_agents SET token_hash = ? WHERE id = ?", (_hash(token), existing["id"]))
                else:
                    agent_id = db.execute("INSERT INTO broadcast_agents (name, token_hash, created_at) VALUES (?, ?, ?)",
                                          (name, _hash(token), now())).lastrowid
                    if power:
                        _save_power(db, agent_id, power)
                db.commit()
                flash("Token do broadcaster %s (aparece só agora - coloque no config.json do agente): %s"
                      % (name, token), "success")
        elif action in ("energia", "ligar"):
            agent_id = request.form.get("id", "")
            agent = db.execute("SELECT * FROM broadcast_agents WHERE id = ?",
                               (int(agent_id) if agent_id.isdigit() else 0,)).fetchone()
            if agent is None:
                flash("Broadcaster não encontrado.", "error")
            elif action == "energia":
                values, error = _power_form(request.form)
                if error:
                    flash(error, "error")
                else:
                    _save_power(db, agent["id"], values)
                    db.commit()
                    flash("Energia do broadcaster %s salva." % agent["name"], "success")
            elif not _can_wake(agent):
                flash("Cadastre o MAC e o endereço do roteador antes de ligar o broadcaster.", "error")
            elif _awake(agent):
                flash("O broadcaster %s já está ligado." % agent["name"], "success")
            else:
                start_wake(db, agent)
                flash("Ligando o broadcaster %s: leva cerca de 1 minuto." % agent["name"], "success")
        elif action == "cancelar":
            if request.form.get("id", "").isdigit() and cancel_broadcast(db, int(request.form["id"])):
                db.commit()
                flash("Transmissão cancelada.", "success")
        return redirect(url_for("broadcaster.admin_page"))
    rows = db.execute(
        "SELECT b.*, m.players_json, m.room, m.status AS match_status, a.name AS agent_name FROM broadcasts b "
        "JOIN live_matches m ON m.id = b.live_match_id LEFT JOIN broadcast_agents a ON a.id = b.agent_id "
        "ORDER BY b.status IN ('queued', 'assigned', 'live') DESC, b.created_at DESC LIMIT 50").fetchall()
    broadcasts = [{"row": row, "players": " x ".join(json.loads(row["players_json"] or "[]")),
                   "when": format_local(row["created_at"], "%d/%m/%Y %H:%M"),
                   "status": STATUS_LABELS[row["status"]],
                   "reason": REASON_LABELS[row["reason"]] + (" (reprise)" if row["replay"] else "")} for row in rows]
    from . import broadcaster_package, facebook, instagram, threads, tiktok
    return render_template("admin/broadcaster.html", agents=_agent_views(db), broadcasts=broadcasts,
                           settings=settings(), privacy_options=PRIVACY, format_local=format_local,
                           package=broadcaster_package.info(), tiktok=tiktok.view(), instagram=instagram.view(),
                           threads=threads.view(), facebook=facebook.view())


@bp.post("/admin/transmissoes/pacote")
@login_required
def package_upload():
    """Envia o pacote do broadcaster (zip) para o archive.org - app/broadcaster_package.py."""
    from . import broadcaster_package
    validate_csrf()
    ok, message = broadcaster_package.start_upload(request.files.get("pacote"))
    flash(message, "success" if ok else "error")
    return redirect(url_for("broadcaster.admin_page"))


@bp.get("/admin/transmissoes/pacote/status")
@login_required
def package_status():
    from . import broadcaster_package
    return jsonify(broadcaster_package.status())
