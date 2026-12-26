"""Fase em duplas (aba Formato) e Somar pontos do grupo.

- "Fase em duplas" na 1ª fase = a inscrição em dupla (tournaments.doubles) e o
  mata-mata junto; só no Mata-mata de um formato com grupos (ko_pairs) = a fase de
  grupos individual e o 1º e o 2º de cada grupo formam a dupla do grupo no mata-mata.
  Com grupos e o mata-mata em duplas, sempre 2 classificados por grupo.
- "Somar pontos do grupo" (group_points, só com o confronto entre outros grupos):
  a classificação dos grupos na aba Tabela (store.group_ranking).
- A aba "Tabela e chaves" virou "Tabela" (grupos) e "Chaves" (mata-mata)."""
import json
import random
import tempfile
import unittest
from pathlib import Path

from app.db import get_db, init_db, now
from app.tournament import formats, reports, stats, store, xp
from app.tournament.store import TournamentError
from app.wallet import balance, ensure_wallet
from tests import test_live
from tests.test_live import state
from tests.test_tournament_store import add_player, make_app

CSRF = "test-csrf"
REGIONS = ["Nordeste", "Centro-Oeste + Sul", "Norte + Sudeste"]


class DoublesFormatTest(unittest.TestCase):
    def test_choice_from_the_two_boxes(self):
        self.assertEqual(formats.doubles_choice("knockout", None, "on"), (True, False))
        self.assertEqual(formats.doubles_choice("knockout", "on", None), (False, False))
        self.assertEqual(formats.doubles_choice("world_cup", "on", None), (True, False))  # o mata-mata vai junto
        self.assertEqual(formats.doubles_choice("world_cup", "on", "on"), (True, False))
        self.assertEqual(formats.doubles_choice("dynamic_groups", None, "on"), (False, True))
        self.assertEqual(formats.doubles_choice("league_knockout", None, "on"), (False, False))
        self.assertEqual(formats.doubles_choice("ucl", "on", None), (True, False))
        self.assertEqual(formats.doubles_choice("league", "on", None), (True, False))

    def test_two_qualifiers_with_doubles_in_the_knockout(self):
        config = formats.normalize("world_cup", {"groups": "3", "qualifiers": "3", "ko_pairs": "on"})
        self.assertEqual(config["qualifiers"], 2)
        config = formats.apply_doubles("world_cup", formats.normalize("world_cup", {"qualifiers": "3"}), True)
        self.assertEqual((config["qualifiers"], config["ko_pairs"]), (2, False))
        config = formats.apply_doubles("world_cup", formats.normalize("world_cup", {"qualifiers": "3"}), False)
        self.assertEqual(config["qualifiers"], 3)
        bad = dict(formats.normalize("world_cup", {"groups": "3", "ko_pairs": "on"}), qualifiers=3)
        self.assertIn("2 classificados", formats.config_error("world_cup", bad, 12))
        one = formats.normalize("world_cup", {"groups": "1", "ko_pairs": "on"})
        self.assertIn("pelo menos 2 grupos", formats.config_error("world_cup", one, 6))
        self.assertIn("dupla do grupo", formats.describe("world_cup", formats.normalize(
            "world_cup", {"groups": "3", "ko_pairs": "on"})))
        self.assertIn("Só no mata-mata", formats.doubles_text("world_cup", {"ko_pairs": True}, False))
        self.assertIn("todas as fases", formats.doubles_text("knockout", {}, True))

    def test_group_points_only_against_the_other_groups(self):
        self.assertFalse(formats.normalize("world_cup", {"group_points": "on"})["group_points"])
        self.assertFalse(formats.normalize("world_cup", {"group_points": "on", "group_matchups": "all"})["group_points"])
        config = formats.normalize("dynamic_groups", {"group_points": "on", "group_matchups": "others"})
        self.assertTrue(config["group_points"])
        self.assertIn("somam na classificação dos grupos", formats.describe("dynamic_groups", config))


class KoPairsStoreTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = make_app(Path(self.temp.name))
        self.ctx = self.app.app_context()
        self.ctx.push()
        init_db()
        self.db = get_db()
        self.game = self.db.execute("SELECT id FROM game_titles ORDER BY id LIMIT 1").fetchone()[0]
        self.players = [add_player(self.db, f"p{i}") for i in range(10)]
        for pid in self.players:
            ensure_wallet(self.db, pid)
        self.rng = random.Random(7)

    def tearDown(self):
        self.db.close()
        self.ctx.pop()
        self.temp.cleanup()

    def start(self, per_group=3, fee=1000, **extra):
        """Grupos dinâmicos com as 3 regiões, confronto entre outros grupos, Somar pontos do grupo e a Fase em
        duplas só no mata-mata: per_group jogadores em cada grupo."""
        config = formats.normalize("dynamic_groups", {
            "groups": "3", "group_names": REGIONS, "group_matchups": "others", "group_points": "on",
            "ko_pairs": "on", "qualifiers": "2", "third_place": "", "_form": "1", **extra})
        count = per_group * 3
        tid = self.db.execute(
            "INSERT INTO tournaments (slug, name, game_title_id, organizer_id, format, status, max_players, "
            "entry_fee_cents, prize_split, settings_json, created_at, updated_at) "
            "VALUES (?, 'Inter-Regional', ?, ?, 'dynamic_groups', 'registration', ?, ?, '60,30,10', ?, ?, ?)",
            (f"ir-{self.rng.random()}", self.game, self.players[0], count, fee, json.dumps(config), now(), now())
        ).lastrowid
        t = store.get_tournament(self.db, tid)
        for index, player in enumerate(self.players[:count]):
            store.enroll(self.db, t, player, f"Time {index}", group_slot=index % 3)
        store.start(self.db, store.get_tournament(self.db, tid), self.rng)
        return tid

    def t(self, tid):
        return store.get_tournament(self.db, tid)

    def open_matches(self, tid):
        return self.db.execute(
            "SELECT m.* FROM tournament_matches m JOIN tournament_stages s ON s.id = m.stage_id "
            "WHERE s.tournament_id = ? AND s.status = 'running' AND m.status != 'confirmed' ORDER BY m.id",
            (tid,)).fetchall()

    def play(self, tid, home_wins=False):
        """Joga tudo o que está aberto (o mata-mata vai abrindo); home_wins: o mandante sempre vence."""
        for _ in range(20):
            pending = self.open_matches(tid)
            if not pending:
                return
            for match in pending:
                score = (2, 0) if home_wins else (self.rng.randint(0, 3), self.rng.randint(0, 3))
                if match["tie_id"] and score[0] == score[1]:
                    score = (score[0] + 1, score[1])
                store.record_result(self.db, self.t(tid), match["id"], *score)

    def group_of(self, tid):
        stage = store.stages_of(self.db, tid)[0]
        return {row["entry_id"]: row["name"] for row in self.db.execute(
            "SELECT gm.entry_id, g.name FROM tournament_group_members gm JOIN tournament_groups g ON g.id = gm.group_id "
            "WHERE g.stage_id = ?", (stage["id"],))}

    def test_group_ranking_sums_the_players_of_each_group(self):
        tid = self.start()
        self.play(tid)
        stage = store.stages_of(self.db, tid)[0]
        tables = store.group_tables(self.db, stage["id"])
        ranking = store.group_ranking(tables)
        self.assertEqual(sorted(row["group"]["name"] for row in ranking), sorted(REGIONS))
        for row in ranking:
            table = next(t for g, t in tables if g["id"] == row["group"]["id"])
            for key in ("played", "won", "drawn", "lost", "goals_for", "goals_against", "goal_diff", "points"):
                self.assertEqual(row[key], sum(item[key] for item in table), key)
            self.assertEqual(row["players"], 3)
            self.assertEqual(row["played"], 3 * 6)  # cada um enfrenta os 6 dos outros 2 grupos
        self.assertEqual([row["position"] for row in ranking], [1, 2, 3])
        points = [row["points"] for row in ranking]
        self.assertEqual(points, sorted(points, reverse=True))
        # Todos os 27 jogos são entre grupos diferentes: cada um conta para os dois grupos.
        self.assertEqual(sum(row["played"] for row in ranking), 2 * 27)

    def test_pairs_play_the_knockout_together(self):
        tid = self.start()
        self.play(tid)
        stage = store.stages_of(self.db, tid)[0]
        tables = {g["name"]: [row["entry_id"] for row in table] for g, table in store.group_tables(self.db, stage["id"])}
        store.advance(self.db, self.t(tid))
        # O 2º de cada grupo aponta para o 1º; o 3º fica de fora.
        for name, order in tables.items():
            first, second, third = order
            self.assertEqual(self.db.execute("SELECT pair_entry_id FROM tournament_entries WHERE id = ?",
                                             (second,)).fetchone()[0], first, name)
            self.assertIsNone(self.db.execute("SELECT pair_entry_id FROM tournament_entries WHERE id = ?",
                                              (third,)).fetchone()[0])
        mates = store.pair_mates(self.db, tid)
        self.assertEqual(set(mates), {order[0] for order in tables.values()})
        knockout = store.stages_of(self.db, tid)[-1]
        ties = self.db.execute("SELECT * FROM tournament_ties WHERE stage_id = ?", (knockout["id"],)).fetchall()
        in_bracket = {e for tie in ties for e in (tie["entry_a"], tie["entry_b"]) if e}
        self.assertEqual(in_bracket, set(mates))  # 3 duplas: uma espera na repescagem
        # Cada jogo do mata-mata tem o 2º de cada lado; o W$ vale para os 4.
        match = self.open_matches(tid)[0]
        player_of = {row["id"]: row["player_id"] for row in store.entries_of(self.db, tid)}
        self.assertEqual(match["home_mate_id"], mates[match["home_entry_id"]]["player_id"])
        self.assertEqual(match["away_mate_id"], mates[match["away_entry_id"]]["player_id"])
        self.assertEqual(store.side_players(self.db, match, "home"),
                         [player_of[match["home_entry_id"]], match["home_mate_id"]])
        self.assertTrue(store.picks_team(self.t(tid), match))
        store.record_result(self.db, self.t(tid), match["id"], 2, 1)
        # (A derrota não tira W$ por padrão: só os dois vencedores têm lançamento.)
        paid = {row[0] for row in self.db.execute("SELECT player_id FROM wallet_entries WHERE match_id = ? "
                                                  "AND kind = 'vitoria'", (match["id"],))}
        self.assertEqual(paid, {player_of[match["home_entry_id"]], match["home_mate_id"]})
        # O 2º age no jogo pela inscrição da dupla (reportar, confirmar, conversar).
        nxt = self.open_matches(tid)[0]
        acting = reports.player_entry(self.db, self.t(tid), nxt, nxt["home_mate_id"])
        self.assertEqual((acting["id"], acting["player_id"]), (nxt["home_entry_id"], nxt["home_mate_id"]))
        mate_entry = store.entry_of(self.db, tid, nxt["home_mate_id"])
        self.assertEqual(store.play_entry(self.db, mate_entry)["id"], nxt["home_entry_id"])
        # V/E/D e XP do jogo para o 2º jogador também.
        record = stats.player_record(self.db, match["home_mate_id"])
        self.assertEqual(record["played"], 6 + 1)  # os 6 dele nos grupos e o da dupla no mata-mata
        totals, deltas = xp.compute(self.db)
        self.assertIn(match["home_mate_id"], deltas[match["id"]])

    def test_finish_splits_the_prize_and_both_get_the_place(self):
        tid = self.start()
        self.play(tid)
        store.advance(self.db, self.t(tid))
        self.play(tid, home_wins=True)
        store.finish(self.db, self.t(tid))
        mates = store.pair_mates(self.db, tid)
        ranking = store.final_ranking(self.db, self.t(tid))
        self.assertEqual(len(ranking), 3)
        pool = store.prize_pool(self.db, tid)
        self.assertEqual(pool, 9 * 1000)
        for position, entry_id in enumerate(ranking, 1):
            mate = mates[entry_id]
            places = self.db.execute("SELECT final_position FROM tournament_entries WHERE id IN (?, ?)",
                                     (entry_id, mate["id"])).fetchall()
            self.assertEqual([row[0] for row in places], [position, position])
        champion = ranking[0]
        lead = self.db.execute("SELECT player_id FROM tournament_entries WHERE id = ?", (champion,)).fetchone()[0]
        prizes = {row["player_id"]: row["amount_cents"] for row in self.db.execute(
            "SELECT player_id, amount_cents FROM wallet_entries WHERE kind = 'premio' AND ref_key LIKE ?",
            (f"premio:{tid}:1%",))}
        self.assertEqual(prizes, {lead: 2700, mates[champion]["player_id"]: 2700})  # 60% de 9.000, metade cada

    def test_withdraw_in_the_knockout_takes_the_pair(self):
        tid = self.start()
        self.play(tid)
        store.advance(self.db, self.t(tid))
        mates = store.pair_mates(self.db, tid)
        match = self.open_matches(tid)[0]
        mate_entry = store.entry_of(self.db, tid, match["home_mate_id"])
        self.assertIsNone(store.withdraw_error(self.db, self.t(tid), mate_entry))
        self.assertEqual(store.pair_partner(self.db, mate_entry),
                         store.entry_usernames(self.db, match["home_entry_id"])[0])
        result = store.withdraw_running(self.db, self.t(tid), mate_entry, "Não consigo mais jogar.")
        self.assertIsNone(result["substitute"])
        self.assertIn(match["id"], result["walkovers"])
        gone = store.withdrawn_ids(self.db, tid)
        self.assertEqual(gone, {match["home_entry_id"], mates[match["home_entry_id"]]["id"]})
        row = self.db.execute("SELECT * FROM tournament_matches WHERE id = ?", (match["id"],)).fetchone()
        self.assertEqual((row["status"], row["walkover_entry_id"]), ("confirmed", match["home_entry_id"]))

    def test_return_in_the_knockout_brings_the_pair_back(self):
        tid = self.start()
        self.play(tid)
        store.advance(self.db, self.t(tid))
        self.db.commit()
        mate = self.db.execute("SELECT * FROM tournament_entries WHERE pair_entry_id IS NOT NULL").fetchone()
        result = store.withdraw_running(self.db, self.t(tid), mate, "Mudei de horário no trabalho.")
        again = self.db.execute("SELECT * FROM tournament_entries WHERE id = ?", (mate["id"],)).fetchone()
        self.assertIsNone(store.return_error(self.db, self.t(tid), again))
        back = store.return_to_running(self.db, self.t(tid), again)
        self.assertEqual((back["entry"], back["matches"]), (mate["pair_entry_id"], sorted(result["walkovers"])))
        self.assertEqual(store.withdrawn_ids(self.db, tid), set())

    def test_undo_advance_unpairs(self):
        tid = self.start()
        self.play(tid)
        store.advance(self.db, self.t(tid))
        self.assertTrue(store.pair_mates(self.db, tid))
        store.undo_advance(self.db, self.t(tid))
        self.assertEqual(store.pair_mates(self.db, tid), {})
        store.advance(self.db, self.t(tid))
        self.assertEqual(len(store.pair_mates(self.db, tid)), 3)

    def test_seeds_follow_the_group_ranking(self):
        tid = self.start()
        self.play(tid)
        stage = store.stages_of(self.db, tid)[0]
        tables = store.group_tables(self.db, stage["id"])
        best = store.group_ranking(tables)[0]["group"]["name"]
        store.advance(self.db, self.t(tid))
        knockout = store.stages_of(self.db, tid)[-1]
        groups = self.group_of(tid)
        # 3 duplas numa chave de 4: a melhor (o grupo campeão da fase de grupos) está no confronto que joga.
        first = self.db.execute("SELECT entry_a FROM tournament_ties WHERE stage_id = ? AND round = 1 "
                                "ORDER BY position LIMIT 1", (knockout["id"],)).fetchone()[0]
        self.assertEqual(groups[first], best)

    def test_doubles_from_the_groups_keep_two_qualifiers(self):
        config = formats.apply_doubles("world_cup", formats.normalize("world_cup", {"groups": "2", "qualifiers": "1"}),
                                       True)
        self.assertEqual(config["qualifiers"], 2)
        self.assertFalse(store.has_ko_pairs({"format": "world_cup", "doubles": 1, "settings_json": json.dumps(
            dict(config, ko_pairs=True))}))


class KoPairsWebTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = make_app(Path(self.temp.name))
        with self.app.app_context():
            init_db()
            db = get_db()
            self.players = [add_player(db, f"jog{i}") for i in range(7)]
            self.game = db.execute("SELECT id FROM game_titles WHERE code = 'we2002'").fetchone()[0]
            db.commit()

    def tearDown(self):
        self.temp.cleanup()

    def client(self, player=None):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["csrf_token"] = CSRF
            if player:
                session["player_id"] = player
        return client

    def query(self, sql, *args):
        with self.app.app_context():
            return get_db().execute(sql, args).fetchall()

    def create(self, owner, **fields):
        data = {"csrf_token": CSRF, "name": "Inter-Regional", "starts_on": "2026-12-20", "rules": "Regras",
                "game_title_id": self.game, "format": "dynamic_groups", "max_players": "6", "entry_fee": "0",
                "groups": "3", "group_name": REGIONS, "qualifiers": "3", "group_legs": "1",
                "group_matchups": "others", "ko_legs": "1", "final_legs": "1", "team_mode": "free", **fields}
        return owner.post("/torneios/novo", data=data)

    def test_formato_has_the_boxes_and_participantes_not(self):
        page = self.client(self.players[0]).get("/torneios/novo").get_data(as_text=True)
        self.assertEqual(page.count('name="doubles"'), 3)  # Pontos corridos, Fase de grupos, Fase de liga
        self.assertIn('name="ko_doubles"', page)
        self.assertIn('name="group_points"', page)
        self.assertIn("Fase em duplas", page)
        self.assertNotIn("Campeonato de duplas</strong>", page)
        participantes = page[page.index('data-step="participantes"'):page.index('data-step="premiacao"')]
        self.assertNotIn('name="doubles"', participantes)

    def test_knockout_box_alone_makes_the_group_pairs(self):
        owner = self.client(self.players[0])
        self.create(owner, ko_doubles="on", group_points="on")
        t = self.query("SELECT * FROM tournaments")[0]
        config = json.loads(t["settings_json"])
        self.assertEqual((t["doubles"], config["ko_pairs"], config["qualifiers"], config["group_points"]),
                         (0, True, 2, True))
        manage = owner.get(f"/torneios/{t['slug']}/gerenciar").get_data(as_text=True)
        self.assertIn("dupla do grupo", manage)

    def test_first_phase_box_is_the_doubles_registration(self):
        owner = self.client(self.players[0])
        self.create(owner, doubles="on", qualifiers="1", group_matchups="within", group_points="on")
        t = self.query("SELECT * FROM tournaments")[0]
        config = json.loads(t["settings_json"])
        self.assertEqual((t["doubles"], config["ko_pairs"], config["qualifiers"], config["group_points"]),
                         (1, False, 2, False))

    def test_knockout_only_format_uses_the_knockout_box(self):
        owner = self.client(self.players[0])
        owner.post("/torneios/novo", data={"csrf_token": CSRF, "name": "Mata Duplas", "starts_on": "2026-12-20",
                                           "rules": "Regras", "game_title_id": self.game, "format": "knockout",
                                           "max_players": "4", "entry_fee": "0", "ko_legs": "1", "final_legs": "1",
                                           "team_mode": "free", "ko_doubles": "on"})
        t = self.query("SELECT * FROM tournaments")[0]
        self.assertEqual(t["doubles"], 1)
        self.assertNotIn("ko_pairs", json.loads(t["settings_json"]))

    def test_tabs_ranking_and_pairs_on_the_pages(self):
        owner = self.client(self.players[0])
        self.create(owner, ko_doubles="on", group_points="on")
        slug = self.query("SELECT slug FROM tournaments")[0]["slug"]
        for index, player in enumerate(self.players[:6]):
            self.client(player).post(f"/torneios/{slug}/inscrever", data={
                "csrf_token": CSRF, "team_name": f"Time {index}", "group_slot": str(index % 3)})
        owner.post(f"/torneios/{slug}/iniciar", data={"csrf_token": CSRF})
        self.assertEqual(self.query("SELECT status FROM tournaments")[0][0], "running")
        anon = self.client()
        page = anon.get(f"/torneios/{slug}").get_data(as_text=True)
        self.assertIn('href="?aba=tabela" class="active">Tabela</a>', page)
        self.assertIn('href="?aba=chaves" class="">Chaves</a>', page)
        self.assertNotIn("Tabela e chaves", page)
        self.assertIn("Classificação dos grupos", page)
        for region in REGIONS:
            self.assertIn(f"<strong>{region}</strong>", page)
        chaves = anon.get(f"/torneios/{slug}?aba=chaves").get_data(as_text=True)
        self.assertIn("As chaves do mata-mata aparecem aqui quando a fase de grupos terminar", chaves)
        # Joga a fase de grupos e gera o mata-mata das duplas.
        with self.app.app_context():
            db = get_db()
            t = store.get_tournament(db, self.query("SELECT id FROM tournaments")[0]["id"])
            for match in db.execute("SELECT * FROM tournament_matches").fetchall():
                store.record_result(db, t, match["id"], 1, 0)
            db.commit()
        owner.post(f"/torneios/{slug}/proxima-fase", data={"csrf_token": CSRF})
        self.assertEqual(len(self.query("SELECT id FROM tournament_entries WHERE pair_entry_id IS NOT NULL")), 3)
        page = anon.get(f"/torneios/{slug}").get_data(as_text=True)
        self.assertIn('href="?aba=chaves" class="active">Chaves</a>', page)  # abre na fase atual
        self.assertIn(" &amp; ", page)  # "A & B" na chave
        self.assertIn("cada grupo joga com a sua dupla", page)
        table = anon.get(f"/torneios/{slug}?aba=tabela").get_data(as_text=True)
        self.assertIn("grupo campeão da fase de grupos", table)
        self.assertNotIn('class="bracket"', table)
        # O 2º da dupla vê o jogo da dupla como dele.
        mate = self.query("SELECT player_id FROM tournament_entries WHERE pair_entry_id IS NOT NULL ORDER BY id")[0][0]
        match = self.query("SELECT * FROM tournament_matches WHERE ? IN (home_mate_id, away_mate_id)", mate)
        if match:
            mine = self.client(mate).get("/torneios/meus-jogos").get_data(as_text=True)
            self.assertIn(f"/jogos/{match[0]['id']}", mine)


