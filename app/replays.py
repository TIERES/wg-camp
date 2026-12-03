import re
from pathlib import Path
from urllib.parse import parse_qsl

from flask import Blueprint, Response, abort, current_app, render_template, request, send_from_directory
from werkzeug.utils import secure_filename

from . import state_pack
from .db import get_db
from .spectate import reap_stale_live_sessions
from .timeutil import format_local

bp = Blueprint("replays", __name__, url_prefix="/replays")

MIN_REPLAY_DURATION_SECONDS = 300
# Uma partida retomada pelo Reconectar (live_sessions.resume_of, mandado pelo
# DLL desde 2026-12-03) começa no meio do jogo: mesmo curta é uma partida de
# verdade, e o Reconectar pode retomá-la de novo (Walter, 2026-12-03 - uma de
# 3 min, retomada, sumia da lista). Só no Reconectar: o replay dela começa no
# ponto salvo, então não serve para assistir do começo (Replays Online).
MIN_RESUMED_DURATION_SECONDS = 30
RECONNECTABLE_SQL = ("status = 'finished' AND (duration_seconds >= ? "
                     "OR (resume_of IS NOT NULL AND duration_seconds >= ?))")
DEFAULT_LIST_LIMIT = 20
MAX_LIST_LIMIT = 50

# Matches the session id kaillera-client assigns a replay ("<pid>-<unix-ts>",
# same format as spectate.py's live sessions) - used as a filename component
# below, so this whitelist also doubles as path-traversal protection.
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Generous ceiling for a single N64 core savestate (retro_serialize() output).
MAX_STATE_BYTES = 32 * 1024 * 1024


def _download_name(entry):
    label = secure_filename(f"{entry['game_name']}_{entry['player_names']}") or entry["session_id"]
    return f"{label}.krec"


def _header_query_arg(name):
    """Um argumento da query como o DLL manda (os bytes da sala percent-encoded)
    lido como latin-1 - a mesma decodificação dos nomes do cabeçalho do .krec
    (spectate._decode_cstr), para os dois lados da comparação ficarem iguais
    mesmo com acento (é o mesmo byte nos dois)."""
    for key, value in parse_qsl(request.query_string.decode("ascii", "replace"), keep_blank_values=True,
                                encoding="latin-1"):
        if key == name:
            return value
    return ""


def _nickset(names):
    return {nick.strip().casefold() for nick in names if nick and nick.strip()}


def _replays_between(db, players, game, limit):
    """O Reconectar: os `limit` replays mais novos entre exatamente estes
    jogadores (ninguém a mais, ninguém a menos) e, com `game`, neste jogo."""
    from .listing import like
    sql = "SELECT * FROM live_sessions WHERE " + RECONNECTABLE_SQL
    params = [MIN_REPLAY_DURATION_SECONDS, MIN_RESUMED_DURATION_SECONDS]
    if game:
        sql += " AND game_name = ?"
        params.append(game)
    for nick in players:
        sql += " AND player_names LIKE ? ESCAPE '\\'"
        params.append(like(nick))
    found = []
    for row in db.execute(sql + " ORDER BY started_at DESC", params):
        if _nickset((row["player_names"] or "").split(",")) == players:
            found.append(row)
            if len(found) == limit:
                break
    return found


@bp.get("/")
def index():
    from .listing import cap, like, local_day
    db = get_db()
    reap_stale_live_sessions(db)
    base = "FROM live_sessions WHERE status = 'finished' AND duration_seconds >= ?"
    filters = {"player": request.args.get("jogador", "").strip(), "game": request.args.get("iso", "").strip(),
               "date_from": request.args.get("de", ""), "date_to": request.args.get("ate", "")}
    sql, params = base, [MIN_REPLAY_DURATION_SECONDS]
    if filters["player"]:
        sql += " AND player_names LIKE ? ESCAPE '\\'"
        params.append(like(filters["player"]))
    if filters["game"]:
        sql += " AND game_name = ?"
        params.append(filters["game"])
    start, end = local_day(filters["date_from"]), local_day(filters["date_to"], end=True)
    if start:
        sql += " AND started_at >= ?"
        params.append(start)
    if end:
        sql += " AND started_at < ?"
        params.append(end)
    rows, total = cap(db.execute(f"SELECT * {sql} ORDER BY started_at DESC", params).fetchall())
    games = [r[0] for r in db.execute(f"SELECT DISTINCT game_name {base} AND game_name IS NOT NULL AND game_name != '' "
                                      "ORDER BY game_name COLLATE NOCASE", (MIN_REPLAY_DURATION_SECONDS,))]
    return render_template("public/replays.html", replays=rows, total=total, filters=filters, games=games,
                           filtered=any(filters.values()))


