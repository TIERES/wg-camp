"""Negócios da temporada: mercado, venda fixa, leilão e sorteio dos jogadores de alto nível."""
import random
from datetime import datetime, timedelta, timezone

from ..db import now
from . import catalog, contracts
from .disc import MIN_KEEPERS, SQUAD_MAX
from .store import CAPS, MARKET, EditorError, drop_listings, editable, exclusive, move, squad, squad_caps, summary

AUCTION_DAYS = 3          # duração do leilão, contada do primeiro lance; os lances seguintes não mudam o prazo
MAX_VALUE = 9999
NOT_FOR_SALE = "Os jogadores do elenco inicial não podem ser vendidos, só dispensados."
_random = random.SystemRandom()


def label(player):
    """O jogador com o time e o ano da versão."""
    return f"{player['name']} ({player['teams'] or 'sem time na ISO'})"


def variants(db, team):
    """{pessoa: versão que o time já tem, ou que está ganhando em leilão (leading)}."""
    rows = db.execute("SELECT p.*, 0 AS leading FROM editor_squad s JOIN editor_players p ON p.id = s.catalog_id WHERE s.team_id = ? "
                      "UNION ALL SELECT p.*, 1 FROM editor_listings l JOIN editor_players p ON p.id = l.catalog_id WHERE l.top_id = ?",
                      (team["id"], team["id"]))
    return {row["person_key"]: row for row in rows}


def blocked(team, info, player, value, caps):
    """Por que o time não pode comprar este jogador por value, ou None. É também a dica do botão desativado. caps: capped()."""
    if team["fee_due"]:
        return "Pague a inscrição da temporada antes de comprar."
    selling = " Quem está à venda conta até ser vendido." if info["selling"] else ""
    if info["count"] + info["leading"] >= SQUAD_MAX:
        return (f"Seu elenco já tem {SQUAD_MAX} jogadores. Venda ou dispense um antes de comprar outro.{selling}" if not info["leading"] else
                f"Seu elenco e os leilões que você está ganhando já somam {SQUAD_MAX} jogadores.{selling}")
    group = _full(caps, player)
    if group:
        over = group["count"] - group["cap"] + 1
        return (f"Limite de {group['rule']} em {group['title']}: {group['cap']} por time. O seu já tem {group['count']}"
                f"{', com os leilões que está ganhando' if group['leading'] else ''}. Venda {'um' if over == 1 else over} antes de comprar outro.{selling}")
    if value > info["left"]:
        return f"Saldo insuficiente: {player['name']} custa {value} e restam {info['left']}."
    return _only_keepers(info, player)


def _only_keepers(info, player):
    if player["position"] != 0 and SQUAD_MAX - info["count"] - info["leading"] - 1 < MIN_KEEPERS - info["keepers"] - info["leading_keepers"]:
        return f"As últimas vagas são dos goleiros: o elenco precisa de {MIN_KEEPERS}."
    return None


def no_place(info, player):
    """Por que o organizador não pode incluir este jogador no time (give), ou None: só importam as vagas, não o dinheiro."""
    if info["count"] + info["leading"] >= SQUAD_MAX:
        return f"O elenco{' e os leilões que o time está ganhando já somam' if info['leading'] else ' já tem'} {SQUAD_MAX} jogadores. Remova um antes."
    return _only_keepers(info, player)


def _room(db, season, team, player, value):
    """Pode entrar no elenco e cabe no saldo? Os leilões que o time está ganhando já contam."""
    other = variants(db, team).get(player["person_key"])
    if other and other["id"] == player["id"]:
        raise EditorError(f"Você já está ganhando um leilão de {label(player)}." if other["leading"] else f"{label(player)} já está no seu time.")
    if other:
        raise EditorError(f"Uma variante de {player['name']} já existe no seu elenco: {label(other)}." if not other["leading"] else
                          f"Você está ganhando o leilão de uma variante de {player['name']}: {label(other)}.")
    why = blocked(team, summary(db, team, squad(db, team["id"])), player, value, capped(db, season, team))
    if why:
        raise EditorError(why)


