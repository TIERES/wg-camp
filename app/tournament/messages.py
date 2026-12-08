"""Central de mensagens do campeonato (aba Mensagens): os convites para a
partida entre os dois jogadores de um confronto e as respostas.

Um confronto (a conversa) é a dupla de inscrições numa fase: o convite vale
para todos os jogos ainda sem resultado confirmado entre os dois nela - a ida e
a volta, e o desempate, quando houver.

  - Convidar (kind 'invite'): período opcional (de/até), nunca antes de hoje
    nem depois do fim provável do campeonato (tournaments.ends_on), e a
    mensagem, de TEXT_MIN a TEXT_MAX caracteres. O adversário recebe e-mail
    (notify.match_message). Quem convidou só manda outro convite RESEND_HOURS
    depois do último, ou antes, quando o adversário responder (convite ou
    confirmação depois do seu). Responder com outra data é convidar também.
  - Confirmar (kind 'accept'): o convite mais recente, do adversário, ainda sem
    resposta; mensagem opcional. Quem convidou recebe e-mail.
  - Quem vê: os dois jogadores do confronto. O organizador e a administração
    veem todas as conversas e o resumo por jogador (quem está tentando jogar).
"""
from datetime import date, datetime, timedelta, timezone

from ..db import now
from ..timeutil import LOCAL_TZ, format_local
from .store import TournamentError

TEXT_MIN, TEXT_MAX = 10, 500
RESEND_HOURS = 24


def pair(a, b):
    return (a, b) if a < b else (b, a)


def thread_key(stage_id, a, b):
    lo, hi = pair(a, b)
    return f"{stage_id}-{lo}-{hi}"


def today():
    return datetime.now(LOCAL_TZ).date()


def date_bounds(tournament, at=None):
    """(primeiro, último) dia que o convite aceita, em AAAA-MM-DD: hoje e o fim
    provável do campeonato (None = sem fim informado). Com o fim já passado,
    (None, None): o convite sai sem datas."""
    first = (at or today()).isoformat()
    last = tournament["ends_on"] or None
    if last and last < first:
        return None, None
    return first, last


def _br(value):
    return f"{value[8:10]}/{value[5:7]}/{value[:4]}"


def period_text(date_from, date_to):
    """O período do convite por extenso: "de 03/12/2026 a 05/12/2026", "a partir de ...", "até ..."."""
    if date_from and date_to:
        return f"no dia {_br(date_from)}" if date_from == date_to else f"de {_br(date_from)} a {_br(date_to)}"
    if date_from:
        return f"a partir de {_br(date_from)}"
    if date_to:
        return f"até {_br(date_to)}"
    return "sem data definida"


def _parse_day(value, label):
    value = (value or "").strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise TournamentError(f"Data {label} inválida.")


def check_dates(tournament, date_from, date_to, at=None):
    """As datas do convite (AAAA-MM-DD ou vazias), já conferidas: devolve (de, até)."""
    date_from, date_to = _parse_day(date_from, "inicial"), _parse_day(date_to, "final")
    if not date_from and not date_to:
        return None, None
    first, last = date_bounds(tournament, at)
    if first is None:
        raise TournamentError("O fim provável do campeonato já passou: envie o convite sem datas e combine pela "
                              "mensagem.")
    for value in (date_from, date_to):
        if value and value < first:
            raise TournamentError("A data do convite não pode ser antes de hoje.")
        if value and last and value > last:
            raise TournamentError(f"A data do convite não pode ser depois do fim do campeonato ({_br(last)}).")
    if date_from and date_to and date_to < date_from:
        raise TournamentError("A data final não pode ser antes da inicial.")
    return date_from, date_to


def check_text(text, required=True):
    text = (text or "").strip()
    if required and len(text) < TEXT_MIN:
        raise TournamentError(f"Escreva a mensagem com pelo menos {TEXT_MIN} caracteres.")
    if len(text) > TEXT_MAX:
        raise TournamentError(f"A mensagem pode ter no máximo {TEXT_MAX} caracteres.")
    return text


def _hours_after(value, hours):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (stamp + timedelta(hours=hours)).isoformat()


# --- Conversas ------------------------------------------------------------------

