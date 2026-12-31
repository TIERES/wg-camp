"""E-mails da temporada. Chame depois do commit, dentro da requisição (os links precisam do url_for)."""
from ..accounts import external_url
from ..timeutil import format_local
from ..tournament.notify import _deliver
from ..wallet import format_cents
from . import contracts
from .trade import BID_HOURS, label


def renewals(db, season):
    """A temporada nova abriu: avisa cada dono dos contratos a renovar e do prazo."""
    link, until = external_url("team_editor.squad", season_id=season["id"]), format_local(contracts.deadline(season))
    _deliver([(row["email"], f"{season['name']}: renove os contratos do {row['name']}", (
        f"Olá, {row['username']}!\n\nA {season['name']} abriu, e o {row['name']} tem {row['count']} contrato(s) a renovar. "
        f"A renovação de todos custa {format_cents(row['prices'] * season['renew_percent'])}.\n\nO prazo termina em {until}. Depois dele, "
        f"quem não for renovado nem posto à venda volta ao mercado, de graça.\n\n{link}\n"))
        for row in db.execute("SELECT u.username, u.email, t.name, COUNT(*) AS count, SUM(p.price) AS prices FROM editor_squad s "
                              "JOIN editor_teams t ON t.id = s.team_id JOIN players u ON u.id = t.player_id JOIN editor_players p ON p.id = s.catalog_id "
                              "WHERE s.season_id = ? AND s.pending = 1 GROUP BY t.id", (season["id"],))])


def _owner(db, team_id):
    return db.execute("SELECT p.username, p.email FROM editor_teams t JOIN players p ON p.id = t.player_id WHERE t.id = ?", (team_id,)).fetchone()


def first_bid(db, sale, team, value):
    """sale: o leilão que acaba de receber o primeiro lance (trade.bid). Avisa o vendedor; os lances seguintes não
    geram e-mail, para uma disputa não encher a caixa dele."""
    to = _owner(db, sale["seller_id"])
    _deliver([(to["email"], f"Seu leilão de {sale['name']} recebeu o primeiro lance", (
        f"Olá, {to['username']}!\n\nO {team['name']} deu W$ {value} por {label(sale)}. Com o primeiro lance, o leilão não pode mais ser "
        f"cancelado.\n\nSe ninguém der um lance maior, ele termina em {format_local(sale['new_end'])}. Cada lance novo recomeça as "
        f"{BID_HOURS} horas. Avisaremos quando o jogador for vendido.\n\nAcompanhe em:\n"
        f"{external_url('team_editor.deals', season_id=sale['season_id'])}\n"))])


def auctions_over(db, sales):
    """sales: os leilões entregues agora (trade.settle). Avisa quem vendeu e quem ganhou."""
    messages = []
    for sale in sales:
        seller, winner = _owner(db, sale["seller_id"]), _owner(db, sale["top_id"])
        messages += [_sold(seller, sale, sale["top"], sale["top_bid"], "no leilão"), (
            winner["email"], f"Você ganhou o leilão de {sale['name']}",
            f"Olá, {winner['username']}!\n\nO leilão terminou, e {label(sale)} é do {sale['top']} por W$ {sale['top_bid']}. O valor já tinha "
            f"saído da sua carteira no lance.\n\nVeja o seu elenco em:\n{external_url('team_editor.squad', season_id=sale['season_id'])}\n")]
    _deliver(messages)


def sold(db, sale, team):
    """sale: a venda fixa que o time acaba de comprar (trade.take). Avisa quem vendeu."""
    _deliver([_sold(_owner(db, sale["seller_id"]), sale, team["name"], sale["value"], "na venda fixa")])


def _sold(to, sale, buyer, value, how):
    return (to["email"], f"{sale['name']} foi vendido por W$ {value}", (
        f"Olá, {to['username']}!\n\nO {buyer} ficou com {label(sale)} {how} por W$ {value}. O valor já está na sua Carteira W$, e o jogador "
        f"saiu do seu elenco.\n\nVeja os negócios da temporada em:\n{external_url('team_editor.deals', season_id=sale['season_id'])}\n"))


def outbid(db, sale, team, value):
    """sale: o leilão como estava antes do lance (trade.bid), com quem liderava. Avisa que o lance foi coberto."""
    to = _owner(db, sale["top_id"])
    link = external_url("team_editor.deals", season_id=sale["season_id"])
    _deliver([(to["email"], f"Seu lance por {sale['name']} foi coberto", (
        f"Olá, {to['username']}!\n\nO {team['name']} deu W$ {value} por {label(sale)} e cobriu o seu lance de W$ {sale['top_bid']}. "
        f"O valor voltou para o seu saldo.\n\nSe ninguém der um lance maior, o leilão termina em {format_local(sale['new_end'])}. "
        f"Para dar outro lance:\n{link}\n"))])


def allowed(db, player_id):
    """A administração liberou o jogador para criar temporadas."""
    to = db.execute("SELECT u.username, u.email, o.max_isos FROM players u JOIN editor_organizers o ON o.player_id = u.id WHERE u.id = ?",
                    (player_id,)).fetchone()
    _deliver([(to["email"], "Você já pode criar temporadas no WE Camp", (
        f"Olá, {to['username']}!\n\nA administração liberou você para criar e administrar temporadas. Envie até {to['max_isos']} ISO(s) de "
        "Winning Eleven 2002 com os jogadores do mercado, crie a temporada e convide os participantes. Quando você fechar o mercado, o site "
        f"gera a ISO com os times montados e cria o campeonato.\n\n{external_url('team_editor.mine')}\n"))])


def invites(season, organizer, people):
    """people: [(nick, e-mail)] dos convidados agora."""
    link = external_url("team_editor.season_page", season_id=season["id"])
    _deliver([(email, f"Convite para a temporada {season['name']}", (
        f"Olá, {name}!\n\n{organizer} convidou você para a temporada \"{season['name']}\": compre jogadores, monte o seu time e jogue o "
        f"campeonato com ele.\n\nVeja a temporada e participe em:\n{link}\n")) for name, email in people])


def left_out(db, season, teams):
    """O mercado fechou: avisa quem ficou fora do campeonato, com o time incompleto (championship.create)."""
    for team, _info in teams:
        to = db.execute("SELECT username, email FROM players WHERE id = ?", (team["player_id"],)).fetchone()
        back = f" A sua inscrição de {format_cents(team['fee_paid'])} voltou para a Carteira W$." if team["fee_paid"] else ""
        _deliver([(to["email"], f"{season['name']}: o {team['name']} ficou fora do campeonato", (
            f"Olá, {to['username']}!\n\nO mercado da {season['name']} fechou, e o {team['name']} não estava completo: faltava elenco com "
            f"contrato, bandeira, uniformes ou o pagamento da inscrição. Ele não entrou na ISO nem no campeonato.{back}\n\n"
            f"O time e os jogadores continuam seus para a próxima temporada deste organizador.\n"))])
