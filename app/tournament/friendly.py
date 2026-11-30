"""Amistosos: jogos entre dois amigos, fora dos torneios.

  invited --aceitar--> accepted --um informa o placar--> reported --o outro confirma--> confirmed
     |                     |                                 +--o outro não aceita--> suspended
     +--recusar/cancelar   +--cancelar                            (qualquer um propõe outro placar -> reported)

O placar só vale quando os dois aceitaram. Não há W$. O placar lido do
jogo pelo RetroArch TIERES (Ao vivo, report_from_game) entra como reportado
sem jogador: cada um dos dois confirma, e sem resposta ele vale sozinho no
prazo (auto_confirm, torneios_confirmacao_horas - 24 h) - o placar
informado por um jogador continua esperando o outro.

Jogos: cada jogo lido do jogo (set_games, tabela friendly_games) vale
sozinho no Ranking, no V/E/D e no XP, pelo placar dele - o placar
informado pelos jogadores (sem jogos lidos, ou depois de não aceitarem os
lidos) vale como um jogo só. "Placar agregado" (aggregate, escolhido no
convite) só muda o que aparece: com ele, a soma dos gols dos jogos; sem ele,
só os jogadores (os placares ficam na lista de jogos).

"Rankeado" (ranked_requested, escolhido no convite): a opção só fica
liberada quando os dois jogadores já chegaram alguma vez a MIN_XP (Rank E)
contando só os jogos de torneio (xp.tournament_peaks: XP de amistoso não
libera, e quem chegou lá continua liberado mesmo perdendo XP depois) -
proteção contra contas fake ("farm" de XP). Na confirmação o amistoso é
marcado como `ranked` (vale para Ranking, V/E/D e XP - stats.py e xp.py) só
com a opção, os dois ainda liberados e a dupla sem passar de
PAIR_DAILY_LIMIT amistosos valendo nas últimas 24 h. Os que não valem
continuam registrados como amistoso, com o motivo, e contam no card
"Amistosos" do perfil (stats.SCOPES).

"Regra do desempate" (tiebreak, com "Placar agregado" - formats.TIEBREAKS,
como o "Empate no confronto do mata-mata" do campeonato) e a quantidade de
jogos (games_count, 1 a MAX_GAMES): o amistoso tem que ter um vencedor.
Somados os jogos combinados, a soma empatada pede um jogo de desempate - o
próximo jogo, no modo Pênaltis ou com as opções da regra (live._friendly_plan,
que confere cada jogo como no mata-mata: fora o desempate, só os 90 minutos
valem). Faltando jogos ou sem vencedor, a sessão não fecha o amistoso: ele
continua aceito, esperando o resto. Os pênaltis que decidiram ficam em
home_pens/away_pens.

Rank E (o mesmo MIN_XP em campeonatos, só de quem faz a escolha) libera
também:
- "Transmissão com o YouTube" (youtube, no convite - só quem convida): as
  partidas ligadas ao amistoso enquanto ele está aceito (live.detect_context;
  quando alguém sai da sala a sessão acaba e o placar vai para confirmar) vão
  para o broadcaster (broadcaster.queue_matches);
- o time de cada um (home_team_id no convite, away_team_id no aceite; opcional):
  um time da base (teams) ou um que o jogador cadastra (tournaments.friendly_team_new,
  grupo "Times dos jogadores", que a administração edita e exclui em Times). Ele
  aparece no card do amistoso e no Ao vivo (live._team_view).
"""
from datetime import datetime, timedelta, timezone

from ..db import now
from . import iso_catalog, xp
from .store import TournamentError, are_friends

MIN_XP = 100            # os dois precisam ter chegado ao Rank E em torneios (uma vez basta)
MAX_GAMES = 5           # jogos que somam no amistoso com placar agregado (1 a 5, escolhido no convite)
DEFAULT_GAMES = 2       # ... já marcado no convite
PAIR_DAILY_LIMIT = 3    # amistosos valendo por dupla a cada 24 h
OPEN = ("invited", "accepted", "reported", "suspended")

STATUS_LABELS = {
    "invited": "Convite enviado", "declined": "Convite recusado", "cancelled": "Cancelado",
    "accepted": "Aguardando o placar", "reported": "Placar para confirmar", "suspended": "Suspenso",
    "confirmed": "Confirmado",
}

