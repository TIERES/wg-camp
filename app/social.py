"""Os perfis dos jogadores nas redes (Minha conta > Redes sociais) e a marcação deles nos
melhores momentos (app/instagram.py, app/threads.py, app/facebook.py).

Cada jogador informa o @ do Instagram, do TikTok, do Threads e do Facebook e marca "Quero ser
marcado nos melhores momentos" (players.social_tag): só então o @ dele vai nos posts das partidas
dele. Não é um vínculo (OAuth): para marcar alguém num post do WE Camp basta o @. No Facebook a
API não marca pessoas num post de Página: vai o link do perfil (facebook.com/<usuário>). Os
jogadores da partida são os nicks do card (live_matches.players_json), os usuários do WE Camp.
"""
import json
import re
from datetime import datetime, timezone

from flask import Blueprint, flash, redirect, request, url_for

from .db import get_db, now
from .players import current_player, player_required
from .security import validate_csrf

bp = Blueprint("social", __name__)

NETWORKS = ("instagram", "tiktok", "threads", "facebook")
LABELS = {"instagram": "Instagram", "tiktok": "TikTok", "threads": "Threads", "facebook": "Facebook"}
# O @ como as redes aceitam: letras, números, "." e "_" (Instagram e Threads: até 30; TikTok: até 24;
# Facebook: até 50, ou o número do perfil sem nome de usuário).
HANDLE_RE = re.compile(r"^[a-z0-9._]{1,50}$")
MAX_LEN = {"instagram": 30, "threads": 30, "tiktok": 24, "facebook": 50}
# Um link do perfil colado no lugar do @: fica só o @ (no Facebook, profile.php?id=N: o número).
LINK_RE = re.compile(r"(?:instagram\.com|threads\.(?:net|com)|tiktok\.com|(?:facebook|fb)\.com)/"
                     r"(?:profile\.php\?(?:[^#]*&)?id=)?@?([A-Za-z0-9._]+)", re.I)


def clean_handle(raw, network):
    """(o @ sem o "@", em minúsculas - "" = vazio, ou None quando não serve)."""
    text = (raw or "").strip()
    found = LINK_RE.search(text)
    if found:
        text = found.group(1)
    text = text.strip().lstrip("@").strip().strip("/").lower()
    if not text:
        return ""
    if len(text) > MAX_LEN[network] or not HANDLE_RE.match(text) or text.startswith(".") or text.endswith(".") \
            or ".." in text:
        return None
    return text


def ensure_columns(database):
    """As colunas das redes em players (migração)."""
    columns = {column["name"] for column in database.execute("PRAGMA table_info(players)")}
    for network in NETWORKS:
        if network + "_user" not in columns:
            database.execute(f"ALTER TABLE players ADD COLUMN {network}_user TEXT NOT NULL DEFAULT ''")
    if "social_tag" not in columns:
        database.execute("ALTER TABLE players ADD COLUMN social_tag INTEGER NOT NULL DEFAULT 0")


def match_players(db, live_id):
    """Os jogadores da partida, na ordem do card: [{nick, instagram, tiktok, threads}] - os @ só
    de quem quer ser marcado (vazio para os outros e para quem não tem conta no WE Camp)."""
    match = db.execute("SELECT players_json FROM live_matches WHERE id = ?", (live_id,)).fetchone()
    try:
        nicks = json.loads(match["players_json"] or "[]") if match else []
    except ValueError:
        nicks = []
    players = []
    for nick in nicks:
        nick = str(nick or "").strip()
        if not nick:
            continue
        row = db.execute("SELECT * FROM players WHERE username = ? COLLATE NOCASE", (nick,)).fetchone()
        tagged = row is not None and row["social_tag"]
        players.append({"nick": nick, **{network: (row[network + "_user"] or "") if tagged else ""
                                         for network in NETWORKS}})
    return players


def handles(players, network):
    return [player[network] for player in players if player[network]]


def players_line(players, network):
    """'Jogadores: Uyio (@uyio) x Michell' - os @ de uma rede; "" sem nenhum @. No Facebook, o
    link do perfil: 'Uyio (facebook.com/uyio)'."""
    if not handles(players, network):
        return ""
    shown = "facebook.com/%s" if network == "facebook" else "@%s"
    names = ["%s (%s)" % (p["nick"], shown % p[network]) if p[network] else p["nick"] for p in players]
    return "Jogadores: " + (" x ".join(names) if len(names) == 2 else ", ".join(names))


def with_players(caption, players, network):
    """A legenda com a linha dos jogadores (os @) logo depois do título."""
    line = players_line(players, network)
    if not line:
        return caption
    lines = (caption or "").split("\n")
    return "\n".join(lines[:1] + [line] + lines[1:])


def unsent_where():
    """(SQL, parâmetros) sobre live_matches m: as partidas com os melhores momentos ainda no site
    (dá para enviar de novo) e o envio a alguma rede com erro - ou parado em "enviando" há mais que
    o STALE da rede, que o card também mostra como falha (status_view)."""
    from . import facebook, instagram, threads, tiktok
    modules = {"tiktok": tiktok, "instagram": instagram, "threads": threads, "facebook": facebook}
    failed, params = [], [now()]
    for network in NETWORKS:
        failed.append(f"h.{network}_status = 'failed' OR (h.{network}_status = 'sending' AND h.{network}_at != '' "
                      f"AND h.{network}_at < ?)")
        params.append((datetime.now(timezone.utc) - modules[network].STALE).replace(microsecond=0).isoformat())
    return ("EXISTS (SELECT 1 FROM broadcast_highlights h WHERE h.live_match_id = m.id AND h.stored_name != '' "
            "AND h.expires_at > ? AND (" + " OR ".join(failed) + "))", params)


@bp.post("/conta/redes")
@player_required
def save():
    validate_csrf()
    player = current_player()
    if player is None:
        return redirect(url_for("players.login"))
    values, wrong = {}, []
    for network in NETWORKS:
        if network not in request.form:
            values[network] = player[network + "_user"] or ""  # o TikTok saiu do formulário (Vincular TikTok)
            continue
        handle = clean_handle(request.form.get(network), network)
        if handle is None:
            wrong.append(LABELS[network])
        else:
            values[network] = handle
    if wrong:
        flash("Confira o @ do %s: só letras, números, ponto e sublinhado." % " e do ".join(wrong), "error")
        return redirect(url_for("players.account") + "#redes")
    db = get_db()
    db.execute("UPDATE players SET instagram_user = ?, tiktok_user = ?, threads_user = ?, facebook_user = ?, social_tag = ?, "
               "updated_at = ? WHERE id = ?", (values["instagram"], values["tiktok"], values["threads"], values["facebook"],
                                               int(request.form.get("marcar") == "1"), now(), player["id"]))
    db.commit()
    flash("Redes sociais salvas.", "success")
    return redirect(url_for("players.account") + "#redes")
