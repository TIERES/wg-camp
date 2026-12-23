"""Os melhores momentos na Página do Facebook do WE Camp, como Reels (Graph API).

O mesmo app da Meta do Instagram (ARENA17_INSTAGRAM_APP_ID / ARENA17_INSTAGRAM_APP_SECRET),
com o caso de uso "Gerenciar tudo na sua Página" e uma configuração própria do Facebook
Login for Business: ARENA17_FACEBOOK_CONFIG_ID (a "Identificação da configuração"; ativos:
Páginas; permissões pages_show_list, pages_read_engagement e pages_manage_posts). O
administrador conecta a Página uma vez em Administração > Transmissões
(/admin/transmissoes/facebook/conectar -> o login da Meta -> .../retorno): o código vira o
token do usuário (o de usuário do sistema não vence; um token de usuário comum é trocado
pelo longo, fb_exchange_token), e /me/accounts dá a Página e o token dela - que, vindo de um
token longo, não vence. Fica em site_settings "facebook". Publicando só na própria Página
(o administrador tem função no app), funciona em modo de desenvolvimento, sem a revisão.

Envio (send_highlight, numa thread), com o mesmo link secreto do vídeo do Instagram (o
Facebook busca o arquivo; o site não tem robots.txt que o impeça):
- até REEL_MAX s (o limite dos Reels, 3-90 s): POST /{página}/video_reels upload_phase=start
  (o video_id), o envio por URL (rupload.facebook.com, cabeçalho file_url), a espera pelo
  upload, o upload_phase=finish com video_state=PUBLISHED e a legenda, e a espera pela
  publicação (fields=status);
- mais longo: um vídeo comum da Página (POST /{página}/videos com file_url).
O link do post (permalink_url do vídeo) fica na linha para o card. A legenda é a do
Instagram, com o link do Facebook dos jogadores que pedem para ser marcados (Minha conta >
Redes sociais): a API não marca pessoas num post de Página.
"""
import json
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from flask import Blueprint, current_app, flash, redirect, request, session, url_for

from . import social
from .db import get_db, get_setting, now, set_setting
from .security import login_required, validate_csrf

bp = Blueprint("facebook", __name__)

VERSION = "v27.0"
AUTHORIZE_URL = "https://www.facebook.com/%s/dialog/oauth" % VERSION
GRAPH = "https://graph.facebook.com/" + VERSION
TOKEN_URL = GRAPH + "/oauth/access_token"
UPLOAD = "https://rupload.facebook.com/video-upload/" + VERSION
REEL_MIN, REEL_MAX = 3, 90      # a duração aceita nos Reels (s); fora disso, vídeo comum
STATUS_TRIES = 60               # cada espera: até 60 x 10 s
STATUS_WAIT = 10
STALE = timedelta(minutes=30)
EXPIRED_CODES = {190, 102}


class FacebookError(Exception):
    pass


# --- conta (site_settings "facebook") -------------------------------------------------

def configured():
    return all(current_app.config.get(key) for key in ("INSTAGRAM_APP_ID", "INSTAGRAM_APP_SECRET", "FACEBOOK_CONFIG_ID"))


