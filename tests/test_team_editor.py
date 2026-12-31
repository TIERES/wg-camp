"""Temporada: mercado com um dono por versão do jogador, identidade do time, administração e o motor da ISO."""
import io
import json
import random
import struct
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from app import mailer, wallet
from app.db import get_db, init_db, now
from app.team_editor import catalog, contracts, flags, formation, kit, lz, origins, pixels, store, trade
from tests.test_tournament_store import add_player, make_app

CSRF = "test-csrf"


def add_catalog(db, name, position=6, price=40, source="lendas", key=None, attr=None, teams=""):
    attr = attr or f"{random.randrange(1 << 88):024x}"
    done = db.execute("INSERT INTO editor_players (source, name, search, person_key, position, skills, attr, price, teams) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (source, name, catalog.normal(name), key or catalog.normal(name),
                                                          position, json.dumps([3] * 16), attr, price, teams))
    db.commit()
    return done.lastrowid


def png(size, color=(200, 10, 10, 255)):
    return pixels.write_png(*size, [color] * (size[0] * size[1]))


class EngineTest(unittest.TestCase):
    def test_lz_round_trip(self):
        rnd = random.Random(1)
        for data in (b"", b"a", b"\0" * 5000, bytes(rnd.randrange(256) for _ in range(900)),
                     bytes(rnd.choice(b"aabbccd") for _ in range(3000))):
            self.assertEqual(lz.decode(lz.encode(data))[0], data)

    def test_png_round_trip_and_size(self):
        rnd = random.Random(2)
        wanted = [tuple(rnd.randrange(256) for _ in range(4)) for _ in range(12 * 5)]
        data = pixels.write_png(12, 5, wanted)
        self.assertEqual(pixels.read_png(data), (12, 5, wanted))
        for bad in (b"", b"GIF89a", data[:60]):
            with self.assertRaises(pixels.PngError):
                pixels.read_png(bad)
        with self.assertRaisesRegex(pixels.PngError, "64 x 44"):
            pixels.read_png(data, (64, 44))

    def test_quantize_keeps_few_colors_and_limits_many(self):
        palette, index = pixels.quantize([1, 1, 31], 15)
        self.assertEqual({palette[index[v]] for v in (1, 31)}, {1, 31})
        palette, index = pixels.quantize(range(4000), 15)
        self.assertEqual((len(palette), len(index), max(index.values())), (15, 4000, 14))

    def test_flag_sheet_uses_indexes_one_to_fifteen(self):
        rnd = random.Random(3)
        colors, drawn = flags.split([(rnd.randrange(256), rnd.randrange(256), 0, 255) for _ in range(64 * 44)])
        self.assertEqual(len(colors), 32)
        self.assertEqual(struct.unpack("<16H", colors)[0], 0)
        self.assertEqual([len(drawn[b]) for b in (flags.BIG, flags.MENU, flags.SMALL)], [1792, 320, 176])
        self.assertTrue(all(1 <= v <= 15 for piece in drawn.values() for v in piece))

    def test_arrange_puts_keeper_first_and_best_fit(self):
        roster = [{"name": f"j{i}", "position": p, "price": 10 + i} for i, p in enumerate([6, 0, 1, 0, 2])]
        out = formation.arrange([0, 1, 2, 6, 0], roster)
        self.assertEqual([p["position"] for p in out], [0, 1, 2, 6, 0])
        self.assertEqual(out[0]["name"], "j3")

    def roster(self, positions=(0, 0, 1, 1, 1, 1, 2, 2, 2, 2, 3, 3, 3, 4, 4, 5, 5, 6, 6, 6, 6, 7, 7)):
        return [{"id": i + 1, "name": f"j{i}", "position": p, "price": 10 + i, "skills": [i % 8] * 16} for i, p in enumerate(positions)]

    def test_formation_presets_fit_their_own_limits(self):
        players = self.roster()
        for scheme in range(len(formation.SCHEMES)):
            whole = formation.resolve({"scheme": scheme}, players)
            value = dict(whole, lineup=[p["id"] for p in whole["lineup"]])
            value = json.loads(json.dumps(value))
            self.assertEqual(formation.clean(value, players), {k: value[k] for k in ("scheme", "spots", "lineup", "numbers", "radar")})
            self.assertEqual(whole["lineup"][0]["position"], 0)
            self.assertEqual(sorted(formation.shirt_numbers(scheme)), list(range(1, 24)))

    def test_formation_survives_sales_and_purchases(self):
        players = self.roster()
        whole = formation.resolve(None, players)
        saved = dict(whole, lineup=[p["id"] for p in whole["lineup"]])
        striker, keeper = whole["lineup"][10], whole["lineup"][0]
        rest = [p for p in players if p not in (striker, keeper)] + [dict(striker, id=90, position=1), dict(keeper, id=91)]
        after = formation.resolve(saved, rest)["lineup"]
        self.assertEqual({p["id"] for p in after}, {p["id"] for p in rest})
        self.assertEqual((len(after), after[0]["position"], after[10]["position"]), (23, 0, 6))
        self.assertEqual([p["id"] for p in after[1:10]], saved["lineup"][1:10])
        no_keeper = [p for p in players if p["position"] != 0] + [dict(keeper, id=91), dict(keeper, id=92)]
        self.assertEqual(formation.resolve(saved, no_keeper)["lineup"][0]["id"], 91)

    def test_shirt_numbers_belong_to_the_player(self):
        players = self.roster()
        whole = formation.resolve(None, players)
        self.assertEqual(whole["numbers"], formation.shirt_numbers(whole["scheme"]))
        saved = dict(whole, lineup=[p["id"] for p in whole["lineup"]], numbers=list(range(32, 9, -1)))
        sold = saved["lineup"][0]
        rest = [p for p in players if p["id"] != sold] + [dict(players[0], id=90)]
        after = formation.resolve(saved, rest)
        numbers = {p["id"]: n for p, n in zip(after["lineup"], after["numbers"])}
        self.assertEqual({i: n for i, n in numbers.items() if i != 90}, dict(zip(saved["lineup"][1:], saved["numbers"][1:])))
        self.assertEqual(len(set(numbers.values())), 23)

    def test_formation_bytes(self):
        class Fake(dict):
            def linear(self, base, offset, data):
                self[offset] = data

            def file(self, lba, offset, data):
                self[lba, offset] = data
        patch, whole = Fake(), formation.resolve(None, self.roster())
        whole["numbers"][10], whole["numbers"][22] = 32, whole["numbers"][10]
        whole.update(buttons=[5, 2, 8, 9], kickers=[3, 3, 5, 8, 9, 7], radar=[formation.AUTO, 4])
        formation.write(patch, 2, whole, [0x03A2, 0])
        self.assertEqual(patch[formation.PLACES + 60].hex(), "020607080a0c0d0f1113" "09090b0b121a1a222b2b" "293f1355341d4b342642")
        self.assertEqual(patch[formation.BUTTONS + 10].hex(), "0702528951")
        self.assertEqual(patch[formation.KICKERS + 12], bytes([3, 3, 5, 8, 9, 7]))
        self.assertEqual((patch[formation.RADAR_HOME + 4].hex(), patch[formation.RADAR_AWAY + 4].hex()), ("e003", "1f00"))
        words = struct.unpack("<4I", patch[formation.NUMBERS_LBA, formation.NUMBERS + 32])
        self.assertEqual([(w >> 5 * i & 31) + 1 for w in words for i in range(6)][:23], whole["numbers"])

    def test_origin_names(self):
        self.assertEqual(origins._wide("Ｓａｏ".encode("shift_jis") + b"\x82\x80" + "Ｐａｕｌｏ".encode("shift_jis") + b"\x82\x80"), "Sao Paulo")
        self.assertEqual(sum(origins._EXCLUSIVES.values()), catalog.EXCLUSIVE)

    def test_namesakes(self):
        def one(name, price, level, position=6, height=180):
            return {"name": name, "price": price, "skills": [level] * 16, "position": position, "attr": (height - 148 << 20).to_bytes(12, "little").hex()}
        data = {"lendas": [one("Zico", 90, 7), one("Zico", 70, 4)],
                "brasil": [one("Silva", 60, 6), one("Silva", 20, 2, height=170), one("Zico", 50, 5), one("Silva", 59, 6)],
                "europa": [one("Silva", 40, 4)]}
        catalog.person_keys(data)
        self.assertEqual({p["key"] for p in data["lendas"]} | {data["brasil"][2]["key"]}, {"zico"})
        self.assertEqual([p["key"] for p in data["brasil"]], ["silva", "silva#brasil2", "zico", "silva"])
        self.assertEqual(data["europa"][0]["key"], "silva")
        # Mesma altura e pé, em posição próxima: a mesma pessoa, por mais que as habilidades mudem.
        data = {"brasil": [one("Endrick", 99, 7), one("Endrick", 30, 1), one("Endrick", 25, 1, position=0), one("Endrick", 20, 4, height=190)]}
        catalog.person_keys(data)
        self.assertEqual([p["key"] for p in data["brasil"]], ["endrick", "endrick", "endrick#brasil3", "endrick#brasil4"])


class SeasonTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = make_app(Path(self.temp.name))
        self.app.config.update(EDITOR_DIR=str(Path(self.temp.name) / "editor"), EDITOR_ISOS_DIR=str(Path(self.temp.name) / "isos"))
        self.context = self.app.app_context()
        self.context.push()
        init_db()
        self.db = get_db()
        self.players = [add_player(self.db, f"jog{i}") for i in range(3)]
        self.db.execute("INSERT INTO users (username, password_hash, created_at, updated_at) VALUES ('adm', 'x', ?, ?)", (now(), now()))
        self.db.commit()
        self.season = store.create_season(self.db, "Temporada 1", 2)[0]
        for i, name in enumerate(("LOBOS", "RAIO FC")):
            store.join(self.db, self.season, self.players[i], name, name[:3])
        self.one, self.two = (store.team_of(self.db, self.season, p) for p in self.players[:2])
        self.money(200, *self.players)

    def tearDown(self):
        self.books_match()
        self.context.pop()
        self.temp.cleanup()

    def money(self, value, *players):
        """Deixa a carteira de cada um com W$ value."""
        for player in players:
            wallet.ensure_wallet(self.db, player)
            wallet.post(self.db, player, value * 100 - wallet.balance(self.db, player), "ajuste_admin", f"t{random.random()}", allow_negative=True)
        self.db.commit()

    def books_match(self):
        """O saldo de cada um é a soma do extrato, e o dinheiro só entra ou sai pelo mercado, taxas e ajuda."""
        for player in self.players:
            total = self.db.execute("SELECT COALESCE(SUM(amount_cents), 0) FROM wallet_entries WHERE player_id = ?", (player,)).fetchone()[0]
            self.assertEqual(total, wallet.balance(self.db, player))

    def client(self, player=None, admin=False):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["csrf_token"] = CSRF
            if player:
                session["player_id"] = player
            if admin:
                session["user_id"] = 1
        return client

    def fails(self, text, call, *args, **kwargs):
        with self.assertRaisesRegex(store.EditorError, text):
            call(self.db, *args, **kwargs)

    def test_one_owner_per_version_and_one_version_per_squad(self):
        old, new = (add_catalog(self.db, "Ronaldo", price=price, teams=teams) for price, teams in ((50, "Brasil 1994"), (60, "Brasil 2002")))
        trade.buy(self.db, self.one, old)
        self.fails(r"Ronaldo \(Brasil 1994\) já é do LOBOS", trade.buy, self.two, old)
        self.fails("já está no seu time", trade.buy, self.one, old)
        self.fails(r"Uma variante de Ronaldo já existe no seu elenco: Ronaldo \(Brasil 1994\)", trade.buy, self.one, new)
        page = self.client(self.players[0]).get(f"/temporada/{self.season}/mercado?nome=ronaldo").get_data(as_text=True)
        card = page[page.index('data-name="ronaldo"'):].split("</article>")[0]
        self.assertIn('<p class="te-from" title="Brasil 2002">Brasil 2002</p>', card)
        self.assertIn("Uma variante já existe no seu elenco: Brasil 1994", card)
        self.assertNotIn("<button", card)
        self.assertIn("Comprar", self.client(self.players[1]).get(f"/temporada/{self.season}/mercado?nome=ronaldo").get_data(as_text=True))
        trade.buy(self.db, self.two, new)
        self.assertEqual((self.owner(old), self.owner(new)), (self.one["id"], self.two["id"]))
        self.fails("não está no seu time", trade.offer, self.one, new, "fixed", 10)
        # Venda fixa e leilão da outra versão: também bloqueados.
        trade.offer(self.db, self.two, new, "fixed", 10)
        self.fails("Uma variante", trade.take, self.one, trade.listings(self.db, self.season)[0]["listing_id"], 10)
        page = self.client(self.players[0]).get(f"/temporada/{self.season}/negocios").get_data(as_text=True)
        self.assertIn("Uma variante já existe", page)
        self.assertNotIn("Comprar por", page)
        trade.withdraw(self.db, self.two, trade.listings(self.db, self.season)[0]["listing_id"])
        trade.offer(self.db, self.two, new, "auction", 10)
        self.fails("Uma variante", trade.bid, self.one, trade.listings(self.db, self.season)[0]["listing_id"], 10)

    def test_leading_auction_blocks_the_other_version(self):
        ids = [add_catalog(self.db, "Ronaldo", price=20, teams=f"Brasil {year}") for year in (1994, 1998, 2002)]
        trade.buy(self.db, self.one, ids[0])
        trade.offer(self.db, self.one, ids[0], "auction", 5)
        trade.bid(self.db, self.two, trade.listings(self.db, self.season)[0]["listing_id"], 5)
        self.fails(r"ganhando o leilão de uma variante de Ronaldo: Ronaldo \(Brasil 1994\)", trade.buy, self.two, ids[1])
        # Homônimos: unir criaria duas versões no mesmo time quando o leilão terminasse.
        store.separate(self.db, ids[2])
        trade.buy(self.db, self.two, ids[2])
        self.fails("um time já tem duas", store.unite, ids[2])
        self.db.execute("UPDATE editor_listings SET ends_at = '2020-01-01T00:00:00+00:00'")
        self.db.commit()
        trade.settle(self.db, self.season)
        self.assertEqual(self.owner(ids[0]), self.two["id"])
        trade.buy(self.db, self.one, ids[1])      # quem vendeu pode comprar outra versão

    def test_draw_skips_people_the_team_has(self):
        for year in (1994, 1998, 2002):
            add_catalog(self.db, "Ronaldo", price=90, teams=f"Brasil {year}")
        add_catalog(self.db, "Zico", price=90)
        for i in range(4):
            add_catalog(self.db, f"Comum{i}", price=10)
        store.update_season(self.db, self.season, "open", max_teams=2, elite_percent=50)
        self.db.execute("INSERT INTO editor_squad SELECT ?, person_key, ?, id, ?, price, 0 FROM editor_players WHERE teams = 'Brasil 1994'",
                        (self.season, self.one["id"], now()))
        self.db.commit()
        self.assertEqual(trade.draw(self.db, self.one), 1)      # só o Zico
        self.assertEqual(trade.draw(self.db, self.two), 1)      # uma versão do Ronaldo por sorteio

    def test_budget_squad_size_and_keepers(self):
        self.fails("Saldo insuficiente", trade.buy, self.one, add_catalog(self.db, "Caro", price=201))
        for i in range(23):
            trade.buy(self.db, self.one, add_catalog(self.db, f"Linha{i}", price=5))
        self.assertFalse(store.summary(self.db, self.one, store.squad(self.db, self.one["id"]))["steps"]["squad"])      # sem goleiro
        self.fails("goleiros", trade.buy, self.one, add_catalog(self.db, "Linha99", price=5))
        for i in range(2):
            trade.buy(self.db, self.one, add_catalog(self.db, f"Gol{i}", position=0, price=5))
        self.fails("já tem 25", trade.buy, self.one, add_catalog(self.db, "Extra", price=5))
        info = store.summary(self.db, self.one, store.squad(self.db, self.one["id"]))
        self.assertEqual((info["count"], info["left"], info["steps"]["squad"], info["ready"]), (25, 75, True, False))
        self.db.execute("UPDATE editor_players SET price = 9 WHERE name = 'Gol0'")      # preço novo não muda o que já foi pago
        self.db.commit()
        self.assertEqual(self.left(self.one), (75, 0))
        self.assertEqual(wallet.balance(self.db, self.players[0]), 7500)      # é a mesma carteira dos campeonatos

    def test_names_and_places(self):
        self.fails("Todas as vagas", store.join, self.season, self.players[2], "TITAS", "TIT")
        self.fails("Já existe um time com esse nome", store.rename, self.one, "raio fc", "LOB")
        self.fails("sigla", store.rename, self.one, "LOBOS", "rai")
        for bad in ("", "AÇÃO", "NOME GRANDE DEMAIS", "-X", "A;B"):
            self.fails("Nome do time", store.rename, self.one, bad, "LOB")
        store.rename(self.db, self.one, "lobos  do mar", "ldm")
        self.assertEqual(store.team_of(self.db, self.season, self.players[0])["name"], "LOBOS DO MAR")

    def test_closed_season_blocks_changes(self):
        player = add_catalog(self.db, "Zico")
        store.update_season(self.db, self.season, "closed", max_teams=2)
        self.fails("encerradas", trade.buy, self.one, player)
        self.fails("encerradas", store.rename, self.one, "OUTRO", "OUT")

    def test_formation_page(self):
        client, page = self.client(self.players[0]), f"/temporada/{self.season}/formacao"

        def send(value):
            return client.post(page, data={"csrf_token": CSRF, "formacao": json.dumps(value)}).get_json()
        self.assertIn("pelo menos 11 jogadores", client.get(page).get_data(as_text=True))
        self.assertIn("error", client.post(page, data={"csrf_token": CSRF, "formacao": "{}"}).get_json())
        for i, position in enumerate([0, 0] + [1] * 5 + [3] * 8 + [6] * 8):
            trade.buy(self.db, self.one, add_catalog(self.db, f"J{i}", position=position, price=5))
        self.assertIn("data-formation", client.get(page).get_data(as_text=True))
        players = store.roster(store.squad(self.db, self.one["id"]))
        whole = formation.resolve(None, players)
        good = json.loads(json.dumps({"scheme": whole["scheme"], "spots": whole["spots"], "lineup": [p["id"] for p in whole["lineup"]],
                                      "numbers": whole["numbers"], "radar": whole["radar"]}))
        for change, text in (({"scheme": 16}, "inválida"), ({"scheme": True}, "inválida"), ({"spots": [[1, 1]] * 10}, "inválida"),
                             ({"radar": [0, 8]}, "inválida"),
                             ({"lineup": good["lineup"][:-1]}, "elenco mudou"), ({"lineup": good["lineup"][::-1]}, "goleiro"),
                             ({"lineup": [[1]] * 23}, "inválida"), ({"numbers": [0, *range(2, 24)]}, "de 1 a 32"),
                             ({"numbers": [33, *range(2, 24)]}, "de 1 a 32"), ({"numbers": [5, *range(2, 24)]}, "mesmo número")):
            self.assertIn(text, send({**good, **change})["error"], change)
        self.assertEqual(send(good), {"ok": True})
        team = store.team_of(self.db, self.season, self.players[0])
        self.assertEqual(json.loads(team["tactics"]), good)

        # A outra página grava só os cobradores e os botões; o goleiro também cobra.
        other, eleven = page.replace("formacao", "estrategia"), good["lineup"][:11]
        self.assertIn("data-plan", client.get(other).get_data(as_text=True))

        def send_plan(value):
            return client.post(other, data={"csrf_token": CSRF, "estrategia": json.dumps(value)}).get_json()
        plan = {"takers": [eleven[0], eleven[3], eleven[3], eleven[8], eleven[10], eleven[5]], "buttons": [0, 1, 10, 1]}
        for change, text in (({"buttons": [0, 1, 2, 11]}, "Estratégias inválidas"), ({"takers": eleven[:5]}, "Cobradores inválidos"),
                             ({"takers": [[1]] * 6}, "Cobradores inválidos"), ({"takers": [good["lineup"][15]] * 6}, "escalação mudou")):
            self.assertIn(text, send_plan({**plan, **change})["error"], change)
        self.assertEqual(send_plan(plan), {"ok": True})

        def saved():
            row = store.team_of(self.db, self.season, self.players[0])
            return row, json.loads(row["tactics"]), formation.resolve(json.loads(row["tactics"]), store.roster(store.squad(self.db, row["id"])))
        self.assertEqual(saved()[1], {**good, **plan})
        self.assertEqual(saved()[2]["kickers"], [0, 3, 3, 8, 10, 5])
        # Trocar o titular de lugar não muda quem cobra; no banco, outro titular assume.
        moved = list(good["lineup"])
        moved[3], moved[9], moved[8], moved[20] = moved[9], moved[3], moved[20], moved[8]
        self.assertEqual(send({**good, "lineup": moved}), {"ok": True})
        self.assertEqual((saved()[1]["takers"], saved()[1]["buttons"]), (plan["takers"], plan["buttons"]))
        self.assertEqual(saved()[2]["kickers"][:3], [0, 9, 9])
        self.assertIn(saved()[2]["kickers"][3], range(1, 11))
        trade.offer(self.db, team, eleven[5], "fixed", 5)
        trade.take(self.db, self.two, trade.listings(self.db, self.season)[0]["listing_id"], 5)
        self.assertEqual([client.get(p).status_code for p in (page, other)], [200, 200])

    def test_players_for_sale_do_not_play(self):
        ids = [add_catalog(self.db, f"J{i}", position=p, price=5) for i, p in enumerate([0, 0, 0] + [1] * 5 + [3] * 8 + [6] * 8)]
        store.update_season(self.db, self.season, "open", max_teams=2, elite_percent=0)
        for i in ids:
            trade.buy(self.db, self.one, i)
        client, page = self.client(self.players[0]), f"/temporada/{self.season}/formacao"

        def team():
            return store.team_of(self.db, self.season, self.players[0])

        def info():
            return store.summary(self.db, team(), store.squad(self.db, self.one["id"]))

        def lineup():
            return formation.resolve(formation.load(team()["tactics"]), store.roster(store.active(store.squad(self.db, self.one["id"]))))
        whole = lineup()
        good = {k: whole[k] for k in ("scheme", "spots", "numbers", "radar")} | {"lineup": [p["id"] for p in whole["lineup"]]}

        def send(value):
            return client.post(page, data={"csrf_token": CSRF, "formacao": json.dumps(value)}).get_json()
        self.assertEqual(send(good), {"ok": True})
        self.assertNotIn("Jogadores à venda", client.get(page).get_data(as_text=True))
        self.assertTrue(info()["steps"]["squad"])
        # Um titular à venda sai da escalação, e a página o mostra à parte.
        sold = good["lineup"][4]
        trade.offer(self.db, team(), sold, "fixed", 9)
        html = client.get(page).get_data(as_text=True)
        self.assertIn("Jogadores à venda", html)
        self.assertEqual(html.count('aria-disabled="true"'), 1)
        self.assertNotIn(sold, [p["id"] for p in lineup()["lineup"]])
        self.assertIn("elenco mudou", send(good)["error"])
        self.assertEqual((info()["count"], info()["signed"]), (24, 23))
        # Cancelou sem mexer em nada: volta para a vaga e com o número dele.
        trade.withdraw(self.db, team(), trade.listings(self.db, self.season)[0]["listing_id"])
        self.assertEqual(([p["id"] for p in lineup()["lineup"]], lineup()["numbers"]), (good["lineup"], good["numbers"]))
        # Salvou sem ele: volta como reserva.
        trade.offer(self.db, team(), sold, "auction", 9)
        now_ = lineup()
        self.assertEqual(send({**good, "lineup": [p["id"] for p in now_["lineup"]], "numbers": now_["numbers"]}), {"ok": True})
        trade.withdraw(self.db, team(), trade.listings(self.db, self.season)[0]["listing_id"])
        self.assertEqual(lineup()["lineup"][-1]["id"], sold)
        # Fora da ISO enquanto está à venda; menos de 23 disponíveis deixa o time incompleto.
        self.db.execute("UPDATE editor_teams SET flag = x'01', home = x'01', away = x'01', kit_design = ? WHERE id = ?",
                        (json.dumps({s: {"number": "#ffffff"} for s in ("home", "away")}), self.one["id"]))
        self.db.commit()
        trade.offer(self.db, team(), sold, "fixed", 9)
        self.assertNotIn(sold, [p["id"] for p in store.for_build(self.db, self.season)[0]["tactics"]["lineup"]])
        trade.offer(self.db, team(), good["lineup"][5], "fixed", 9)
        self.assertEqual((info()["steps"]["squad"], store.for_build(self.db, self.season)), (False, []))
        for i in ids[:3]:
            trade.offer(self.db, team(), i, "fixed", 9)
        for p in (page, page.replace("formacao", "estrategia")):
            self.assertIn("que não estejam à venda", client.get(p).get_data(as_text=True))
        # Edições encerradas: quem não foi vendido volta a jogar.
        store.update_season(self.db, self.season, "closed", max_teams=2)
        self.assertEqual((info()["signed"], info()["steps"]["squad"]), (24, True))

    def test_flag_and_kits_forms(self):
        client = self.client(self.players[0])
        page = f"/temporada/{self.season}/"
        kits = {"home": {"number": "#ffffff"}, "away": {"number": "#101010"}}

        def send_kits(size=kit.SIZE, design=kits):
            return client.post(page + "uniformes", data={
                "csrf_token": CSRF, "desenho": json.dumps(design), "uniforme1": (io.BytesIO(png(size)), "a.png"),
                "uniforme2": (io.BytesIO(png(size)), "b.png")}, follow_redirects=True).get_data(as_text=True)
        self.assertIn("128 x 256", send_kits((64, 64)))
        self.assertIn("cor do número", send_kits(design={"home": {"number": "red"}, "away": {}}))
        self.assertIn("Uniformes salvos", send_kits())
        html = client.post(page + "bandeira", data={"csrf_token": CSRF, "nome": "LOBOS", "sigla": "LOB", "desenho": '{"a": "</script>"}',
                                                    "bandeira": (io.BytesIO(png(flags.SHEET)), "f.png")}, follow_redirects=True).get_data(as_text=True)
        self.assertIn("Nome e bandeira salvos", html)
        self.assertNotIn('"</script>"', html)
        team = store.team_of(self.db, self.season, self.players[0])
        self.assertTrue(team["flag"] and team["home"] and team["away"])
        self.assertEqual(client.get(f"/temporada/time/{team['id']}/home.png").mimetype, "image/png")
        self.assertEqual(client.get(f"/temporada/time/{team['id']}/kit_design.png").status_code, 404)

    def test_squad_cards_show_body_and_position_groups(self):
        # Altura: bits 20-25 (+148 cm); pé: bits 94-95.
        for name, height, foot, position in (("Canhoto", 168, 1, 2), ("Destro", 202, 0, 6), ("Ambidestro", 185, 2, 6)):
            attr = (position | height - 148 << 20 | foot << 94).to_bytes(12, "little")
            self.assertEqual(catalog.body(attr), {"height": height, "foot": foot})
            trade.buy(self.db, store.team_of(self.db, self.season, self.players[0]),
                      add_catalog(self.db, name, position=position, price=10, attr=attr.hex()))
        client, page = self.client(self.players[0]), f"/temporada/{self.season}/"
        html = client.get(page + "elenco").get_data(as_text=True)
        self.assertEqual(html.count("data-group>"), 2)
        self.assertLess(html.index("Zagueiros e laterais"), html.index("Atacantes e pontas"))
        self.assertIn('<option value="2">Lateral</option><option value="6">Atacante</option></select>', html)
        card = html[html.index('data-name="canhoto"'):].split("</article>")[0]
        for text in ("168 cm", "Esquerdo", "Lendas", "Velocidade", "Vender"):
            self.assertIn(text, card)
        market = client.get(page + "mercado?situacao=todos").get_data(as_text=True)
        for name, text in (("destro", "202 cm</dd></div><div><dt>Pé preferido</dt><dd>Direito"), ("ambidestro", "Ambos")):
            card = market[market.index(f'data-name="{name}"'):].split("</article>")[0]
            self.assertIn(text, card)
            self.assertIn("No seu time", card)
            self.assertNotIn("Comprar", card)

    def test_market_groups_show_up_to_100(self):
        for i in range(120):
            add_catalog(self.db, f"Zaga{i:03}", position=1 + i % 2, price=10 + i)
        page = self.client(self.players[0]).get(f"/temporada/{self.season}/mercado").get_data(as_text=True)
        group = page[page.index('id="grupo-2"'):].split("</section>")[0]
        self.assertEqual(group.count("<article"), 100)
        self.assertIn('Zagueiros e laterais <span class="badge">120</span>', group)
        self.assertLess(group.index("Zaga100"), group.index("Zaga020"))      # do mais caro para o mais barato
        self.assertNotIn("Zaga000", group)
        self.assertNotIn("Zaga119", group)      # alto nível: depois dos que dá para comprar
        self.assertIn("mercado?#grupo-2", group)
        self.assertIn("até 100 jogadores", page)
        self.assertIn("Zaga000", self.client(self.players[0]).get(f"/temporada/{self.season}/mercado?nome=zaga000").get_data(as_text=True))
        self.assertIn("Somente por sorteio</p>", self.client(self.players[0]).get(f"/temporada/{self.season}/mercado?nome=zaga119").get_data(as_text=True))
        self.assertIn("Nenhum jogador com esse filtro", self.client(self.players[0]).get(f"/temporada/{self.season}/mercado?nome=xyz").get_data(as_text=True))

    def left(self, team):
        info = store.summary(self.db, team, store.squad(self.db, team["id"]))
        return info["left"], info["reserved"]

    def owner(self, catalog_id):
        row = self.db.execute("SELECT team_id FROM editor_squad WHERE catalog_id = ?", (catalog_id,)).fetchone()
        return row and row[0]

    def test_fixed_sale(self):
        zico = add_catalog(self.db, "Zico", price=50)
        trade.buy(self.db, self.one, zico)
        for value in (None, 0, -5, 10000):
            self.fails("valor inteiro", trade.offer, self.one, zico, "fixed", value)
        self.fails("venda fixa ou leilão", trade.offer, self.one, zico, None, 10)
        trade.offer(self.db, self.one, zico, "fixed", 80)
        self.fails("já está à venda", trade.offer, self.one, zico, "auction", 80)
        sale = trade.listings(self.db, self.season)[0]["listing_id"]
        self.fails("já é seu", trade.take, self.one, sale, 80)
        self.fails("O preço mudou", trade.take, self.two, sale, 10)
        self.fails("não está mais aberta", trade.bid, self.two, sale, 90)
        self.fails("Só o dono", trade.withdraw, self.two, sale)
        trade.withdraw(self.db, self.one, sale)
        self.assertEqual(self.owner(zico), self.one["id"])
        trade.offer(self.db, self.one, zico, "fixed", 201)
        sale = trade.listings(self.db, self.season)[0]["listing_id"]
        self.fails("Saldo insuficiente", trade.take, self.two, sale, 201)
        trade.withdraw(self.db, self.one, sale)
        trade.offer(self.db, self.one, zico, "fixed", 80)
        trade.take(self.db, self.two, trade.listings(self.db, self.season)[0]["listing_id"], 80)
        self.assertEqual(self.owner(zico), self.two["id"])
        self.assertEqual((self.left(self.one), self.left(self.two)), ((230, 0), (120, 0)))
        self.assertEqual([(h["seller"], h["buyer"], h["cents"]) for h in trade.history(self.db, self.season)], [("LOBOS", "RAIO FC", 8000)])

    def test_blocked_buy_button_says_why(self):
        store.update_season(self.db, self.season, "open", max_teams=2, elite_percent=0)
        ids = [add_catalog(self.db, f"P{i}", position=0 if i < 3 else 6, price=5) for i in range(26)]
        rich = add_catalog(self.db, "Caro", price=9000)
        self.db.commit()
        client, base = self.client(self.players[0]), f"/temporada/{self.season}/"

        def page(name="mercado"):
            return client.get(base + name).get_data(as_text=True)
        self.assertIn("Saldo insuficiente: Caro custa 9000", page())
        for i in ids[:24]:
            trade.buy(self.db, self.one, i)
        self.assertNotIn("já tem 25 jogadores. Venda", page())
        trade.buy(self.db, self.one, ids[24])
        self.assertIn('data-tip="Seu elenco já tem 25 jogadores. Venda um antes de comprar outro."', page())
        trade.offer(self.db, self.one, ids[24], "fixed", 9)
        html = page()
        self.assertIn('comprar outro. Quem está à venda conta até ser vendido."', html)
        self.assertIn("<strong>25</strong> jogadores · 23 na ISO", html)
        for i in ids[20:22]:
            trade.offer(self.db, self.one, i, "fixed", 9)
        self.assertIn("<strong>25</strong> jogadores · 22/23 na ISO", page())
        self.fails("conta até ser vendido", trade.buy, self.one, ids[25])
        trade.buy(self.db, self.two, ids[25])
        trade.offer(self.db, self.two, ids[25], "auction", 5)
        self.assertIn('data-tip="Seu elenco já tem 25', page("negocios"))

    def test_quick_sale(self):
        zico = add_catalog(self.db, "Zico", price=33, position=6)
        rai = add_catalog(self.db, "Rai", price=20, position=6)
        self.db.commit()
        store.update_season(self.db, self.season, "open", max_teams=2, elite_percent=0)
        trade.buy(self.db, self.one, zico)
        trade.offer(self.db, self.one, zico, "fixed", 50)
        self.fails("Cancele a venda antes", trade.quick_sell, self.one, zico)
        self.fails("não está no seu time", trade.quick_sell, self.two, zico)
        trade.take(self.db, self.two, trade.listings(self.db, self.season)[0]["listing_id"], 50)
        before = wallet.balance(self.db, self.players[1])
        client, base = self.client(self.players[1]), f"/temporada/{self.season}/"
        self.assertIn('data-quick="40,00"', client.get(base + "elenco").get_data(as_text=True))
        page = client.post(base + "vender", data={"csrf_token": CSRF, "jogador": zico, "tipo": "rapida"}, follow_redirects=True).get_data(as_text=True)
        self.assertIn("Você recebeu W$40,00", page)      # 80% dos 50 que este dono pagou, não da tabela
        self.assertEqual(wallet.balance(self.db, self.players[1]) - before, 4000)
        self.assertIsNone(self.owner(zico))
        self.fails("não está no seu time", trade.quick_sell, self.two, zico)
        self.books_match()
        trade.buy(self.db, self.one, zico)              # voltou ao mercado pelo preço de tabela
        store.update_season(self.db, self.season, "open", max_teams=2, quick_percent=55)
        self.assertEqual(trade.quick_sell(self.db, self.one, zico)[1], 33 * 55)
        self.fails("Venda rápida", store.update_season, self.season, "open", max_teams=2, quick_percent=101)
        trade.buy(self.db, self.one, rai)
        self.db.execute("UPDATE editor_squad SET pending = 1")
        self.db.commit()
        self.fails("contrato dele venceu", trade.quick_sell, self.one, rai)
        store.update_season(self.db, self.season, "closed", max_teams=2)
        self.fails("encerradas", trade.quick_sell, self.one, rai)

    def test_squad_of_25_sends_23_to_the_iso(self):
        ids = [add_catalog(self.db, f"Gol{i}", position=0, price=5 + i) for i in range(3)]
        ids += [add_catalog(self.db, f"L{i}", position=1 + i % 7, price=7 + i % 3) for i in range(22)]
        store.update_season(self.db, self.season, "open", max_teams=2, elite_percent=0)
        for i in ids:
            trade.buy(self.db, self.one, i)
        players = store.roster(store.squad(self.db, self.one["id"]))

        def inside(saved):
            whole = formation.resolve(saved, players)
            self.assertEqual((len(whole["lineup"]), len(set(whole["numbers"]))), (25, 25))
            return whole["lineup"][:23], whole
        chosen, whole = inside(None)
        self.assertEqual(sum(p["position"] == 0 for p in chosen), 2)
        # Quem escalou com os 3 goleiros no fim: um volta para dentro.
        lineup = [p["id"] for p in whole["lineup"]]
        bench = [i for i in lineup[11:] if i not in ids[:3]] + [i for i in lineup[11:] if i in ids[:3]]
        chosen, _w = inside({"scheme": whole["scheme"], "lineup": lineup[:11] + bench})
        self.assertEqual(sum(p["position"] == 0 for p in chosen), 2)
        value = {"scheme": whole["scheme"], "spots": whole["spots"], "numbers": whole["numbers"], "radar": [-1, -1]}
        with self.assertRaisesRegex(formation.FormationError, "2 goleiros entre os 23"):
            formation.clean({**value, "lineup": lineup[:11] + bench}, players)
        out = lineup[:11] + bench[:10] + bench[12:] + bench[10:12]
        self.assertEqual(formation.clean({**value, "lineup": out}, players)["lineup"], out)
        self.db.execute("UPDATE editor_teams SET flag = x'01', home = x'01', away = x'01', tactics = ?, kit_design = ? WHERE id = ?",
                        (json.dumps({**value, "lineup": out}), json.dumps({s: {"number": "#ffffff"} for s in ("home", "away")}), self.one["id"]))
        built = store.for_build(self.db, self.season)
        self.assertEqual([p["id"] for p in built[0]["tactics"]["lineup"]], out[:23])
        self.assertEqual(len(built[0]["tactics"]["numbers"]), 23)
        page = self.client(self.players[0]).get(f"/temporada/{self.season}/formacao").get_data(as_text=True)
        self.assertIn("Fora da ISO", page)
        self.assertIn("<strong>25</strong> jogadores · 23 na ISO", page)

    def test_outbid_mail(self):
        store.update_season(self.db, self.season, "open", max_teams=3)
        store.join(self.db, self.season, self.players[2], "TITAS", "TIT")
        zico = add_catalog(self.db, "Zico", price=50)
        trade.buy(self.db, self.one, zico)
        trade.offer(self.db, self.one, zico, "auction", 60)
        path = f"/temporada/{self.season}/negocios/{trade.listings(self.db, self.season)[0]['listing_id']}/lance"
        box = mailer.outbox()
        self.client(self.players[1]).post(path, data={"csrf_token": CSRF, "valor": 60})
        self.assertEqual(len(box), 0)                    # primeiro lance: ninguém foi coberto
        self.client(self.players[2]).post(path, data={"csrf_token": CSRF, "valor": 60})
        self.assertEqual(len(box), 0)                    # lance recusado
        self.client(self.players[2]).post(path, data={"csrf_token": CSRF, "valor": 75})
        self.assertEqual(len(box), 1)
        to = self.db.execute("SELECT email FROM players WHERE id = ?", (self.players[1],)).fetchone()[0]
        self.assertEqual((box[0]["To"], box[0]["Subject"]), (to, "Seu lance por Zico foi coberto"))
        text = box[0].get_body(("plain",)).get_content()
        for part in ("TITAS deu W$ 75", "seu lance de W$ 60", f"/temporada/{self.season}/negocios"):
            self.assertIn(part, text)

    def test_auction(self):
        store.update_season(self.db, self.season, "open", max_teams=3)
        store.join(self.db, self.season, self.players[2], "TITAS", "TIT")
        self.money(200, self.players[2])
        three = store.team_of(self.db, self.season, self.players[2])
        zico = add_catalog(self.db, "Zico", price=50)
        trade.buy(self.db, self.one, zico)
        trade.offer(self.db, self.one, zico, "auction", 60)
        sale = trade.listings(self.db, self.season)[0]["listing_id"]
        self.assertIsNone(trade.listings(self.db, self.season)[0]["ends_at"])       # sem lance, não termina
        self.fails("próprio leilão", trade.bid, self.one, sale, 70)
        self.fails("pelo menos 60", trade.bid, self.two, sale, 59)
        self.fails("Saldo insuficiente", trade.bid, self.two, sale, 201)
        trade.bid(self.db, self.two, sale, 60)
        self.fails("já é seu", trade.bid, self.two, sale, 70)
        self.fails("não pode mais ser cancelado", trade.withdraw, self.one, sale)
        self.assertEqual(self.left(self.two), (140, 60))
        self.fails("Saldo insuficiente", trade.buy, self.two, add_catalog(self.db, "Caro", price=150))
        self.fails("pelo menos 61", trade.bid, three, sale, 60)
        self.db.execute("UPDATE editor_listings SET ends_at = '2020-01-01T00:00:00+00:00'")
        self.db.commit()
        self.fails("já terminou", trade.bid, three, sale, 90)
        self.db.execute("UPDATE editor_listings SET ends_at = '2999-01-01T00:00:00+00:00'")
        self.db.commit()
        trade.bid(self.db, three, sale, 90)
        self.assertEqual((self.left(self.two), self.left(three)), ((200, 0), (110, 90)))
        hours = (datetime.fromisoformat(trade.listings(self.db, self.season)[0]["ends_at"]) - datetime.now(timezone.utc)).total_seconds() / 3600
        self.assertAlmostEqual(hours, 24, delta=.1)       # cada lance recomeça as 24 horas
        trade.settle(self.db, self.season)
        self.assertEqual(self.owner(zico), self.one["id"])
        self.db.execute("UPDATE editor_listings SET ends_at = '2020-01-01T00:00:00+00:00'")
        self.db.commit()
        page = self.client(self.players[1]).get(f"/temporada/{self.season}/negocios").get_data(as_text=True)      # abrir a página entrega
        self.assertIn("<td>TITAS</td><td>W$90,00</td><td>Leilão</td>", page)
        self.assertEqual(self.owner(zico), three["id"])
        self.assertEqual((self.left(self.one), self.left(three)), ((240, 0), (110, 0)))

    def test_leading_auctions_hold_a_squad_place(self):
        zico = add_catalog(self.db, "Zico", price=50)
        trade.buy(self.db, self.one, zico)
        trade.offer(self.db, self.one, zico, "auction", 5)
        for i in range(2):
            trade.buy(self.db, self.two, add_catalog(self.db, f"Gol{i}", position=0, price=5))
        for i in range(22):
            trade.buy(self.db, self.two, add_catalog(self.db, f"L{i}", price=5))
        trade.bid(self.db, self.two, trade.listings(self.db, self.season)[0]["listing_id"], 5)
        self.fails("já somam 25", trade.buy, self.two, add_catalog(self.db, "Mais", price=5))

    def test_removed_leader_and_closed_season(self):
        zico, pele = add_catalog(self.db, "Zico", price=50), add_catalog(self.db, "Pele", price=50)
        trade.buy(self.db, self.one, zico)
        trade.buy(self.db, self.one, pele)
        trade.offer(self.db, self.one, zico, "auction", 60)
        trade.bid(self.db, self.two, trade.listings(self.db, self.season)[0]["listing_id"], 70)
        self.assertTrue(store.remove_team(self.db, self.season, self.two["id"]))
        row = trade.listings(self.db, self.season)[0]
        self.assertEqual((row["top_id"], row["top_bid"], row["bids"], row["ends_at"]), (None, None, 0, None))
        store.update_season(self.db, self.season, "closed", max_teams=2)
        self.assertEqual(trade.listings(self.db, self.season), [])
        self.assertEqual(self.owner(zico), self.one["id"])
        self.fails("encerradas", trade.offer, self.one, pele, "fixed", 5)
        self.fails("encerradas", trade.draw, self.one)

    def test_draws(self):
        ids = {}
        for position in range(8):
            for i in range(40):
                ids[position, i] = add_catalog(self.db, f"P{position}N{i}", position=position, price=10 + i)
        limits = trade.cutoffs(self.db, store.season(self.db, self.season))
        self.assertEqual(limits, {p: 46 for p in range(8)})                         # 10% de 40 = os 4 mais caros
        self.fails("só entra à venda por sorteio", trade.buy, self.one, ids[6, 36])
        trade.buy(self.db, self.two, ids[6, 35])
        self.assertEqual(trade.draw(self.db, self.one), 10)
        first = trade.released(self.db, self.season)
        rows = self.db.execute(f"SELECT * FROM editor_players WHERE id IN ({','.join(map(str, first))})").fetchall()
        self.assertEqual(len(rows), 10)
        self.assertTrue(all(r["price"] >= 46 for r in rows))
        self.assertEqual({r["position"] for r in rows}, set(range(8)))              # todas as posições
        self.assertEqual(trade.draw(self.db, self.two), 10)                         # o do outro time soma, sem repetir
        both = trade.released(self.db, self.season)
        self.assertEqual(len(both), 20)
        line = next(r for r in rows if r["position"])
        trade.buy(self.db, self.two, line["id"])                                    # qualquer time compra
        page = self.client(self.players[0]).get(f"/temporada/{self.season}/mercado").get_data(as_text=True)
        self.assertIn("2 de 3 sorteios restantes", page)
        self.assertIn('Sorteados à venda <span class="badge">19</span>', page)
        trade.draw(self.db, self.one)
        now_free = trade.released(self.db, self.season)
        self.assertTrue(both - first <= now_free)                                   # os do outro time ficam
        self.assertFalse(first & now_free)
        sent = self.client(self.players[0]).post(f"/temporada/{self.season}/sortear", data={"csrf_token": CSRF}, follow_redirects=True)
        self.assertIn("Sorteio feito", sent.get_data(as_text=True))
        self.fails("já usou os 3", trade.draw, self.one)
        store.update_season(self.db, self.season, "open", max_teams=2, elite_percent=0)
        self.assertEqual(trade.cutoffs(self.db, store.season(self.db, self.season)), {})
        self.fails("Alto nível", store.update_season, self.season, "open", max_teams=2, elite_percent=51)

    def test_draw_without_players_is_not_spent(self):
        self.fails("não foi gasto", trade.draw, self.one)
        self.assertEqual(trade.draws_left(self.db, self.one), 3)

    def test_deal_routes(self):
        zico = add_catalog(self.db, "Zico", price=50)
        trade.buy(self.db, self.one, zico)
        base, seller, buyer = f"/temporada/{self.season}/", self.client(self.players[0]), self.client(self.players[1])

        def post(client, path, **data):
            return client.post(base + path, data={"csrf_token": CSRF, **data}, follow_redirects=True).get_data(as_text=True)
        self.assertEqual(seller.post(base + "vender", data={"jogador": zico}).status_code, 400)
        self.assertIn("valor inteiro", post(seller, "vender", jogador=zico, tipo="fixa", valor="abc"))
        self.assertIn("Leilão aberto", post(seller, "vender", jogador=zico, tipo="leilao", valor=60))
        sale = trade.listings(self.db, self.season)[0]["listing_id"]
        self.assertIn("Cancelar venda", seller.get(base + "elenco").get_data(as_text=True))
        self.assertIn("O maior lance é seu", post(buyer, f"negocios/{sale}/lance", valor=61))
        page = seller.get(base + "elenco").get_data(as_text=True)
        self.assertIn("W$ 61", page)
        self.assertNotIn("Cancelar venda", page)
        self.assertIn("<strong>W$ 61</strong> em lances", buyer.get(base + "negocios").get_data(as_text=True))
        self.assertEqual(buyer.post(base + f"negocios/{sale}/outro", data={"csrf_token": CSRF}).status_code, 404)
        self.assertIn("em leilão", buyer.get(base + "mercado?situacao=donos").get_data(as_text=True))

    def test_pages_and_access(self):
        zico = add_catalog(self.db, "Zico", price=50)
        add_catalog(self.db, "Goleirao", position=0, price=20)
        self.db.commit()
        page, client = f"/temporada/{self.season}/", self.client(self.players[0])
        for path in ("elenco", "formacao", "estrategia", "mercado", "negocios", "bandeira", "uniformes"):
            self.assertEqual(client.get(page + path).status_code, 200, path)
            self.assertEqual(self.client(self.players[2]).get(page + path).location, "/temporada/")
            self.assertIn("/conta/entrar", self.client().get(page + path).location)
        self.assertNotIn("Goleirao", client.get(page + "mercado?nome=zíco").get_data(as_text=True))
        for order in ("nome", "barato", "VEL", "x"):
            self.assertIn("Goleirao", client.get(page + f"mercado?posicao=0&ordem={order}").get_data(as_text=True))
        self.assertEqual(client.post(page + "comprar", data={"jogador": zico}).status_code, 400)
        sent = client.post(page + "comprar", data={"csrf_token": CSRF, "jogador": zico, "voltar": "//outro.site"})
        self.assertEqual(sent.location, page + "mercado")
        self.assertNotIn("Zico", self.client(self.players[1]).get(page + "mercado").get_data(as_text=True))
        self.assertIn("Zico", self.client(self.players[1]).get(page + "mercado?situacao=todos").get_data(as_text=True))
        self.assertIn("LOBOS", self.client().get("/temporada/").get_data(as_text=True))

    def test_admin(self):
        zico = add_catalog(self.db, "Zico", price=50)
        other = add_catalog(self.db, "Zico", price=30, source="brasil")
        trade.buy(self.db, self.one, zico)
        base, client = "/admin/temporadas/", self.client(admin=True)
        for path in ("", str(self.season), "homonimos?nome=zico"):
            self.assertEqual(client.get(base + path).status_code, 200, path)
            self.assertEqual(self.client(self.players[0]).get(base + path).status_code, 302)
        store.separate(self.db, other)
        trade.buy(self.db, self.one, other)
        self.fails("um time já tem duas", store.unite, other)
        self.db.execute("UPDATE editor_squad SET team_id = ? WHERE catalog_id = ?", (self.two["id"], other))
        self.db.commit()
        store.unite(self.db, other)      # em times diferentes, pode
        html = client.post(base + f"{self.season}/gerar", data={"csrf_token": CSRF}, follow_redirects=True).get_data(as_text=True)
        self.assertIn("pelo menos 2 times completos", html)
        client.post(base + f"{self.season}/time/{self.one['id']}/remover", data={"csrf_token": CSRF})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM editor_squad").fetchone()[0], 1)
        self.assertEqual(client.get(base + f"{self.season}/iso").status_code, 404)
        self.fails("Encerre a temporada", store.create_season, "Outra", 4)

    # --- Carteira e contratos ---------------------------------------------------

    def full(self, team, player, price=2, prefix="A"):
        """Um elenco de 23 com 2 goleiros."""
        self.money(500, player)
        return [trade.buy(self.db, team, add_catalog(self.db, f"{prefix}{i}", position=0 if i < 2 else 6, price=price))["id"] for i in range(23)]

    def next_season(self, **changes):
        store.update_season(self.db, self.season, "closed", **changes)
        new = store.create_season(self.db, "Temporada 2", 3)[0]
        return new, *(store.team_of(self.db, new, p) for p in self.players[:2])

    def late(self, season):
        self.db.execute("UPDATE editor_seasons SET created_at = '2020-01-01T00:00:00+00:00' WHERE id = ?", (season,))
        self.db.commit()

    def test_first_participation_gives_money_once(self):
        store.update_season(self.db, self.season, "open", max_teams=3, bonus=300, entry_fee=50)
        page = self.client(self.players[2]).get("/temporada/").get_data(as_text=True)
        self.assertIn("você ganha W$300,00", page)
        sent = self.client(self.players[2]).post(f"/temporada/{self.season}/participar", follow_redirects=True,
                                                 data={"csrf_token": CSRF, "nome": "TITAS", "sigla": "TIT"}).get_data(as_text=True)
        self.assertIn("Você ganhou W$300,00", sent)
        self.assertEqual(wallet.balance(self.db, self.players[2]), 50000)
        store.remove_team(self.db, self.season, store.team_of(self.db, self.season, self.players[2])["id"])
        self.assertEqual(wallet.balance(self.db, self.players[2]), 50000)
        self.assertIn("A inscrição custa W$50,00", self.client(self.players[2]).get("/temporada/").get_data(as_text=True))
        store.join(self.db, self.season, self.players[2], "TITAS", "TIT")      # de novo: paga, não ganha
        self.assertEqual(wallet.balance(self.db, self.players[2]), 45000)
        store.remove_team(self.db, self.season, store.team_of(self.db, self.season, self.players[2])["id"])
        self.assertEqual(wallet.balance(self.db, self.players[2]), 50000)      # a inscrição volta
        self.money(10, self.players[2])
        self.fails("inscrição custa W\\$50,00", store.join, self.season, self.players[2], "TITAS", "TIT")

    def test_removed_team_gets_back_what_it_spent(self):
        zico, pele = add_catalog(self.db, "Zico", price=50), add_catalog(self.db, "Pele", price=30)
        trade.buy(self.db, self.one, zico)
        trade.buy(self.db, self.two, pele)
        trade.offer(self.db, self.one, zico, "auction", 20)
        trade.bid(self.db, self.two, trade.listings(self.db, self.season)[0]["listing_id"], 25)
        self.assertEqual(wallet.balance(self.db, self.players[1]), 14500)
        store.remove_team(self.db, self.season, self.one["id"])                # quem vendia: o lance do outro volta
        self.assertEqual([wallet.balance(self.db, p) for p in self.players[:2]], [20000, 17000])
        store.remove_team(self.db, self.season, self.two["id"])
        self.assertEqual(wallet.balance(self.db, self.players[1]), 20000)

    def test_closing_returns_the_leading_bid(self):
        zico = add_catalog(self.db, "Zico", price=50)
        trade.buy(self.db, self.one, zico)
        trade.offer(self.db, self.one, zico, "auction", 20)
        trade.bid(self.db, self.two, trade.listings(self.db, self.season)[0]["listing_id"], 25)
        store.update_season(self.db, self.season, "closed")
        self.assertEqual(wallet.balance(self.db, self.players[1]), 20000)
        self.assertEqual(self.owner(zico), self.one["id"])

    def test_new_season_brings_teams_with_contracts_to_renew(self):
        ids = self.full(self.one, self.players[0], price=9)
        self.money(20, self.players[0])
        box = mailer.outbox()
        store.update_season(self.db, self.season, "closed", renew_percent=20, max_teams=2)
        admin = self.client(admin=True)
        self.assertIn("finaliza a Temporada 1", admin.get("/admin/temporadas/").get_data(as_text=True))
        made = admin.post("/admin/temporadas/nova", data={"csrf_token": CSRF, "nome": "Temporada 2", "vagas": 3}, follow_redirects=True).get_data(as_text=True)
        self.assertIn("2 times vieram da anterior", made)
        self.assertEqual(len(box), 1)      # o outro não tem jogadores
        self.assertIn("W$41,40", box[0].get_body(("plain",)).get_content())
        new = self.db.execute("SELECT MAX(id) FROM editor_seasons").fetchone()[0]
        team = store.team_of(self.db, new, self.players[0])
        self.assertEqual((team["name"], team["abbr"], team["fee_due"]), ("LOBOS", "LOB", 0))
        info = store.summary(self.db, team, store.squad(self.db, team["id"]))
        self.assertEqual((info["count"], info["signed"], info["pending"], info["steps"]["squad"]), (23, 0, 23, False))
        self.fails("já é do LOBOS", trade.buy, store.team_of(self.db, new, self.players[1]), ids[0])      # ninguém tira antes do prazo
        client, base = self.client(self.players[0]), f"/temporada/{new}/"

        def post(action, **data):
            return client.post(base + "contrato/" + action, data={"csrf_token": CSRF, **data}, follow_redirects=True).get_data(as_text=True)
        page = client.get(base + "elenco").get_data(as_text=True)
        for text in ("23 contratos a renovar", "Renovar por W$1,80", "Vender por W$ 6", "Renovar todos por W$41,40", "não paga todos"):
            self.assertIn(text, page)
        self.assertIn("Saldo insuficiente", post("renovar-todos"))
        self.assertEqual(wallet.balance(self.db, self.players[0]), 2000)       # nada pela metade
        self.assertIn("Contrato renovado por W$1,80", post("renovar", jogador=ids[0]))
        self.assertIn("não tem contrato a renovar", post("renovar", jogador=ids[0]))
        self.assertEqual(wallet.balance(self.db, self.players[0]), 1820)
        self.assertIn("voltou ao mercado", post("dispensar", jogador=ids[1]))
        self.assertIsNone(self.db.execute("SELECT 1 FROM editor_squad WHERE season_id = ? AND catalog_id = ?", (new, ids[1])).fetchone())
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM editor_squad WHERE season_id = ?", (self.season,)).fetchone()[0], 23)      # a anterior fica como estava
        self.assertEqual(client.post(base + "contrato/outra", data={"csrf_token": CSRF}).status_code, 404)
        self.assertEqual(client.post(base + "contrato/renovar", data={"jogador": ids[2]}).status_code, 400)
        self.money(100, self.players[0])
        self.assertIn("21 contratos renovados por W$37,80", post("renovar-todos"))
        self.assertEqual(wallet.balance(self.db, self.players[0]), 6220)
        self.assertEqual(self.client(admin=True).get(f"/admin/temporadas/{new}").status_code, 200)

    def test_contract_sale_with_discount_and_deadline(self):
        zico = add_catalog(self.db, "Zico", price=50)
        trade.buy(self.db, self.two, zico)
        trade.offer(self.db, self.two, zico, "fixed", 90)
        trade.take(self.db, self.one, trade.listings(self.db, self.season)[0]["listing_id"], 90)
        others = [trade.buy(self.db, self.one, add_catalog(self.db, f"N{i}", price=10))["id"] for i in range(3)]
        self.money(200, *self.players[:2])
        new, one, two = self.next_season()
        self.fails("venda com desconto", trade.offer, one, zico, "fixed", 90)
        self.assertEqual(contracts.sell(self.db, one, zico), 63)               # 90 pagos - 30%
        self.fails("já está à venda", contracts.sell, one, zico)
        self.assertEqual(contracts.renew(self.db, one, others[0]), (1, 200))
        contracts.sell(self.db, one, others[1])
        contracts.sell(self.db, one, others[2])
        self.fails("Não há contratos a renovar", contracts.renew, one)         # "todos" pula quem está à venda
        trade.withdraw(self.db, one, next(r["listing_id"] for r in trade.listings(self.db, new) if r["catalog_id"] == others[2]))
        contracts.renew(self.db, one, others[1])                               # renovar tira da venda
        self.assertEqual([r["catalog_id"] for r in trade.listings(self.db, new)], [zico])
        self.late(new)
        page = self.client(self.players[0]).get(f"/temporada/{new}/elenco").get_data(as_text=True)      # abrir a página solta quem venceu
        self.assertIn("O prazo terminou", page)
        self.assertNotIn("Cancelar venda", page)
        self.assertEqual({p["id"] for p in store.squad(self.db, one["id"])}, {zico, others[0], others[1]})
        sale = trade.listings(self.db, new)[0]["listing_id"]
        self.fails("prazo da renovação já passou", trade.withdraw, one, sale)
        trade.buy(self.db, two, others[2])                                     # o que saiu já está no mercado
        trade.take(self.db, two, sale, 63)
        self.assertEqual([wallet.balance(self.db, p) for p in self.players[:2]], [20000 - 400 + 6300, 20000 - 1000 - 6300])
        row = next(p for p in store.squad(self.db, two["id"]) if p["id"] == zico)
        self.assertEqual((row["paid"], row["pending"]), (63, 0))               # quem compra já tem contrato

    def test_closing_frees_who_was_not_renewed(self):
        ids = [trade.buy(self.db, self.one, add_catalog(self.db, f"N{i}", price=10))["id"] for i in range(3)]
        new, one, _two = self.next_season()
        contracts.renew(self.db, one, ids[0])
        contracts.sell(self.db, one, ids[1])
        store.update_season(self.db, new, "closed")
        self.assertEqual([p["id"] for p in store.squad(self.db, one["id"])], [ids[0]])
        self.fails("mais nova", store.update_season, self.season, "open")

    def test_entry_fee_of_the_second_season(self):
        zico = trade.buy(self.db, self.one, add_catalog(self.db, "Zico", price=10))["id"]
        self.money(30, self.players[0])
        new, one, _two = self.next_season(entry_fee=25)
        self.assertEqual(one["fee_due"], 2500)
        self.fails("Pague a inscrição", contracts.renew, one, zico)
        self.fails("Pague a inscrição", trade.buy, one, add_catalog(self.db, "Pele", price=5))
        page = self.client(self.players[0]).get(f"/temporada/{new}/elenco").get_data(as_text=True)
        self.assertIn("custa W$25,00", page)
        self.client(self.players[0]).post(f"/temporada/{new}/contrato/inscricao", data={"csrf_token": CSRF})
        self.assertEqual(wallet.balance(self.db, self.players[0]), 500)
        one = store.team_of(self.db, new, self.players[0])
        self.fails("já está paga", store.pay_fee, one)
        contracts.renew(self.db, one, zico)
        self.assertEqual(wallet.balance(self.db, self.players[0]), 300)

    def test_free_renewal_and_small_season(self):
        trade.buy(self.db, self.one, add_catalog(self.db, "Zico", price=10))
        store.update_season(self.db, self.season, "open", max_teams=3)
        store.join(self.db, self.season, self.players[2], "TITAS", "TIT")
        store.update_season(self.db, self.season, "closed", renew_percent=0)
        self.fails("abra pelo menos 3", store.create_season, "Temporada 2", 2)
        new = store.create_season(self.db, "Temporada 2", 3)[0]
        self.assertEqual(self.db.execute("SELECT pending FROM editor_squad WHERE season_id = ?", (new,)).fetchone()[0], 0)

    def test_old_wallet_table_accepts_the_season(self):
        from app.db import allow_season_wallet
        before = [tuple(r) for r in self.db.execute("SELECT * FROM wallet_entries ORDER BY id")]
        sql = self.db.execute("SELECT sql FROM sqlite_master WHERE name = 'wallet_entries'").fetchone()[0]
        self.db.executescript("ALTER TABLE wallet_entries RENAME TO x;" + sql[:sql.index(", 'temporada_bonus'")] + sql[sql.index("'temporada_renovacao'") + 21:]
                              + "; INSERT INTO wallet_entries SELECT * FROM x WHERE kind NOT LIKE 'temporada%'; DROP TABLE x;")
        allow_season_wallet(self.db)
        allow_season_wallet(self.db)      # repetir não muda nada
        self.assertEqual([tuple(r) for r in self.db.execute("SELECT * FROM wallet_entries ORDER BY id")], [b for b in before if not b[3].startswith("temporada")])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type = 'index' AND name LIKE 'wallet_entries_%idx'").fetchone()[0], 3)
        self.db.execute("DELETE FROM wallet_entries")
        self.db.execute("UPDATE players SET wallet_cents = 0, wallet_started_at = 'x'")
        self.money(1, *self.players)
        wallet.post(self.db, self.players[0], 100, "temporada_venda", "z")
        self.db.commit()


if __name__ == "__main__":
    unittest.main()