def game_labels(matches):
    """{jogo: "Ida"/"Volta"/"Rodada N"/"Jogo único"/"Desempate"} dos jogos de um confronto."""
    regular = [m for m in matches if not m["decider"]]
    labels = {}
    for index, match in enumerate(regular):
        if len(regular) == 2:
            labels[match["id"]] = "Ida" if index == 0 else "Volta"
        elif match["tie_id"]:
            labels[match["id"]] = "Jogo único"
        else:
            labels[match["id"]] = f"Rodada {match['round']}"
    for match in matches:
        if match["decider"]:
            labels[match["id"]] = "Desempate por pênaltis" if match["decider"] == "pk" else "Desempate"
    return labels


def _thread(tournament, stage, a, b, matches, messages, entries, me=None, at=None):
    """O estado da conversa do confronto (a, b) na fase. me: a inscrição de quem vê
    (None = organizador/administração, que só lê)."""
    a, b = pair(a, b)
    open_ = [m for m in matches if m["status"] != "confirmed"]
    gone = any(entries.get(e) is None or entries[e]["withdrawn_at"] for e in (a, b))
    active = bool(open_) and not gone and tournament["status"] == "running" and stage["status"] == "running"
    invites = [m for m in messages if m["kind"] == "invite"]
    proposal = invites[-1] if invites else None
    answer = next((m for m in messages if proposal and m["kind"] == "accept" and m["id"] > proposal["id"]), None)
    status = "none" if proposal is None else "accepted" if answer else "pending"
    mine = me if me in (a, b) else None
    other = (b if mine == a else a) if mine else None
    can_invite = can_accept = False
    invite_after = None
    if mine and active:
        last_mine = next((m for m in reversed(invites) if m["from_entry_id"] == mine), None)
        answered = last_mine is not None and any(m["from_entry_id"] == other and m["id"] > last_mine["id"]
                                                 for m in messages)
        if last_mine is None or answered:
            can_invite = True
        else:
            invite_after = _hours_after(last_mine["created_at"], RESEND_HOURS)
            can_invite = (at or now()) >= invite_after
            if can_invite:
                invite_after = None
        can_accept = status == "pending" and proposal["from_entry_id"] == other
    # Quem precisa responder o convite mais recente (o destinatário dele).
    waiting_for = (b if proposal["from_entry_id"] == a else a) if status == "pending" else None
    return {"key": thread_key(stage["id"], a, b), "stage": stage, "a": a, "b": b, "matches": matches,
            "open": open_, "labels": game_labels(matches), "messages": messages, "proposal": proposal,
            "answer": answer, "status": status, "active": active, "me": mine, "other": other,
            "names": {e: entries[e]["username"] if entries.get(e) else "?" for e in (a, b)},
            "can_invite": can_invite, "invite_after": invite_after,
            "can_accept": can_accept, "waiting_me": can_accept, "waiting_for": waiting_for,
            "last_at": messages[-1]["created_at"] if messages else None,
            "replying": bool(mine and proposal and proposal["from_entry_id"] == other)}


def _messages(db, tournament_id, stage_id=None, a=None, b=None):
    # (Campeonato de duplas e dupla do grupo: a mensagem é da equipe - "A & B".)
    sql = (f"SELECT m.*, {_TEAM_NICK} AS username, p.id AS player_id FROM tournament_messages m "
           f"JOIN tournament_entries e ON e.id = m.from_entry_id {_TEAM_JOINS} "
           "WHERE m.tournament_id = ?")
    args = [tournament_id]
    if stage_id is not None:
        sql += " AND m.stage_id = ? AND m.entry_a = ? AND m.entry_b = ?"
        args += [stage_id, *pair(a, b)]
    return db.execute(sql + " ORDER BY m.id", args).fetchall()


# O nick da equipe ("A & B"): o parceiro da dupla ou, no mata-mata da dupla do grupo, o 2º (que
# aponta para a inscrição - as conversas dos grupos já estão fechadas quando a dupla se forma).
_TEAM_JOINS = ("JOIN players p ON p.id = e.player_id LEFT JOIN players pp ON pp.id = e.partner_id "
               "LEFT JOIN tournament_entries pe ON pe.pair_entry_id = e.id LEFT JOIN players mp ON mp.id = pe.player_id")
