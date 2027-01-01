"""Contratos: na temporada seguinte o elenco vem com os contratos vencidos (editor_squad.pending).

Até o prazo, o dono renova (taxa sobre o preço de tabela), põe à venda com desconto sobre o que
pagou ou dispensa. Passou o prazo, quem não foi renovado nem está à venda volta ao mercado; o que
está à venda fica até vender ou até as edições encerrarem."""
from datetime import datetime, timedelta

from ..db import now
from ..wallet import format_cents
from .store import EditorError, drop_listings, editable, exclusive, move, squad

_LISTED = "SELECT catalog_id FROM editor_listings WHERE seller_id = ?"


def deadline(season):
    return (datetime.fromisoformat(season["created_at"]) + timedelta(days=season["renew_days"])).isoformat()


def expired(season):
    return deadline(season) <= now()


def fee(season, player):
    """Taxa de renovação, em centavos."""
    return player["price"] * season["renew_percent"]


def sale_price(season, player):
    """Preço (W$ inteiro) de quem é posto à venda em vez de renovado."""
    return max(1, (player["paid"] * (100 - season["discount_percent"]) + 50) // 100)


def _pending(db, team, catalog_id):
    player = next((p for p in squad(db, team["id"]) if p["id"] == catalog_id and p["pending"]), None)
    if not player:
        raise EditorError("Esse jogador não tem contrato a renovar no seu time.")
    return player


def _unlist(db, team, catalog_id):
    """O que tem contrato vencido só vai para venda fixa: não há lance a devolver."""
    db.execute("DELETE FROM editor_listings WHERE seller_id = ? AND catalog_id = ?", (team["id"], catalog_id))


def renew(db, team, catalog_id=None):
    """Renova um jogador ou, sem catalog_id, todos os que faltam e não estão à venda. Devolve (quantos, centavos)."""
    with exclusive(db):
        season = editable(db, team["season_id"])
        listed = {row[0] for row in db.execute(_LISTED, (team["id"],))}
        players = ([_pending(db, team, catalog_id)] if catalog_id else
                   [p for p in squad(db, team["id"]) if p["pending"] and p["id"] not in listed])
        if not players:
            raise EditorError("Não há contratos a renovar.")
        total = sum(fee(season, p) for p in players)
        if team["fee_due"]:
            raise EditorError("Pague a inscrição da temporada antes de renovar.")
        for player in players:
            cents = fee(season, player)
            move(db, team["player_id"], -cents, "temporada_renovacao", f"{player['name']} ({player['teams'] or 'sem time na ISO'})",
                 f"Saldo insuficiente: a renovação custa {format_cents(total)}.")
            db.execute("UPDATE editor_squad SET pending = 0 WHERE team_id = ? AND catalog_id = ?", (team["id"], player["id"]))
            db.execute("INSERT INTO editor_deals (season_id, catalog_id, buyer_id, cents, kind, at) VALUES (?, ?, ?, ?, 'renewal', ?)",
                       (season["id"], player["id"], team["id"], cents, now()))
            _unlist(db, team, player["id"])
        db.execute("UPDATE editor_teams SET updated_at = ? WHERE id = ?", (now(), team["id"]))
        return len(players), total


def sell(db, team, catalog_id):
    """Em vez de renovar: venda fixa com o desconto da temporada. Devolve o preço."""
    with exclusive(db):
        season = editable(db, team["season_id"])
        price = sale_price(season, _pending(db, team, catalog_id))
        if db.execute(_LISTED + " AND catalog_id = ?", (team["id"], catalog_id)).fetchone():
            raise EditorError("Esse jogador já está à venda.")
        db.execute("INSERT INTO editor_listings (season_id, catalog_id, seller_id, kind, value, created_at) VALUES (?, ?, ?, 'fixed', ?, ?)",
                   (season["id"], catalog_id, team["id"], price, now()))
        db.execute("UPDATE editor_teams SET updated_at = ? WHERE id = ?", (now(), team["id"]))
        return price


def release(db, team, catalog_id):
    """Dispensa na hora, de graça: volta ao mercado. O do elenco inicial também se dispensa, com ou sem prazo, e some."""
    with exclusive(db):
        season = editable(db, team["season_id"])
        player = next((p for p in squad(db, team["id"]) if p["id"] == catalog_id and p["starter"]), None) or _pending(db, team, catalog_id)
        if not player["starter"]:
            _unlist(db, team, catalog_id)
        db.execute("DELETE FROM editor_squad WHERE team_id = ? AND catalog_id = ?", (team["id"], catalog_id))
        db.execute("UPDATE editor_teams SET updated_at = ? WHERE id = ?", (now(), team["id"]))
        return player


def settle(db, season):
    """Passado o prazo, solta quem não foi renovado nem posto à venda. Roda ao abrir as páginas da temporada."""
    late = ("season_id = ? AND pending = 1 AND NOT EXISTS (SELECT 1 FROM editor_listings l "
            "WHERE l.seller_id = editor_squad.team_id AND l.catalog_id = editor_squad.catalog_id)")
    if (season["status"] == "open" and expired(season)
            and db.execute(f"SELECT 1 FROM editor_squad WHERE {late}", (season["id"],)).fetchone()):
        with exclusive(db):
            db.execute(f"DELETE FROM editor_squad WHERE {late}", (season["id"],))


def close(db, season_id):
    """Edições encerradas: acabam as vendas, e quem não renovou sai do time."""
    drop_listings(db, "season_id = ?", (season_id,))
    db.execute("DELETE FROM editor_squad WHERE season_id = ? AND pending = 1", (season_id,))


def carry(db, old_id, new_id, sign):
    """Traz os times da temporada anterior com tudo o que é deles; os elencos vêm com o contrato
    vencido (sign: a taxa é zero, já vêm renovados)."""
    season = db.execute("SELECT entry_fee FROM editor_seasons WHERE id = ?", (new_id,)).fetchone()
    for team in db.execute("SELECT * FROM editor_teams WHERE season_id = ? ORDER BY id", (old_id,)).fetchall():
        new = db.execute("INSERT INTO editor_teams (season_id, player_id, name, abbr, flag, flag_design, home, away, kit_design, tactics, "
                         "fee_due, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (new_id, *(team[k] for k in ("player_id", "name", "abbr", "flag", "flag_design", "home", "away", "kit_design", "tactics")),
                          season["entry_fee"] * 100, now(), now())).lastrowid
        db.execute("INSERT INTO editor_squad (season_id, person_key, team_id, catalog_id, bought_at, paid, starter, pending) "
                   "SELECT ?, person_key, ?, catalog_id, bought_at, paid, starter, CASE WHEN starter THEN 0 ELSE ? END FROM editor_squad WHERE team_id = ?",
                   (new_id, new, 0 if sign else 1, team["id"]))
