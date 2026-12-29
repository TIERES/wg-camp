"""Torneios no banco: inscrição, início, resultados, avanço de fase,
encerramento com prêmio e cancelamento com reembolso.

Recebe a conexão sqlite3 (com row_factory = Row) e não faz commit - a view
faz commit no fim, ou rollback se vier TournamentError / InsufficientFunds.
"""
import json
import random
import secrets

from ..db import now
from ..wallet import ensure_wallet, format_cents, post, setting
from . import engine, formats
from .teams import find_by_name, plain_name


class TournamentError(Exception):
    pass


def settings_of(row):
    try:
        return json.loads(row["settings_json"] or "{}")
    except ValueError:
        return {}


def get_tournament(db, tournament_id):
    return db.execute("SELECT * FROM tournaments WHERE id = ?", (tournament_id,)).fetchone()


def entries_of(db, tournament_id):
    return db.execute(
        "SELECT e.*, p.username, pp.username AS partner_username FROM tournament_entries e "
        "JOIN players p ON p.id = e.player_id LEFT JOIN players pp ON pp.id = e.partner_id "
        "WHERE e.tournament_id = ? ORDER BY e.id", (tournament_id,)).fetchall()


# --- Campeonato de duplas -----------------------------------------------------
#
# Com tournaments.doubles, cada inscrição é uma equipe: player_id (quem a criou)
# e partner_id (o 2º jogador, que entrou escolhendo a equipe - enroll com
# join_entry_id). A tabela, a chave e os jogos continuam por inscrição; o que é
# de cada jogador vale para os dois: a inscrição W$ (cada um paga a sua -
# fee_ref e partner_fee_ref), o W$ e o XP de cada jogo, o V/E/D. O prêmio da
# colocação (e o do artilheiro/assistência) é dividido entre os dois
# (_post_to_entry). O campeonato só começa com todas as equipes completas, e a
# partida do Ao vivo só vale com os dois de cada equipe no lado certo (live.py).

DOUBLES_JOIN = " & "


def is_doubles(tournament):
    return bool(tournament["doubles"]) if tournament is not None and "doubles" in tournament.keys() else False


def entry_players(entry):
    """Os jogadores da inscrição: [player_id] ou, na equipe completa, [player_id, partner_id]."""
    ids = [entry["player_id"]]
    if "partner_id" in entry.keys() and entry["partner_id"]:
        ids.append(entry["partner_id"])
    return ids


def entry_of(db, tournament_id, player_id):
    """A inscrição em que o jogador está (como quem criou a equipe ou como parceiro), ou None."""
    return db.execute("SELECT * FROM tournament_entries WHERE tournament_id = ? AND (player_id = ? OR partner_id = ?)",
                      (tournament_id, player_id, player_id)).fetchone()


def players_label(username, partner_username=None):
    """"A" ou, na equipe de dupla completa, "A & B"."""
    return f"{username}{DOUBLES_JOIN}{partner_username}" if partner_username else username


def team_label(entry):
    """Uma equipe de entries_of/open_teams para as mensagens: "Time (A & B)", "Time (A)" ou "A"."""
    keys = entry.keys()
    players = players_label(entry["username"], entry["partner_username"] if "partner_username" in keys else None)
    return f"{entry['team_name']} ({players})" if entry["team_name"] else players


def incomplete_teams(db, tournament):
    """Campeonato de duplas: as equipes que ainda não têm o 2º jogador (o início espera por elas)."""
    if not is_doubles(tournament):
        return []
    return [entry for entry in entries_of(db, tournament["id"]) if not entry["partner_id"]]


# Uma linha por jogador de cada inscrição (entry_id, tournament_id, player_id): os dois da dupla.
ENTRY_PLAYERS_SQL = ("SELECT id AS entry_id, tournament_id, player_id FROM tournament_entries "
                     "UNION ALL SELECT id, tournament_id, partner_id FROM tournament_entries WHERE partner_id IS NOT NULL")


def entry_usernames(db, entry_id):
    """(username, username do parceiro ou None) da inscrição."""
    row = db.execute("SELECT p.username, pp.username AS partner_username FROM tournament_entries e "
                     "JOIN players p ON p.id = e.player_id LEFT JOIN players pp ON pp.id = e.partner_id "
                     "WHERE e.id = ?", (entry_id,)).fetchone()
    return (row["username"], row["partner_username"]) if row else (None, None)


def _post_to_entry(db, entry, amount, kind, ref_key, **kwargs):
    """Paga `amount` à inscrição: inteiro a quem a criou ou, na equipe de dupla
    completa, metade para cada um (a sobra de um centavo fica com quem criou;
    a parte do parceiro tem a chave ref_key + ":dupla")."""
    if not entry["partner_id"]:
        return post(db, entry["player_id"], amount, kind, ref_key, **kwargs)
    partner = amount // 2
    post(db, entry["player_id"], amount - partner, kind, ref_key, **kwargs)
    if partner:
        ensure_wallet(db, entry["partner_id"])
        post(db, entry["partner_id"], partner, kind, ref_key + ":dupla", **kwargs)
    return True


# --- Dupla do grupo no mata-mata (Fase em duplas só no Mata-mata) -------------
#
# Com grupos e a Fase em duplas marcada só no Mata-mata (settings_json ko_pairs),
# a fase de grupos é individual e, ao gerar o mata-mata (advance), o 1º e o 2º de
# cada grupo viram a dupla do grupo: a inscrição do 2º aponta para a do 1º
# (tournament_entries.pair_entry_id), que é a da dupla nos confrontos e jogos do
# mata-mata. Cada jogo do mata-mata guarda o 2º jogador de cada lado
# (tournament_matches.home_mate_id/away_mate_id - _new_match): com ele o jogo é
# 2 x 2 no Ao vivo (live.py), o W$/XP/V-E-D vale para os dois (_pay_match, xp.py,
# stats.py) e o 2º jogador age no jogo como o 1º (play_entry, reports.player_entry).
# A dupla escolhe o time a cada partida (picks_team), como no "um time diferente a
# cada rodada". O prêmio da colocação é dividido entre os dois e os dois ganham a
# colocação (finish). Quem desiste no mata-mata leva a dupla junto (withdraw_running).

def has_ko_pairs(tournament):
    """O mata-mata é da dupla do grupo (Fase em duplas só no Mata-mata)?"""
    return (tournament["format"] in formats.GROUPED and not is_doubles(tournament)
            and bool(settings_of(tournament).get("ko_pairs")))


def pair_mates(db, tournament_id):
    """{inscrição da dupla (a do 1º do grupo): a linha da inscrição do 2º, com o username}."""
    return {row["pair_entry_id"]: row for row in db.execute(
        "SELECT e.*, p.username FROM tournament_entries e JOIN players p ON p.id = e.player_id "
        "WHERE e.tournament_id = ? AND e.pair_entry_id IS NOT NULL", (tournament_id,))}


def play_entry(db, entry):
    """A inscrição com que o jogador joga agora: no mata-mata da dupla do grupo, o
    2º joga pela inscrição do 1º (pair_entry_id); nos outros casos, a dele."""
    if entry is not None and "pair_entry_id" in entry.keys() and entry["pair_entry_id"]:
        return db.execute("SELECT * FROM tournament_entries WHERE id = ?", (entry["pair_entry_id"],)).fetchone()
    return entry


def _mate_of(db, entry_id):
    """O 2º jogador da dupla do grupo cuja inscrição (a do 1º) é entry_id, ou None."""
    row = db.execute("SELECT player_id FROM tournament_entries WHERE pair_entry_id = ?", (entry_id,)).fetchone()
    return row[0] if row else None


def side_players(db, match, side):
    """Os jogadores de um lado do jogo (side 'home'/'away'): os da inscrição (os
    dois da equipe, no campeonato de duplas) e o 2º da dupla do grupo."""
    entry = db.execute("SELECT * FROM tournament_entries WHERE id = ?", (match[side + "_entry_id"],)).fetchone()
    ids = entry_players(entry) if entry is not None else []
    mate = match[side + "_mate_id"] if side + "_mate_id" in match.keys() else None
    if mate and mate not in ids:
        ids.append(mate)
    return ids


def has_mates(match):
    """Jogo do mata-mata da dupla do grupo (com o 2º jogador de um dos lados)?"""
    keys = match.keys()
    return bool(("home_mate_id" in keys and match["home_mate_id"]) or ("away_mate_id" in keys and match["away_mate_id"]))


def picks_team(tournament, match=None):
    """O time do jogo é escolhido a cada partida (e não é o da inscrição)? No "um
    time diferente a cada rodada" e nos jogos da dupla do grupo."""
    return tournament["team_mode"] == "round" or (match is not None and has_mates(match))


def stages_of(db, tournament_id):
    return db.execute("SELECT * FROM tournament_stages WHERE tournament_id = ? ORDER BY seq",
                      (tournament_id,)).fetchall()


def prize_pool(db, tournament_id):
    row = db.execute("SELECT COALESCE(-SUM(amount_cents), 0) FROM wallet_entries "
                     "WHERE tournament_id = ? AND kind IN ('inscricao', 'reembolso')", (tournament_id,)).fetchone()
    return row[0]


def scorer_bonus(db, tournament_id):
    """O bônus da Premiação para artilheiro e assistência acumulado nos jogos confirmados."""
    row = db.execute("SELECT COALESCE(SUM(m.bonus_cents), 0) FROM tournament_matches m "
                     "JOIN tournament_stages s ON s.id = m.stage_id WHERE s.tournament_id = ? "
                     "AND m.status = 'confirmed'", (tournament_id,)).fetchone()
    return row[0]


# --- Inscrição ----------------------------------------------------------------

def available_teams(db, tournament_id):
    """Times da lista do torneio que ainda não têm dono."""
    return db.execute(
        "SELECT t.* FROM tournament_teams tt JOIN teams t ON t.id = tt.team_id WHERE tt.tournament_id = ? "
        "AND t.id NOT IN (SELECT team_id FROM tournament_entries WHERE tournament_id = ? AND team_id IS NOT NULL) "
        "ORDER BY t.name COLLATE NOCASE", (tournament_id, tournament_id)).fetchall()


def _entry_team(db, tournament, team_name, team_id):
    """(team_id, team_name) da inscrição conforme o modo de times do torneio."""
    mode = tournament["team_mode"]
    if mode in ("draw", "round"):
        return None, ""  # sorteado em start() / escolhido no jogo, a cada partida (set_match_teams)
    if mode == "free":
        name = " ".join((team_name or "").split())
        if len(name) < 2:
            raise TournamentError("Informe o nome do seu time (pelo menos 2 letras).")
        # Nome de um time da base vira esse time (nome oficial e escudo).
        team = find_by_name(db, name)
        name = team["name"] if team is not None else name[:40]
        taken = db.execute("SELECT team_name, team_id FROM tournament_entries WHERE tournament_id = ?",
                           (tournament["id"],)).fetchall()
        if any((team is not None and row["team_id"] == team["id"]) or plain_name(row["team_name"]) == plain_name(name)
               for row in taken):
            raise TournamentError(f"Já existe um time chamado {name} neste campeonato. Escolha outro nome.")
        return (team["id"] if team is not None else None), name
    team = next((t for t in available_teams(db, tournament["id"]) if t["id"] == team_id), None)
    if team is None:
        raise TournamentError("Escolha um time da lista (ele pode ter acabado de ser escolhido por outro jogador).")
    return team["id"], team["name"]


# --- Times dos inscritos pelo organizador (Gerenciar > Participantes) ---------
#
# Antes do início, o organizador arrasta os times para os inscritos e troca os
# times entre eles. Nos modos com lista (choose/draw) os times vêm da lista do
# campeonato; no livre, ele só troca os times que os inscritos já têm. No
# sorteio, quem já tem time fica com ele e só os outros são sorteados (start).

def assign_teams(db, tournament, tokens, editor_id=None):
    """tokens: {inscrição: "" (sem time) | "t<id>" (um time da lista) | "e<id>"
    (o time que essa inscrição tem agora)}; as inscrições fora de tokens ficam
    como estão. Devolve os avisos [(player_id, assunto, texto)] a quem teve o
    time mudado (menos quem editou), para os e-mails (notify.entry_notices)."""
    if tournament["status"] != "registration":
        raise TournamentError("O campeonato já começou: os times não mudam mais.")
    mode = tournament["team_mode"]
    if mode == "round":
        raise TournamentError("Neste campeonato cada jogador escolhe o time no próprio jogo, a cada partida.")
    entries = {entry["id"]: entry for entry in entries_of(db, tournament["id"])}
    listed = {team["id"]: team for team in db.execute(
        "SELECT t.* FROM tournament_teams tt JOIN teams t ON t.id = tt.team_id WHERE tt.tournament_id = ?",
        (tournament["id"],))}
    current = {entry_id: (entry["team_id"], entry["team_name"]) for entry_id, entry in entries.items()}
    new = dict(current)
    for entry_id, token in tokens.items():
        if entry_id not in entries:
            continue
        token = (token or "").strip()
        if not token:
            new[entry_id] = (None, "")
        elif token[0] == "e" and token[1:].isdigit() and int(token[1:]) in entries:
            new[entry_id] = current[int(token[1:])]
        elif token[0] == "t" and token[1:].isdigit() and mode != "free" and int(token[1:]) in listed:
            team = listed[int(token[1:])]
            new[entry_id] = (team["id"], team["name"])
        else:
            raise TournamentError("Esse time não está na lista deste campeonato.")
    seen = set()
    for team_id, name in new.values():
        if not name:
            continue
        if plain_name(name) in seen:
            raise TournamentError(f"O time {name} ficou com dois inscritos: cada time só pode ter um dono.")
        seen.add(plain_name(name))
    changed = [entry_id for entry_id in entries if new[entry_id] != current[entry_id]]
    # Primeiro todos sem time, depois os novos: a troca entre dois não esbarra no time único.
    for entry_id in changed:
        db.execute("UPDATE tournament_entries SET team_id = NULL, team_name = '' WHERE id = ?", (entry_id,))
    for entry_id in changed:
        db.execute("UPDATE tournament_entries SET team_id = ?, team_name = ? WHERE id = ?", (*new[entry_id], entry_id))
    title, notices = tournament["name"], []
    for entry_id in changed:
        entry, before, after = entries[entry_id], current[entry_id][1], new[entry_id][1]
        if after and before:
            subject, text = (f"seu time agora é {after}",
                             f'O organizador trocou o seu time no campeonato "{title}": era {before} e agora é {after}.')
        elif after:
            subject, text = f"seu time é {after}", f'O organizador definiu o seu time no campeonato "{title}": {after}.'
        else:
            subject = "escolha o seu time" if mode != "draw" else "os times serão sorteados"
            text = f'O organizador tirou o seu time ({before}) no campeonato "{title}". ' + (
                "O seu time será sorteado no início." if mode == "draw" else
                "A sua inscrição continua: escolha o seu time na página do campeonato.")
        # (Na dupla, os dois jogadores da equipe.)
        notices += [(player_id, f"{title}: {subject}", text) for player_id in entry_players(entry)
                    if player_id != editor_id]
    return notices


def match_team(db, name):
    """(nome, team_id) do time informado para um jogo (campeonato com um time
    diferente a cada rodada): o nome de um time da base (ignorando acentos e
    maiúsculas) vira esse time - nome oficial e escudo -; sem nome, ('', None)."""
    name = " ".join((name or "").split())[:40]
    if not name:
        return "", None
    team = find_by_name(db, name)
    return (team["name"], team["id"]) if team is not None else (name, None)


def set_match_teams(db, tournament, match_id, home=None, away=None):
    """O time que cada um usou no jogo, no campeonato com um time diferente a
    cada rodada e nos jogos da dupla do grupo (picks_team; nos outros o time é o
    da inscrição): home/away = (nome, team_id) - ('', None) tira -, None mantém
    o que está."""
    match = db.execute("SELECT * FROM tournament_matches WHERE id = ?", (match_id,)).fetchone()
    if match is None or not picks_team(tournament, match):
        return
    for side, team in (("home", home), ("away", away)):
        if team is not None:
            db.execute(f"UPDATE tournament_matches SET {side}_team_name = ?, {side}_team_id = ? WHERE id = ?",
                       (team[0], team[1], match_id))


def are_friends(db, a, b):
    return db.execute("SELECT 1 FROM friendships WHERE status = 'accepted' AND ((requester_id = ? AND addressee_id = ?) "
                      "OR (requester_id = ? AND addressee_id = ?))", (a, b, b, a)).fetchone() is not None


