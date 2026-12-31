"""E-mails dos torneios e o encerramento automático.

  - início do torneio: cada inscrito recebe os próprios jogos da fase e o link de "Meus jogos";
  - placar reportado: o adversário (quem precisa aprovar) recebe o placar e o link do jogo;
  - placar contestado: os dois jogadores e o organizador recebem os dois placares e o motivo
    (se o organizador joga a partida, quem decide e recebe é a administração do WE Camp -
    e-mails em site_settings, editados em Torneios: administração);
  - fase com próxima (grupos, pontos corridos, liga suíça) terminada: o organizador é
    avisado para gerar a próxima fase; gerada, os classificados recebem os jogos dela;
  - último jogo confirmado: o organizador é avisado para encerrar; sem isso, o torneio
    encerra sozinho (e paga o prêmio) AUTO_FINISH_HOURS depois (tournaments.all_played_at).

  - ajudantes (editors.py): quem entra ou sai dos ajudantes de uma ISO ou de um campeonato
    é avisado; a alteração feita por um responsável vai para os outros responsáveis com o
    antes e o depois (change_lines) e o link para confirmar ou recusar.

As mensagens são montadas na requisição (precisam de url_for) e enviadas numa
thread, para o SMTP não atrasar a página; falha de envio só vai para o log.
Chame as funções depois do commit da ação.
"""
import re
import threading
from datetime import datetime, timedelta, timezone

from flask import current_app

from ..accounts import external_url
from ..db import now
from ..mailer import MailError, compose, deliver, links
from ..timeutil import format_local
from . import reports, store
from .store import TournamentError

AUTO_FINISH_HOURS = 24
ADMIN_EMAIL_SETTING = "torneios_admin_email"
_EMAIL = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")


def parse_emails(text):
    """Lista de e-mails separados por vírgula/ponto e vírgula/espaço; None se algum for inválido."""
    emails = [e for e in re.split(r"[,;\s]+", text or "") if e]
    return emails if all(_EMAIL.match(e) for e in emails) else None


def admin_emails(db):
    row = db.execute("SELECT value FROM site_settings WHERE key = ?", (ADMIN_EMAIL_SETTING,)).fetchone()
    return parse_emails(row["value"]) or [] if row else []


def _deliver(messages):
    # (para, assunto, texto[, html]); o card de cada um é montado aqui, ainda na requisição.
    messages = [(to, subject, *compose(subject, body, html[0] if html else None))
                for to, subject, body, *html in messages if to]
    if not messages:
        return
    app = current_app._get_current_object()

    def work():
        with app.app_context():
            for to, subject, body, html in messages:
                try:
                    deliver(to, subject, body, html)
                except MailError:
                    pass  # deliver já registrou no log

    if app.config.get("TESTING"):
        work()
    else:
        threading.Thread(target=work, daemon=True).start()


def _entry(db, entry_id):
    # (Dupla do grupo: depois de o mata-mata ser gerado, o 2º - a inscrição que aponta para esta - entra
    # como o parceiro: os e-mails dali em diante são os do mata-mata, que os dois jogam juntos.)
    row = db.execute("SELECT e.*, p.username, p.email, pp.username AS partner_username, pp.email AS partner_email, "
                     "mp.id AS mate_id, mp.username AS mate_username, mp.email AS mate_email "
                     "FROM tournament_entries e JOIN players p ON p.id = e.player_id "
                     "LEFT JOIN players pp ON pp.id = e.partner_id "
                     "LEFT JOIN tournament_entries me ON me.pair_entry_id = e.id LEFT JOIN players mp ON mp.id = me.player_id "
                     "WHERE e.id = ?", (entry_id,)).fetchone()
    if row is not None and row["mate_id"] and not row["partner_id"]:
        row = dict(row, partner_id=row["mate_id"], partner_username=row["mate_username"],
                   partner_email=row["mate_email"])
    return row


def _people(entry):
    """Quem recebe os e-mails do inscrito: o jogador ou, na equipe de dupla (e na dupla do grupo), os dois."""
    people = [{"player_id": entry["player_id"], "username": entry["username"], "email": entry["email"]}]
    if entry["partner_id"]:
        people.append({"player_id": entry["partner_id"], "username": entry["partner_username"],
                       "email": entry["partner_email"]})
    return people


def _who(entry):
    """O nick do inscrito (na dupla completa e na dupla do grupo, "A & B")."""
    return store.players_label(entry["username"], entry["partner_username"])


def _label(entry):
    return f"{entry['team_name']} ({_who(entry)})" if entry["team_name"] else _who(entry)


def _score_text(row):
    text = f"{row['home_goals']} x {row['away_goals']}"
    if row["home_pens"] is not None:
        text += f" ({row['home_pens']} x {row['away_pens']} nos pênaltis)"
    return text


def _match_context(db, tournament, match_id):
    match = db.execute("SELECT * FROM tournament_matches WHERE id = ?", (match_id,)).fetchone()
    home, away = _entry(db, match["home_entry_id"]), _entry(db, match["away_entry_id"])
    return match, home, away, f"{_label(home)} x {_label(away)}", external_url(
        "tournaments.match", slug=tournament["slug"], match_id=match_id)


def _games_lines(db, stage, entry):
    """Os jogos do inscrito na fase: "Rodada N: A x B"."""
    lines = []
    for match in db.execute("SELECT * FROM tournament_matches WHERE stage_id = ? AND "
                            "(home_entry_id = ? OR away_entry_id = ?) ORDER BY round, leg, id",
                            (stage["id"], entry["id"], entry["id"])):
        home, away = _entry(db, match["home_entry_id"]), _entry(db, match["away_entry_id"])
        lines.append(f"Rodada {match['round']}: {_label(home)} x {_label(away)}")
    return lines


def _games_messages(db, tournament, stage, entry_ids, subject, intro):
    link = external_url("tournaments.my_matches")
    page = external_url("tournaments.show", slug=tournament["slug"], aba="jogos")
    messages = []
    for entry_id in entry_ids:
        entry = _entry(db, entry_id)
        lines = ["  " + line for line in _games_lines(db, stage, entry)]
        games = "\n".join(lines) if lines else "  Seu primeiro jogo depende dos resultados da rodada anterior."
        messages += [(person["email"], subject, (
            f"Olá, {person['username']}!\n\n{intro}\n\n"
            f"Seus jogos:\n{games}\n\nVeja seus confrontos e reporte os placares em:\n{link}\n\n"
            f"Tabela e todos os jogos do campeonato:\n{page}\n")) for person in _people(entry)]
    return messages


