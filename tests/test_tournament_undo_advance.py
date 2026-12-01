"""Repescagem 1º x 3º (engine.repechage_pairs) e Desfazer o mata-mata
(store.undo_advance): com 3 classificados por grupo numa chave de 3/4, os 1ºs
enfrentam os 3ºs e os 2ºs esperam o perdedor; o mata-mata gerado sem nenhum
jogo disputado pode ser desfeito e sorteado de novo."""
import json
import random
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.db import get_db, init_db, now
from app.tournament import engine, formats, store
from app.tournament.store import TournamentError
from tests.test_tournament_store import add_player, make_app

CSRF = "test-csrf"


class RepechagePairsTest(unittest.TestCase):
    def test_only_when_qualifiers_fill_three_quarters(self):
        for count in (2, 4, 5, 8, 10, 16):
            self.assertIsNone(engine.repechage_pairs(list(range(1, count + 1))), count)
        self.assertEqual(engine.repechage_pairs([1, 2, 3]), [(1, 3), (2, None)])

    def test_best_first_meets_worst_third_and_waits_for_worst_second(self):
        # 6 numa chave de 8, sem grupos: 1 x 6 com o 4 esperando, 2 x 5 com o 3 esperando.
        self.assertEqual(engine.repechage_pairs([1, 2, 3, 4, 5, 6]), [(1, 6), (4, None), (2, 5), (3, None)])

    def test_twelve_from_four_groups_avoid_same_group(self):
        # Os 1ºs (1-4), os 2ºs (5-8) e os 3ºs (9-12), cada um de um grupo; o pior 3º (12)
        # é do grupo do melhor 1º (1) e o 2º que caberia ao 2º melhor 1º (7) é do grupo dele.
        group_of = {1: "C", 2: "D", 3: "B", 4: "A", 5: "C", 6: "B", 7: "D", 8: "A",
                    9: "B", 10: "A", 11: "D", 12: "C"}
        pairs = engine.repechage_pairs(list(range(1, 13)), group_of)
        self.assertEqual(pairs, [(1, 11), (8, None), (4, 9), (5, None), (2, 12), (6, None), (3, 10), (7, None)])
        for i in range(0, len(pairs), 2):
            block = [pairs[i][0], pairs[i][1], pairs[i + 1][0]]
            self.assertEqual(len({group_of[e] for e in block}), 3, block)

    def test_impossible_groups_fall_back_to_the_campaign(self):
        # 2 grupos: o 2º que espera é sempre de um dos grupos do jogo.
        group_of = {1: "A", 2: "B", 3: "B", 4: "A", 5: "A", 6: "B"}
        pairs = engine.repechage_pairs([1, 2, 3, 4, 5, 6], group_of)
        self.assertEqual([pair[0] for pair in pairs[1::2]], [4, 3])
        self.assertTrue(all(group_of[a] != group_of[b] for a, b in pairs[0::2]))


class UndoAdvanceStoreTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = make_app(Path(self.temp.name))
        self.ctx = self.app.app_context()
        self.ctx.push()
        init_db()
        self.db = get_db()
        self.game = self.db.execute("SELECT id FROM game_titles ORDER BY id LIMIT 1").fetchone()[0]
        self.players = [add_player(self.db, f"p{i}") for i in range(16)]
        self.rng = random.Random(11)

    def tearDown(self):
        self.db.close()
        self.ctx.pop()
        self.temp.cleanup()

    def t(self, tid):
        return store.get_tournament(self.db, tid)

    def cup(self, players=16, **config):
        cfg = formats.normalize("world_cup", {k: str(v) for k, v in {
            "groups": 4, "qualifiers": 3, "group_legs": 2, "third_place": "on", **config}.items()})
        tid = self.db.execute(
            "INSERT INTO tournaments (slug, name, game_title_id, organizer_id, format, status, max_players, "
            "settings_json, created_at, updated_at) VALUES (?, 'Copa', ?, ?, 'world_cup', 'registration', ?, ?, ?, ?)",
            (f"c-{self.rng.random()}", self.game, self.players[0], players, json.dumps(cfg), now(), now())).lastrowid
        for player in self.players[:players]:
            store.enroll(self.db, self.t(tid), player, f"Time {player}")
        store.start(self.db, self.t(tid), self.rng)
        for match in self.db.execute("SELECT id FROM tournament_matches ORDER BY id").fetchall():
            store.record_result(self.db, self.t(tid), match["id"], self.rng.randint(0, 3), self.rng.randint(0, 3))
        self.db.commit()
        return tid

    def first_round(self, tid):
        stage = store.stages_of(self.db, tid)[-1]
        return store.bracket_pairs(self.db, stage["id"])

    def positions(self, tid):
        """{inscrição: (colocação no grupo, grupo)} da fase de grupos."""
        stage = store.stages_of(self.db, tid)[0]
        return {row["entry_id"]: (row["position"], group["id"])
                for group, table in store.group_tables(self.db, stage["id"]) for row in table}

    def test_firsts_meet_thirds_and_seconds_wait(self):
        tid = self.cup()
        store.advance(self.db, self.t(tid))
        self.db.commit()
        where = self.positions(tid)
        pairs = self.first_round(tid)
        self.assertEqual(len(pairs), 8)
        for game, waiting in zip(pairs[0::2], pairs[1::2]):
            self.assertEqual((where[game[0]][0], where[game[1]][0], where[waiting[0]][0], waiting[1]), (1, 3, 2, None))
            self.assertEqual(len({where[e][1] for e in (game[0], game[1], waiting[0])}), 3)
        # 4 jogos agora (1º em casa); cada 2º espera o perdedor do jogo de cima.
        matches = self.db.execute("SELECT home_entry_id FROM tournament_matches m JOIN tournament_stages s "
                                  "ON s.id = m.stage_id WHERE s.seq = 2").fetchall()
        self.assertEqual(sorted(m[0] for m in matches), sorted(game[0] for game in pairs[0::2]))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM tournament_ties WHERE loser_next_tie_id IS NOT NULL "
                                         "AND is_third_place = 0 AND round = 1").fetchone()[0], 4)

    def test_draft_bracket_keeps_the_best_passing_through(self):
        tid = self.cup(ko_arrange="on")
        store.advance(self.db, self.t(tid))
        where = self.positions(tid)
        alone = [a or b for a, b in self.first_round(tid) if a is None or b is None]
        self.assertEqual(sorted(where[e][0] for e in alone), [1, 1, 1, 1])

    def test_undo_and_draw_again(self):
        tid = self.cup()
        self.assertIsNotNone(store.undo_advance_block(self.db, self.t(tid)))  # ainda sem mata-mata
        store.advance(self.db, self.t(tid))
        self.db.commit()
        before = self.first_round(tid)
        self.assertIsNone(store.undo_advance_block(self.db, self.t(tid)))
        store.undo_advance(self.db, self.t(tid))
        self.db.commit()
        stages = store.stages_of(self.db, tid)
        self.assertEqual([(s["kind"], s["status"]) for s in stages], [("groups", "running")])
        self.assertTrue(store.stage_complete(self.db, stages[0]))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM tournament_ties").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM tournament_matches WHERE status = 'confirmed'")
                         .fetchone()[0], 48)
        store.advance(self.db, self.t(tid))
        self.db.commit()
        self.assertEqual(self.first_round(tid), before)

    def test_blocked_after_a_knockout_result_or_withdrawal(self):
        tid = self.cup()
        store.advance(self.db, self.t(tid))
        stage = store.stages_of(self.db, tid)[-1]
        match = self.db.execute("SELECT id FROM tournament_matches WHERE stage_id = ?", (stage["id"],)).fetchone()[0]
        self.db.execute("UPDATE tournament_matches SET status = 'reported' WHERE id = ?", (match,))
        self.assertIn("mata-mata com placar", store.undo_advance_block(self.db, self.t(tid)))
        with self.assertRaises(TournamentError):
            store.undo_advance(self.db, self.t(tid))
        self.db.execute("UPDATE tournament_matches SET status = 'scheduled' WHERE id = ?", (match,))
        self.assertIsNone(store.undo_advance_block(self.db, self.t(tid)))
        self.db.execute("UPDATE tournament_entries SET withdrawn_at = ? WHERE tournament_id = ? AND id = "
                        "(SELECT MIN(id) FROM tournament_entries WHERE tournament_id = ?)", (now(), tid, tid))
        self.assertIn("desistiu", store.undo_advance_block(self.db, self.t(tid)))


class UndoAdvanceWebTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = make_app(Path(self.temp.name))
        with self.app.app_context():
            init_db()
            db = get_db()
            self.players = [add_player(db, f"jog{i}") for i in range(8)]
            self.game = db.execute("SELECT id FROM game_titles WHERE code = 'we2002'").fetchone()[0]
            db.commit()

    def tearDown(self):
        self.temp.cleanup()

    def client(self, player):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["csrf_token"] = CSRF
            session["player_id"] = player
        return client

    def query(self, sql, *args):
        with self.app.app_context():
            return get_db().execute(sql, args).fetchall()

    def create(self, owner):
        """Copa com 8 jogadores, 2 grupos e 3 classificados, fase de grupos jogada e mata-mata gerado."""
        owner.post("/torneios/novo", data={
            "csrf_token": CSRF, "name": "Copa Desfaz", "starts_on": "2026-12-01", "rules": "Regras",
            "game_title_id": self.game, "format": "world_cup", "max_players": "8", "entry_fee": "0,00",
            "groups": "2", "qualifiers": "3", "group_legs": "1", "ko_legs": "1", "final_legs": "1",
            "team_mode": "free"})
        slug = self.query("SELECT slug FROM tournaments ORDER BY id DESC")[0][0]
        for player in self.players:
            self.client(player).post(f"/torneios/{slug}/inscrever", data={"csrf_token": CSRF, "team_name": f"Time {player}"})
        with mock.patch("app.tournaments.notify.tournament_started"):
            owner.post(f"/torneios/{slug}/iniciar", data={"csrf_token": CSRF})
        with self.app.app_context():
            db = get_db()
            t = db.execute("SELECT * FROM tournaments").fetchone()
            for n, (match,) in enumerate(db.execute("SELECT id FROM tournament_matches").fetchall()):
                store.record_result(db, t, match, n % 3, 1)
            db.commit()
        with mock.patch("app.tournaments.notify.stage_started"):
            owner.post(f"/torneios/{slug}/proxima-fase", data={"csrf_token": CSRF})
        self.assertEqual(self.query("SELECT COUNT(*) FROM tournament_stages")[0][0], 2)
        return slug

    def test_button_undo_mails_everyone_and_draws_again(self):
        owner = self.client(self.players[0])
        slug = self.create(owner)
        manage = owner.get(f"/torneios/{slug}/gerenciar").get_data(as_text=True)
        self.assertIn('data-dialog="desfazer-mata-mata"', manage)
        self.assertIn(f"/torneios/{slug}/desfazer-mata-mata", manage)
        self.assertIn("com a fase de grupos como está", manage)
        self.assertEqual(self.client(self.players[1]).post(f"/torneios/{slug}/desfazer-mata-mata",
                                                            data={"csrf_token": CSRF}).status_code, 403)
        with mock.patch("app.tournaments.notify.entry_notices") as notices:
            response = owner.post(f"/torneios/{slug}/desfazer-mata-mata", data={"csrf_token": CSRF},
                                  follow_redirects=True)
        page = response.get_data(as_text=True)
        self.assertIn("Mata-mata desfeito", page)
        self.assertIn("Gerar próxima fase (mata-mata)", page)
        self.assertNotIn('data-dialog="desfazer-mata-mata"', page)
        notices.assert_called_once()
        sent = notices.call_args[0][2]
        self.assertEqual(sorted(player for player, _, _ in sent), sorted(self.players))
        self.assertIn("discordância no sorteio do mata-mata", sent[0][2])
        self.assertIn("fase de grupos continuam os mesmos", sent[0][2])
        self.assertEqual(self.query("SELECT COUNT(*) FROM tournament_stages")[0][0], 1)
        with mock.patch("app.tournaments.notify.stage_started") as started:
            owner.post(f"/torneios/{slug}/proxima-fase", data={"csrf_token": CSRF})
        started.assert_called_once()
        self.assertEqual(self.query("SELECT COUNT(*) FROM tournament_ties WHERE loser_next_tie_id IS NOT NULL "
                                    "AND is_third_place = 0")[0][0], 2)

    def test_no_button_after_a_knockout_result(self):
        owner = self.client(self.players[0])
        slug = self.create(owner)
        with self.app.app_context():
            db = get_db()
            t = db.execute("SELECT * FROM tournaments").fetchone()
            match = db.execute("SELECT m.id FROM tournament_matches m JOIN tournament_stages s ON s.id = m.stage_id "
                               "WHERE s.seq = 2 LIMIT 1").fetchone()[0]
            store.record_result(db, t, match, 2, 1)
            db.commit()
        manage = owner.get(f"/torneios/{slug}/gerenciar").get_data(as_text=True)
        self.assertNotIn('data-dialog="desfazer-mata-mata"', manage)
        response = owner.post(f"/torneios/{slug}/desfazer-mata-mata", data={"csrf_token": CSRF},
                              follow_redirects=True)
        self.assertIn("Não dá para desfazer o mata-mata", response.get_data(as_text=True))
        self.assertEqual(self.query("SELECT COUNT(*) FROM tournament_stages")[0][0], 2)


if __name__ == "__main__":
    unittest.main()
