"""Campeonato de duplas (tournaments.doubles): equipes de 2 jogadores, cada um
paga a inscrição, o prêmio é dividido, o W$/XP/V-E-D do jogo vale para os dois
e o jogo 2 x 2 do MultiTap liga sozinho ao jogo de campeonato das equipes."""
import json
import random
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.db import get_db, init_db, now
from app.tournament import formats, stats, store, xp
from app.tournament.store import TournamentError
from app.wallet import balance, ensure_wallet, setting
from tests import test_live
from tests.test_live import state
from tests.test_tournament_store import add_player, make_app

CSRF = "test-csrf"


class DoublesStoreTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = make_app(Path(self.temp.name))
        self.ctx = self.app.app_context()
        self.ctx.push()
        init_db()
        self.db = get_db()
        self.game = self.db.execute("INSERT INTO game_titles (name, created_at, updated_at) VALUES ('WE 2002', ?, ?)",
                                    (now(), now())).lastrowid
        self.p = [add_player(self.db, f"d{i}") for i in range(10)]
        for pid in self.p:
            ensure_wallet(self.db, pid)
        self.start_balance = balance(self.db, self.p[0])
        self.rng = random.Random(3)

    def tearDown(self):
        self.db.close()
        self.ctx.pop()
        self.temp.cleanup()

    def doubles(self, teams=4, fee=1000, prize_split="60,30,10"):
        cfg = formats.normalize("league", {"legs": "1"})
        tid = self.db.execute(
            "INSERT INTO tournaments (slug, name, game_title_id, organizer_id, format, status, max_players, "
            "entry_fee_cents, prize_split, settings_json, doubles, created_at, updated_at) "
            "VALUES (?, 'Duplas', ?, ?, 'league', 'registration', ?, ?, ?, ?, 1, ?, ?)",
            (f"duplas-{self.rng.random()}", self.game, self.p[0], teams, fee, prize_split, json.dumps(cfg),
             now(), now())).lastrowid
        return store.get_tournament(self.db, tid)

    def t(self, t):
        return store.get_tournament(self.db, t["id"])

    def team(self, t, creator, partner, name):
        store.enroll(self.db, self.t(t), creator, name)
        entry = store.entry_of(self.db, t["id"], creator)
        if partner:
            store.enroll(self.db, self.t(t), partner, join_entry_id=entry["id"])
        return store.entry_of(self.db, t["id"], creator)

    def test_create_join_and_full_teams(self):
        t = self.doubles(teams=2)
        a = self.team(t, self.p[1], None, "Time A")
        self.assertIsNone(a["partner_id"])
        self.assertEqual([e["id"] for e in store.open_teams(self.db, t)], [a["id"]])
        self.assertEqual([e["id"] for e in store.incomplete_teams(self.db, t)], [a["id"]])
        store.enroll(self.db, t, self.p[2], join_entry_id=a["id"])
        self.assertEqual(store.entry_of(self.db, t["id"], self.p[2])["id"], a["id"])
        self.assertEqual(store.entry_players(store.entry_of(self.db, t["id"], self.p[1])), [self.p[1], self.p[2]])
        # Cada um pagou a inscrição dele.
        self.assertEqual(balance(self.db, self.p[1]), self.start_balance - 1000)
        self.assertEqual(balance(self.db, self.p[2]), self.start_balance - 1000)
        self.assertEqual(store.open_teams(self.db, t), [])
        self.assertEqual(store.entry_usernames(self.db, a["id"]), ("d1", "d2"))
        self.assertEqual(store._username(self.db, a["id"]), "d1 & d2")
        # Quem já está numa equipe não se inscreve de novo; a equipe completa não aceita um 3º.
        with self.assertRaisesRegex(TournamentError, "já está inscrito"):
            store.enroll(self.db, t, self.p[2], "Outro")
        with self.assertRaisesRegex(TournamentError, "já tem os 2 jogadores"):
            store.enroll(self.db, t, self.p[3], join_entry_id=a["id"])
        # As vagas contam as equipes: 2 vagas, a 2ª equipe ainda espera o parceiro.
        self.team(t, self.p[3], None, "Time B")
        with self.assertRaisesRegex(TournamentError, "Entre numa equipe que ainda espera o 2º jogador"):
            store.enroll(self.db, t, self.p[5], "Time C")
        # O campeonato só começa com todas as equipes completas.
        self.db.execute("UPDATE tournaments SET max_players = 4 WHERE id = ?", (t["id"],))
        self.team(t, self.p[5], self.p[6], "Time C")
        with self.assertRaisesRegex(TournamentError, r"esperam o 2º jogador: Time B \(d3\)"):
            store.start(self.db, self.t(t), self.rng)
        store.enroll(self.db, self.t(t), self.p[4], join_entry_id=store.entry_of(self.db, t["id"], self.p[3])["id"])
        store.start(self.db, self.t(t), self.rng)
        self.assertEqual(self.t(t)["status"], "running")

    def test_join_only_in_doubles(self):
        t = self.doubles(teams=4)
        a = self.team(t, self.p[1], None, "Time A")
        self.db.execute("UPDATE tournaments SET doubles = 0 WHERE id = ?", (t["id"],))
        # No individual a "equipe" é ignorada: o jogador faz a inscrição dele.
        store.enroll(self.db, self.t(t), self.p[2], "Time B", join_entry_id=a["id"])
        self.assertIsNone(store.entry_of(self.db, t["id"], self.p[1])["partner_id"])
        self.assertNotEqual(store.entry_of(self.db, t["id"], self.p[2])["id"], a["id"])

    def test_leave_promote_and_withdraw_team(self):
        t = self.doubles(teams=4)
        a = self.team(t, self.p[1], self.p[2], "Time A")
        # O parceiro sai: só ele recebe a inscrição de volta e a equipe espera outro.
        store.withdraw(self.db, t, a, self.p[2])
        self.assertEqual(balance(self.db, self.p[2]), self.start_balance)
        self.assertEqual(balance(self.db, self.p[1]), self.start_balance - 1000)
        a = store.entry_of(self.db, t["id"], self.p[1])
        self.assertIsNone(a["partner_id"])
        self.assertIsNone(store.entry_of(self.db, t["id"], self.p[2]))
        # Quem criou sai: a equipe (com o time) fica com o parceiro.
        store.enroll(self.db, t, self.p[3], join_entry_id=a["id"])
        a = store.entry_of(self.db, t["id"], self.p[1])
        partner_fee = a["partner_fee_ref"]
        store.withdraw(self.db, t, a, self.p[1])
        self.assertEqual(balance(self.db, self.p[1]), self.start_balance)
        a = store.entry_of(self.db, t["id"], self.p[3])
        self.assertEqual((a["player_id"], a["partner_id"], a["team_name"], a["fee_ref"]),
                         (self.p[3], None, "Time A", partner_fee))
        # A equipe toda sai (o organizador remove sem escolher o jogador): os dois recebem de volta.
        store.enroll(self.db, t, self.p[4], join_entry_id=a["id"])
        store.withdraw(self.db, t, store.entry_of(self.db, t["id"], self.p[3]))
        self.assertEqual(balance(self.db, self.p[3]), self.start_balance)
        self.assertEqual(balance(self.db, self.p[4]), self.start_balance)
        self.assertEqual(store.entries_of(self.db, t["id"]), [])

    def test_cannot_turn_doubles_off_with_full_teams(self):
        t = self.doubles(teams=4)
        self.team(t, self.p[1], self.p[2], "Time A")
        with self.assertRaisesRegex(TournamentError, "duplas"):
            store.check_before_start(self.db, t, {"doubles": 0, "max_players": 4})

    def play_all(self, t):
        while True:
            pending = self.db.execute(
                "SELECT m.* FROM tournament_matches m JOIN tournament_stages s ON s.id = m.stage_id "
                "WHERE s.tournament_id = ? AND m.status != 'confirmed' ORDER BY m.id", (t["id"],)).fetchall()
            if not pending:
                return
            store.record_result(self.db, self.t(t), pending[0]["id"], 2, 1)

    def test_match_pays_both_prize_is_split_and_stats_count_for_both(self):
        t = self.doubles(teams=3, fee=1001, prize_split="100,0,0")
        a = self.team(t, self.p[1], self.p[2], "Time A")
        b = self.team(t, self.p[3], self.p[4], "Time B")
        c = self.team(t, self.p[5], self.p[6], "Time C")
        store.start(self.db, self.t(t), self.rng)
        match = self.db.execute("SELECT * FROM tournament_matches ORDER BY id LIMIT 1").fetchone()
        store.record_result(self.db, self.t(t), match["id"], 2, 1)
        home = self.db.execute("SELECT * FROM tournament_entries WHERE id = ?", (match["home_entry_id"],)).fetchone()
        away = self.db.execute("SELECT * FROM tournament_entries WHERE id = ?", (match["away_entry_id"],)).fetchone()
        paid = {row["player_id"]: row["kind"] for row in self.db.execute(
            "SELECT player_id, kind FROM wallet_entries WHERE match_id = ?", (match["id"],))}
        win = setting(self.db, "torneios_vitoria")
        if win > 0:
            for pid in store.entry_players(home):
                self.assertEqual(paid.get(pid), "vitoria")
        for pid in store.entry_players(away):
            self.assertNotEqual(paid.get(pid), "vitoria")
        # XP: o jogo vale para os 4.
        _, deltas = xp.compute(self.db)
        self.assertEqual(set(deltas[match["id"]]), set(store.entry_players(home)) | set(store.entry_players(away)))
        self.assertTrue(all(deltas[match["id"]][pid] > 0 for pid in store.entry_players(home)))
        # V/E/D e histórico do parceiro: o adversário é a equipe "A & B".
        partner = home["partner_id"]
        self.assertEqual(stats.player_record(self.db, partner)["wins"], 1)
        row = stats.history(self.db, partner)[0]
        self.assertEqual(row["opponent_name"], store.players_label(*store.entry_usernames(self.db, away["id"])))
        self.assertEqual(row["partner_name"], store.entry_usernames(self.db, home["id"])[0])
        # O prêmio do campeão (as 6 inscrições = 6006) dividido: 3003 para cada um.
        self.play_all(t)
        store.finish(self.db, self.t(t))
        champion = self.db.execute("SELECT * FROM tournament_entries WHERE tournament_id = ? AND final_position = 1",
                                   (t["id"],)).fetchone()
        prizes = {row["player_id"]: row["amount_cents"] for row in self.db.execute(
            "SELECT player_id, amount_cents FROM wallet_entries WHERE kind = 'premio' AND tournament_id = ?", (t["id"],))}
        self.assertEqual(prizes, {champion["player_id"]: 3003, champion["partner_id"]: 3003})
        self.assertIn(champion["id"], (a["id"], b["id"], c["id"]))
        # O troféu fica na galeria dos dois.
        for pid in store.entry_players(champion):
            self.assertEqual([row["tournament_id"] for row in stats.trophies(self.db, pid)], [t["id"]])

    def test_odd_prize_cent_stays_with_the_creator(self):
        t = self.doubles(teams=4)
        a = self.team(t, self.p[1], self.p[2], "Time A")
        before = (balance(self.db, self.p[1]), balance(self.db, self.p[2]))
        store._post_to_entry(self.db, a, 101, "premio", "premio:teste", tournament_id=t["id"])
        self.assertEqual((balance(self.db, self.p[1]) - before[0], balance(self.db, self.p[2]) - before[1]), (51, 50))


