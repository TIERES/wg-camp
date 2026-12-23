"""Os melhores momentos no TikTok (Content Posting API, "Direct Post").

O administrador conecta a conta do WE Camp uma vez em Administração > Transmissões
(Login Kit: /admin/transmissoes/tiktok/conectar -> TikTok -> .../retorno). O site
guarda os tokens em site_settings "tiktok" e renova o de acesso (24 h) com o de
renovação (1 ano). O app do TikTok (developers.tiktok.com, produto Content Posting
API, escopos user.info.basic e video.publish, o retorno cadastrado como Redirect URI)
vem das variáveis ARENA17_TIKTOK_CLIENT_KEY / ARENA17_TIKTOK_CLIENT_SECRET.

Envio (send_highlight, numa thread - um vídeo de 60 MB segura a conexão por minutos):
creator_info (as privacidades que a conta aceita e a duração máxima), init com
FILE_UPLOAD em pedaços (5 a 64 MB; o último leva o resto), um PUT por pedaço e a
consulta do status até PUBLISH_COMPLETE ou FAILED. Enquanto o app não passa na
auditoria do TikTok, a única privacidade aceita é SELF_ONLY ("Somente eu").

Quando o broadcaster envia um vídeo novo ao site (broadcaster.api_highlights), ele vai
sozinho ao TikTok se a conta está conectada e o envio automático ligado - uma vez por
partida. No card, o administrador vê como foi e pode enviar de novo.

O TikTok de cada jogador (Minha conta > Vincular TikTok, /conta/tiktok/vincular -> TikTok ->
/conta/tiktok/retorno, cadastrado também como Redirect URI): escopos user.info.basic e
video.upload, tokens em player_tiktok. No card de uma partida dele com melhores momentos,
"Enviar ao meu TikTok" manda o vídeo como rascunho (inbox/video/init, FILE_UPLOAD em
pedaços, o status até SEND_TO_USER_INBOX): o TikTok avisa o jogador, que edita e publica
pelo próprio perfil - público, sem depender da auditoria do Direct Post. Cada envio fica em
tiktok_drafts. Enquanto o app está no Sandbox, só as contas "target users" do app autorizam.
"""
import json
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Blueprint, Response, abort, current_app, flash, redirect, request, session, url_for

from .db import get_db, get_setting, now, set_setting
from .security import login_required, validate_csrf

bp = Blueprint("tiktok", __name__)

AUTHORIZE_URL = "https://www.tiktok.com/v2/auth/authorize/"
API = "https://open.tiktokapis.com"
SCOPES = "user.info.basic,video.publish"
PLAYER_SCOPES = "user.info.basic,video.upload"
CHUNK = 10 * 1024 ** 2          # pedaços de 10 MB (o TikTok aceita de 5 a 64 MB)
MIN_CHUNK = 5 * 1024 ** 2       # abaixo disso, um pedaço só
STATUS_TRIES = 60               # a consulta do status: até 60 x 10 s
STATUS_WAIT = 10
STALE = timedelta(minutes=30)   # "enviando" mais velho que isso: o servidor reiniciou no meio
CAPTION_MAX = 2200
PRIVACY_LABELS = {"PUBLIC_TO_EVERYONE": "Público", "MUTUAL_FOLLOW_FRIENDS": "Amigos",
                  "FOLLOWER_OF_CREATOR": "Seguidores", "SELF_ONLY": "Somente eu"}
HASHTAGS = "#winningeleven #we2002 #pes #ps1 #wecamp"
# Os arquivos de verificação do site (URL properties do app do TikTok, prefixo
# https://we2002.wgs.dev.br/): /tiktok<código>.txt. Públicos por natureza.
SITE_VERIFICATION = {"uALWNtsqY8yRx6psKlroO0berCmoyeK6"}


class TikTokError(Exception):
    pass


# --- conta (site_settings "tiktok") -------------------------------------------------

def configured():
    return bool(current_app.config.get("TIKTOK_CLIENT_KEY") and current_app.config.get("TIKTOK_CLIENT_SECRET"))