def _pay(db, team, player, value, kind="temporada_compra"):
    move(db, team["player_id"], -value * 100, kind, label(player))


def _back(db, row):
    """Devolve o lance de quem liderava o leilão."""
    owner = db.execute("SELECT player_id FROM editor_teams WHERE id = ?", (row["top_id"],)).fetchone()[0]
    move(db, owner, row["top_bid"] * 100, "temporada_devolucao", f"lance coberto: {label(row)}")


def _deal(db, season_id, catalog_id, seller, buyer, value, kind, at):
    db.execute("INSERT INTO editor_deals (season_id, catalog_id, seller_id, buyer_id, cents, kind, at) VALUES (?, ?, ?, ?, ?, ?, ?)",
               (season_id, catalog_id, seller, buyer, value * 100, kind, at))
    db.execute("UPDATE editor_teams SET updated_at = ? WHERE id IN (?, ?)", (now(), seller, buyer))


# --- Alto nível --------------------------------------------------------------

def cutoffs(db, season):
    """{posição: preço a partir do qual o jogador só sai por sorteio}: os elite_percent% mais caros da posição."""
    prices = {}
    for row in db.execute(f"SELECT p.position, p.price FROM editor_players p WHERE p.gone = 0 AND {MARKET} ORDER BY p.price DESC",
                          (season["organizer_id"],)):
        prices.setdefault(row["position"], []).append(row["price"])
    out = {}
    for position, values in prices.items():
        count = len(values) * season["elite_percent"] // 100
        if count and values[0] > values[-1]:
            # Empate no corte: fica de fora, para não passar do percentual (a não ser que o empate seja no topo).
            out[position] = min(values[count] + 1, values[0])
    return out


def is_elite(player, limits):
    return player["price"] >= limits.get(player["position"], MAX_VALUE)


def capped(db, season, team):
    """Os limites da temporada por time (store.CAPS, em cada grupo de posições): quantos o time já tem, com os leilões
    que está ganhando (leading). Quem entrou antes do limite conta e fica. No elenco inicial ninguém conta."""
    caps = squad_caps(season)
    if not any(map(any, caps)):
        return []
    limits, groups = cutoffs(db, season), []
    mine = db.execute("SELECT p.position, p.price, p.attr, 0 AS leading FROM editor_squad s JOIN editor_players p ON p.id = s.catalog_id "
                      "WHERE s.team_id = ? AND s.starter = 0 UNION ALL SELECT p.position, p.price, p.attr, 1 FROM editor_listings l "
                      "JOIN editor_players p ON p.id = l.catalog_id WHERE l.top_id = ?", (team["id"], team["id"])).fetchall()
    for (rule, skill), values in zip(CAPS, caps):
        for (title, positions), cap in zip(catalog.POSITION_GROUPS, values):
            if cap and (skill is not None or limits):
                group = {"rule": rule, "skill": skill, "title": title, "positions": positions, "limits": limits, "cap": cap}
                inside = [row["leading"] for row in mine if _counts(group, row)]
                groups.append(dict(group, count=len(inside), leading=sum(inside)))
    return groups


def _counts(group, player):
    """O jogador entra na conta deste limite de capped()?"""
    if player["position"] not in group["positions"]:
        return False
    return is_elite(player, group["limits"]) if group["skill"] is None else \
        catalog.skills(bytes.fromhex(player["attr"]))[group["skill"]] == catalog.SKILL_TOP


def _full(caps, player):
    """O limite de capped() em que não cabe mais este jogador, ou None."""
    return next((group for group in caps if group["count"] >= group["cap"] and _counts(group, player)), None)


def released(db, team):
    """Os de alto nível que este time sorteou e pode comprar."""
    return {row[0] for row in db.execute("SELECT r.catalog_id FROM editor_releases r JOIN editor_draws d ON d.id = r.draw_id WHERE d.team_id = ?",
                                         (team["id"],))}


