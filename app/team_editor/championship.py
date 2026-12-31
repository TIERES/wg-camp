"""O fechamento do mercado da temporada: a ISO sai com os times completos, nasce um campeonato
de pontos corridos com os dados da temporada e a ISO vai para o archive.org como a dele."""
import json
import secrets

from werkzeug.datastructures import FileStorage

from .. import images, wallet
from ..db import now
from ..storage import delete_stored_file, store_upload
from ..tournament import formats, iso, store as tournaments
from . import contracts, flags, store
from .build import MIN_TEAMS

GAME = "we2002"


def _split(db, season_id):
    ready, out = [], []
    for team, info, _roster in store.teams(db, season_id):
        (ready if info["ready"] else out).append((team, info))
    return ready, out


def preview(db, season_id):
    """(os times que entram, os que ficam de fora), cada um [(time, resumo)], como ficariam fechando agora:
    fechar cancela as vendas, e quem estava à venda volta a contar."""
    db.execute("BEGIN IMMEDIATE")
    try:
        contracts.close(db, season_id)
        return _split(db, season_id)
    finally:
        db.rollback()


def close(db, season_id):
    """Fecha o mercado para a ISO ser gerada (de novo, se a geração anterior falhou). Devolve o pacote dos
    times para build.build()."""
    with store.exclusive(db):
        season = store.season(db, season_id)
        if store.locked(season):
            raise store.EditorError("O mercado desta temporada já fechou.")
        if db.execute("SELECT 1 FROM editor_seasons WHERE organizer_id = ? AND id > ?", (season["organizer_id"], season_id)).fetchone():
            raise store.EditorError("Já existe uma temporada mais nova.")
        contracts.close(db, season_id)
        teams = store.for_build(db, season_id)
        if len(teams) < MIN_TEAMS:
            raise store.EditorError(f"O mercado só fecha com pelo menos {MIN_TEAMS} times completos.")
        db.execute("UPDATE editor_seasons SET status = 'closed', iso_status = 'running', iso_percent = 0, iso_text = 'Começando', "
                   "iso_at = ?, updated_at = ? WHERE id = ?", (now(), now(), season_id))
    return teams


def _rules_text(season):
    return (f"Campeonato da {season['name']}, no formato pontos corridos{' em ida e volta' if season['legs'] == 2 else ''}. "
            "Cada jogador usa o time que montou na temporada: ele já está na ISO do campeonato, no Match Mode.")


def _copy_image(app, name):
    """A imagem da temporada, com outro nome: trocar a do campeonato apaga o arquivo dela."""
    source = images._folder("torneio") / name if name else None
    if not source or not source.exists():
        return None
    copy = secrets.token_hex(12) + source.suffix
    (images._folder("torneio") / copy).write_bytes(source.read_bytes())
    return copy


def register(db, tournament_id, teams):
    """Cada time entra no cadastro de times do site (tabela teams) com a bandeira dele: é de lá que a tabela, os
    jogos, o Ao vivo, os e-mails e os troféus tiram a imagem. Fica inativo, para não aparecer na escolha de time
    de outros campeonatos e amistosos. A ISO já nasce com o time de cada posição do Match Mode (a ordem dos
    times): o card do Ao vivo mostra a bandeira também num amistoso com ela. teams: na ordem da ISO."""
    from ..tournaments import _save_logo
    row = iso.get(db, tournament_id)
    for slot, team in enumerate(teams):
        key = f"temporada:{team['id']}"
        db.execute("INSERT INTO teams (name, kind, logo, source_key, is_active, created_by, created_at, updated_at) VALUES (?, 'custom', ?, ?, 0, ?, ?, ?) "
                   "ON CONFLICT (source_key) DO UPDATE SET name = excluded.name, logo = excluded.logo, updated_at = excluded.updated_at",
                   (team["name"], _save_logo(flags.picture(team["flag"])), key, team["player_id"], now(), now()))
        team_id = db.execute("SELECT id FROM teams WHERE source_key = ?", (key,)).fetchone()[0]
        db.execute("UPDATE tournament_entries SET team_id = ? WHERE tournament_id = ? AND player_id = ?", (team_id, tournament_id, team["player_id"]))
        if row and row["content_id"]:
            db.execute("INSERT OR REPLACE INTO iso_team_slots (content_id, slot, ram_name, name, team_id, source, updated_at) "
                       "VALUES (?, ?, ?, ?, ?, 'aprendido', ?)", (row["content_id"], slot, team["name"], team["name"], team_id, now()))


