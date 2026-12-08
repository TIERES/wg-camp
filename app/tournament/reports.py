"""Resultado informado pelos próprios jogadores (fase 2).

  scheduled --reportar--> reported --confirmar--> confirmed
  (placar lido do jogo, sem quem reportou: os DOIS confirmam, ou o prazo;
   o de quando a partida foi interrompida: UM confirma, sem prazo - e
   reconectar ou jogar de novo o retira, de volta a scheduled)
                             |  +--organizador libera novo reporte--> scheduled
                             |  +--sem resposta em N horas--> confirmed (automático)
                             +--contestar--> disputed --organizador/admin decide--> confirmed
                                                |  +--quem reportou aceita o placar da contestação--> confirmed

O placar só vale (tabela, chave, W$) quando confirmado - store.record_result
continua sendo quem grava, paga e avança o mata-mata. O placar proposto fica
em match_reports, que também é o histórico do jogo.

O organizador participante pode reportar e confirmar pela página do jogo. Em
Gerenciar, também pode usar as ações de organizador (definir, corrigir ou
selecionar um card) nas partidas em que joga.
"""
from datetime import datetime, timedelta, timezone

from ..db import now
from ..wallet import setting
from . import store
from .store import TournamentError

ACTION_LABELS = {
    "report": "reportou", "confirm": "confirmou", "dispute": "contestou", "resolve": "definiu o resultado",
    "auto_confirm": "confirmado automaticamente", "clear": "apagou o resultado",
}


def log(db, match_id, action, entry=None, user_id=None, score=(None, None, None, None), comment=""):
    db.execute(
        "INSERT INTO match_reports (match_id, action, entry_id, player_id, user_id, home_goals, away_goals, "
        "home_pens, away_pens, comment, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (match_id, action, entry["id"] if entry else None, entry["player_id"] if entry else None, user_id,
         *score, (comment or "").strip()[:500], now()))
    # Mata-mata: o desempate do confronto empatado nasce já com o placar reportado (e sai se ele mudar).
    store.sync_reported_tie(db, match_id)


def history(db, match_id):
    return db.execute(
        "SELECT r.*, p.username, u.username AS admin_name FROM match_reports r "
        "LEFT JOIN players p ON p.id = r.player_id LEFT JOIN users u ON u.id = r.user_id "
        "WHERE r.match_id = ? ORDER BY r.id", (match_id,)).fetchall()


def last_report(db, match_id):
    return db.execute("SELECT * FROM match_reports WHERE match_id = ? AND action = 'report' ORDER BY id DESC LIMIT 1",
                      (match_id,)).fetchone()


def _match(db, tournament, match_id):
    match = db.execute(
        "SELECT m.*, s.status AS stage_status, s.tournament_id FROM tournament_matches m "
        "JOIN tournament_stages s ON s.id = m.stage_id WHERE m.id = ?", (match_id,)).fetchone()
    if match is None or match["tournament_id"] != tournament["id"]:
        raise TournamentError("Jogo não encontrado.")
    if tournament["status"] != "running" or match["stage_status"] != "running":
        raise TournamentError("Este jogo não está mais aberto para resultados.")
    return match


def player_entry(db, tournament, match, player_id):
    """A inscrição do jogador neste jogo, ou None se ele não joga (ou desistiu
    do campeonato - store.withdraw_running). No campeonato de duplas, qualquer
    um dos dois da equipe: o player_id do resultado é o de quem está agindo
    (o histórico do jogo - log - mostra quem reportou/confirmou)."""
    entry = store.entry_of(db, tournament["id"], player_id)
    if entry is not None and entry["id"] not in (match["home_entry_id"], match["away_entry_id"]):
        # Dupla do grupo no mata-mata: o 2º age pela inscrição da dupla (a do 1º), como o parceiro na dupla.
        mates = ({match["home_mate_id"]: match["home_entry_id"], match["away_mate_id"]: match["away_entry_id"]}
                 if "home_mate_id" in match.keys() else {})
        if player_id in mates and not entry["withdrawn_at"]:
            pair = db.execute("SELECT * FROM tournament_entries WHERE id = ?", (mates[player_id],)).fetchone()
            return dict(pair, player_id=player_id) if pair is not None and not pair["withdrawn_at"] else None
    if entry and not entry["withdrawn_at"] and entry["id"] in (match["home_entry_id"], match["away_entry_id"]):
        return dict(entry, player_id=player_id) if entry["partner_id"] else entry
    return None


