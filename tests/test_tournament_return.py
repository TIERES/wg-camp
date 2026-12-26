"""Volta de quem desistiu (store.return_to_running), na mesma fase da
desistência: os WOs voltam a ficar por jogar, com o W$ estornado; e a lista dos
jogos que se perde na janela "Desistir"."""
from app.tournament import reports, stats, store
from app.tournament.store import TournamentError
from tests import test_tournament_withdraw as base

REASON, CSRF = base.REASON, base.CSRF


class ReturnStoreTest(base.WithdrawStoreTest):
    # Só a preparação da classe de base; os testes dela já rodam no arquivo dela.
    locals().update({name: None for name in dir(base.WithdrawStoreTest) if name.startswith("test_")})

    def back(self, tid, entry_id):
        result = store.return_to_running(self.db, self.t(tid), self.entry(entry_id))
        self.db.commit()
        return result

    def error(self, tid, entry_id):
        return store.return_error(self.db, self.t(tid), self.entry(entry_id))

    def snapshot(self, tid):
        """Os jogos e os saldos: a volta deixa tudo como antes da desistência."""
        return ([tuple(r) for r in self.db.execute(
                    "SELECT m.stage_id, m.tie_id, m.home_entry_id, m.away_entry_id, m.status, m.home_goals, m.away_goals, "
                    "m.walkover_entry_id FROM tournament_matches m JOIN tournament_stages s ON s.id = m.stage_id "
                    "WHERE s.tournament_id = ? ORDER BY m.tie_id, m.round, m.leg, m.home_entry_id, m.away_entry_id", (tid,))],
                [tuple(r) for r in self.db.execute(
                    "SELECT t.id, entry_a, entry_b, winner_entry_id FROM tournament_ties t JOIN tournament_stages s "
                    "ON s.id = t.stage_id WHERE s.tournament_id = ? ORDER BY t.id", (tid,))],
                [r[0] for r in self.db.execute("SELECT wallet_cents FROM players ORDER BY id")])

    def test_group_stage_goes_back_to_what_it_was(self):
        for matchups in ("within", "others"):
            with self.subTest(matchups):
                tid = self.tournament("world_cup", 8, groups=2, qualifiers=2, third_place=0, group_legs=2,
                                      group_matchups=matchups)
                gone = store.entries_of(self.db, tid)[1]["id"]
                first = self.matches_of(gone)[0]
                self.play(tid, first, 2, 0)
                before = self.snapshot(tid)
                losses = [m["id"] for m, _ in store.withdraw_matches(self.db, self.t(tid), self.entry(gone))]
                self.assertEqual(self.withdraw(tid, gone)["walkovers"], losses)
                self.assertNotEqual(self.snapshot(tid), before)
                self.assertIsNone(self.error(tid, gone))
                result = self.back(tid, gone)
                self.assertEqual(result["matches"], sorted(losses))
                self.assertEqual(self.snapshot(tid), before)
                self.assertEqual((self.entry(gone)["withdrawn_at"], self.entry(gone)["withdraw_reason"]), (None, ""))
                self.assertIn("voltou", reports.history(self.db, losses[0])[-1]["comment"])
                self.assertEqual(stats.player_record(self.db, self.entry(gone)["player_id"])["wo_losses"], 0)
                self.assertIsNotNone(self.error(tid, gone))  # já voltou
                self.withdraw(tid, gone)  # e pode desistir de novo
                self.back(tid, gone)

    def test_other_who_gave_up_takes_the_walkover(self):
        tid = self.tournament("league", 4, legs=1)
        a, b = [e["id"] for e in store.entries_of(self.db, tid)[:2]]
        self.withdraw(tid, a)
        self.withdraw(tid, b)
        self.assertEqual(len(self.back(tid, a)["matches"]), 2)
        duel = next(m for m in self.matches_of(a) if b in (m["home_entry_id"], m["away_entry_id"]))
        self.assertEqual(duel["walkover_entry_id"], b)
        self.assertEqual(len(self.back(tid, b)["matches"]), 3)
        self.assertFalse(self.db.execute("SELECT 1 FROM tournament_matches WHERE walkover_entry_id IS NOT NULL").fetchone())

    def test_plays_who_joined_while_away(self):
        tid = self.tournament("league", 4, legs=2)
        gone = store.entries_of(self.db, tid)[0]["id"]
        self.withdraw(tid, gone)
        self.db.execute("INSERT INTO tournament_invites (tournament_id, player_id, invited_by, created_at) "
                        "VALUES (?, ?, ?, ?)", (tid, self.players[8], self.players[0], base.now()))
        new = store.late_join(self.db, self.t(tid), self.players[8], "Novo")
        self.db.commit()
        self.assertEqual(len(self.matches_of(new)), 6)
        self.assertEqual(len(self.back(tid, gone)["matches"]), 8)
        self.assertEqual(len(self.matches_of(new)), 8)
        self.assertEqual(len(self.matches_of(gone)), 8)

    def test_not_after_the_next_stage(self):
        tid = self.tournament("world_cup", 8, groups=2, qualifiers=2, third_place=0)
        gone = store.entries_of(self.db, tid)[0]["id"]
        self.withdraw(tid, gone)
        self.play_stage(tid)
        self.assertIsNone(self.error(tid, gone))  # tabela completa, mas ainda a mesma fase
        store.advance(self.db, self.t(tid))
        self.db.commit()
        self.assertIn("mudou de fase", self.error(tid, gone))
        with self.assertRaises(TournamentError):
            store.return_to_running(self.db, self.t(tid), self.entry(gone))

    def test_substitute_gives_the_spot_back(self):
        for played in (False, True):
            with self.subTest(played=played):
                tid = self.tournament("world_cup", 8, groups=2, qualifiers=2, third_place=0)
                self.play_stage(tid)
                store.advance(self.db, self.t(tid))
                self.db.commit()
                gone = store.group_tables(self.db, store.stages_of(self.db, tid)[0]["id"])[0][1][0]["entry_id"]
                before = self.snapshot(tid)
                substitute = self.withdraw(tid, gone)["substitute"]
                self.assertIsNotNone(substitute)
                if played:
                    stage = store.stages_of(self.db, tid)[-1]["id"]
                    self.play(tid, self.matches_of(substitute, f" AND stage_id = {stage}")[0], 1, 0)
                    self.assertIn("já jogou", self.error(tid, gone))
                    continue
                result = self.back(tid, gone)
                self.assertEqual((result["substitute"], len(result["matches"])), (substitute, 1))
                self.assertEqual(self.snapshot(tid), before)

    def test_knockout_until_the_next_game_is_played(self):
        tid = self.tournament("knockout", 4, ko_legs=2, final_legs=1, third_place=1)
        semi, other = self.db.execute("SELECT * FROM tournament_ties WHERE round = 1 ORDER BY position").fetchall()
        gone = semi["entry_a"]
        for match in store.tie_matches(self.db, other["id"]):
            self.play(tid, match, *((2, 0) if match["home_entry_id"] == other["entry_a"] else (0, 2)))
        ties = self.snapshot(tid)[1]
        result = self.withdraw(tid, gone)
        self.assertEqual(len(result["walkovers"]), 2)
        # A disputa de 3º nasceu com ele: WO também; a final está por jogar.
        third = self.db.execute("SELECT id FROM tournament_ties WHERE is_third_place = 1").fetchone()[0]
        self.assertEqual(store.tie_matches(self.db, third)[0]["walkover_entry_id"], gone)
        final = self.db.execute("SELECT * FROM tournament_ties WHERE round = 2 AND is_third_place = 0").fetchone()
        final_match = store.tie_matches(self.db, final["id"])[0]
        self.assertIsNone(self.error(tid, gone))
        # Final só reportada: já conta como disputada (não some com a volta).
        reports.report(self.db, self.t(tid), final_match["id"],
                       self.entry(final_match["home_entry_id"])["player_id"], (1, 0, None, None))
        self.assertIn("confronto seguinte", self.error(tid, gone))
        self.db.rollback()
        self.assertEqual(len(self.back(tid, gone)["matches"]), 2)
        self.assertEqual(self.snapshot(tid)[1], ties)
        self.assertEqual(store.tie_matches(self.db, third) + store.tie_matches(self.db, final["id"]), [])
        # E o mata-mata segue até o fim.
        self.play_stage(tid)
        store.finish(self.db, self.t(tid))

    def test_waiting_for_the_opponent(self):
        tid = self.tournament("knockout", 4, ko_legs=1, final_legs=1)
        tie = self.db.execute("SELECT * FROM tournament_ties WHERE round = 1 ORDER BY position").fetchone()
        match = store.tie_matches(self.db, tie["id"])[0]
        self.play(tid, match, 2, 0)
        self.withdraw(tid, match["home_entry_id"])
        self.assertEqual(self.back(tid, match["home_entry_id"])["matches"], [])
        self.play_stage(tid)
        self.assertFalse(self.db.execute("SELECT 1 FROM tournament_matches WHERE walkover_entry_id IS NOT NULL").fetchone())