def create(db, app, season_id, team_ids, path, filename):
    """Cria e inicia o campeonato com a ISO gerada em path. Devolve (id, times que ficaram de fora). Roda na
    thread da geração, com os times já parados."""
    from ..tournaments import slugify
    season = store.season(db, season_id)
    with path.open("rb") as file:      # antes da transação: copiar a ISO leva segundos e travaria o banco
        stored = store_upload(FileStorage(file, filename=filename))
    image = _copy_image(app, season["image"])
    try:
        with store.exclusive(db):
            ready, out = _split(db, season_id)
            if [team["id"] for team, _info in ready] != team_ids:
                raise store.EditorError("Os times mudaram durante a geração da ISO. Gere de novo.")
            access = tournaments.access_values(season["access"])
            fee = season["entry_fee"] * 100
            game = db.execute("SELECT id FROM game_titles WHERE code = ?", (GAME,)).fetchone()[0]
            config = formats.normalize("league", {"legs": str(season["legs"]), "_form": "1"})
            tournament_id = db.execute(
                "INSERT INTO tournaments (slug, name, game_title_id, organizer_id, format, status, max_players, entry_fee_cents, prize_split, "
                "settings_json, rules, team_mode, team_display, starts_on, ends_on, image, friends_only, invite_only, scorer_prize, doubles, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, 'league', 'registration', ?, ?, ?, ?, ?, 'free', 'flag', ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                (f"tmp-temporada-{season_id}", season["name"], game, season["organizer_id"], len(ready), fee, season["prize_split"],
                 json.dumps(config), _rules_text(season), season["starts_on"], season["ends_on"], image, access["friends_only"],
                 access["invite_only"], season["scorer_prize"], now(), now())).lastrowid
            db.execute("UPDATE tournaments SET slug = ? WHERE id = ?", (f"{slugify(season['name'])}-{tournament_id}", tournament_id))
            for team, _info in ready + out:      # a inscrição da temporada sai...
                store.move(db, team["player_id"], team["fee_paid"], "temporada_devolucao", f"inscrição: {season['name']}")
            db.execute("UPDATE editor_teams SET fee_paid = 0, fee_due = 0 WHERE season_id = ?", (season_id,))
            for team, _info in ready:            # ... e entra a do campeonato, que forma o prêmio
                ref = f"inscricao:{tournament_id}:{team['player_id']}:{secrets.token_hex(6)}" if fee else None
                if fee:
                    wallet.post(db, team["player_id"], -fee, "inscricao", ref, tournament_id=tournament_id, note=season["name"], allow_negative=True)
                db.execute("INSERT INTO tournament_entries (tournament_id, player_id, team_name, fee_ref, created_at) VALUES (?, ?, ?, ?, ?)",
                           (tournament_id, team["player_id"], team["name"], ref, now()))
            iso.attach(db, tournaments.get_tournament(db, tournament_id), stored, season["organizer_id"])
            register(db, tournament_id, [team for team, _info in ready])
            tournaments.start(db, tournaments.get_tournament(db, tournament_id))
            db.execute("UPDATE editor_seasons SET tournament_id = ?, iso_teams = ?, updated_at = ? WHERE id = ?",
                       (tournament_id, len(ready), now(), season_id))
    except BaseException:
        delete_stored_file(stored["stored_name"])
        images.delete("torneio", image)
        raise
    path.unlink(missing_ok=True)
    return tournament_id, out