def draws_left(db, season, team):
    used = db.execute("SELECT COUNT(*) FROM editor_draws WHERE team_id = ?", (team["id"],)).fetchone()[0]
    return max(0, season["draws"] - used)


def draw(db, team):
    """Libera até draw_size jogadores de alto nível só para este time, no lugar dos que ele tinha sorteado antes.
    Dois times podem sortear o mesmo: fica com quem comprar primeiro (com shared_players, os dois podem comprar)."""
    with exclusive(db):
        season = editable(db, team["season_id"])
        if not draws_left(db, season, team):
            raise EditorError(f"Você já usou os {season['draws']} sorteios desta temporada." if season["draws"] > 1 else
                              "Você já usou o sorteio desta temporada.")
        limits, spots = cutoffs(db, season), {}
        rows = db.execute(
            f"SELECT p.id, p.person_key, p.position, p.price, p.attr FROM editor_players p WHERE p.gone = 0 AND {MARKET} AND "
            "NOT EXISTS (SELECT 1 FROM editor_squad s WHERE s.season_id = ? AND s.catalog_id = p.id AND (s.team_id = ? OR NOT ?))",
            (season["organizer_id"], season["id"], team["id"], season["shared_players"])).fetchall()
        mine, before = variants(db, team), released(db, team)      # quem sorteia não gasta vaga com quem ele não poderia comprar
        caps = capped(db, season, team)
        rows = [row for row in rows if is_elite(row, limits) and row["person_key"] not in mine and row["id"] not in before]
        stopped = [_full(caps, row) for row in rows]
        rows = [row for row, group in zip(rows, stopped) if not group]
        _random.shuffle(rows)
        for row in rows:
            spots.setdefault(row["position"], []).append(row)
        # Uma posição de cada vez, em ordem sorteada, para todas terem chance.
        order, chosen, people = list(spots), [], set()
        _random.shuffle(order)
        while order and len(chosen) < season["draw_size"]:
            position = order.pop(0)
            while spots[position]:
                row = spots[position].pop()
                if row["person_key"] not in people:
                    people.add(row["person_key"])
                    chosen.append(row["id"])
                    order.append(position)
                    break
        if not chosen:
            full = "; ".join(f"{group['rule']} em {group['title'].lower()}" for group in caps if group in stopped)
            raise EditorError("Não há jogador de alto nível para sortear agora" + (f": seu time já está no limite de {full}" if full else "")
                              + ". O sorteio não foi gasto.")
        db.execute("DELETE FROM editor_releases WHERE draw_id IN (SELECT id FROM editor_draws WHERE team_id = ?)", (team["id"],))
        number = db.execute("INSERT INTO editor_draws (season_id, team_id, at) VALUES (?, ?, ?)", (season["id"], team["id"], now())).lastrowid
        db.executemany("INSERT INTO editor_releases (draw_id, catalog_id) VALUES (?, ?)",
                       [(number, catalog_id) for catalog_id in chosen])
        return len(chosen)


# --- Compra e venda ----------------------------------------------------------

def _without_owner(db, season, team, catalog_id, here="no seu time"):
    """O jogador do mercado, se ninguém o tem. Com shared_players, basta este time não o ter."""
    player = db.execute(f"SELECT p.* FROM editor_players p WHERE p.id = ? AND p.gone = 0 AND {MARKET}", (catalog_id, season["organizer_id"])).fetchone()
    if not player:
        raise EditorError("Jogador não encontrado.")
    owner = db.execute("SELECT t.name, t.id FROM editor_squad s JOIN editor_teams t ON t.id = s.team_id "
                       "WHERE s.season_id = ? AND s.catalog_id = ? AND (s.team_id = ? OR NOT ?)",
                       (season["id"], player["id"], team["id"], season["shared_players"])).fetchone()
    if owner:
        raise EditorError(f"{label(player)} já está {here}." if owner["id"] == team["id"] else f"{label(player)} já é do {owner['name']}.")
    return player


