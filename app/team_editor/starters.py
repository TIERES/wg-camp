"""O elenco com que todo time novo começa: o padrão da Master League, o mesmo que o jogo dá a quem inicia uma.

Lido da ISO base ("WE2002 - WE Camp.bin"): 23 links em SELECT.BIN + 0x2EA0, logo antes dos clubes, na ordem das
camisas, e conferido na tela de transferências do jogo. Cada time tem os seus: não custam nada, não se vendem e
não têm contrato a renovar, só podem ser dispensados."""
import json

from ..db import now
from . import catalog

SOURCE, ORIGIN, TEAM = "inicial", "Master League", "Elenco inicial"      # editor_players.source, a origem e o time que aparecem no card
PLAYERS = (
    ("Ivanov", "000280a65415930d2492140c"), ("Stromer", "210f50a61449a949a4b41002"), ("Dudic", "510300a67412c709ddc61202"),
    ("Valey", "420100a693494b6eaba4154c"), ("Iorga", "430310a6b449b96de3c60904"), ("Cellini", "a343e2a51c52cb6924cb153a"),
    ("Ximenes", "9402a0a5580d6992e2c84c45"), ("Espinas", "840200a6b4094b6ef3b81005"), ("Miranda", "b503f0a5f50dd98d625b9104"),
    ("Castoro", "560390a57a114db228c71605"), ("Baroja", "b60350a6304ec9a96149120c"), ("Cecil", "b10f50a69049392aa4b62c03"),
    ("Vorlander", "1102a0a6b092c74d9db80901"), ("Eddington", "720350a5f8094d92dbb80c45"), ("Nachtegall", "120fc0a5f409d769e4d84d04"),
    ("Harty", "5303f0a5740ebb49a4b61202"), ("Matt", "4401a0a5dac85a8eeac6102c"), ("Ostwald", "250300a6700ed98959cb4c0d"),
    ("Burchet", "d70fe0a53011b7aad8b6150e"), ("Njord", "060e60a6104ed9a919d93204"), ("Huygens", "4603e0a5f619399261b71505"),
    ("Kelsen", "300270a6505a930965941001"), ("Zamepov", "400350a6b45113055d921005"),
)


def enroll(db, season_id, team_id):
    """Põe o elenco padrão num time que acaba de nascer. A pessoa ("inicial#nome") é só dele: ter o Miranda
    inicial não impede de comprar o Miranda de verdade."""
    for name, attr in PLAYERS:
        raw = bytes.fromhex(attr)
        player = {"position": raw[0] & 7, "skills": catalog.skills(raw)}
        db.execute("INSERT OR IGNORE INTO editor_players (source, name, search, person_key, position, skills, attr, price, teams) "
                   "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (SOURCE, name, catalog.normal(name), f"{SOURCE}#{catalog.normal(name)}", player["position"], json.dumps(player["skills"]),
                    attr, catalog.price(player), TEAM))
        db.execute("INSERT INTO editor_squad (season_id, person_key, team_id, catalog_id, bought_at, paid, starter) "
                   "SELECT ?, person_key, ?, id, ?, 0, 1 FROM editor_players WHERE source = ? AND name = ? AND attr = ?",
                   (season_id, team_id, now(), SOURCE, name, attr))