class KoPairsLiveTest(unittest.TestCase):
    """O 2 x 2 do MultiTap liga ao jogo do mata-mata da dupla do grupo; o 1 x 1 não."""
    setUp = test_live.LiveMatchesTest.setUp
    tearDown = test_live.LiveMatchesTest.tearDown
    token = test_live.LiveMatchesTest.token
    post = test_live.LiveMatchesTest.post
    rows = test_live.LiveMatchesTest.rows
    cards = test_live.LiveMatchesTest.cards
    player = test_live.LiveMatchesTest.player

    def make_pairs(self):
        with self.app.app_context():
            db = get_db()
            mates = {name: add_player(db, name) for name in ("PARCEIRO", "RIVAL2")}
            game = db.execute("SELECT id FROM game_titles WHERE code = 'we2002'").fetchone()["id"]
            config = formats.normalize("world_cup", {"groups": "2", "group_matchups": "others", "ko_pairs": "on"})
            t = db.execute("INSERT INTO tournaments (slug, name, game_title_id, organizer_id, format, status, "
                           "max_players, settings_json, created_at, updated_at) VALUES ('regional-1', 'Regional', ?, ?, "
                           "'world_cup', 'running', 4, ?, ?, ?)",
                           (game, self.tieres, json.dumps(config), now(), now())).lastrowid
            entries = {pid: db.execute("INSERT INTO tournament_entries (tournament_id, player_id, team_name, created_at) "
                                       "VALUES (?, ?, '', ?)", (t, pid, now())).lastrowid
                       for pid in (self.tieres, mates["PARCEIRO"], self.anders, mates["RIVAL2"])}
            db.execute("INSERT INTO tournament_stages (tournament_id, seq, kind, name, status, created_at) "
                       "VALUES (?, 1, 'groups', 'Fase de grupos', 'done', ?)", (t, now()))
            stage = db.execute("INSERT INTO tournament_stages (tournament_id, seq, kind, name, created_at) "
                               "VALUES (?, 2, 'knockout', 'Mata-mata', ?)", (t, now())).lastrowid
            db.execute("UPDATE tournament_entries SET pair_entry_id = ? WHERE id = ?",
                       (entries[self.tieres], entries[mates["PARCEIRO"]]))
            db.execute("UPDATE tournament_entries SET pair_entry_id = ? WHERE id = ?",
                       (entries[self.anders], entries[mates["RIVAL2"]]))
            tie = db.execute("INSERT INTO tournament_ties (stage_id, round, position, legs) VALUES (?, 1, 0, 1)",
                             (stage,)).lastrowid
            store._fill_slot(db, tie, "a", entries[self.anders])
            store._fill_slot(db, tie, "b", entries[self.tieres])
            db.commit()
            match = db.execute("SELECT * FROM tournament_matches").fetchone()
            self.assertEqual((match["home_mate_id"], match["away_mate_id"]), (mates["RIVAL2"], mates["PARCEIRO"]))
            return match

    def test_two_by_two_links_to_the_pair_match(self):
        match = self.make_pairs()
        # Controles: 1 TIERES (LOCAL), 2 ANDERSHOW (VISITA), 3 RIVAL2 (VISITA), 4 PARCEIRO (LOCAL).
        self.post(state(goals=(1, 0), pads=(0, 1, 1, 0)), players="TIERES,ANDERSHOW,RIVAL2,PARCEIRO")
        live = self.rows("SELECT * FROM live_matches")[0]
        self.assertEqual(live["tournament_match_id"], match["id"])
        html = self.cards()
        self.assertIn("PARCEIRO", html)
        self.assertIn("RIVAL2", html)

    def test_one_by_one_does_not_link_to_the_pair_match(self):
        self.make_pairs()
        self.post(state(goals=(1, 0)))  # TIERES x ANDERSHOW, sem os parceiros
        self.assertIsNone(self.rows("SELECT tournament_match_id FROM live_matches")[0][0])


if __name__ == "__main__":
    unittest.main()