def account():
    """{access_token, refresh_token, expires_at, refresh_expires_at, open_id, name,
    privacy, auto} - {} = não conectada."""
    try:
        data = json.loads(get_setting("tiktok", "") or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def _save(data):
    set_setting("tiktok", json.dumps(data))


def connected():
    return bool(account().get("refresh_token"))


def auto_send():
    data = account()
    return configured() and bool(data.get("refresh_token")) and data.get("auto", True)


def view():
    """A seção do TikTok em Administração > Transmissões."""
    data = account()
    return {"configured": configured(), "connected": bool(data.get("refresh_token")), "name": data.get("name") or "",
            "auto": data.get("auto", True), "privacy": data.get("privacy", "SELF_ONLY"),
            "privacy_options": data.get("privacy_options") or ["SELF_ONLY"], "labels": PRIVACY_LABELS,
            "redirect_uri": _redirect_uri()}


# --- HTTP -----------------------------------------------------------------------------

def _request(method, url, headers=None, body=None, timeout=120):
    """(status, texto da resposta). Os testes trocam esta função."""
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError) as error:
        raise TikTokError("sem conexão com o TikTok: %s" % error) from error


def _api(path, token, payload=None, form=None, method="POST"):
    """Uma chamada da API: JSON (payload), formulário (form, o OAuth) ou GET. Devolve o "data"."""
    headers = {}
    if token:
        headers["Authorization"] = "Bearer " + token
    if method == "GET":
        body = None
    elif form is not None:
        body = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    else:
        body = json.dumps(payload or {}).encode()
        headers["Content-Type"] = "application/json; charset=UTF-8"
    status, text = _request(method, API + path, headers, body)
    try:
        reply = json.loads(text or "{}")
    except ValueError:
        raise TikTokError("resposta inválida do TikTok (HTTP %d): %s" % (status, text[:200]))
    error = reply.get("error")
    if isinstance(error, dict) and error.get("code") not in (None, "", "ok"):
        raise TikTokError("%s: %s" % (error.get("code"), error.get("message") or "erro do TikTok"))
    if form is not None:  # o OAuth responde sem "data"
        if reply.get("error") and not isinstance(reply.get("error"), dict):
            raise TikTokError("%s: %s" % (reply.get("error"), reply.get("error_description") or ""))
        return reply
    if status >= 400:
        raise TikTokError("HTTP %d do TikTok: %s" % (status, text[:200]))
    return reply.get("data") or {}


def _stamp(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=int(seconds or 0))).isoformat(timespec="seconds")


def _store_tokens(data, reply):
    if not reply.get("access_token"):
        raise TikTokError("o TikTok não devolveu o token")
    data.update({"access_token": reply["access_token"], "refresh_token": reply.get("refresh_token") or data.get("refresh_token"),
                 "expires_at": _stamp(reply.get("expires_in")),
                 "refresh_expires_at": _stamp(reply.get("refresh_expires_in")) if reply.get("refresh_expires_in")
                 else data.get("refresh_expires_at"),
                 "open_id": reply.get("open_id") or data.get("open_id"), "scope": reply.get("scope") or data.get("scope")})
    return data


def access_token():
    """O token de acesso, renovado quando falta menos de 5 min."""
    data = account()
    if not data.get("refresh_token"):
        raise TikTokError("a conta do TikTok não está conectada")
    expires = data.get("expires_at")
    if data.get("access_token") and expires and datetime.fromisoformat(expires) > datetime.now(timezone.utc) + timedelta(minutes=5):
        return data["access_token"]
    reply = _api("/v2/oauth/token/", None, form={
        "client_key": current_app.config["TIKTOK_CLIENT_KEY"], "client_secret": current_app.config["TIKTOK_CLIENT_SECRET"],
        "grant_type": "refresh_token", "refresh_token": data["refresh_token"]})
    _save(_store_tokens(data, reply))
    return data["access_token"]


# --- envio ----------------------------------------------------------------------------

def caption(title, context):
    """A legenda do post: os jogadores, o contexto, o WE Camp e as hashtags."""
    text = "Melhores momentos: " + title + (" - " + context if context else "") + " | WE Camp\n" + HASHTAGS
    return text[:CAPTION_MAX]


