import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl

from flask import Blueprint, abort, current_app, jsonify, request, send_from_directory

from . import state_pack
from .db import get_db, now

bp = Blueprint("spectate", __name__, url_prefix="/spectate")

# Matches the session id the kaillera-client DLL generates ("<pid>-<unix-ts>").
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# O state do começo de um card (checkpoint_name), cru ou compactado (state_pack).
CHECKPOINT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\.c\d+\.state(\.n02z)?$")

# A single GET /stream response never returns more than this many bytes, so a
# spectator far behind live still gets bounded, steadily-progressing chunks
# instead of one huge read.
MAX_STREAM_CHUNK_BYTES = 1 * 1024 * 1024

# Generous ceiling for a single N64 core savestate (retro_serialize() output)
# - same bound as replays.py's retry-connect /state upload.
MAX_STATE_BYTES = 32 * 1024 * 1024

# Layout of the 400-byte KRC1-style header the client sends once, on the
# first batch (X-Sequence: 0) of every session - byte-identical to the local
# .krec file header written by kailleraclient.cpp's _gameCallback.
HEADER_SIZE = 400
_APP_NAME = slice(4, 132)
_GAME_NAME = slice(132, 260)
_TIMESTAMP = slice(260, 264)
_PLAYERNO = slice(264, 268)
_NUMPLAYERS = slice(268, 272)
_PLAYER_NAMES = slice(272, 400)

MAX_BATCH_BYTES = 2 * 1024 * 1024  # generous ceiling for a ~300ms batch of controller frames

# A hosting client normally updates its session every ~300ms (see
# N02_STREAM_BATCH_MS in n02_stream.cpp) for as long as it's connected, and
# always sends X-Session-End on a graceful shutdown/game-end. No update in
# this long means the host vanished without that signal - a crash, a force
# quit, or a dead network - not a normal lag spike. Reap it so the bytes
# already on disk don't stay stranded as an undownloadable .krec.part
# forever (see kaillera-client issue: a Kaillera-server connection drop mid
# game silently orphaned the second half of a match this way).
STALE_LIVE_TIMEOUT_SECONDS = 300


def _live_dir():
    path = Path(current_app.config["LIVE_DIR"])
    path.mkdir(parents=True, exist_ok=True)
    return path


def _check_api_key():
    expected = current_app.config.get("SPECTATE_API_KEY") or ""
    if not expected:
        # No key configured: allow through (matches this project's existing
        # convention for ARENA17_SECRET_KEY - documented as required in
        # production, not hard-enforced here). Set ARENA17_SPECTATE_KEY to
        # require callers to send a matching X-Api-Key header.
        return
    provided = request.headers.get("X-Api-Key", "")
    if not secrets.compare_digest(provided, expected):
        abort(401)


def _dll_query_arg(name):
    """A query arg the way kaillera-client sends it: percent-encoded bytes in
    the Windows code page ("é" -> %E9), which request.args' UTF-8 decoding
    turns into U+FFFD. Valid UTF-8 (a browser, a future client) still wins;
    anything else is read as latin-1 - the same decoding the X-Owner-Name
    header (WSGI) and the KRC1 header's room name (_decode_cstr) already get,
    so both sides of the lookup's comparison end up as the same string."""
    for key, value in parse_qsl(request.query_string.decode("ascii", "replace"), keep_blank_values=True, encoding="latin-1"):
        if key == name:
            try:
                return value.encode("latin-1").decode("utf-8")
            except UnicodeDecodeError:
                return value
    return ""


def _decode_cstr(chunk: bytes) -> str:
    return chunk.split(b"\x00", 1)[0].decode("latin-1", "replace")