# --- Quem se inscreve ---------------------------------------------------------
#
# Público (qualquer um), Somente amigos (os amigos de quem criou) ou Somente
# convidados (quem o organizador convidou, da lista de amigos dele -
# tournament_invites). Nas colunas: friends_only = 1 nos dois privados (as regras
# de campeonato privado valem para os dois: fora das listas, o aviso pelo link) e
# invite_only = 1 só no Somente convidados.
ACCESS_MODES = {"public": "Público", "friends": "Somente amigos", "invited": "Somente convidados"}


def access_of(tournament):
    """'public', 'friends' ou 'invited' (o campeonato ou os dados do formulário validado)."""
    if "invite_only" in tournament.keys() and tournament["invite_only"]:
        return "invited"
    return "friends" if tournament["friends_only"] else "public"


def access_values(access):
    """As colunas (friends_only, invite_only) de um modo de ACCESS_MODES."""
    if access not in ACCESS_MODES:
        raise TournamentError("Escolha quem pode se inscrever.")
    return {"friends_only": 0 if access == "public" else 1, "invite_only": 1 if access == "invited" else 0}


def is_invited(db, tournament_id, player_id):
    """Recebeu convite para o campeonato (esperando ou recusado: quem recusou ainda pode mudar de ideia)."""
    return db.execute("SELECT 1 FROM tournament_invites WHERE tournament_id = ? AND player_id = ?",
                      (tournament_id, player_id)).fetchone() is not None


def private_member(db, tournament, player_id):
    """Quem vê um campeonato privado (além de quem gerencia e dos ajudantes): quem
    criou, os inscritos e os amigos de quem criou (Somente amigos) ou os convidados
    (Somente convidados)."""
    if not player_id:
        return False
    if player_id == tournament["organizer_id"] or entry_of(db, tournament["id"], player_id) is not None:
        return True
    if access_of(tournament) == "invited":
        return is_invited(db, tournament["id"], player_id)
    return are_friends(db, player_id, tournament["organizer_id"])


def _access_error(db, tournament, player_id):
    """Por que o jogador não pode se inscrever no campeonato privado (None se pode)."""
    if player_id == tournament["organizer_id"]:
        return None
    access = access_of(tournament)
    if access == "invited" and not is_invited(db, tournament["id"], player_id):
        return "Este campeonato é somente para convidados de quem o criou."
    if access == "friends" and not are_friends(db, player_id, tournament["organizer_id"]):
        return "Este campeonato é somente para amigos de quem o criou."
    return None


def _pay_fee(db, tournament, player_id):
    """Cobra a inscrição W$ do jogador; devolve a chave (fee_ref) ou None sem inscrição."""
    ensure_wallet(db, player_id)
    if not tournament["entry_fee_cents"]:
        return None
    fee_ref = f"inscricao:{tournament['id']}:{player_id}:{secrets.token_hex(6)}"
    post(db, player_id, -tournament["entry_fee_cents"], "inscricao", fee_ref, tournament_id=tournament["id"],
         note=tournament["name"])
    return fee_ref


def open_teams(db, tournament):
    """Campeonato de duplas: as equipes que ainda esperam o 2º jogador (com o
    nick de quem as criou), para quem vai se inscrever escolher."""
    if not is_doubles(tournament):
        return []
    return db.execute(
        "SELECT e.*, p.username FROM tournament_entries e JOIN players p ON p.id = e.player_id "
        "WHERE e.tournament_id = ? AND e.partner_id IS NULL ORDER BY e.team_name = '', e.team_name COLLATE NOCASE, "
        "p.username COLLATE NOCASE", (tournament["id"],)).fetchall()


def _join_team(db, tournament, player_id, entry_id):
    """Campeonato de duplas: o jogador entra como o 2º da equipe escolhida (paga a inscrição dele)."""
    entry = db.execute("SELECT * FROM tournament_entries WHERE id = ? AND tournament_id = ?",
                       (entry_id, tournament["id"])).fetchone()
    if entry is None:
        raise TournamentError("Equipe não encontrada (ela pode ter acabado de sair do campeonato).")
    if entry["partner_id"]:
        raise TournamentError("Esta equipe já tem os 2 jogadores (alguém acabou de entrar nela). Escolha outra.")
    fee_ref = _pay_fee(db, tournament, player_id)
    db.execute("UPDATE tournament_entries SET partner_id = ?, partner_fee_ref = ?, partner_joined_at = ? WHERE id = ?",
               (player_id, fee_ref, now(), entry["id"]))


def enroll(db, tournament, player_id, team_name="", team_id=None, group_slot=None, join_entry_id=None):
    """Inscreve o jogador. No campeonato de duplas, com join_entry_id ele entra
    como o 2º jogador dessa equipe; sem ele, cria uma equipe nova (com o time,
    como no individual) e espera o parceiro. As vagas contam as equipes.
    Campeonato em andamento (antes do mata-mata): só o convidado entra, e já com
    os jogos contra os outros (late_join)."""
    if tournament["status"] == "running" and pending_invite(db, tournament["id"], player_id):
        late_join(db, tournament, player_id, team_name, team_id)
        return
    if tournament["status"] != "registration":
        raise TournamentError("As inscrições deste campeonato não estão abertas.")
    error = _access_error(db, tournament, player_id)
    if error:
        raise TournamentError(error)
    if entry_of(db, tournament["id"], player_id):
        raise TournamentError("Você já está inscrito neste campeonato.")
    if join_entry_id and is_doubles(tournament):
        _join_team(db, tournament, player_id, join_entry_id)
        return
    count = db.execute("SELECT COUNT(*) FROM tournament_entries WHERE tournament_id = ?",
                       (tournament["id"],)).fetchone()[0]
    if count >= tournament["max_players"]:
        raise TournamentError("Não há mais vagas neste campeonato." + (
            " Entre numa equipe que ainda espera o 2º jogador." if open_teams(db, tournament) else ""))
    if is_dynamic(tournament):
        _check_group(db, tournament, group_slot)
    else:
        group_slot = None
    team_id, team_name = _entry_team(db, tournament, team_name, team_id)
    fee_ref = _pay_fee(db, tournament, player_id)
    db.execute("INSERT INTO tournament_entries (tournament_id, player_id, team_name, team_id, fee_ref, group_slot, "
               "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
               (tournament["id"], player_id, team_name, team_id, fee_ref, group_slot, now()))


# --- Jogador novo no campeonato em andamento ----------------------------------
#
# Pontos corridos (com ou sem mata-mata) e grupos (Copa e Grupos dinâmicos):
# enquanto a primeira fase está em andamento, o organizador convida um jogador
# novo (Gerenciar > Convidar) e, quando ele aceita (se inscreve), entra na tabela
# - nos grupos, no grupo com menos jogadores - e ganha os jogos contra os
# adversários da fase (os que ainda não desistiram), encaixados nas rodadas que
# já existem (_late_join_rounds). Os jogos aparecem nos jogos pendentes de todos. Depois que o mata-mata
# é gerado (advance), não entra mais ninguém. Campeonato de duplas fica de fora.

LATE_JOIN_FORMATS = ("league", "league_knockout", "world_cup", "dynamic_groups")


def late_join_block(db, tournament):
    """Por que o campeonato em andamento não recebe jogador novo, ou None."""
    if tournament["status"] != "running":
        return "O campeonato não está em andamento."
    if tournament["format"] not in LATE_JOIN_FORMATS:
        return "Só os campeonatos de pontos corridos ou de grupos recebem jogador novo depois do início."
    if is_doubles(tournament):
        return "Campeonato de duplas não recebe equipe nova depois do início."
    stages = stages_of(db, tournament["id"])
    if len(stages) != 1 or stages[0]["kind"] not in ("league", "groups") or stages[0]["status"] != "running":
        return "O mata-mata já foi gerado: não entra mais ninguém."
    return None


def pending_invite(db, tournament_id, player_id):
    """O convite do jogador para o campeonato está esperando a resposta dele?"""
    return db.execute("SELECT 1 FROM tournament_invites WHERE tournament_id = ? AND player_id = ? "
                      "AND status = 'pending'", (tournament_id, player_id)).fetchone() is not None


def late_join(db, tournament, player_id, team_name="", team_id=None):
    """O convidado entra no campeonato em andamento: inscrição (paga, com o time),
    vaga no grupo e os jogos dele. Devolve o id da inscrição."""
    reason = late_join_block(db, tournament)
    if reason:
        raise TournamentError("Não dá mais para entrar neste campeonato: " + reason)
    if not pending_invite(db, tournament["id"], player_id):
        raise TournamentError("O campeonato já começou: só entra quem o organizador convidou.")
    if entry_of(db, tournament["id"], player_id):
        raise TournamentError("Você já está inscrito neste campeonato.")
    if tournament["team_mode"] == "draw":
        # O time é sorteado entre os que sobraram na lista (os outros já foram sorteados no início).
        teams = list(available_teams(db, tournament["id"]))
        if not teams:
            raise TournamentError("Não sobrou time livre na lista deste campeonato. Peça ao organizador.")
        team = random.choice(teams)
        team_id, team_name = team["id"], team["name"]
    else:
        team_id, team_name = _entry_team(db, tournament, team_name, team_id)
    stage = stages_of(db, tournament["id"])[0]
    group = db.execute(
        "SELECT g.*, (SELECT COUNT(*) FROM tournament_group_members gm JOIN tournament_entries e ON e.id = gm.entry_id "
        "WHERE gm.group_id = g.id AND e.withdrawn_at IS NULL) AS active FROM tournament_groups g WHERE g.stage_id = ? "
        "ORDER BY active, g.seq LIMIT 1", (stage["id"],)).fetchone()
    if group is None:
        raise TournamentError("A tabela deste campeonato não foi encontrada.")
    fee_ref = _pay_fee(db, tournament, player_id)
    entry_id = db.execute(
        "INSERT INTO tournament_entries (tournament_id, player_id, team_name, team_id, fee_ref, group_slot, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (tournament["id"], player_id, team_name, team_id, fee_ref,
         group["seq"] if is_dynamic(tournament) else None, now())).lastrowid
    order = db.execute("SELECT COALESCE(MAX(draw_order), -1) + 1 FROM tournament_group_members WHERE group_id = ?",
                       (group["id"],)).fetchone()[0]
    db.execute("INSERT INTO tournament_group_members (group_id, entry_id, draw_order) VALUES (?, ?, ?)",
               (group["id"], entry_id, order))
    _late_join_matches(db, stage, group, entry_id)
    # A vaga a mais (o organizador convidou com a lista cheia) e a fase volta a ter jogo por fazer.
    count = db.execute("SELECT COUNT(*) FROM tournament_entries WHERE tournament_id = ?",
                       (tournament["id"],)).fetchone()[0]
    db.execute("UPDATE tournaments SET max_players = MAX(max_players, ?), all_played_at = NULL, updated_at = ? "
               "WHERE id = ?", (count, now(), tournament["id"]))
    db.execute("UPDATE tournament_stages SET all_played_at = NULL WHERE id = ?", (stage["id"],))
    return entry_id


def _missing_matches(db, stage, entry_id):
    """Quem volta da desistência (return_to_running) ganha os jogos contra quem
    entrou no campeonato enquanto ele estava fora. Devolve os ids dos jogos novos."""
    group = db.execute("SELECT g.* FROM tournament_groups g JOIN tournament_group_members gm ON gm.group_id = g.id "
                       "WHERE g.stage_id = ? AND gm.entry_id = ?", (stage["id"], entry_id)).fetchone()
    last = db.execute("SELECT COALESCE(MAX(id), 0) FROM tournament_matches").fetchone()[0]
    _late_join_matches(db, stage, group, entry_id)
    return [row[0] for row in db.execute("SELECT id FROM tournament_matches WHERE stage_id = ? AND id > ? ORDER BY id",
                                         (stage["id"], last))]


def _late_join_matches(db, stage, group, entry_id):
    """Os jogos do jogador novo contra os adversários da fase, conforme os
    confrontos dela (formats.MATCHUPS: o próprio grupo, os outros grupos ou
    todos), encaixados nas rodadas que já existem (_late_join_rounds); com ida
    e volta, a volta vai na rodada do returno que espelha a da ida, com o mando
    invertido. Sem rodada nenhuma ainda, rodadas novas, uma por jogo. Adversário
    com quem ele já tem jogo na fase fica de fora (_missing_matches)."""
    config = settings_of(stage)
    legs, mode = config.get("legs", 1), config.get("matchups", "within")
    if stage["kind"] == "league":
        mode = "within"
    where = {"within": "gm.group_id = ?", "others": "gm.group_id != ?", "all": "? IS NOT NULL"}[mode]
    opponents = [row[0] for row in db.execute(
        "SELECT gm.entry_id FROM tournament_group_members gm JOIN tournament_groups g ON g.id = gm.group_id "
        f"JOIN tournament_entries e ON e.id = gm.entry_id WHERE g.stage_id = ? AND {where} AND gm.entry_id != ? "
        "AND e.withdrawn_at IS NULL AND NOT EXISTS (SELECT 1 FROM tournament_matches m WHERE m.stage_id = g.stage_id "
        "AND gm.entry_id IN (m.home_entry_id, m.away_entry_id) AND ? IN (m.home_entry_id, m.away_entry_id)) "
        "ORDER BY g.seq, gm.draw_order", (stage["id"], group["id"], entry_id, entry_id))]
    if not opponents:
        return 0
    group_id = group["id"] if mode == "within" else None
    fixtures = []
    for i, (opp, ida, volta) in enumerate(_late_join_rounds(db, stage["id"], group_id, entry_id, opponents, legs)):
        home, away = (entry_id, opp) if i % 2 == 0 else (opp, entry_id)
        fixtures.append((ida, home, away))
        if legs == 2:
            fixtures.append((volta, away, home))
    for round_no, home, away in fixtures:
        _new_match(db, stage["id"], round_no, home, away, group_id=group_id)
    return len(fixtures)


def _late_join_rounds(db, stage_id, group_id, entry_id, opponents, legs):
    """[(adversário, rodada da ida, rodada da volta)] do jogador novo, nas rodadas
    que já existem no grupo (group_id None: os jogos entre grupos/entre todos).

    As rodadas do turno são as dos primeiros jogos de cada par; a volta de cada
    uma é a rodada onde está o returno dos pares dela. Um jogo do jogador novo
    por rodada do turno (com mais adversários que rodadas, o que sobra vai nas
    primeiras de novo) e, entre as rodadas possíveis, a em que o adversário folga
    (número ímpar de jogadores). A rodada não tem prazo: o adversário que já joga
    nela só fica com dois jogos ali."""
    scope = "group_id = ?" if group_id is not None else "group_id IS NULL AND ? IS NULL"
    matches = db.execute(
        f"SELECT * FROM tournament_matches WHERE stage_id = ? AND {scope} AND ? NOT IN (home_entry_id, away_entry_id) "
        "ORDER BY round, id", (stage_id, group_id, entry_id)).fetchall()
    first, turn, mirror, busy = {}, [], {}, {}
    for match in matches:
        pair = frozenset((match["home_entry_id"], match["away_entry_id"]))
        if legs == 2 and pair in first:
            mirror.setdefault(first.pop(pair), match["round"])
            continue
        first[pair] = match["round"]
        if match["round"] not in turn:
            turn.append(match["round"])
        for entry in pair:
            busy.setdefault(match["round"], set()).add(entry)
    if not turn:
        base = db.execute("SELECT COALESCE(MAX(round), 0) FROM tournament_matches WHERE stage_id = ?",
                          (stage_id,)).fetchone()[0]
        n = len(opponents)
        return [(opp, base + i + 1, base + n + i + 1) for i, opp in enumerate(opponents)]
    last = max(match["round"] for match in matches)
    load = {r: 0 for r in turn}
    # Quem tem menos rodadas de folga escolhe primeiro (senão a folga dele pode já estar ocupada).
    order = sorted(opponents, key=lambda opp: sum(opp not in busy.get(r, ()) for r in turn))
    chosen = {}
    for opp in order:
        rnd = min(turn, key=lambda r: (load[r], opp in busy.get(r, ()), turn.index(r)))
        load[rnd] += 1
        chosen[opp] = rnd
    placed = sorted(opponents, key=lambda opp: (turn.index(chosen[opp]), opponents.index(opp)))
    return [(opp, chosen[opp], mirror.get(chosen[opp], last + turn.index(chosen[opp]) + 1)) for opp in placed]