# Com a ISO escolhida (iso_catalog.py): nome, arquivo e imagem dela (a do torneio ou a do cadastro).
_SELECT = ("SELECT f.*, h.username AS home_name, a.username AS away_name, g.name AS game_name, g.code AS game_code, "
           "r.username AS reported_name, x.username AS rejected_name, "
           "COALESCE(ci.name, it.name) AS iso_title, COALESCE(ci.image, it.image) AS iso_image, "
           "COALESCE(ti.original_filename, ci.original_filename, cf.original_filename) AS iso_filename, "
           "it.slug AS iso_tournament_slug, "
           "ht.name AS home_team_name, ht.logo AS home_team_logo, ht.flag AS home_team_flag, "
           "awt.name AS away_team_name, awt.logo AS away_team_logo, awt.flag AS away_team_flag FROM friendly_matches f "
           "JOIN players h ON h.id = f.home_id JOIN players a ON a.id = f.away_id "
           "LEFT JOIN game_titles g ON g.id = f.game_title_id "
           "LEFT JOIN players r ON r.id = f.reported_by LEFT JOIN players x ON x.id = f.rejected_by "
           "LEFT JOIN tournaments it ON it.id = f.iso_tournament_id "
           "LEFT JOIN tournament_isos ti ON ti.tournament_id = f.iso_tournament_id "
           "LEFT JOIN catalog_isos ci ON ci.id = f.iso_catalog_id LEFT JOIN files cf ON cf.id = ci.file_id "
           "LEFT JOIN teams ht ON ht.id = f.home_team_id LEFT JOIN teams awt ON awt.id = f.away_team_id ")


def get(db, friendly_id):
    return db.execute(_SELECT + "WHERE f.id = ?", (friendly_id,)).fetchone()


def _mine(db, friendly_id, me):
    row = get(db, friendly_id)
    if row is None or me not in (row["home_id"], row["away_id"]):
        raise TournamentError("Amistoso não encontrado.")
    return row


def opponent_id(row, me):
    return row["away_id"] if row["home_id"] == me else row["home_id"]


def _set(db, friendly_id, **values):
    values["updated_at"] = now()
    db.execute(f"UPDATE friendly_matches SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ?",
               (*values.values(), friendly_id))


def unlocked(db, *player_ids):
    """Os jogadores já chegaram a MIN_XP em campeonatos (liberam o "Rankeado")?"""
    peaks = xp.tournament_peaks(db)
    return all(peaks.get(pid, 0) >= MIN_XP for pid in player_ids)


def team_choice(db, me, team_id):
    """O time que o jogador vinculou (id de um time ativo) - só no Rank E (unlocked);
    sem escolha, None."""
    if not team_id:
        return None
    if not unlocked(db, me):
        raise TournamentError(f"O time do amistoso fica liberado quando você chegar ao Rank E ({MIN_XP} XP) "
                              "em campeonatos.")
    row = db.execute("SELECT id FROM teams WHERE id = ? AND is_active = 1", (team_id,)).fetchone()
    if row is None:
        raise TournamentError("Time não encontrado: escolha um time da lista.")
    return row["id"]


def _iso_content(db, iso_tournament_id, iso_catalog_id):
    """O arquivo da ISO escolhida no convite (CRC32:TAMANHO) ou None."""
    if iso_tournament_id:
        row = db.execute("SELECT content_id FROM tournament_isos WHERE tournament_id = ?",
                         (iso_tournament_id,)).fetchone()
    elif iso_catalog_id:
        row = db.execute("SELECT content_id FROM catalog_isos WHERE id = ?", (iso_catalog_id,)).fetchone()
    else:
        return None
    if row is None or not row["content_id"]:
        return None
    return row["content_id"].upper()


def _same_iso(db, row, iso_tournament_id, iso_catalog_id):
    """O amistoso `row` usa a mesma ISO do convite? A mesma escolha (o mesmo campeonato,
    a mesma do cadastro, ou os dois sem ISO) ou o mesmo arquivo por caminhos diferentes."""
    if (row["iso_tournament_id"], row["iso_catalog_id"]) == (iso_tournament_id, iso_catalog_id):
        return True
    mine = _iso_content(db, iso_tournament_id, iso_catalog_id)
    return mine is not None and mine == _iso_content(db, row["iso_tournament_id"], row["iso_catalog_id"])