def tournament_started(db, tournament):
    """Para cada inscrito, o aviso de campeonato liberado (tournament/announce.py,
    o mesmo da janela do site) em card, com a imagem do campeonato e a capa do jogo
    base, e os jogos dele na primeira fase - no texto puro, a mesma mensagem."""
    from flask import render_template
    from .announce import group_view, view
    stage = store.stages_of(db, tournament["id"])[0]
    notice = view(db, tournament, external=True)
    prize = ""
    if notice["prize"]:
        places = " · ".join(f"{n}º {value}" for n, value in enumerate(notice["shares"], 1))
        prize = f"Prêmio: {notice['prize']} - {places}\n"
    dates = (f"De {notice['starts_on']} até {notice['ends_on']}. " if notice["starts_on"] and notice["ends_on"]
             else f"Até {notice['ends_on']}. " if notice["ends_on"] else "")
    gains = "Cada jogo vale XP" + (" e W$: vença, suba de rank e encha a carteira." if notice["pays_per_game"]
                                   else ": vença e suba de rank.")
    if notice["scorer_prize"]:
        gains += ("\nPremiação para artilheiro e assistência: o W$ dos jogos vira o bônus do campeonato, metade "
                  "para o artilheiro e metade para o líder de assistências. Só valem os gols lidos pelo RetroArch "
                  "TIERES, com os jogadores logados no Kaillera.")
    messages = []
    for row in store.entries_of(db, tournament["id"]):
        entry = _entry(db, row["id"])
        # Fase de grupos: o grupo dele (times e jogadores), sem os jogos de cada rodada;
        # nas outras, os jogos dele na primeira fase.
        group = group_view(db, tournament, stage, entry["id"]) if stage["kind"] == "groups" else None
        lines = [] if group else _games_lines(db, stage, entry)
        if group:
            members = "\n".join("  " + m["team"] + (f" - {m['username']}" if m["username"] else "")
                                + (" (você)" if m["me"] else "") for m in group["members"])
            games = f"Seu grupo: {group['name']}\n{members}" + (f"\n{group['note']}" if group["note"] else "")
        else:
            games = "Seus jogos na primeira fase:\n" + (
                "\n".join("  " + line for line in lines) or "  Seu primeiro jogo depende dos resultados da rodada anterior.")
        text = (f"{tournament['name']}: está valendo!\n"
                "O sorteio foi feito e o campeonato começou. Agora é com você!\n\n"
                f"{prize}{gains}\nOs cartões entram no desempate: jogue limpo.\n\n"
                "Antes de cada jogo:\n"
                "  - Use o RetroArch TIERES na versão mais recente.\n"
                "  - Entre na Conta WE Camp pelo botão \"Conta WE Camp\" na janela do Kaillera: com os dois "
                "jogadores logados, o placar vai sozinho para o site.\n"
                "  - Joguem até o fim: quem sai no meio de um jogo perde o triplo de XP.\n"
                f"  - No fim, confirme o resultado no site (sem resposta, ele vale sozinho em {notice['confirm_hours']} h).\n\n"
                f"{dates}{notice['summary']}\n\n"
                f"{games}\n\nVeja seus confrontos e reporte os placares em:\n"
                f"{notice['my_matches_url']}\n\nTabela e todos os jogos do campeonato:\n{notice['games_url']}\n")
        # (Campeonato de duplas: um e-mail para cada jogador da equipe.)
        for person in _people(entry):
            html = render_template("email/tournament_started.html", n=notice, username=person["username"],
                                   games=lines, group=group, mail=links())
            messages.append((person["email"], f"🏆 {tournament['name']}: está valendo!",
                             f"Olá, {person['username']}!\n\n{text}", html))
    _deliver(messages)


def stage_started(db, tournament):
    """Próxima fase gerada (mata-mata depois dos grupos/pontos corridos/liga):
    cada classificado recebe os jogos dele na fase nova."""
    stage = store.stages_of(db, tournament["id"])[-1]
    qualified = sorted({entry_id for row in db.execute(
        "SELECT entry_a, entry_b FROM tournament_ties WHERE stage_id = ?", (stage["id"],))
        for entry_id in row if entry_id})
    _deliver(_games_messages(db, tournament, stage, qualified,
                             f"{tournament['name']}: você está no {stage['name']}!",
                             f"Você se classificou e a fase {stage['name']} do campeonato {tournament['name']} "
                             "foi sorteada."))


def score_reported(db, tournament, match_id):
    """Para o adversário de quem reportou: o placar e o link para confirmar ou contestar."""
    match, home, away, title, link = _match_context(db, tournament, match_id)
    reported = reports.last_report(db, match_id)
    reporter = home if match["reported_by_entry_id"] == home["id"] else away
    opponent = away if reporter is home else home
    # (Na dupla: quem da equipe reportou, e o e-mail vai para os dois do adversário.)
    by = db.execute("SELECT username FROM players WHERE id = ?", (reported["player_id"],)).fetchone() \
        if reported and reported["player_id"] else None
    deadline = format_local(reports.deadline(db, match), "%d/%m/%Y às %H:%M")
    _deliver([(person["email"], f"Confirme o placar: {title}", (
        f"Olá, {person['username']}!\n\n{by['username'] if by else reporter['username']} reportou o placar do jogo "
        f"{title} no campeonato {tournament['name']}:\n\n  {_label(home)} {_score_text(reported)} {_label(away)}\n\n"
        f"Confirme ou conteste em:\n{link}\n\n"
        f"Sem resposta até {deadline}, o placar é confirmado automaticamente.\n")) for person in _people(opponent)])


