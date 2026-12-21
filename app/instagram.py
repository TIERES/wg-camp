"""Os melhores momentos no Instagram, como Reels (Instagram API with Instagram Login).

O administrador conecta a conta profissional (Empresa ou Criador de conteúdo) do WE Camp
uma vez em Administração > Transmissões (/admin/transmissoes/instagram/conectar ->
Instagram -> .../retorno). O site troca o código por um token de longa duração (60 dias),
guarda em site_settings "instagram" e o renova (a renovação vale de novo 60 dias; só
depois de 24 h de idade) a cada envio e a cada visita à página do Admin. O app da Meta
(developers.facebook.com, produto Instagram > "API setup with Instagram login", escopos
instagram_business_basic e instagram_business_content_publish, o retorno como "OAuth
redirect URI") vem de ARENA17_INSTAGRAM_APP_ID / ARENA17_INSTAGRAM_APP_SECRET - o ID e
a chave secreta "do app do Instagram", não os do app da Meta.

O Instagram não recebe o arquivo: ele busca o vídeo num endereço público. Cada vídeo tem
um link secreto (/destaques/<token>.mp4, broadcast_highlights.public_token) que vale
enquanto o vídeo está no site (48 h). Envio (send_highlight, numa thread): o contêiner
(media_type=REELS, video_url, caption), a consulta do status até FINISHED e o
media_publish; o link do post (permalink) fica na linha para o card.

Como o app só publica na própria conta (com função no app: "Instagram tester"), ele
funciona em modo de desenvolvimento, sem a revisão da Meta.
"""
import json
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from flask import Blueprint, abort, current_app, flash, redirect, request, send_from_directory, session, url_for

from .db import get_db, get_setting, now, set_setting
from .security import login_required, validate_csrf

bp = Blueprint("instagram", __name__)

AUTHORIZE_URL = "https://www.instagram.com/oauth/authorize"
TOKEN_URL = "https://api.instagram.com/oauth/access_token"
GRAPH = "https://graph.instagram.com"
SCOPES = "instagram_business_basic,instagram_business_content_publish"
STATUS_TRIES = 60               # a consulta do contêiner: até 60 x 10 s
STATUS_WAIT = 10
REFRESH_AFTER = timedelta(days=1)   # o Instagram só renova um token com 24 h ou mais
STALE = timedelta(minutes=30)


class InstagramError(Exception):
    pass


# --- conta (site_settings "instagram") ------------------------------------------------

def configured():
    return bool(current_app.config.get("INSTAGRAM_APP_ID") and current_app.config.get("INSTAGRAM_APP_SECRET"))


def account():
    """{access_token, expires_at, refreshed_at, user_id, username, auto} - {} = não conectada."""
    try:
        data = json.loads(get_setting("instagram", "") or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def _save(data):
    set_setting("instagram", json.dumps(data))


def connected():
    return bool(account().get("access_token"))


def auto_send():
    data = account()
    return configured() and bool(data.get("access_token")) and data.get("auto", True)


def view():
    """A seção do Instagram em Administração > Transmissões (renova o token, se já pode)."""
    from .timeutil import format_local
    error = ""
    if configured() and connected():
        try:
            access_token()
        except InstagramError as failure:
            error = str(failure)
    data = account()
    return {"configured": configured(), "connected": bool(data.get("access_token")), "username": data.get("username") or "",
            "auto": data.get("auto", True), "error": error, "redirect_uri": _redirect_uri(),
            "expires": format_local(data["expires_at"], "%d/%m/%Y") if data.get("expires_at") else ""}


# --- HTTP -----------------------------------------------------------------------------

def _request(method, url, body=None, timeout=120):
    """(status, texto da resposta). Os testes trocam esta função."""
    headers = {"Content-Type": "application/x-www-form-urlencoded"} if body is not None else {}
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError) as error:
        raise InstagramError("sem conexão com o Instagram: %s" % error) from error


def _call(method, url, params):
    """Uma chamada (GET: params na URL; POST: formulário). Devolve o JSON."""
    query = urllib.parse.urlencode(params)
    if method == "GET":
        status, text = _request("GET", url + ("&" if "?" in url else "?") + query)
    else:
        status, text = _request("POST", url, query.encode())
    try:
        reply = json.loads(text or "{}")
    except ValueError:
        raise InstagramError("resposta inválida do Instagram (HTTP %d): %s" % (status, text[:200]))
    error = reply.get("error") if isinstance(reply, dict) else None
    if error or status >= 400:
        if isinstance(error, dict):
            message = error.get("error_user_msg") or error.get("message") or "erro do Instagram"
            raise InstagramError("%s (código %s)" % (message, error.get("code")))
        raise InstagramError("%s: %s" % (error or "HTTP %d" % status, reply.get("error_message") or text[:200]))
    return reply


def _stamp(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=int(seconds or 0))).isoformat(timespec="seconds")


