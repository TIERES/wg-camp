"""Temporada de organizador: a liberação, as ISOs de mercado (envio em partes e broadcaster), quem se inscreve
e o fechamento do mercado, que vira campeonato."""
import io
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import mailer, wallet
from app.broadcaster import _hash
from app.db import get_db, init_db, now
from app.team_editor import catalog, championship, contracts, flags, kit, market, pixels, starters, store, trade
from tests.test_team_editor import CSRF, add_catalog, details, png
from tests.test_tournament_store import add_player, make_app

SECTORS = 2352 * 4


def fake_players(prefix, count=4, level=3):
    return [{"name": f"{prefix}{i}", "attr": f"{level}{i:023x}", "position": i % 8, "skills": [level] * 16, "price": 20 + i, "teams": [f"{prefix} FC"]}
            for i in range(count)]


class OrganizerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.app = make_app(root)
        self.app.config.update(EDITOR_DIR=str(root / "editor"), EDITOR_ISOS_DIR=str(root / "isos"), TOURNAMENT_IMAGES_DIR=str(root / "imagens"),
                               TEAM_LOGOS_DIR=str(root / "escudos"))
        (root / "editor").mkdir()
        (root / "escudos").mkdir()
        (root / "isos").mkdir()
        for file in (root / "editor" / kit.MAP_FILE, root / "editor" / catalog.BASE_CHD, root / "isos" / catalog.BASE_ISO):
            file.write_bytes(b"x")
        for name, value in (("MIN_SIZE", 1), ("PART", 2352)):
            patch = mock.patch.object(market, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(catalog, "MIN_PLAYERS", 2)
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(starters, "PLAYERS", ())      # os testes montam o elenco do zero
        patch.start()
        self.addCleanup(patch.stop)
        self.context = self.app.app_context()
        self.context.push()
        init_db()
        self.db = get_db()
        self.boss, self.friend, self.other = (add_player(self.db, name) for name in ("chefe", "amigo", "outro"))
        self.db.execute("UPDATE players SET email_verified_at = ?", (now(),))
        self.db.execute("INSERT INTO users (username, password_hash, created_at, updated_at) VALUES ('adm', 'x', ?, ?)", (now(), now()))
        self.db.execute("INSERT INTO friendships (requester_id, addressee_id, status, created_at) VALUES (?, ?, 'accepted', ?)",
                        (self.boss, self.friend, now()))
        self.agent = self.db.execute("INSERT INTO broadcast_agents (name, token_hash, created_at) VALUES ('notebook', ?, ?)",
                                     (_hash("segredo"), now())).lastrowid
        self.db.commit()

    def tearDown(self):
        self.context.pop()
        self.temp.cleanup()

    def client(self, player=None, admin=False):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["csrf_token"] = CSRF
            if player:
                session["player_id"] = player
            if admin:
                session["user_id"] = 1
        return client

    def post(self, client, url, **data):
        return client.post(url, data={"csrf_token": CSRF, **data})

    def allow(self, isos=2):
        market.allow(self.db, self.boss, True, isos, self.agent)
        return market.organizer(self.db, self.boss)

    def upload(self, name, players, legends=0, size=SECTORS):
        """Envia uma ISO pelo site, em partes; a leitura devolve players."""
        client, data = self.client(self.boss), bytes(size)
        with mock.patch.object(catalog, "read", return_value=players), mock.patch.object(market.voice, "extract", return_value=0):
            answer = self.post(client, "/temporada/mercado/enviar", nome=name, lendas=legends, arquivo=f"{name}.bin", tamanho=size).get_json()
            if "error" in answer:
                return answer
            done = answer["received"]
            while done < size:
                sent = self.post(client, f"/temporada/mercado/{answer['key']}/parte", pos=done, parte=(io.BytesIO(data[done:done + 2352]), "p")).get_json()
                self.assertGreater(sent["received"], done)
                done = sent["received"]
        return answer["key"]

    def season(self, access="public", fee=10, organizer=None, name="Copa do Chefe", **changes):
        key = "m-teste"
        self.db.execute("INSERT OR IGNORE INTO editor_sources (key, organizer_id, name, status, created_at, updated_at) VALUES (?, ?, 'Mercado', 'ready', ?, ?)",
                        (key, self.boss, now(), now()))
        self.db.commit()
        return store.create_season(self.db, organizer or self.boss, details(
            name, **{"access": access, "entry_fee": fee, "scorer_prize": 1, **changes}))[0]

    def complete(self, season, player, name, color=(200, 10, 10, 255)):
        """Um time completo, com o elenco direto no banco."""
        store.join(self.db, season, player, name, name[:3])
        team = store.team_of(self.db, season, player)
        for i in range(23):
            pid = add_catalog(self.db, f"{name}{i}", position=0 if i < 2 else 1 + i % 7, price=5, source="m-teste")
            self.db.execute("INSERT INTO editor_squad (season_id, person_key, team_id, catalog_id, bought_at, paid) VALUES (?, ?, ?, ?, ?, 5)",
                            (season, f"{name}{i}".lower(), team["id"], pid, now()))
        kit = json.dumps({side: {"number": "#ffffff"} for side in ("home", "away")})
        self.db.execute("UPDATE editor_teams SET flag = ?, home = ?, away = ?, kit_design = ? WHERE id = ?",
                        (png(flags.SHEET, color), png((4, 4)), png((4, 4)), kit, team["id"]))
        self.db.commit()
        return team["id"]

    def test_allowing_a_player(self):
        self.assertEqual(self.client(self.boss).get("/temporada/minhas").status_code, 403)
        admin = self.client(admin=True)
        page = admin.get("/admin/jogadores").get_data(as_text=True)
        self.assertIn("data-player-season", page)
        self.assertIn("notebook", page)
        url = f"/admin/temporadas/organizador/{self.boss}"
        self.post(admin, url, acao="liberar", isos=2)                             # sem escolher o broadcaster
        self.assertIsNone(market.organizer(self.db, self.boss))
        self.assertEqual(self.post(self.client(self.boss), url, acao="liberar", isos=3, broadcaster=self.agent).location, "/admin/login")
        self.post(admin, url, acao="liberar", isos=2, broadcaster=self.agent)
        permit = market.organizer(self.db, self.boss)
        self.assertEqual((permit["max_isos"], permit["agent_id"]), (2, self.agent))
        self.assertIn("0 de 2", self.client(self.boss).get("/temporada/minhas").get_data(as_text=True))
        self.assertIn("chefe", admin.get("/admin/temporadas/").get_data(as_text=True))
        self.assertEqual(self.client(self.boss).get("/temporada/nova").location, "/temporada/minhas")      # sem ISO ainda
        self.post(admin, url, acao="bloquear")
        self.assertEqual(self.client(self.boss).get("/temporada/minhas").status_code, 403)

    def test_market_iso_upload(self):
        self.allow()
        key = self.upload("Europa", fake_players("Alfa"))
        row = market.sources(self.db, self.boss)[0]
        self.assertEqual((row["key"], row["status"], row["players"], row["agent_state"], len(row["md5"])), (key, "ready", 4, "waiting", 32))
        self.assertIn("já tem uma ISO", self.upload("europa", [])["error"])
        self.upload("Brasil", fake_players("Beta"))
        self.assertIn("até 2 ISOs", self.upload("Outra", [])["error"])
        page = self.client(self.boss).get("/temporada/minhas").get_data(as_text=True)
        self.assertIn("4 jogadores, esperando o broadcaster", page)
        self.assertEqual(self.client(self.other).get("/temporada/minhas").status_code, 403)
        market.remove(self.db, self.app, self.boss, key)
        self.assertFalse(market.path_of(self.app, key).exists())
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM editor_players WHERE source = ?", (key,)).fetchone()[0], 0)

    def test_upload_continues_and_refuses_what_is_not_the_game(self):
        permit = self.allow()
        row = market.start(self.db, self.app, permit, "Europa", 0, "a.bin", SECTORS)
        self.assertEqual(market.add_part(self.db, self.app, row, 0, bytes(2352)), 2352)
        self.assertEqual(market.add_part(self.db, self.app, row, 0, bytes(2352)), 2352)      # parte repetida
        again = market.start(self.db, self.app, permit, "Europa", 0, "a.bin", SECTORS)
        self.assertEqual((again["key"], market.received(self.app, again)), (row["key"], 2352))
        for bad in (b"", bytes(2353)):
            with self.assertRaisesRegex(store.EditorError, "Parte inválida"):
                market.add_part(self.db, self.app, row, 2352, bad)
        for size in (0, 2353, market.MAX_SIZE + 2352):
            with self.assertRaisesRegex(store.EditorError, "2352 bytes"):
                market.start(self.db, self.app, permit, "X1", 0, "b.bin", size)
        for i in range(1, 4):      # zeros não são uma ISO de PlayStation
            market.add_part(self.db, self.app, row, i * 2352, bytes(2352))
        row = market.sources(self.db, self.boss)[0]
        self.assertEqual(row["status"], "error")
        self.assertIn("PlayStation", row["error"])
        self.assertFalse(market.path_of(self.app, row["key"]).exists())

    def test_same_player_in_a_new_iso_keeps_the_owner(self):
        self.allow()
        key = self.upload("Europa", fake_players("Alfa"))
        season = self.season()
        store.join(self.db, season, self.boss, "LOBOS", "LOB")
        team = store.team_of(self.db, season, self.boss)
        first = self.db.execute("SELECT id FROM editor_players WHERE source = ? ORDER BY id", (key,)).fetchone()[0]
        trade.buy(self.db, team, first)
        with self.assertRaisesRegex(store.EditorError, "times inscritos"):
            market.remove(self.db, self.app, self.boss, key)
        self.db.execute("UPDATE editor_seasons SET status = 'closed'")
        self.db.commit()
        market.remove(self.db, self.app, self.boss, key)
        self.assertEqual([p["id"] for p in store.squad(self.db, team["id"])], [first])
        new = self.upload("Europa nova", fake_players("Alfa", 5))
        rows = self.db.execute("SELECT id, source, gone FROM editor_players WHERE source IN (?, ?) ORDER BY id", (key, new)).fetchall()
        self.assertEqual((len(rows), rows[0]["id"], rows[0]["source"], sum(r["gone"] for r in rows)), (5, first, new, 0))

    def test_broadcaster_stores_and_drops(self):
        self.allow()
        key = self.upload("Seleções", fake_players("Alfa"))
        client, auth = self.app.test_client(), {"Authorization": "Bearer segredo"}

        def poll(**status):
            return client.post("/api/broadcaster/poll", json={"version": "a", "slots": 1, "status": status, "jobs": []}, headers=auth).get_json()["market"]
        self.assertEqual(poll(), [])                                                          # agente antigo
        item = poll(mercado=True)[0]
        self.assertEqual((item["key"], item["action"], item["size"], item["file"]), (key, "store", SECTORS, f"chefe-selecoes-{key}.bin"))
        self.assertEqual(client.get(f"/api/broadcaster/mercado/{key}").status_code, 401)
        self.assertEqual(client.get("/api/broadcaster/mercado/../../x", headers=auth).status_code, 404)
        parts = [client.get(f"/api/broadcaster/mercado/{key}?pos={i * 2352}", headers=auth).data for i in range(4)]
        self.assertEqual(b"".join(parts), bytes(SECTORS))

        def report(**data):
            return client.post(f"/api/broadcaster/mercado/{key}", json=data, headers=auth).status_code
        self.assertEqual(report(state="error", error="disco cheio"), 200)
        report(state="stored", md5="0" * 32)                                                    # não confere: continua no site
        self.assertTrue(market.path_of(self.app, key).exists())
        report(state="stored", md5=item["md5"])
        self.assertFalse(market.path_of(self.app, key).exists())
        self.assertEqual(poll(mercado=True), [])
        market.remove(self.db, self.app, self.boss, key)
        self.assertEqual([i["action"] for i in poll(mercado=True)], ["drop"])
        report(state="dropped")
        self.assertEqual(poll(mercado=True), [])

    def test_each_organizer_has_his_own_market_and_season(self):
        self.allow()
        rival = self.season(organizer=self.other, name="Copa do Outro")
        season = self.season()
        self.db.execute("INSERT INTO editor_sources (key, organizer_id, name, created_at, updated_at) VALUES ('lendas', ?, 'Lendas', ?, ?)", (self.other, now(), now()))
        ours, his = add_catalog(self.db, "Zico", price=20), add_catalog(self.db, "Rivaldo", price=20, source="m-teste")
        for target in (rival, season):
            store.join(self.db, target, self.friend, "LOBOS", "LOB")
        for target, good, bad in ((rival, ours, his), (season, his, ours)):
            team = store.team_of(self.db, target, self.friend)
            with self.assertRaisesRegex(store.EditorError, "não encontrado"):
                trade.buy(self.db, team, bad)
            trade.buy(self.db, team, good)
        page = self.client(self.friend).get(f"/temporada/{season}/mercado?situacao=todos").get_data(as_text=True)
        self.assertIn("Rivaldo", page)
        self.assertNotIn("Zico", page)
        self.assertIn("<dd>Mercado</dd>", page)
        with self.assertRaisesRegex(store.EditorError, "Encerre a temporada"):
            self.season()
        with self.assertRaisesRegex(store.EditorError, "não encontrado"):
            store.separate(self.db, ours, self.boss)
        page = self.client(self.friend).get("/temporada/").get_data(as_text=True)
        self.assertIn("Copa do Outro", page)
        self.assertIn("Copa do Chefe", page)

    def test_bonus_once_and_everyone_pays_the_fee(self):
        season = self.season(fee=10)
        before = wallet.balance(self.db, self.friend)
        store.join(self.db, season, self.friend, "LOBOS", "LOB")
        start = self.db.execute("SELECT COALESCE(SUM(amount_cents), 0) FROM wallet_entries WHERE player_id = ? AND kind = 'bonus_inicial'", (self.friend,)).fetchone()[0]
        self.assertEqual(wallet.balance(self.db, self.friend) - before - start, 50000 - 1000)
        self.assertEqual(store.team_of(self.db, season, self.friend)["fee_paid"], 1000)
        page = self.client(self.other).get(f"/temporada/{season}").get_data(as_text=True)
        self.assertIn("você ganha W$500,00", page)
        self.assertIn("A inscrição custa W$10,00", page)
        with self.assertRaisesRegex(store.EditorError, "não pode mais mudar"):
            store.update_details(self.db, season, {"name": "Copa", "entry_fee": 20})

    def test_bonus_once_per_organizer(self):
        first = self.season(fee=0)
        store.join(self.db, first, self.friend, "LOBOS", "LOB")
        self.db.execute("INSERT INTO editor_sources (key, organizer_id, name, status, created_at, updated_at) VALUES ('m-outro', ?, 'Outro', 'ready', ?, ?)",
                        (self.other, now(), now()))
        self.db.commit()
        second = store.create_season(self.db, self.other, details("Copa do Outro"))[0]
        page = lambda season: self.client(self.friend).get(f"/temporada/{season}").get_data(as_text=True)
        self.assertIn("na primeira vez em uma temporada de outro, você ganha W$500,00", page(second))
        before = wallet.balance(self.db, self.friend)
        answer = self.post(self.client(self.friend), f"/temporada/{second}/participar", nome="LOBOS", sigla="LOB")
        self.assertEqual((answer.location, wallet.balance(self.db, self.friend) - before), (f"/temporada/{second}/mercado", 50000))
        # O time removido não ganha de novo, e na temporada seguinte do mesmo organizador também não.
        store.remove_team(self.db, second, store.team_of(self.db, second, self.friend)["id"])
        self.assertNotIn("você ganha", page(second))
        self.assertEqual(store.join(self.db, second, self.friend, "LOBOS", "LOB"), 0)
        self.assertEqual(wallet.balance(self.db, self.friend) - before, 50000)

    def test_who_can_join(self):
        for access, allowed in (("friends", True), ("invited", False)):
            season = self.season(access)
            with self.assertRaisesRegex(store.EditorError, "somente para"):
                store.join(self.db, season, self.other, "RAIO", "RAI")
            self.assertNotIn("Copa do Chefe", self.client(self.other).get("/temporada/").get_data(as_text=True))
            page = self.client(self.other).get(f"/temporada/{season}").get_data(as_text=True)
            self.assertNotIn('data-dialog="participar"', page)
            if not allowed:
                with self.assertRaisesRegex(store.EditorError, "convidados"):
                    store.join(self.db, season, self.friend, "LOBOS", "LOB")
                reply = self.post(self.client(self.boss), f"/temporada/{season}/convidar", invite_ids=[self.friend, self.other])
                self.assertEqual(reply.location, f"/temporada/{season}/gerenciar")
                self.assertEqual([row[0] for row in self.db.execute("SELECT player_id FROM editor_invites")], [self.friend])      # outro não é amigo
                page = self.client(self.friend).get(f"/temporada/{season}").get_data(as_text=True)
                self.assertIn('data-dialog="participar"', page)
            store.join(self.db, season, self.friend, "LOBOS", "LOB")
            self.db.execute("DELETE FROM editor_seasons")
            self.db.commit()

    def test_only_the_organizer_manages(self):
        season = self.season()
        self.assertEqual(self.client(self.friend).get(f"/temporada/{season}/gerenciar").status_code, 403)
        self.assertEqual(self.post(self.client(self.friend), f"/temporada/{season}/fechar").status_code, 403)
        self.assertIn("/conta/entrar", self.client().get(f"/temporada/{season}/gerenciar").location)
        for client in (self.client(self.boss), self.client(admin=True)):
            self.assertEqual(client.get(f"/temporada/{season}/gerenciar").status_code, 200)
        another = self.season(organizer=self.other)
        self.assertEqual(self.client(self.boss).get(f"/temporada/{another}/gerenciar").status_code, 403)

    def money(self, *players, value=300):
        for player in players:
            wallet.ensure_wallet(self.db, player)
            wallet.post(self.db, player, value * 100 - wallet.balance(self.db, player), "ajuste_admin", f"t{player}{value}", allow_negative=True)
        self.db.commit()

    def test_manager_changes_a_squad(self):
        self.allow()
        season = self.season(fee=0)
        for player, name in ((self.boss, "CHEFES"), (self.friend, "AMIGOS"), (self.other, "OUTROS")):
            store.join(self.db, season, player, name, name[:3])
        self.money(self.boss, self.friend, self.other)
        mine, team, third = (store.team_of(self.db, season, p) for p in (self.boss, self.friend, self.other))
        old, star, zico = (add_catalog(self.db, name, price=price, teams=teams, source="m-teste") for name, price, teams in (
            ("Ronaldo", 40, "Brasil 1994"), ("Ronaldo", 50, "Brasil 2002"), ("Zico", 30, "Brasil 1982")))
        for i in range(8):
            add_catalog(self.db, f"Comum{i}", price=10, source="m-teste")
        store.update_season(self.db, season, elite_percent=10)
        self.assertTrue(trade.is_elite({"position": 6, "price": 50}, trade.cutoffs(self.db, store.season(self.db, season))))
        boss, base = self.client(self.boss), f"/temporada/{season}/gerenciar/time/{team['id']}"
        squad = lambda t: {row["id"]: row["paid"] for row in store.squad(self.db, t["id"])}
        for client, code in ((self.client(self.friend), 403), (self.client(self.other), 403), (self.client(), 302)):      # só quem administra
            self.assertEqual(client.get(base).status_code, code)
            self.post(client, base + "/incluir", jogador=star)
        self.assertEqual(squad(team), {})
        self.assertIn("Gerenciar elenco", boss.get(f"/temporada/{season}/gerenciar").get_data(as_text=True))
        page = boss.get(base).get_data(as_text=True)
        for text in ("Elenco do AMIGOS", "Somente por sorteio", "Incluir Ronaldo, Brasil 2002", "O elenco está vazio"):
            self.assertIn(text, page)
        self.post(boss, base + "/incluir", jogador=star)                           # de alto nível, sem sorteio e sem custo
        self.assertEqual((squad(team), wallet.balance(self.db, self.friend)), ({star: 0}, 30000))
        self.post(boss, base + "/incluir", jogador=old)                            # outra versão do mesmo
        self.post(boss, f"/temporada/{season}/gerenciar/time/{third['id']}/incluir", jogador=star)      # já tem dono
        self.assertEqual((squad(team), squad(third)), ({star: 0}, {}))
        # No próprio time o organizador é um participante como os outros; a administração do site mexe em todos.
        own = f"/temporada/{season}/gerenciar/time/{mine['id']}"
        self.assertEqual(boss.get(own).location, f"/temporada/{season}/elenco")
        self.post(boss, own + "/incluir", jogador=zico)
        self.assertEqual(squad(mine), {})
        self.post(self.client(admin=True), own + "/incluir", jogador=zico)
        self.assertEqual(squad(mine), {zico: 0})
        self.post(self.client(admin=True), own + "/remover", jogador=zico)
        self.assertEqual((squad(mine), wallet.balance(self.db, self.boss)), ({}, 30000))
        # Remover devolve o que o dono pagou; o leilão acaba, e o lance volta.
        trade.buy(self.db, team, zico)
        trade.offer(self.db, team, zico, "auction", 35)
        trade.bid(self.db, third, trade.listings(self.db, season)[0]["listing_id"], 60)
        self.assertEqual([wallet.balance(self.db, p) for p in (self.friend, self.other)], [27000, 24000])
        self.assertIn("o lance volta para quem deu", boss.get(base).get_data(as_text=True))
        self.assertIn("recebeu W$30,00 de volta", self.post(boss, base + "/remover", jogador=zico) and boss.get(base).get_data(as_text=True))
        self.assertEqual([wallet.balance(self.db, p) for p in (self.friend, self.other)], [30000, 30000])
        self.assertEqual((squad(team), trade.listings(self.db, season)), ({star: 0}, []))
        self.post(boss, base + "/remover", jogador=zico)                           # de novo: nada a devolver
        self.assertEqual(wallet.balance(self.db, self.friend), 30000)
        page = self.client(self.other).get(f"/temporada/{season}/negocios").get_data(as_text=True)      # todos veem o que mudou
        self.assertIn("Incluído pelo organizador", page)
        self.assertIn("<td>W$30,00</td><td>Removido pelo organizador</td>", page)
        self.assertEqual(store.summary(self.db, team, store.squad(self.db, team["id"]))["spent"], 0)
        # Vagas: 25 no elenco, as últimas dos goleiros.
        ids = [add_catalog(self.db, f"L{i}", price=5, source="m-teste") for i in range(24)]
        for pid in ids:
            self.post(boss, base + "/incluir", jogador=pid)
        self.assertEqual(len(squad(team)), 23)
        self.assertIn("As últimas vagas são dos goleiros", boss.get(base).get_data(as_text=True))
        store.update_season(self.db, season, "closed")
        self.post(boss, base + "/remover", jogador=star)
        self.assertEqual(boss.get(base).location, f"/temporada/{season}/time/{team['id']}/")
        self.assertIn(star, squad(team))

    def test_price_correction(self):
        self.allow()
        with mock.patch.object(market, "PART", SECTORS):
            players = [dict(p, price=catalog.price(p)) for p in fake_players("Alfa")]
            self.upload("Europa", players)
            season = store.create_season(self.db, self.boss, details("Copa"))[0]
            store.join(self.db, season, self.friend, "AMIGOS", "AMI")
            self.money(self.friend)
            team, row = store.team_of(self.db, season, self.friend), self.db.execute("SELECT * FROM editor_players WHERE name = 'Alfa1'").fetchone()
            pid, rule, url = row["id"], row["price"], f"/temporada/{season}/gerenciar/preco"
            price = lambda: tuple(self.db.execute("SELECT price, price_fixed FROM editor_players WHERE id = ?", (pid,)).fetchone())
            boss = self.client(self.boss)
            self.assertEqual(self.post(self.client(self.friend), url, jogador=pid, valor=5).status_code, 403)
            for wrong in ("", "2", "51", "x"):
                self.post(boss, url, jogador=pid, valor=wrong)
            self.assertEqual(price(), (rule, 0))
            self.assertNotEqual(rule, 44)
            self.post(boss, url, jogador=pid, valor=44)
            self.assertEqual(price(), (44, 1))
            page = boss.get(f"/temporada/{season}/gerenciar/jogadores").get_data(as_text=True)
            self.assertIn(f"O calculado é W$ {rule}.", page)
            self.assertNotIn("Incluir", page)
            buyer, buy = self.client(self.friend), f"/temporada/{season}/comprar"
            self.post(buyer, buy, jogador=pid, preco=rule)                         # a página dele ainda mostrava o preço antigo
            self.assertEqual(store.squad(self.db, team["id"]), [])
            self.post(buyer, buy, jogador=pid, preco=44)
            self.post(boss, url, jogador=pid, valor=20)                            # quem já comprou não paga nem recebe
            self.assertEqual((store.squad(self.db, team["id"])[0]["paid"], wallet.balance(self.db, self.friend)), (44, 30000 - 4400))
            source = market.sources(self.db, self.boss)[0]
            with mock.patch.object(catalog, "read", return_value=players):         # ler a ISO de novo mantém o corrigido
                catalog.import_source(self.db, source, "x")
                self.db.commit()
            self.assertEqual(price(), (20, 1))
            self.post(boss, url, jogador=pid, valor=rule)                          # igual ao calculado: volta a seguir a régua
            self.assertEqual(price(), (rule, 0))
            stranger = add_catalog(self.db, "DeOutro", source="de-outro-organizador")
            self.db.execute("UPDATE editor_sources SET organizer_id = ? WHERE key = 'de-outro-organizador'", (self.other,))
            self.db.commit()
            self.post(boss, url, jogador=stranger, valor=9)
            self.assertEqual(self.db.execute("SELECT price FROM editor_players WHERE id = ?", (stranger,)).fetchone()[0], 40)

    def test_form(self):
        self.allow()
        self.upload("Europa", fake_players("Alfa"))
        client, good = self.client(self.boss), {"nome": "Verão 2027", "inicio": "2027-01-10", "fim": "2027-02-10", "acesso": "friends",
                                                "volta": 1, "inscricao": 25, "premio": "50,30,20"}
        for change in ({"nome": "x"}, {"fim": "2027-01-01"}, {"inicio": ""}, {"acesso": "todos"}, {"inscricao": -1}, {"premio": "99,1"}):
            self.assertEqual(self.post(client, "/temporada/nova", **{**good, **change}).status_code, 200)
        self.assertIsNone(self.db.execute("SELECT 1 FROM editor_seasons").fetchone())
        self.post(client, "/temporada/nova", **good, invite_ids=self.friend, imagem=(io.BytesIO(png((4, 5))), "a.png"))
        season = self.db.execute("SELECT * FROM editor_seasons").fetchone()
        self.assertEqual([season[k] for k in ("name", "organizer_id", "access", "legs", "entry_fee", "prize_split", "scorer_prize", "max_teams")],
                         ["Verão 2027", self.boss, "friends", 2, 25, "50,30,20", 0, 44])
        self.assertTrue(season["image"])
        self.post(client, f"/temporada/{season['id']}/editar", **{**good, "nome": "Outono", "artilheiros": 1})
        season = store.season(self.db, season["id"])
        self.assertEqual((season["name"], season["scorer_prize"], bool(season["image"])), ("Outono", 1, True))
        # O mesmo jogador em vários times: desligado por padrão, muda na temporada aberta, e a próxima já vem marcada.
        self.assertEqual(season["shared_players"], 0)
        page = f"/temporada/{season['id']}"
        self.assertIn("tem um dono só", client.get(page).get_data(as_text=True))
        self.post(client, page + "/editar", **good, repetidos=1)
        self.assertEqual(store.season(self.db, season["id"])["shared_players"], 1)
        self.assertIn('name="repetidos" value="1" checked', client.get(page + "/gerenciar").get_data(as_text=True))
        self.assertIn("pode estar em vários times", client.get(page).get_data(as_text=True))
        self.assertIn('name="repetidos" value="1" checked', client.get("/temporada/nova").get_data(as_text=True))
        # Os limites por time em cada grupo de posições (os de habilidade, sem goleiros): vazio não limita, e a próxima temporada vem com os mesmos.
        self.assertEqual(season["squad_caps"], "")
        for bad in ("0", "26", "-1", "2,5", "x", "²"):
            self.post(client, page + "/editar", **good, repetidos=1, limite_1_1=bad)
            self.assertEqual(store.season(self.db, season["id"])["squad_caps"], "")
        self.post(client, page + "/editar", **good, repetidos=1, limite_0_0=" 2 ", limite_0_2="05", limite_0_3="", limite_1_0="3", limite_1_3="4", limite_2_1="1")
        self.assertEqual(store.season(self.db, season["id"])["squad_caps"], "2,,5,;,,,4;,1,,")
        for address in (page + "/gerenciar", "/temporada/nova"):
            html = client.get(address).get_data(as_text=True)
            self.assertEqual(re.findall(r'name="limite_(\d_\d)" min="1" max="25" value="(\d*)"', html), [
                ("0_0", "2"), ("0_1", ""), ("0_2", "5"), ("0_3", ""), ("1_1", ""), ("1_2", ""), ("1_3", "4"), ("2_1", "1"), ("2_2", ""), ("2_3", "")])
        store.update_season(self.db, season["id"], "closed")
        self.post(client, "/temporada/nova", **good, repetidos=1)
        self.assertEqual([row[0] for row in self.db.execute("SELECT shared_players FROM editor_seasons ORDER BY id")], [1, 1])

    def test_closing_creates_the_championship(self):
        season = self.season(fee=10)
        teams = [self.complete(season, player, name) for player, name in ((self.boss, "LOBOS"), (self.friend, "RAIO FC"))]
        store.join(self.db, season, self.other, "MEIO", "MEI")
        # Quem está à venda volta ao elenco no fechamento: o time conta como completo.
        sold = store.squad(self.db, teams[0])[5]["id"]
        trade.offer(self.db, store.team_of(self.db, season, self.boss), sold, "fixed", 9)
        ready, out = championship.preview(self.db, season)
        self.assertEqual(([t["name"] for t, _i in ready], [t["name"] for t, _i in out]), (["LOBOS", "RAIO FC"], ["MEIO"]))
        self.assertEqual(len(trade.listings(self.db, season)), 1)      # a prévia não muda nada
        client, balances = self.client(self.boss), {p: wallet.balance(self.db, p) for p in (self.boss, self.friend, self.other)}
        self.assertIn("MEIO</strong> (outro): elenco (0 de 23, 0 de 2 goleiros), bandeira, uniformes", client.get(f"/temporada/{season}/gerenciar").get_data(as_text=True))

        base = Path(self.app.config["EDITOR_DIR"]) / catalog.BASE_CHD
        base.unlink()                              # sem a ISO base o mercado nem fecha: ele não reabre
        self.post(client, f"/temporada/{season}/fechar")
        self.assertEqual(store.season(self.db, season)["status"], "open")
        self.assertIn("falta a ISO base", client.get(f"/temporada/{season}/gerenciar").get_data(as_text=True))
        base.write_bytes(b"x")

        def fails(*_args):
            raise ValueError("disco cheio")
        with mock.patch("app.team_editor.build.build", fails):
            self.post(client, f"/temporada/{season}/fechar")
        row = store.season(self.db, season)
        self.assertEqual((row["status"], row["iso_status"], row["iso_text"], row["tournament_id"]), ("closed", "error", "disco cheio", None))
        self.assertEqual(wallet.balance(self.db, self.other), balances[self.other])
        with mock.patch("app.team_editor.build.build", lambda base, base_chd, target, *_rest: Path(target).write_bytes(b"iso")):
            self.post(client, f"/temporada/{season}/fechar")
        row = store.season(self.db, season)
        self.assertEqual((row["iso_status"], row["iso_teams"]), ("done", 2))
        cup = self.db.execute("SELECT * FROM tournaments WHERE id = ?", (row["tournament_id"],)).fetchone()
        self.assertEqual([cup[k] for k in ("name", "organizer_id", "format", "status", "max_players", "entry_fee_cents", "prize_split", "scorer_prize", "starts_on", "ends_on")],
                         ["Copa do Chefe", self.boss, "league", "running", 2, 1000, "70,20,10", 1, "2027-01-10", "2027-02-10"])
        entries = self.db.execute("SELECT team_name FROM tournament_entries ORDER BY id").fetchall()
        self.assertEqual([e[0] for e in entries], ["LOBOS", "RAIO FC"])
        from app.tournament import store as tournaments
        self.assertEqual(tournaments.prize_pool(self.db, cup["id"]), 2000)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM tournament_matches").fetchone()[0], 1)      # só ida
        iso = self.db.execute("SELECT * FROM tournament_isos").fetchone()
        self.assertEqual((iso["original_filename"], iso["file_size"]), ("WE Camp - Copa do Chefe.chd", 3))
        self.assertEqual({p: wallet.balance(self.db, p) - before for p, before in balances.items()}, {self.boss: 0, self.friend: 0, self.other: 1000})
        self.assertEqual(list((Path(self.app.config["EDITOR_DIR"]) / "isos").iterdir()), [])
        # Fechado de vez: nada mais muda, e a página leva ao campeonato.
        for call in (lambda: store.remove_team(self.db, season, teams[0]), lambda: store.update_season(self.db, season, "open"),
                     lambda: championship.close(self.db, season)):
            with self.assertRaisesRegex(store.EditorError, "já fechou"):
                call()
        for url in (f"/temporada/{season}", f"/temporada/{season}/gerenciar", "/temporada/"):
            self.assertEqual(client.get(url).status_code, 200)
        self.assertIn(cup["slug"], client.get(f"/temporada/{season}").get_data(as_text=True))
        self.assertEqual(client.get(f"/torneios/{cup['slug']}").status_code, 200)
        # A próxima do mesmo organizador traz os times; a de outro, não.
        new = self.season(name="Copa 2")
        self.assertEqual([t["name"] for t, _i, _r in store.teams(self.db, new)], ["LOBOS", "RAIO FC", "MEIO"])
        self.assertTrue(all(p["pending"] for p in store.squad(self.db, store.team_of(self.db, new, self.friend)["id"])))
        self.assertEqual(contracts.expired(store.season(self.db, new)), False)

    def test_the_flag_goes_everywhere(self):
        """A bandeira desenhada vira a imagem do time no campeonato e no Ao vivo, sem ele aparecer para os outros escolherem."""
        from app.live import _team_view
        from app.tournament.teams import find_by_name
        from app.tournaments import _names, team_image
        season, blue = self.season(), (10, 20, 200, 255)
        self.complete(season, self.boss, "LOBOS")
        self.complete(season, self.friend, "RAIO FC", blue)
        with mock.patch("app.team_editor.build.build", lambda base, base_chd, target, *_rest: Path(target).write_bytes(b"iso")), \
                mock.patch("app.tournament.iso.content_id_of", return_value="ABCD1234:3"):
            self.post(self.client(self.boss), f"/temporada/{season}/fechar")
        cup = self.db.execute("SELECT * FROM tournaments").fetchone()
        teams = self.db.execute("SELECT t.* FROM tournament_entries e JOIN teams t ON t.id = e.team_id ORDER BY e.id").fetchall()
        self.assertEqual([(t["name"], t["kind"], t["is_active"], t["created_by"]) for t in teams],
                         [("LOBOS", "custom", 0, self.boss), ("RAIO FC", "custom", 0, self.friend)])
        with self.app.test_request_context():
            images = [team_image(t) for t in teams]
            names = "".join(map(str, _names(self.db, cup).values()))
        self.assertTrue(images[0] != images[1] and all(image in names for image in images))
        sent = self.client().get(images[1], buffered=True)
        width, height, dots = pixels.read_png(sent.data)
        self.assertEqual((sent.status_code, width, height, set(dots)), (200, 128, 84, {blue}))
        page = self.client().get(f"/torneios/{cup['slug']}").get_data(as_text=True)
        self.assertTrue(all(image in page for image in images))
        self.assertNotIn("data:image/svg", page)
        # No Ao vivo: pela inscrição (jogo do campeonato) e pela posição na ISO (jogo avulso com ela).
        game = self.db.execute("SELECT id FROM tournament_matches").fetchone()[0]
        with self.app.test_request_context():
            for match, nick, slot in (({"tournament_match_id": game, "friendly_id": None, "content_id": "outra"}, "amigo", 0),
                                      ({"tournament_match_id": None, "friendly_id": None, "content_id": "ABCD1234:3"}, "visitante", 1)):
                view = _team_view(self.db, match, 0, {"id": slot}, [nick])
                self.assertEqual((view["name"], view["image"]), ("RAIO FC", images[1]))
        self.assertIsNone(find_by_name(self.db, "RAIO FC"))
        championship.register(self.db, cup["id"], [store.team_of(self.db, season, p) for p in (self.boss, self.friend)])      # de novo: os mesmos
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM teams WHERE source_key LIKE 'temporada:%'").fetchone()[0], 2)

    def test_needs_two_complete_teams(self):
        season = self.season()
        self.complete(season, self.boss, "LOBOS")
        self.post(self.client(self.boss), f"/temporada/{season}/fechar")
        self.assertEqual(store.season(self.db, season)["status"], "open")


if __name__ == "__main__":
    unittest.main()