def score_from_game(db, tournament, match_id):
    """Para os dois jogadores: o placar que o RetroArch TIERES leu do jogo e o
    link para confirmar ou contestar."""
    match, home, away, title, link = _match_context(db, tournament, match_id)
    reported = reports.last_report(db, match_id)
    if reports.is_interrupted(match):
        # Partida interrompida: sem prazo - um dos dois confirma, ou reconectam/jogam de novo.
        _deliver([(player["email"], f"Partida interrompida: {title}", (
            f"Olá, {player['username']}!\n\nA partida do jogo {title} no campeonato {tournament['name']} "
            f"foi interrompida no RetroArch TIERES com:\n\n  {_label(home)} {_score_text(reported)} {_label(away)}\n\n"
            "Vocês podem usar o Reconectar do Kaillera para continuar de onde parou, ou jogar de novo: "
            "a partida nova substitui este placar.\n\n"
            f"Para valer o placar de quando parou, basta um dos dois confirmar (ou contestar) em:\n{link}\n\n"
            "Este placar não é confirmado automaticamente: só um dos jogadores ou o organizador o libera.\n"))
            for player in (*_people(home), *_people(away))])
        return
    deadline = format_local(reports.deadline(db, match), "%d/%m/%Y às %H:%M")
    _deliver([(player["email"], f"Confira o placar: {title}", (
        f"Olá, {player['username']}!\n\nO RetroArch TIERES leu o placar do jogo {title} no campeonato "
        f"{tournament['name']}:\n\n  {_label(home)} {_score_text(reported)} {_label(away)}\n\n"
        f"Os dois jogadores confirmam (ou contestam) em:\n{link}\n\n"
        f"Sem resposta até {deadline}, o placar é confirmado automaticamente.\n"))
        for player in (*_people(home), *_people(away))])


def score_disputed(db, tournament, match_id):
    """Para os dois jogadores e o organizador: os dois placares e o motivo da contestação."""
    match, home, away, title, link = _match_context(db, tournament, match_id)
    reported = reports.last_report(db, match_id)
    dispute = db.execute("SELECT * FROM match_reports WHERE match_id = ? AND action = 'dispute' ORDER BY id DESC "
                         "LIMIT 1", (match_id,)).fetchone()
    who = _entry(db, dispute["entry_id"]) if dispute and dispute["entry_id"] else None
    by = _who(who) if who else "O sistema"
    text = f"{by} contestou o placar do jogo {title} no campeonato {tournament['name']}.\n\n"
    if reported:
        reporter = _entry(db, reported["entry_id"]) if reported["entry_id"] else None
        text += (f"Placar reportado{' por ' + _who(reporter) if reporter else ''}:\n"
                 f"  {_label(home)} {_score_text(reported)} {_label(away)}\n\n")
    if dispute and dispute["home_goals"] is not None:
        text += f"Placar segundo {by}:\n  {_label(home)} {_score_text(dispute)} {_label(away)}\n\n"
    if dispute and dispute["comment"]:
        text += f"Motivo: {dispute['comment']}\n\n"
    organizer = db.execute("SELECT username, email FROM players WHERE id = ?", (tournament["organizer_id"],)).fetchone()
    manage = external_url("tournaments.manage", slug=tournament["slug"]) + f"#jogo-{match_id}"
    decides = f"O organizador ({organizer['username']}) decide o resultado em Gerenciar: {manage}"
    players = [*_people(home), *_people(away)]
    messages = [(p["email"], f"Placar contestado: {title}", f"Olá, {p['username']}!\n\n{text}{decides}\n{link}\n")
                for p in players]
    if organizer["email"] not in {p["email"] for p in players}:
        messages.append((organizer["email"], f"Placar contestado: {title}", (
            f"Olá, {organizer['username']}!\n\n{text}Como organizador, defina o resultado em:\n{manage}\n")))
    _deliver(messages)


def _all_played(db, tournament):
    stages = store.stages_of(db, tournament["id"])
    return (tournament["status"] == "running" and stages and not store.has_next_stage(tournament, stages[-1])
            and store.stage_complete(db, stages[-1]))


def check_completion(db, tournament):
    """Último jogo confirmado: avisa o organizador uma vez e marca a hora (para o
    encerramento automático). Se um resultado for apagado depois, desmarca."""
    tournament = store.get_tournament(db, tournament["id"])
    if tournament["status"] != "running":
        return
    stages = store.stages_of(db, tournament["id"])
    if stages and store.has_next_stage(tournament, stages[-1]):
        _check_stage(db, tournament, stages[-1])
        return
    if not _all_played(db, tournament):
        if tournament["all_played_at"]:
            db.execute("UPDATE tournaments SET all_played_at = NULL WHERE id = ?", (tournament["id"],))
            db.commit()
        return
    if tournament["all_played_at"]:
        return
    db.execute("UPDATE tournaments SET all_played_at = ? WHERE id = ?", (now(), tournament["id"]))
    db.commit()
    organizer = db.execute("SELECT username, email FROM players WHERE id = ?", (tournament["organizer_id"],)).fetchone()
    limit = format_local((datetime.now(timezone.utc) + timedelta(hours=AUTO_FINISH_HOURS)).replace(microsecond=0)
                         .isoformat(), "%d/%m/%Y às %H:%M")
    _deliver([(organizer["email"], f"Todos os jogos terminaram: encerre o campeonato {tournament['name']}", (
        f"Olá, {organizer['username']}!\n\nO último jogo do campeonato {tournament['name']} foi confirmado.\n\n"
        "Confira os resultados e encerre o campeonato para registrar a classificação final e distribuir o prêmio:\n"
        f"{external_url('tournaments.manage', slug=tournament['slug'])}\n\n"
        f"Se o campeonato não for encerrado até {limit}, ele é encerrado automaticamente.\n"))])


def _check_stage(db, tournament, stage):
    """Fase que tem próxima (grupos, pontos corridos, liga suíça) com todos os jogos
    confirmados: avisa o organizador uma vez para gerar a próxima fase. Não há
    geração automática - o organizador confere a tabela antes do sorteio."""
    complete = store.stage_complete(db, stage)
    if complete == bool(stage["all_played_at"]):
        return
    db.execute("UPDATE tournament_stages SET all_played_at = ? WHERE id = ?", (now() if complete else None, stage["id"]))
    db.commit()
    if not complete:
        return
    organizer = db.execute("SELECT username, email FROM players WHERE id = ?", (tournament["organizer_id"],)).fetchone()
    _deliver([(organizer["email"], f"{stage['name']} terminou: gere a próxima fase do campeonato {tournament['name']}", (
        f"Olá, {organizer['username']}!\n\nO último jogo da fase {stage['name']} do campeonato {tournament['name']} "
        "foi confirmado.\n\nConfira a classificação e clique em \"Gerar próxima fase\" para sortear o mata-mata "
        f"(os classificados recebem os jogos por e-mail):\n{external_url('tournaments.manage', slug=tournament['slug'])}\n"))])


