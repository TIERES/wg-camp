"""Os melhores momentos no Threads (Threads API), como o Instagram (app/instagram.py).

O administrador conecta o perfil do Threads do WE Camp uma vez em Administração >
Transmissões (/admin/transmissoes/threads/conectar -> threads.com/oauth/authorize ->
.../retorno). O código vira um token curto (1 h, POST /oauth/access_token), que vira um
token longo (60 dias, th_exchange_token); o site o renova (th_refresh_token) quando ele
tem mais de REFRESH_AFTER - a cada envio e ao abrir a página de Transmissões. Fica em
site_settings "threads" com o ID e o @ do perfil.

O app vem de ARENA17_THREADS_APP_ID / ARENA17_THREADS_APP_SECRET: o "ID do app do
Threads" e a "Chave secreta do app do Threads" (Configurações do app > Básico, no app da
Meta com o caso de uso "Acessar a API do Threads"; não são o ID e a chave do app da Meta),
permissões threads_basic e threads_content_publish, o retorno como URL de redirecionamento.
Publicando só no próprio perfil (com a função "testador do Threads"), funciona em modo de
desenvolvimento, sem a revisão da Meta.

Envio (send_highlight, numa thread): o contêiner (media_type=VIDEO, video_url - o mesmo
link secreto do Instagram -, text), a consulta do status até FINISHED e o threads_publish;
o link do post (permalink) fica na linha para o card. O texto tem até 500 caracteres e um
só tópico (topic_tag): sem as hashtags da legenda do TikTok/Instagram.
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

bp = Blueprint("threads", __name__)

AUTHORIZE_URL = "https://threads.com/oauth/authorize"
HOST = "https://graph.threads.com"
GRAPH = HOST + "/v1.0"
SCOPES = "threads_basic,threads_content_publish"
TEXT_MAX = 500
TOPIC = "WE Camp"
STATUS_TRIES = 60               # a consulta do contêiner: até 60 x 10 s
STATUS_WAIT = 10
STALE = timedelta(minutes=30)
REFRESH_AFTER = timedelta(days=7)   # o Threads só renova tokens com mais de 24 h
EXPIRED_CODES = {190, 102}


class ThreadsError(Exception):
    pass


# --- conta (site_settings "threads") --------------------------------------------------

def configured():
    return all(current_app.config.get(key) for key in ("THREADS_APP_ID", "THREADS_APP_SECRET"))


def account():
    """{access_token, expires_at, refreshed_at, user_id, username, auto} - {} = não conectada."""
    try:
        data = json.loads(get_setting("threads", "") or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def _save(data):
    set_setting("threads", json.dumps(data))


def connected():
    return bool(account().get("access_token"))


def auto_send():
    data = account()
    return configured() and bool(data.get("access_token")) and data.get("auto", True)


def view():
    """A seção do Threads em Administração > Transmissões (e a renovação do token)."""
    from .timeutil import format_local
    error = ""
    if configured() and connected():
        try:
            access_token()
            get_db().commit()
        except ThreadsError as failure:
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
        raise ThreadsError("sem conexão com o Threads: %s" % error) from error


def _call(method, url, params):
    """Uma chamada (GET: params na URL; POST: formulário). Devolve o JSON."""
    query = urllib.parse.urlencode(params)
    if method == "GET":
        status, text = _request("GET", url + ("&" if "?" in url else "?") + query)
    else:
        status, text = _request("POST", url, query.encode())
    try:
        # O ID do usuário é um número grande: como texto, para não perder dígitos.
        reply = json.loads(text or "{}", parse_int=str)
    except ValueError:
        raise ThreadsError("resposta inválida do Threads (HTTP %d): %s" % (status, text[:200]))
    error = reply.get("error") if isinstance(reply, dict) else None
    if error or status >= 400:
        if isinstance(error, dict):
            message = error.get("error_user_msg") or error.get("message") or "erro do Threads"
            if str(error.get("code")) in {str(code) for code in EXPIRED_CODES}:
                message += " - conecte o Threads de novo"
            raise ThreadsError("%s (código %s)" % (message, error.get("code")))
        raise ThreadsError("%s: %s" % (error or "HTTP %d" % status, reply.get("error_message") or text[:200]))
    return reply


def _stamp(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=int(seconds or 0))).isoformat(timespec="seconds")


def access_token():
    """O token longo, renovado quando passou de REFRESH_AFTER (grava; quem chama dá o commit)."""
    data = account()
    if not data.get("access_token"):
        raise ThreadsError("o Threads não está conectado")
    stamp = datetime.now(timezone.utc)
    if data.get("expires_at") and datetime.fromisoformat(data["expires_at"]) <= stamp:
        raise ThreadsError("a autorização do Threads venceu: conecte de novo")
    refreshed = data.get("refreshed_at")
    if not refreshed or datetime.fromisoformat(refreshed) <= stamp - REFRESH_AFTER:
        reply = _call("GET", HOST + "/refresh_access_token",
                      {"grant_type": "th_refresh_token", "access_token": data["access_token"]})
        if reply.get("access_token"):
            data.update(access_token=reply["access_token"], refreshed_at=stamp.isoformat(timespec="seconds"),
                        expires_at=_stamp(reply["expires_in"]) if reply.get("expires_in") else data.get("expires_at", ""))
            _save(data)
    return data["access_token"]


# --- envio ----------------------------------------------------------------------------

def text_for(caption, players):
    """O texto do post: a legenda sem a linha das hashtags, com o @ dos jogadores (até 500)."""
    lines = [line for line in (caption or "").split("\n") if line.strip() and not line.lstrip().startswith("#")]
    text = social.with_players("\n".join(lines), players, "threads")
    return text if len(text) <= TEXT_MAX else text[:TEXT_MAX - 1].rstrip() + "…"


def _set(app, highlight_id, **values):
    with app.app_context():
        db = get_db()
        cols = ", ".join("threads_%s = ?" % key for key in values)
        db.execute("UPDATE broadcast_highlights SET %s WHERE id = ?" % cols, (*values.values(), highlight_id))
        db.commit()


def send_highlight(app, highlight_id, video_url):
    """Publica o vídeo da linha highlight_id no Threads (thread). video_url: o link público."""
    try:
        with app.app_context():
            db = get_db()
            row = db.execute("SELECT * FROM broadcast_highlights WHERE id = ?", (highlight_id,)).fetchone()
            if row is None or not row["stored_name"]:
                return
            token = access_token()
            db.commit()
            user = account().get("user_id")
            if not user:
                raise ThreadsError("falta o perfil do Threads: conecte de novo")
            players = social.match_players(db, row["live_match_id"])
            container = _call("POST", "%s/%s/threads" % (GRAPH, user), {
                "media_type": "VIDEO", "video_url": video_url, "text": text_for(row["tiktok_caption"], players),
                "topic_tag": TOPIC, "access_token": token}).get("id")
        if not container:
            raise ThreadsError("o Threads não devolveu o contêiner do vídeo")
        _set(app, highlight_id, media_id=str(container))
        for _ in range(STATUS_TRIES):
            state = _call("GET", "%s/%s" % (GRAPH, container), {"fields": "status,error_message", "access_token": token})
            code = state.get("status")
            if code in ("FINISHED", "PUBLISHED"):
                break
            if code in ("ERROR", "EXPIRED"):
                raise ThreadsError("o Threads recusou o vídeo: %s" % (state.get("error_message") or code))
            time.sleep(STATUS_WAIT)
        else:
            raise ThreadsError("o Threads não terminou de processar o vídeo em %d min" % (STATUS_TRIES * STATUS_WAIT // 60))
        media = _call("POST", "%s/%s/threads_publish" % (GRAPH, user), {"creation_id": container, "access_token": token}).get("id")
        if not media:
            raise ThreadsError("o Threads não publicou o vídeo")
        try:
            link = _call("GET", "%s/%s" % (GRAPH, media), {"fields": "permalink", "access_token": token}).get("permalink") or ""
        except ThreadsError:
            link = ""  # publicado mesmo assim; só sem o link no card
        _set(app, highlight_id, status="sent", error="", media_id=str(media), url=link, at=now())
    except (ThreadsError, OSError, ValueError) as error:
        _set(app, highlight_id, status="failed", error=str(error)[:500], at=now())


def start_send(db, highlight_id):
    """Marca a linha como "enviando" e começa a publicação numa thread (dentro de uma requisição)."""
    from .instagram import public_url
    row = db.execute("SELECT * FROM broadcast_highlights WHERE id = ?", (highlight_id,)).fetchone()
    if not row["public_token"]:
        db.execute("UPDATE broadcast_highlights SET public_token = ? WHERE id = ?", (secrets.token_urlsafe(24), highlight_id))
        row = db.execute("SELECT * FROM broadcast_highlights WHERE id = ?", (highlight_id,)).fetchone()
    db.execute("UPDATE broadcast_highlights SET threads_status = 'sending', threads_error = '', threads_at = ? "
               "WHERE id = ?", (now(), highlight_id))
    db.commit()
    app = current_app._get_current_object()
    threading.Thread(target=send_highlight, args=(app, highlight_id, public_url(row)), daemon=True).start()


def status_view(row):
    """O Threads no card."""
    status = row["threads_status"] or ""
    if status == "sending" and row["threads_at"] and datetime.fromisoformat(row["threads_at"]) < datetime.now(timezone.utc) - STALE:
        status = "failed"
    label = {"sending": "enviando", "sent": "enviado", "failed": "falhou"}.get(status, "")
    return {"name": "Threads", "status": status, "label": label,
            "error": row["threads_error"] if status == "failed" else "",
            "can_send": status in ("", "failed") and configured() and connected(),
            "send_url": url_for("threads.send_now", live_id=row["live_match_id"]),
            "url": row["threads_url"] if status == "sent" else ""}


# --- conectar o perfil ----------------------------------------------------------------

def _redirect_uri():
    from .accounts import external_url
    return external_url("threads.callback")


@bp.post("/admin/transmissoes/threads/conectar")
@login_required
def connect():
    validate_csrf()
    if not configured():
        flash("Falta o app do Threads no servidor (ARENA17_THREADS_APP_ID e ARENA17_THREADS_APP_SECRET).", "error")
        return redirect(url_for("broadcaster.admin_page"))
    state = secrets.token_urlsafe(24)
    session["threads_state"] = state
    return redirect(AUTHORIZE_URL + "?" + urllib.parse.urlencode({
        "client_id": current_app.config["THREADS_APP_ID"], "redirect_uri": _redirect_uri(), "scope": SCOPES,
        "response_type": "code", "state": state}))


@bp.get("/admin/transmissoes/threads/retorno")
@login_required
def callback():
    expected = session.pop("threads_state", None)
    if not expected or request.args.get("state") != expected:
        flash("A conexão com o Threads não veio desta página (state diferente). Tente de novo.", "error")
        return redirect(url_for("broadcaster.admin_page"))
    code = (request.args.get("code") or "").removesuffix("#_")
    if request.args.get("error") or not code:
        flash("O Threads não autorizou: %s" % (request.args.get("error_description") or request.args.get("error") or "sem código"), "error")
        return redirect(url_for("broadcaster.admin_page"))
    try:
        short = _call("POST", HOST + "/oauth/access_token", {
            "client_id": current_app.config["THREADS_APP_ID"], "client_secret": current_app.config["THREADS_APP_SECRET"],
            "grant_type": "authorization_code", "redirect_uri": _redirect_uri(), "code": code})
        if not short.get("access_token"):
            raise ThreadsError("o Threads não devolveu o token")
        long = _call("GET", HOST + "/access_token", {
            "grant_type": "th_exchange_token", "client_secret": current_app.config["THREADS_APP_SECRET"],
            "access_token": short["access_token"]})
        if not long.get("access_token"):
            raise ThreadsError("o Threads não devolveu o token longo")
        user = str(short.get("user_id") or "")
        profile = _call("GET", "%s/%s" % (GRAPH, user or "me"),
                        {"fields": "id,username", "access_token": long["access_token"]})
        old = account()
        _save({"access_token": long["access_token"], "expires_at": _stamp(long["expires_in"]) if long.get("expires_in") else "",
               "refreshed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "user_id": str(profile.get("id") or user), "username": profile.get("username") or "",
               "auto": old.get("auto", True)})
        get_db().commit()
        flash("Threads conectado%s." % (": @" + profile["username"] if profile.get("username") else ""), "success")
    except ThreadsError as error:
        flash("Não consegui conectar o Threads: %s" % error, "error")
    return redirect(url_for("broadcaster.admin_page"))


@bp.post("/admin/transmissoes/threads")
@login_required
def settings_form():
    validate_csrf()
    data = account()
    if request.form.get("acao") == "desconectar":
        _save({"auto": data.get("auto", True)})
        flash("Threads desconectado.", "success")
    else:
        data["auto"] = request.form.get("auto") == "1"
        _save(data)
        flash("Ajustes do Threads salvos.", "success")
    get_db().commit()
    return redirect(url_for("broadcaster.admin_page"))


@bp.post("/ao-vivo/<int:live_id>/threads")
@login_required
def send_now(live_id):
    """Administrador, no card: publica (de novo) os melhores momentos no Threads."""
    from .live import _redirect_back
    validate_csrf()
    db = get_db()
    row = db.execute("SELECT * FROM broadcast_highlights WHERE live_match_id = ? AND stored_name != '' AND expires_at > ?",
                     (live_id, now())).fetchone()
    if row is None:
        flash("Esta partida não tem melhores momentos para enviar.", "error")
    elif not (configured() and connected()):
        flash("Conecte o Threads em Administração > Transmissões.", "error")
    elif status_view(row)["status"] in ("sending", "sent"):
        flash("Os melhores momentos já foram (ou estão sendo) publicados no Threads.", "error")
    else:
        start_send(db, row["id"])
        flash("Publicando os melhores momentos no Threads: leva alguns minutos.", "success")
    return _redirect_back()