def confirmed_by_one(row):
    """Um dos dois já confirmou todos os jogos (o outro ou o prazo fecham o amistoso):
    placar lido do jogo com first_confirmed_by, ou o placar informado por um jogador."""
    return row["status"] == "reported" and bool(row["first_confirmed_by"] or row["reported_by"])


def invite(db, me, other_id, iso_choice=None, message="", aggregate=False, ranked=True, youtube=False,
           team_id=None, tiebreak=None, games=None):
    """Convida um amigo, com a ISO escolhida (opcional - "t:<torneio>" ou
    "c:<cadastro>", iso_catalog.py), se no fim mostra o placar agregado
    (a soma dos jogos) e, com ele, quantos jogos somam (games, 1 a
    MAX_GAMES, obrigatório) e a regra do desempate (formats.TIEBREAKS; None
    = a padrão), se é "Rankeado" (vale para o Ranking - só fica
    marcado com os dois liberados, unlocked), se é transmitido no YouTube e o
    time de quem convida (os dois só com quem convida no Rank E); devolve o id
    do amistoso."""
    from .formats import DEFAULT_TIEBREAK, TIEBREAKS
    if aggregate:
        try:
            tiebreak = int(tiebreak) if tiebreak not in (None, "") else DEFAULT_TIEBREAK
        except (TypeError, ValueError):
            tiebreak = 0
        if tiebreak not in TIEBREAKS:
            raise TournamentError("Escolha a regra do desempate do amistoso.")
        try:
            games = int(games)
        except (TypeError, ValueError):
            games = 0
        if not 1 <= games <= MAX_GAMES:
            raise TournamentError(f"Escolha a quantidade de jogos do amistoso (1 a {MAX_GAMES}).")
    else:
        tiebreak = games = None
    if other_id == me:
        raise TournamentError("Escolha um amigo para o amistoso.")
    if not other_id or not are_friends(db, me, other_id):
        raise TournamentError("Amistosos só podem ser marcados com amigos.")
    iso_tournament_id, iso_catalog_id, game_id = iso_catalog.resolve(db, me, iso_choice)
    # Mais de um amistoso em aberto com o mesmo amigo, cada um com uma ISO (sem ISO conta como
    # uma); com a mesma ISO, só depois que um dos dois já confirmou todos os jogos do anterior.
    for row in db.execute(f"SELECT * FROM friendly_matches WHERE status IN ({','.join('?' * len(OPEN))}) AND "
                          "((home_id = ? AND away_id = ?) OR (home_id = ? AND away_id = ?))",
                          (*OPEN, me, other_id, other_id, me)).fetchall():
        if _same_iso(db, row, iso_tournament_id, iso_catalog_id) and not confirmed_by_one(row):
            raise TournamentError("Vocês já têm um amistoso em aberto com essa ISO. Escolha outra ISO, ou "
                                  "termine (ou cancele) esse antes - com todos os jogos dele confirmados por um de "
                                  "vocês, já dá para convidar de novo.")
    team_id = team_choice(db, me, team_id)
    if youtube and not unlocked(db, me):
        raise TournamentError(f"A transmissão com o YouTube fica liberada quando você chegar ao Rank E "
                              f"({MIN_XP} XP) em campeonatos.")
    stamp = now()
    ranked = bool(ranked) and unlocked(db, me, other_id)
    return db.execute(
        "INSERT INTO friendly_matches (iso_tournament_id, iso_catalog_id, game_title_id, home_id, away_id, message, "
        "aggregate, ranked_requested, youtube, home_team_id, tiebreak, games_count, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (iso_tournament_id, iso_catalog_id, game_id, me, other_id, (message or "").strip()[:300], int(bool(aggregate)),
         int(ranked), int(bool(youtube)), team_id, tiebreak, games, stamp, stamp)).lastrowid