def sweep(db, at=None):
    """Rotina periódica (sem cron: chamada pelas páginas de torneio): marca/avisa
    torneios com todos os jogos confirmados e encerra os que passaram do prazo."""
    at = at or datetime.now(timezone.utc)
    for tournament in db.execute("SELECT * FROM tournaments WHERE status = 'running'").fetchall():
        check_completion(db, tournament)
    limit = (at - timedelta(hours=AUTO_FINISH_HOURS)).replace(microsecond=0).isoformat()
    for tournament in db.execute("SELECT * FROM tournaments WHERE status = 'running' AND all_played_at IS NOT NULL "
                                 "AND all_played_at <= ?", (limit,)).fetchall():
        try:
            if _all_played(db, tournament):
                store.finish(db, tournament)
                db.commit()
        except TournamentError as error:
            db.rollback()
            current_app.logger.warning("Encerramento automático do campeonato %s falhou: %s", tournament["id"], error)


def auto_finish_at(tournament):
    """Quando o torneio com todos os jogos confirmados encerra sozinho (ISO), ou None."""
    if tournament["status"] != "running" or not tournament["all_played_at"]:
        return None
    played = datetime.fromisoformat(tournament["all_played_at"])
    return (played + timedelta(hours=AUTO_FINISH_HOURS)).replace(microsecond=0).isoformat()


def empty_wallets(db):
    """Jogadores que um débito por derrota deixou com W$0,00 (players.wallet_empty_pending):
    avisa o jogador (a administração vai creditar um novo valor) e a administração.
    Só lê o que já foi gravado (chamada no começo das páginas de torneio) e desmarca
    antes de enviar, para não repetir o aviso."""
    messages = []
    for p in db.execute("SELECT id, username, email, wallet_cents FROM players WHERE wallet_empty_pending = 1").fetchall():
        if not db.execute("UPDATE players SET wallet_empty_pending = 0 WHERE id = ? AND wallet_empty_pending = 1",
                          (p["id"],)).rowcount:
            continue
        if p["wallet_cents"] > 0:
            continue  # o resultado foi corrigido (estorno) ou já houve crédito
        messages.append((p["email"], "Seu saldo W$ acabou", (
            f"Olá, {p['username']}!\n\nCom o débito por derrota, o seu saldo W$ chegou a W$0,00. Não se preocupe: "
            "a Administração do WE Camp já foi avisada e estará creditando um novo valor na sua carteira.\n\n"
            f"Sua carteira: {external_url('tournaments.wallet')}\n")))
        for admin in admin_emails(db):
            messages.append((admin, f"Jogador sem saldo W$: {p['username']}", (
                f"O jogador {p['username']} ({p['email']}) ficou sem saldo W$ (W$0,00) depois de um débito por "
                "derrota.\n\nPara creditar um novo valor, use o botão Ajustar W$ dele em Jogadores cadastrados:\n"
                f"{external_url('admin.players_list', nome=p['username'])}\n")))
    if messages:
        db.commit()
        _deliver(messages)


# --- Amigos e convites (app/tournament/friends.py) -----------------------------

def friend_request(db, from_id, to_id, accepted=False):
    """Pedido de amizade (ou o aviso de que o pedido foi aceito)."""
    who = db.execute("SELECT username FROM players WHERE id = ?", (from_id,)).fetchone()
    to = db.execute("SELECT username, email FROM players WHERE id = ?", (to_id,)).fetchone()
    if not who or not to:
        return
    link = external_url("tournaments.friends_page")
    if accepted:
        subject, text = f"{who['username']} aceitou sua amizade", f"{who['username']} aceitou seu pedido de amizade."
    else:
        subject = f"{who['username']} quer ser seu amigo no WE Camp"
        text = f"{who['username']} enviou um pedido de amizade. Aceite ou recuse em:\n{link}"
    _deliver([(to["email"], subject, f"Olá, {to['username']}!\n\n{text}\n")])


def tournament_invites(db, tournament, inviter_name, players):
    """Convite para o torneio, para cada jogador convidado agora."""
    page = external_url("tournaments.show", slug=tournament["slug"], aba="geral")
    day = "/".join(reversed((tournament["starts_on"] or "").split("-")))
    starts = f"\nInício provável: {day}" if day else ""
    if tournament["status"] == "running":
        starts = ("\nO campeonato já começou: ao se inscrever, você entra na tabela e ganha os jogos contra "
                  "os adversários da fase.")
    _deliver([(p["email"], f"Convite para o campeonato {tournament['name']}", (
        f"Olá, {p['username']}!\n\n{inviter_name} convidou você para o campeonato \"{tournament['name']}\"."
        f"{starts}\n\nVeja o campeonato e faça a sua inscrição em:\n{page}\n")) for p in players])


def entry_notices(db, tournament, notices):
    """Avisos aos inscritos quando o organizador muda os dados do campeonato antes
    do início (store.update_before_start): [(player_id, assunto, texto)], com o
    link do campeonato."""
    page = external_url("tournaments.show", slug=tournament["slug"], aba="geral")
    messages = []
    for player_id, subject, text in notices:
        to = db.execute("SELECT username, email FROM players WHERE id = ?", (player_id,)).fetchone()
        if to:
            messages.append((to["email"], subject, f"Olá, {to['username']}!\n\n{text}\n\nCampeonato:\n{page}\n"))
    _deliver(messages)


def friendly_event(db, friendly, to_id, subject, text):
    """Aviso de um amistoso (convite, aceite, placar, placar não aceito), com o link dele."""
    to = db.execute("SELECT username, email FROM players WHERE id = ?", (to_id,)).fetchone()
    if not to:
        return
    link = external_url("tournaments.friendly_show", friendly_id=friendly["id"])
    _deliver([(to["email"], subject, f"Olá, {to['username']}!\n\n{text}\n{link}\n")])


def free_score_event(db, live_id, to_id, subject, text):
    """Aviso do placar final de uma partida livre interrompida (free.py), com o link dela."""
    to = db.execute("SELECT username, email FROM players WHERE id = ?", (to_id,)).fetchone()
    if not to:
        return
    link = external_url("tournaments.free_match", live_id=live_id)
    _deliver([(to["email"], subject, f"Olá, {to['username']}!\n\n{text}\n{link}\n")])


def live_card_deleted(db, live_id, by_name, to_ids, label, when, players, score_pending=False):
    """Um jogador excluiu o card da partida interrompida no Ao vivo
    (live.delete_card): quem ainda não excluiu recebe o aviso e o link do card,
    que já abre a janela de excluir."""
    link = external_url("live.index", partida=live_id) + "#excluir-%d" % live_id
    everyone = "todos os jogadores da partida excluírem" if players > 2 else "vocês dois excluírem"
    note = ("\n\nExcluindo, o placar de quando a partida parou deixa de valer no jogo do campeonato: "
            "o jogo volta a ficar sem placar, para vocês jogarem de novo." if score_pending else "")
    messages = []
    for to_id in to_ids:
        to = db.execute("SELECT username, email FROM players WHERE id = ?", (to_id,)).fetchone()
        if to:
            messages.append((to["email"], f"{by_name} excluiu o card da partida interrompida", (
                f"Olá, {to['username']}!\n\n{by_name} excluiu do Ao vivo o card da partida interrompida "
                f"{label}, de {when}.\n\nO card só sai do site quando {everyone}. Se você também quer "
                f"excluí-lo, abra o card e clique em Excluir:\n{link}{note}\n")))
    _deliver(messages)