@bp.get("/list.txt")
def list_txt():
    """Machine-readable replay list for the kaillera-client DLL ("Replays
    Online" in the Playback screen), which speaks plain HTTP with no JSON
    library - a tab-separated line per replay is far simpler to parse in C
    than a JSON array. One line per replay, newest first:

        session_id\tstarted_at (DD-MM-YYYY HH:MM, America/Sao_Paulo)\tgame_name\tplayer_names\tduration_seconds\tdownload_name\tbytes_received

    Tabs/newlines in free-text fields (game_name/player_names, both
    attacker-controlled via the recording header) are stripped so a row
    always has exactly 7 tab-separated fields.

    Com `players` (os nicks da sala separados por vírgula) e `game` (o jogo
    da sala) - o Reconectar: só as partidas entre exatamente esses jogadores,
    nesse jogo, as `limit` mais novas (_replays_between). Sem `players`, as
    mais novas do servidor (Replays Online e os DLLs antigos).
    """
    try:
        limit = int(request.args.get("limit", DEFAULT_LIST_LIMIT))
    except ValueError:
        limit = DEFAULT_LIST_LIMIT
    limit = max(1, min(limit, MAX_LIST_LIMIT))

    db = get_db()
    reap_stale_live_sessions(db)
    players = _nickset(_header_query_arg("players").split(","))
    if players:
        rows = _replays_between(db, players, _header_query_arg("game"), limit)
    else:
        rows = db.execute(
            """SELECT * FROM live_sessions
               WHERE status = 'finished' AND duration_seconds >= ?
               ORDER BY started_at DESC
               LIMIT ?""",
            (MIN_REPLAY_DURATION_SECONDS, limit),
        ).fetchall()

    def clean(value):
        return (value or "").replace("\t", " ").replace("\r", " ").replace("\n", " ")

    lines = []
    for entry in rows:
        when = format_local(entry["started_at"])
        lines.append("\t".join([
            entry["session_id"],
            when,
            clean(entry["game_name"]),
            clean(entry["player_names"]),
            str(entry["duration_seconds"] or 0),
            _download_name(entry),
            str(entry["bytes_received"] or 0),
        ]))

    return Response("\n".join(lines) + ("\n" if lines else ""), mimetype="text/plain")


def _finished_replay_or_404(session_id):
    if not SESSION_ID_RE.match(session_id):
        abort(400, "Session id inválido.")
    # (the Reconectar downloads a resumed one too - RECONNECTABLE_SQL)
    entry = get_db().execute(
        "SELECT * FROM live_sessions WHERE session_id = ? AND " + RECONNECTABLE_SQL,
        (session_id, MIN_REPLAY_DURATION_SECONDS, MIN_RESUMED_DURATION_SECONDS),
    ).fetchone()
    if not entry:
        abort(404)
    return entry


@bp.get("/<session_id>/download")
def download(session_id):
    entry = _finished_replay_or_404(session_id)

    download_name = _download_name(entry)

    if current_app.config["SERVE_DOWNLOADS_LOCALLY"]:
        return send_from_directory(current_app.config["LIVE_DIR"], entry["stored_name"], as_attachment=True, download_name=download_name)
    response = Response()
    response.headers["X-Accel-Redirect"] = f"/_protected_replays/{entry['stored_name']}"
    response.headers["Content-Disposition"] = f'attachment; filename="{download_name}"'
    return response


def _retryconnect_states_dir():
    path = Path(current_app.config["LIVE_DIR"]) / "retryconnect_states"
    path.mkdir(parents=True, exist_ok=True)
    return path


@bp.post("/<session_id>/state")
def upload_state(session_id):
    """retry-connect: host uploads a savestate taken at the exact frame it
    stopped fast-forwarding a group replay (see kaillera-client's
    kcore/kaillera_retryconnect.cpp). Fast-forward during retry-connect is
    host-only and purely local - different machines/cores can't be trusted to
    reach the identical frame from replaying the same recorded input at
    whatever speed their own hardware allows, so nobody else tries to
    reproduce it by fast-forwarding themselves. Instead, the moment the host
    stops, everyone else loads this exact state.

    Body: 4-byte little-endian frame index the state was taken at, followed
    by the retro_serialize() bytes - packed since 2026-12-03 (state_pack).
    Only the latest state matters for a given replay session, so a new upload
    just overwrites the last one - nothing here needs cleaning up by callers.
    """
    _finished_replay_or_404(session_id)

    if request.content_length and request.content_length > MAX_STATE_BYTES:
        abort(413)
    body = request.get_data(cache=False)
    if len(body) > MAX_STATE_BYTES:
        abort(413)
    if len(body) < 4:
        abort(400, "Corpo do state save inválido.")

    if not state_pack.write_state(_retryconnect_states_dir(), f"{session_id}.state", body, 4, MAX_STATE_BYTES):
        abort(400, "State save compactado inválido.")
    return ("", 204)


@bp.get("/<session_id>/state")
def download_state(session_id):
    _finished_replay_or_404(session_id)

    state_name = f"{session_id}.state"
    if not (_retryconnect_states_dir() / state_name).exists():
        abort(404)
    # Packed for a client that asks, when there is one (state_pack).
    state_name = state_pack.served_name(_retryconnect_states_dir(), state_name)

    if current_app.config["SERVE_DOWNLOADS_LOCALLY"]:
        return send_from_directory(str(_retryconnect_states_dir()), state_name, as_attachment=True, download_name=state_name)
    response = Response()
    response.headers["X-Accel-Redirect"] = f"/_protected_replay_states/{state_name}"
    response.headers["Content-Disposition"] = f'attachment; filename="{state_name}"'
    return response