_TEAM_NICK = ("CASE WHEN COALESCE(pp.username, mp.username) IS NULL THEN p.username "
              "ELSE p.username || ' & ' || COALESCE(pp.username, mp.username) END")


def _entries(db, tournament_id):
    return {row["id"]: row for row in db.execute(
        f"SELECT e.id, e.player_id, e.partner_id, e.withdrawn_at, {_TEAM_NICK} AS username FROM tournament_entries e "
        f"{_TEAM_JOINS} WHERE e.tournament_id = ?", (tournament_id,))}


def pair_matches(db, stage_id, a, b):
    lo, hi = pair(a, b)
    return db.execute(
        "SELECT * FROM tournament_matches WHERE stage_id = ? AND ((home_entry_id = ? AND away_entry_id = ?) "
        "OR (home_entry_id = ? AND away_entry_id = ?)) ORDER BY round, leg, id", (stage_id, lo, hi, hi, lo)).fetchall()


def thread_for_match(db, tournament, match, me=None, at=None):
    """A conversa do confronto do jogo (a ida e a volta ficam na mesma)."""
    stage = db.execute("SELECT * FROM tournament_stages WHERE id = ?", (match["stage_id"],)).fetchone()
    a, b = match["home_entry_id"], match["away_entry_id"]
    return _thread(tournament, stage, a, b, pair_matches(db, stage["id"], a, b),
                   _messages(db, tournament["id"], stage["id"], a, b), _entries(db, tournament["id"]), me, at)


def threads(db, tournament, me=None, everyone=False, at=None, with_empty=False):
    """As conversas da Central de mensagens: só as que têm mensagem, dos confrontos
    com jogo ainda sem resultado confirmado (os já jogados saem). Para o jogador
    (me), as dele; everyone (o organizador e a administração), todas. with_empty
    (Seus jogos pendentes): também os confrontos dele ainda sem mensagem, na fase em
    andamento. Primeiro as que esperam a resposta de quem vê, depois a mais recente."""
    stages = {row["id"]: row for row in db.execute("SELECT * FROM tournament_stages WHERE tournament_id = ?",
                                                    (tournament["id"],))}
    entries = _entries(db, tournament["id"])
    by_pair = {}
    for match in db.execute(
            "SELECT m.* FROM tournament_matches m JOIN tournament_stages s ON s.id = m.stage_id "
            "WHERE s.tournament_id = ? ORDER BY s.seq, m.round, m.leg, m.id", (tournament["id"],)):
        by_pair.setdefault((match["stage_id"], *pair(match["home_entry_id"], match["away_entry_id"])), []).append(match)
    talks = {}
    for message in _messages(db, tournament["id"]):
        talks.setdefault((message["stage_id"], message["entry_a"], message["entry_b"]), []).append(message)
    keys = []
    for key, matches in by_pair.items():
        stage_id, a, b = key
        # Confronto já jogado (todos os jogos confirmados): sai da Central.
        if not any(m["status"] != "confirmed" for m in matches):
            continue
        if key in talks:
            if everyone or me in (a, b):
                keys.append(key)
        elif with_empty and me in (a, b) and stages[stage_id]["status"] == "running":
            keys.append(key)
    result = [_thread(tournament, stages[s], a, b, by_pair[(s, a, b)], talks.get((s, a, b), []), entries, me, at)
              for s, a, b in keys]
    # (Ordenações estáveis: a última manda.) As sem mensagem ficam por último, na ordem dos jogos.
    result.sort(key=lambda th: th["last_at"] or "", reverse=True)
    result.sort(key=lambda th: not th["waiting_me"])
    return result


def pending_threads(db, tournament, me, at=None):
    """"Seus jogos pendentes": os confrontos dele com jogo sem resultado confirmado na
    fase em andamento, na ordem dos jogos (o convite só quando th["active"]: sem
    ninguém que desistiu do campeonato)."""
    found = [th for th in threads(db, tournament, me, at=at, with_empty=True)
             if th["open"] and th["stage"]["status"] == "running"]
    found.sort(key=lambda th: (th["stage"]["seq"], th["open"][0]["round"], th["open"][0]["leg"], th["open"][0]["id"]))
    return found


def waiting_count(db, tournament, me):
    """Conversas com um convite do adversário esperando a resposta dele (o número da aba Mensagens)."""
    return sum(1 for th in threads(db, tournament, me) if th["waiting_me"])