def _enter(db, season, team, player, paid):
    db.execute("INSERT INTO editor_squad (season_id, person_key, team_id, catalog_id, bought_at, paid) VALUES (?, ?, ?, ?, ?, ?)",
               (season["id"], player["person_key"], team["id"], player["id"], now(), paid))


def buy(db, team, catalog_id, seen=None):
    """Compra do mercado, pelo preço de tabela. seen: o preço que a pessoa viu (o organizador pode corrigi-lo)."""
    with exclusive(db):
        season = editable(db, team["season_id"])
        player = _without_owner(db, season, team, catalog_id)
        if seen is not None and seen != player["price"]:
            raise EditorError(f"O preço de {player['name']} mudou para W$ {player['price']}. Confira e tente de novo.")
        if is_elite(player, cutoffs(db, season)) and player["id"] not in released(db, team):
            raise EditorError(f"{player['name']} é de alto nível: só quem o sorteia pode comprar.")
        _room(db, season, team, player, player["price"])
        _enter(db, season, team, player, player["price"])
        _pay(db, team, player, player["price"])
        _deal(db, season["id"], player["id"], None, team["id"], player["price"], "market", now())
        return player


# --- Quem administra a temporada mexe no elenco de um time --------------------

def give(db, team, catalog_id):
    """Inclui no time um jogador que ele possa ter (_without_owner), de graça, mesmo que só saia por sorteio
    ou passe de um limite (capped)."""
    with exclusive(db):
        season = editable(db, team["season_id"])
        player = _without_owner(db, season, team, catalog_id, "no time")
        other = variants(db, team).get(player["person_key"])
        if other:
            raise EditorError(f"O {team['name']} já {'está ganhando o leilão de' if other['leading'] else 'tem'} uma variante de {player['name']}: {label(other)}.")
        why = no_place(summary(db, team, squad(db, team["id"])), player)
        if why:
            raise EditorError(why)
        _enter(db, season, team, player, 0)
        _deal(db, season["id"], player["id"], None, team["id"], 0, "organizer", now())
        return player


def take_out(db, team, catalog_id):
    """Tira o jogador do time: ele volta ao mercado, e o dono recebe o que pagou por ele. A venda aberta acaba, e
    o lance volta para quem deu. Devolve o jogador e os centavos."""
    with exclusive(db):
        season = editable(db, team["season_id"])
        player = next((p for p in squad(db, team["id"]) if p["id"] == catalog_id), None)
        if not player:
            raise EditorError(f"Esse jogador não está mais no {team['name']}.")
        drop_listings(db, "seller_id = ? AND catalog_id = ?", (team["id"], catalog_id))
        db.execute("DELETE FROM editor_squad WHERE team_id = ? AND catalog_id = ?", (team["id"], catalog_id))
        move(db, team["player_id"], player["paid"] * 100, "temporada_devolucao", f"removido pelo organizador: {label(player)}")
        _deal(db, season["id"], catalog_id, team["id"], None, player["paid"], "organizer", now())
        return player, player["paid"] * 100


