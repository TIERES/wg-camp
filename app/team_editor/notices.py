"""E-mails da temporada. Chame depois do commit, dentro da requisição (os links precisam do url_for)."""
from ..accounts import external_url
from ..timeutil import format_local
from ..tournament.notify import _deliver
from ..wallet import format_cents
from . import contracts
from .trade import label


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


def outbid(db, sale, team, value):
    """sale: o leilão como estava antes do lance (trade.bid), com quem liderava. Avisa que o lance foi coberto."""
    to = db.execute("SELECT p.username, p.email FROM editor_teams t JOIN players p ON p.id = t.player_id WHERE t.id = ?",
                    (sale["top_id"],)).fetchone()
    if not to:
        return
    link = external_url("team_editor.deals", season_id=sale["season_id"])
    _deliver([(to["email"], f"Seu lance por {sale['name']} foi coberto", (
        f"Olá, {to['username']}!\n\nO {team['name']} deu W$ {value} por {label(sale)} e cobriu o seu lance de W$ {sale['top_bid']}. "
        f"O valor voltou para o seu saldo.\n\nSe ninguém der um lance maior, o leilão termina em {format_local(sale['new_end'])}. "
        f"Para dar outro lance:\n{link}\n"))])
