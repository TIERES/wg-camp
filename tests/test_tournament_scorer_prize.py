"""Premiação para artilheiro e assistência (tournaments.scorer_prize): o W$ dos
jogos vira o bônus do campeonato (store._pay_match -> tournament_matches.bonus_cents)
e, no fim, metade vai para o artilheiro e metade para o líder de assistências
(store.pay_scorer_prize), com a sobra da divisão para quem foi mais longe."""
import json
import random
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.db import get_db, init_db, now, set_setting
from app.tournament import formats, store
from tests.test_tournament_store import add_player, make_app


def board(scorers=(), assists=()):
    """O que live.tournament_scorers devolve, só com o que a premiação usa:
    (jogador do jogo, inscrição, gols/assistências)."""
    return {"scorers": [{"name": n, "entry_id": e, "goals": g, "assists": 0} for n, e, g in scorers],
            "assists": [{"name": n, "entry_id": e, "goals": 0, "assists": a} for n, e, a in assists]}


class ScorerPrizeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = make_app(Path(self.temp.name))
        self.ctx = self.app.app_context()
        self.ctx.push()
        init_db()
        self.db = get_db()
        set_setting("torneios_vitoria", "25")
        set_setting("torneios_empate", "5")
        set_setting("torneios_derrota", "-10")
        self.game = self.db.execute("INSERT INTO game_titles (name, created_at, updated_at) VALUES ('WE 2002', ?, ?)",
                                    (now(), now())).lastrowid
        self.players = [add_player(self.db, f"p{i}") for i in range(4)]
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.ctx.pop()
        self.temp.cleanup()

    def league(self, players=4, scorer_prize=1):
        cfg = formats.normalize("league", {"legs": "1"})
        tid = self.db.execute(
            "INSERT INTO tournaments (slug, name, game_title_id, organizer_id, format, status, max_players, "
            "entry_fee_cents, settings_json, scorer_prize, created_at, updated_at) "
            "VALUES (?, 'Liga', ?, ?, 'league', 'registration', ?, 0, ?, ?, ?, ?)",
            (f"liga-{scorer_prize}-{players}", self.game, self.players[0], players, json.dumps(cfg), scorer_prize,
             now(), now())).lastrowid
        for pid in self.players[:players]:
            store.enroll(self.db, store.get_tournament(self.db, tid), pid, f"Time {pid}")
        store.start(self.db, store.get_tournament(self.db, tid), random.Random(3))
        self.db.commit()
        self.tid = tid
        return tid

    def t(self):
        return store.get_tournament(self.db, self.tid)

    def matches(self):
        return self.db.execute("SELECT m.* FROM tournament_matches m JOIN tournament_stages s ON s.id = m.stage_id "
                               "WHERE s.tournament_id = ? ORDER BY m.round, m.id", (self.tid,)).fetchall()

    def entry(self, player):
        return self.db.execute("SELECT id FROM tournament_entries WHERE tournament_id = ? AND player_id = ?",
                               (self.tid, player)).fetchone()[0]

    def player_of(self, entry_id):
        return self.db.execute("SELECT player_id FROM tournament_entries WHERE id = ?", (entry_id,)).fetchone()[0]

    def balance(self, player):
        return self.db.execute("SELECT wallet_cents FROM players WHERE id = ?", (player,)).fetchone()[0]

    def record(self, match, home, away):
        store.record_result(self.db, self.t(), match["id"], home, away)
        self.db.commit()

    def play_all(self, score_of):
        for match in self.matches():
            self.record(match, *score_of(match))

    def prizes(self):
        return {(row["player_id"], row["note"].split(" - ")[0]): row["amount_cents"] for row in self.db.execute(
            "SELECT * FROM wallet_entries WHERE tournament_id = ? AND kind = 'premio'", (self.tid,))}

    def assert_money_conserved(self):
        balance = self.db.execute("SELECT SUM(wallet_cents) FROM players").fetchone()[0]
        ledger = self.db.execute("SELECT SUM(amount_cents) FROM wallet_entries").fetchone()[0]
        self.assertEqual(balance, ledger)

    # --- o W$ dos jogos vira o bônus ---------------------------------------------

    def test_match_money_goes_to_the_bonus(self):
        self.league()
        win, draw = self.matches()[:2]
        before = {p: self.balance(p) for p in self.players}
        self.record(win, 2, 0)
        home, away = self.player_of(win["home_entry_id"]), self.player_of(win["away_entry_id"])
        self.assertEqual(self.balance(home), before[home])        # a vitória não é paga ao jogador
        self.assertEqual(self.balance(away), before[away] - 10)   # o débito da derrota sai do perdedor
        self.assertEqual(store.scorer_bonus(self.db, self.tid), 25 + 10)
        self.record(draw, 1, 1)
        self.assertEqual(store.scorer_bonus(self.db, self.tid), 35 + 5 + 5)
        # Correção do placar: o débito volta ao perdedor de antes e o bônus é refeito.
        self.record(win, 0, 3)
        self.assertEqual(self.balance(away), before[away])
        self.assertEqual(self.balance(home), before[home] - 10)
        self.assertEqual(store.scorer_bonus(self.db, self.tid), 35 + 10)
        self.assert_money_conserved()

    def test_without_the_option_the_match_money_is_paid_as_before(self):
        self.league(scorer_prize=0)
        win = self.matches()[0]
        home = self.player_of(win["home_entry_id"])
        before = self.balance(home)
        self.record(win, 2, 0)
        self.assertEqual(self.balance(home), before + 25)
        self.assertEqual(store.scorer_bonus(self.db, self.tid), 0)

    def test_loss_debit_only_until_zero_goes_to_the_bonus(self):
        self.league()
        match = self.matches()[0]
        loser = self.player_of(match["away_entry_id"])
        self.db.execute("UPDATE players SET wallet_cents = 4, wallet_started_at = ? WHERE id = ?", (now(), loser))
        self.db.commit()
        self.record(match, 1, 0)
        self.assertEqual(self.balance(loser), 0)
        self.assertEqual(store.scorer_bonus(self.db, self.tid), 25 + 4)

    # --- o pagamento no fim --------------------------------------------------------

    def test_half_to_the_top_scorer_half_to_the_top_assist(self):
        self.league()
        self.play_all(lambda m: (1, 1))  # 6 empates: 6 x (5 + 5) = W$ 0,60
        a, b = self.entry(self.players[1]), self.entry(self.players[2])
        with mock.patch("app.live.tournament_scorers",
                        return_value=board(scorers=[("Ronaldo", a, 5), ("Rivaldo", b, 3)],
                                           assists=[("Cafu", b, 4), ("Ronaldo", a, 2)])):
            store.finish(self.db, self.t())
        self.db.commit()
        self.assertEqual(store.scorer_bonus(self.db, self.tid), 60)
        prizes = self.prizes()
        self.assertEqual(prizes[(self.players[1], "Artilheiro")], 30)
        self.assertEqual(prizes[(self.players[2], "Líder de assistências")], 30)
        self.assertEqual(self.db.execute("SELECT status FROM tournaments WHERE id = ?", (self.tid,)).fetchone()[0],
                         "finished")
        self.assert_money_conserved()

    def test_tie_splits_equally_and_the_rest_goes_to_who_went_further(self):
        self.league()
        # p0 ganha tudo, p1 só perde para p0... a classificação decide a sobra.
        order = {p: i for i, p in enumerate(self.players)}

        def score(match):
            home, away = order[self.player_of(match["home_entry_id"])], order[self.player_of(match["away_entry_id"])]
            return (1, 0) if home < away else (0, 1)
        self.play_all(score)  # 6 jogos: 6 x (25 + 10) = 210
        bonus = store.scorer_bonus(self.db, self.tid)
        self.assertEqual(bonus, 210)
        e = [self.entry(p) for p in self.players]
        # Artilharia: p3 e p1 empatados (105 / 2 = 52 + sobra 1 para p1, mais à frente);
        # assistências: p2, p3 e p0 empatados (105 / 3 = 35, sem sobra).
        scorers = board(scorers=[("A", e[3], 4), ("B", e[1], 4), ("C", e[0], 1)],
                        assists=[("D", e[2], 2), ("E", e[3], 2), ("F", e[0], 2)])
        with mock.patch("app.live.tournament_scorers", return_value=scorers):
            store.finish(self.db, self.t())
        self.db.commit()
        prizes = self.prizes()
        self.assertEqual(prizes[(self.players[1], "Artilheiro")], 53)
        self.assertEqual(prizes[(self.players[3], "Artilheiro")], 52)
        for p in (self.players[0], self.players[2], self.players[3]):
            self.assertEqual(prizes[(p, "Líder de assistências")], 35)
        self.assert_money_conserved()

    def test_two_game_players_of_the_same_entry_count_once(self):
        self.league(players=2)
        self.play_all(lambda m: (1, 1))  # 1 empate: W$ 0,10
        a, b = self.entry(self.players[0]), self.entry(self.players[1])
        with mock.patch("app.live.tournament_scorers",
                        return_value=board(scorers=[("X", a, 2), ("Y", a, 2), ("Z", b, 2)])):
            plan = store.scorer_prize_plan(self.db, self.t())
        self.assertEqual(sorted(amount for _, amount in plan["scorers"]), [2, 3])  # 5 entre 2 inscritos
        self.assertEqual(plan["assists"], [])  # sem assistências lidas: essa metade não é paga
        self.assertEqual(plan["goals"], 2)

    def test_withdrawn_and_unread_entries_are_out(self):
        self.league()
        self.play_all(lambda m: (1, 1))
        e = [self.entry(p) for p in self.players]
        self.db.execute("UPDATE tournament_entries SET withdrawn_at = ? WHERE id = ?", (now(), e[0]))
        with mock.patch("app.live.tournament_scorers",
                        return_value=board(scorers=[("W", e[0], 9), ("Q", None, 9), ("V", e[2], 3)])):
            plan = store.scorer_prize_plan(self.db, self.t())
        self.assertEqual([entry for entry, _ in plan["scorers"]], [e[2]])

    def test_page_shows_the_bonus(self):
        self.league()
        self.play_all(lambda m: (1, 1))
        slug = self.t()["slug"]
        a = self.entry(self.players[1])
        with mock.patch("app.live.tournament_scorers", return_value=dict(
                board(scorers=[("Ronaldo", a, 5)]), games=6, pending_games=0)):
            html = self.app.test_client().get(f"/torneios/{slug}?aba=geral").get_data(as_text=True)
        self.assertIn("Artilheiro e assistência", html)
        self.assertIn("acumulados nos jogos", html)


