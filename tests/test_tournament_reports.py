import re
import json
import random
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.db import get_db, init_db, now
from app.tournament import formats, reports, store
from app.tournament.store import TournamentError
from app.wallet import balance
from tests.test_tournament_store import add_player, make_app

CSRF = "test-csrf"


class ReportsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = make_app(Path(self.temp.name))
        self.ctx = self.app.app_context()
        self.ctx.push()
        init_db()
        self.db = get_db()
        self.game = self.db.execute("INSERT INTO game_titles (name, created_at, updated_at) VALUES ('WE', ?, ?)",
                                    (now(), now())).lastrowid
        self.players = [add_player(self.db, f"p{i}") for i in range(5)]
        self.db.execute("INSERT INTO users (username, password_hash, created_at, updated_at) VALUES ('adm', 'x', ?, ?)",
                        (now(), now()))
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.ctx.pop()
        self.temp.cleanup()

    def tournament(self, fmt="league", players=2, organizer=0, **config):
        cfg = formats.normalize(fmt, {k: str(v) for k, v in config.items()})
        tid = self.db.execute(
            "INSERT INTO tournaments (slug, name, game_title_id, organizer_id, format, status, max_players, "
            "settings_json, created_at, updated_at) VALUES (?, 'T', ?, ?, ?, 'registration', ?, ?, ?, ?)",
            (f"t-{random.random()}", self.game, self.players[organizer], fmt, players, json.dumps(cfg), now(),
             now())).lastrowid
        for i, pid in enumerate(self.players[:players]):
            store.enroll(self.db, self.t(tid), pid, f"Time {i}")
        store.start(self.db, self.t(tid), random.Random(2))
        self.db.commit()
        return tid

    def t(self, tid):
        return store.get_tournament(self.db, tid)

    def sides(self, match_id):
        m = self.db.execute("SELECT * FROM tournament_matches WHERE id = ?", (match_id,)).fetchone()
        player = lambda entry: self.db.execute("SELECT player_id FROM tournament_entries WHERE id = ?",
                                               (entry,)).fetchone()[0]
        return m, player(m["home_entry_id"]), player(m["away_entry_id"])

    def status(self, match_id):
        return self.db.execute("SELECT status FROM tournament_matches WHERE id = ?", (match_id,)).fetchone()[0]

    def test_report_then_confirm_pays_and_counts(self):
        tid = self.tournament(legs=1)
        m, home, away = self.sides(self.db.execute("SELECT id FROM tournament_matches").fetchone()[0])
        with self.assertRaises(TournamentError):
            reports.report(self.db, self.t(tid), m["id"], self.players[4], (1, 0, None, None))  # não joga
        reports.report(self.db, self.t(tid), m["id"], home, (2, 1, None, None), "jogão")
        self.db.commit()
        self.assertEqual(self.status(m["id"]), "reported")
        self.assertEqual(balance(self.db, home), 100000)  # nada pago antes de confirmar
        table = store.group_tables(self.db, store.stages_of(self.db, tid)[0]["id"])[0][1]
        self.assertEqual(sum(row["played"] for row in table), 0)
        with self.assertRaises(TournamentError):
            reports.confirm(self.db, self.t(tid), m["id"], home)  # quem reportou não confirma
        with self.assertRaises(TournamentError):
            reports.report(self.db, self.t(tid), m["id"], away, (0, 0, None, None))  # adversário não reporta por cima
        with self.assertRaises(TournamentError):
            reports.report(self.db, self.t(tid), m["id"], home, (3, 1, None, None))  # quem reportou não muda
        # O organizador libera um novo reporte (descarta o enviado).
        reports.clear(self.db, self.t(tid), m["id"], user_id=1)
        self.assertEqual(self.status(m["id"]), "scheduled")
        reports.report(self.db, self.t(tid), m["id"], home, (3, 1, None, None))
        reports.confirm(self.db, self.t(tid), m["id"], away)
        self.db.commit()
        m2 = self.db.execute("SELECT * FROM tournament_matches WHERE id = ?", (m["id"],)).fetchone()
        self.assertEqual((m2["status"], m2["home_goals"], m2["away_goals"]), ("confirmed", 3, 1))
        self.assertEqual(balance(self.db, home), 100050)
        self.assertEqual([h["action"] for h in reports.history(self.db, m["id"])],
                         ["report", "clear", "report", "confirm"])
        with self.assertRaises(TournamentError):
            reports.report(self.db, self.t(tid), m["id"], home, (0, 0, None, None))

    def test_dispute_and_resolve(self):
        tid = self.tournament(legs=1)
        m, home, away = self.sides(self.db.execute("SELECT id FROM tournament_matches").fetchone()[0])
        reports.report(self.db, self.t(tid), m["id"], away, (0, 3, None, None))
        with self.assertRaises(TournamentError):
            reports.dispute(self.db, self.t(tid), m["id"], home, "")  # precisa de motivo
        reports.dispute(self.db, self.t(tid), m["id"], home, "Foi 1 x 1, ele saiu antes", (1, 1, None, None))
        self.assertEqual(self.status(m["id"]), "disputed")
        with self.assertRaises(TournamentError):
            reports.report(self.db, self.t(tid), m["id"], away, (0, 3, None, None))
        reports.resolve(self.db, self.t(tid), m["id"], (1, 1, None, None), user_id=1, comment="Visto no replay")
        self.db.commit()
        self.assertEqual(self.status(m["id"]), "confirmed")
        actions = [h["action"] for h in reports.history(self.db, m["id"])]
        self.assertEqual(actions, ["report", "dispute", "resolve"])
        reports.clear(self.db, self.t(tid), m["id"], user_id=1)
        self.assertEqual(self.status(m["id"]), "scheduled")
        self.assertEqual(balance(self.db, home), 100000)

    def test_auto_confirm_after_deadline(self):
        tid = self.tournament(legs=1)
        m, home, away = self.sides(self.db.execute("SELECT id FROM tournament_matches").fetchone()[0])
        reports.report(self.db, self.t(tid), m["id"], home, (2, 2, None, None))
        self.db.commit()
        self.assertEqual(reports.auto_confirm(self.db), 0)
        self.assertEqual(reports.auto_confirm(self.db, datetime.now(timezone.utc) + timedelta(hours=25)), 1)
        self.assertEqual(self.status(m["id"]), "confirmed")
        self.assertEqual(reports.history(self.db, m["id"])[-1]["action"], "auto_confirm")
        self.assertEqual(balance(self.db, away), 100025)

    def test_knockout_tie_gets_the_decider_from_the_reported_score(self):
        """Empate no confronto: o desempate nasce já com o placar reportado (os dois
        o jogam logo depois), sem pagar nada nem decidir; sai se o reporte for retirado."""
        tid = self.tournament("knockout", players=2, ko_legs=1, final_legs=1)
        m, home, away = self.sides(self.db.execute("SELECT id FROM tournament_matches").fetchone()[0])
        deciders = lambda: self.db.execute("SELECT * FROM tournament_matches WHERE decider IS NOT NULL").fetchall()
        reports.report(self.db, self.t(tid), m["id"], home, (1, 1, 4, 2))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wallet_entries WHERE kind != 'bonus_inicial'")
                         .fetchone()[0], 0)
        self.assertEqual([(d["decider"], d["status"]) for d in deciders()], [("match", "scheduled")])
        reports.clear(self.db, self.t(tid), m["id"])  # o organizador libera um novo reporte
        self.assertEqual(deciders(), [])
        reports.report(self.db, self.t(tid), m["id"], home, (1, 1, None, None))
        reports.confirm(self.db, self.t(tid), m["id"], away)
        self.assertIsNone(self.db.execute("SELECT winner_entry_id FROM tournament_ties").fetchone()[0])
        (decider,) = deciders()
        reports.report(self.db, self.t(tid), decider["id"], home, (2, 2, 4, 2))
        reports.confirm(self.db, self.t(tid), decider["id"], away)
        self.assertEqual(self.db.execute("SELECT winner_entry_id FROM tournament_ties").fetchone()[0],
                         decider["home_entry_id"])

    def test_auto_confirm_that_no_longer_fits_becomes_dispute(self):
        tid = self.tournament(legs=1)
        m, home, away = self.sides(self.db.execute("SELECT id FROM tournament_matches").fetchone()[0])
        reports.report(self.db, self.t(tid), m["id"], home, (1, 0, None, None))
        self.db.execute("UPDATE tournament_stages SET status = 'done'")
        self.db.commit()
        reports.auto_confirm(self.db, datetime.now(timezone.utc) + timedelta(days=2))
        self.assertEqual(self.status(m["id"]), "disputed")

    def test_disputed_leg_keeps_the_decider_until_the_organizer_decides(self):
        tid = self.tournament("knockout", players=2, ko_legs=1, final_legs=1)
        m, home, away = self.sides(self.db.execute("SELECT id FROM tournament_matches").fetchone()[0])
        reports.report(self.db, self.t(tid), m["id"], home, (1, 1, None, None))
        reports.dispute(self.db, self.t(tid), m["id"], away, "Foi 2 x 1 para mim", (1, 2, None, None))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM tournament_matches WHERE decider IS NOT NULL")
                         .fetchone()[0], 1)
        reports.resolve(self.db, self.t(tid), m["id"], (1, 2, None, None), user_id=1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM tournament_matches WHERE decider IS NOT NULL")
                         .fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT winner_entry_id FROM tournament_ties").fetchone()[0],
                         m["away_entry_id"])

    # --- web --------------------------------------------------------------

    def test_tied_tie_shows_the_decider_everywhere(self):
        """Ida e volta empatada no agregado: o desempate embaixo do confronto na chave,
        num bloco próprio na aba Jogos, o aviso na página da volta (com as opções do
        jogo) e, no modo Pênaltis, só os campos dos pênaltis no reporte."""
        from app import live
        tid = self.tournament("knockout", players=2, ko_legs=2, final_legs=2)
        slug = self.t(tid)["slug"]
        ida, volta = self.db.execute("SELECT * FROM tournament_matches ORDER BY leg").fetchall()
        store.record_result(self.db, self.t(tid), ida["id"], 2, 3)
        store.record_result(self.db, self.t(tid), volta["id"], 2, 3)  # 5 x 5
        self.db.commit()
        decider = self.db.execute("SELECT * FROM tournament_matches WHERE decider IS NOT NULL").fetchone()
        client = self.client()
        table = client.get(f"/torneios/{slug}?aba=tabela").get_data(as_text=True)
        self.assertIn('<div class="tie-note decider-note">Desempate: a jogar</div>', table)
        games = client.get(f"/torneios/{slug}?aba=jogos").get_data(as_text=True)
        self.assertIn("Final · Desempate", games)
        self.assertIn(f'id="jogo-{decider["id"]}"', games)
        page = client.get(f"/torneios/{slug}/jogos/{volta['id']}").get_data(as_text=True)
        self.assertIn("Empate no agregado (5 x 5): decisão por nova partida, com prorrogação e pênaltis - no jogo: "
                      "Prorrogação ON, Gol de ouro OFF, Pênaltis ON.", page)
        self.assertIn(f'href="/torneios/{slug}/jogos/{decider["id"]}">Abrir o desempate</a>', page)
        self.assertIn("jogo de desempate", client.get(f"/torneios/{slug}/jogos/{decider['id']}").get_data(as_text=True))
        # O card do Ao vivo da volta e o do desempate levam o aviso.
        view = live._tie_view(self.db, {"tournament_match_id": volta["id"]}, (["p0"], ["p1"]), (2, 3))
        self.assertIn("Empate no agregado (5 x 5)", view["notice"])
        view = live._tie_view(self.db, {"tournament_match_id": decider["id"]}, (["p0"], ["p1"]), (0, 0))
        self.assertEqual(view["label"], "Mata-mata · Desempate")
        # Desempate decidido: na chave, o placar dele; sem mais aviso de "a jogar".
        store.record_result(self.db, self.t(tid), decider["id"], 1, 1, 4, 3)
        self.db.commit()
        table = client.get(f"/torneios/{slug}?aba=tabela").get_data(as_text=True)
        self.assertIn("Desempate: ", table)
        self.assertIn("(4 x 3 pên.)", table)
        page = client.get(f"/torneios/{slug}/jogos/{volta['id']}").get_data(as_text=True)
        self.assertIn("Empate no agregado (5 x 5): decisão por nova partida, com prorrogação e pênaltis</p>", page)

        # Modo Pênaltis: o jogador só informa os pênaltis.
        tid = self.tournament("knockout", players=2, ko_legs=1, final_legs=1, ko_tiebreak=1)
        slug = self.t(tid)["slug"]
        m, home, away = self.sides(self.db.execute("SELECT m.id FROM tournament_matches m JOIN tournament_stages s "
                                                   "ON s.id = m.stage_id WHERE s.tournament_id = ?", (tid,)).fetchone()[0])
        store.record_result(self.db, self.t(tid), m["id"], 0, 0)
        self.db.commit()
        decider = self.db.execute("SELECT * FROM tournament_matches WHERE tie_id = ? AND decider = 'pk'",
                                  (m["tie_id"],)).fetchone()
        page = self.client(home).get(f"/torneios/{slug}/jogos/{decider['id']}").get_data(as_text=True)
        self.assertIn("desempate por pênaltis", page)
        self.assertIn('class="goals pk-goals"', page)
        self.assertIn("decisão por pênaltis direto - no jogo, a 2ª opção da partida", page)
        self.client(home).post(f"/torneios/{slug}/jogos/{decider['id']}/reportar", data={
            "csrf_token": CSRF, "home_goals": "0", "away_goals": "0", "home_pens": "5", "away_pens": "4"})
        reported = reports.last_report(self.db, decider["id"])
        self.assertEqual((reported["home_pens"], reported["away_pens"]), (5, 4))

    def test_form_has_the_tiebreak_option(self):
        page = self.client(self.players[0]).get("/torneios/novo").get_data(as_text=True)
        self.assertIn('<select name="ko_tiebreak">', page)
        self.assertIn('<option value="2" selected>2 - Decisão por nova partida, com prorrogação e pênaltis (padrão)</option>', page)
        self.assertIn("1 - Decisão por pênaltis direto", page)

    def client(self, player=None, admin=False):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["csrf_token"] = CSRF
            if player:
                session["player_id"] = player
            if admin:
                session["user_id"] = 1
        return client

    def test_web_flow_and_organizer_can_manage_own_game(self):
        tid = self.tournament(legs=1)  # o organizador (p0) joga
        slug = self.t(tid)["slug"]
        m, home, away = self.sides(self.db.execute("SELECT id FROM tournament_matches").fetchone()[0])
        home_client, away_client = self.client(home), self.client(away)
        self.assertIn("Meus jogos".encode(), home_client.get(f"/torneios/{slug}").data)
        self.assertIn("Reportar o placar".encode(), home_client.get(f"/torneios/{slug}/jogos/{m['id']}").data)
        self.assertEqual(self.app.test_client().get(f"/torneios/{slug}/jogos/{m['id']}").status_code, 200)

        # Em Gerenciar, o organizador vê os controles também no próprio jogo.
        organizer = self.client(self.players[0])
        manager_page = organizer.get(f"/torneios/{slug}/gerenciar").data.decode()
        self.assertIn("Selecionar placar</button>", manager_page)
        self.assertNotIn("Seu jogo: reporte na", manager_page)

        home_client.post(f"/torneios/{slug}/jogos/{m['id']}/reportar", data={
            "csrf_token": CSRF, "home_goals": "2", "away_goals": "0", "comment": "fácil"})
        self.assertEqual(self.status(m["id"]), "reported")
        page = away_client.get(f"/torneios/{slug}/jogos/{m['id']}").data.decode()
        self.assertIn("Confirmar este placar", page)
        self.assertIn("fácil", page)
        self.assertIn("Confirmar partida".encode(), away_client.get("/torneios/meus-jogos").data)
        self.assertIn("todo-badge", away_client.get("/torneios/").data.decode())  # badge no nick e em Meus jogos
        away_client.post(f"/torneios/{slug}/jogos/{m['id']}/contestar", data={
            "csrf_token": CSRF, "home_goals": "", "away_goals": "", "comment": "Não foi isso"})
        self.assertEqual(self.status(m["id"]), "disputed")
        self.assertIn("Placares para acompanhar".encode(), self.client(admin=True).get(f"/torneios/{slug}/gerenciar").data)
        organizer.post(f"/torneios/{slug}/partidas/{m['id']}", data={
            "csrf_token": CSRF, "home_goals": "1", "away_goals": "1", "acao": "salvar", "comment": "replay",
            "voltar": "jogo"})
        self.assertEqual(self.status(m["id"]), "confirmed")
        history = self.client().get(f"/torneios/{slug}/jogos/{m['id']}").data.decode()
        self.assertIn("<strong>p0</strong> definiu o resultado: 1 x 1", history)  # o organizador (p0), pelo nick
        self.assertNotIn("adm (administração)", history)
        self.assertNotIn("todo-badge", away_client.get("/torneios/").data.decode())


    def test_confirm_from_my_matches(self):
        tid = self.tournament(legs=1)
        slug = self.t(tid)["slug"]
        m, home, away = self.sides(self.db.execute("SELECT id FROM tournament_matches").fetchone()[0])
        reports.report(self.db, self.t(tid), m["id"], home, (3, 1, None, None))
        self.db.commit()
        home_page = self.client(home).get("/torneios/meus-jogos").get_data(as_text=True)
        self.assertNotIn("Confirmar partida", home_page)  # quem reportou não confirma
        self.assertNotIn("Esperando você", home_page)  # falta o adversário: nada para ele fazer
        away_client = self.client(away)
        page = away_client.get("/torneios/meus-jogos").get_data(as_text=True)
        self.assertIn("Esperando você (1)", page)
        self.assertIn(f'class="my-match mm-confirm" id="jogo-{m["id"]}"', page)
        self.assertIn("Confirmação automática em", page)
        self.assertIn(f"/torneios/{slug}/jogos/{m['id']}/confirmar", page)
        self.assertIn('<section id="historico">', page)  # embaixo, o Histórico de partidas
        reply = away_client.post(f"/torneios/{slug}/jogos/{m['id']}/confirmar",
                                 data={"csrf_token": CSRF, "voltar": "meus-jogos"})
        self.assertTrue(reply.headers["Location"].endswith("/torneios/meus-jogos"))
        self.assertEqual(self.status(m["id"]), "confirmed")
        page = away_client.get("/torneios/meus-jogos").get_data(as_text=True)
        self.assertNotIn("Confirmar partida", page)
        self.assertNotIn("Esperando você", page)

    def test_reporter_accepts_disputed_score(self):
        tid = self.tournament(legs=1)
        m, home, away = self.sides(self.db.execute("SELECT id FROM tournament_matches").fetchone()[0])
        reports.report(self.db, self.t(tid), m["id"], home, (5, 1, None, None))
        reports.dispute(self.db, self.t(tid), m["id"], away, "Usuario cadastrou errado", (4, 1, None, None))
        self.db.commit()
        with self.assertRaises(TournamentError):
            reports.accept_dispute(self.db, self.t(tid), m["id"], away)  # quem contestou não aceita o próprio
        with self.assertRaises(TournamentError):
            reports.accept_dispute(self.db, self.t(tid), m["id"], self.players[4])  # não joga
        reports.accept_dispute(self.db, self.t(tid), m["id"], home)
        self.db.commit()
        m2 = self.db.execute("SELECT * FROM tournament_matches WHERE id = ?", (m["id"],)).fetchone()
        self.assertEqual((m2["status"], m2["home_goals"], m2["away_goals"]), ("confirmed", 4, 1))
        self.assertEqual([h["action"] for h in reports.history(self.db, m["id"])], ["report", "dispute", "confirm"])

    def test_dispute_without_score_stays_with_organizer(self):
        tid = self.tournament(legs=1)
        m, home, away = self.sides(self.db.execute("SELECT id FROM tournament_matches").fetchone()[0])
        reports.report(self.db, self.t(tid), m["id"], home, (2, 0, None, None))
        reports.dispute(self.db, self.t(tid), m["id"], away, "Não jogamos ainda")
        with self.assertRaises(TournamentError):
            reports.accept_dispute(self.db, self.t(tid), m["id"], home)
        self.assertEqual(self.status(m["id"]), "disputed")

if __name__ == "__main__":
    unittest.main()