def _check_score(db, tournament, match_id, score):
    """Testa o placar como se fosse confirmado (pênaltis no jogo decisivo,
    fase seguinte já jogada...) e desfaz tudo."""
    db.execute("SAVEPOINT check_score")
    try:
        store.record_result(db, tournament, match_id, *score)
    finally:
        db.execute("ROLLBACK TO check_score")
        db.execute("RELEASE check_score")


def report(db, tournament, match_id, player_id, score, comment=""):
    match = _match(db, tournament, match_id)
    entry = player_entry(db, tournament, match, player_id)
    if entry is None:
        raise TournamentError("Só os jogadores deste jogo podem reportar o resultado.")
    if match["status"] == "confirmed":
        raise TournamentError("Este jogo já tem resultado confirmado. Se houver erro, fale com o organizador.")
    if match["status"] == "disputed":
        raise TournamentError("O resultado deste jogo foi contestado e está com o organizador.")
    if match["status"] == "reported" and match["reported_by_entry_id"] != entry["id"]:
        raise TournamentError("O adversário já reportou o placar: confirme ou conteste.")
    if match["status"] == "reported":
        # Placar enviado não muda: só o organizador corrige ou libera um novo reporte.
        raise TournamentError("Você já reportou o placar deste jogo. Para mudar, fale com o organizador: ele pode "
                              "corrigir o resultado ou liberar um novo reporte.")
    _check_score(db, tournament, match_id, score)
    db.execute("UPDATE tournament_matches SET status = 'reported', reported_by_entry_id = ?, reported_at = ?, "
               "quitter_id = NULL, interrupted = 0, updated_at = ? WHERE id = ?", (entry["id"], now(), now(), match_id))
    log(db, match_id, "report", entry, score=score, comment=comment)


def report_from_game(db, tournament, match_id, score, at, comment, quitter_id=None, interrupted=False):
    """O placar que o RetroArch TIERES leu do jogo (app/live.py), como um
    reporte sem jogador (reported_by_entry_id NULL): qualquer um dos dois
    confirma ou contesta, e sem resposta no prazo ele é confirmado sozinho - o
    prazo conta de `at`, o fim do jogo. Só para jogo ainda sem placar.
    quitter_id: quem saiu no meio do jogo - perde o triplo de XP se este
    placar valer (os dois confirmam, o prazo ou o organizador o mantém).
    interrupted: o placar de quando a partida parou - sem prazo, vale quando
    UM dos dois confirma ou o organizador decide (até lá, reconectar ou jogar
    de novo o retira: withdraw_interrupted)."""
    match = _match(db, tournament, match_id)
    if match["status"] != "scheduled":
        raise TournamentError("O jogo já tem placar informado pelos jogadores.")
    _check_score(db, tournament, match_id, score)
    db.execute("UPDATE tournament_matches SET status = 'reported', reported_by_entry_id = NULL, reported_at = ?, "
               "quitter_id = ?, interrupted = ?, updated_at = ? WHERE id = ?",
               (at, quitter_id, int(interrupted), now(), match_id))
    log(db, match_id, "report", None, score=score, comment=comment)


# O jogo volta a ficar sem placar: sai também o time que cada um usou nele (campeonato
# com um time diferente a cada rodada - store.set_match_teams); o próximo placar traz o dele.
NO_TEAMS = "home_team_name = '', home_team_id = NULL, away_team_name = '', away_team_id = NULL"