def access_token():
    """O token de longa duração, renovado quando já tem 24 h (vale mais 60 dias)."""
    data = account()
    if not data.get("access_token"):
        raise InstagramError("a conta do Instagram não está conectada")
    moment = datetime.now(timezone.utc)
    if data.get("expires_at") and datetime.fromisoformat(data["expires_at"]) <= moment:
        raise InstagramError("a autorização do Instagram venceu: conecte a conta de novo")
    refreshed = data.get("refreshed_at")
    if not refreshed or datetime.fromisoformat(refreshed) < moment - REFRESH_AFTER:
        reply = _call("GET", GRAPH + "/refresh_access_token",
                      {"grant_type": "ig_refresh_token", "access_token": data["access_token"]})
        if reply.get("access_token"):
            data.update(access_token=reply["access_token"], expires_at=_stamp(reply.get("expires_in")),
                        refreshed_at=moment.isoformat(timespec="seconds"))
            _save(data)
    return data["access_token"]


# --- envio ----------------------------------------------------------------------------

def _set(app, highlight_id, **values):
    with app.app_context():
        db = get_db()
        cols = ", ".join("instagram_%s = ?" % key for key in values)
        db.execute("UPDATE broadcast_highlights SET %s WHERE id = ?" % cols, (*values.values(), highlight_id))
        db.commit()