def _parse_header(body: bytes):
    if len(body) < HEADER_SIZE or body[0:4] not in (b"KRC0", b"KRC1"):
        return None
    player_names = [
        _decode_cstr(body[_PLAYER_NAMES][i * 32:(i + 1) * 32])
        for i in range(4)
    ]
    return {
        "app_name": _decode_cstr(body[_APP_NAME]),
        "game_name": _decode_cstr(body[_GAME_NAME]),
        "playerno": int.from_bytes(body[_PLAYERNO], "little", signed=True),
        "numplayers": int.from_bytes(body[_NUMPLAYERS], "little", signed=True),
        "player_names": ", ".join(name for name in player_names if name),
    }


def _ensure_session_row(db, session_id, stored_name, owner_name, resume_of=None):
    db.execute(
        """INSERT INTO live_sessions (session_id, owner_name, status, stored_name, bytes_received, started_at,
                                      updated_at, resume_of)
           VALUES (?, ?, 'live', ?, 0, ?, ?, ?)
           ON CONFLICT(session_id) DO NOTHING""",
        (session_id, owner_name, stored_name, now(), now(), resume_of),
    )


def _finalize_session(db, session_id, stored_name, ended_at):
    """Renames <session_id>.krec.part to its final .krec name and marks the
    live_sessions row finished. `ended_at` is when the last usable byte
    arrived - the client's own timestamp on a graceful X-Session-End, or the
    session's last ingest update for one the reaper below gives up on -
    never "now", which would count a host's downtime as part of the replay.
    """
    final_path = _live_dir() / f"{session_id}.krec"
    final_name = stored_name
    try:
        os.replace(_live_dir() / stored_name, final_path)
        final_name = final_path.name
    except OSError:
        pass  # .part never showed up (sequence 0 never arrived) - nothing to rename

    row = db.execute("SELECT started_at FROM live_sessions WHERE session_id = ?", (session_id,)).fetchone()
    duration_seconds = 0
    if row:
        duration_seconds = max(0, int((datetime.fromisoformat(ended_at) - datetime.fromisoformat(row["started_at"])).total_seconds()))
    db.execute(
        "UPDATE live_sessions SET status='finished', stored_name=?, ended_at=?, duration_seconds=?, updated_at=? WHERE session_id=?",
        (final_name, ended_at, duration_seconds, ended_at, session_id),
    )