def summary(db, tournament, at=None):
    """Quem está tentando jogar (organizador): por inscrito, os jogos ainda sem
    resultado na fase em andamento, os convites enviados, as confirmações, os
    convites recebidos ainda sem resposta dele e o último contato. Só quem ainda
    tem jogo ou já usou os convites (os eliminados sem conversa ficam de fora)."""
    entries = _entries(db, tournament["id"])
    rows = {e: {"entry_id": e, "username": row["username"], "withdrawn": bool(row["withdrawn_at"]), "open": 0,
                "sent": 0, "accepted": 0, "unanswered": 0, "last_at": None} for e, row in entries.items()}
    for row in db.execute(
            "SELECT m.home_entry_id, m.away_entry_id FROM tournament_matches m JOIN tournament_stages s "
            "ON s.id = m.stage_id WHERE s.tournament_id = ? AND s.status = 'running' AND m.status != 'confirmed'",
            (tournament["id"],)):
        for entry in (row["home_entry_id"], row["away_entry_id"]):
            if entry in rows:
                rows[entry]["open"] += 1
    for message in _messages(db, tournament["id"]):
        row = rows.get(message["from_entry_id"])
        if row:
            row["sent" if message["kind"] == "invite" else "accepted"] += 1
            row["last_at"] = max(row["last_at"] or "", message["created_at"])
    for th in threads(db, tournament, everyone=True, at=at):
        if th["status"] == "pending" and th["active"] and th["waiting_for"] in rows:
            rows[th["waiting_for"]]["unanswered"] += 1
    return sorted((r for r in rows.values() if r["open"] or r["sent"] or r["accepted"] or r["unanswered"]),
                  key=lambda r: r["username"].casefold())


# --- Ações dos jogadores ----------------------------------------------------------

def _my_thread(db, tournament, match_id, entry, at=None):
    match = db.execute(
        "SELECT m.* FROM tournament_matches m JOIN tournament_stages s ON s.id = m.stage_id "
        "WHERE m.id = ? AND s.tournament_id = ?", (match_id, tournament["id"])).fetchone()
    if match is None:
        raise TournamentError("Jogo não encontrado.")
    if entry is None or entry["withdrawn_at"] or entry["id"] not in (match["home_entry_id"], match["away_entry_id"]):
        raise TournamentError("Só os jogadores deste jogo podem combinar a partida.")
    th = thread_for_match(db, tournament, match, entry["id"], at)
    if not th["active"]:
        raise TournamentError("Este confronto não tem mais jogos a combinar.")
    return th


def invite(db, tournament, match_id, entry, date_from=None, date_to=None, text="", at=None):
    """Convite para a partida (ou outra data, respondendo o do adversário); devolve o id da mensagem."""
    th = _my_thread(db, tournament, match_id, entry, at)
    if not th["can_invite"]:
        raise TournamentError(
            f"Você já convidou {th['names'][th['other']]}: o próximo convite fica liberado em "
            f"{format_local(th['invite_after'], '%d/%m/%Y às %H:%M')}, ou antes, se ele responder.")
    text = check_text(text)
    date_from, date_to = check_dates(tournament, date_from, date_to, (datetime.fromisoformat(at).astimezone(
        LOCAL_TZ).date() if at else None))
    return _insert(db, tournament, th, entry["id"], "invite", date_from, date_to, text, at)


def accept(db, tournament, match_id, entry, text="", at=None):
    """Confirma o convite mais recente do adversário; devolve o id da mensagem."""
    th = _my_thread(db, tournament, match_id, entry, at)
    if not th["can_accept"]:
        raise TournamentError("Não há convite do adversário esperando a sua confirmação.")
    proposal = th["proposal"]
    return _insert(db, tournament, th, entry["id"], "accept", proposal["date_from"], proposal["date_to"],
                   check_text(text, required=False), at)


def _insert(db, tournament, th, from_entry, kind, date_from, date_to, text, at):
    return db.execute(
        "INSERT INTO tournament_messages (tournament_id, stage_id, entry_a, entry_b, from_entry_id, kind, "
        "date_from, date_to, body, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (tournament["id"], th["stage"]["id"], th["a"], th["b"], from_entry, kind, date_from, date_to, text,
         at or now())).lastrowid