def send_highlight(app, highlight_id, video_url):
    """Publica o vídeo da linha highlight_id como Reels (thread). video_url: o link
    público (montado na requisição, que sabe o endereço do site)."""
    try:
        with app.app_context():
            row = get_db().execute("SELECT * FROM broadcast_highlights WHERE id = ?", (highlight_id,)).fetchone()
            if row is None or not row["stored_name"]:
                return
            token = access_token()
            user = account().get("user_id") or "me"
            container = _call("POST", "%s/%s/media" % (GRAPH, user), {
                "media_type": "REELS", "video_url": video_url, "caption": row["tiktok_caption"],
                "share_to_feed": "true", "access_token": token}).get("id")
        if not container:
            raise InstagramError("o Instagram não devolveu o contêiner do vídeo")
        _set(app, highlight_id, media_id=str(container))
        for _ in range(STATUS_TRIES):
            state = _call("GET", "%s/%s" % (GRAPH, container), {"fields": "status_code,status", "access_token": token})
            code = state.get("status_code")
            if code == "FINISHED":
                break
            if code in ("ERROR", "EXPIRED"):
                raise InstagramError("o Instagram recusou o vídeo: %s" % (state.get("status") or code))
            time.sleep(STATUS_WAIT)
        else:
            raise InstagramError("o Instagram não terminou de processar o vídeo em %d min" % (STATUS_TRIES * STATUS_WAIT // 60))
        media = _call("POST", "%s/%s/media_publish" % (GRAPH, user), {"creation_id": container, "access_token": token}).get("id")
        if not media:
            raise InstagramError("o Instagram não publicou o vídeo")
        try:
            link = _call("GET", "%s/%s" % (GRAPH, media), {"fields": "permalink", "access_token": token}).get("permalink") or ""
        except InstagramError:
            link = ""  # publicado mesmo assim; só sem o link no card
        _set(app, highlight_id, status="sent", error="", media_id=str(media), url=link, at=now())
    except (InstagramError, OSError, ValueError) as error:
        _set(app, highlight_id, status="failed", error=str(error)[:500], at=now())


def public_url(row):
    from .accounts import absolute_url
    return absolute_url(url_for("instagram.public_video", token=row["public_token"]))


def start_send(db, highlight_id):
    """Marca a linha como "enviando" e começa a publicação numa thread (dentro de uma requisição)."""
    row = db.execute("SELECT * FROM broadcast_highlights WHERE id = ?", (highlight_id,)).fetchone()
    if not row["public_token"]:
        db.execute("UPDATE broadcast_highlights SET public_token = ? WHERE id = ?", (secrets.token_urlsafe(24), highlight_id))
        row = db.execute("SELECT * FROM broadcast_highlights WHERE id = ?", (highlight_id,)).fetchone()
    db.execute("UPDATE broadcast_highlights SET instagram_status = 'sending', instagram_error = '', instagram_at = ? "
               "WHERE id = ?", (now(), highlight_id))
    db.commit()
    app = current_app._get_current_object()
    threading.Thread(target=send_highlight, args=(app, highlight_id, public_url(row)), daemon=True).start()


def status_view(row):
    """O Instagram no card."""
    status = row["instagram_status"] or ""
    if status == "sending" and row["instagram_at"] and datetime.fromisoformat(row["instagram_at"]) < datetime.now(timezone.utc) - STALE:
        status = "failed"
    label = {"sending": "enviando", "sent": "enviado", "failed": "falhou"}.get(status, "")
    return {"name": "Instagram", "status": status, "label": label,
            "error": row["instagram_error"] if status == "failed" else "",
            "can_send": status in ("", "failed") and configured() and connected(),
            "send_url": url_for("instagram.send_now", live_id=row["live_match_id"]),
            "url": row["instagram_url"] if status == "sent" else ""}


@bp.get("/destaques/<token>.mp4")
def public_video(token):
    """O vídeo pelo link secreto: o Instagram busca daqui (sem login), enquanto está no site."""
    row = get_db().execute("SELECT * FROM broadcast_highlights WHERE public_token = ? AND stored_name != '' "
                           "AND expires_at > ?", (token, now())).fetchone()
    if row is None or len(token) < 20:
        abort(404)
    return send_from_directory(current_app.config["HIGHLIGHTS_DIR"], row["stored_name"], mimetype="video/mp4")


# --- conectar a conta -----------------------------------------------------------------

def _redirect_uri():
    from .accounts import external_url
    return external_url("instagram.callback")


@bp.post("/admin/transmissoes/instagram/conectar")
@login_required
def connect():
    validate_csrf()
    if not configured():
        flash("Falta o app do Instagram no servidor (ARENA17_INSTAGRAM_APP_ID e ARENA17_INSTAGRAM_APP_SECRET).", "error")
        return redirect(url_for("broadcaster.admin_page"))
    state = secrets.token_urlsafe(24)
    session["instagram_state"] = state
    return redirect(AUTHORIZE_URL + "?" + urllib.parse.urlencode({
        "client_id": current_app.config["INSTAGRAM_APP_ID"], "redirect_uri": _redirect_uri(),
        "response_type": "code", "scope": SCOPES, "state": state}))


@bp.get("/admin/transmissoes/instagram/retorno")
@login_required
def callback():
    expected = session.pop("instagram_state", None)
    if not expected or request.args.get("state") != expected:
        flash("A conexão com o Instagram não veio desta página (state diferente). Tente de novo.", "error")
        return redirect(url_for("broadcaster.admin_page"))
    code = (request.args.get("code") or "").removesuffix("#_")
    if request.args.get("error") or not code:
        flash("O Instagram não autorizou: %s" % (request.args.get("error_description") or request.args.get("error") or "sem código"), "error")
        return redirect(url_for("broadcaster.admin_page"))
    try:
        reply = _call("POST", TOKEN_URL, {
            "client_id": current_app.config["INSTAGRAM_APP_ID"], "client_secret": current_app.config["INSTAGRAM_APP_SECRET"],
            "grant_type": "authorization_code", "redirect_uri": _redirect_uri(), "code": code})
        if isinstance(reply.get("data"), list) and reply["data"]:
            reply = reply["data"][0]
        permissions = reply.get("permissions") or ""
        if permissions and "instagram_business_content_publish" not in str(permissions):
            raise InstagramError("a conta não deu a permissão de publicar (instagram_business_content_publish)")
        short = reply.get("access_token")
        if not short:
            raise InstagramError("o Instagram não devolveu o token")
        long = _call("GET", GRAPH + "/access_token", {"grant_type": "ig_exchange_token",
                                                     "client_secret": current_app.config["INSTAGRAM_APP_SECRET"],
                                                     "access_token": short})
        token = long.get("access_token") or short
        me = _call("GET", GRAPH + "/me", {"fields": "user_id,username", "access_token": token})
        old = account()
        _save({"access_token": token, "expires_at": _stamp(long.get("expires_in") or 3600),
               "refreshed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "user_id": str(me.get("user_id") or reply.get("user_id") or ""), "username": me.get("username") or "",
               "auto": old.get("auto", True)})
        get_db().commit()
        flash("Conta do Instagram conectada%s." % (": @" + me["username"] if me.get("username") else ""), "success")
    except InstagramError as error:
        flash("Não consegui conectar o Instagram: %s" % error, "error")
    return redirect(url_for("broadcaster.admin_page"))


@bp.post("/admin/transmissoes/instagram")
@login_required
def settings_form():
    validate_csrf()
    data = account()
    if request.form.get("acao") == "desconectar":
        _save({"auto": data.get("auto", True)})
        flash("Conta do Instagram desconectada.", "success")
    else:
        data["auto"] = request.form.get("auto") == "1"
        _save(data)
        flash("Ajustes do Instagram salvos.", "success")
    get_db().commit()
    return redirect(url_for("broadcaster.admin_page"))


@bp.post("/ao-vivo/<int:live_id>/instagram")
@login_required
def send_now(live_id):
    """Administrador, no card: publica (de novo) os melhores momentos no Instagram."""
    from .live import _redirect_back
    validate_csrf()
    db = get_db()
    row = db.execute("SELECT * FROM broadcast_highlights WHERE live_match_id = ? AND stored_name != '' AND expires_at > ?",
                     (live_id, now())).fetchone()
    if row is None:
        flash("Esta partida não tem melhores momentos para enviar.", "error")
    elif not (configured() and connected()):
        flash("Conecte a conta do Instagram em Administração > Transmissões.", "error")
    elif status_view(row)["status"] in ("sending", "sent"):
        flash("Os melhores momentos já foram (ou estão sendo) publicados no Instagram.", "error")
    else:
        start_send(db, row["id"])
        flash("Publicando os melhores momentos no Instagram: leva alguns minutos.", "success")
    return _redirect_back()