def _image_text(name):
    return external_url("images.serve", kind="torneio", name=name) if name else "sem imagem"


def change_lines(items):
    """O antes e o depois de uma alteração, para o corpo do e-mail. items:
    [{"field", "label", "before", "after"}] (iso_catalog._changes, changes.diff).
    Valor curto: "Nome: antes → depois"; texto longo, de várias linhas ou imagem
    (o link dela): um bloco com "Antes" e "Depois"."""
    lines = []
    for item in items:
        before, after = item["before"], item["after"]
        if item["field"] == "image":
            before, after = _image_text(before), _image_text(after)
        if "\n" in before + after or len(before) + len(after) > 90:
            lines.append(f"  {item['label']}:")
            for title, text in (("Antes", before), ("Depois", after)):
                lines.append(f"    {title}:")
                lines += [f"      {line}" for line in (text or "-").splitlines()]
        else:
            lines.append(f"  {item['label']}: {before} → {after}")
    return "\n".join(lines)


def _names(people):
    return ", ".join(p["username"] for p in people)


def _player(db, player_id):
    return db.execute("SELECT id, username, email FROM players WHERE id = ?", (player_id,)).fetchone() \
        if player_id else None


def helpers_changed(db, kind, row, by_id, added, removed):
    """Quem entrou ou saiu dos ajudantes de uma ISO (kind "iso", row de
    catalog_isos) ou de um campeonato (kind "tournament"): cada um é avisado."""
    if not added and not removed:
        return
    by = _player(db, by_id)
    who = by["username"] if by else "A administração do WE Camp"
    if kind == "iso":
        what, link = f"da ISO \"{row['name']}\"", external_url("tournaments.friendlies") + "#minhas-isos"
        can = ("Agora você pode editar o nome, o jogo base e a imagem dessa ISO e enviar um arquivo novo, em "
               "Amistosos > Minhas ISOs:")
    else:
        what, link = f"do campeonato \"{row['name']}\"", external_url("tournaments.manage", slug=row["slug"])
        can = "Agora você pode editar os dados, a imagem e a ISO desse campeonato:"
    messages = [(p["email"], f"{who} adicionou você como ajudante {what}", (
        f"Olá, {p['username']}!\n\n{who} adicionou você como ajudante {what}. {can}\n{link}\n\n"
        "O que um responsável altera é confirmado por outro responsável: você recebe um e-mail com o antes e o "
        "depois de cada alteração para confirmar.\n")) for p in added]
    messages += [(p["email"], f"Você não é mais ajudante {what}", (
        f"Olá, {p['username']}!\n\n{who} tirou você dos ajudantes {what}.\n")) for p in removed]
    _deliver(messages)


def iso_request(db, row):
    """ISO enviada por um jogador: a administração confere e libera."""
    from . import editors
    link = external_url("tournaments_admin.admin_iso_edit", catalog_id=row["id"])
    helpers = editors.helpers(db, "iso", row["id"])
    extra = (f"Imagem: {_image_text(row['image'])}\n" if row["image"] else "") + (
        f"Ajudantes: {_names(helpers)}\n" if helpers else "")
    check = "Confira o nome, o jogo base e a imagem" if row["image"] else "Confira o nome, o jogo base, cadastre a imagem"
    _deliver([(email, f"{row['requester_name']} enviou uma ISO para liberar", (
        f"{row['requester_name']} ({row['requester_email']}) enviou uma ISO para os amistosos:\n\n"
        f"Nome: {row['name']}\nJogo base: {row['game_name']}\nArquivo: {row['original_filename']}\n{extra}\n"
        f"{check} e libere em:\n{link}\n")) for email in admin_emails(db)])


def _iso_people(db, row, *extra_ids):
    """Os responsáveis pela ISO (quem enviou e os ajudantes) e mais quem vier em
    extra_ids (quem fez a alteração, se já não é mais responsável), sem repetir."""
    from . import iso_catalog
    people = {p["id"]: p for p in iso_catalog.responsible(db, row)}
    for player_id in extra_ids:
        player = _player(db, player_id) if player_id and player_id not in people else None
        if player:
            people[player["id"]] = player
    return list(people.values())


def iso_approved(db, row):
    """Avisa os responsáveis pela ISO que ela foi liberada."""
    if not row:
        return
    link = external_url("tournaments.iso_page", catalog_id=row["id"])
    _deliver([(p["email"], f"{'Sua' if p['id'] == row['requested_by'] else 'A'} ISO {row['name']} foi liberada", (
        f"Olá, {p['username']}!\n\nA administração do WE Camp liberou a ISO \"{row['name']}\" "
        f"({row['game_name']}). Ela já aparece para escolher no convite de amistoso e tem a sua página, "
        f"com o link para compartilhar:\n{link}\n")) for p in _iso_people(db, row)])


def iso_rejected(db, row, reason=""):
    """Avisa quem enviou a ISO que ela foi recusada."""
    if not row or not row["requester_email"]:
        return
    why = f"\nMotivo: {reason.strip()[:300]}" if reason and reason.strip() else ""
    _deliver([(row["requester_email"], f"Sua ISO {row['name']} não foi liberada", (
        f"Olá, {row['requester_name']}!\n\nA administração do WE Camp não liberou a ISO \"{row['name']}\"."
        f"{why}\n"))])


