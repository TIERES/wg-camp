"""Jogador novo no campeonato em andamento (store.late_join): o organizador
convida durante a primeira fase (pontos corridos ou grupos) e, quando o
convidado aceita, ele entra na tabela com os jogos contra os adversários da
fase. Depois que o mata-mata é gerado, não entra mais ninguém."""
import json
import random
import tempfile
import unittest
from pathlib import Path

from app.db import get_db, init_db, now
from app.tournament import formats, friends, store
from app.tournament.store import TournamentError
from tests.test_tournament_store import add_player, make_app


class LateJoinTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = make_app(Path(self.temp.name))
        self.ctx = self.app.app_context()
        self.ctx.push()
        init_db()
        self.db = get_db()
        self.game = self.db.execute("SELECT id FROM game_titles ORDER BY id LIMIT 1").fetchone()[0]
        self.players = [add_player(self.db, f"p{i}") for i in range(12)]
        self.rng = random.Random(3)

    def tearDown(self):
        self.db.close()
        self.ctx.pop()
        self.temp.cleanup()

    def start(self, fmt, players, max_players=None, slots=None, **config):
        cfg = formats.normalize(fmt, {k: (v if isinstance(v, list) else str(v)) for k, v in config.items()})
        tid = self.db.execute(
            "INSERT INTO tournaments (slug, name, game_title_id, organizer_id, format, status, max_players, "
            "settings_json, created_at, updated_at) VALUES (?, 'T', ?, ?, ?, 'registration', ?, ?, ?, ?)",
            (f"t-{self.rng.random()}", self.game, self.players[0], fmt, max_players or players, json.dumps(cfg),
             now(), now())).lastrowid
        for index, player in enumerate(self.players[:players]):
            store.enroll(self.db, self.t(tid), player, f"Time {player}", group_slot=slots[index] if slots else None)
        store.start(self.db, self.t(tid), self.rng)
        return tid

    def t(self, tid):
        return store.get_tournament(self.db, tid)

    def invite(self, tid, player):
        self.db.execute("INSERT INTO tournament_invites (tournament_id, player_id, invited_by, created_at) "
                        "VALUES (?, ?, ?, ?)", (tid, player, self.players[0], now()))

    def matches_of(self, entry_id):
        return self.db.execute("SELECT * FROM tournament_matches WHERE ? IN (home_entry_id, away_entry_id) "
                               "ORDER BY round", (entry_id,)).fetchall()

    def play_all(self, tid):
        for match in self.db.execute("SELECT m.id FROM tournament_matches m JOIN tournament_stages s "
                                     "ON s.id = m.stage_id WHERE s.tournament_id = ? AND m.status = 'scheduled'",
                                     (tid,)).fetchall():
            store.record_result(self.db, self.t(tid), match["id"], 1, 0)

    def test_league_invitee_gets_home_and_away_against_everyone(self):
        tid = self.start("league_knockout", 6, legs=2, playoff_qualifiers=4)
        new = self.players[6]
        self.assertFalse(store.pending_invite(self.db, tid, new))
        with self.assertRaises(TournamentError):  # sem convite, não entra
            store.enroll(self.db, self.t(tid), new, "Time novo")
        self.invite(tid, new)
        self.assertEqual([i["tournament_id"] for i in friends.my_invites(self.db, new)], [tid])
        last_round = self.db.execute("SELECT MAX(round) FROM tournament_matches").fetchone()[0]
        store.enroll(self.db, self.t(tid), new, "Time novo")
        entry = store.entry_of(self.db, tid, new)
        matches = self.matches_of(entry["id"])
        self.assertEqual(len(matches), 12)  # 6 adversários, ida e volta
        self.assertTrue(all(m["round"] <= last_round for m in matches))  # nas rodadas que já existem
        pairs = {(m["home_entry_id"], m["away_entry_id"]) for m in matches}
        self.assertEqual(pairs, {(b, a) for a, b in pairs})  # returno com o mando invertido
        group = self.db.execute("SELECT group_id FROM tournament_group_members WHERE entry_id = ?",
                                (entry["id"],)).fetchone()[0]
        self.assertTrue(all(m["group_id"] == group for m in matches))
        self.assertEqual(self.t(tid)["max_players"], 7)  # vaga a mais para o convidado
        self.assertEqual(friends.my_invites(self.db, new), [])
        # Os jogos dele seguram a geração do mata-mata; depois do mata-mata, ninguém mais entra.
        stage = store.stages_of(self.db, tid)[0]
        tables = store.group_tables(self.db, stage["id"])
        self.assertIn(entry["id"], [row["entry_id"] for _, table in tables for row in table])
        self.play_all(tid)
        store.advance(self.db, self.t(tid))
        self.assertIsNotNone(store.late_join_block(self.db, self.t(tid)))
        self.invite(tid, self.players[7])
        self.assertEqual(friends.my_invites(self.db, self.players[7]), [])
        with self.assertRaises(TournamentError):
            store.enroll(self.db, self.t(tid), self.players[7], "Time 7")
        with self.assertRaises(TournamentError):
            friends.invite(self.db, self.t(tid), self.players[0], [self.players[8]])

    def test_games_tab_fits_the_invitee_into_the_existing_rounds(self):
        # Ida e volta, 4 jogadores (3 rodadas no turno): o convidado tem 4 adversários,
        # um jogo por rodada do turno (o 4º volta na 1ª), e a volta na rodada espelhada.
        from app.tournaments import _stage_views
        tid = self.start("league", 4, legs=2)
        last_round = self.db.execute("SELECT MAX(round) FROM tournament_matches").fetchone()[0]
        self.invite(tid, self.players[4])
        store.enroll(self.db, self.t(tid), self.players[4], "Time novo")
        entry = store.entry_of(self.db, tid, self.players[4])["id"]
        mine = self.matches_of(entry)
        self.assertEqual(len(mine), 8)
        self.assertTrue(all(m["round"] <= last_round for m in mine))
        cards = _stage_views(self.db, self.t(tid))[0]["round_cards"]
        self.assertEqual([c["name"] for c in cards], ["Rodada 1", "Rodada 2", "Rodada 3"])
        self.assertEqual([len(c["legs"][0]) for c in cards], [4, 3, 3])
        for card in cards:
            ida, volta = card["legs"]
            self.assertEqual({(m["away_entry_id"], m["home_entry_id"]) for m in volta},
                             {(m["home_entry_id"], m["away_entry_id"]) for m in ida})
            self.assertTrue(any(entry in (m["home_entry_id"], m["away_entry_id"]) for m in ida))

    def test_odd_league_invitee_plays_whoever_has_the_bye(self):
        # 5 jogadores: cada um folga numa rodada; o convidado joga com quem folga, e ninguém
        # fica com dois jogos na mesma rodada.
        tid = self.start("league", 5, legs=1)
        self.invite(tid, self.players[5])
        store.enroll(self.db, self.t(tid), self.players[5], "Time novo")
        rounds = self.db.execute("SELECT round, home_entry_id, away_entry_id FROM tournament_matches").fetchall()
        self.assertEqual(max(r[0] for r in rounds), 5)
        for rnd in range(1, 6):
            playing = [e for r in rounds if r[0] == rnd for e in r[1:]]
            self.assertEqual(len(playing), len(set(playing)), rnd)
            self.assertEqual(len(playing), 6)

    def test_pure_league_single_leg_and_withdrawn_opponents_are_skipped(self):
        tid = self.start("league", 5, legs=1)
        gone = store.entry_of(self.db, tid, self.players[4])
        self.db.execute("UPDATE tournament_entries SET withdrawn_at = ? WHERE id = ?", (now(), gone["id"]))
        self.invite(tid, self.players[5])
        store.enroll(self.db, self.t(tid), self.players[5], "Time novo")
        entry = store.entry_of(self.db, tid, self.players[5])
        matches = self.matches_of(entry["id"])
        self.assertEqual(len(matches), 4)  # 5 inscritos, um desistiu
        self.assertNotIn(gone["id"], {m["home_entry_id"] for m in matches} | {m["away_entry_id"] for m in matches})

    def test_world_cup_goes_to_the_smallest_group(self):
        tid = self.start("world_cup", 7, max_players=8, groups=2)
        stage = store.stages_of(self.db, tid)[0]
        small = self.db.execute("SELECT g.id FROM tournament_groups g WHERE stage_id = ? ORDER BY "
                                "(SELECT COUNT(*) FROM tournament_group_members WHERE group_id = g.id) LIMIT 1",
                                (stage["id"],)).fetchone()[0]
        self.invite(tid, self.players[7])
        store.enroll(self.db, self.t(tid), self.players[7], "Time novo")
        entry = store.entry_of(self.db, tid, self.players[7])
        self.assertEqual(self.db.execute("SELECT group_id FROM tournament_group_members WHERE entry_id = ?",
                                         (entry["id"],)).fetchone()[0], small)
        matches = self.matches_of(entry["id"])
        self.assertEqual(len(matches), 3)  # o grupo tinha 3
        self.assertTrue(all(m["group_id"] == small for m in matches))
        self.assertEqual(self.t(tid)["max_players"], 8)

    def test_others_matchups_play_the_other_groups(self):
        tid = self.start("dynamic_groups", 6, slots=[0, 0, 0, 1, 1, 1], groups="2",
                         group_names=["Norte", "Sul"], group_matchups="others", qualifiers="1")
        self.invite(tid, self.players[6])
        store.enroll(self.db, self.t(tid), self.players[6], "Time novo")
        entry = store.entry_of(self.db, tid, self.players[6])
        self.assertEqual(entry["group_slot"], 0)
        group_of = {row[0]: row[1] for row in self.db.execute(
            "SELECT gm.entry_id, g.seq FROM tournament_group_members gm JOIN tournament_groups g ON g.id = gm.group_id")}
        matches = self.matches_of(entry["id"])
        self.assertEqual(len(matches), 3)
        self.assertTrue(all(m["group_id"] is None for m in matches))
        self.assertTrue(all(group_of[m["home_entry_id"]] != group_of[m["away_entry_id"]] for m in matches))

    def test_other_formats_and_running_knockout_are_blocked(self):
        tid = self.start("knockout", 4)
        self.assertIn("pontos corridos ou de grupos", store.late_join_block(self.db, self.t(tid)))
        with self.assertRaises(TournamentError):
            friends.invite(self.db, self.t(tid), self.players[0], [self.players[5]])


if __name__ == "__main__":
    unittest.main()
