import lzma
import re
from pathlib import Path
from urllib.parse import parse_qsl

from flask import Blueprint, Response, abort, current_app, render_template, request, send_from_directory
from werkzeug.utils import secure_filename

from .db import get_db
from .spectate import reap_stale_live_sessions
from .timeutil import format_local

bp = Blueprint("replays", __name__, url_prefix="/replays")

MIN_REPLAY_DURATION_SECONDS = 300
DEFAULT_LIST_LIMIT = 20
MAX_LIST_LIMIT = 50

# Matches the session id kaillera-client assigns a replay ("<pid>-<unix-ts>",
# same format as spectate.py's live sessions) - used as a filename component
# below, so this whitelist also doubles as path-traversal protection.
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Generous ceiling for a single N64 core savestate (retro_serialize() output).
MAX_STATE_BYTES = 32 * 1024 * 1024

# Since 2026-12-03 kaillera-client packs the state (common/n02_pack.h): after
# the 4-byte frame comes "N02Z" + the standard .lzma ("alone") format - ~1.5
# MB instead of ~5. A client that asks for it packed (STATE_ACCEPT_HEADER)
# gets it as uploaded; an older DLL doesn't know the format, so it gets it
# unpacked.
STATE_PACK_MAGIC = b"N02Z"
STATE_ACCEPT_HEADER = "X-N02-State-Accept"
PACKED_STATE_SUFFIX = ".n02z"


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
    sql = "SELECT * FROM live_sessions WHERE status = 'finished' AND duration_seconds >= ?"
    params = [MIN_REPLAY_DURATION_SECONDS]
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
    entry = get_db().execute(
        """SELECT * FROM live_sessions
           WHERE session_id = ? AND status = 'finished' AND duration_seconds >= ?""",
        (session_id, MIN_REPLAY_DURATION_SECONDS),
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
    by the raw retro_serialize() bytes. Only the latest state matters for a
    given replay session, so a new upload just overwrites the last one -
    nothing here needs cleaning up by callers.
    """
    _finished_replay_or_404(session_id)

    if request.content_length and request.content_length > MAX_STATE_BYTES:
        abort(413)
    body = request.get_data(cache=False)
    if len(body) > MAX_STATE_BYTES:
        abort(413)
    if len(body) < 4:
        abort(400, "Corpo do state save inválido.")

    states = _retryconnect_states_dir()
    packed_path = states / f"{session_id}.state{PACKED_STATE_SUFFIX}"
    if body[4:8] == STATE_PACK_MAGIC:
        raw = _unpack_state(body)
        if raw is None:
            abort(400, "State save compactado inválido.")
        packed_path.write_bytes(body)
        (states / f"{session_id}.state").write_bytes(raw)
    else:
        # An older DLL's raw state: a packed one left from before is stale now.
        packed_path.unlink(missing_ok=True)
        (states / f"{session_id}.state").write_bytes(body)
    return ("", 204)


def _unpack_state(body):
    """[frame][N02Z + .lzma] -> [frame][raw state], or None if it's damaged
    or unpacks to more than MAX_STATE_BYTES."""
    decompressor = lzma.LZMADecompressor(format=lzma.FORMAT_ALONE)
    try:
        raw = decompressor.decompress(body[8:], max_length=MAX_STATE_BYTES)
    except lzma.LZMAError:
        return None
    if not decompressor.eof:
        return None  # cut short, or bigger than the limit
    return body[:4] + raw


@bp.get("/<session_id>/state")
def download_state(session_id):
    _finished_replay_or_404(session_id)

    state_name = f"{session_id}.state"
    if not (_retryconnect_states_dir() / state_name).exists():
        abort(404)
    # Packed for a client that asks (see STATE_PACK_MAGIC), when there is one.
    if request.headers.get(STATE_ACCEPT_HEADER, "").strip().lower() == "lzma":
        packed_name = state_name + PACKED_STATE_SUFFIX
        if (_retryconnect_states_dir() / packed_name).exists():
            state_name = packed_name

    if current_app.config["SERVE_DOWNLOADS_LOCALLY"]:
        return send_from_directory(str(_retryconnect_states_dir()), state_name, as_attachment=True, download_name=state_name)
    response = Response()
    response.headers["X-Accel-Redirect"] = f"/_protected_replay_states/{state_name}"
    response.headers["Content-Disposition"] = f'attachment; filename="{state_name}"'
    return response