class DoublesXpTest(unittest.TestCase):
    def test_team_rank_is_the_average_and_only_the_quitter_loses_triple(self):
        # 1 (300 XP, rank D) + 2 (0, F) = média 150 (E) x 3 (120, E) + 4 (0, F) = média 60 (F).
        tripled = set()
        total, deltas = xp.replay([{"id": 1, "home": 1, "home2": 2, "away": 3, "away2": 4,
                                    "home_goals": 2, "away_goals": 0, "quitter": 3}],
                                  xp={1: 300, 3: 120}, tripled=tripled)
        # Vitória: cada um pelo rank dele contra o rank da equipe adversária (F).
        self.assertEqual(deltas[1], {1: xp.points(2, 0), 2: xp.points(0, 0), 3: -3, 4: 0})
        self.assertEqual(tripled, {1})
        self.assertEqual(total, {1: 300 + xp.points(2, 0), 2: xp.points(0, 0), 3: 117, 4: 0})

    def test_draw_the_weaker_side_gains(self):
        _, deltas = xp.replay([{"id": 1, "home": 1, "home2": 2, "away": 3, "away2": 4,
                                "home_goals": 1, "away_goals": 1, "quitter": None}], xp={1: 300})
        # Equipe 1 = rank E (média 150); a equipe 2 (F) ganha STEP; o 2 (F) contra F, nada.
        self.assertEqual(deltas[1], {1: 0, 2: 0, 3: xp.STEP, 4: xp.STEP})

    def test_singles_rows_without_partner_columns(self):
        _, deltas = xp.replay([{"id": 1, "home": 1, "away": 2, "home_goals": 1, "away_goals": 0}])
        self.assertEqual(deltas[1], {1: xp.BASE, 2: 0})