def settings_lines(row):
    """As configurações do amistoso, uma por linha, para o e-mail do convite:
    placar agregado (com a quantidade de jogos e a regra do desempate),
    Rankeado e transmissão com o YouTube."""
    lines = []
    if row["aggregate"]:
        count = games_count(row)
        lines.append("Placar agregado: sim - " + (f"os gols dos {count} jogos são somados" if count and count > 1
                                                    else "vale o placar do jogo" if count
                                                    else "os gols de todos os jogos são somados"))
        if count:
            lines.append(f"Quantidade de jogos: {count}")
        choice = tiebreak_choice(row)
        if choice:
            lines.append(f"Regra do desempate: {choice['label']} ({choice['detail']})")
    else:
        lines.append("Placar agregado: não - cada jogo vale o placar dele")
    lines.append("Rankeado: " + ("sim - vale para o Ranking e o XP" if row["ranked_requested"]
                                 else "não - conta só no card Amistosos do perfil"))
    lines.append("Transmissão com o YouTube: " + ("sim - as partidas vão ao vivo no canal do WE Camp" if row["youtube"]
                                                  else "não"))
    return lines


def games_count(row):
    """Quantos jogos somam no amistoso com placar agregado (None: os de antes da opção)."""
    return row["games_count"] if "games_count" in row.keys() else None


def tiebreak_choice(row):
    """A regra do desempate do amistoso (formats.TIEBREAKS, com "choice"), ou None sem ela."""
    from .formats import tiebreak
    value = row["tiebreak"] if "tiebreak" in row.keys() else None
    return tiebreak({"ko_tiebreak": value}) if value else None


def respond(db, friendly_id, me, accept, team_id=None):
    """Aceita (com o time de quem foi convidado, opcional - Rank E) ou recusa o convite."""
    row = _mine(db, friendly_id, me)
    if row["status"] != "invited" or row["away_id"] != me:
        raise TournamentError("Não há convite de amistoso para você responder.")
    if accept:
        _set(db, friendly_id, status="accepted", away_team_id=team_choice(db, me, team_id))
    else:
        _set(db, friendly_id, status="declined")
    return row


def cancel(db, friendly_id, me):
    """Quem convidou cancela o convite; depois de aceito, qualquer um cancela
    enquanto ninguém informou placar."""
    row = _mine(db, friendly_id, me)
    if not (row["status"] == "accepted" or (row["status"] == "invited" and row["home_id"] == me)):
        raise TournamentError("Este amistoso não pode mais ser cancelado.")
    _set(db, friendly_id, status="cancelled")
    return row


def _goals(value):
    try:
        goals = int(value)
    except (TypeError, ValueError):
        raise TournamentError("Informe o placar do amistoso.") from None
    if not 0 <= goals <= 99:
        raise TournamentError("Placar inválido.")
    return goals


def report(db, friendly_id, me, home_goals, away_goals):
    """Um dos dois informa (ou, com o amistoso suspenso, propõe de novo) o placar."""
    row = _mine(db, friendly_id, me)
    if row["status"] == "reported":
        raise TournamentError("Já há um placar esperando confirmação." if row["reported_by"] in (me, None)
                              else "O adversário já informou o placar: confirme ou não aceite.")
    if row["status"] not in ("accepted", "suspended"):
        raise TournamentError("Este amistoso não está aberto para placar.")
    home, away = _goals(home_goals), _goals(away_goals)
    choice = tiebreak_choice(row)
    if choice and home == away:
        raise TournamentError("Este amistoso tem regra do desempate (%s): o placar não pode terminar empatado - "
                              "joguem o desempate." % choice["short"])
    _set(db, friendly_id, status="reported", home_goals=home, away_goals=away, home_pens=None, away_pens=None,
         reported_by=me, reported_at=now(), game_report=0, first_confirmed_by=None, quitter_id=None)
    return row


def report_from_game(db, friendly_id, home_goals, away_goals, at, quitter_id=None, pens=None):
    """O placar que o RetroArch TIERES leu do jogo (app/live.py), como um
    placar reportado sem jogador: os dois confirmam, ou ele vale sozinho no
    prazo contado de `at` (o fim do jogo). Só com o amistoso esperando placar.
    quitter_id: quem saiu da sessão no meio de um jogo (perde o triplo de XP).
    pens: (mandante, visitante) do desempate que decidiu a soma empatada."""
    row = get(db, friendly_id)
    if row is None or row["status"] != "accepted":
        raise TournamentError("O amistoso não está esperando placar.")
    pens = pens or (None, None)
    _set(db, friendly_id, status="reported", home_goals=_goals(home_goals), away_goals=_goals(away_goals),
         home_pens=pens[0], away_pens=pens[1],
         reported_by=None, reported_at=at, game_report=1, first_confirmed_by=None, quitter_id=quitter_id)
    return get(db, friendly_id)