def iso_edit_request(db, row, result, editor_id=None):
    """Um responsável alterou a ISO (iso_catalog.request_edit).

    A administração confere - e, se a ISO já estava liberada, aprova ou recusa a
    alteração, que é aprovada sozinha se ninguém responder no prazo. Os outros
    responsáveis recebem o antes e o depois: com a ISO já liberada, o link para
    confirmar (a alteração entra assim que um deles confirma)."""
    from .iso_catalog import auto_approve_at
    link = external_url("tournaments_admin.admin_iso_edit", catalog_id=row["id"])
    editor = _player(db, editor_id) or {"id": row["requested_by"], "username": row["requester_name"],
                                        "email": row["requester_email"]}
    who = f"{editor['username']} ({editor['email']})"
    changes = change_lines(result["changes"])
    others = [p for p in _iso_people(db, row) if p["id"] != editor["id"]]
    if result["mode"] == "direct":
        subject = f"{editor['username']} alterou a ISO {row['name']}, que aguarda liberação"
        text = (f"{who} alterou a ISO \"{row['name']}\", que ainda aguarda a liberação:\n\n{changes}\n\n"
                f"Confira o nome, o jogo base e a imagem e libere em:\n{link}\n")
        messages = [(email, subject, text) for email in admin_emails(db)]
        messages += [(p["email"], f"{editor['username']} alterou a ISO {row['name']}", (
            f"Olá, {p['username']}!\n\n{editor['username']} alterou a ISO \"{row['name']}\", da qual você é um dos "
            f"responsáveis. O que mudou (antes → depois):\n\n{changes}\n\nA ISO ainda aguarda a liberação da "
            "administração do WE Camp, então a alteração já entrou. Veja em Amistosos > Minhas ISOs:\n"
            f"{external_url('tournaments.friendlies')}#minhas-isos\n")) for p in others]
        _deliver(messages)
        return
    deadline = format_local(auto_approve_at(row["rev_submitted_at"]), "%d/%m/%Y às %H:%M")
    subject = f"{editor['username']} alterou a ISO {row['name']}: aprove a alteração"
    also = (f"Os outros responsáveis pela ISO ({_names(others)}) também receberam o pedido: se um deles confirmar, "
            "a alteração entra sem passar por aqui.\n\n" if others else "")
    text = (f"{who} alterou a ISO \"{row['name']}\" ({row['game_name']}), já liberada para os amistosos:\n\n"
            f"{changes}\n\nAté a aprovação, os amistosos continuam com a versão atual. Aprove ou recuse em:\n"
            f"{link}\n\n{also}Sem resposta até {deadline}, a alteração é aprovada automaticamente.\n")
    messages = [(email, subject, text) for email in admin_emails(db)]
    confirm = external_url("tournaments.iso_change", catalog_id=row["id"])
    messages += [(p["email"], f"Confirme a alteração de {editor['username']} na ISO {row['name']}", (
        f"Olá, {p['username']}!\n\n{editor['username']} alterou a ISO \"{row['name']}\" ({row['game_name']}), da qual "
        f"você é um dos responsáveis. O que muda (antes → depois):\n\n{changes}\n\n"
        f"Confira e confirme (ou recuse) a alteração em:\n{confirm}\n\n"
        "Assim que você ou outro responsável confirmar, a alteração entra no lugar da versão atual. Sem confirmação, "
        f"vale a aprovação da administração do WE Camp ou, sem resposta até {deadline}, a automática.\n"))
        for p in others]
    _deliver(messages)


def iso_edit_approved(db, row, auto=False, rev=None):
    """A alteração da ISO entrou: avisa quem a fez e os outros responsáveis (menos
    quem confirmou) e, se foi pelo prazo, a administração. rev: a alteração como
    estava (iso_catalog.revision); sem ela, quem fez foi quem enviou a ISO."""
    if not row:
        return
    link = external_url("tournaments.iso_page", catalog_id=row["id"])
    author_id = rev["requested_by"] if rev is not None else row["requested_by"]
    confirmer_id = rev["confirmed_by"] if rev is not None else None
    confirmer = _player(db, confirmer_id)
    author = _player(db, author_id)
    author_name = author["username"] if author else "um responsável"
    messages = []
    for p in _iso_people(db, row, author_id):
        if p["id"] == confirmer_id:
            continue
        mine = p["id"] == author_id
        whose = "a sua alteração" if mine else f"a alteração de {author_name}"
        if auto:
            how = f"Como ninguém respondeu em 24 h, {whose} na ISO foi aprovada automaticamente"
        elif confirmer:
            how = f"{confirmer['username']} confirmou {whose} na ISO"
        else:
            how = f"A administração do WE Camp aprovou {whose} na ISO"
        subject = (f"Sua alteração na ISO {row['name']} foi aprovada" if mine
                   else f"A alteração de {author_name} na ISO {row['name']} foi aprovada")
        messages.append((p["email"], subject, (
            f"Olá, {p['username']}!\n\n{how}. A ISO \"{row['name']}\" ({row['game_name']}) já está "
            f"atualizada nos amistosos:\n{link}\n")))
    if auto:
        admin_link = external_url("tournaments_admin.admin_iso_edit", catalog_id=row["id"])
        messages += [(email, f"Alteração da ISO {row['name']} aprovada automaticamente", (
            f"A alteração que {author_name if author else 'o jogador'} pediu na ISO \"{row['name']}\" "
            f"({row['game_name']}) ficou 24 h sem resposta e foi aprovada automaticamente.\n\n"
            f"Confira a ISO em:\n{admin_link}\n")) for email in admin_emails(db)]
    _deliver(messages)


def iso_edit_rejected(db, row, revision, reason="", by_id=None):
    """A alteração da ISO foi recusada (a ISO continua como estava): avisa quem a
    fez e os outros responsáveis. by_id: o responsável que recusou; sem ele, foi
    a administração."""
    if not row:
        return
    why = f"\nMotivo: {reason.strip()[:300]}" if reason and reason.strip() else ""
    refuser = _player(db, by_id)
    author_id = revision["requested_by"]
    author = _player(db, author_id)
    author_name = author["username"] if author else "um responsável"
    messages = []
    for p in _iso_people(db, row, author_id):
        if p["id"] == by_id:
            continue
        mine = p["id"] == author_id
        whose = "a alteração que você pediu" if mine else f"a alteração que {author_name} pediu"
        who = f"{refuser['username']} recusou" if refuser else "A administração do WE Camp não aprovou"
        subject = (f"Sua alteração na ISO {row['name']} não foi aprovada" if mine
                   else f"A alteração de {author_name} na ISO {row['name']} não foi aprovada")
        messages.append((p["email"], subject, (
            f"Olá, {p['username']}!\n\n{who} {whose} na ISO "
            f"\"{row['name']}\" (o nome pedido era \"{revision['name']}\"). A ISO continua como estava.{why}\n")))
    _deliver(messages)


# --- Alteração do campeonato esperando confirmação (changes.py) ----------------

def _tournament_people(db, tournament, *extra_ids):
    from . import changes
    people = {p["id"]: p for p in changes.responsible(db, tournament)}
    for player_id in extra_ids:
        player = _player(db, player_id) if player_id and player_id not in people else None
        if player:
            people[player["id"]] = player
    return list(people.values())