def reap_stale_live_sessions(db, exclude_session_id=None):
    """Finalizes any 'live' session abandoned for STALE_LIVE_TIMEOUT_SECONDS.

    Cheap to call on every request that touches live_sessions (ingest, the
    replay list/page): the query is a no-op in the common case where nothing
    is stale. `exclude_session_id` lets ingest() skip the session it's about
    to update itself, so a host whose own update just crossed the staleness
    threshold (e.g. it was retrying a stuck connection) isn't reaped out
    from under the batch that's arriving right now.
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=STALE_LIVE_TIMEOUT_SECONDS)).replace(microsecond=0).isoformat()
    query = "SELECT session_id, stored_name, updated_at FROM live_sessions WHERE status = 'live' AND updated_at < ?"
    params = [cutoff]
    if exclude_session_id:
        query += " AND session_id != ?"
        params.append(exclude_session_id)

    stale = db.execute(query, params).fetchall()
    for row in stale:
        _finalize_session(db, row["session_id"], row["stored_name"], row["updated_at"])
    if stale:
        db.commit()


@bp.post("/ingest")
def ingest():
    """Receives one live-spectate batch from a hosting kaillera-client.

    See common/n02_stream.h (kaillera-client repo) for the wire contract:
    headers X-Session-Id / X-Sequence / X-Session-End, body is a straight
    concatenation of .krec-format records, with the 400-byte session header
    prefixed on sequence 0. Batches for a given session always arrive in
    order from a single sender thread, so we just append bytes as they come.
    """
    _check_api_key()

    session_id = request.headers.get("X-Session-Id", "")
    if not SESSION_ID_RE.match(session_id):
        abort(400, "Session id inválido.")

    try:
        sequence = int(request.headers.get("X-Sequence", "-1"))
    except ValueError:
        abort(400, "X-Sequence inválido.")
    if sequence < 0:
        abort(400, "X-Sequence ausente.")

    session_end = request.headers.get("X-Session-End", "").strip().lower() == "true"
    owner_name = request.headers.get("X-Owner-Name", "")[:64]
    # A Reconectar's game: the replay it continues (replays.REPLAY_SQL).
    resume_of = request.headers.get("X-Resume-Of", "").strip()
    if not SESSION_ID_RE.match(resume_of):
        resume_of = None

    if request.content_length and request.content_length > MAX_BATCH_BYTES:
        abort(413)
    body = request.get_data(cache=False)
    if len(body) > MAX_BATCH_BYTES:
        abort(413)

    live_dir = _live_dir()
    stored_name = f"{session_id}.krec.part"
    file_path = live_dir / stored_name

    db = get_db()
    reap_stale_live_sessions(db, exclude_session_id=session_id)
    # This INSERT opens the write transaction, and SQLite lets only one
    # writer in at a time: a second request for the same batch (the host
    # retrying while this one is still running on the other thread) waits
    # here until this one commits, then sees its last_sequence below.
    _ensure_session_row(db, session_id, stored_name, owner_name, resume_of)
    row = db.execute(
        "SELECT stored_name, bytes_received, last_sequence FROM live_sessions WHERE session_id = ?",
        (session_id,),
    ).fetchone()

    # The host resends a batch it got no 2xx for (n02_stream.cpp) - one that
    # did land here but whose reply got lost would otherwise be appended
    # twice. A late duplicate of sequence 0 would even truncate the file.
    if sequence <= row["last_sequence"]:
        db.execute("UPDATE live_sessions SET updated_at = ? WHERE session_id = ?", (now(), session_id))
        db.commit()
        return ("", 204, {"X-Duplicate": "1"})

    # A sequence that skips ahead = batches lost on the way (an older DLL
    # counted a batch as sent whatever the reply). Every spectator, replay
    # and "Ir ao vivo!" is shifted from here on, so leave a trace of it.
    # last_sequence -1 with a sequence > 0: a session that started before
    # this column existed - nothing to compare against.
    gap = sequence - row["last_sequence"] - 1 if row["last_sequence"] >= 0 else 0
    if gap > 0:
        current_app.logger.warning("spectate ingest %s: %d lote(s) perdido(s) antes da sequencia %d", session_id, gap, sequence)

    # Written at bytes_received, not appended: bytes a failed earlier attempt
    # left on disk past it (written, then the commit failed) get overwritten
    # instead of shifting everything after them.
    offset = 0 if sequence == 0 else row["bytes_received"]
    with file_path.open("r+b" if file_path.exists() else "wb") as f:
        f.seek(offset)
        f.write(body)
        f.truncate()

    if sequence == 0:
        header = _parse_header(body)
        if header:
            db.execute(
                """UPDATE live_sessions SET app_name=?, game_name=?, player_names=?, updated_at=?
                   WHERE session_id=?""",
                (header["app_name"], header["game_name"], header["player_names"], now(), session_id),
            )
    # A missing sequence 0 (e.g. server restarted mid-session) just means we
    # lose the header/metadata for this session - the frame data is still kept.

    db.execute(
        """UPDATE live_sessions SET bytes_received = ?, last_sequence = ?, lost_batches = lost_batches + ?, updated_at = ?
           WHERE session_id = ?""",
        (offset + len(body), sequence, gap, now(), session_id),
    )

    if session_end:
        _finalize_session(db, session_id, stored_name, now())

    db.commit()
    prune_live_states()
    return ("", 204)


@bp.get("/lookup")
def lookup():
    """Finds the live (or just-finished) session for a Kaillera room name.

    In kaillera-server mode, the "game name" the client sends with a session
    is the room name the host typed when creating the game (see
    kaillera_ui.cpp's GAME / kailleraclient.cpp's _gameCallback), so a
    spectator picking "Watch" on a room in the lobby can look it up here by
    that same name. Returns the most recently started match for that name,
    preferring one that's still live over an already-finished one.

    Room names aren't unique - two different hosts can create rooms with the
    same name at the same time. When the caller also passes `owner` (the
    "owner" column the lobby list already shows next to the room name), it
    narrows the match to that specific host instead of guessing from the
    name alone, since a Kaillera user can only host one room at a time.
    """
    _check_api_key()

    room = _dll_query_arg("room").strip()
    if not room:
        abort(400, "Parâmetro 'room' ausente.")
    owner = _dll_query_arg("owner").strip()

    if owner:
        query = """SELECT session_id, status, app_name, game_name, player_names, bytes_received
                   FROM live_sessions
                   WHERE game_name = ? AND owner_name = ?
                   ORDER BY (status = 'live') DESC, started_at DESC
                   LIMIT 1"""
        params = (room, owner)
    else:
        query = """SELECT session_id, status, app_name, game_name, player_names, bytes_received
                   FROM live_sessions
                   WHERE game_name = ?
                   ORDER BY (status = 'live') DESC, started_at DESC
                   LIMIT 1"""
        params = (room,)

    row = get_db().execute(query, params).fetchone()
    if row is None:
        abort(404, "Nenhuma transmissão encontrada para essa sala.")

    return jsonify(dict(row))


@bp.get("/stream/<session_id>")
def stream(session_id):
    """Serves back the bytes of a live (or finished) session from an offset.

    A spectator polls this repeatedly with an ever-increasing `offset`
    (starting at 0) to fast-forward-replay the same record stream the host
    is recording locally - each response's body is a straight slice of the
    session's .krec/.krec.part file, so concatenating bodies in order
    reproduces the same bytes described in n02_stream.h. X-Status tells the
    caller whether to expect more data later ("live") or stop asking
    ("finished"); X-Next-Offset is the offset to request next.
    """
    _check_api_key()

    if not SESSION_ID_RE.match(session_id):
        abort(400, "Session id inválido.")

    try:
        offset = int(request.args.get("offset", "0"))
    except ValueError:
        abort(400, "Offset inválido.")
    if offset < 0:
        abort(400, "Offset inválido.")

    row = get_db().execute(
        "SELECT status, stored_name, bytes_received FROM live_sessions WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    if row is None:
        abort(404, "Sessão desconhecida.")

    # Never read past bytes_received: it's only bumped in ingest() *after*
    # that batch's write() has returned, so it's the one number guaranteed to
    # never be ahead of what's actually, fully landed on disk. Reading the
    # file's raw current length instead would race a concurrent ingest()
    # append on the gunicorn worker's other thread - a spectator polling the
    # live edge could catch the file mid-write and get a torn/truncated tail
    # record, desyncing their .krec parser (seen in practice: kaillera-client
    # reported "unrecognized record type" and dropped the stream a few
    # minutes into watching a live match).
    want = max(0, min(MAX_STREAM_CHUNK_BYTES, row["bytes_received"] - offset))

    file_path = _live_dir() / row["stored_name"]
    chunk = b""
    if want > 0:
        try:
            with file_path.open("rb") as f:
                f.seek(offset)
                chunk = f.read(want)
        except FileNotFoundError:
            pass  # host hasn't sent its first batch yet - report status, no bytes

    response = current_app.response_class(chunk, mimetype="application/octet-stream")
    response.headers["X-Status"] = row["status"]
    response.headers["X-Next-Offset"] = str(offset + len(chunk))
    return response


def _live_states_dir():
    path = Path(current_app.config["LIVE_DIR"]) / "live_states"
    path.mkdir(parents=True, exist_ok=True)
    return path


# Os states save da pasta live_states - o do "Ir direto para o Ao Vivo!" (um por
# sessão, <sessão>.state) e os do começo dos cards do Ao vivo, para o broadcaster
# (<sessão>.c<quadro>.state) - só servem enquanto a partida/sessão está no ar
# (uns 4,5 MB cada): os de mais de STATE_KEEP são apagados (prune_live_states),
# no máximo a cada PRUNE_EVERY, pela ingestão do Stream ao vivo (sempre que há
# partida) e quando chega um state novo. Os dos cards ficam CHECKPOINT_KEEP: a
# reprise de um card começa por ele, sem avançar o replay desde o quadro 0
# (broadcaster.replay_frames); depois disso ela avança rápido até o card.
STATE_KEEP = timedelta(days=1)
CHECKPOINT_KEEP = timedelta(days=7)
PRUNE_EVERY = 3600  # segundos
_last_prune = 0.0


def prune_live_states(force=False):
    """Apaga os states save (e os .part de um envio que parou) de mais de
    STATE_KEEP. Devolve quantos apagou."""
    global _last_prune
    stamp = time.time()
    if not force and stamp - _last_prune < PRUNE_EVERY:
        return 0
    _last_prune = stamp
    limit = stamp - STATE_KEEP.total_seconds()
    card_limit = stamp - CHECKPOINT_KEEP.total_seconds()
    removed = 0
    for old in _live_states_dir().glob("*.state*"):
        # <sessão>.c<quadro>.state e o compactado (.n02z); o .part de um envio parado não.
        card = CHECKPOINT_RE.match(old.name) is not None
        try:
            if old.stat().st_mtime < (card_limit if card else limit):
                old.unlink()
                removed += 1
        except OSError:
            pass
    if removed:
        current_app.logger.info("live_states: %d state(s) save de mais de %s apagado(s)", removed, STATE_KEEP)
    return removed


def _known_session_or_404(session_id):
    if not SESSION_ID_RE.match(session_id):
        abort(400, "Session id inválido.")
    row = get_db().execute("SELECT session_id FROM live_sessions WHERE session_id = ?", (session_id,)).fetchone()
    if row is None:
        abort(404)
    return row


@bp.post("/<session_id>/state-request")
def request_state(session_id):
    """"Ir direto para o Ao Vivo!" (kaillera-client's Watch Live toolbar) - a
    spectator who fell behind (rewound, or just paused a while) marks that
    they want a fresh sync point. The host's own client polls
    GET .../state-request periodically while streaming and, if pending,
    takes a retro_serialize() - no pause needed, unlike retry-connect's host,
    this one is playing live - and uploads it via POST .../state below,
    which clears this flag as a side effect. Idempotent: a request that
    arrives before the host has serviced the previous one just keeps the
    same "pending" state, no queueing needed since only the latest state
    ever matters to a spectator jumping to "now" anyway.
    """
    _check_api_key()
    _known_session_or_404(session_id)
    db = get_db()
    db.execute("UPDATE live_sessions SET state_requested_at = ? WHERE session_id = ?", (now(), session_id))
    db.commit()
    return ("", 204)


@bp.get("/<session_id>/state-request")
def check_state_request(session_id):
    """Host-side poll - see request_state() above. Whether a request is
    currently pending is all the host needs (not when), so that's all this
    returns."""
    _check_api_key()
    row = _known_session_or_404(session_id)
    row = get_db().execute(
        "SELECT state_requested_at FROM live_sessions WHERE session_id = ?", (session_id,)
    ).fetchone()
    return jsonify({"pending": row["state_requested_at"] is not None})


@bp.post("/<session_id>/state")
def upload_state(session_id):
    """Host uploads the state request_state() above asked for. Body: the
    frame index and the stream's byte offset (int32 little-endian each), then
    the retro_serialize() bytes - packed since 2026-12-03 (state_pack). Clears
    the pending request as a side effect; overwrites any previous upload for
    this session, since only the latest ever matters to a spectator jumping
    to "now"."""
    _check_api_key()
    _known_session_or_404(session_id)

    if request.content_length and request.content_length > MAX_STATE_BYTES:
        abort(413)
    body = request.get_data(cache=False)
    if len(body) > MAX_STATE_BYTES:
        abort(413)
    if len(body) < 4:
        abort(400, "Corpo do state save inválido.")

    prune_live_states()
    if not state_pack.write_state(_live_states_dir(), f"{session_id}.state", body, 8, MAX_STATE_BYTES):
        abort(400, "State save compactado inválido.")
    db = get_db()
    db.execute("UPDATE live_sessions SET state_requested_at = NULL WHERE session_id = ?", (session_id,))
    db.commit()
    return ("", 204)


@bp.get("/<session_id>/state")
def download_state(session_id):
    """Spectator downloads the most recent state a host uploaded via POST
    .../state above - 404 until the host has serviced at least one request."""
    _check_api_key()
    _known_session_or_404(session_id)

    state_name = f"{session_id}.state"
    if not (_live_states_dir() / state_name).exists():
        abort(404)

    # Packed for a client that asks, when there is one (state_pack).
    return _send_state(state_pack.served_name(_live_states_dir(), state_name))


def _send_state(state_name):
    if current_app.config["SERVE_DOWNLOADS_LOCALLY"]:
        return send_from_directory(str(_live_states_dir()), state_name, as_attachment=True, download_name=state_name)
    response = current_app.response_class()
    response.headers["X-Accel-Redirect"] = f"/_protected_live_states/{state_name}"
    response.headers["Content-Disposition"] = f'attachment; filename="{state_name}"'
    return response


# O state do começo de um card do Ao vivo (a tela de configuração da partida,
# o "Repeat" ou o pontapé - live_matches.setup_frame): o broadcaster começa a
# transmissão dele carregando-o, sem avançar a sessão desde o quadro 0. Cada
# card tem o seu (o "Ir ao vivo!" não o substitui); só servem enquanto a
# partida passa e na reprise dele - apagados depois de CHECKPOINT_KEEP
# (prune_live_states).


def checkpoint_name(session_id, card):
    return f"{session_id}.c{int(card)}.state"


def has_checkpoint(session_id, card):
    """O host já mandou o state do começo deste card?"""
    return bool(session_id and card) and (_live_states_dir() / checkpoint_name(session_id, card)).is_file()


def _card_arg():
    card = request.args.get("card", "")
    if not card.isdigit() or not 0 < int(card) < 2 ** 31:
        abort(400, "Card inválido.")
    return int(card)


@bp.post("/<session_id>/checkpoint")
def upload_checkpoint(session_id):
    """O host (o PC que manda o Stream ao vivo) sobe o state do começo de um
    card: ?card=<o quadro do começo>, corpo como o de POST .../state abaixo
    ([quadro:int32][offset no stream:int32][retro_serialize()], compactado
    desde 2026-12-03 - state_pack) - do mesmo ponto do quadro, então o
    offset é exato."""
    _check_api_key()
    _known_session_or_404(session_id)
    card = _card_arg()
    if request.content_length and request.content_length > MAX_STATE_BYTES:
        abort(413)
    body = request.get_data(cache=False)
    if len(body) > MAX_STATE_BYTES:
        abort(413)
    if len(body) < 8:
        abort(400, "Corpo do state save inválido.")
    prune_live_states()
    if not state_pack.write_state(_live_states_dir(), checkpoint_name(session_id, card), body, 8, MAX_STATE_BYTES):
        abort(400, "State save compactado inválido.")
    return ("", 204)


@bp.get("/<session_id>/checkpoint")
def download_checkpoint(session_id):
    """O broadcaster baixa o state do começo do card (?card=) - 404 enquanto o host não mandou."""
    _check_api_key()
    _known_session_or_404(session_id)
    card = _card_arg()
    if not has_checkpoint(session_id, card):
        abort(404)
    return _send_state(state_pack.served_name(_live_states_dir(), checkpoint_name(session_id, card)))