def offer(db, team, catalog_id, kind, value):
    """Põe um jogador do time à venda: "fixed" (value = preço) ou "auction" (value = preço inicial)."""
    if kind not in ("fixed", "auction"):
        raise EditorError("Escolha venda fixa ou leilão.")
    if value is None or not 1 <= value <= MAX_VALUE:
        raise EditorError(f"Informe um valor inteiro de 1 a {MAX_VALUE}.")
    with exclusive(db):
        editable(db, team["season_id"])
        row = db.execute("SELECT pending, starter FROM editor_squad WHERE team_id = ? AND catalog_id = ?", (team["id"], catalog_id)).fetchone()
        if not row:
            raise EditorError("Esse jogador não está no seu time.")
        if row["starter"]:
            raise EditorError(NOT_FOR_SALE)
        if row["pending"]:
            raise EditorError("O contrato dele venceu: renove antes, ou use a venda com desconto.")
        if db.execute("SELECT 1 FROM editor_listings WHERE seller_id = ? AND catalog_id = ?", (team["id"], catalog_id)).fetchone():
            raise EditorError("Esse jogador já está à venda.")
        db.execute("INSERT INTO editor_listings (season_id, catalog_id, seller_id, kind, value, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                   (team["season_id"], catalog_id, team["id"], kind, value, now()))
        db.execute("UPDATE editor_teams SET updated_at = ? WHERE id = ?", (now(), team["id"]))      # sai da escalação


def quick_cents(season, player):
    """O que o mercado paga na venda rápida, em centavos."""
    return player["paid"] * season["quick_percent"]


def quick_sell(db, team, catalog_id):
    """Vende na hora ao mercado, por uma parte do que o dono pagou. Devolve o jogador e os centavos."""
    with exclusive(db):
        season = editable(db, team["season_id"])
        player = next((p for p in squad(db, team["id"]) if p["id"] == catalog_id), None)
        if not player:
            raise EditorError("Esse jogador não está no seu time.")
        if player["starter"]:
            raise EditorError(NOT_FOR_SALE)
        if player["pending"]:
            raise EditorError("O contrato dele venceu: renove antes, ou use a venda com desconto.")
        if player["listed"]:
            raise EditorError("Esse jogador já está à venda. Cancele a venda antes.")
        cents = quick_cents(season, player)
        db.execute("DELETE FROM editor_squad WHERE team_id = ? AND catalog_id = ?", (team["id"], catalog_id))
        move(db, team["player_id"], cents, "temporada_venda", f"venda rápida: {label(player)}")
        db.execute("INSERT INTO editor_deals (season_id, catalog_id, seller_id, cents, kind, at) VALUES (?, ?, ?, ?, 'market', ?)",
                   (season["id"], catalog_id, team["id"], cents, now()))
        db.execute("UPDATE editor_teams SET updated_at = ? WHERE id = ?", (now(), team["id"]))
        return player, cents


_LISTING = ("SELECT p.*, l.id AS listing_id, l.season_id, l.catalog_id, l.kind, l.value, l.seller_id, l.top_id, l.top_bid, l.bids, l.ends_at, "
            "(SELECT q.pending FROM editor_squad q WHERE q.team_id = l.seller_id AND q.catalog_id = l.catalog_id) AS pending, "
            "s.name AS seller, t.name AS top FROM editor_listings l JOIN editor_players p ON p.id = l.catalog_id "
            "JOIN editor_teams s ON s.id = l.seller_id LEFT JOIN editor_teams t ON t.id = l.top_id ")


def _listing(db, team, listing_id, kind=None):
    row = db.execute(_LISTING + "WHERE l.id = ? AND l.season_id = ?", (listing_id, team["season_id"])).fetchone()
    if not row or (kind and row["kind"] != kind):
        raise EditorError("Essa venda não está mais aberta.")
    return row


def withdraw(db, team, listing_id):
    with exclusive(db):
        season = editable(db, team["season_id"])
        row = _listing(db, team, listing_id)
        if row["seller_id"] != team["id"]:
            raise EditorError("Só o dono pode cancelar a venda.")
        if row["bids"]:
            raise EditorError("O leilão já tem lance e não pode mais ser cancelado.")
        if row["pending"] and contracts.expired(season):
            raise EditorError("O prazo da renovação já passou: renove o contrato ou dispense o jogador.")
        db.execute("DELETE FROM editor_listings WHERE id = ?", (listing_id,))
        db.execute("UPDATE editor_teams SET updated_at = ? WHERE id = ?", (now(), team["id"]))


def _transfer(db, row, buyer_id, value, at):
    db.execute("DELETE FROM editor_listings WHERE id = ?", (row["listing_id"],))
    db.execute("UPDATE editor_squad SET team_id = ?, bought_at = ?, paid = ?, pending = 0 WHERE team_id = ? AND catalog_id = ?",
               (buyer_id, at, value, row["seller_id"], row["catalog_id"]))
    seller = db.execute("SELECT player_id FROM editor_teams WHERE id = ?", (row["seller_id"],)).fetchone()[0]
    move(db, seller, value * 100, "temporada_venda", label(row))
    _deal(db, row["season_id"], row["catalog_id"], row["seller_id"], buyer_id, value, row["kind"], at)


def take(db, team, listing_id, value):
    """Compra de uma venda fixa. value: o preço que a pessoa viu."""
    with exclusive(db):
        season = editable(db, team["season_id"])
        row = _listing(db, team, listing_id, "fixed")
        if row["seller_id"] == team["id"]:
            raise EditorError("Esse jogador já é seu.")
        if value != row["value"]:
            raise EditorError("O preço mudou. Confira o valor e tente de novo.")
        _room(db, season, team, row, row["value"])
        _pay(db, team, row, row["value"])
        _transfer(db, row, team["id"], row["value"], now())
        return row


def bid(db, team, listing_id, value):
    """Devolve o leilão como estava antes, com o fim dele em new_end (para avisar o vendedor e quem foi coberto)."""
    with exclusive(db):
        season = editable(db, team["season_id"])
        row = _listing(db, team, listing_id, "auction")
        if row["ends_at"] and row["ends_at"] <= now():
            raise EditorError("Esse leilão já terminou.")
        if row["seller_id"] == team["id"]:
            raise EditorError("Você não pode dar lance no seu próprio leilão.")
        if row["top_id"] == team["id"]:
            raise EditorError("O maior lance já é seu.")
        least = row["top_bid"] + 1 if row["bids"] else row["value"]
        if value is None or value < least:
            raise EditorError(f"O lance precisa ser de pelo menos {least}.")
        _room(db, season, team, row, value)
        if row["top_id"]:
            _back(db, row)
        # O lance sai da carteira já: o dinheiro é o mesmo dos campeonatos e poderia ser gasto antes da entrega.
        _pay(db, team, row, value, "temporada_lance")
        ends = row["ends_at"] or (datetime.now(timezone.utc) + timedelta(days=AUCTION_DAYS)).replace(microsecond=0).isoformat()
        db.execute("UPDATE editor_listings SET top_id = ?, top_bid = ?, bids = bids + 1, ends_at = ? WHERE id = ?",
                   (team["id"], value, ends, listing_id))
        return dict(row, new_end=ends)


def settle(db, season_id):
    """Entrega os leilões vencidos. Roda quando alguém abre qualquer página da temporada:
    como ninguém dá lance depois de ends_at, o resultado não depende da hora em que isto roda. Devolve os
    leilões entregues agora (para avisar vendedor e ganhador)."""
    rows = []
    due = _LISTING + "WHERE l.season_id = ? AND l.ends_at <= ? ORDER BY l.ends_at"
    if db.execute(due, (season_id, now())).fetchone():
        with exclusive(db):
            rows = db.execute(due, (season_id, now())).fetchall()
            for row in rows:
                _transfer(db, row, row["top_id"], row["top_bid"], row["ends_at"])
    return rows


def listings(db, season_id):
    return db.execute(_LISTING + "WHERE l.season_id = ? ORDER BY l.ends_at IS NULL, l.ends_at, l.id DESC", (season_id,)).fetchall()


def history(db, season_id, limit=20):
    """Os últimos negócios entre times e o que o organizador mudou nos elencos."""
    return db.execute("SELECT d.*, p.name, p.teams, s.name AS seller, b.name AS buyer FROM editor_deals d JOIN editor_players p ON p.id = d.catalog_id "
                      "LEFT JOIN editor_teams s ON s.id = d.seller_id LEFT JOIN editor_teams b ON b.id = d.buyer_id "
                      "WHERE d.season_id = ? AND (d.kind IN ('fixed', 'auction') OR d.kind = 'organizer' AND COALESCE(d.seller_id, d.buyer_id)) ORDER BY d.at DESC, d.id DESC LIMIT ?", (season_id, limit)).fetchall()