def tournament_change_request(db, tournament, change, items, effects=()):
    """Um responsável alterou o campeonato: os outros recebem o antes e o depois
    e o link para confirmar ou recusar (Gerenciar)."""
    author = change["requester_name"] or "Um responsável"
    link = external_url("tournaments.manage", slug=tournament["slug"]) + "#alteracao"
    after = ("Ao confirmar:\n" + "\n".join(f"  - {effect}" for effect in effects)
             + "\n  Quem sai é avisado por e-mail.\n\n") if effects else ""
    _deliver([(p["email"], f"Confirme a alteração de {author} no campeonato {tournament['name']}", (
        f"Olá, {p['username']}!\n\n{author} alterou o campeonato \"{tournament['name']}\", do qual você é um dos "
        "responsáveis. A alteração só entra depois que outro responsável confirmar.\n\n"
        f"O que muda (antes → depois):\n\n{change_lines(items)}\n\n{after}"
        f"Confira e confirme (ou recuse) em:\n{link}\n"))
        for p in _tournament_people(db, tournament) if p["id"] != change["requested_by"]])


def tournament_change_done(db, tournament, change, items, outcome, by_id=None, reason=""):
    """A alteração do campeonato foi confirmada, recusada ou cancelada por quem a
    fez (outcome: "confirmed", "refused", "cancelled"): avisa quem a fez e os
    outros responsáveis, menos quem agiu (by_id; None = a administração)."""
    actor = _player(db, by_id)
    who = actor["username"] if actor else "A administração do WE Camp"
    author = change["requester_name"] or "um responsável"
    did = {"confirmed": "confirmou", "refused": "recusou", "cancelled": "cancelou"}[outcome]
    title = {"confirmed": "confirmada", "refused": "recusada", "cancelled": "cancelada"}[outcome]
    link = external_url("tournaments.show", slug=tournament["slug"], aba="geral")
    why = f"\nMotivo: {reason.strip()[:300]}\n" if reason and reason.strip() else ""
    end = ("O campeonato já está atualizado:" if outcome == "confirmed" else "O campeonato continua como estava:")
    messages = []
    for p in _tournament_people(db, tournament, change["requested_by"]):
        if p["id"] == by_id:
            continue
        whose = "a sua alteração" if p["id"] == change["requested_by"] else f"a alteração de {author}"
        messages.append((p["email"], f"Alteração {title} no campeonato {tournament['name']}", (
            f"Olá, {p['username']}!\n\n{who} {did} {whose} no campeonato \"{tournament['name']}\":\n\n"
            f"{change_lines(items)}\n{why}\n{end}\n{link}\n")))
    _deliver(messages)


# --- Desistência (store.withdraw_running) --------------------------------------

def withdrawal(db, tournament, entry, result):
    """Um inscrito desistiu do campeonato em andamento (result: o que
    store.withdraw_running devolveu). Recebem e-mail:
      - os organizadores (organizador e ajudantes - sem outro além de quem
        desistiu, a administração do WE Camp): o motivo e o que aconteceu com os jogos;
      - os adversários dos jogos que viraram WO: a vitória;
      - o suplente que ficou com a vaga no mata-mata;
      - quem desistiu: a confirmação."""
    who = _entry(db, entry["id"])
    page = external_url("tournaments.show", slug=tournament["slug"])
    reason = "\n".join("  " + line for line in (entry["withdraw_reason"] or "").strip().splitlines())
    lines, wins = [], {}
    for match_id in result["walkovers"]:
        match, home, away, _, link = _match_context(db, tournament, match_id)
        lines.append(f"  WO: {_label(home)} {_score_text(match)} {_label(away)}")
        opponent = away if match["walkover_entry_id"] == home["id"] else home
        wins.setdefault(opponent["id"], (opponent, []))[1].append(
            f"  {_label(home)} {_score_text(match)} {_label(away)}\n  {link}")
    for match_id in result["kept"]:
        match, home, away, _, _ = _match_context(db, tournament, match_id)
        lines.append(f"  Placar reportado mantido: {_label(home)} {_score_text(match)} {_label(away)}")
    substitute = _entry(db, result["substitute"]) if result["substitute"] else None
    if substitute:
        summary = (f"{_who(who)} estava classificado para o mata-mata e ainda não tinha jogado nele: a vaga "
                   f"ficou com o suplente {_label(substitute)}.")
    elif lines:
        summary = "Os jogos que faltavam:\n" + "\n".join(lines)
    else:
        summary = "Não havia jogos pendentes; um confronto de mata-mata que ainda vai ser montado com ele vira WO."
    subject = f"{_who(who)} desistiu do campeonato {tournament['name']}"
    body = (f"{_label(who)} desistiu do campeonato \"{tournament['name']}\".\n\n"
            f"Motivo (para a organização melhorar no próximo campeonato):\n{reason}\n\n{summary}\n\n"
            f"Veja o campeonato:\n{page}\n")
    gone = {person["player_id"] for person in _people(who)}
    people = [p for p in _tournament_people(db, tournament) if p["id"] not in gone]
    messages = [(p["email"], subject, f"Olá, {p['username']}!\n\n{body}") for p in people]
    if not people:
        messages += [(email, f"[Administração] {subject}", f"Olá!\n\n{body}") for email in admin_emails(db)]
    for opponent, games in wins.values():
        messages += [(person["email"], f"Vitória por WO no campeonato {tournament['name']}", (
            f"Olá, {person['username']}!\n\n{_who(who)} desistiu do campeonato \"{tournament['name']}\", "
            "e o jogo de vocês foi registrado como vitória sua por WO (3 x 0):\n\n" + "\n\n".join(games) + "\n"))
            for person in _people(opponent)]
    if substitute:
        messages += [(person["email"], f"Você entrou no mata-mata do campeonato {tournament['name']}!", (
            f"Olá, {person['username']}!\n\n{_who(who)} desistiu do campeonato \"{tournament['name']}\", e "
            "você, o próximo da tabela, ficou com a vaga dele no mata-mata. Boa sorte!\n\n"
            f"Veja os seus jogos em:\n{external_url('tournaments.my_matches')}\n")) for person in _people(substitute)]
    # (Campeonato de duplas: a equipe toda desiste - os dois recebem a confirmação.)
    messages += [(person["email"], f"Você desistiu do campeonato {tournament['name']}", (
        f"Olá, {person['username']}!\n\nRegistramos a "
        f"{'desistência da sua equipe (' + _who(who) + ')' if who['partner_id'] else 'sua desistência'} do campeonato "
        f"\"{tournament['name']}\". "
        "Os organizadores receberam o motivo. Obrigado por contar: isso ajuda a organização a melhorar.\n\n"
        f"{summary}\n\nEsperamos você no próximo campeonato!\n")) for person in _people(who)]
    _deliver(messages)