class ScorerPrizeFormTest(unittest.TestCase):
    """O flag no cadastro (Premiação), na edição antes do início e no resumo das alterações."""

    def setUp(self):
        from tests.test_wallet_debit import WalletDebitTest
        self.base = WalletDebitTest
        WalletDebitTest.setUp(self)

    tearDown = lambda self: self.temp.cleanup()

    def client(self, player=None, admin=False):
        return self.base.client(self, player, admin)

    def query(self, sql, *args):
        return self.base.query(self, sql, *args)

    def create(self, **extra):
        data = {"csrf_token": "test-csrf", "name": "Copa Artilheiro", "starts_on": "2026-12-01", "rules": "Regras",
                "game_title_id": self.game, "format": "knockout", "max_players": "2", "entry_fee": "0",
                "ko_legs": "1", "final_legs": "1"}
        data.update(extra)
        self.client(self.players[0]).post("/torneios/novo", data=data)
        return self.query("SELECT * FROM tournaments WHERE name = 'Copa Artilheiro'")[0]

    def test_flag_is_saved_and_edited(self):
        t = self.create(scorer_prize="on")
        self.assertEqual(t["scorer_prize"], 1)
        owner = self.client(self.players[0])
        page = owner.get(f"/torneios/{t['slug']}/gerenciar").get_data(as_text=True)
        self.assertRegex(page, r'name="scorer_prize"[^>]*checked')
        self.assertIn("Premiação para artilheiro e assistência", page)
        with self.app.app_context():
            from app.tournament import changes
            row = store.get_tournament(get_db(), t["id"])
            current = changes.current_values(get_db(), row)
            new = dict(current, scorer_prize=0)
            items = changes._values_diff(get_db(), current, new)
        self.assertEqual([(i["label"], i["before"], i["after"]) for i in items],
                         [("Premiação para artilheiro e assistência", "Sim", "Não")])

    def test_default_off(self):
        self.assertEqual(self.create()["scorer_prize"], 0)

    def test_off_with_a_different_team_each_round(self):
        """Só com time fixo: no "um time diferente a cada rodada" a opção é desligada
        (o servidor ignora a caixa) e a página já a mostra travada."""
        t = self.create(scorer_prize="on", team_mode="round")
        self.assertEqual((t["team_mode"], t["scorer_prize"]), ("round", 0))
        page = self.client(self.players[0]).get(f"/torneios/{t['slug']}/gerenciar").get_data(as_text=True)
        box = page.split('name="scorer_prize"')[1].split(">")[0]
        self.assertIn("disabled", box)
        self.assertNotIn("checked", box)


if __name__ == "__main__":
    unittest.main()
