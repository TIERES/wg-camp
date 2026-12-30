import json
import re
from pathlib import Path

from flask import Blueprint, Response, abort, current_app, redirect, render_template, request, send_from_directory, url_for

from .accounts import absolute_url
from .db import get_db, get_setting
from .storage import attachment_header

bp = Blueprint("public", __name__)

# Prévia padrão dos links do portal (WhatsApp, Telegram, Discord...): toda página
# que não monta a sua (campeonato, ISO) sai com o título da aba, a descrição da
# página (ou a geral) e o cartão da logo do WE Camp (static/images/logo/wecamp-share.jpg,
# 1200 x 630 - as variações menores da logo weCamp.png). O convite vem na frente:
# o WhatsApp corta o fim da descrição quando ela não cabe.
SHARE_IMAGE = "images/logo/wecamp-share.jpg"
SHARE_DESCRIPTION = ("Campeonatos, amistosos, ranking e partidas ao vivo de Winning Eleven online. "
                     "Cadastre-se e entre em campo!")
SHARE_DESCRIPTIONS = {
    "public.index": "Entre em campo! Campeonatos, amistosos, ranking, replays e partidas ao vivo de Winning Eleven "
                    "online, com o RetroArch TIERES.",
    "players.register": "Cadastre-se no WE Camp: dispute campeonatos, registre suas partidas, suba de rank e "
                        "acompanhe as suas estatísticas.",
    "players.login": "Entre na sua conta WE Camp: seus jogos, campeonatos, amistosos e carteira W$.",
    "tournaments.index": "Inscreva-se nos campeonatos de Winning Eleven online: jogue pelo Kaillera e dispute W$, "
                         "troféus e o topo do ranking.",
    "tournaments.ranking": "Ranking dos jogadores do WE Camp: pontos, vitórias, aproveitamento e o rank por XP.",
    "tournaments.player": "Perfil no WE Camp: rank, estatísticas, troféus e os últimos resultados.",
    "tournaments.compare": "Compare jogadores do WE Camp: confronto direto, campanha e troféus.",
    "tournaments.match": "Jogo de campeonato no WE Camp: placar, gols e histórico da partida.",
    "tournaments.friendlies": "Amistosos no WE Camp: desafie os seus amigos, jogue pelo Kaillera e registre o placar.",
    "tournaments.friendly_show": "Amistoso no WE Camp: placar, gols e histórico da partida.",
    "live.index": "Winning Eleven ao vivo: placar, gols, cartões e estatísticas das partidas acontecendo agora "
                  "no WE Camp.",
    "replays.index": "Replays das partidas do WE Camp para assistir no RetroArch TIERES.",
}


@bp.app_template_global()
def site_share(title):
    """As tags og: padrão (templates/_share.html) da página atual - base.html usa
    quando a página não preenche o bloco `share`. `title`: o título da aba."""
    title = " ".join(str(title).split()) or "WE Camp"
    return {
        "url": absolute_url(request.full_path.rstrip("?")),
        "title": title,
        "description": SHARE_DESCRIPTIONS.get(request.endpoint, SHARE_DESCRIPTION),
        "image": absolute_url(url_for("static", filename=SHARE_IMAGE)),
        "image_alt": "Logo do WE Camp - Winning Eleven",
        "card": True,
    }

# Ajuste da administração (painel): mostra os cards de atualização manual
# ("Atualização light" e "kailleraclient.dll"). Ocultos por padrão desde
# 2026-10-15 - dentro do RetroArch TIERES o DLL baixa o pacote sozinho.
SETTING_MANUAL_UPDATE_CARDS = "mostrar_atualizacao_manual"


def manual_update_cards_visible():
    return get_setting(SETTING_MANUAL_UPDATE_CARDS, "0") == "1"


# Cards "Emulador RetroArch FFW TIERES" e "Atualização light": acompanham o pacote
# publicado no atualizador (PACOTE_DIR/x64.txt, app/updates.py): a linha "pacote"
# dá a versão e o nome dos zips (<pacote>.zip e <pacote>.light.zip), a linha
# "versao" o plugin que vai dentro deles. O release (job "release" da Jenkins WE
# Camp) manda os zips para este servidor e confere o link ANTES de trocar o
# manifesto, então o card só muda quando o download novo já existe. Os links
# apontam para cá até o archive.org confirmar os zips (_release_files). Sem manifesto
# (desenvolvimento, testes) ou com ele fora do formato, vale o último release.
PACOTE_PADRAO = ("RetroArch-1.16.0.FFW.TIERES.0.19", "v.TIERES.0.41")
_PACOTE_NOME = re.compile(r"RetroArch-1\.16\.0\.FFW\.TIERES\.(\d+)\.(\d+)")
_PLUGIN_VERSAO = re.compile(r"v\.TIERES\.\d+\.\d+")


ARCHIVE_URL = "https://archive.org/download/one-two-iso/"
GRAPHICS = {"antigo": "RetroArch-TIERES-Graficos-PC-Antigo.zip", "moderno": "RetroArch-TIERES-Graficos-PC-Moderno.zip"}