def _chunks(size):
    """(tamanho do pedaço, quantos): o último leva o resto (a regra do TikTok)."""
    if size < MIN_CHUNK:
        return size, 1
    count = max(1, size // CHUNK)
    return CHUNK, count


def _upload(path, size, chunk, count, upload_url):
    """Os PUTs dos pedaços do vídeo (o último leva o resto)."""
    with open(path, "rb") as video:
        for index in range(count):
            start = index * chunk
            part = video.read(size - start if index == count - 1 else chunk)
            status, text = _request("PUT", upload_url, {
                "Content-Type": "video/mp4", "Content-Length": str(len(part)),
                "Content-Range": "bytes %d-%d/%d" % (start, start + len(part) - 1, size)}, part, timeout=600)
            if status not in (200, 201, 206):
                raise TikTokError("o envio do pedaço %d de %d falhou (HTTP %d): %s" % (index + 1, count, status, text[:200]))


def _set(app, highlight_id, **values):
    with app.app_context():
        db = get_db()
        cols = ", ".join("tiktok_%s = ?" % key for key in values)
        db.execute("UPDATE broadcast_highlights SET %s WHERE id = ?" % cols, (*values.values(), highlight_id))
        db.commit()


def send_highlight(app, highlight_id):
    """Envia o vídeo da linha highlight_id ao TikTok (thread). O resultado vai para as
    colunas tiktok_* da linha: sent (com o publish_id) ou failed (com o erro)."""
    try:
        with app.app_context():
            row = get_db().execute("SELECT * FROM broadcast_highlights WHERE id = ?", (highlight_id,)).fetchone()
            if row is None or not row["stored_name"]:
                return
            path = Path(app.config["HIGHLIGHTS_DIR"]) / row["stored_name"]
            size = path.stat().st_size
            token = access_token()
            data = account()
            creator = _api("/v2/post/publish/creator_info/query/", token)
            options = [o for o in creator.get("privacy_level_options") or [] if o in PRIVACY_LABELS] or ["SELF_ONLY"]
            if options != data.get("privacy_options"):
                data["privacy_options"] = options
                _save(data)
            privacy = data.get("privacy") if data.get("privacy") in options else (
                "SELF_ONLY" if "SELF_ONLY" in options else options[0])
            longest = creator.get("max_video_post_duration_sec")
            if longest and row["duration"] and row["duration"] > longest:
                raise TikTokError("o vídeo tem %d s e a conta aceita até %d s" % (row["duration"], longest))
            chunk, count = _chunks(size)
            init = _api("/v2/post/publish/video/init/", token, {
                "post_info": {"title": row["tiktok_caption"] or caption("WE Camp", ""), "privacy_level": privacy,
                              "disable_duet": False, "disable_comment": False, "disable_stitch": False,
                              "video_cover_timestamp_ms": 1000},
                "source_info": {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk,
                                "total_chunk_count": count}})
            publish_id, upload_url = init.get("publish_id"), init.get("upload_url")
            if not publish_id or not upload_url:
                raise TikTokError("o TikTok não devolveu o endereço de envio")
        _set(app, highlight_id, publish_id=publish_id)
        _upload(path, size, chunk, count, upload_url)
        with app.app_context():
            for _ in range(STATUS_TRIES):
                state = _api("/v2/post/publish/status/fetch/", access_token(), {"publish_id": publish_id})
                if state.get("status") == "PUBLISH_COMPLETE":
                    _set(app, highlight_id, status="sent", error="", at=now())
                    return
                if state.get("status") == "FAILED":
                    raise TikTokError("o TikTok recusou o vídeo: %s" % (state.get("fail_reason") or "sem motivo"))
                time.sleep(STATUS_WAIT)
            raise TikTokError("o TikTok não terminou de processar o vídeo em %d min" % (STATUS_TRIES * STATUS_WAIT // 60))
    except (TikTokError, OSError, ValueError) as error:
        _set(app, highlight_id, status="failed", error=str(error)[:500], at=now())


def start_send(db, highlight_id):
    """Marca a linha como "enviando" e começa o envio numa thread."""
    db.execute("UPDATE broadcast_highlights SET tiktok_status = 'sending', tiktok_error = '', tiktok_at = ? WHERE id = ?",
               (now(), highlight_id))
    db.commit()
    app = current_app._get_current_object()
    threading.Thread(target=send_highlight, args=(app, highlight_id), daemon=True).start()


def status_view(row):
    """O TikTok no card: (rótulo, erro, pode enviar de novo)."""
    status = row["tiktok_status"] or ""
    if status == "sending" and row["tiktok_at"] and datetime.fromisoformat(row["tiktok_at"]) < datetime.now(timezone.utc) - STALE:
        status = "failed"
    label = {"sending": "enviando", "sent": "enviado", "failed": "falhou"}.get(status, "")
    return {"name": "TikTok", "status": status, "label": label, "error": row["tiktok_error"] if status == "failed" else "",
            "can_send": status in ("", "failed") and configured() and connected(),
            "send_url": url_for("tiktok.send_now", live_id=row["live_match_id"]), "url": ""}


@bp.get("/tiktok<code>.txt")
def site_verification(code):
    if code not in SITE_VERIFICATION:
        abort(404)
    return Response("tiktok-developers-site-verification=" + code, mimetype="text/plain")


# --- conectar a conta (Login Kit) -------------------------------------------------------

def _redirect_uri():
    from .accounts import external_url
    return external_url("tiktok.callback")


@bp.post("/admin/transmissoes/tiktok/conectar")
@login_required
def connect():
    validate_csrf()
    if not configured():
        flash("Falta o app do TikTok no servidor (ARENA17_TIKTOK_CLIENT_KEY e ARENA17_TIKTOK_CLIENT_SECRET).", "error")
        return redirect(url_for("broadcaster.admin_page"))
    state = secrets.token_urlsafe(24)
    session["tiktok_state"] = state
    return redirect(AUTHORIZE_URL + "?" + urllib.parse.urlencode({
        "client_key": current_app.config["TIKTOK_CLIENT_KEY"], "scope": SCOPES, "response_type": "code",
        "redirect_uri": _redirect_uri(), "state": state}))


@bp.get("/admin/transmissoes/tiktok/retorno")
@login_required
def callback():
    expected = session.pop("tiktok_state", None)
    if not expected or request.args.get("state") != expected:
        flash("A conexão com o TikTok não veio desta página (state diferente). Tente de novo.", "error")
        return redirect(url_for("broadcaster.admin_page"))
    if request.args.get("error") or not request.args.get("code"):
        flash("O TikTok não autorizou: %s" % (request.args.get("error_description") or request.args.get("error") or "sem código"), "error")
        return redirect(url_for("broadcaster.admin_page"))
    try:
        reply = _api("/v2/oauth/token/", None, form={
            "client_key": current_app.config["TIKTOK_CLIENT_KEY"], "client_secret": current_app.config["TIKTOK_CLIENT_SECRET"],
            "code": request.args["code"], "grant_type": "authorization_code", "redirect_uri": _redirect_uri()})
        old = account()
        data = _store_tokens({"auto": old.get("auto", True), "privacy": old.get("privacy", "SELF_ONLY")}, reply)
        if "video.publish" not in (data.get("scope") or ""):
            raise TikTokError("a conta não deu a permissão de publicar vídeos (video.publish)")
        try:
            user = _api("/v2/user/info/?fields=open_id,display_name", data["access_token"], method="GET")
            data["name"] = (user.get("user") or {}).get("display_name") or ""
        except TikTokError:
            data["name"] = ""
        _save(data)
        get_db().commit()
        flash("Conta do TikTok conectada%s." % (": " + data["name"] if data.get("name") else ""), "success")
    except TikTokError as error:
        flash("Não consegui conectar o TikTok: %s" % error, "error")
    return redirect(url_for("broadcaster.admin_page"))


@bp.post("/admin/transmissoes/tiktok")
@login_required
def settings_form():
    validate_csrf()
    data = account()
    if request.form.get("acao") == "desconectar":
        if data.get("access_token") and configured():
            try:
                _api("/v2/oauth/revoke/", None, form={"client_key": current_app.config["TIKTOK_CLIENT_KEY"],
                                                       "client_secret": current_app.config["TIKTOK_CLIENT_SECRET"],
                                                       "token": data["access_token"]})
            except TikTokError:
                pass  # desconecta aqui mesmo assim
        _save({"auto": data.get("auto", True), "privacy": data.get("privacy", "SELF_ONLY")})
        flash("Conta do TikTok desconectada.", "success")
    else:
        data["auto"] = request.form.get("auto") == "1"
        if request.form.get("privacidade") in PRIVACY_LABELS:
            data["privacy"] = request.form["privacidade"]
        _save(data)
        flash("Ajustes do TikTok salvos.", "success")
    get_db().commit()
    return redirect(url_for("broadcaster.admin_page"))


@bp.post("/ao-vivo/<int:live_id>/tiktok")
@login_required
def send_now(live_id):
    """Administrador, no card: envia (de novo) os melhores momentos ao TikTok."""
    from .live import _redirect_back
    validate_csrf()
    db = get_db()
    row = db.execute("SELECT * FROM broadcast_highlights WHERE live_match_id = ? AND stored_name != '' AND expires_at > ?",
                     (live_id, now())).fetchone()
    if row is None:
        flash("Esta partida não tem melhores momentos para enviar.", "error")
    elif not (configured() and connected()):
        flash("Conecte a conta do TikTok em Administração > Transmissões.", "error")
    elif status_view(row)["status"] in ("sending", "sent"):
        flash("Os melhores momentos já foram (ou estão sendo) enviados ao TikTok.", "error")
    else:
        start_send(db, row["id"])
        flash("Enviando os melhores momentos ao TikTok: leva alguns minutos.", "success")
    return _redirect_back()


# --- o TikTok de cada jogador (Minha conta > Vincular TikTok) ----------------------------

DRAFT_LABELS = {"sending": "enviando ao seu TikTok", "sent": "rascunho no seu TikTok", "failed": "falhou"}


def player_link(db, player_id):
    """A linha de player_tiktok do jogador (None = não vinculado)."""
    return db.execute("SELECT * FROM player_tiktok WHERE player_id = ?", (player_id,)).fetchone()


def player_token(db, player_id):
    """O token de acesso do jogador, renovado quando falta menos de 5 min (grava; quem chama dá o commit)."""
    row = player_link(db, player_id)
    if row is None or not row["refresh_token"]:
        raise TikTokError("o TikTok não está vinculado")
    expires = row["expires_at"]
    if row["access_token"] and expires and datetime.fromisoformat(expires) > datetime.now(timezone.utc) + timedelta(minutes=5):
        return row["access_token"]
    reply = _api("/v2/oauth/token/", None, form={
        "client_key": current_app.config["TIKTOK_CLIENT_KEY"], "client_secret": current_app.config["TIKTOK_CLIENT_SECRET"],
        "grant_type": "refresh_token", "refresh_token": row["refresh_token"]})
    data = _store_tokens({"refresh_token": row["refresh_token"], "refresh_expires_at": row["refresh_expires_at"],
                          "open_id": row["open_id"], "scope": row["scope"]}, reply)
    db.execute("UPDATE player_tiktok SET access_token = ?, refresh_token = ?, expires_at = ?, refresh_expires_at = ?, "
               "scope = ? WHERE player_id = ?", (data["access_token"], data["refresh_token"], data["expires_at"],
                                                 data["refresh_expires_at"] or "", data["scope"] or "", player_id))
    return data["access_token"]


def _set_draft(app, highlight_id, player_id, **values):
    with app.app_context():
        db = get_db()
        cols = ", ".join("%s = ?" % key for key in values)
        db.execute("UPDATE tiktok_drafts SET %s WHERE highlight_id = ? AND player_id = ?" % cols,
                   (*values.values(), highlight_id, player_id))
        db.commit()


def send_draft(app, highlight_id, player_id):
    """Manda o vídeo da linha highlight_id ao TikTok do jogador, como rascunho (thread)."""
    try:
        with app.app_context():
            db = get_db()
            row = db.execute("SELECT * FROM broadcast_highlights WHERE id = ?", (highlight_id,)).fetchone()
            if row is None or not row["stored_name"]:
                raise TikTokError("o vídeo não está mais no site")
            path = Path(app.config["HIGHLIGHTS_DIR"]) / row["stored_name"]
            size = path.stat().st_size
            token = player_token(db, player_id)
            db.commit()
            chunk, count = _chunks(size)
            init = _api("/v2/post/publish/inbox/video/init/", token, {
                "source_info": {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk,
                                "total_chunk_count": count}})
            publish_id, upload_url = init.get("publish_id"), init.get("upload_url")
            if not publish_id or not upload_url:
                raise TikTokError("o TikTok não devolveu o endereço de envio")
        _set_draft(app, highlight_id, player_id, publish_id=publish_id)
        _upload(path, size, chunk, count, upload_url)
        with app.app_context():
            for _ in range(STATUS_TRIES):
                db = get_db()
                state = _api("/v2/post/publish/status/fetch/", player_token(db, player_id), {"publish_id": publish_id})
                db.commit()
                if state.get("status") in ("SEND_TO_USER_INBOX", "PUBLISH_COMPLETE"):
                    _set_draft(app, highlight_id, player_id, status="sent", error="", at=now())
                    return
                if state.get("status") == "FAILED":
                    raise TikTokError("o TikTok recusou o vídeo: %s" % (state.get("fail_reason") or "sem motivo"))
                time.sleep(STATUS_WAIT)
            raise TikTokError("o TikTok não terminou de receber o vídeo em %d min" % (STATUS_TRIES * STATUS_WAIT // 60))
    except (TikTokError, OSError, ValueError) as error:
        _set_draft(app, highlight_id, player_id, status="failed", error=str(error)[:500], at=now())


def _my_highlight(db, live_id, player):
    """(o vídeo da partida, o vínculo) quando o jogador jogou essa partida e tem o TikTok vinculado."""
    match = db.execute("SELECT players_json FROM live_matches WHERE id = ?", (live_id,)).fetchone()
    try:
        nicks = {str(n or "").strip().lower() for n in json.loads(match["players_json"] or "[]")} if match else set()
    except ValueError:
        nicks = set()
    if player is None or player["username"].lower() not in nicks:
        return None, None
    link = player_link(db, player["id"])
    row = db.execute("SELECT * FROM broadcast_highlights WHERE live_match_id = ? AND stored_name != '' AND expires_at > ?",
                     (live_id, now())).fetchone()
    return row, link


def draft_view(db, live_id):
    """O "Enviar ao meu TikTok" no card, para o jogador da partida com o TikTok vinculado (ou None)."""
    if "player_id" not in session or not configured():
        return None
    from .players import current_player
    row, link = _my_highlight(db, live_id, current_player())
    if row is None or link is None:
        return None
    draft = db.execute("SELECT * FROM tiktok_drafts WHERE highlight_id = ? AND player_id = ?",
                       (row["id"], link["player_id"])).fetchone()
    status = draft["status"] if draft else ""
    if status == "sending" and draft["at"] and datetime.fromisoformat(draft["at"]) < datetime.now(timezone.utc) - STALE:
        status = "failed"
    return {"status": status, "label": DRAFT_LABELS.get(status, ""), "error": draft["error"] if status == "failed" else "",
            "can_send": status in ("", "failed"), "send_url": url_for("tiktok.send_mine", live_id=live_id)}


def account_view(db, player_id):
    """A seção TikTok de Minha conta."""
    link = player_link(db, player_id)
    return {"configured": configured(), "linked": link is not None, "name": link["display_name"] if link else ""}


def _player_required():
    if "player_id" not in session:
        return redirect(url_for("players.login", next="/conta/"))
    return None


def _player_redirect_uri():
    from .accounts import external_url
    return external_url("tiktok.player_callback")


@bp.post("/conta/tiktok/vincular")
def link_account():
    if (response := _player_required()):
        return response
    validate_csrf()
    if not configured():
        flash("O TikTok ainda não está configurado no WE Camp.", "error")
        return redirect(url_for("players.account") + "#tiktok")
    state = secrets.token_urlsafe(24)
    session["tiktok_player_state"] = state
    return redirect(AUTHORIZE_URL + "?" + urllib.parse.urlencode({
        "client_key": current_app.config["TIKTOK_CLIENT_KEY"], "scope": PLAYER_SCOPES, "response_type": "code",
        "redirect_uri": _player_redirect_uri(), "state": state}))


@bp.get("/conta/tiktok/retorno")
def player_callback():
    if (response := _player_required()):
        return response
    back = redirect(url_for("players.account") + "#tiktok")
    expected = session.pop("tiktok_player_state", None)
    if not expected or not secrets.compare_digest(expected, request.args.get("state", "")):
        flash("A vinculação com o TikTok expirou. Tente de novo.", "error")
        return back
    if request.args.get("error") or not request.args.get("code"):
        flash("Vinculação com o TikTok cancelada.", "error")
        return back
    db = get_db()
    try:
        reply = _api("/v2/oauth/token/", None, form={
            "client_key": current_app.config["TIKTOK_CLIENT_KEY"], "client_secret": current_app.config["TIKTOK_CLIENT_SECRET"],
            "code": request.args["code"], "grant_type": "authorization_code", "redirect_uri": _player_redirect_uri()})
        data = _store_tokens({}, reply)
        if "video.upload" not in (data.get("scope") or ""):
            raise TikTokError("a conta não deu a permissão de enviar vídeos (video.upload)")
        if not data.get("open_id"):
            raise TikTokError("o TikTok não devolveu a conta")
        try:
            user = _api("/v2/user/info/?fields=open_id,display_name", data["access_token"], method="GET")
            name = (user.get("user") or {}).get("display_name") or ""
        except TikTokError:
            name = ""
    except TikTokError as error:
        current_app.logger.warning("TikTok (jogador) falhou: %s", error)
        flash("Não consegui vincular o TikTok: %s" % error, "error")
        return back
    other = db.execute("SELECT p.username FROM player_tiktok t JOIN players p ON p.id = t.player_id "
                       "WHERE t.open_id = ? AND t.player_id != ?", (data["open_id"], session["player_id"])).fetchone()
    if other:
        flash("Este TikTok já está vinculado à conta %s. Desvincule-o nela primeiro." % other["username"], "error")
        return back
    db.execute("DELETE FROM player_tiktok WHERE player_id = ?", (session["player_id"],))
    db.execute("INSERT INTO player_tiktok (player_id, open_id, display_name, access_token, refresh_token, expires_at, "
               "refresh_expires_at, scope, linked_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (session["player_id"], data["open_id"], name[:64], data["access_token"], data["refresh_token"] or "",
                data["expires_at"], data.get("refresh_expires_at") or "", data["scope"] or "", now()))
    db.commit()
    flash("TikTok vinculado%s." % (": " + name if name else ""), "success")
    return back


@bp.post("/conta/tiktok/desvincular")
def unlink_account():
    if (response := _player_required()):
        return response
    validate_csrf()
    db = get_db()
    link = player_link(db, session["player_id"])
    if link is not None and link["access_token"] and configured():
        try:
            _api("/v2/oauth/revoke/", None, form={"client_key": current_app.config["TIKTOK_CLIENT_KEY"],
                                                   "client_secret": current_app.config["TIKTOK_CLIENT_SECRET"],
                                                   "token": link["access_token"]})
        except TikTokError:
            pass  # desvincula aqui mesmo assim
    db.execute("DELETE FROM player_tiktok WHERE player_id = ?", (session["player_id"],))
    db.commit()
    flash("TikTok desvinculado.", "success")
    return redirect(url_for("players.account") + "#tiktok")


@bp.post("/ao-vivo/<int:live_id>/meu-tiktok")
def send_mine(live_id):
    """O jogador da partida, no card: manda os melhores momentos ao TikTok dele, como rascunho."""
    from .live import _redirect_back
    from .players import current_player
    if (response := _player_required()):
        return response
    validate_csrf()
    db = get_db()
    row, link = _my_highlight(db, live_id, current_player())
    view = draft_view(db, live_id)
    if row is None:
        flash("Esta partida não tem melhores momentos seus para enviar.", "error")
    elif link is None:
        flash("Vincule o seu TikTok em Minha conta.", "error")
    elif view and not view["can_send"]:
        flash("Os melhores momentos já foram (ou estão sendo) enviados ao seu TikTok.", "error")
    else:
        db.execute("INSERT INTO tiktok_drafts (highlight_id, player_id, status, error, publish_id, at) "
                   "VALUES (?, ?, 'sending', '', '', ?) ON CONFLICT (highlight_id, player_id) DO UPDATE SET "
                   "status = 'sending', error = '', publish_id = '', at = excluded.at", (row["id"], link["player_id"], now()))
        db.commit()
        app = current_app._get_current_object()
        threading.Thread(target=send_draft, args=(app, row["id"], link["player_id"]), daemon=True).start()
        flash("Enviando os melhores momentos ao seu TikTok: em alguns minutos chega uma notificação no app para "
              "você editar e publicar.", "success")
    return _redirect_back()