# --- Grupos dinâmicos ---------------------------------------------------------
#
# O organizador nomeia os grupos (settings_json: groups, group_names) e cada
# jogador escolhe o seu na inscrição (tournament_entries.group_slot, o índice em
# group_names). Cada grupo aceita até vagas / grupos jogadores (arredondado para
# cima); o jogador troca de grupo enquanto houver vaga, e o organizador move
# quem quiser (sem esse limite) até o início. Quem fica sem grupo (o grupo dele
# saiu ao editar os dados) é avisado e escolhe outro; o sorteio espera.

def is_dynamic(tournament):
    return tournament["format"] == "dynamic_groups"


def group_names(tournament):
    return formats.normalize("dynamic_groups", settings_of(tournament))["group_names"]


def group_capacity(tournament, groups=None):
    groups = groups or len(group_names(tournament))
    return -(-tournament["max_players"] // groups) if groups else 0


def group_views(db, tournament, entries=None):
    """Os grupos com os inscritos de cada um: ([{"slot", "name", "entries",
    "count", "capacity", "full"}], inscritos sem grupo)."""
    names = group_names(tournament)
    capacity = group_capacity(tournament, len(names))
    entries = entries_of(db, tournament["id"]) if entries is None else entries
    views = [{"slot": slot, "name": name, "entries": [], "capacity": capacity} for slot, name in enumerate(names)]
    loose = []
    for entry in entries:
        slot = entry["group_slot"]
        (views[slot]["entries"] if slot is not None and 0 <= slot < len(views) else loose).append(entry)
    for view in views:
        view["count"] = len(view["entries"])
        view["full"] = view["count"] >= capacity
    return views, loose


def _check_group(db, tournament, slot, entry_id=None):
    """O grupo `slot` existe e tem vaga (sem contar a própria inscrição `entry_id`)."""
    names = group_names(tournament)
    if slot is None:
        raise TournamentError("Escolha o seu grupo.")
    if not 0 <= slot < len(names):
        raise TournamentError("Esse grupo não existe neste campeonato.")
    taken = db.execute("SELECT COUNT(*) FROM tournament_entries WHERE tournament_id = ? AND group_slot = ? "
                       "AND id != ?", (tournament["id"], slot, entry_id or 0)).fetchone()[0]
    if taken >= group_capacity(tournament, len(names)):
        raise TournamentError(f"O grupo {names[slot]} está cheio: escolha outro.")


def choose_group(db, tournament, entry, slot):
    """O inscrito escolhe (ou troca) o seu grupo antes do início, se houver vaga."""
    if tournament["status"] != "registration":
        raise TournamentError("O campeonato já começou: os grupos não mudam mais.")
    if not is_dynamic(tournament):
        raise TournamentError("Neste campeonato os grupos são sorteados no início.")
    if slot == entry["group_slot"]:
        return
    _check_group(db, tournament, slot, entry["id"])
    db.execute("UPDATE tournament_entries SET group_slot = ? WHERE id = ?", (slot, entry["id"]))


def arrange_groups(db, tournament, slots, editor_id=None):
    """O organizador põe os inscritos nos grupos antes do início (slots:
    {entry_id: grupo}), sem o limite de vagas por grupo. Devolve os avisos
    [(player_id, assunto, texto)] a quem mudou de grupo (menos quem editou),
    para os e-mails (notify.entry_notices, depois do commit)."""
    if tournament["status"] != "registration":
        raise TournamentError("O campeonato já começou: os grupos não mudam mais.")
    if not is_dynamic(tournament):
        raise TournamentError("Neste campeonato os grupos são sorteados no início.")
    names, notices = group_names(tournament), []
    for entry in entries_of(db, tournament["id"]):
        slot = slots.get(entry["id"], entry["group_slot"])
        if slot == entry["group_slot"]:
            continue
        if slot is None or not 0 <= slot < len(names):
            raise TournamentError(f"Escolha um grupo para {entry['username']}.")
        db.execute("UPDATE tournament_entries SET group_slot = ? WHERE id = ?", (slot, entry["id"]))
        before = entry["group_slot"]
        was = f"no grupo {names[before]}" if before is not None and 0 <= before < len(names) else "sem grupo"
        notices += [(player_id, f"{tournament['name']}: você está no grupo {names[slot]}",
                     f'O organizador do campeonato "{tournament["name"]}" mudou você de grupo: você '
                     f"estava {was} e agora está no grupo {names[slot]}.")
                    for player_id in entry_players(entry) if player_id != editor_id]
    return notices


def entries_without_group(db, tournament):
    if not is_dynamic(tournament):
        return []
    return group_views(db, tournament)[1]


def _refund_fee(db, tournament, player_id, fee_ref):
    if fee_ref:
        post(db, player_id, tournament["entry_fee_cents"], "reembolso", "reembolso:" + fee_ref,
             tournament_id=tournament["id"], note=tournament["name"])


def _refund(db, tournament, entry):
    """Devolve a inscrição W$ de quem está na inscrição (na dupla, a dos dois)."""
    _refund_fee(db, tournament, entry["player_id"], entry["fee_ref"])
    if entry["partner_id"]:
        _refund_fee(db, tournament, entry["partner_id"], entry["partner_fee_ref"])


def _leave_team(db, tournament, entry, player_id):
    """Campeonato de duplas, antes do início: só um jogador sai da equipe, com a
    inscrição dele devolvida - o parceiro continua (se quem sai criou a equipe,
    ela fica com o parceiro, com o time e o grupo). Devolve True se saiu só ele."""
    if not entry["partner_id"] or player_id not in (entry["player_id"], entry["partner_id"]):
        return False
    if player_id == entry["partner_id"]:
        _refund_fee(db, tournament, entry["partner_id"], entry["partner_fee_ref"])
        db.execute("UPDATE tournament_entries SET partner_id = NULL, partner_fee_ref = NULL, partner_joined_at = NULL "
                   "WHERE id = ?", (entry["id"],))
    else:
        _refund_fee(db, tournament, entry["player_id"], entry["fee_ref"])
        db.execute("UPDATE tournament_entries SET player_id = partner_id, fee_ref = partner_fee_ref, partner_id = NULL, "
                   "partner_fee_ref = NULL, partner_joined_at = NULL WHERE id = ?", (entry["id"],))
    return True


def withdraw(db, tournament, entry, player_id=None):
    """Sai do torneio (ou é removido pelo organizador) antes do início, com
    a inscrição devolvida. Na dupla, com player_id, sai só esse jogador da
    equipe (_leave_team); sem ele, a equipe toda."""
    if tournament["status"] not in ("draft", "registration"):
        raise TournamentError("O campeonato já começou: não dá mais para sair.")
    if player_id is not None and _leave_team(db, tournament, entry, player_id):
        return
    _refund(db, tournament, entry)
    db.execute("DELETE FROM tournament_entries WHERE id = ?", (entry["id"],))


def entries_without_team(db, tournament):
    """Inscritos ainda sem time nos modos em que cada um escolhe o seu (o time
    saiu da lista ou o modo de times mudou: update_before_start)."""
    if tournament["team_mode"] in ("draw", "round"):
        return []
    return [e for e in entries_of(db, tournament["id"]) if not e["team_name"]]


def choose_team(db, tournament, entry, team_name="", team_id=None):
    """O inscrito sem time escolhe (lista) ou digita (livre) o seu, antes do início."""
    if tournament["status"] != "registration":
        raise TournamentError("O campeonato já começou.")
    if tournament["team_mode"] == "draw":
        raise TournamentError("Neste campeonato os times são sorteados no início.")
    if tournament["team_mode"] == "round":
        raise TournamentError("Neste campeonato cada jogador escolhe o time no próprio jogo, a cada partida.")
    if entry["team_name"]:
        raise TournamentError("Você já tem um time neste campeonato.")
    team_id, team_name = _entry_team(db, tournament, team_name, team_id)
    db.execute("UPDATE tournament_entries SET team_id = ?, team_name = ? WHERE id = ?",
               (team_id, team_name, entry["id"]))


def check_before_start(db, tournament, values):
    """Os dados básicos ainda podem mudar para `values`? (update_before_start e a
    alteração que espera confirmação - changes.propose_values.) Devolve os inscritos."""
    if tournament["status"] != "registration":
        raise TournamentError("O campeonato já começou: os dados básicos não mudam mais.")
    entries = entries_of(db, tournament["id"])
    if len(entries) > values["max_players"]:
        raise TournamentError(f"Já há {len(entries)} {'equipes inscritas' if is_doubles(tournament) else 'inscritos'}: "
                              "as vagas não podem ser menos que isso (remova inscrições antes).")
    if is_doubles(tournament) and not values.get("doubles", 1):
        pairs = [players_label(e["username"], e["partner_username"]) for e in entries if e["partner_id"]]
        if pairs:
            raise TournamentError("Para desligar a \"Fase em duplas\" da 1ª fase, as equipes não podem ter 2 "
                                  "jogadores: " + ", ".join(pairs) + " (remova os parceiros em Participantes antes).")
    return entries


def update_before_start(db, tournament, values, editor_id=None):
    """Os dados básicos do campeonato editados antes do início (values: o
    formulário validado, tournaments._tournament_form). Com inscritos:
      - virou "somente amigos" (ou "somente convidados"): sai quem não é amigo do
        organizador (nem convidado);
      - o valor da inscrição mudou: saem todos e se inscrevem de novo, se quiserem;
      - o time de alguém saiu da lista (ou o modo de times mudou): ele fica sem
        time e escolhe outro (choose_team) - o campeonato só começa com todos com time.
    Quem sai recebe de volta o que pagou. Devolve os avisos [(player_id,
    assunto, texto)] para os e-mails (notify.entry_notices, depois do commit),
    sem os de quem editou."""
    entries = check_before_start(db, tournament, values)
    name, old_fee, notices = values["name"], tournament["entry_fee_cents"], []
    refund = f" O valor pago ({format_cents(old_fee)}) voltou para a sua carteira W$." if old_fee else ""

    def notice(entry, subject, text, player_ids=None):
        # (Na dupla, os dois jogadores da equipe.)
        notices.extend((player_id, f"{name}: {subject}", text) for player_id in (player_ids or entry_players(entry))
                       if player_id != editor_id)

    def drop(entry, text):
        _refund(db, tournament, entry)  # o que ele pagou: o valor de antes
        db.execute("DELETE FROM tournament_entries WHERE id = ?", (entry["id"],))
        notice(entry, "sua inscrição foi cancelada", text + refund)

    # Virou privado: sai quem não é amigo de quem criou. No Somente convidados, quem já
    # está inscrito e é amigo (ou foi convidado) continua - a inscrição vale como o convite.
    invited_only = values.get("invite_only")

    def outsider(player_id):
        return (player_id != tournament["organizer_id"] and not are_friends(db, player_id, tournament["organizer_id"])
                and not (invited_only and is_invited(db, tournament["id"], player_id)))

    friends_text = (f'O campeonato "{name}" passou a ser somente para '
                    f'{"convidados" if invited_only else "amigos"} de quem o criou, e por isso '
                    "a sua inscrição foi cancelada.")
    kept = []
    for entry in entries:
        out = ([player_id for player_id in entry_players(entry) if outsider(player_id)]
               if values["friends_only"] and not tournament["friends_only"] else [])
        if out and len(out) == len(entry_players(entry)):
            drop(entry, friends_text)
            continue
        if out:
            # Dupla: sai só quem não é amigo; a equipe fica com o outro, esperando outro parceiro.
            _leave_team(db, tournament, entry, out[0])
            notice(entry, "sua inscrição foi cancelada", friends_text + refund, out)
            entry = db.execute("SELECT * FROM tournament_entries WHERE id = ?", (entry["id"],)).fetchone()
        kept.append(entry)
    if values["fee"] != old_fee and kept:
        for entry in kept:
            drop(entry, f'O valor da inscrição do campeonato "{name}" mudou de {format_cents(old_fee)} para '
                        f"{format_cents(values['fee'])}, e por isso a sua inscrição foi cancelada. Para continuar "
                        "no campeonato, inscreva-se de novo.")
        kept = []
    mode, old_mode, listed = values["team_mode"], tournament["team_mode"], set(values["team_ids"])
    for entry in kept:
        text = None
        if mode == "choose" and entry["team_id"] not in listed:
            if old_mode == "choose" and not entry["team_name"]:
                continue  # já estava sem time, e foi avisado
            text = (f'O time {entry["team_name"]}, que você escolheu, saiu da lista do campeonato "{name}". '
                    if old_mode == "choose" else f'No campeonato "{name}" cada jogador agora escolhe o time da lista. ')
            text += "A sua inscrição continua: escolha o seu time na página do campeonato."
        elif mode == "draw" and old_mode == "draw" and entry["team_id"] and entry["team_id"] not in listed:
            text = (f'O time {entry["team_name"]}, que o organizador tinha definido para você no campeonato "{name}", '
                    "saiu da lista: o seu time será sorteado no início. A sua inscrição continua.")
        elif mode == "draw" and old_mode != "draw" and entry["team_name"]:
            text = (f'No campeonato "{name}" os times agora são sorteados no início; o seu ({entry["team_name"]}) '
                    "volta para o sorteio. A sua inscrição continua.")
        elif mode == "free" and old_mode in ("draw", "round"):
            text = (f'No campeonato "{name}" cada jogador agora escolhe o nome do seu time. A sua inscrição '
                    "continua: escolha o seu time na página do campeonato.")
        elif mode == "round" and old_mode != "round" and entry["team_name"]:
            text = (f'No campeonato "{name}" ninguém fica mais com um time fixo: cada jogador escolhe o time no '
                    f'próprio jogo, a cada partida, e os pontos ficam com o jogador. O seu ({entry["team_name"]}) '
                    "saiu da inscrição, que continua.")
        if text:
            db.execute("UPDATE tournament_entries SET team_id = NULL, team_name = '' WHERE id = ?", (entry["id"],))
            subject = ("os times serão sorteados" if mode == "draw" else "um time diferente a cada rodada"
                       if mode == "round" else "escolha o seu time")
            notice(entry, subject, text)
    # Grupos dinâmicos: virou esse formato, todos escolhem o grupo; o grupo de alguém
    # saiu (menos grupos), ele escolhe outro; deixou de ser, os grupos somem.
    if values["format"] != "dynamic_groups":
        db.execute("UPDATE tournament_entries SET group_slot = NULL WHERE tournament_id = ?", (tournament["id"],))
    else:
        old_names = group_names(tournament) if is_dynamic(tournament) else []
        groups = values["config"]["groups"]
        for entry in kept:
            slot = entry["group_slot"] if old_names else None
            if slot is not None and slot < groups:
                continue
            if old_names and slot is None:
                continue  # já estava sem grupo, e foi avisado
            db.execute("UPDATE tournament_entries SET group_slot = NULL WHERE id = ?", (entry["id"],))
            text = (f'O grupo {old_names[slot]} saiu do campeonato "{name}". ' if slot is not None
                    and slot < len(old_names) else f'No campeonato "{name}" cada jogador agora escolhe o seu grupo. ')
            notice(entry, "escolha o seu grupo",
                   text + "A sua inscrição continua: escolha o seu grupo na página do campeonato.")
    db.execute(
        "UPDATE tournaments SET name = ?, game_title_id = ?, format = ?, max_players = ?, entry_fee_cents = ?, "
        "prize_split = ?, settings_json = ?, rules = ?, team_mode = ?, starts_on = ?, ends_on = ?, friends_only = ?, "
        "invite_only = ?, scorer_prize = ?, doubles = ?, updated_at = ? WHERE id = ?",
        (name, values["game_id"], values["format"], values["max_players"], values["fee"], values["split"],
         json.dumps(values["config"]), values["rules"], mode, values["starts_on"], values["ends_on"],
         values["friends_only"], 1 if values.get("invite_only") else 0, 1 if values.get("scorer_prize") else 0,
         1 if values.get("doubles", is_doubles(tournament)) else 0, now(), tournament["id"]))
    db.execute("DELETE FROM tournament_teams WHERE tournament_id = ?", (tournament["id"],))
    db.executemany("INSERT INTO tournament_teams (tournament_id, team_id) VALUES (?, ?)",
                   [(tournament["id"], team_id) for team_id in values["team_ids"]])
    return notices


# --- Desistência com o campeonato em andamento --------------------------------
#
# Antes do início, sair é withdraw (com a inscrição devolvida). Com o campeonato
# em andamento, o jogador desiste (withdraw_running), com o motivo para os
# organizadores, e:
#   - a inscrição W$ não volta (e entra no prêmio, como sempre);
#   - os jogos que faltam viram WO: 3 x 0 para o adversário, confirmado na hora
#     (W$ e XP como uma vitória/derrota normal; no mata-mata passa o adversário,
#     seja qual for o agregado - engine.tie_outcome). Na tabela, o placar já
#     reportado em que o adversário venceu fica valendo (ele não perde os gols);
#   - confronto de mata-mata que ainda vai ser montado com ele (aguarda o
#     adversário) vira WO assim que o adversário chega (_fill_slot);
#   - não se classifica para a fase seguinte (advance pula quem desistiu: a vaga
#     é do próximo da tabela) e fica fora do pódio e do prêmio (final_ranking);
#   - já classificado para o mata-mata e sem ter jogado nele: a vaga dele vai
#     para o suplente (o próximo da tabela da fase anterior - _find_substitute),
#     sem WO.
# Enquanto o campeonato está na mesma fase, o organizador pode trazê-lo de volta
# (return_to_running).

WITHDRAW_REASON_MIN, WITHDRAW_REASON_MAX = 10, 500
WALKOVER_GOALS = 3


def withdrawn_ids(db, tournament_id):
    """Inscrições que desistiram do campeonato."""
    return {row[0] for row in db.execute(
        "SELECT id FROM tournament_entries WHERE tournament_id = ? AND withdrawn_at IS NOT NULL", (tournament_id,))}


def _withdrawn(db, entry_id):
    row = db.execute("SELECT withdrawn_at FROM tournament_entries WHERE id = ?", (entry_id,)).fetchone()
    return row is not None and row[0] is not None


def _log_system(db, match_id, score, comment):
    """Linha do histórico do jogo feita pelo sistema (a página mostra "Sistema definiu o resultado")."""
    db.execute("INSERT INTO match_reports (match_id, action, home_goals, away_goals, comment, created_at) "
               "VALUES (?, 'resolve', ?, ?, ?, ?)", (match_id, *score, comment[:500], now()))


def _username(db, entry_id):
    """O nick do inscrito (na dupla completa, "A & B")."""
    return players_label(*entry_usernames(db, entry_id))


def _record_walkover(db, tournament, match, loser):
    """O jogo vira WO: 3 x 0 para o adversário de `loser`, confirmado na hora."""
    score = (0, WALKOVER_GOALS) if match["home_entry_id"] == loser else (WALKOVER_GOALS, 0)
    record_result(db, tournament, match["id"], *score, walkover=loser)
    db.execute("UPDATE tournament_matches SET reported_by_entry_id = NULL, reported_at = NULL, quitter_id = NULL "
               "WHERE id = ?", (match["id"],))
    _log_system(db, match["id"], score, f"WO: {_username(db, loser)} desistiu do campeonato.")


def _walkover_tie(db, tie):
    """Confronto de mata-mata recém-montado (_fill_slot) com quem desistiu: os
    jogos viram WO. Os dois desistiram: passa o entry_a, que leva WO no confronto seguinte."""
    gone = [entry_id for entry_id in (tie["entry_a"], tie["entry_b"]) if _withdrawn(db, entry_id)]
    if not gone:
        return
    loser = gone[0] if len(gone) == 1 else tie["entry_b"]
    tournament = db.execute("SELECT t.* FROM tournaments t JOIN tournament_stages s ON s.tournament_id = t.id "
                            "WHERE s.id = ?", (tie["stage_id"],)).fetchone()
    for row in tie_matches(db, tie["id"]):
        # Um WO decide o confronto e apaga os desempates (_sync_deciders): relê o jogo.
        match = db.execute("SELECT * FROM tournament_matches WHERE id = ?", (row["id"],)).fetchone()
        if match is not None and match["status"] != "confirmed":
            _record_walkover(db, tournament, match, loser)


def _kept_score(db, match, loser):
    """Jogo de tabela (grupos, pontos corridos, liga) já reportado em que o
    adversário de quem desistiu venceu: esse placar fica valendo, em vez do WO
    (o adversário não perde os gols). O placar, ou None."""
    if match["tie_id"] or match["status"] != "reported":
        return None
    reported = db.execute("SELECT * FROM match_reports WHERE match_id = ? AND action = 'report' ORDER BY id DESC "
                          "LIMIT 1", (match["id"],)).fetchone()
    if reported is None or reported["home_goals"] is None:
        return None
    mine, theirs = ((reported["home_goals"], reported["away_goals"]) if match["home_entry_id"] == loser
                    else (reported["away_goals"], reported["home_goals"]))
    return (reported["home_goals"], reported["away_goals"]) if theirs > mine else None


def still_playing(db, tournament, entry):
    """O inscrito ainda está na disputa? Na tabela (grupos, pontos corridos,
    liga) sempre - ainda pode se classificar ou ir ao pódio; no mata-mata, se
    tem um confronto sem vencedor (inclusive esperando o adversário)."""
    stages = stages_of(db, tournament["id"])
    if not stages:
        return False
    stage = stages[-1]
    if stage["kind"] != "knockout":
        return db.execute("SELECT 1 FROM tournament_group_members gm JOIN tournament_groups g ON g.id = gm.group_id "
                          "WHERE g.stage_id = ? AND gm.entry_id = ?", (stage["id"], entry["id"])).fetchone() is not None
    return db.execute("SELECT 1 FROM tournament_ties WHERE stage_id = ? AND winner_entry_id IS NULL "
                      "AND ? IN (entry_a, entry_b)", (stage["id"], entry["id"])).fetchone() is not None


def _withdraw_unit(db, entry):
    """Quem desiste junto: no mata-mata da dupla do grupo, a dupla toda (a partida
    só vale com os dois); senão, a própria inscrição. (a inscrição que joga - a
    da dupla, a do 1º -, [ids das inscrições que desistem])."""
    lead = play_entry(db, entry)
    ids = [lead["id"]] + [row[0] for row in db.execute("SELECT id FROM tournament_entries WHERE pair_entry_id = ?",
                                                        (lead["id"],))]
    return lead, ids


def pair_partner(db, entry):
    """O nick do outro jogador da dupla do grupo (no mata-mata), ou None."""
    if entry is None:
        return None
    if "pair_entry_id" in entry.keys() and entry["pair_entry_id"]:
        return entry_usernames(db, entry["pair_entry_id"])[0]
    row = db.execute("SELECT p.username FROM tournament_entries e JOIN players p ON p.id = e.player_id "
                     "WHERE e.pair_entry_id = ?", (entry["id"],)).fetchone()
    return row[0] if row else None


def withdraw_error(db, tournament, entry):
    """Por que o inscrito não pode desistir agora (texto), ou None se pode."""
    if entry is None:
        return "Você não está inscrito neste campeonato."
    if tournament["status"] != "running":
        return "Só dá para desistir de um campeonato em andamento."
    if entry["withdrawn_at"]:
        return "Você já desistiu deste campeonato."
    if not still_playing(db, tournament, play_entry(db, entry)):
        return "Você já está fora da disputa deste campeonato."
    return None


def _find_substitute(db, tournament, entry):
    """O suplente que fica com a vaga de quem desistiu no mata-mata sem ter
    jogado nele: o próximo da tabela da fase anterior que não se classificou
    (primeiro do grupo dele, depois dos outros grupos pela campanha - como em
    advance) e não desistiu. None se não cabe suplente (ou não há)."""
    stages = stages_of(db, tournament["id"])
    stage = stages[-1]
    if stage["kind"] != "knockout" or len(stages) < 2 or stages[-2]["kind"] == "knockout":
        return None
    if _mate_of(db, entry["id"]) or entry["pair_entry_id"]:
        return None  # dupla do grupo: a dupla toda desiste (os jogos viram WO), sem suplente
    if db.execute("SELECT 1 FROM tournament_matches WHERE stage_id = ? AND status != 'scheduled' "
                  "AND ? IN (home_entry_id, away_entry_id)", (stage["id"], entry["id"])).fetchone():
        return None  # já jogou (ou reportou) no mata-mata: os jogos que faltam viram WO
    in_knockout = {entry_id for row in db.execute("SELECT entry_a, entry_b FROM tournament_ties WHERE stage_id = ?",
                                                  (stage["id"],)) for entry_id in row if entry_id}
    if entry["id"] not in in_knockout:
        return None
    skip = in_knockout | withdrawn_ids(db, tournament["id"]) | {entry["id"]}
    tables = [table for _, table in group_tables(db, stages[-2]["id"])]
    own = next((table for table in tables if any(row["entry_id"] == entry["id"] for row in table)), [])
    others = sorted((row for table in tables if table is not own for row in table),
                    key=lambda row: (row["position"], -row["points"], -row["goal_diff"], -row["goals_for"],
                                     -row["won"], row["discipline"]))
    return next((row["entry_id"] for row in list(own) + others if row["entry_id"] not in skip), None)


def _pending_matches(db, tournament, entry_id):
    return db.execute(
        "SELECT m.* FROM tournament_matches m JOIN tournament_stages s ON s.id = m.stage_id "
        "WHERE s.tournament_id = ? AND s.status = 'running' AND m.status != 'confirmed' "
        "AND ? IN (m.home_entry_id, m.away_entry_id) ORDER BY s.seq, m.round, m.leg, m.id",
        (tournament["id"], entry_id)).fetchall()


def withdraw_matches(db, tournament, entry):
    """Os jogos que a desistência decidiria agora: [(jogo, placar reportado que
    fica valendo ou None = WO)]. Vazio com suplente (os jogos passam para ele).
    O desempate não conta se ainda falta jogo do confronto: o WO nesse jogo já o
    decide e apaga o desempate (_sync_deciders)."""
    entry = play_entry(db, entry)
    if _find_substitute(db, tournament, entry):
        return []
    pending = _pending_matches(db, tournament, entry["id"])
    open_ties = {match["tie_id"] for match in pending if match["tie_id"] and not match["decider"]}
    return [(match, _kept_score(db, match, entry["id"])) for match in pending
            if not (match["decider"] and match["tie_id"] in open_ties)]


def withdraw_preview(db, tournament, entry):
    """O que a desistência faria agora (a janela de confirmação): o suplente
    que fica com a vaga (sem WO) ou quantos jogos viram WO e quantos ficam com
    o placar reportado (derrotas também)."""
    entry = play_entry(db, entry)  # (dupla do grupo: os jogos são os da dupla)
    substitute = _find_substitute(db, tournament, entry)
    # table: a fase atual é de tabela (sem jogos pendentes, ele só sai da classificação e do pódio);
    # senão, sem jogos pendentes, ele espera o adversário do próximo confronto do mata-mata.
    table = stages_of(db, tournament["id"])[-1]["kind"] != "knockout"
    if substitute:
        return {"substitute": True, "walkovers": 0, "kept": 0, "table": table}
    pending = withdraw_matches(db, tournament, entry)
    kept = sum(1 for _, score in pending if score)
    return {"substitute": False, "walkovers": len(pending) - kept, "kept": kept, "table": table}


def withdraw_running(db, tournament, entry, reason):
    """O inscrito desiste do campeonato em andamento (as regras acima). Devolve
    {"substitute": inscrição do suplente ou None, "walkovers": [jogos que
    viraram WO], "kept": [jogos com o placar reportado mantido]} para os e-mails."""
    error = withdraw_error(db, tournament, entry)
    if error:
        raise TournamentError(error)
    reason = (reason or "").strip()
    if not WITHDRAW_REASON_MIN <= len(reason) <= WITHDRAW_REASON_MAX:
        raise TournamentError(f"Conte o motivo da desistência (de {WITHDRAW_REASON_MIN} a {WITHDRAW_REASON_MAX} "
                              "caracteres).")
    # Dupla do grupo no mata-mata: a dupla toda sai, e os jogos que faltam são os da dupla.
    entry, ids = _withdraw_unit(db, entry)
    for entry_id in ids:
        db.execute("UPDATE tournament_entries SET withdrawn_at = ?, withdraw_reason = ? WHERE id = ?",
                   (now(), reason, entry_id))
    result = {"substitute": None, "walkovers": [], "kept": []}
    substitute = _find_substitute(db, tournament, entry)
    if substitute:
        stage_id = stages_of(db, tournament["id"])[-1]["id"]
        for column in ("entry_a", "entry_b", "winner_entry_id"):
            db.execute(f"UPDATE tournament_ties SET {column} = ? WHERE stage_id = ? AND {column} = ?",
                       (substitute, stage_id, entry["id"]))
        for column in ("home_entry_id", "away_entry_id"):
            db.execute(f"UPDATE tournament_matches SET {column} = ?, updated_at = ? WHERE stage_id = ? AND {column} = ?",
                       (substitute, now(), stage_id, entry["id"]))
        db.execute("UPDATE tournament_entries SET replaced_by_entry_id = ? WHERE id = ?", (substitute, entry["id"]))
        result["substitute"] = substitute
    else:
        for row in _pending_matches(db, tournament, entry["id"]):
            # Um WO no mata-mata pode ter montado (e decidido) outros confrontos: relê o jogo.
            match = db.execute("SELECT * FROM tournament_matches WHERE id = ?", (row["id"],)).fetchone()
            if match is None or match["status"] == "confirmed":
                continue
            score = _kept_score(db, match, entry["id"])
            if score:
                record_result(db, tournament, match["id"], *score)
                db.execute("UPDATE tournament_matches SET reported_by_entry_id = NULL, reported_at = NULL "
                           "WHERE id = ?", (match["id"],))
                _log_system(db, match["id"], score, f"{_username(db, entry['id'])} desistiu do campeonato: "
                                                    "vale o placar reportado.")
                result["kept"].append(match["id"])
            else:
                _record_walkover(db, tournament, match, entry["id"])
                result["walkovers"].append(match["id"])
    db.execute("UPDATE tournaments SET updated_at = ? WHERE id = ?", (now(), tournament["id"]))
    return result


# --- Volta de quem desistiu ---------------------------------------------------
#
# O organizador traz de volta (Gerenciar > Participantes) quem desistiu, enquanto
# o campeonato está na mesma fase da desistência:
#   - os jogos que viraram WO por ele voltam a ficar por jogar, com o W$ e o XP
#     estornados; contra um adversário que também desistiu, o WO passa a ser dele;
#   - o placar já reportado que a desistência confirmou (_kept_score) continua valendo;
#   - se a vaga dele no mata-mata foi para o suplente, ela volta para ele;
#   - ganha os jogos contra quem entrou enquanto ele estava fora (late_join).
# No mata-mata, só até o jogo seguinte ser disputado: o adversário que passou pelo
# WO (ou o suplente) ainda não jogou.

def _spot_holder(db, entry):
    """Quem está com a vaga que era dele no mata-mata: o suplente (ou o suplente
    do suplente, se aquele também desistiu)."""
    holder, seen = entry["replaced_by_entry_id"], {entry["id"]}
    while holder and holder not in seen:
        seen.add(holder)
        after = db.execute("SELECT replaced_by_entry_id FROM tournament_entries WHERE id = ?", (holder,)).fetchone()
        if after is None or not after[0]:
            break
        holder = after[0]
    return holder


def _next_ties(db, tie):
    """Os confrontos que receberam o vencedor e o perdedor deste (o que passa
    direto - is_bye - leva também ao seguinte)."""
    found, queue = [], [tie["next_tie_id"], tie["loser_next_tie_id"]]
    while queue:
        target = queue.pop()
        if target:
            found.append(_tie(db, target))
            if found[-1]["is_bye"]:
                queue.append(found[-1]["next_tie_id"])
    return found


def return_error(db, tournament, entry):
    """Por que quem desistiu não pode voltar agora (texto), ou None se pode."""
    if entry is None or not entry["withdrawn_at"]:
        return "Este jogador não desistiu do campeonato."
    if tournament["status"] != "running":
        return "O campeonato não está mais em andamento."
    lead = play_entry(db, entry)
    stages = stages_of(db, tournament["id"])
    stage = stages[-1] if stages else None
    changed = "O campeonato já mudou de fase depois da desistência."
    if stage is None or stage["status"] != "running" or entry["withdrawn_at"] < stage["created_at"]:
        return changed
    if stage["kind"] != "knockout":
        member = db.execute("SELECT 1 FROM tournament_group_members gm JOIN tournament_groups g ON g.id = gm.group_id "
                            "WHERE g.stage_id = ? AND gm.entry_id = ?", (stage["id"], lead["id"])).fetchone()
        return None if member else changed
    holder = _spot_holder(db, lead) or lead["id"]
    if not db.execute("SELECT 1 FROM tournament_ties WHERE stage_id = ? AND ? IN (entry_a, entry_b)",
                      (stage["id"], holder)).fetchone():
        return changed
    if holder != lead["id"]:
        if db.execute(f"SELECT 1 FROM tournament_matches m WHERE m.stage_id = ? AND {_PLAYED} "
                      "AND ? IN (m.home_entry_id, m.away_entry_id)", (stage["id"], holder)).fetchone():
            return f"O suplente {_username(db, holder)} já jogou no mata-mata com a vaga dele."
        return None
    for tie in db.execute("SELECT DISTINCT t.* FROM tournament_ties t JOIN tournament_matches m ON m.tie_id = t.id "
                          "WHERE t.stage_id = ? AND m.walkover_entry_id = ?", (stage["id"], lead["id"])).fetchall():
        for target in _next_ties(db, tie):
            # (O WO dele mesmo no confronto seguinte - a disputa de 3º - sai junto.)
            if db.execute(f"SELECT 1 FROM tournament_matches m WHERE m.tie_id = ? AND {_PLAYED} "
                          "AND m.walkover_entry_id IS NOT ?", (target["id"], lead["id"])).fetchone():
                return "O confronto seguinte ao do WO dele já tem jogo disputado."
    return None


def return_to_running(db, tournament, entry):
    """Quem desistiu volta ao campeonato (as regras acima). Devolve {"entry": a
    inscrição que joga, "matches": [jogos que voltaram a ficar por jogar, e os
    novos], "substitute": inscrição do suplente que devolveu a vaga, ou None}."""
    error = return_error(db, tournament, entry)
    if error:
        raise TournamentError("Não dá para o jogador voltar: " + error)
    lead, ids = _withdraw_unit(db, entry)
    stage = stages_of(db, tournament["id"])[-1]
    holder = _spot_holder(db, lead)
    for entry_id in ids:
        db.execute("UPDATE tournament_entries SET withdrawn_at = NULL, withdraw_reason = '', "
                   "replaced_by_entry_id = NULL WHERE id = ?", (entry_id,))
    result = {"entry": lead["id"], "matches": [], "substitute": holder}
    if holder:
        for table, columns in (("tournament_ties", ("entry_a", "entry_b", "winner_entry_id")),
                               ("tournament_matches", ("home_entry_id", "away_entry_id"))):
            for column in columns:
                db.execute(f"UPDATE {table} SET {column} = ? WHERE stage_id = ? AND {column} = ?",
                           (lead["id"], stage["id"], holder))
        result["matches"] = [row["id"] for row in _pending_matches(db, tournament, lead["id"])]
    else:
        # Da última rodada para a primeira: o WO na disputa de 3º sai antes do da semifinal que levou a ela.
        reopened = [row[0] for row in db.execute(
            "SELECT id FROM tournament_matches WHERE stage_id = ? AND walkover_entry_id = ? "
            "ORDER BY round DESC, leg DESC, id DESC", (stage["id"], lead["id"]))]
        for match_id in reopened:
            clear_result(db, tournament, match_id)
            db.execute("UPDATE tournament_matches SET interrupted = 0, home_team_name = '', home_team_id = NULL, "
                       "away_team_name = '', away_team_id = NULL WHERE id = ?", (match_id,))
            db.execute("INSERT INTO match_reports (match_id, action, comment, created_at) VALUES (?, 'clear', ?, ?)",
                       (match_id, f"{_username(db, lead['id'])} voltou ao campeonato: o WO não vale mais."[:500], now()))
        if stage["kind"] in ("league", "groups"):
            reopened += _missing_matches(db, stage, lead["id"])
        for match_id in sorted(reopened):
            # (O jogo pode ter saído com o confronto seguinte, desfeito.)
            match = db.execute("SELECT * FROM tournament_matches WHERE id = ?", (match_id,)).fetchone()
            if match is None or match["status"] == "confirmed":
                continue
            other = match["away_entry_id"] if match["home_entry_id"] == lead["id"] else match["home_entry_id"]
            if _withdrawn(db, other):
                _record_walkover(db, tournament, match, other)
            else:
                result["matches"].append(match_id)
    db.execute("UPDATE tournaments SET updated_at = ? WHERE id = ?", (now(), tournament["id"]))
    return result


def cancel(db, tournament):
    if tournament["status"] in ("finished", "cancelled"):
        raise TournamentError("Este campeonato já foi encerrado.")
    for entry in entries_of(db, tournament["id"]):
        _refund(db, tournament, entry)
    db.execute("UPDATE tournaments SET status = 'cancelled', finished_at = ?, updated_at = ? WHERE id = ?",
               (now(), now(), tournament["id"]))


# --- Criação das fases --------------------------------------------------------

def _new_stage(db, tournament, seq, kind, name, settings=None):
    return db.execute(
        "INSERT INTO tournament_stages (tournament_id, seq, kind, name, settings_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (tournament["id"], seq, kind, name, json.dumps(settings or {}), now())).lastrowid


def _new_group(db, stage_id, seq, name, members):
    group_id = db.execute("INSERT INTO tournament_groups (stage_id, name, seq) VALUES (?, ?, ?)",
                          (stage_id, name, seq)).lastrowid
    for order, entry_id in enumerate(members):
        db.execute("INSERT INTO tournament_group_members (group_id, entry_id, draw_order) VALUES (?, ?, ?)",
                   (group_id, entry_id, order))
    return group_id


def _new_match(db, stage_id, round_no, home, away, group_id=None, tie_id=None, leg=1, decider=None):
    # Jogo de mata-mata (com confronto) da dupla do grupo: o 2º jogador de cada lado.
    mates = (_mate_of(db, home), _mate_of(db, away)) if tie_id is not None else (None, None)
    db.execute(
        "INSERT INTO tournament_matches (stage_id, group_id, tie_id, round, leg, home_entry_id, away_entry_id, "
        "decider, home_mate_id, away_mate_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (stage_id, group_id, tie_id, round_no, leg, home, away, decider, *mates, now(), now()))


def _round_robin_stage(db, tournament, seq, kind, name, groups, legs, names=None):
    stage_id = _new_stage(db, tournament, seq, kind, name, {"legs": legs})
    for index, members in enumerate(groups):
        label = ("Tabela" if kind == "league" else names[index] if names
                 else f"Grupo {engine.group_name(index)}")
        group_id = _new_group(db, stage_id, index, label, members)
        for round_no, home, away in engine.round_robin(members, legs):
            _new_match(db, stage_id, round_no, home, away, group_id=group_id)
    return stage_id


def _group_stage(db, tournament, groups, config, names=None):
    """Fase de grupos (Copa e Grupos dinâmicos). A classificação é sempre por
    grupo; os jogos seguem group_matchups (formats.MATCHUPS):
      - within: cada grupo é um todos contra todos (_round_robin_stage);
      - others: cada um enfrenta os jogadores dos outros grupos (engine.schedule);
      - all: todos contra todos os inscritos.
    Nos dois últimos os jogos não são de um grupo (group_id NULL): cada um conta
    na tabela do grupo de cada lado (group_tables)."""
    mode, legs = config.get("group_matchups", "within"), config["group_legs"]
    if mode == "within":
        return _round_robin_stage(db, tournament, 1, "groups", "Fase de grupos", groups, legs, names)
    stage_id = _new_stage(db, tournament, 1, "groups", "Fase de grupos", {"legs": legs, "matchups": mode})
    for index, members in enumerate(groups):
        _new_group(db, stage_id, index, names[index] if names else f"Grupo {engine.group_name(index)}", members)
    if mode == "all":
        fixtures = engine.round_robin([entry for group in groups for entry in group], legs)
    else:
        fixtures = engine.schedule(engine.cross_group_pairs(groups), legs)
    for round_no, home, away in fixtures:
        _new_match(db, stage_id, round_no, home, away)
    return stage_id


def _swiss_stage(db, tournament, seq, entries, config, rng):
    pots_count = config["pots"]
    size = len(entries) // pots_count
    pots = [entries[i * size:(i + 1) * size] for i in range(pots_count)]
    stage_id = _new_stage(db, tournament, seq, "swiss", "Fase de liga", {"pots": pots, "per_pot": config["per_pot"]})
    group_id = _new_group(db, stage_id, 0, "Fase de liga", entries)
    for round_no, home, away in engine.swiss_fixtures(pots, config["per_pot"], rng):
        _new_match(db, stage_id, round_no, home, away, group_id=group_id)
    return stage_id


def _knockout_stage(db, tournament, seq, pairs, legs, final_legs, third_place, first_round_name=None,
                    repechage=True, arrange=False):
    """O mata-mata a partir dos confrontos da primeira rodada (pairs, na ordem da
    chave). arrange (Ordem dinâmica do mata-mata, com 3 ou mais jogadores): a
    chave fica em rascunho, sem jogos, até o organizador confirmar (arrange_bracket);
    nela quem fica sem adversário passa direto (sem repescagem)."""
    arrange = bool(arrange) and sum(1 for pair in pairs for entry_id in pair if entry_id) >= ARRANGE_MIN
    if arrange:
        repechage = False
    stage_id = _new_stage(db, tournament, seq, "knockout", "Mata-mata", {
        "legs": legs, "final_legs": final_legs, "third_place": bool(third_place),
        "first_round_name": first_round_name, "repechage": bool(repechage)})
    if arrange:
        db.execute("UPDATE tournament_stages SET arranging = 1 WHERE id = ?", (stage_id,))
    _build_bracket(db, stage_id, pairs, legs, final_legs, third_place, repechage)
    return stage_id


def _build_bracket(db, stage_id, pairs, legs, final_legs, third_place, repechage=True):
    """Os confrontos (tournament_ties) da chave inteira e os jogos dos que já
    têm os dois lados (_fill_slot; com a chave em rascunho, sem os jogos).

    Confronto vazio (as duas vagas sem ninguém - Ordem dinâmica do mata-mata):
    não tem vencedor, e o confronto seguinte que só ele alimentaria também fica
    vazio. O confronto em que um dos lados vem de um vazio passa direto
    (is_bye): quem chega ao outro lado já segue para a fase seguinte (_fill_slot)."""
    rounds = (len(pairs) * 2).bit_length() - 1
    empty = {(1, position): a is None and b is None for position, (a, b) in enumerate(pairs)}
    for round_no in range(2, rounds + 1):
        for position in range(len(pairs) * 2 >> round_no):
            empty[(round_no, position)] = empty[(round_no - 1, 2 * position)] and empty[(round_no - 1, 2 * position + 1)]

    def passes(round_no, position):
        """Sem jogo nesse confronto: vazio, ou (depois da 1ª rodada) um dos lados vem de um vazio."""
        if round_no == 1:
            return None in pairs[position]
        return empty[(round_no - 1, 2 * position)] or empty[(round_no - 1, 2 * position + 1)]
    ties = {}
    for round_no in range(rounds, 0, -1):
        for position in range(len(pairs) * 2 >> round_no):
            is_final = round_no == rounds
            ties[(round_no, position)] = db.execute(
                "INSERT INTO tournament_ties (stage_id, round, position, legs, next_tie_id, next_slot, is_bye) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (stage_id, round_no, position, final_legs if is_final else legs,
                 None if is_final else ties[(round_no + 1, position // 2)],
                 None if is_final else ("a" if position % 2 == 0 else "b"),
                 int(round_no > 1 and passes(round_no, position)) or int(empty[(round_no, position)]))).lastrowid
    # Disputa de 3º só com as duas semifinais jogadas: semifinal sem jogo (quem passa
    # direto, ou a chave de 4 incompleta com repescagem) não tem perdedor; o 3º é
    # então o semifinalista eliminado com a melhor campanha (final_ranking).
    if third_place and rounds >= 2 and not (passes(rounds - 1, 0) or passes(rounds - 1, 1)):
        third = db.execute("INSERT INTO tournament_ties (stage_id, round, position, legs, is_third_place) "
                           "VALUES (?, ?, 1, 1, 1)", (stage_id, rounds)).lastrowid
        for position, slot in ((0, "a"), (1, "b")):
            db.execute("UPDATE tournament_ties SET loser_next_tie_id = ?, loser_next_slot = ? WHERE id = ?",
                       (third, slot, ties[(rounds - 1, position)]))
    for position, (entry_a, entry_b) in enumerate(pairs):
        tie_id = ties[(1, position)]
        if entry_a is None and entry_b is None:
            continue  # confronto vazio
        if entry_a is None or entry_b is None:
            winner = entry_a if entry_b is None else entry_b
            if repechage and None not in pairs[position ^ 1]:
                # Repescagem: quem sobrou não passa direto; espera o perdedor do
                # confronto vizinho (o vencedor desse jogo é o adversário seguinte).
                db.execute("UPDATE tournament_ties SET loser_next_tie_id = ?, loser_next_slot = 'b' WHERE id = ?",
                           (tie_id, ties[(1, position ^ 1)]))
                _fill_slot(db, tie_id, "a", winner)
                continue
            # Vizinho também sem adversário (ex.: 5 numa chave de 8): passa direto.
            db.execute("UPDATE tournament_ties SET entry_a = ?, is_bye = 1 WHERE id = ?", (winner, tie_id))
            _set_winner(db, _tie(db, tie_id), winner)
        else:
            _fill_slot(db, tie_id, "a", entry_a)
            _fill_slot(db, tie_id, "b", entry_b)


# --- Ordem dinâmica do mata-mata ----------------------------------------------
#
# Com a opção (settings_json ko_arrange) e 3 ou mais jogadores no mata-mata, o
# mata-mata sorteado no início (Eliminatórias) ou montado em advance (depois dos
# grupos, dos pontos corridos ou da fase de liga) fica em rascunho
# (tournament_stages.arranging = 1): os confrontos existem, mas sem jogos - não
# há o que reportar nem jogo do Ao vivo para ligar. O organizador arrasta os
# jogadores (e as vagas sem adversário) entre as posições das chaves iniciais e
# salva quantas vezes quiser; ao confirmar, a chave é montada de vez, com os
# jogos, e não muda mais. Os e-mails dos jogos saem na confirmação.

ARRANGE_MIN = 3


def arranging_stage(db, tournament):
    """A fase de mata-mata em rascunho (esperando o organizador confirmar a
    chave), ou None."""
    stages = stages_of(db, tournament["id"])
    if stages and stages[-1]["kind"] == "knockout" and stages[-1]["arranging"]:
        return stages[-1]
    return None


def bracket_pairs(db, stage_id):
    """Os confrontos da primeira rodada, na ordem da chave: [(entry_a, entry_b)],
    com None na vaga sem adversário."""
    return [(row["entry_a"], row["entry_b"]) for row in db.execute(
        "SELECT entry_a, entry_b FROM tournament_ties WHERE stage_id = ? AND round = 1 AND is_third_place = 0 "
        "ORDER BY position", (stage_id,))]


def arrange_bracket(db, tournament, slots, confirm=False):
    """O organizador muda as posições das chaves iniciais do mata-mata em
    rascunho. slots: as inscrições nas posições, na ordem da chave (2 por
    confronto, None na vaga sem jogador) - os mesmos jogadores; confronto vazio
    pode (_build_bracket), metade da chave vazia não (a final não aconteceria);
    None mantém como está. confirm: a chave fica assim de vez, com os jogos."""
    stage = arranging_stage(db, tournament)
    if tournament["status"] != "running" or stage is None:
        raise TournamentError("O chaveamento deste mata-mata já foi confirmado: as posições não mudam mais.")
    current = bracket_pairs(db, stage["id"])
    if slots is None:
        pairs = current
    else:
        if len(slots) != len(current) * 2:
            raise TournamentError("O chaveamento mudou enquanto você editava: abra o Gerenciar de novo.")
        placed = sorted(entry_id for entry_id in slots if entry_id is not None)
        if placed != sorted(entry_id for pair in current for entry_id in pair if entry_id is not None):
            raise TournamentError("O chaveamento precisa ter exatamente os jogadores classificados para o mata-mata.")
        pairs = [(slots[i], slots[i + 1]) for i in range(0, len(slots), 2)]
        half = len(slots) // 2
        if not any(slots[:half]) or not any(slots[half:]):
            raise TournamentError("Cada metade da chave precisa de pelo menos um jogador: senão a final não acontece.")
    if pairs == current and not confirm:
        return
    config = settings_of(stage)
    if confirm:
        db.execute("UPDATE tournament_stages SET arranging = 0 WHERE id = ?", (stage["id"],))
    db.execute("DELETE FROM tournament_matches WHERE stage_id = ?", (stage["id"],))
    db.execute("DELETE FROM tournament_ties WHERE stage_id = ?", (stage["id"],))
    _build_bracket(db, stage["id"], pairs, config.get("legs", 1), config.get("final_legs", 1),
                   config.get("third_place"), config.get("repechage", True))
    db.execute("UPDATE tournaments SET updated_at = ? WHERE id = ?", (now(), tournament["id"]))


def start(db, tournament, rng=random):
    if tournament["status"] != "registration":
        raise TournamentError("Abra as inscrições antes de iniciar o campeonato.")
    alone = incomplete_teams(db, tournament)
    if alone:
        raise TournamentError("Campeonato de duplas: estas equipes ainda esperam o 2º jogador: "
                              + ", ".join(team_label(e) for e in alone) + ". O campeonato só começa com todas as "
                              "equipes completas (ou remova as incompletas em Participantes).")
    missing = entries_without_team(db, tournament)
    if missing:
        raise TournamentError("Ainda sem time: " + ", ".join(e["username"] for e in missing) + ". Eles foram avisados "
                              "por e-mail para escolher; o campeonato começa quando todos tiverem time (ou remova "
                              "a inscrição deles).")
    missing = entries_without_group(db, tournament)
    if missing:
        raise TournamentError("Ainda sem grupo: " + ", ".join(e["username"] for e in missing) + ". Escolha o grupo "
                              "deles em Grupos, aqui em Gerenciar (eles também foram avisados por e-mail).")
    entries = [row["id"] for row in entries_of(db, tournament["id"])]
    config = settings_of(tournament)
    error = formats.config_error(tournament["format"], config, len(entries))
    if error:
        raise TournamentError(error)
    if tournament["team_mode"] == "draw":
        # Quem já tem time (definido pelo organizador - assign_teams) fica com ele.
        without = [row["id"] for row in entries_of(db, tournament["id"]) if not row["team_name"]]
        teams = list(available_teams(db, tournament["id"]))
        if len(teams) < len(without):
            raise TournamentError(f"A lista tem {len(teams)} times livres para {len(without)} jogadores sem time.")
        rng.shuffle(teams)
        for entry_id, team in zip(without, teams):
            db.execute("UPDATE tournament_entries SET team_id = ?, team_name = ? WHERE id = ?",
                       (team["id"], team["name"], entry_id))
    rng.shuffle(entries)  # o sorteio: ordem da tabela, grupos, potes e chave
    fmt = tournament["format"]
    if fmt in ("league", "league_knockout"):
        _round_robin_stage(db, tournament, 1, "league", "Pontos corridos", [entries], config["legs"])
    elif fmt == "world_cup":
        _group_stage(db, tournament, engine.draw_groups(entries, config["groups"], rng), config)
    elif fmt == "dynamic_groups":
        # Os grupos que os jogadores escolheram (a ordem dentro de cada um, sorteada, monta as rodadas).
        views, _ = group_views(db, tournament)
        slot_of = {entry["id"]: view["slot"] for view in views for entry in view["entries"]}
        members = [[entry_id for entry_id in entries if slot_of[entry_id] == view["slot"]] for view in views]
        needed = max(2, config["qualifiers"])
        short = [f"{view['name']} ({len(group)})" for view, group in zip(views, members) if len(group) < needed]
        if short:
            raise TournamentError(f"Cada grupo precisa de pelo menos {needed} jogadores: " + ", ".join(short) +
                                  ". Mude os jogadores de grupo em Grupos, aqui em Gerenciar.")
        _group_stage(db, tournament, members, config, [view["name"] for view in views])
    elif fmt == "ucl":
        _swiss_stage(db, tournament, 1, entries, config, rng)
    else:
        _knockout_stage(db, tournament, 1, engine.seeded_pairs(entries), config["ko_legs"],
                        config["final_legs"], config["third_place"], arrange=config.get("ko_arrange"))
    db.execute("UPDATE tournaments SET status = 'running', started_at = ?, updated_at = ? WHERE id = ?",
               (now(), now(), tournament["id"]))


# --- Reabrir as inscrições ----------------------------------------------------
#
# Campeonato iniciado sem nenhum jogo disputado (sem placar reportado, WO,
# desistência nem jogo do Ao vivo ligado): o organizador desfaz o sorteio e as
# inscrições voltam a ficar abertas - entra quem faltou (ou sai quem não vai
# jogar) e o sorteio é feito de novo ao iniciar. Os inscritos continuam com o
# que pagaram e com o time (no modo sorteio, o time sorteado fica; o
# organizador pode trocar em Participantes).

# Jogo que já conta como disputado (m = tournament_matches): placar, WO, quem
# saiu no meio ou jogo do Ao vivo ligado.
_PLAYED = ("(m.status != 'scheduled' OR m.walkover_entry_id IS NOT NULL OR m.live_session_id IS NOT NULL "
           "OR m.quitter_id IS NOT NULL OR EXISTS (SELECT 1 FROM match_reports r WHERE r.match_id = m.id) "
           "OR EXISTS (SELECT 1 FROM live_matches l WHERE l.tournament_match_id = m.id))")


def reopen_block(db, tournament):
    """Por que as inscrições deste campeonato não podem ser reabertas, ou None."""
    if tournament["status"] != "running":
        return "Só um campeonato em andamento pode ter as inscrições reabertas."
    tid = tournament["id"]
    if db.execute("SELECT count(*) FROM tournament_stages WHERE tournament_id = ?", (tid,)).fetchone()[0] > 1:
        return "O campeonato já passou da primeira fase."
    if db.execute(f"SELECT 1 FROM tournament_matches m JOIN tournament_stages s ON s.id = m.stage_id "
                  f"WHERE s.tournament_id = ? AND {_PLAYED} LIMIT 1", (tid,)).fetchone():
        return "Já há jogo com placar (ou jogo do Ao vivo ligado) neste campeonato."
    if db.execute("SELECT 1 FROM tournament_entries WHERE tournament_id = ? AND withdrawn_at IS NOT NULL",
                  (tid,)).fetchone():
        return "Um jogador já desistiu do campeonato em andamento."
    return None


def reopen_registration(db, tournament):
    """Desfaz o início (start): apaga as fases, grupos, confrontos e jogos ainda
    sem placar e volta o campeonato para inscrições abertas."""
    reason = reopen_block(db, tournament)
    if reason:
        raise TournamentError("Não dá para reabrir as inscrições: " + reason)
    tid = tournament["id"]
    stage_ids = [row["id"] for row in db.execute("SELECT id FROM tournament_stages WHERE tournament_id = ?", (tid,))]
    for stage_id in stage_ids:
        db.execute("DELETE FROM tournament_matches WHERE stage_id = ?", (stage_id,))
        db.execute("UPDATE tournament_ties SET next_tie_id = NULL, loser_next_tie_id = NULL WHERE stage_id = ?",
                   (stage_id,))
        db.execute("DELETE FROM tournament_ties WHERE stage_id = ?", (stage_id,))
        db.execute("DELETE FROM tournament_group_members WHERE group_id IN "
                   "(SELECT id FROM tournament_groups WHERE stage_id = ?)", (stage_id,))
        db.execute("DELETE FROM tournament_groups WHERE stage_id = ?", (stage_id,))
        db.execute("DELETE FROM tournament_stages WHERE id = ?", (stage_id,))
    # O aviso "está valendo" (announce.py) volta a aparecer quando o campeonato iniciar de novo.
    db.execute("DELETE FROM tournament_notices_seen WHERE tournament_id = ?", (tid,))
    db.execute("UPDATE tournaments SET status = 'registration', started_at = NULL, all_played_at = NULL, "
               "updated_at = ? WHERE id = ?", (now(), tid))


# --- Desfazer o mata-mata -----------------------------------------------------
#
# O mata-mata gerado depois dos grupos, dos pontos corridos ou da fase de liga
# (advance) sem nenhum jogo disputado: o organizador desfaz a geração. A fase
# anterior volta a ficar em andamento, completa e com os resultados como
# estavam, e o mata-mata sai de novo em "Gerar próxima fase".

def undo_advance_block(db, tournament):
    """Por que o mata-mata deste campeonato não pode ser desfeito, ou None."""
    if tournament["status"] != "running":
        return "Só um campeonato em andamento pode ter o mata-mata desfeito."
    stages = stages_of(db, tournament["id"])
    if len(stages) < 2 or stages[-1]["kind"] != "knockout":
        return "O mata-mata ainda não foi gerado."
    stage = stages[-1]
    if db.execute(f"SELECT 1 FROM tournament_matches m WHERE m.stage_id = ? AND {_PLAYED} LIMIT 1",
                  (stage["id"],)).fetchone():
        return "Já há jogo do mata-mata com placar (ou jogo do Ao vivo ligado)."
    if db.execute("SELECT 1 FROM tournament_entries WHERE tournament_id = ? AND withdrawn_at >= ?",
                  (tournament["id"], stage["created_at"])).fetchone():
        return "Um jogador desistiu depois que o mata-mata foi gerado."
    return None


def undo_advance(db, tournament):
    """Desfaz o advance: apaga a fase de mata-mata (confrontos e jogos ainda sem
    placar) e a fase anterior volta a ficar em andamento."""
    reason = undo_advance_block(db, tournament)
    if reason:
        raise TournamentError("Não dá para desfazer o mata-mata: " + reason)
    stages = stages_of(db, tournament["id"])
    stage, previous = stages[-1], stages[-2]
    db.execute("DELETE FROM tournament_matches WHERE stage_id = ?", (stage["id"],))
    db.execute("UPDATE tournament_ties SET next_tie_id = NULL, loser_next_tie_id = NULL WHERE stage_id = ?",
               (stage["id"],))
    db.execute("DELETE FROM tournament_ties WHERE stage_id = ?", (stage["id"],))
    db.execute("DELETE FROM tournament_stages WHERE id = ?", (stage["id"],))
    db.execute("UPDATE tournament_stages SET status = 'running' WHERE id = ?", (previous["id"],))
    # As duplas do grupo saem com o mata-mata (advance forma de novo).
    db.execute("UPDATE tournament_entries SET pair_entry_id = NULL WHERE tournament_id = ?", (tournament["id"],))
    db.execute("UPDATE tournaments SET updated_at = ? WHERE id = ?", (now(), tournament["id"]))


# --- Mata-mata: confrontos ----------------------------------------------------

def _tie(db, tie_id):
    return db.execute("SELECT * FROM tournament_ties WHERE id = ?", (tie_id,)).fetchone()


def _fill_slot(db, tie_id, slot, entry_id):
    db.execute(f"UPDATE tournament_ties SET entry_{slot} = ? WHERE id = ?", (entry_id, tie_id))
    tie = _tie(db, tie_id)
    # Chave em rascunho (Ordem dinâmica do mata-mata): sem jogos até a confirmação.
    arranging = db.execute("SELECT arranging FROM tournament_stages WHERE id = ?", (tie["stage_id"],)).fetchone()[0]
    if tie["is_bye"] and tie["round"] > 1:
        # O outro lado vem de um confronto vazio (_build_bracket): quem chegou já passa.
        _set_winner(db, tie, entry_id)
        return
    if tie["entry_a"] and tie["entry_b"] and not arranging:
        a, b = tie["entry_a"], tie["entry_b"]
        if tie["legs"] == 1:
            _new_match(db, tie["stage_id"], tie["round"], a, b, tie_id=tie_id)
        else:
            # O melhor colocado (entry_a) decide em casa.
            _new_match(db, tie["stage_id"], tie["round"], b, a, tie_id=tie_id, leg=1)
            _new_match(db, tie["stage_id"], tie["round"], a, b, tie_id=tie_id, leg=2)
        _walkover_tie(db, tie)


def _clear_slot(db, tie_id, slot):
    tie = _tie(db, tie_id)
    if tie["is_bye"] and tie["round"] > 1 and tie["winner_entry_id"] and tie["next_tie_id"]:
        # Confronto que passa direto (o outro lado é vazio): quem tinha passado sai do seguinte também.
        if _has_results(db, tie["next_tie_id"]):
            raise TournamentError("Esse resultado muda quem avançou, mas o confronto seguinte já tem resultado. "
                                  "Corrija primeiro o resultado da fase seguinte.")
        _clear_slot(db, tie["next_tie_id"], tie["next_slot"])
    db.execute("DELETE FROM tournament_matches WHERE tie_id = ?", (tie_id,))
    db.execute(f"UPDATE tournament_ties SET entry_{slot} = NULL, winner_entry_id = NULL WHERE id = ?", (tie_id,))


def _has_results(db, tie_id):
    return db.execute("SELECT 1 FROM tournament_matches WHERE tie_id = ? AND status = 'confirmed'",
                      (tie_id,)).fetchone() is not None


def _set_winner(db, tie, winner):
    """Grava o vencedor e leva vencedor/perdedor para os próximos confrontos."""
    if tie["winner_entry_id"] == winner:
        return
    for target in (tie["next_tie_id"], tie["loser_next_tie_id"]):
        if target and _has_results(db, target):
            raise TournamentError("Esse resultado muda quem avançou, mas o confronto seguinte já tem resultado. "
                                  "Corrija primeiro o resultado da fase seguinte.")
    if tie["next_tie_id"] and tie["winner_entry_id"]:
        _clear_slot(db, tie["next_tie_id"], tie["next_slot"])
    if tie["loser_next_tie_id"] and tie["winner_entry_id"]:
        _clear_slot(db, tie["loser_next_tie_id"], tie["loser_next_slot"])
    db.execute("UPDATE tournament_ties SET winner_entry_id = ? WHERE id = ?", (winner, tie["id"]))
    if winner is None:
        return
    if tie["next_tie_id"]:
        _fill_slot(db, tie["next_tie_id"], tie["next_slot"], winner)
    if tie["loser_next_tie_id"] and not tie["is_bye"]:
        loser = tie["entry_b"] if winner == tie["entry_a"] else tie["entry_a"]
        _fill_slot(db, tie["loser_next_tie_id"], tie["loser_next_slot"], loser)


def _results(rows):
    return [engine.Result(r["home_entry_id"], r["away_entry_id"], r["home_goals"], r["away_goals"],
                          r["walkover_entry_id"]) for r in rows]


def tie_matches(db, tie_id):
    return db.execute("SELECT * FROM tournament_matches WHERE tie_id = ? ORDER BY leg", (tie_id,)).fetchall()


def stage_tiebreak(db, stage_id):
    """A opção de desempate do mata-mata (formats.TIEBREAKS) do campeonato da fase."""
    row = db.execute("SELECT t.settings_json FROM tournaments t JOIN tournament_stages s ON s.tournament_id = t.id "
                     "WHERE s.id = ?", (stage_id,)).fetchone()
    return formats.tiebreak(settings_of(row) if row else {})


def needs_pens(db, match):
    """O jogo tem pênaltis? Só o jogo de desempate do confronto (decider): o
    do modo Pênaltis sempre, a nova partida quando a opção do campeonato tem
    pênaltis (e o placar dela empatar). O confronto empatado não usa mais os
    pênaltis do último jogo - nasce o desempate (_sync_deciders)."""
    if not match["tie_id"] or not match["decider"]:
        return False
    return match["decider"] == "pk" or stage_tiebreak(db, match["stage_id"])["pens"]


def other_legs_goals(db, match):
    """Gols já confirmados nos outros jogos do confronto, como (mandante, visitante)
    deste jogo: a tela só mostra os pênaltis se o agregado com este placar empatar.
    No jogo de desempate, só o placar dele conta: (0, 0)."""
    home = away = 0
    if match["tie_id"] and match["decider"]:
        return home, away
    for other in tie_matches(db, match["tie_id"]) if match["tie_id"] else ():
        if other["id"] != match["id"] and other["status"] == "confirmed" and not other["decider"]:
            same = other["home_entry_id"] == match["home_entry_id"]
            home += other["home_goals"] if same else other["away_goals"]
            away += other["away_goals"] if same else other["home_goals"]
    return home, away


# --- Mata-mata: desempate (formats.TIEBREAKS) ---------------------------------
#
# O confronto que termina empatado (o agregado da ida e volta, ou o jogo único)
# ganha um jogo de desempate (tournament_matches.decider, leg depois dos do
# confronto): no modo Pênaltis do jogo ('pk' - só os pênaltis valem) ou uma nova
# partida ('match' - vence quem fizer mais gols e, empatada, os pênaltis quando a
# opção os tem). Desempate empatado sem vencedor = outro desempate, até alguém
# vencer. Um placar corrigido que desfaz o empate apaga os desempates sem resultado.

def deciders_of(matches):
    """Os jogos de desempate do confronto (de tie_matches), na ordem."""
    return [m for m in matches if m["decider"]]


def decider_winner(match):
    """Quem venceu o jogo de desempate confirmado (inscrição), ou None (empatou
    sem pênaltis: vem outro desempate)."""
    if match["walkover_entry_id"]:
        return match["away_entry_id"] if match["walkover_entry_id"] == match["home_entry_id"] else match["home_entry_id"]
    if match["decider"] != "pk" and match["home_goals"] != match["away_goals"]:
        return match["home_entry_id"] if match["home_goals"] > match["away_goals"] else match["away_entry_id"]
    if match["home_pens"] is not None and match["away_pens"] is not None and match["home_pens"] != match["away_pens"]:
        return match["home_entry_id"] if match["home_pens"] > match["away_pens"] else match["away_entry_id"]
    return None


PK_MENU = "no jogo, a 2ª opção da partida (Pênaltis / Penales / Penalti)"


def decider_instructions(choice):
    """Como jogar o desempate (formats.TIEBREAKS), em uma frase: o modo Pênaltis
    do jogo ou as opções da nova partida."""
    if choice["pk"]:
        return PK_MENU
    return "no jogo: " + formats.settings_text(choice["settings"])


def tie_notice(db, match):
    """O confronto do jogo terminou empatado e ganhou desempate: {"text": o aviso
    ("Empate no agregado (5 x 5): decisão por ... - ..."), "aggregate": os gols do
    confronto do ponto de vista do jogo (mandante, visitante), "decider": o jogo de
    desempate ainda sem resultado (ou None), "count": quantos desempates}. None sem desempate."""
    if not match["tie_id"]:
        return None
    matches = tie_matches(db, match["tie_id"])
    deciders = deciders_of(matches)
    if not deciders:
        return None
    home = away = 0
    regular = [m for m in matches if not m["decider"]]
    for m in regular:
        same = m["home_entry_id"] == match["home_entry_id"]
        home += (m["home_goals"] if same else m["away_goals"]) or 0
        away += (m["away_goals"] if same else m["home_goals"]) or 0
    choice = stage_tiebreak(db, match["stage_id"])
    label = choice["label"][0].lower() + choice["label"][1:]
    where = "Empate no agregado" if len(regular) > 1 else "Empate no jogo"
    pending = next((d for d in deciders if d["status"] != "confirmed"), None)
    text = f"{where} ({home} x {away}): {label}"
    if pending is not None:
        text += f" - {decider_instructions(choice)}."
    return {"text": text, "aggregate": (home, away), "decider": pending, "count": len(deciders)}


def sync_reported_tie(db, match_id):
    """Um placar do jogo foi reportado, contestado ou retirado (reports.log): o
    desempate do confronto nasce (ou sai) já com os placares reportados."""
    row = db.execute("SELECT tie_id FROM tournament_matches WHERE id = ?", (match_id,)).fetchone()
    if row is not None and row["tie_id"]:
        _sync_deciders(db, _tie(db, row["tie_id"]), strict=False)


def _effective(db, match):
    """O placar que vale para o desempate nascer: o confirmado ou, ainda sem
    confirmação, o reportado (o lido do jogo ou o de um jogador) - os dois
    jogam o desempate logo depois, sem esperar as 24 h. Result, ou None sem
    placar; "disputed" se está contestado (o organizador decide: nada muda)."""
    if match["status"] == "confirmed":
        return _results([match])[0]
    if match["status"] == "disputed":
        return "disputed"
    if match["status"] == "reported":
        row = db.execute("SELECT home_goals, away_goals FROM match_reports WHERE match_id = ? AND action = 'report' "
                         "ORDER BY id DESC LIMIT 1", (match["id"],)).fetchone()
        if row is not None and row["home_goals"] is not None:
            return engine.Result(match["home_entry_id"], match["away_entry_id"], row["home_goals"], row["away_goals"])
    return None


def _sync_deciders(db, tie, strict=True):
    """Quem venceu o confronto (ou None) e os jogos de desempate certos para ele:
    o confronto com os jogos todos com placar (confirmado ou reportado -
    _effective) e empatado ganha o próximo desempate; os que sobram (um placar
    corrigido desfez o empate ou decidiu um desempate anterior) saem. O vencedor
    só sai dos placares confirmados. Desempate que sobra com resultado: strict
    (o organizador mudou um placar) = TournamentError; sem strict (um reporte
    mudou - sync_reported_tie) ele fica."""
    matches = tie_matches(db, tie["id"])
    regular = [m for m in matches if not m["decider"]]
    deciders = deciders_of(matches)
    effective = [_effective(db, m) for m in regular]
    if "disputed" in effective:
        return None
    all_confirmed = all(m["status"] == "confirmed" for m in regular)
    winner, needed = None, 0
    if regular and None not in effective:
        # Pênaltis no último jogo: os de antes do desempate (placar já gravado assim).
        last = regular[-1]
        pens = (last["home_pens"], last["away_pens"]) if all_confirmed and last["home_pens"] is not None else None
        leader = engine.tie_outcome(tie["entry_a"], tie["entry_b"], tie["legs"], effective, pens)
        if leader is not None:
            winner = leader if all_confirmed else None
        else:
            needed = len(deciders) + 1
            for index, decider in enumerate(deciders):
                if decider["status"] != "confirmed":
                    needed = index + 1
                    break
                if decider_winner(decider) is not None:
                    winner = decider_winner(decider) if all_confirmed else None
                    needed = index + 1
                    break
    for index, decider in enumerate(deciders[needed:], needed + 1):
        if decider["status"] == "confirmed":
            if not strict:
                continue
            raise TournamentError(f"Esse resultado muda o desempate do confronto, mas o desempate {index} já tem "
                                  "resultado. Apague primeiro o resultado dele.")
        db.execute("DELETE FROM tournament_matches WHERE id = ?", (decider["id"],))
    if needed > len(deciders):
        choice = stage_tiebreak(db, tie["stage_id"])
        last_leg = max(m["leg"] for m in matches)
        # O melhor colocado (entry_a) é o mandante do desempate, como na volta.
        _new_match(db, tie["stage_id"], tie["round"], tie["entry_a"], tie["entry_b"], tie_id=tie["id"],
                   leg=last_leg + 1, decider="pk" if choice["pk"] else "match")
    return winner


# --- Resultados e W$ por jogo -------------------------------------------------

def _pay_match(db, tournament, match):
    match_id, version = match["id"], match["result_version"]
    nets = db.execute("SELECT player_id, SUM(amount_cents) AS net FROM wallet_entries WHERE match_id = ? "
                      "GROUP BY player_id", (match_id,)).fetchall()
    for row in nets:
        if row["net"]:
            post(db, row["player_id"], -row["net"], "estorno", f"estorno:partida:{match_id}:v{version}:{row['player_id']}",
                 tournament_id=tournament["id"], match_id=match_id, note=tournament["name"], allow_negative=True)
    # Premiação para artilheiro e assistência: o W$ de vitória/empate não vai para o
    # jogador, e o débito da derrota sai dele para o bônus do campeonato (bonus_cents).
    to_bonus = bool(tournament["scorer_prize"])
    bonus = 0
    # O desempate só de pênaltis (decider 'pk') não é um jogo: sem W$ (como os pênaltis).
    if match["status"] == "confirmed" and match["decider"] != "pk":
        for side, scored, conceded in (("home", match["home_goals"], match["away_goals"]),
                                       ("away", match["away_goals"], match["home_goals"])):
            kind = "vitoria" if scored > conceded else "empate" if scored == conceded else "derrota"
            amount = setting(db, "torneios_" + kind)
            # (Campeonato de duplas e dupla do grupo: o W$ do jogo vale para cada um dos dois, como no individual.)
            for player_id in side_players(db, match, side):
                ensure_wallet(db, player_id)
                ref_key = f"partida:{match_id}:v{version}:{player_id}"
                if amount > 0:
                    if to_bonus:
                        bonus += amount
                    else:
                        post(db, player_id, amount, kind, ref_key, tournament_id=tournament["id"], match_id=match_id,
                             note=tournament["name"])
                elif amount < 0:
                    # Débito por derrota: só até zerar o saldo, nunca negativo. Zerou: marca para
                    # avisar o jogador e a administração (notify.empty_wallets, depois do commit).
                    balance = db.execute("SELECT wallet_cents FROM players WHERE id = ?", (player_id,)).fetchone()[0]
                    debit = max(amount, -balance)
                    if debit < 0 and post(db, player_id, debit, kind, ref_key, tournament_id=tournament["id"],
                                          match_id=match_id, note=tournament["name"]):
                        if to_bonus:
                            bonus -= debit
                        if debit == -balance:
                            db.execute("UPDATE players SET wallet_empty_pending = 1 WHERE id = ?", (player_id,))
    db.execute("UPDATE tournament_matches SET bonus_cents = ? WHERE id = ?", (bonus, match_id))


def record_result(db, tournament, match_id, home_goals, away_goals, home_pens=None, away_pens=None, walkover=None):
    """Grava (ou corrige) o placar de um jogo, paga o W$ do jogo (estornando o
    resultado anterior, se havia) e, no mata-mata, avança o vencedor.
    walkover: a inscrição que perdeu por WO (_record_walkover); qualquer outro
    placar gravado no jogo (correção do organizador) deixa de ser WO."""
    match = db.execute(
        "SELECT m.*, s.status AS stage_status, s.tournament_id FROM tournament_matches m "
        "JOIN tournament_stages s ON s.id = m.stage_id WHERE m.id = ?", (match_id,)).fetchone()
    if match is None or match["tournament_id"] != tournament["id"]:
        raise TournamentError("Jogo não encontrado.")
    if tournament["status"] != "running":
        raise TournamentError("O campeonato não está em andamento.")
    if match["stage_status"] != "running":
        raise TournamentError("Esta fase já foi encerrada: os resultados dela não podem mais mudar.")
    for value in (home_goals, away_goals):
        if value is None or not 0 <= value <= 99:
            raise TournamentError("Placar inválido.")
    if not needs_pens(db, match) or walkover is not None:
        home_pens = away_pens = None
    elif match["decider"] == "pk":
        # Desempate no modo Pênaltis: só os pênaltis valem (o placar fica 0 x 0).
        home_goals = away_goals = 0
        if home_pens is None or away_pens is None:
            raise TournamentError("Desempate por pênaltis: informe o placar dos pênaltis.")
    elif home_goals != away_goals or home_pens is None or away_pens is None:
        # Nova partida decidida no tempo de jogo (ou empatada sem pênaltis: vem outro desempate).
        home_pens = away_pens = None
    if home_pens is not None and home_pens == away_pens:
        raise TournamentError("Os pênaltis não podem terminar empatados.")
    db.execute(
        "UPDATE tournament_matches SET home_goals = ?, away_goals = ?, home_pens = ?, away_pens = ?, "
        "status = 'confirmed', result_version = result_version + 1, confirmed_at = ?, updated_at = ?, "
        "walkover_entry_id = ? WHERE id = ?",
        (home_goals, away_goals, home_pens, away_pens, now(), now(), walkover, match_id))
    _pay_match(db, tournament, db.execute("SELECT * FROM tournament_matches WHERE id = ?", (match_id,)).fetchone())
    if match["tie_id"]:
        tie = _tie(db, match["tie_id"])
        legs = [m for m in tie_matches(db, tie["id"]) if not m["decider"]]
        if all(m["status"] == "confirmed" for m in legs):
            goals = {tie["entry_a"]: 0, tie["entry_b"]: 0}
            for m in legs:
                goals[m["home_entry_id"]] += m["home_goals"]
                goals[m["away_entry_id"]] += m["away_goals"]
            if goals[tie["entry_a"]] != goals[tie["entry_b"]]:
                # Decidido no tempo normal: pênaltis gravados antes do desempate não valem.
                db.execute("UPDATE tournament_matches SET home_pens = NULL, away_pens = NULL WHERE tie_id = ? "
                           "AND decider IS NULL", (tie["id"],))
        _set_winner(db, tie, _sync_deciders(db, _tie(db, tie["id"])))
    db.execute("UPDATE tournaments SET updated_at = ? WHERE id = ?", (now(), tournament["id"]))


def clear_result(db, tournament, match_id):
    """Apaga o placar de um jogo (lançado por engano), estornando o W$."""
    match = db.execute(
        "SELECT m.*, s.status AS stage_status, s.tournament_id FROM tournament_matches m "
        "JOIN tournament_stages s ON s.id = m.stage_id WHERE m.id = ?", (match_id,)).fetchone()
    if match is None or match["tournament_id"] != tournament["id"] or match["status"] != "confirmed":
        raise TournamentError("Jogo não encontrado ou sem resultado.")
    if match["stage_status"] != "running" or tournament["status"] != "running":
        raise TournamentError("Esta fase já foi encerrada: os resultados dela não podem mais mudar.")
    if match["tie_id"]:
        _set_winner(db, _tie(db, match["tie_id"]), None)
    db.execute("UPDATE tournament_matches SET home_goals = NULL, away_goals = NULL, home_pens = NULL, "
               "away_pens = NULL, status = 'scheduled', result_version = result_version + 1, confirmed_at = NULL, "
               "walkover_entry_id = NULL, updated_at = ? WHERE id = ?", (now(), match_id))
    _pay_match(db, tournament, db.execute("SELECT * FROM tournament_matches WHERE id = ?", (match_id,)).fetchone())
    if match["tie_id"]:
        # Sem esse placar, o confronto não está mais empatado: saem os desempates seguintes.
        _sync_deciders(db, _tie(db, match["tie_id"]))


# --- Classificação, avanço de fase e encerramento ----------------------------

def group_tables(db, stage_id, provisional=None):
    """[(grupo, classificação)] de uma fase de liga/grupos/suíça. provisional
    = {jogo: (gols do mandante, do visitante)} de jogos ainda não confirmados
    que entram na conta (depois dos confirmados); cada linha diz em
    "provisional" quantos deles somou. Os cartões dos jogos confirmados da
    fase (live.stage_cards) desempatam e vão em "yellow"/"red" de cada linha."""
    from ..live import stage_cards
    cards = stage_cards(db, stage_id)
    discipline = {entry: total["points"] for entry, total in cards.items()}
    tables = []
    # Os jogos da fase em que um dos lados é do grupo: dentro do grupo e, com o
    # confronto entre outros grupos ou entre todos, também os contra os outros
    # grupos (que contam só para o lado do grupo - engine.standings partial).
    confirmed = db.execute("SELECT * FROM tournament_matches WHERE stage_id = ? AND status = 'confirmed' "
                           "ORDER BY round, confirmed_at", (stage_id,)).fetchall()
    open_matches = db.execute("SELECT * FROM tournament_matches WHERE stage_id = ? AND status != 'confirmed' "
                              "ORDER BY round, id", (stage_id,)).fetchall() if provisional else []
    for group in db.execute("SELECT * FROM tournament_groups WHERE stage_id = ? ORDER BY seq", (stage_id,)):
        members = [row["entry_id"] for row in db.execute(
            "SELECT entry_id FROM tournament_group_members WHERE group_id = ? ORDER BY draw_order", (group["id"],))]
        ids = set(members)
        played = [m for m in confirmed if m["home_entry_id"] in ids or m["away_entry_id"] in ids]
        extra = []
        for match in open_matches:
            if match["id"] in provisional and (match["home_entry_id"] in ids or match["away_entry_id"] in ids):
                home_goals, away_goals = provisional[match["id"]]
                extra.append(engine.Result(match["home_entry_id"], match["away_entry_id"], home_goals, away_goals))
        table = engine.standings(members, _results(played) + extra, discipline, partial=True)
        for row in table:
            row["provisional"] = sum(row["entry_id"] in (r.home, r.away) for r in extra)
            total = cards.get(row["entry_id"], {})
            row["yellow"], row["red"] = total.get("yellow", 0), total.get("red", 0)
        tables.append((group, table))
    return tables


# Somar pontos do grupo (settings_json group_points): as colunas da tabela que a
# classificação dos grupos soma.
_GROUP_SUMS = ("played", "won", "drawn", "lost", "goals_for", "goals_against", "goal_diff", "points", "yellow", "red",
               "discipline", "provisional")


def group_ranking(tables):
    """Somar pontos do grupo: cada grupo da fase (tables = group_tables, já com os
    placares provisórios, se houver) como a soma dos seus jogadores - {"group",
    "position", "players" e as colunas de _GROUP_SUMS} -, na ordem da
    classificação: pontos, vitórias, saldo, gols pró, cartões e a ordem dos grupos."""
    rows = []
    for index, (group, table) in enumerate(tables):
        row = {"group": group, "index": index, "players": len(table)}
        for key in _GROUP_SUMS:
            row[key] = sum(item.get(key) or 0 for item in table)
        rows.append(row)
    rows.sort(key=lambda row: (-row["points"], -row["won"], -row["goal_diff"], -row["goals_for"], row["discipline"],
                               row["index"]))
    for position, row in enumerate(rows, 1):
        row["position"] = position
    return rows


def _group_pairs(db, tables, config):
    """Gera as duplas do grupo (advance): o 1º e o 2º de cada grupo (tables sem
    quem desistiu) - a inscrição do 2º passa a apontar para a do 1º
    (pair_entry_id). Devolve as inscrições das duplas (as dos 1ºs) na ordem das
    cabeças de chave: a classificação dos grupos (Somar pontos do grupo) ou, sem
    ela, a campanha somada dos dois. Grupo com um jogador só (o outro desistiu)
    vai com ele sozinho; grupo sem ninguém fica de fora."""
    order = {row["index"]: row["position"] for row in group_ranking(tables)} if config.get("group_points") else {}
    ranked = []
    for index, (_, table) in enumerate(tables):
        top = table[:formats.DOUBLES_QUALIFIERS]
        if not top:
            continue
        lead = top[0]["entry_id"]
        for row in top[1:]:
            db.execute("UPDATE tournament_entries SET pair_entry_id = ? WHERE id = ?", (lead, row["entry_id"]))
        total = lambda key: sum(row[key] for row in top)
        ranked.append((order.get(index, 0), -total("points"), -total("won"), -total("goal_diff"), -total("goals_for"),
                       total("discipline"), index, lead))
    if len(ranked) < 2:
        raise TournamentError("Fase em duplas no mata-mata: são precisas pelo menos 2 duplas (2 grupos com jogadores).")
    return [item[-1] for item in sorted(ranked)]


def stage_complete(db, stage):
    if stage["kind"] != "knockout":
        return db.execute("SELECT 1 FROM tournament_matches WHERE stage_id = ? AND status != 'confirmed'",
                          (stage["id"],)).fetchone() is None
    final_round = db.execute("SELECT MAX(round) FROM tournament_ties WHERE stage_id = ?", (stage["id"],)).fetchone()[0]
    return db.execute("SELECT 1 FROM tournament_ties WHERE stage_id = ? AND round = ? AND winner_entry_id IS NULL",
                      (stage["id"], final_round)).fetchone() is None


def has_next_stage(tournament, stage):
    return (tournament["format"] in (*formats.GROUPED, "ucl", "league_knockout")
            and stage["kind"] != "knockout")


def advance(db, tournament):
    """Encerra a fase atual (os resultados dela ficam travados) e sorteia /
    monta a próxima a partir da classificação."""
    stage = stages_of(db, tournament["id"])[-1]
    if tournament["status"] != "running" or not has_next_stage(tournament, stage):
        raise TournamentError("Não há próxima fase para gerar.")
    if not stage_complete(db, stage):
        raise TournamentError("Ainda há jogos sem resultado nesta fase.")
    config = settings_of(tournament)
    # Quem desistiu (withdraw_running) não se classifica: a vaga fica com o
    # próximo da tabela (o suplente).
    gone = withdrawn_ids(db, tournament["id"])
    tables = [(group, [row for row in table if row["entry_id"] not in gone])
              for group, table in group_tables(db, stage["id"])]

    def bracket(seeded, group_of=None):
        # Classificados em 3/4 da chave: repescagem 1º x 3º, com o 2º esperando o
        # perdedor (engine.repechage_pairs). Na Ordem dinâmica do mata-mata não há
        # repescagem (quem fica sem adversário passa direto): as vagas ficam com os
        # melhores, como nos outros casos.
        if not (config.get("ko_arrange") and len(seeded) >= ARRANGE_MIN):
            pairs = engine.repechage_pairs(seeded, group_of)
            if pairs:
                return pairs
        # Depois dos grupos (group_of), sem confronto entre gente do mesmo grupo na 1ª rodada quando dá.
        return engine.seeded_pairs(seeded, group_of)
    if stage["kind"] == "swiss":
        table = tables[0][1]
        seeded = [row["entry_id"] for row in table[:config["direct"] * 3]]
        pairs, first_round_name = engine.seeded_pairs(seeded), "Playoff"
    elif stage["kind"] == "league":
        # Pontos corridos + mata-mata: os N primeiros da tabela, 1º x último classificado...
        seeded = [row["entry_id"] for row in tables[0][1][:config["playoff_qualifiers"]]]
        pairs, first_round_name = bracket(seeded), None
    elif has_ko_pairs(tournament):
        # Fase em duplas só no mata-mata: uma dupla por grupo (o 1º e o 2º), uma contra a outra.
        pairs, first_round_name = bracket(_group_pairs(db, tables, config)), None
    else:
        qualifiers = config["qualifiers"]
        groups = len(tables)
        # Grupos em jogo único: cruzamento da Copa do Mundo quando a chave fecha.
        # Em ida e volta (ou sem fechar a chave), pela campanha, como na Libertadores.
        if (tournament["format"] in formats.GROUPED and config.get("group_legs", 1) == 1 and qualifiers == 2
                and groups >= 2
                and groups & (groups - 1) == 0 and all(len(table) >= 2 for _, table in tables)):
            pairs = engine.cross_pairs([[row["entry_id"] for row in table] for _, table in tables])
        else:
            # Classificados ordenados por colocação no grupo e depois campanha
            # (estilo Libertadores: 1ºs contra 2ºs, melhor campanha decide em casa;
            # depois os cartões, como na tabela), sem confronto entre gente do mesmo
            # grupo na 1ª rodada (engine.seeded_pairs com group_of): com 2 grupos, 1º A
            # x 2º B e 1º B x 2º A. Com 3 por grupo numa chave de 3/4, 1ºs x 3ºs e os
            # 2ºs na repescagem, também sem cruzar gente do mesmo grupo.
            ranked = sorted((row["position"], -row["points"], -row["goal_diff"], -row["goals_for"], -row["won"],
                             row["discipline"], index, row["entry_id"])
                            for index, (_, table) in enumerate(tables) for row in table[:qualifiers])
            pairs = bracket([item[-1] for item in ranked], {item[-1]: item[-2] for item in ranked})
        first_round_name = None
    db.execute("UPDATE tournament_stages SET status = 'done' WHERE id = ?", (stage["id"],))
    # Na Liga dos Campeões os primeiros passam direto por mérito (não há repescagem).
    _knockout_stage(db, tournament, stage["seq"] + 1, pairs, config["ko_legs"], config["final_legs"],
                    config["third_place"], first_round_name, repechage=stage["kind"] != "swiss",
                    arrange=config.get("ko_arrange"))


def final_ranking(db, tournament):
    """Ids das inscrições em 1º, 2º e 3º (menos se não houver). Quem desistiu
    (withdraw_running) fica fora do pódio e do prêmio: os de baixo sobem."""
    gone = withdrawn_ids(db, tournament["id"])
    return [entry_id for entry_id in _final_ranking(db, tournament) if entry_id not in gone][:3]


def _final_ranking(db, tournament):
    stage = stages_of(db, tournament["id"])[-1]
    if stage["kind"] != "knockout":
        return [row["entry_id"] for row in group_tables(db, stage["id"])[0][1]]
    final_round = db.execute("SELECT MAX(round) FROM tournament_ties WHERE stage_id = ?", (stage["id"],)).fetchone()[0]
    final = db.execute("SELECT * FROM tournament_ties WHERE stage_id = ? AND round = ? AND is_third_place = 0",
                       (stage["id"], final_round)).fetchone()
    winner = final["winner_entry_id"]
    ranking = [winner, final["entry_b"] if winner == final["entry_a"] else final["entry_a"]]
    third = db.execute("SELECT winner_entry_id FROM tournament_ties WHERE stage_id = ? AND is_third_place = 1",
                       (stage["id"],)).fetchone()
    if third:
        ranking.append(third["winner_entry_id"])
        return ranking
    # Sem disputa de 3º: melhor campanha no torneio entre os eliminados na semifinal.
    semis = db.execute("SELECT * FROM tournament_ties WHERE stage_id = ? AND round = ? AND is_bye = 0",
                       (stage["id"], final_round - 1)).fetchall()
    # Com repescagem, quem perdeu a semifinal pode ter ido à final por ela.
    losers = sorted({t["entry_b"] if t["winner_entry_id"] == t["entry_a"] else t["entry_a"] for t in semis}
                    - set(ranking))
    if len(losers) == 1:
        ranking.append(losers[0])
    elif losers:
        played = db.execute(
            "SELECT m.* FROM tournament_matches m JOIN tournament_stages s ON s.id = m.stage_id "
            "WHERE s.tournament_id = ? AND m.status = 'confirmed'", (tournament["id"],)).fetchall()
        ranking.append(engine.standings(sorted(losers), _results(played))[0]["entry_id"])
    return ranking


def finish(db, tournament):
    """Encerra o torneio e paga o prêmio (as inscrições) aos 3 primeiros."""
    if tournament["status"] != "running":
        raise TournamentError("O campeonato não está em andamento.")
    stage = stages_of(db, tournament["id"])[-1]
    if has_next_stage(tournament, stage):
        raise TournamentError("Gere a próxima fase antes de encerrar.")
    if not stage_complete(db, stage):
        raise TournamentError("Ainda há jogos sem resultado.")
    ranking = final_ranking(db, tournament)
    shares = engine.split_prize(prize_pool(db, tournament["id"]), engine.parse_split(tournament["prize_split"]),
                                len(ranking))
    mates = pair_mates(db, tournament["id"])
    for position, entry_id in enumerate(ranking, 1):
        entry = db.execute("SELECT * FROM tournament_entries WHERE id = ?", (entry_id,)).fetchone()
        db.execute("UPDATE tournament_entries SET final_position = ? WHERE id = ?", (position, entry_id))
        mate = mates.get(entry_id)
        if mate is not None:
            # Dupla do grupo: os dois ficam com a colocação (troféus, histórico) e dividem o prêmio.
            db.execute("UPDATE tournament_entries SET final_position = ? WHERE id = ?", (position, mate["id"]))
            entry = dict(entry, partner_id=mate["player_id"])
        if position <= len(shares) and shares[position - 1]:
            # (Campeonato de duplas e dupla do grupo: metade para cada jogador.)
            _post_to_entry(db, entry, shares[position - 1], "premio", f"premio:{tournament['id']}:{position}",
                           tournament_id=tournament["id"], note=f"{position}º lugar - {tournament['name']}")
    if tournament["scorer_prize"]:
        pay_scorer_prize(db, tournament)
    db.execute("UPDATE tournament_stages SET status = 'done' WHERE id = ?", (stage["id"],))
    db.execute("UPDATE tournaments SET status = 'finished', finished_at = ?, updated_at = ? WHERE id = ?",
               (now(), now(), tournament["id"]))


# --- Premiação para artilheiro e assistência ------------------------------------
#
# Com tournaments.scorer_prize, o W$ dos jogos (vitória/empate, pago pelo WE Camp,
# e o débito da derrota, tirado do perdedor) vira o bônus do campeonato
# (tournament_matches.bonus_cents - _pay_match). No fim (finish), metade vai para o
# artilheiro e metade para o líder de assistências (a sobra de um centavo da
# metade fica com o artilheiro). Valem os gols lidos do jogo pelo RetroArch
# TIERES nas partidas com os dois jogadores logados no Kaillera (a artilharia do
# campeonato - live.tournament_scorers): quem não joga assim não entra na
# disputa. Quem desistiu também não. Empate no 1º lugar: a metade é dividida
# igualmente entre os empatados (os jogadores do WE Camp - dois jogadores do jogo
# do mesmo inscrito contam uma vez); a sobra da divisão vai para quem foi mais
# longe no campeonato (progress_order). Sem gols ou sem assistências lidos, aquela
# metade não é paga.

def progress_order(db, tournament):
    """Todas as inscrições, de quem foi mais longe no campeonato para quem ficou
    antes: o pódio (a classificação final, completa nos pontos corridos/grupos),
    depois a última fase em que jogou e a rodada do mata-mata a que chegou e, por
    fim, as regras de desempate da classificação (engine.standings) em todos os
    jogos confirmados."""
    tournament_id = tournament["id"]
    entries = [row["id"] for row in entries_of(db, tournament_id)]
    played = db.execute(
        "SELECT m.*, s.seq AS stage_seq, s.kind AS stage_kind FROM tournament_matches m "
        "JOIN tournament_stages s ON s.id = m.stage_id WHERE s.tournament_id = ? AND m.status = 'confirmed' "
        "ORDER BY COALESCE(m.confirmed_at, m.updated_at), m.id", (tournament_id,)).fetchall()
    overall = {row["entry_id"]: index for index, row in enumerate(engine.standings(entries, _results(played)))}
    reach = {}
    for match in played:
        step = (match["stage_seq"], match["round"] if match["stage_kind"] == "knockout" else 0)
        for entry_id in (match["home_entry_id"], match["away_entry_id"]):
            reach[entry_id] = max(reach.get(entry_id, (0, 0)), step)
    # O pódio só existe com a última fase completa (antes disso: a prévia da página).
    stage = stages_of(db, tournament_id)[-1] if played else None
    final = stage is not None and not has_next_stage(tournament, stage) and stage_complete(db, stage)
    podium = {entry_id: index for index, entry_id in enumerate(_final_ranking(db, tournament) if final else [])}
    return sorted(entries, key=lambda e: (podium.get(e, len(podium)), tuple(-v for v in reach.get(e, (0, 0))),
                                          overall.get(e, len(overall))))


def _split_among(amount, winners, order):
    """[(inscrição, valor)]: amount em partes iguais entre winners; a sobra da
    divisão vai para quem deles está primeiro em order."""
    if not winners or amount <= 0:
        return []
    winners = sorted(winners, key=lambda e: order.index(e) if e in order else len(order))
    share, rest = divmod(amount, len(winners))
    return [(entry_id, share + (rest if index == 0 else 0)) for index, entry_id in enumerate(winners)]


def scorer_prize_plan(db, tournament):
    """O que a Premiação para artilheiro e assistência paga (ou pagaria, se o
    campeonato acabasse agora): {"bonus": total, "scorers": [(inscrição, valor)],
    "assists": [(inscrição, valor)], "goals": gols do artilheiro, "assist_count":
    assistências do líder}."""
    from ..live import tournament_scorers
    bonus = scorer_bonus(db, tournament["id"])
    board = tournament_scorers(db, tournament["id"])
    gone = withdrawn_ids(db, tournament["id"])
    order = progress_order(db, tournament)
    plan = {"bonus": bonus, "scorers": [], "assists": [], "goals": 0, "assist_count": 0}
    for key, field, half, count_key in (("scorers", "goals", bonus - bonus // 2, "goals"),
                                        ("assists", "assists", bonus // 2, "assist_count")):
        rows = [row for row in board[key] if row.get("entry_id") and row["entry_id"] not in gone and row[field] > 0]
        best = max((row[field] for row in rows), default=0)
        winners = {row["entry_id"] for row in rows if row[field] == best}
        plan[count_key] = best
        plan[key] = _split_among(half, winners, order)
    return plan


def pay_scorer_prize(db, tournament):
    plan = scorer_prize_plan(db, tournament)
    for key, label in (("scorers", "Artilheiro"), ("assists", "Líder de assistências")):
        for entry_id, amount in plan[key]:
            entry = db.execute("SELECT * FROM tournament_entries WHERE id = ?", (entry_id,)).fetchone()
            _post_to_entry(db, entry, amount, "premio", f"premio:{tournament['id']}:{key}:{entry_id}",
                           tournament_id=tournament["id"], note=f"{label} - {tournament['name']}")
    return plan