def _release_files(pacote):
    """Os zips do pacote que ainda estão neste servidor, a caminho do archive.org: o
    wecamp-release-zips (kaillera-client, jenkins/servidor) os tira do release-envio.json
    quando o archive.org confirma."""
    try:
        estado = json.loads((Path(current_app.instance_path) / "release-envio.json").read_text(encoding="utf-8"))
        return {arquivo["nome"] for arquivo in estado[pacote]["arquivos"]}
    except (OSError, ValueError, KeyError, TypeError):
        return set()


def published_package():
    linhas = {}
    try:
        texto = (Path(current_app.config["PACOTE_DIR"]) / "x64.txt").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        texto = ""
    for linha in texto.splitlines():
        campos = linha.split("\t")
        if len(campos) >= 2 and campos[0] in ("pacote", "versao"):
            linhas.setdefault(campos[0], campos[1].strip())
    nome, plugin = linhas.get("pacote", ""), linhas.get("versao", "")
    if not (_PACOTE_NOME.fullmatch(nome) and _PLUGIN_VERSAO.fullmatch(plugin)):
        nome, plugin = PACOTE_PADRAO
    maior, menor = (int(n) for n in _PACOTE_NOME.fullmatch(nome).groups())
    versao = f"{maior}.{menor}"
    daqui = _release_files(nome)

    def link(arquivo):
        return (f"/updates/release/{nome}/" if arquivo in daqui else ARCHIVE_URL) + arquivo

    return {
        "versao": versao,
        "anterior": f"{maior}.{menor - 1}" if menor > 1 else None,
        "plugin": plugin,
        "zip_url": link(f"{nome}.zip"),
        "light_url": link(f"{nome}.light.zip"),
        "graficos_url": {pc: link(arquivo) for pc, arquivo in GRAPHICS.items()},
        "novidades": package_news(),
    }


# Novidades do card "Emulador RetroArch FFW TIERES" (parâmetro NOVIDADES do job "release"
# da Jenkins): o servidor grava {"versao": "0.20", "texto": "..."} em site_settings
# (programa root wecamp-novidades, chamado pelo porteiro wecamp-deploy-gate, só para a
# versão que o atualizador serve). O card mostra "Baixe o RetroArch FFW TIERES <versão
# publicada> completo, novidades: " + o texto no lugar da descrição padrão (pedido do
# Walter, 2026-12-09); uma linha = um parágrafo, texto puro (o Jinja escapa). Um release
# sem NOVIDADES mantém as últimas gravadas; sem nenhuma gravada, vale a descrição padrão.
SETTING_PACKAGE_NEWS = "novidades_pacote"
PACKAGE_NEWS_MAX_LINES = 20


def package_news():
    try:
        dados = json.loads(get_setting(SETTING_PACKAGE_NEWS, "") or "{}")
    except ValueError:
        return []
    if not isinstance(dados, dict) or not isinstance(dados.get("texto"), str):
        return []
    linhas = (" ".join(linha.split()) for linha in dados["texto"].splitlines())
    return [linha for linha in linhas if linha][:PACKAGE_NEWS_MAX_LINES]


@bp.get("/")
def index():
    # Campeonatos: os ativos do portal (/torneios), com os mesmos cards. O antigo
    # cadastro de campeonatos da administração (tabela championships) saiu da página
    # inicial em 2026-12-02; o /download/<id> continua para os links já divulgados.
    from .tournaments import active_tournament_cards
    version_file = Path(current_app.config["UPDATES_DIR"]) / "version.txt"
    kailleraclient_version = version_file.read_text(encoding="utf-8").strip() if version_file.exists() else None
    kailleraclient_available = kailleraclient_version is not None and (Path(current_app.config["UPDATES_DIR"]) / "kailleraclient-x64.dll").exists()
    return render_template(
        "public/index.html",
        kailleraclient_version=kailleraclient_version,
        kailleraclient_available=kailleraclient_available,
        mostrar_atualizacao_manual=manual_update_cards_visible(),
        pacote=published_package(),
        **active_tournament_cards(),
    )


@bp.get("/termos")
def terms():
    """Termos de Uso (também o link pedido pelo app do TikTok - app/tiktok.py)."""
    return render_template("public/terms.html", site=_site())


@bp.get("/privacidade")
def privacy():
    """Política de Privacidade (também o link pedido pelo app do TikTok)."""
    return render_template("public/privacy.html", site=_site())


def _site():
    from urllib.parse import urlparse
    from .accounts import absolute_url
    return urlparse(absolute_url("/")).netloc


@bp.get("/download/<int:file_id>")
def download(file_id):
    """Autoriza o arquivo; em produção o Nginx faz a transmissão via X-Accel."""
    entry = get_db().execute(
        """SELECT files.* FROM files JOIN championships ON championships.id = files.championship_id
           WHERE files.id = ? AND files.is_published = 1 AND championships.is_published = 1""",
        (file_id,),
    ).fetchone()
    if not entry:
        abort(404)
    if entry["local_removed_at"]:
        if not entry["archive_url"]:
            abort(404)
        return redirect(entry["archive_url"])
    if current_app.config["SERVE_DOWNLOADS_LOCALLY"]:
        return send_from_directory(current_app.config["DOWNLOADS_DIR"], entry["stored_name"], as_attachment=True, download_name=entry["original_filename"])
    response = Response()
    response.headers["X-Accel-Redirect"] = f"/_protected_downloads/{entry['stored_name']}"
    response.headers["Content-Disposition"] = attachment_header(entry["original_filename"])
    return response