def withdraw_interrupted(db, match_id, comment):
    """Retira o placar de quando a partida parou, ainda sem confirmação (os
    dois reconectaram ou jogaram de novo): o jogo volta a ficar sem placar, e
    a partida que eles jogam agora é que vai reportar. True se retirou."""
    match = db.execute("SELECT interrupted FROM tournament_matches WHERE id = ?", (match_id,)).fetchone()
    return bool(match and match["interrupted"]) and withdraw_game_report(db, match_id, comment)


def withdraw_game_report(db, match_id, comment):
    """Retira o placar lido do jogo ainda sem confirmação (os jogadores
    excluíram o card da partida no Ao vivo - a interrompida ou a abandonada
    pelo menu do jogo): o jogo volta a ficar sem placar, e quem saiu não perde
    mais o triplo de XP. True se retirou."""
    match = db.execute("SELECT status, reported_by_entry_id FROM tournament_matches WHERE id = ?",
                       (match_id,)).fetchone()
    if match is None or match["status"] != "reported" or match["reported_by_entry_id"]:
        return False
    db.execute("UPDATE tournament_matches SET status = 'scheduled', reported_at = NULL, quitter_id = NULL, "
               f"interrupted = 0, {NO_TEAMS}, updated_at = ? WHERE id = ?", (now(), match_id))
    log(db, match_id, "clear", comment=comment)
    return True


def confirmed_by(db, match_id):
    """Inscrições que já confirmaram o último placar reportado do jogo, na ordem."""
    return [row["entry_id"] for row in db.execute(
        "SELECT entry_id FROM match_reports WHERE match_id = ? AND action = 'confirm' AND entry_id IS NOT NULL "
        "AND id > (SELECT COALESCE(MAX(id), 0) FROM match_reports WHERE match_id = ? AND action = 'report') "
        "GROUP BY entry_id ORDER BY MIN(id)", (match_id, match_id))]


def confirm(db, tournament, match_id, player_id):
    """Confirma o placar do adversário. Placar lido do jogo (sem quem
    reportou): cada jogador confirma o seu lado e o jogo só fecha com os
    dois (ou no prazo, auto_confirm) - o de uma partida interrompida fecha
    com a confirmação de UM deles (sem prazo). Devolve True quando o jogo fechou."""
    match = _match(db, tournament, match_id)
    entry = player_entry(db, tournament, match, player_id)
    if entry is None or match["status"] != "reported" or match["reported_by_entry_id"] == entry["id"]:
        raise TournamentError("Não há placar do adversário para você confirmar neste jogo.")
    reported = last_report(db, match_id)
    if match["reported_by_entry_id"] is None and not match["interrupted"]:
        already = confirmed_by(db, match_id)
        if entry["id"] in already:
            raise TournamentError("Você já confirmou este placar: falta o adversário confirmar.")
        if not already:
            log(db, match_id, "confirm", entry)
            return False
    _confirm_reported(db, tournament, match, reported)
    log(db, match_id, "confirm", entry)
    return True


def _confirm_reported(db, tournament, match, reported):
    store.record_result(db, tournament, match["id"], reported["home_goals"], reported["away_goals"],
                        reported["home_pens"], reported["away_pens"])


def dispute(db, tournament, match_id, player_id, comment, score=None):
    match = _match(db, tournament, match_id)
    entry = player_entry(db, tournament, match, player_id)
    if entry is None or match["status"] != "reported" or match["reported_by_entry_id"] == entry["id"]:
        raise TournamentError("Não há placar do adversário para você contestar neste jogo.")
    if len((comment or "").strip()) < 3:
        raise TournamentError("Explique o motivo da contestação.")
    db.execute("UPDATE tournament_matches SET status = 'disputed', updated_at = ? WHERE id = ?", (now(), match_id))
    log(db, match_id, "dispute", entry, score=score or (None, None, None, None), comment=comment)