def set_games(db, friendly_id, games):
    """Grava os jogos lidos do jogo que formam o placar (cada um vale sozinho
    no XP e no V/E/D): dicts com number, live_match_id, home_goals,
    away_goals, home_pens, away_pens, quit (o jogo de que quem saiu no meio
    saiu) e decider (o desempate: 'pk' fica fora do XP e do V/E/D)."""
    db.execute("DELETE FROM friendly_games WHERE friendly_id = ?", (friendly_id,))
    db.executemany(
        "INSERT INTO friendly_games (friendly_id, number, live_match_id, home_goals, away_goals, home_pens, away_pens, "
        "quit, decider) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(friendly_id, game["number"], game["live_match_id"], game["home_goals"], game["away_goals"],
          game.get("home_pens"), game.get("away_pens"), int(bool(game.get("quit"))), game.get("decider"))
         for game in games])


def per_game(row):
    """Sem "Placar agregado", cada jogo vale o placar com que terminou: os
    jogadores confirmam cada jogo lido do Ao vivo, sem informar placar."""
    return not row["aggregate"]


def game_confirms(db, friendly_id):
    """{partida do Ao vivo: {jogadores que confirmaram o jogo}}."""
    confirms = {}
    for row in db.execute("SELECT live_match_id, player_id FROM friendly_game_confirms WHERE friendly_id = ?",
                          (friendly_id,)):
        confirms.setdefault(row["live_match_id"], set()).add(row["player_id"])
    return confirms


def confirm_game(db, friendly_id, me, live_match_id, penalize=None, quitter_seen=None):
    """Um jogador confirma um jogo do amistoso lido do Ao vivo (sem "Placar
    agregado"): durante a sessão ou depois dela. O jogo de que alguém saiu
    no meio (friendly_games.quit) leva a caixa "perde o triplo de XP" para o
    adversário de quem saiu, como em confirm()."""
    row = _mine(db, friendly_id, me)
    if not per_game(row):
        raise TournamentError("Neste amistoso (placar agregado) confirme o placar do amistoso.")
    if row["status"] not in ("accepted", "reported") or (row["status"] == "reported" and not row["game_report"]):
        raise TournamentError("Este amistoso não está esperando a confirmação dos jogos.")
    match = db.execute("SELECT id, status FROM live_matches WHERE id = ? AND friendly_id = ? AND is_test = 0 "
                       "AND verified = 1", (live_match_id, friendly_id)).fetchone()
    if match is None:
        raise TournamentError("Jogo não encontrado neste amistoso.")
    if match["status"] == "live":
        raise TournamentError("Esse jogo ainda está rolando: confirme quando ele terminar.")
    game = None
    if row["status"] == "reported":
        game = db.execute("SELECT * FROM friendly_games WHERE friendly_id = ? AND live_match_id = ?",
                          (friendly_id, live_match_id)).fetchone()
        if game is None:
            raise TournamentError("Esse jogo não entra no amistoso.")
    if (penalize is False and game is not None and game["quit"] and row["quitter_id"]
            and row["quitter_id"] != me and quitter_seen == row["quitter_id"]):
        _set(db, friendly_id, quitter_id=None)
    db.execute("INSERT OR IGNORE INTO friendly_game_confirms (friendly_id, live_match_id, player_id, confirmed_at) "
               "VALUES (?, ?, ?, ?)", (friendly_id, live_match_id, me, now()))
    return settle_games(db, friendly_id)