def account():
    """{access_token (o da Página), page_id, page_name, auto} - {} = não conectada."""
    try:
        data = json.loads(get_setting("facebook", "") or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def _save(data):
    set_setting("facebook", json.dumps(data))


def connected():
    data = account()
    return bool(data.get("access_token") and data.get("page_id"))


def auto_send():
    return configured() and connected() and account().get("auto", True)


def view():
    """A seção do Facebook em Administração > Transmissões."""
    data = account()
    return {"configured": configured(), "connected": connected(), "page": data.get("page_name") or "",
            "auto": data.get("auto", True), "redirect_uri": _redirect_uri()}


# --- HTTP -----------------------------------------------------------------------------

def _request(method, url, body=None, timeout=120, headers=None):
    """(status, texto da resposta). Os testes trocam esta função."""
    sent = dict(headers or {})
    if body is not None and "Content-Type" not in sent:
        sent["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=body, method=method, headers=sent)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError) as error:
        raise FacebookError("sem conexão com o Facebook: %s" % error) from error


def _reply(status, text):
    try:
        reply = json.loads(text or "{}")
    except ValueError:
        raise FacebookError("resposta inválida do Facebook (HTTP %d): %s" % (status, text[:200]))
    error = reply.get("error") if isinstance(reply, dict) else None
    if error or status >= 400:
        if isinstance(error, dict):
            message = error.get("error_user_msg") or error.get("message") or "erro do Facebook"
            if error.get("code") in EXPIRED_CODES:
                message += " - conecte a Página do Facebook de novo"
            raise FacebookError("%s (código %s)" % (message, error.get("code")))
        raise FacebookError("%s: %s" % (error or "HTTP %d" % status, text[:200]))
    return reply


def _call(method, url, params):
    """Uma chamada (GET: params na URL; POST: formulário). Devolve o JSON."""
    query = urllib.parse.urlencode(params)
    if method == "GET":
        return _reply(*_request("GET", url + ("&" if "?" in url else "?") + query))
    return _reply(*_request("POST", url, query.encode()))


# --- envio ----------------------------------------------------------------------------

def _set(app, highlight_id, **values):
    with app.app_context():
        db = get_db()
        cols = ", ".join("facebook_%s = ?" % key for key in values)
        db.execute("UPDATE broadcast_highlights SET %s WHERE id = ?" % cols, (*values.values(), highlight_id))
        db.commit()


def _phase_error(state):
    """A mensagem de erro de alguma fase do status do vídeo ("" = nenhum)."""
    for phase in ("uploading_phase", "processing_phase", "publishing_phase"):
        part = state.get(phase) or {}
        if part.get("status") == "error" or part.get("publish_status") == "error":
            failure = part.get("error") or part.get("errors") or {}
            if isinstance(failure, list):
                failure = failure[0] if failure else {}
            return (failure.get("message") if isinstance(failure, dict) else str(failure)) or phase
    if state.get("video_status") in ("error", "upload_failed", "expired"):
        return state["video_status"]
    return ""


def _wait(video_id, token, done, what):
    """Consulta o status do vídeo até done(status) (ou um erro)."""
    for _ in range(STATUS_TRIES):
        state = _call("GET", "%s/%s" % (GRAPH, video_id), {"fields": "status", "access_token": token}).get("status") or {}
        failure = _phase_error(state)
        if failure:
            raise FacebookError("o Facebook recusou o vídeo: %s" % failure)
        if done(state):
            return
        time.sleep(STATUS_WAIT)
    raise FacebookError("o Facebook não terminou de %s o vídeo em %d min" % (what, STATUS_TRIES * STATUS_WAIT // 60))


def _uploaded(state):
    return (state.get("uploading_phase") or {}).get("status") in ("complete", "completed") \
        or state.get("video_status") in ("upload_complete", "processing", "ready")


def _published(state):
    publishing = state.get("publishing_phase") or {}
    return publishing.get("publish_status") == "published" or publishing.get("status") in ("complete", "completed")


def _ready(state):
    return state.get("video_status") == "ready" or _published(state)


def _reel(page, token, video_url, description, highlight_id, app):
    start = _call("POST", "%s/%s/video_reels" % (GRAPH, page), {"upload_phase": "start", "access_token": token})
    video = start.get("video_id")
    if not video:
        raise FacebookError("o Facebook não devolveu o vídeo do Reels")
    _set(app, highlight_id, media_id=str(video))
    sent = _reply(*_request("POST", "%s/%s" % (UPLOAD, video), b"",
                            headers={"Authorization": "OAuth " + token, "file_url": video_url}))
    if not sent.get("success"):
        raise FacebookError("o Facebook não buscou o vídeo")
    _wait(video, token, _uploaded, "receber")
    done = _call("POST", "%s/%s/video_reels" % (GRAPH, page), {
        "video_id": video, "upload_phase": "finish", "video_state": "PUBLISHED", "description": description,
        "access_token": token})
    if not done.get("success"):
        raise FacebookError("o Facebook não publicou o Reels")
    _wait(video, token, _published, "publicar")
    return video


def _video(page, token, video_url, description, highlight_id, app):
    video = _call("POST", "%s/%s/videos" % (GRAPH, page), {
        "file_url": video_url, "description": description, "access_token": token}).get("id")
    if not video:
        raise FacebookError("o Facebook não devolveu o vídeo")
    _set(app, highlight_id, media_id=str(video))
    _wait(video, token, _ready, "processar")
    return video


def send_highlight(app, highlight_id, video_url):
    """Publica o vídeo da linha highlight_id na Página (thread). video_url: o link público."""
    try:
        with app.app_context():
            row = get_db().execute("SELECT * FROM broadcast_highlights WHERE id = ?", (highlight_id,)).fetchone()
            if row is None or not row["stored_name"]:
                return
            data = account()
            token, page = data.get("access_token"), data.get("page_id")
            if not (token and page):
                raise FacebookError("a Página do Facebook não está conectada")
            players = social.match_players(get_db(), row["live_match_id"])
            description = social.with_players(row["tiktok_caption"] or "", players, "facebook")
            duration = float(row["duration"] or 0)
        reel = REEL_MIN <= duration <= REEL_MAX or not duration
        video = (_reel if reel else _video)(page, token, video_url, description, highlight_id, app)
        try:
            link = _call("GET", "%s/%s" % (GRAPH, video), {"fields": "permalink_url", "access_token": token}).get("permalink_url") or ""
        except FacebookError:
            link = ""  # publicado mesmo assim; só sem o link no card
        if link.startswith("/"):
            link = "https://www.facebook.com" + link
        _set(app, highlight_id, status="sent", error="", media_id=str(video), url=link, at=now())
    except (FacebookError, OSError, ValueError) as error:
        _set(app, highlight_id, status="failed", error=str(error)[:500], at=now())


def start_send(db, highlight_id):
    """Marca a linha como "enviando" e começa a publicação numa thread (dentro de uma requisição)."""
    from .instagram import public_url
    row = db.execute("SELECT * FROM broadcast_highlights WHERE id = ?", (highlight_id,)).fetchone()
    if not row["public_token"]:
        db.execute("UPDATE broadcast_highlights SET public_token = ? WHERE id = ?", (secrets.token_urlsafe(24), highlight_id))
        row = db.execute("SELECT * FROM broadcast_highlights WHERE id = ?", (highlight_id,)).fetchone()
    db.execute("UPDATE broadcast_highlights SET facebook_status = 'sending', facebook_error = '', facebook_at = ? "
               "WHERE id = ?", (now(), highlight_id))
    db.commit()
    app = current_app._get_current_object()
    threading.Thread(target=send_highlight, args=(app, highlight_id, public_url(row)), daemon=True).start()


def status_view(row):
    """O Facebook no card."""
    status = row["facebook_status"] or ""
    if status == "sending" and row["facebook_at"] and datetime.fromisoformat(row["facebook_at"]) < datetime.now(timezone.utc) - STALE:
        status = "failed"
    label = {"sending": "enviando", "sent": "enviado", "failed": "falhou"}.get(status, "")
    return {"name": "Facebook", "status": status, "label": label,
            "error": row["facebook_error"] if status == "failed" else "",
            "can_send": status in ("", "failed") and configured() and connected(),
            "send_url": url_for("facebook.send_now", live_id=row["live_match_id"]),
            "url": row["facebook_url"] if status == "sent" else ""}


# --- conectar a Página ----------------------------------------------------------------

def _redirect_uri():
    from .accounts import external_url
    return external_url("facebook.callback")


@bp.post("/admin/transmissoes/facebook/conectar")
@login_required
def connect():
    validate_csrf()
    if not configured():
        flash("Falta a configuração do Facebook no servidor (ARENA17_FACEBOOK_CONFIG_ID, com o app do Instagram).", "error")
        return redirect(url_for("broadcaster.admin_page"))
    state = secrets.token_urlsafe(24)
    session["facebook_state"] = state
    return redirect(AUTHORIZE_URL + "?" + urllib.parse.urlencode({
        "client_id": current_app.config["INSTAGRAM_APP_ID"], "config_id": current_app.config["FACEBOOK_CONFIG_ID"],
        "redirect_uri": _redirect_uri(), "response_type": "code", "state": state}))


@bp.get("/admin/transmissoes/facebook/retorno")
@login_required
def callback():
    expected = session.pop("facebook_state", None)
    if not expected or request.args.get("state") != expected:
        flash("A conexão com o Facebook não veio desta página (state diferente). Tente de novo.", "error")
        return redirect(url_for("broadcaster.admin_page"))
    code = (request.args.get("code") or "").removesuffix("#_")
    if request.args.get("error") or not code:
        flash("O Facebook não autorizou: %s" % (request.args.get("error_description") or request.args.get("error") or "sem código"), "error")
        return redirect(url_for("broadcaster.admin_page"))
    app_id, secret = current_app.config["INSTAGRAM_APP_ID"], current_app.config["INSTAGRAM_APP_SECRET"]
    try:
        reply = _call("GET", TOKEN_URL, {"client_id": app_id, "client_secret": secret,
                                         "redirect_uri": _redirect_uri(), "code": code})
        token = reply.get("access_token")
        if not token:
            raise FacebookError("a Meta não devolveu o token")
        if reply.get("expires_in"):
            # Um token de usuário comum (vence): o longo, para o token da Página não vencer.
            token = _call("GET", TOKEN_URL, {"grant_type": "fb_exchange_token", "client_id": app_id,
                                             "client_secret": secret, "fb_exchange_token": token}).get("access_token") or token
        pages = [page for page in _call("GET", GRAPH + "/me/accounts", {"fields": "id,name,access_token", "access_token": token}
                                        ).get("data") or [] if page.get("id") and page.get("access_token")]
        if not pages:
            raise FacebookError("nenhuma Página foi escolhida na autorização")
        chosen = next((page for page in pages if "camp" in (page.get("name") or "").lower()), pages[0])
        old = account()
        _save({"access_token": chosen["access_token"], "page_id": str(chosen["id"]), "page_name": chosen.get("name") or "",
               "auto": old.get("auto", True)})
        get_db().commit()
        flash("Página do Facebook conectada%s." % (": " + chosen["name"] if chosen.get("name") else ""), "success")
    except FacebookError as error:
        flash("Não consegui conectar o Facebook: %s" % error, "error")
    return redirect(url_for("broadcaster.admin_page"))


@bp.post("/admin/transmissoes/facebook")
@login_required
def settings_form():
    validate_csrf()
    data = account()
    if request.form.get("acao") == "desconectar":
        _save({"auto": data.get("auto", True)})
        flash("Página do Facebook desconectada.", "success")
    else:
        data["auto"] = request.form.get("auto") == "1"
        _save(data)
        flash("Ajustes do Facebook salvos.", "success")
    get_db().commit()
    return redirect(url_for("broadcaster.admin_page"))


@bp.post("/ao-vivo/<int:live_id>/facebook")
@login_required
def send_now(live_id):
    """Administrador, no card: publica (de novo) os melhores momentos na Página."""
    from .live import _redirect_back
    validate_csrf()
    db = get_db()
    row = db.execute("SELECT * FROM broadcast_highlights WHERE live_match_id = ? AND stored_name != '' AND expires_at > ?",
                     (live_id, now())).fetchone()
    if row is None:
        flash("Esta partida não tem melhores momentos para enviar.", "error")
    elif not (configured() and connected()):
        flash("Conecte a Página do Facebook em Administração > Transmissões.", "error")
    elif status_view(row)["status"] in ("sending", "sent"):
        flash("Os melhores momentos já foram (ou estão sendo) publicados no Facebook.", "error")
    else:
        start_send(db, row["id"])
        flash("Publicando os melhores momentos no Facebook: leva alguns minutos.", "success")
    return _redirect_back()