def disputer(db, match_id):
    """Inscrição de quem fez a última contestação do jogo (ou None)."""
    row = db.execute("SELECT entry_id FROM match_reports WHERE match_id = ? AND action = 'dispute' "
                     "AND entry_id IS NOT NULL ORDER BY id DESC LIMIT 1", (match_id,)).fetchone()
    return row["entry_id"] if row else None


def last_dispute(db, match_id):
    """Última contestação de um jogo que traz o placar que o adversário diz ser o certo."""
    return db.execute("SELECT * FROM match_reports WHERE match_id = ? AND action = 'dispute' "
                      "AND home_goals IS NOT NULL ORDER BY id DESC LIMIT 1", (match_id,)).fetchone()


def accept_dispute(db, tournament, match_id, player_id):
    """Quem reportou aceita o placar da contestação: o jogo é confirmado sem
    precisar do organizador. Placar lido do jogo (sem quem reportou): aceita
    o jogador que não contestou."""
    match = _match(db, tournament, match_id)
    entry = player_entry(db, tournament, match, player_id)
    disputed = last_dispute(db, match_id) if match["status"] == "disputed" else None
    mine = entry is not None and (match["reported_by_entry_id"] == entry["id"] or (
        match["reported_by_entry_id"] is None and disputed is not None and disputed["entry_id"] != entry["id"]))
    if entry is None or disputed is None or not mine:
        raise TournamentError("Não há placar de contestação para você aceitar neste jogo.")
    score = (disputed["home_goals"], disputed["away_goals"], disputed["home_pens"], disputed["away_pens"])
    store.record_result(db, tournament, match_id, *score)
    # Os dois ficaram com outro placar que não o lido do jogo: sem a penalidade de quem saiu.
    db.execute("UPDATE tournament_matches SET quitter_id = NULL WHERE id = ?", (match_id,))
    log(db, match_id, "confirm", entry, score=score, comment="Aceitou o placar da contestação.")


def resolve(db, tournament, match_id, score, user_id=None, entry=None, comment=""):
    """Organizador/admin define (ou corrige) o placar. A penalidade de quem
    saiu no meio do jogo só fica se ele mantiver o placar lido do jogo."""
    reported = last_report(db, match_id)
    keep = reported is not None and (reported["home_goals"], reported["away_goals"]) == tuple(score[:2])
    store.record_result(db, tournament, match_id, *score)
    db.execute("UPDATE tournament_matches SET reported_by_entry_id = NULL, reported_at = NULL, "
               "quitter_id = CASE WHEN ? THEN quitter_id END WHERE id = ?", (int(keep), match_id))
    log(db, match_id, "resolve", entry, user_id=user_id, score=score, comment=comment)


def clear(db, tournament, match_id, user_id=None, entry=None):
    """Apaga o placar confirmado (estornando o W$) ou descarta um reporte/contestação."""
    match = _match(db, tournament, match_id)
    if match["status"] == "confirmed":
        store.clear_result(db, tournament, match_id)
    elif match["status"] in ("reported", "disputed"):
        db.execute("UPDATE tournament_matches SET status = 'scheduled', updated_at = ? WHERE id = ?",
                   (now(), match_id))
    else:
        raise TournamentError("Este jogo não tem resultado.")
    db.execute("UPDATE tournament_matches SET reported_by_entry_id = NULL, reported_at = NULL, quitter_id = NULL, "
               f"interrupted = 0, {NO_TEAMS} WHERE id = ?", (match_id,))
    log(db, match_id, "clear", entry, user_id=user_id)


def is_interrupted(match):
    """O placar reportado é o de uma partida interrompida (sem prazo, um confirma)?"""
    return match["status"] == "reported" and "interrupted" in match.keys() and bool(match["interrupted"])