def settle_games(db, friendly_id, at=None):
    """Depois do fim da sessão (placar lido do jogo reportado), sem "Placar
    agregado": quem já confirmou todos os jogos fica em first_confirmed_by;
    com os dois, o amistoso fecha (como na confirmação do placar). Também
    chamado quando a sessão acaba (live._report_friendlies) - os jogos podem
    ter sido confirmados durante ela."""
    row = get(db, friendly_id)
    if row is None or row["status"] != "reported" or not row["game_report"] or not per_game(row):
        return row
    games = [r["live_match_id"] for r in db.execute(
        "SELECT live_match_id FROM friendly_games WHERE friendly_id = ? AND live_match_id IS NOT NULL",
        (friendly_id,))]
    if not games:
        return row
    confirms = game_confirms(db, friendly_id)
    # first_confirmed_by: já confirmou tudo (também quem confirmou o placar inteiro, pelo botão de antes).
    done = [pid for pid in (row["home_id"], row["away_id"])
            if pid == row["first_confirmed_by"] or all(pid in confirms.get(g, ()) for g in games)]
    if len(done) == 2:
        _confirm(db, row, at)
    elif done and row["first_confirmed_by"] is None:
        _set(db, friendly_id, first_confirmed_by=done[0])
    return get(db, friendly_id)


def shows_total(row):
    """O card mostra o placar do amistoso (a soma)? Com "Placar agregado", ou
    quando o placar foi informado pelos jogadores (vale como um jogo só);
    sem ele, os placares dos jogos lidos do jogo ficam só na lista de jogos."""
    return bool(row["aggregate"] or not row["game_report"])


def score_text(row):
    """O placar do amistoso para os e-mails: "A 2 x 1 B", ou só os jogadores
    quando o placar agregado não aparece."""
    if shows_total(row):
        pens = (f" (pênaltis do desempate {row['home_pens']} x {row['away_pens']})"
                if "home_pens" in row.keys() and row["home_pens"] is not None else "")
        return f"{row['home_name']} {row['home_goals']} x {row['away_goals']} {row['away_name']}{pens}"
    return f"{row['home_name']} x {row['away_name']} (os placares dos jogos lidos pelo RetroArch TIERES)"


def _waiting_for_me(row, me):
    if row["status"] != "reported" or row["reported_by"] == me:
        raise TournamentError("Não há placar do adversário para você responder neste amistoso.")
    if row["game_report"] and row["first_confirmed_by"] == me:
        raise TournamentError("Você já confirmou este placar: falta o adversário confirmar.")


def _confirm(db, row, at=None):
    ranked, reason = eligibility(db, row, at)
    _set(db, row["id"], status="confirmed", confirmed_at=(at or datetime.now(timezone.utc)).replace(
        microsecond=0).isoformat(), ranked=int(ranked), unranked_reason=reason)


def confirm(db, friendly_id, me, at=None, penalize=None, quitter_seen=None):
    """Confirma o placar do adversário - ou, no placar lido do jogo, a sua
    parte: só fecha com os dois (first_confirmed_by guarda o primeiro).
    Quem saiu no meio de um jogo (quitter_id) perde o triplo de XP, a não ser
    que o adversário dele desmarque isso ao confirmar: penalize=False tira a
    marca (só se quitter_seen for o quitter_id que ele viu na página); None
    mantém, como na confirmação sozinha do prazo (auto_confirm)."""
    row = _mine(db, friendly_id, me)
    _waiting_for_me(row, me)
    if (penalize is False and row["quitter_id"] and row["quitter_id"] != me
            and quitter_seen == row["quitter_id"]):
        _set(db, friendly_id, quitter_id=None)
        row = get(db, friendly_id)
    if row["game_report"] and row["first_confirmed_by"] is None:
        _set(db, friendly_id, first_confirmed_by=me)
        return get(db, friendly_id)
    _confirm(db, row, at)
    return get(db, friendly_id)


def auto_confirm(db, at=None):
    """Placares lidos do jogo sem contestação no prazo: valem sozinhos (com o
    Ranking/XP decidido na hora, como na confirmação dos dois)."""
    from ..wallet import setting
    at = at or datetime.now(timezone.utc)
    limit = (at - timedelta(hours=setting(db, "torneios_confirmacao_horas"))).replace(microsecond=0).isoformat()
    done = 0
    for row in db.execute(_SELECT + "WHERE f.status = 'reported' AND f.game_report = 1 AND f.reported_at <= ?",
                          (limit,)).fetchall():
        _confirm(db, row, at)
        done += 1
    if done:
        db.commit()
    return done


