"""Cadastro de jogadores e "Meus Memory Cards".

A conta é requisito para o Memory Card online. O cadastro só vale depois de
confirmado pelo link enviado por e-mail - é por esse e-mail que o jogador
recupera o nome de usuário e redefine a senha. O nome de usuário (= nick do
Kaillera) não pode ser alterado depois.
"""
import io
import sqlite3
import time
import zipfile
from functools import wraps

from flask import (Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template, request, send_file,
                   session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from .accounts import (email_error, external_url, find_token, issue_token, normalize_email, password_error,
                       purge_stale_unverified, recently_sent, revoke_api_tokens, username_error, USERNAME_ALLOWED,
                       USERNAME_RE, already_registered, connected_pcs, pc_popup_due, PC_SITE_WINDOW)
from . import images
from .db import get_db, now
from .mailer import MailError, send_mail
from .memcards import (add_version, card_error, card_path, championship_isos, get_or_create_game,
                       get_or_create_memcard, normalize_content_id, srm_basename)
from .security import login_redirect, safe_next, validate_csrf

bp = Blueprint("players", __name__, url_prefix="/conta")

# Vai junto do .srm no zip do "Baixar" (CRLF para o Bloco de Notas).
CARD_ZIP_README = (
    "Basta extrair esse arquivo na pasta do emulador RetroArch-1.16.0.FFW.TIERES.0.x "
    "e substituir os arquivos, se necessário.\r\n"
)


def player_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "player_id" not in session:
            return login_redirect()
        return view(*args, **kwargs)
    return wrapped


def current_player():
    if "player_id" not in session:
        return None
    return get_db().execute("SELECT * FROM players WHERE id = ?", (session["player_id"],)).fetchone()


def _send_verification(db, player):
    token = issue_token(db, player["id"], "verify")
    db.commit()
    link = external_url("players.confirm", token=token)
    send_mail(player["email"], "Confirme seu cadastro - WE Camp", (
        f"Olá, {player['username']}!\n\n"
        "Para ativar sua conta e usar o Memory Card online, confirme seu cadastro "
        f"abrindo o link abaixo (válido por 48 horas):\n\n{link}\n\n"
        f"Seu usuário (o mesmo nick do Kaillera): {player['username']}\n\n"
        "Se você não fez este cadastro, ignore esta mensagem.\n"
    ))


def _send_reset(db, player):
    token = issue_token(db, player["id"], "reset")
    db.commit()
    link = external_url("players.reset", token=token)
    send_mail(player["email"], "Recuperar acesso - WE Camp", (
        f"Olá!\n\nSeu usuário é: {player['username']}\n\n"
        "Para criar uma nova senha, abra o link abaixo (válido por 1 hora):\n\n"
        f"{link}\n\n"
        "Se você não pediu isso, ignore esta mensagem - sua senha continua a mesma.\n"
    ))


@bp.get("/cadastro/verificar")
def register_check():
    """Conferência do cadastro ao sair do campo Usuário ou E-mail
    (players/register.html): formato e se já existe conta com ele."""
    field = request.args.get("campo")
    value = (request.args.get("valor") or "").strip()
    if field == "usuario":
        error = username_error(value)
        if not error and already_registered(get_db(), "username", value):
            error = "Este usuário já está cadastrado. Se a conta é sua, entre ou use \"Esqueci minha senha\"."
    elif field == "email":
        value = normalize_email(value)
        error = email_error(value)
        if not error and already_registered(get_db(), "email", value):
            error = "Este e-mail já está cadastrado. Use \"Esqueci minha senha\" para recuperar o acesso."
    else:
        abort(404)
    return jsonify({"ok": not error, "message": error or ""})


@bp.route("/cadastro", methods=("GET", "POST"))
def register():
    form = {"username": "", "email": ""}
    if request.method == "POST":
        validate_csrf()
        username = request.form.get("username", "").strip()
        email = normalize_email(request.form.get("email"))  # sempre em minúsculas
        password = request.form.get("password", "")
        form = {"username": username, "email": email}
        error = (username_error(username) or email_error(email)
                 or password_error(password, request.form.get("password_confirm", "")))
        if not error and request.form.get("accept") != "on":
            error = "Confirme que o usuário é o seu nick do Kaillera e que ele não poderá ser alterado."
        if not error:
            db = get_db()
            purge_stale_unverified(db, username, email)
            try:
                db.execute(
                    "INSERT INTO players (username, email, password_hash, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (username, email, generate_password_hash(password), now(), now()),
                )
            except sqlite3.IntegrityError:
                db.rollback()
                taken = db.execute("SELECT 1 FROM players WHERE username = ? COLLATE NOCASE", (username,)).fetchone()
                error = ("Este usuário já está cadastrado." if taken
                         else "Este e-mail já está cadastrado. Use \"Esqueci minha senha\" para recuperar o acesso.")
            else:
                player = db.execute("SELECT * FROM players WHERE username = ? COLLATE NOCASE", (username,)).fetchone()
                try:
                    _send_verification(db, player)
                except MailError:
                    flash("Cadastro criado, mas não foi possível enviar o e-mail agora. "
                          "Use \"Reenviar confirmação\" em alguns minutos.", "error")
                    return redirect(url_for("players.resend"))
                return render_template("players/message.html", title="Confirme seu e-mail", message=(
                    f"Enviamos um link de confirmação para {email}. Abra-o em até 48 horas para "
                    "ativar sua conta. Verifique também a caixa de spam."))
        flash(error, "error")
    return render_template("players/register.html", form=form, username_pattern=USERNAME_RE.pattern,
                           username_allowed=USERNAME_ALLOWED)


@bp.get("/confirmar/<token>")
def confirm(token):
    db = get_db()
    row = find_token(db, token, "verify")
    if not row:
        return render_template("players/message.html", title="Link inválido", message=(
            "Este link de confirmação é inválido ou expirou. Peça um novo em \"Reenviar confirmação\"."),
            resend=True), 400
    db.execute("UPDATE player_tokens SET used_at = ? WHERE id = ?", (now(), row["token_id"]))
    if not row["email_verified_at"]:
        db.execute("UPDATE players SET email_verified_at = ?, updated_at = ? WHERE id = ?", (now(), now(), row["id"]))
    db.commit()
    flash("Cadastro confirmado! Agora é só entrar.", "success")
    return redirect(url_for("players.login"))


@bp.route("/reenviar-confirmacao", methods=("GET", "POST"))
def resend():
    if request.method == "POST":
        validate_csrf()
        email = normalize_email(request.form.get("email"))
        db = get_db()
        player = db.execute(
            "SELECT * FROM players WHERE email = ? COLLATE NOCASE AND email_verified_at IS NULL", (email,)
        ).fetchone()
        if player and not recently_sent(db, player["id"], "verify"):
            try:
                _send_verification(db, player)
            except MailError:
                flash("Não foi possível enviar o e-mail agora. Tente novamente em alguns minutos.", "error")
                return render_template("players/resend.html")
        return render_template("players/message.html", title="Verifique seu e-mail", message=(
            "Se existir um cadastro ainda não confirmado com esse e-mail, enviamos um novo link de confirmação."))
    return render_template("players/resend.html")


@bp.before_app_request
def login_expiry():
    """"Permanecer logado": passado o prazo contado da entrada (login_until),
    o jogador sai - o cookie é renovado a cada visita, o prazo não."""
    until = session.get("login_until")
    if until and time.time() >= until:
        session.pop("player_id", None)
        session.pop("login_until", None)
        session.permanent = False


@bp.route("/entrar", methods=("GET", "POST"))
def login():
    if request.method == "POST":
        validate_csrf()
        login_value = request.form.get("username", "").strip()
        db = get_db()
        player = db.execute(
            "SELECT * FROM players WHERE username = ? COLLATE NOCASE OR email = ? COLLATE NOCASE",
            (login_value, login_value),
        ).fetchone()
        if not player or not check_password_hash(player["password_hash"], request.form.get("password", "")):
            flash("Usuário ou senha inválidos.", "error")
        elif not player["email_verified_at"]:
            flash("Confirme seu cadastro pelo link enviado ao seu e-mail antes de entrar.", "error")
            return redirect(url_for("players.resend"))
        else:
            admin_id = session.get("user_id")
            session.clear()
            if admin_id:
                session["user_id"] = admin_id
            session["player_id"] = player["id"]
            session["csrf_token"] = __import__("secrets").token_urlsafe(32)
            # "Permanecer logado": o cookie fica no navegador (sem ele, some ao
            # fechar) e o login vale até "Sair" ou até 30 dias depois de entrar.
            if request.form.get("lembrar"):
                session.permanent = True
                session["login_until"] = int(time.time() + current_app.permanent_session_lifetime.total_seconds())
            if not player["last_login_at"]:
                # Primeira entrada depois de confirmar o cadastro: a janela da Conta WE Camp
                # abre com o aviso de conta aprovada (wecamp_pc_popup).
                session["first_login"] = True
            db.execute("UPDATE players SET last_login_at = ? WHERE id = ?", (now(), player["id"]))
            db.commit()
            # Volta para a página que pediu o login (security.login_redirect).
            return redirect(safe_next(request.args.get("next")) or url_for("tournaments.my_tournaments"))
    return render_template("players/login.html")


@bp.post("/sair")
def logout():
    validate_csrf()
    session.pop("player_id", None)
    return redirect(url_for("public.index"))


@bp.route("/recuperar", methods=("GET", "POST"))
def forgot():
    if request.method == "POST":
        validate_csrf()
        email = normalize_email(request.form.get("email"))
        db = get_db()
        player = db.execute(
            "SELECT * FROM players WHERE email = ? COLLATE NOCASE AND email_verified_at IS NOT NULL", (email,)
        ).fetchone()
        if player and not recently_sent(db, player["id"], "reset"):
            try:
                _send_reset(db, player)
            except MailError:
                flash("Não foi possível enviar o e-mail agora. Tente novamente em alguns minutos.", "error")
                return render_template("players/forgot.html")
        return render_template("players/message.html", title="Verifique seu e-mail", message=(
            "Se existir uma conta confirmada com esse e-mail, enviamos uma mensagem com o seu usuário "
            "e um link para criar uma nova senha (válido por 1 hora)."))
    return render_template("players/forgot.html")


@bp.route("/redefinir/<token>", methods=("GET", "POST"))
def reset(token):
    db = get_db()
    row = find_token(db, token, "reset")
    if not row:
        return render_template("players/message.html", title="Link inválido", message=(
            "Este link é inválido ou expirou. Peça um novo em \"Esqueci minha senha\"."), forgot=True), 400
    if request.method == "POST":
        validate_csrf()
        password = request.form.get("password", "")
        error = password_error(password, request.form.get("password_confirm", ""))
        if error:
            flash(error, "error")
        else:
            db.execute("UPDATE players SET password_hash = ?, updated_at = ? WHERE id = ?",
                       (generate_password_hash(password), now(), row["id"]))
            db.execute("UPDATE player_tokens SET used_at = ? WHERE id = ?", (now(), row["token_id"]))
            revoke_api_tokens(db, row["id"])
            db.commit()
            flash("Senha alterada. Entre com a nova senha (no Kaillera também).", "success")
            return redirect(url_for("players.login"))
    return render_template("players/reset.html", username=row["username"])


def _card_view(db, card):
    """Um Memory Card para o card de "Meus Memory Cards": a ISO pelo conteúdo
    (CRC32:TAMANHO) num campeonato ou no cadastro de amistosos - o nome dela, a
    imagem e a capa do jogo -, senão pelo nome do arquivo; sem nada, só o nome
    do arquivo e a capa padrão."""
    from .tournament.games import cover_url
    iso = None
    for where, value in (("content_id = ? COLLATE NOCASE", card["content_id"]),
                         ("original_filename = ? COLLATE NOCASE", card["game_name"])):
        iso = db.execute(
            "SELECT c.name, c.image, g.name AS game, g.code FROM catalog_isos c "
            "LEFT JOIN game_titles g ON g.id = c.game_title_id "
            f"WHERE c.{where} AND c.is_active = 1 ORDER BY c.id DESC LIMIT 1", (value,)).fetchone()
        if iso is None:
            iso = db.execute(
                "SELECT t.name, t.image, g.name AS game, g.code FROM tournament_isos i "
                "JOIN tournaments t ON t.id = i.tournament_id LEFT JOIN game_titles g ON g.id = t.game_title_id "
                f"WHERE i.{where} AND t.status != 'cancelled' ORDER BY t.updated_at DESC LIMIT 1",
                (value,)).fetchone()
        if iso is not None:
            break
    view = dict(card)
    view["title"] = iso["name"] if iso else card["game_name"]
    view["image"] = images.url("torneio", iso["image"]) if iso and iso["image"] else None
    view["game_title"] = iso["game"] if iso and iso["game"] else None
    view["cover"] = cover_url(iso["code"] if iso else None, mini=True)
    return view


@bp.get("/")
@player_required
def account():
    db = get_db()
    player = current_player()
    if not player:
        session.pop("player_id", None)
        return redirect(url_for("players.login"))
    cards = db.execute(
        "SELECT m.id, m.current_version, m.updated_at, g.name AS game_name, g.content_id, v.source, v.note "
        "FROM memcards m JOIN games g ON g.id = m.game_id "
        "JOIN memcard_versions v ON v.memcard_id = m.id AND v.version = m.current_version "
        "WHERE m.player_id = ? ORDER BY g.name COLLATE NOCASE",
        (player["id"],),
    ).fetchall()
    cards = [_card_view(db, card) for card in cards]
    # "Enviar um Memory Card": the championships' ISOs first, then any other
    # game already registered (e.g. created by a match).
    isos = championship_isos(db)
    iso_ids = {iso["content_id"] for iso in isos}
    games = [game for game in db.execute("SELECT id, name, content_id FROM games ORDER BY name COLLATE NOCASE")
             if game["content_id"].upper() not in iso_ids]
    # Só os PCs em que o Kaillera foi aberto (ou que entraram) nas últimas 48 h.
    tokens = connected_pcs(db, player["id"])
    from .tiktok import account_view as tiktok_view  # Vincular TikTok (os melhores momentos como rascunho)
    return render_template("players/account.html", player=player, cards=cards, isos=isos, games=games, tokens=tokens,
                           pc_window_hours=int(PC_SITE_WINDOW.total_seconds() // 3600),
                           tiktok=tiktok_view(db, player["id"]))


@bp.post("/foto")
@player_required
def avatar():
    """Envia, troca ou remove a foto do perfil (o navegador já recorta e reduz)."""
    validate_csrf()
    db = get_db()
    old = db.execute("SELECT avatar FROM players WHERE id = ?", (session["player_id"],)).fetchone()
    if old is None:
        session.pop("player_id", None)
        return redirect(url_for("players.login"))
    if request.form.get("acao") == "remover":
        new_name, message = None, "Foto removida."
    else:
        upload = request.files.get("avatar")
        if not upload or not upload.filename:
            flash("Escolha uma foto.", "error")
            return redirect(url_for("players.account", _anchor="foto"))
        try:
            new_name = images.save("avatar", upload)
        except images.ImageError as error:
            flash(str(error), "error")
            return redirect(url_for("players.account", _anchor="foto"))
        message = "Foto salva."
    db.execute("UPDATE players SET avatar = ?, updated_at = ? WHERE id = ?", (new_name, now(), session["player_id"]))
    db.commit()
    images.delete("avatar", old["avatar"])
    flash(message, "success")
    return redirect(url_for("players.account", _anchor="foto"))


@bp.post("/senha")
@player_required
def change_password():
    validate_csrf()
    db = get_db()
    player = current_player()
    if not check_password_hash(player["password_hash"], request.form.get("current_password", "")):
        flash("Senha atual incorreta.", "error")
        return redirect(url_for("players.account"))
    password = request.form.get("password", "")
    error = password_error(password, request.form.get("password_confirm", ""))
    if error:
        flash(error, "error")
        return redirect(url_for("players.account"))
    db.execute("UPDATE players SET password_hash = ?, updated_at = ? WHERE id = ?",
               (generate_password_hash(password), now(), player["id"]))
    revoke_api_tokens(db, player["id"])
    db.commit()
    flash("Senha alterada. Os PCs conectados precisam entrar de novo no Kaillera.", "success")
    return redirect(url_for("players.account"))


@bp.post("/conexoes/<int:token_id>/revogar")
@player_required
def revoke_token(token_id):
    validate_csrf()
    db = get_db()
    db.execute(
        "UPDATE player_tokens SET used_at = ? WHERE id = ? AND player_id = ? AND kind = 'api'",
        (now(), token_id, session["player_id"]),
    )
    db.commit()
    flash("Conexão removida.", "success")
    return redirect(url_for("players.account"))


def _own_card(memcard_id):
    card = get_db().execute(
        "SELECT m.*, g.name AS game_name, g.content_id FROM memcards m JOIN games g ON g.id = m.game_id "
        "WHERE m.id = ? AND m.player_id = ?",
        (memcard_id, session["player_id"]),
    ).fetchone()
    if not card:
        abort(404)
    return card


def _upload_game(db):
    """The game picked in "Enviar um Memory Card": (game, None); or (None,
    (content_id, name)) for a championship ISO no match registered yet - the
    game is created when the card is saved; or (None, None)."""
    content_id = normalize_content_id(request.form.get("content_id"))
    if not content_id:
        # A page opened before the championships' ISOs were listed.
        return db.execute("SELECT * FROM games WHERE id = ?", (request.form.get("game_id", type=int),)).fetchone(), None
    game = db.execute("SELECT * FROM games WHERE content_id = ?", (content_id,)).fetchone()
    if game:
        return game, None
    iso = next((iso for iso in championship_isos(db) if iso["content_id"] == content_id), None)
    return None, ((content_id, iso["name"]) if iso else None)


@bp.post("/memory-cards/enviar")
@player_required
def upload_card():
    validate_csrf()
    db = get_db()
    game, new_game = _upload_game(db)
    upload = request.files.get("file")
    if not game and not new_game:
        flash("Escolha o jogo (ISO) deste Memory Card.", "error")
        return redirect(url_for("players.account"))
    if not upload or not upload.filename:
        flash("Escolha o arquivo do Memory Card.", "error")
        return redirect(url_for("players.account"))
    data = upload.read(256 * 1024 + 1)
    error = card_error(data)
    if error:
        flash(error, "error")
        return redirect(url_for("players.account"))
    if not game:
        game = get_or_create_game(db, *new_game)
    card = get_or_create_memcard(db, session["player_id"], game["id"])
    version = add_version(db, card["id"], data, "upload", f"Enviado pelo site: {upload.filename[:100]}")
    db.commit()
    flash(f"Memory Card de {game['name']} atualizado (versão {version}).", "success")
    return redirect(url_for("players.card_history", memcard_id=card["id"]))


@bp.get("/memory-cards/<int:memcard_id>")
@player_required
def card_history(memcard_id):
    from .listing import cap, like, local_day
    card = _own_card(memcard_id)
    filters = {"note": request.args.get("origem", "").strip(), "date_from": request.args.get("de", ""),
               "date_to": request.args.get("ate", "")}
    sql, params = "SELECT * FROM memcard_versions WHERE memcard_id = ?", [memcard_id]
    if filters["note"]:
        sql += " AND note LIKE ? ESCAPE '\\'"
        params.append(like(filters["note"]))
    start, end = local_day(filters["date_from"]), local_day(filters["date_to"], end=True)
    if start:
        sql += " AND created_at >= ?"
        params.append(start)
    if end:
        sql += " AND created_at < ?"
        params.append(end)
    versions, total = cap(get_db().execute(sql + " ORDER BY version DESC", params).fetchall())
    return render_template("players/memcard.html", card=card, versions=versions, total=total, filters=filters,
                           filtered=any(filters.values()))


@bp.get("/memory-cards/<int:memcard_id>/baixar")
@player_required
def download_card(memcard_id):
    card = _own_card(memcard_id)
    db = get_db()
    version_number = request.args.get("versao", type=int) or card["current_version"]
    version = db.execute(
        "SELECT * FROM memcard_versions WHERE memcard_id = ? AND version = ?", (memcard_id, version_number)
    ).fetchone()
    if not version or not card_path(version["sha256"]).exists():
        abort(404)
    player = current_player()
    return card_zip_response(db, card, version, player["username"])


def card_zip_response(db, card, version, prefix, entry=None):
    """O "Baixar" de um cartão (o do jogador, ou o da ISO no admin): um zip
    com o .srm onde o RetroArch o procura e o LEIA-ME. `entry`: outro
    caminho dentro do zip (o slot 2 do M. Card da ISO)."""
    if not entry:
        entry = f"saves/PCSX-ReARMed/{srm_basename(db, card['content_id'], card['game_name'])}.srm"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(entry, card_path(version["sha256"]).read_bytes())
        archive.writestr("LEIA-ME.txt", CARD_ZIP_README.encode("utf-8-sig"))
    buffer.seek(0)
    safe_game = "".join(ch if ch.isalnum() else "_" for ch in card["game_name"])[:60]
    return send_file(buffer, mimetype="application/zip", as_attachment=True,
                     download_name=f"{prefix}_{safe_game}_v{version['version']}.zip")


@bp.post("/memory-cards/<int:memcard_id>/restaurar")
@player_required
def restore_card(memcard_id):
    validate_csrf()
    card = _own_card(memcard_id)
    db = get_db()
    version = db.execute(
        "SELECT * FROM memcard_versions WHERE memcard_id = ? AND version = ?",
        (memcard_id, request.form.get("version", type=int)),
    ).fetchone()
    if not version or not card_path(version["sha256"]).exists():
        abort(404)
    if version["version"] == card["current_version"]:
        flash("Esta já é a versão atual.", "error")
    else:
        data = card_path(version["sha256"]).read_bytes()
        new_version = add_version(db, memcard_id, data, "restore", f"Restaurada a versão {version['version']}")
        db.commit()
        flash(f"Versão {version['version']} restaurada como versão {new_version}.", "success")
    return redirect(url_for("players.card_history", memcard_id=memcard_id))


@bp.app_context_processor
def inject_player():
    """Também o nome de quem está logado, para o menu do usuário no cabeçalho."""
    name = None
    if "player_id" in session:
        row = get_db().execute("SELECT username FROM players WHERE id = ?", (session["player_id"],)).fetchone()
        name = row["username"] if row else None
    return {"player_logged_in": "player_id" in session, "player_name": name, "wecamp_pc_popup": wecamp_pc_popup,
            "pc_window_hours": int(PC_SITE_WINDOW.total_seconds() // 3600)}


def wecamp_pc_popup():
    """Abrir agora a janela "Conecte sua Conta WE Camp no Kaillera"
    (templates/_wecamp_login.html, chamada pelo base.html)? Para o jogador
    logado no site sem nenhum PC conectado (accounts.pc_popup_due): depois de
    entrar no site e, logado, uma vez - até um PC conectar e sair do site de
    novo. Fica anotado na sessão quando ela aparece. Na primeira entrada no site
    (login: session["first_login"]) ela abre com o aviso de conta aprovada
    (g.pc_popup_first_login - o texto inicial do _wecamp_login.html)."""
    if "player_id" not in session or session.get("user_id"):
        return False  # visitante, ou administrador (o cabeçalho também é só o dele)
    first_login = session.pop("first_login", False)
    if not pc_popup_due(get_db(), session["player_id"], session.get("pc_popup_at")):
        return False
    session["pc_popup_at"] = int(time.time())
    g.pc_popup_first_login = first_login
    return True