def deadline(db, match):
    """Até quando o placar reportado espera a resposta (depois, auto_confirm) -
    None sem placar ou no de uma partida interrompida (não tem prazo)."""
    if not match["reported_at"] or is_interrupted(match):
        return None
    reported = datetime.fromisoformat(match["reported_at"])
    return (reported + timedelta(hours=setting(db, "torneios_confirmacao_horas"))).replace(microsecond=0).isoformat()


def auto_confirm(db, at=None, disputed=None):
    """Confirma os placares reportados sem resposta no prazo. Cada jogo em
    sua própria transação; um placar que não dá mais para confirmar (ex. a
    fase seguinte já andou) vira contestação, para o organizador ver (e entra
    em `disputed` como (torneio, jogo), para o aviso por e-mail)."""
    at = at or datetime.now(timezone.utc)
    limit = (at - timedelta(hours=setting(db, "torneios_confirmacao_horas"))).replace(microsecond=0).isoformat()
    rows = db.execute(
        "SELECT m.id, s.tournament_id FROM tournament_matches m JOIN tournament_stages s ON s.id = m.stage_id "
        "WHERE m.status = 'reported' AND m.interrupted = 0 AND m.reported_at <= ?", (limit,)).fetchall()
    done = 0
    for row in rows:
        tournament = store.get_tournament(db, row["tournament_id"])
        try:
            match = _match(db, tournament, row["id"])
            _confirm_reported(db, tournament, match, last_report(db, row["id"]))
            log(db, row["id"], "auto_confirm")
            db.commit()
            done += 1
        except TournamentError as error:
            db.rollback()
            db.execute("UPDATE tournament_matches SET status = 'disputed', updated_at = ? WHERE id = ?",
                       (now(), row["id"]))
            log(db, row["id"], "dispute", comment=f"Não foi possível confirmar automaticamente: {error}")
            db.commit()
            if disputed is not None:
                disputed.append((row["tournament_id"], row["id"]))
    return done


def matches_for_player(db, player_id):
    """Todos os jogos do jogador nos torneios em andamento e encerrados (os
    em andamento primeiro), na ordem da tabela."""
    return db.execute(
        "SELECT m.*, t.id AS tournament_id, t.slug, t.name AS tournament_name, t.status AS tournament_status, "
        "s.name AS stage_name, s.status AS stage_status, e.id AS my_entry_id, o.username AS organizer_name, "
        # reportado esperando o adversário: o meu reporte, ou o placar lido do jogo que eu já confirmei
        # (o de uma partida interrompida não espera: a minha confirmação já o libera)
        "(m.status = 'reported' AND (m.reported_by_entry_id = e.id OR (m.reported_by_entry_id IS NULL AND m.interrupted = 0 AND "
        "EXISTS (SELECT 1 FROM match_reports c WHERE c.match_id = m.id AND c.action = 'confirm' AND c.entry_id = e.id AND c.id > (SELECT MAX(r2.id) FROM match_reports r2 WHERE r2.match_id = m.id AND r2.action = 'report'))))) AS waiting_other "
        "FROM tournament_entries e JOIN tournaments t ON t.id = e.tournament_id "
        "JOIN players o ON o.id = t.organizer_id "
        "JOIN tournament_stages s ON s.tournament_id = t.id "
        "JOIN tournament_matches m ON m.stage_id = s.id AND (m.home_entry_id = e.id OR m.away_entry_id = e.id) "
        # (Dupla do grupo no mata-mata: o 2º joga pela inscrição do 1º - o mate_id do lado.)
        "WHERE (? IN (e.player_id, e.partner_id) OR (m.home_entry_id = e.id AND m.home_mate_id = ?) "
        "OR (m.away_entry_id = e.id AND m.away_mate_id = ?)) AND t.status IN ('running', 'finished') "
        "ORDER BY t.status = 'finished', t.id DESC, s.seq, m.round, m.leg, m.id",
        (player_id, player_id, player_id)).fetchall()