def deadline(db, row):
    """Até quando o placar lido do jogo espera os jogadores (ou None)."""
    from ..wallet import setting
    if not row["game_report"] or not row["reported_at"]:
        return None
    reported = datetime.fromisoformat(row["reported_at"])
    return (reported + timedelta(hours=setting(db, "torneios_confirmacao_horas"))).replace(microsecond=0).isoformat()


def reject(db, friendly_id, me, note=""):
    """Não aceita o placar (com o motivo): o amistoso fica suspenso até um placar que os dois aceitem."""
    row = _mine(db, friendly_id, me)
    _waiting_for_me(row, me)
    if len((note or "").strip()) < 3:
        raise TournamentError("Explique por que você não aceita o placar.")
    _set(db, friendly_id, status="suspended", rejected_by=me, rejected_note=(note or "").strip()[:300],
         first_confirmed_by=None)
    return row


def eligibility(db, row, at=None):
    """(vale, motivo) - se o amistoso entra no Ranking/XP, decidido na confirmação."""
    peaks = xp.tournament_peaks(db)
    low = [name for pid, name in ((row["home_id"], row["home_name"]), (row["away_id"], row["away_name"]))
           if peaks.get(pid, 0) < MIN_XP]
    if low:
        who = " e ".join(low)
        return False, (f"{who} ainda não {'chegaram' if len(low) > 1 else 'chegou'} a {MIN_XP} XP em campeonatos "
                       f"(Rank {xp.RANKS[xp.level(MIN_XP)]}): amistoso só vale para o Ranking entre jogadores "
                       "que já pontuaram em campeonatos")
    if "ranked_requested" in row.keys() and not row["ranked_requested"]:
        return False, "o convite foi feito sem a opção Rankeado (conta só no card Amistosos do perfil)"
    since = ((at or datetime.now(timezone.utc)) - timedelta(hours=24)).replace(microsecond=0).isoformat()
    count = db.execute(
        "SELECT COUNT(*) FROM friendly_matches WHERE status = 'confirmed' AND ranked = 1 AND confirmed_at > ? "
        "AND ((home_id = ? AND away_id = ?) OR (home_id = ? AND away_id = ?))",
        (since, row["home_id"], row["away_id"], row["away_id"], row["home_id"])).fetchone()[0]
    if count >= PAIR_DAILY_LIMIT:
        return False, f"Limite de {PAIR_DAILY_LIMIT} amistosos valendo por dia entre os mesmos jogadores"
    return True, ""


def preview(db, me, other_id):
    """Se um amistoso entre os dois valeria agora (para avisar antes do convite)."""
    names = dict(db.execute("SELECT id, username FROM players WHERE id IN (?, ?)", (me, other_id)).fetchall())
    row = {"home_id": me, "away_id": other_id, "home_name": names.get(me, ""), "away_name": names.get(other_id, "")}
    return eligibility(db, row)


def for_player(db, me):
    """Amistosos do jogador: os que esperam alguma ação primeiro, depois os mais recentes."""
    return db.execute(
        _SELECT + "WHERE f.home_id = ? OR f.away_id = ? ORDER BY "
        "CASE f.status WHEN 'invited' THEN 0 WHEN 'reported' THEN 0 WHEN 'suspended' THEN 1 WHEN 'accepted' THEN 1 "
        "WHEN 'confirmed' THEN 2 ELSE 3 END, f.updated_at DESC, f.id DESC", (me, me)).fetchall()


def needs_me(row, me):
    """O amistoso está esperando uma ação deste jogador?"""
    status = row["status"]
    return ((status == "invited" and row["away_id"] == me) or status in ("accepted", "suspended")
            or (status == "reported" and row["reported_by"] != me
                and not (row["game_report"] and row["first_confirmed_by"] == me)))


def todo_count(db, me):
    return db.execute(
        "SELECT COUNT(*) FROM friendly_matches WHERE (home_id = ? OR away_id = ?) AND ("
        "(status = 'invited' AND away_id = ?) OR status IN ('accepted', 'suspended') OR "
        "(status = 'reported' AND (reported_by IS NULL OR reported_by != ?) "
        "AND (first_confirmed_by IS NULL OR first_confirmed_by != ?)))", (me, me, me, me, me)).fetchone()[0]