def returned(db, tournament, result):
    """Quem desistiu voltou ao campeonato (result: o que store.return_to_running
    devolveu). Recebem e-mail todos os outros inscritos que continuam no
    campeonato - com os jogos deles contra quem voltou, que valem de novo -, o
    suplente que devolveu a vaga, quem organiza (se não joga) e quem voltou."""
    who = _entry(db, result["entry"])
    name = tournament["name"]
    page = external_url("tournaments.show", slug=tournament["slug"])
    back = {person["player_id"]: person for person in _people(who)}
    games, all_games = {}, []
    for match_id in result["matches"]:
        match, home, away, label, link = _match_context(db, tournament, match_id)
        line = f"  {label}\n  {link}"
        all_games.append(line)
        for person in _people(away if home["id"] == who["id"] else home):
            games.setdefault(person["player_id"], []).append(line)
    substitute = _entry(db, result["substitute"]) if result["substitute"] else None
    lost_spot = {person["player_id"] for person in _people(substitute)} if substitute else set()
    people = {}
    for entry in store.entries_of(db, tournament["id"]):
        if not entry["withdrawn_at"]:
            people.update((p["player_id"], p) for p in _people(_entry(db, entry["id"])))
    for p in _tournament_people(db, tournament):
        people.setdefault(p["id"], {"player_id": p["id"], "username": p["username"], "email": p["email"]})
    subject = f"{_who(who)} voltou ao campeonato {name}"
    messages = []
    for player_id, person in people.items():
        if player_id in back:
            continue
        text = f"{_label(who)}, que tinha desistido, voltou a participar do campeonato \"{name}\"."
        if player_id in lost_spot:
            text += ("\n\nVocê tinha entrado no mata-mata como suplente, na vaga dele: com a volta, a vaga é dele de "
                     "novo, e você volta a ser suplente.")
        if player_id in games:
            text += ("\n\nO resultado por WO não vale mais. Estes jogos de vocês precisam ser disputados:\n\n"
                     if not substitute else "\n\nEle é de novo o seu adversário no mata-mata:\n\n")
            text += "\n\n".join(games[player_id])
        messages.append((person["email"], subject, f"Olá, {person['username']}!\n\n{text}\n\n"
                                                   f"Veja o campeonato:\n{page}\n"))
    pending = "\n\nSeus jogos por disputar:\n\n" + "\n\n".join(all_games) if all_games else ""
    messages += [(person["email"], f"Você voltou ao campeonato {name}", (
        f"Olá, {person['username']}!\n\nA organização confirmou a sua volta ao campeonato \"{name}\". A desistência "
        f"foi desfeita e as derrotas por WO saíram do seu histórico.{pending}\n\nVeja o campeonato:\n{page}\n"))
        for person in back.values()]
    _deliver(messages)


# --- Central de mensagens (tournament/messages.py) ------------------------------

def match_message(db, tournament, message_id):
    """Convite para a partida, outra data ou confirmação: o adversário recebe o
    e-mail com os jogos do confronto, o período, a mensagem e o link da conversa
    na Central de mensagens, onde ele responde (confirma ou escolhe outra data)."""
    from . import messages
    msg = db.execute("SELECT * FROM tournament_messages WHERE id = ?", (message_id,)).fetchone()
    if msg is None:
        return
    sender = _entry(db, msg["from_entry_id"])
    to = _entry(db, msg["entry_b"] if msg["from_entry_id"] == msg["entry_a"] else msg["entry_a"])
    stage = db.execute("SELECT name FROM tournament_stages WHERE id = ?", (msg["stage_id"],)).fetchone()
    matches = messages.pair_matches(db, msg["stage_id"], msg["entry_a"], msg["entry_b"])
    labels = messages.game_labels(matches)
    games = [m for m in matches if m["status"] != "confirmed"] or matches
    names = {sender["id"]: _label(sender), to["id"]: _label(to)}
    lines = "\n".join(f"  {labels[m['id']]}: {names[m['home_entry_id']]} x {names[m['away_entry_id']]}" for m in games)
    both = f"\n(O convite vale para os {len(games)} jogos.)" if len(games) > 1 else ""
    link = external_url("tournaments.show", slug=tournament["slug"], aba="mensagens") + "#conversa-" + \
        messages.thread_key(msg["stage_id"], msg["entry_a"], msg["entry_b"])
    when = messages.period_text(msg["date_from"], msg["date_to"])
    quote = "\n".join("  " + line for line in msg["body"].splitlines())
    said = f"\n\nMensagem de {_who(sender)}:\n{quote}" if msg["body"] else ""
    where = f"do campeonato \"{tournament['name']}\" ({stage['name']})"
    if msg["kind"] == "accept":
        subject = f"{_who(sender)} confirmou a partida no campeonato {tournament['name']}"
        text = (f"{_who(sender)} confirmou o seu convite para a partida {where}:\n{lines}\n\n"
                f"Quando: {when}{said}\n\nVeja a conversa em:\n{link}\n")
    else:
        previous = db.execute("SELECT from_entry_id FROM tournament_messages WHERE tournament_id = ? AND stage_id = ? "
                              "AND entry_a = ? AND entry_b = ? AND id < ? ORDER BY id DESC LIMIT 1",
                              (tournament["id"], msg["stage_id"], msg["entry_a"], msg["entry_b"], msg["id"])).fetchone()
        if previous and previous["from_entry_id"] == to["id"]:
            subject = f"{_who(sender)} propôs outra data para a partida no campeonato {tournament['name']}"
            intro = f"{_who(sender)} respondeu o seu convite com outra data para a partida {where}:"
        else:
            subject = f"{_who(sender)} chamou você para a partida no campeonato {tournament['name']}"
            intro = f"{_who(sender)} chamou você para a partida {where}:"
        text = (f"{intro}\n{lines}{both}\n\nQuando: {when}{said}\n\n"
                "Acesse o site para responder, confirmando a partida ou escolhendo uma nova data:\n"
                f"{link}\n")
    _deliver([(person["email"], subject, f"Olá, {person['username']}!\n\n{text}") for person in _people(to)])