class DoublesLiveTest(unittest.TestCase):
    """O 2 x 2 do MultiTap liga ao jogo do campeonato de duplas (e o 1 x 1 não).
    Os ajudantes de test_live, sem herdar os testes de lá."""
    setUp = test_live.LiveMatchesTest.setUp
    tearDown = test_live.LiveMatchesTest.tearDown
    token = test_live.LiveMatchesTest.token
    post = test_live.LiveMatchesTest.post
    rows = test_live.LiveMatchesTest.rows
    cards = test_live.LiveMatchesTest.cards
    player = test_live.LiveMatchesTest.player

    def make_doubles(self, doubles=1):
        with self.app.app_context():
            db = get_db()
            self.mates = {name: add_player(db, name) for name in ("PARCEIRO", "RIVAL2", "OUTRO1", "OUTRO2")}
            game = db.execute("SELECT id FROM game_titles WHERE code = 'we2002'").fetchone()["id"]
            t = db.execute("INSERT INTO tournaments (slug, name, game_title_id, organizer_id, format, status, max_players, "
                           "settings_json, doubles, created_at, updated_at) VALUES ('duplas-1', 'Duplas WE Camp', ?, ?, "
                           "'league', 'running', 4, '{\"legs\": 1}', ?, ?, ?)",
                           (game, self.tieres, doubles, now(), now())).lastrowid
            teams = ((self.tieres, self.mates["PARCEIRO"], "Grécia"), (self.anders, self.mates["RIVAL2"], "Croácia"),
                     (self.mates["OUTRO1"], self.mates["OUTRO2"], "Itália"))
            entries = [db.execute("INSERT INTO tournament_entries (tournament_id, player_id, partner_id, team_name, "
                                  "created_at) VALUES (?, ?, ?, ?, ?)", (t, a, b, team, now())).lastrowid
                       for a, b, team in teams]
            stage = db.execute("INSERT INTO tournament_stages (tournament_id, seq, kind, name, created_at) "
                               "VALUES (?, 1, 'league', 'Liga', ?)", (t, now())).lastrowid
            group = db.execute("INSERT INTO tournament_groups (stage_id, name, seq) VALUES (?, 'Liga', 1)", (stage,)).lastrowid
            for order, entry in enumerate(entries):
                db.execute("INSERT INTO tournament_group_members (group_id, entry_id, draw_order) VALUES (?, ?, ?)",
                           (group, entry, order))
            db.execute("INSERT INTO tournament_matches (stage_id, group_id, round, home_entry_id, away_entry_id, "
                       "created_at, updated_at) VALUES (?, ?, 1, ?, ?, ?, ?)", (stage, group, entries[1], entries[0], now(), now()))
            db.commit()
            return t, entries

    def test_two_by_two_links_to_the_doubles_match(self):
        self.make_doubles()
        # Controles: 1 TIERES (LOCAL), 2 ANDERSHOW (VISITA), 3 RIVAL2 (VISITA), 4 PARCEIRO (LOCAL).
        players = "TIERES,ANDERSHOW,RIVAL2,PARCEIRO"
        self.post(state(goals=(1, 0), pads=(0, 1, 1, 0)), players=players)
        live = self.rows("SELECT * FROM live_matches")[0]
        self.assertEqual(live["verified"], 1)
        self.assertEqual(json.loads(live["local_players_json"]), ["TIERES", "PARCEIRO"])
        self.assertEqual(live["tournament_match_id"], self.rows("SELECT id FROM tournament_matches")[0]["id"])
        html = self.cards()
        self.assertIn("PARCEIRO", html)
        self.assertIn("RIVAL2", html)

    def test_wrong_pairs_do_not_link(self):
        self.make_doubles()
        # TIERES joga com o RIVAL2 (de outra equipe): não é o jogo das equipes.
        self.post(state(goals=(1, 0), pads=(0, 1, 0, 1)), players="TIERES,ANDERSHOW,RIVAL2,PARCEIRO")
        self.assertIsNone(self.rows("SELECT tournament_match_id FROM live_matches")[0][0])

    def test_one_by_one_does_not_link_to_doubles(self):
        self.make_doubles()
        self.post(state(goals=(1, 0)))  # TIERES x ANDERSHOW, sem os parceiros
        self.assertIsNone(self.rows("SELECT tournament_match_id FROM live_matches")[0][0])

    def test_two_by_two_does_not_link_to_singles(self):
        self.make_doubles(doubles=0)
        self.post(state(goals=(1, 0), pads=(0, 1, 1, 0)), players="TIERES,ANDERSHOW,RIVAL2,PARCEIRO")
        self.assertIsNone(self.rows("SELECT tournament_match_id FROM live_matches")[0][0])

    def test_partner_confirms_from_the_card(self):
        self.make_doubles()
        players = "TIERES,ANDERSHOW,RIVAL2,PARCEIRO"
        self.post(state(goals=(2, 1), pads=(0, 1, 1, 0)), players=players)
        final = state(goals=(2, 1), pads=(0, 1, 1, 0), period=1, clock=0, final=True, frame=90000)
        for name in players.split(","):
            self.post(final, reporter=name, players=players)
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE live_matches SET finished_at = ?",
                       ((datetime.now(timezone.utc) - timedelta(minutes=2)).replace(microsecond=0).isoformat(),))
            db.commit()
        self.cards()  # reap -> report_finished
        match = self.rows("SELECT * FROM tournament_matches")[0]
        self.assertEqual(match["status"], "reported")
        live_id = self.rows("SELECT id FROM live_matches")[0]["id"]
        # Quem não está logado não vê os botões; o parceiro da equipe adversária vê.
        self.assertNotIn("data-live-confirm", self.cards())
        rival = self.player(self.mates["RIVAL2"])
        self.assertIn("data-live-confirm", self.cards(rival))
        self.assertNotIn("data-live-confirm", self.cards(self.player(self.mates["OUTRO1"])))
        reply = rival.post("/ao-vivo/%d/confirmar" % live_id, data={"csrf_token": test_live.CSRF})
        self.assertEqual(reply.status_code, 200)
        # A equipe confirma uma vez: o selo com os dois nomes; o colega dele não confirma de novo.
        self.assertEqual(reply.json["confirmed_by"], ["ANDERSHOW & RIVAL2"])
        self.assertNotIn("data-live-confirm", self.cards(self.player(self.anders)))
        self.assertEqual(self.rows("SELECT status FROM tournament_matches")[0]["status"], "reported")
        # O parceiro da outra equipe confirma: o jogo fecha.
        partner = self.player(self.mates["PARCEIRO"])
        self.assertIn("data-live-confirm", self.cards(partner))
        self.assertEqual(partner.post("/ao-vivo/%d/confirmar" % live_id, data={"csrf_token": test_live.CSRF}).json["ok"], 1)
        self.assertEqual(self.rows("SELECT status FROM tournament_matches")[0]["status"], "confirmed")


class DoublesWebTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = make_app(Path(self.temp.name))
        with self.app.app_context():
            init_db()
            db = get_db()
            self.players = [add_player(db, f"jog{i}") for i in range(6)]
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

    def test_create_enroll_join_and_start_blocked(self):
        game = self.query("SELECT id FROM game_titles WHERE code = 'we2002'")[0]["id"]
        owner = self.client(self.players[0])
        self.assertIn('name="doubles"', owner.get("/torneios/novo").get_data(as_text=True))
        owner.post("/torneios/novo", data={"csrf_token": CSRF, "name": "Duplas", "starts_on": "2026-12-20",
                                           "rules": "Regras", "game_title_id": game, "format": "league",
                                           "max_players": "3", "entry_fee": "0", "legs": "1", "doubles": "1"})
        t = self.query("SELECT * FROM tournaments")[0]
        self.assertEqual(t["doubles"], 1)
        slug = t["slug"]
        self.client(self.players[1]).post(f"/torneios/{slug}/inscrever", data={"csrf_token": CSRF, "team_name": "Real"})
        entry = self.query("SELECT * FROM tournament_entries")[0]
        page = self.client(self.players[2]).get(f"/torneios/{slug}").get_data(as_text=True)
        self.assertIn('name="equipe"', page)
        self.assertIn("Entrar na equipe", page)
        self.assertIn("Criar equipe", page)
        # O organizador ainda não pode iniciar: a equipe espera o 2º jogador.
        manage = owner.get(f"/torneios/{slug}/gerenciar").get_data(as_text=True)
        self.assertIn("esperando o 2º jogador", manage)
        self.client(self.players[2]).post(f"/torneios/{slug}/inscrever",
                                          data={"csrf_token": CSRF, "equipe": str(entry["id"])})
        entry = self.query("SELECT * FROM tournament_entries")[0]
        self.assertEqual((entry["player_id"], entry["partner_id"]), (self.players[1], self.players[2]))
        page = self.client().get(f"/torneios/{slug}").get_data(as_text=True)
        self.assertIn("jog1 &amp; jog2", page)
        self.assertIn('class="badge doubles"', page)
        # O parceiro sai pelo botão Sair: a equipe continua com quem a criou.
        self.client(self.players[2]).post(f"/torneios/{slug}/sair", data={"csrf_token": CSRF})
        entry = self.query("SELECT * FROM tournament_entries")[0]
        self.assertEqual((entry["player_id"], entry["partner_id"]), (self.players[1], None))
        # O organizador tira só o parceiro (jogador=<id>) ou a equipe toda.
        self.client(self.players[3]).post(f"/torneios/{slug}/inscrever",
                                          data={"csrf_token": CSRF, "equipe": str(entry["id"])})
        owner.post(f"/torneios/{slug}/inscritos/{entry['id']}/remover",
                   data={"csrf_token": CSRF, "jogador": str(self.players[3])})
        entry = self.query("SELECT * FROM tournament_entries")[0]
        self.assertEqual((entry["player_id"], entry["partner_id"]), (self.players[1], None))
        owner.post(f"/torneios/{slug}/inscritos/{entry['id']}/remover", data={"csrf_token": CSRF})
        self.assertEqual(self.query("SELECT COUNT(*) FROM tournament_entries")[0][0], 0)

    def test_card_shows_badge_teams_and_players(self):
        game = self.query("SELECT id FROM game_titles WHERE code = 'we2002'")[0]["id"]
        owner = self.client(self.players[0])
        for name, doubles in (("Copa Duplas", "1"), ("Copa Simples", "")):
            owner.post("/torneios/novo", data={"csrf_token": CSRF, "name": name, "starts_on": "2026-12-20",
                                               "rules": "Regras", "game_title_id": game, "format": "league",
                                               "max_players": "3", "entry_fee": "0", "legs": "1",
                                               "doubles": doubles})
        duplas, simples = (self.query("SELECT slug FROM tournaments WHERE name = ?", name)[0]["slug"]
                           for name in ("Copa Duplas", "Copa Simples"))
        # Duplas: uma equipe completa (jog1 & jog2) e uma esperando o parceiro (jog3).
        self.client(self.players[1]).post(f"/torneios/{duplas}/inscrever", data={"csrf_token": CSRF, "team_name": "Real"})
        team = self.query("SELECT id FROM tournament_entries")[0]["id"]
        self.client(self.players[2]).post(f"/torneios/{duplas}/inscrever", data={"csrf_token": CSRF, "equipe": str(team)})
        self.client(self.players[3]).post(f"/torneios/{duplas}/inscrever", data={"csrf_token": CSRF, "team_name": "Milan"})
        self.client(self.players[1]).post(f"/torneios/{simples}/inscrever", data={"csrf_token": CSRF, "team_name": "Ajax"})
        page = self.client().get("/torneios/").get_data(as_text=True)
        cards = {name: page[page.index(f'<strong class="t-name">{name}') - 900:page.index(f'<strong class="t-name">{name}') + 400]
                 for name in ("Copa Duplas", "Copa Simples")}
        self.assertIn('class="badge doubles"', cards["Copa Duplas"])
        self.assertIn("2/3 times, 3/6 jogadores", cards["Copa Duplas"])
        self.assertNotIn('class="badge doubles"', cards["Copa Simples"])
        self.assertIn("1/3 jogadores", cards["Copa Simples"])
        # O convite em "Meus campeonatos" também conta times e jogadores.
        t = self.query("SELECT id FROM tournaments WHERE slug = ?", duplas)[0]["id"]
        with self.app.app_context():
            db = get_db()
            db.execute("INSERT INTO tournament_invites (tournament_id, player_id, invited_by, created_at) "
                       "VALUES (?, ?, ?, '2026-12-07')", (t, self.players[4], self.players[0]))
            db.commit()
        mine = self.client(self.players[4]).get("/torneios/meus-campeonatos").get_data(as_text=True)
        self.assertIn("Duplas · 2/3 times, 3/6 jogadores", mine)


if __name__ == "__main__":
    unittest.main()