class ReturnWebTest(base.WithdrawWebTest):
    test_give_up_flow = None

    def test_list_and_return(self):
        gone, manager = self.players[1], self.client(self.players[0])
        entry = self.query("SELECT id FROM tournament_entries WHERE player_id = ?", gone)[0][0]
        client = self.client(gone)
        page = client.get("/torneios/copa-wo").get_data(as_text=True)
        self.assertIn("Jogos que você vai perder (2)", page)
        self.assertEqual(page.count('<small class="wo-mark">WO</small>'), 2)
        self.assertIn("<strong>derrota</strong> no seu status", page)
        self.assertNotIn("Voltar ao campeonato", manager.get("/torneios/copa-wo/gerenciar").get_data(as_text=True))
        client.post("/torneios/copa-wo/desistir", data={"csrf_token": CSRF, "confirmar": "DESISTIR", "motivo": REASON})
        page = manager.get("/torneios/copa-wo/gerenciar").get_data(as_text=True)
        self.assertIn("Voltar ao campeonato", page)
        self.assertIn("jog1 volta ao campeonato?", page)
        self.mails()

        url = f"/torneios/copa-wo/inscritos/{entry}/voltar"
        self.assertEqual(client.post(url, data={"csrf_token": CSRF}).status_code, 403)
        self.assertEqual(self.mails(), [])
        self.assertEqual(manager.post(url, data={"csrf_token": CSRF}).status_code, 302)
        self.assertIsNone(self.query("SELECT withdrawn_at FROM tournament_entries WHERE id = ?", entry)[0][0])
        sent = {to: (subject, text) for to, subject, text in self.mails()}
        self.assertEqual(sorted(sent), [f"jog{i}@x.com" for i in range(4)])
        for to in ("jog2@x.com", "jog3@x.com"):
            self.assertIn("jog1 voltou ao campeonato Copa WO", sent[to][0])
            self.assertIn("O resultado por WO não vale mais", sent[to][1])
        self.assertNotIn("WO não vale", sent["jog0@x.com"][1])
        self.assertIn("Você voltou", sent["jog1@x.com"][0])
        self.assertIn('data-dialog="desistir"', client.get("/torneios/copa-wo").get_data(as_text=True))
        manager.post(url, data={"csrf_token": CSRF})  # de novo: nada muda, ninguém é avisado
        self.assertEqual(self.mails(), [])
