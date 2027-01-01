import os
import sqlite3
from datetime import timedelta
from pathlib import Path

from flask import Flask

from . import db


def create_app(test_config=None):
    root = Path(__file__).resolve().parent.parent
    instance_path = Path(os.environ.get("ARENA17_INSTANCE_PATH", root / "instance"))
    app = Flask(__name__, instance_path=str(instance_path), instance_relative_config=True)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("ARENA17_SECRET_KEY", "development-only-change-me"),
        DATABASE=str(instance_path / "arena17.db"),
        # "Permanecer logado" (players.login): o cookie da sessão dura isto e o
        # login vale no máximo isto a partir da entrada (players.login_expiry).
        PERMANENT_SESSION_LIFETIME=timedelta(days=30),
        DOWNLOADS_DIR=os.environ.get("ARENA17_DOWNLOADS_DIR", str(root / "storage" / "downloads")),
        UPLOAD_TMP_DIR=os.environ.get("ARENA17_UPLOAD_TMP_DIR", str(root / "storage" / "uploads-tmp")),
        MAX_CONTENT_LENGTH=int(os.environ.get("ARENA17_MAX_UPLOAD_BYTES", 8 * 1024**3)),
        SERVE_DOWNLOADS_LOCALLY=os.environ.get("ARENA17_SERVE_DOWNLOADS_LOCALLY", "").lower() in {"1", "true", "yes"},
        ALLOWED_EXTENSIONS={"iso", "rom", "chd", "zip", "7z", "rar", "ips", "ppf", "xdelta", "bin"},
        LIVE_DIR=os.environ.get("ARENA17_LIVE_DIR", str(root / "storage" / "live")),
        # Melhores momentos das partidas transmitidas (app/broadcaster.py): 48 h cada.
        HIGHLIGHTS_DIR=os.environ.get("ARENA17_HIGHLIGHTS_DIR", str(root / "storage" / "highlights")),
        # O app do TikTok (developers.tiktok.com) para os melhores momentos - app/tiktok.py.
        TIKTOK_CLIENT_KEY=os.environ.get("ARENA17_TIKTOK_CLIENT_KEY", ""),
        TIKTOK_CLIENT_SECRET=os.environ.get("ARENA17_TIKTOK_CLIENT_SECRET", ""),
        # O app da Meta para o Instagram (login unificado: ID e chave do app e a configuração do login) - app/instagram.py.
        INSTAGRAM_APP_ID=os.environ.get("ARENA17_INSTAGRAM_APP_ID", ""),
        INSTAGRAM_APP_SECRET=os.environ.get("ARENA17_INSTAGRAM_APP_SECRET", ""),
        INSTAGRAM_CONFIG_ID=os.environ.get("ARENA17_INSTAGRAM_CONFIG_ID", ""),
        THREADS_APP_ID=os.environ.get("ARENA17_THREADS_APP_ID", ""),
        THREADS_APP_SECRET=os.environ.get("ARENA17_THREADS_APP_SECRET", ""),
        FACEBOOK_CONFIG_ID=os.environ.get("ARENA17_FACEBOOK_CONFIG_ID", ""),
        SPECTATE_API_KEY=os.environ.get("ARENA17_SPECTATE_KEY", ""),
        UPDATES_DIR=os.environ.get("ARENA17_UPDATES_DIR", str(root / "storage" / "updates")),
        REPLAY_BACKUPS_DIR=os.environ.get("ARENA17_REPLAY_BACKUPS_DIR", str(root / "storage" / "replay-backups")),
        IA_ACCESS_KEY=os.environ.get("ARENA17_IA_ACCESS_KEY", ""),
        IA_SECRET_KEY=os.environ.get("ARENA17_IA_SECRET_KEY", ""),
        IA_COLLECTION=os.environ.get("ARENA17_IA_COLLECTION", "opensource_media"),
        MEMCARDS_DIR=os.environ.get("ARENA17_MEMCARDS_DIR", str(root / "storage" / "memcards")),
        # Escudos de times enviados pelo admin (/admin/torneios/times); a base
        # inicial fica em app/static/teams.
        TEAM_LOGOS_DIR=os.environ.get("ARENA17_TEAM_LOGOS_DIR", str(root / "storage" / "team-logos")),
        # Foto do perfil e imagem do torneio enviadas pelos jogadores (app/images.py).
        AVATARS_DIR=os.environ.get("ARENA17_AVATARS_DIR", str(root / "storage" / "avatars")),
        TOURNAMENT_IMAGES_DIR=os.environ.get("ARENA17_TOURNAMENT_IMAGES_DIR", str(root / "storage" / "tournament-images")),
        # Temporada com ISO própria (app/team_editor): a pasta das ISOs de origem (só
        # leitura) e a do que o site gera (mapa do uniforme, cache e a ISO pronta).
        EDITOR_ISOS_DIR=os.environ.get("ARENA17_EDITOR_ISOS_DIR", str(root / "storage" / "editor-isos")),
        EDITOR_DIR=os.environ.get("ARENA17_EDITOR_DIR", str(root / "storage" / "editor")),
        # ISO que o organizador envia para o torneio (vai para o archive.org).
        TOURNAMENT_ISO_MAX_BYTES=int(os.environ.get("ARENA17_TOURNAMENT_ISO_MAX_BYTES", 1024**3)),
        # Base dos links enviados por e-mail (confirmação, nova senha), ex.
        # "https://we2002.wgs.dev.br" - atrás do Caddy o Flask só vê http.
        PUBLIC_URL=os.environ.get("ARENA17_PUBLIC_URL", ""),
        GEMINI_API_KEY=os.environ.get("ARENA17_GEMINI_API_KEY", ""),      # Modo IA dos uniformes (team_editor/kit_ai.py); vazia = desligado
        SMTP_HOST=os.environ.get("ARENA17_SMTP_HOST", ""),
        SMTP_PORT=int(os.environ.get("ARENA17_SMTP_PORT", "587")),
        SMTP_USER=os.environ.get("ARENA17_SMTP_USER", ""),
        SMTP_PASSWORD=os.environ.get("ARENA17_SMTP_PASSWORD", ""),
        # "starttls" (porta 587), "ssl" (porta 465) ou "none".
        SMTP_SECURITY=os.environ.get("ARENA17_SMTP_SECURITY", "starttls"),
        MAIL_FROM=os.environ.get("ARENA17_MAIL_FROM", ""),
        # Discord da WE Camp (app/discord.py). Sem o token do bot, o canal de
        # voz das partidas fica desligado; sem o client secret, o "Vincular
        # Discord" também. IDs não são segredo - os do servidor real são o
        # padrão.
        DISCORD_BOT_TOKEN=os.environ.get("ARENA17_DISCORD_BOT_TOKEN", ""),
        DISCORD_CLIENT_ID=os.environ.get("ARENA17_DISCORD_CLIENT_ID", "1558201328315011092"),
        DISCORD_CLIENT_SECRET=os.environ.get("ARENA17_DISCORD_CLIENT_SECRET", ""),
        DISCORD_GUILD_ID=os.environ.get("ARENA17_DISCORD_GUILD_ID", "1558204659556950156"),
        DISCORD_CATEGORY_ID=os.environ.get("ARENA17_DISCORD_CATEGORY_ID", "1558205982511865927"),
        DISCORD_WAITING_CHANNEL_ID=os.environ.get("ARENA17_DISCORD_WAITING_CHANNEL_ID", "1558206188015849492"),
        # Padrão: PUBLIC_URL + /discord/callback (cadastrado no Discord).
        DISCORD_REDIRECT_URI=os.environ.get("ARENA17_DISCORD_REDIRECT_URI", ""),
    )
    if test_config:
        app.config.update(test_config)
    # Pacote do atualizador do RetroArch TIERES (app/updates.py): ao lado da
    # pasta updates (/var/www/arena17/pacote em produção), legível pelo Caddy,
    # que serve os arquivos direto. Não é criada aqui: quem cria é o
    # deploy/publish_pacote.sh (root).
    if not app.config.get("PACOTE_DIR"):
        app.config["PACOTE_DIR"] = os.environ.get("ARENA17_PACOTE_DIR") or str(Path(app.config["UPDATES_DIR"]).parent / "pacote")

    Path(app.instance_path).mkdir(parents=True, exist_ok=True)
    Path(app.config["DOWNLOADS_DIR"]).mkdir(parents=True, exist_ok=True)
    Path(app.config["UPLOAD_TMP_DIR"]).mkdir(parents=True, exist_ok=True)
    Path(app.config["LIVE_DIR"]).mkdir(parents=True, exist_ok=True)
    Path(app.config["UPDATES_DIR"]).mkdir(parents=True, exist_ok=True)
    Path(app.config["REPLAY_BACKUPS_DIR"]).mkdir(parents=True, exist_ok=True)
    Path(app.config["MEMCARDS_DIR"]).mkdir(parents=True, exist_ok=True)
    Path(app.config["TEAM_LOGOS_DIR"]).mkdir(parents=True, exist_ok=True)
    Path(app.config["AVATARS_DIR"]).mkdir(parents=True, exist_ok=True)
    Path(app.config["TOURNAMENT_IMAGES_DIR"]).mkdir(parents=True, exist_ok=True)

    db.init_app(app)
    # migrate_db() is idempotent (checks column/table existence before every
    # ALTER/CREATE) - run it on every startup instead of relying on someone
    # remembering `flask --app wsgi migrate-db` after a pull. A schema-adding
    # commit landing without this silently 500s every endpoint that touches
    # the new column (see the Watch Live "state_requested_at" incident).
    # OperationalError means `init-db` itself hasn't run yet (fresh install,
    # e.g. tests using a throwaway DB) - nothing to migrate yet in that case.
    with app.app_context():
        if Path(app.config["DATABASE"]).exists():
            try:
                db.migrate_db()
            except sqlite3.OperationalError:
                pass
    from .security import init_template_helpers
    init_template_helpers(app)
    from .storage import human_size
    app.jinja_env.filters["filesize"] = human_size
    from .timeutil import format_local
    app.jinja_env.filters["localtime"] = format_local

    def format_duration(seconds):
        seconds = int(seconds or 0)
        minutes, seconds = divmod(seconds, 60)
        hours, minutes = divmod(minutes, 60)
        if hours:
            return f"{hours}h{minutes:02d}m"
        return f"{minutes}m{seconds:02d}s"
    app.jinja_env.filters["duration"] = format_duration

    def fit_text(value, tail=10):
        """Texto longo que não pode quebrar o card (nome de ISO, arquivo...):
        numa linha, o começo com "…" quando não cabe e o fim (tail últimos
        caracteres, ex. "Edition.bin") sempre à vista; o nome inteiro no title.
        O corte é do CSS (.fit): se couber, aparece inteiro."""
        from markupsafe import Markup
        text = str(value or "")
        if len(text) <= tail * 2:
            return text
        # O fim começa logo depois da separação (_ - espaço) mais perto do corte (até 8
        # antes ou 4 depois), se houver: "Edition.bin" em vez de "dition.bin".
        cut = len(text) - tail
        near = [i + 1 for i in range(max(0, cut - 9), min(len(text) - 4, cut + 4)) if text[i] in "_- "]
        if near:
            cut = min(near, key=lambda i: abs(i - cut))
        # Espaço na ponta de um item flex some: o do fim do começo vira não-separável.
        head = text[:cut][:-1] + " " if text[:cut].endswith(" ") else text[:cut]
        return Markup('<span class="fit" title="{0}"><span class="fit-head">{1}</span>'
                      '<span class="fit-tail">{2}</span></span>').format(text, head, text[cut:])
    app.jinja_env.filters["fit"] = fit_text

    from .public import bp as public_bp
    from .admin import bp as admin_bp
    from .spectate import bp as spectate_bp
    from .replays import bp as replays_bp
    from .updates import bp as updates_bp
    from .players import bp as players_bp
    from .memcards import api_bp as memcards_api_bp
    from .images import bp as images_bp
    app.register_blueprint(images_bp)
    app.register_blueprint(public_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(spectate_bp)
    app.register_blueprint(replays_bp)
    app.register_blueprint(updates_bp)
    app.register_blueprint(players_bp)
    app.register_blueprint(memcards_api_bp)
    from .discord import bp as discord_bp, api_bp as voice_api_bp
    app.register_blueprint(discord_bp)
    app.register_blueprint(voice_api_bp)
    from .live import api_bp as live_api_bp, bp as live_bp
    app.register_blueprint(live_bp)
    app.register_blueprint(live_api_bp)
    from .broadcaster import api_bp as broadcaster_api_bp, bp as broadcaster_bp  # transmissão no YouTube
    app.register_blueprint(broadcaster_bp)
    from .tiktok import bp as tiktok_bp  # os melhores momentos no TikTok
    app.register_blueprint(tiktok_bp)
    from .instagram import bp as instagram_bp  # os melhores momentos no Instagram (Reels)
    app.register_blueprint(instagram_bp)
    from .threads import bp as threads_bp  # os melhores momentos no Threads
    app.register_blueprint(threads_bp)
    from .facebook import bp as facebook_bp  # os melhores momentos na Página do Facebook
    app.register_blueprint(facebook_bp)
    from .social import bp as social_bp  # os @ dos jogadores nas redes (Minha conta)
    app.register_blueprint(social_bp)
    app.register_blueprint(broadcaster_api_bp)
    from .tournaments import admin_bp as tournaments_admin_bp, bp as tournaments_bp
    from .wallet import format_cents
    app.register_blueprint(tournaments_bp)
    app.register_blueprint(tournaments_admin_bp)
    from .tournament.announce import bp as announce_bp  # aviso de campeonato liberado
    app.register_blueprint(announce_bp)
    app.jinja_env.filters["wcash"] = format_cents
    from .team_editor.organizer import admin_bp as editor_admin_bp, bp as editor_bp  # temporada: monte seu time
    app.register_blueprint(editor_bp)
    app.register_blueprint(editor_admin_bp)

    from . import replay_backup

    @app.before_request
    def _replay_backup_check():
        """Backup mensal dos replays antigos no archive.org (dia 10): não há
        cron no servidor, então a conferência parte das requisições."""
        replay_backup.maybe_start(app)

    @app.errorhandler(403)
    def forbidden(error):
        """Logado sem acesso (sem login, security.deny já pediu o login)."""
        from flask import render_template
        return render_template("forbidden.html"), 403
    return app
