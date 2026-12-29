"""Gerenciar > Resultados num formulário só (tournaments.results_batch), o filtro
"Partidas sem placar", o "Empate em jogos restantes" (tournaments.draw_remaining)
e o Ida/Volta único dos Seus jogos pendentes."""
import json
import random
import tempfile
import unittest
from pathlib import Path

from app.db import get_db, init_db, now
from app.tournament import formats, reports, store
from tests.test_tournament_store import add_player, make_app

CSRF = "test-csrf"


class ResultsBatchTest(unittest.TestCase):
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
        self.db.commit()
        self.count = 0

    def tearDown(self):
        self.db.close()
        self.ctx.pop()
        self.temp.cleanup()

    def tournament(self, fmt="league", players=4, **config):
        self.count += 1
        cfg = formats.normalize(fmt, {k: str(v) for k, v in config.items()})
        tid = self.db.execute(
            "INSERT INTO tournaments (slug, name, game_title_id, organizer_id, format, status, max_players, "
            "settings_json, created_at, updated_at) VALUES (?, 'T', ?, ?, ?, 'registration', ?, ?, ?, ?)",
            (f"t{self.count}", self.game, self.players[0], fmt, players, json.dumps(cfg), now(), now())).lastrowid
        for i, pid in enumerate(self.players[:players]):
            store.enroll(self.db, self.t(tid), pid, f"Time {i}")
        store.start(self.db, self.t(tid), random.Random(2))
        self.db.commit()
        return tid

    def t(self, tid):
        return store.get_tournament(self.db, tid)

    def client(self, player=None):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["csrf_token"] = CSRF
            if player:
                session["player_id"] = player
        return client

    def matches(self, tid):
        """Os jogos da fase atual, na ordem da fase."""
        stage = store.stages_of(self.db, tid)[-1]
        return self.db.execute("SELECT * FROM tournament_matches WHERE stage_id = ? ORDER BY round, leg, id",
                               (stage["id"],)).fetchall()

    def match(self, match_id):
        return self.db.execute("SELECT * FROM tournament_matches WHERE id = ?", (match_id,)).fetchone()

    def logs(self, match_id):
        return self.db.execute("SELECT COUNT(*) FROM match_reports WHERE match_id = ?", (match_id,)).fetchone()[0]

    def post_batch(self, tid, fields, client=None):
        """Salvar placares com todos os jogos da fase (como a página manda) e os campos dados."""
        data = {"csrf_token": CSRF, "jogo": [str(m["id"]) for m in self.matches(tid)], **fields}
        return (client or self.client(self.players[0])).post(f"/torneios/{self.t(tid)['slug']}/resultados", data=data)

    def test_manage_has_one_form_for_every_game(self):
        tid = self.tournament(legs=2)  # 4 jogadores, turno e returno: 12 jogos
        ms = self.matches(tid)
        store.record_result(self.db, self.t(tid), ms[0]["id"], 1, 1)
        home = self.db.execute("SELECT player_id FROM tournament_entries WHERE id = ?",
                               (ms[1]["home_entry_id"],)).fetchone()[0]
        reports.report(self.db, self.t(tid), ms[1]["id"], home, (2, 1, None, None))
        self.db.commit()
        page = self.client(self.players[0]).get("/torneios/t1/gerenciar").get_data(as_text=True)
        form = page[page.index('id="placares"'):page.index('id="apagar-jogo"')]
        self.assertEqual(page.count('id="placares"'), 1)
        self.assertEqual(form.count('<input type="hidden" name="jogo" value="'), 12)
        self.assertEqual(form.count("data-batch-save>Salvar placares</button>"), 1)
        self.assertNotIn('value="salvar"', page)  # sem o Salvar / Corrigir de cada jogo
        self.assertNotIn("Corrigir</button>", page)
        for m in ms:
            self.assertIn(f'name="home_goals_{m["id"]}"', form)
            self.assertIn(f'name="away_goals_{m["id"]}"', form)
        # O confirmado vem preenchido; o reportado só no fundo do campo (não é confirmado sem querer).
        self.assertIn(f'name="home_goals_{ms[0]["id"]}" min="0" max="99" value="1"', form)
        self.assertIn(f'name="home_goals_{ms[1]["id"]}" min="0" max="99" placeholder="2"', form)
        self.assertNotIn(f'name="home_goals_{ms[1]["id"]}" min="0" max="99" value=', form)
        # Apagar / Liberar novo reporte: só aquele jogo, pelo formulário à parte.
        self.assertIn(f'<button form="apagar-jogo" formaction="/torneios/t1/partidas/{ms[0]["id"]}" name="acao" '
                      'value="apagar" class="secondary btn-left">Apagar</button>', form)
        self.assertIn(f'formaction="/torneios/t1/partidas/{ms[1]["id"]}" name="acao" value="apagar" '
                      'class="secondary btn-left" title="Descarta o placar enviado', form)
        # Filtro "Partidas sem placar": as linhas marcam quem ainda não tem resultado confirmado.
        self.assertIn("data-result-filter-open", page)
        self.assertIn("Partidas sem placar", page)
        self.assertIn(f'id="jogo-{ms[0]["id"]}" data-entries="{ms[0]["home_entry_id"]} {ms[0]["away_entry_id"]}" '
                      'data-open="0"', form)
        self.assertIn(f'id="jogo-{ms[1]["id"]}" data-entries="{ms[1]["home_entry_id"]} {ms[1]["away_entry_id"]}" '
                      'data-open="1"', form)
        self.assertIn("js/result-batch.js", page)
        # O Apagar continua indo para o resultado do jogo.
        response = self.client(self.players[0]).post(f"/torneios/t1/partidas/{ms[0]['id']}",
                                                     data={"csrf_token": CSRF, "acao": "apagar"})
        self.assertTrue(response.headers["Location"].endswith(f"/torneios/t1/gerenciar#jogo-{ms[0]['id']}"))
        self.assertEqual(self.match(ms[0]["id"])["status"], "scheduled")

    def test_batch_saves_every_filled_game_at_once(self):
        tid = self.tournament(legs=2)
        ms = self.matches(tid)
        store.record_result(self.db, self.t(tid), ms[0]["id"], 1, 1)
        self.db.commit()
        before = self.logs(ms[0]["id"])
        other = self.tournament(players=2, legs=1)
        foreign = self.matches(other)[0]["id"]
        organizer = self.client(self.players[0])  # o mesmo cliente: os avisos ficam na sessão dele
        response = self.post_batch(tid, {
            f"home_goals_{ms[0]['id']}": "1", f"away_goals_{ms[0]['id']}": "1",  # igual: fica como está
            f"home_goals_{ms[1]['id']}": "2", f"away_goals_{ms[1]['id']}": "0",
            f"home_goals_{ms[2]['id']}": "3", f"away_goals_{ms[2]['id']}": "3",
            f"home_goals_{ms[3]['id']}": "", f"away_goals_{ms[3]['id']}": "",  # em branco
            f"home_goals_{ms[4]['id']}": "1", f"away_goals_{ms[4]['id']}": "",  # só um lado
            f"home_goals_{ms[5]['id']}": "-1", f"away_goals_{ms[5]['id']}": "0",  # recusado pelo store
            f"home_goals_{ms[11]['id']}": "0", f"away_goals_{ms[11]['id']}": "4",  # a volta, junto
            # Jogo de outro campeonato no formulário: ignorado.
            "jogo": [str(m["id"]) for m in ms] + [str(foreign)], f"home_goals_{foreign}": "5",
            f"away_goals_{foreign}": "0"}, organizer)
        self.assertTrue(response.headers["Location"].endswith("/torneios/t1/gerenciar#resultados"))
        score = lambda m: (self.match(m["id"])["status"], self.match(m["id"])["home_goals"], self.match(m["id"])["away_goals"])
        self.assertEqual(score(ms[0]), ("confirmed", 1, 1))
        self.assertEqual(self.logs(ms[0]["id"]), before)  # sem novo registro no histórico
        self.assertEqual(score(ms[1]), ("confirmed", 2, 0))
        self.assertEqual(score(ms[2]), ("confirmed", 3, 3))
        self.assertEqual(score(ms[11]), ("confirmed", 0, 4))
        for m in (ms[3], ms[4], ms[5]):
            self.assertEqual(self.match(m["id"])["status"], "scheduled")
        self.assertEqual(self.match(foreign)["status"], "scheduled")
        page = organizer.get("/torneios/t1/gerenciar").get_data(as_text=True)
        self.assertIn("3 placares salvos.", page)
        self.assertIn("Não foram salvos: ", page)
        self.assertIn("informe os dois lados do placar.", page)
        self.assertIn("Placar inválido.", page)
        # Corrigir: o placar novo no lugar do antigo; nada alterado = aviso.
        self.post_batch(tid, {f"home_goals_{ms[1]['id']}": "0", f"away_goals_{ms[1]['id']}": "2"})
        self.assertEqual(score(ms[1]), ("confirmed", 0, 2))
        self.post_batch(tid, {f"home_goals_{ms[1]['id']}": "0", f"away_goals_{ms[1]['id']}": "2"}, organizer)
        page = organizer.get("/torneios/t1/gerenciar").get_data(as_text=True)
        self.assertIn("Nenhum placar foi alterado.", page)
        # Só quem gerencia.
        self.assertEqual(self.client(self.players[1]).post("/torneios/t1/resultados", data={
            "csrf_token": CSRF, "jogo": str(ms[3]["id"]), f"home_goals_{ms[3]['id']}": "1",
            f"away_goals_{ms[3]['id']}": "0"}).status_code, 403)

    def test_batch_knockout_with_both_legs_and_the_penalty_decider(self):
        tid = self.tournament("knockout", players=2, ko_legs=2, final_legs=2, ko_tiebreak=1)
        ida, volta = self.matches(tid)
        self.post_batch(tid, {f"home_goals_{ida['id']}": "1", f"away_goals_{ida['id']}": "0",
                              f"home_goals_{volta['id']}": "1", f"away_goals_{volta['id']}": "0"})  # 1 x 1 no agregado
        decider = self.db.execute("SELECT * FROM tournament_matches WHERE decider = 'pk'").fetchone()
        self.assertIsNotNone(decider)
        page = self.client(self.players[0]).get(f"/torneios/t{self.count}/gerenciar").get_data(as_text=True)
        self.assertIn(f'<input type="hidden" name="home_goals_{decider["id"]}" value="0">', page)
        self.assertIn(f'name="home_pens_{decider["id"]}" min="0" max="99" aria-label', page)  # sem required
        self.assertNotIn("Empate em jogos restantes", page)  # no mata-mata, não
        self.assertNotIn("Encerrar campeonato", page)
        # O desempate em branco fica como está; com os pênaltis, decide o confronto.
        self.post_batch(tid, {})
        self.assertEqual(self.match(decider["id"])["status"], "scheduled")
        self.post_batch(tid, {f"home_goals_{decider['id']}": "0", f"away_goals_{decider['id']}": "0",
                              f"home_pens_{decider['id']}": "5", f"away_pens_{decider['id']}": "4"})
        self.assertEqual(self.match(decider["id"])["status"], "confirmed")
        self.assertIsNotNone(self.db.execute("SELECT winner_entry_id FROM tournament_ties").fetchone()[0])
        page = self.client(self.players[0]).get(f"/torneios/t{self.count}/gerenciar").get_data(as_text=True)
        self.assertIn("Encerrar campeonato e pagar o prêmio", page)
        # Empate em jogos restantes fora da fase de tabela: recusado.
        self.client(self.players[0]).post(f"/torneios/t{self.count}/empate-restantes", data={"csrf_token": CSRF})
        self.assertEqual(self.t(tid)["status"], "running")

    def test_draw_remaining_closes_the_league_and_builds_the_knockout(self):
        tid = self.tournament("league_knockout", players=4, legs=1, playoff_qualifiers=2)
        ms = self.matches(tid)
        self.assertEqual(len(ms), 6)
        store.record_result(self.db, self.t(tid), ms[0]["id"], 2, 1)
        self.db.commit()
        organizer = self.client(self.players[0])
        page = organizer.get("/torneios/t1/gerenciar").get_data(as_text=True)
        self.assertIn("Empate em jogos restantes (5)</button>", page)
        self.assertNotIn("Gerar próxima fase (mata-mata)</button>", page)  # só com todos os jogos com placar
        dialog = page[page.index('id="empate-restantes"'):page.index("</dialog>", page.index('id="empate-restantes"'))]
        self.assertEqual(dialog.count('<input type="hidden" name="jogo" value="'), 5)
        self.assertNotIn(f'name="jogo" value="{ms[0]["id"]}"', dialog)
        self.assertIn("Confirmar e gerar o mata-mata", dialog)
        # A lista mudou (falta um jogo no formulário): nada é gravado.
        rest = [str(m["id"]) for m in ms[1:]]
        organizer.post("/torneios/t1/empate-restantes", data={"csrf_token": CSRF, "jogo": rest[:-1]})
        self.assertEqual([self.match(m["id"])["status"] for m in ms[1:]], ["scheduled"] * 5)
        self.assertEqual(len(store.stages_of(self.db, tid)), 1)
        # Confirmado: 0 x 0 nos 5, a fase encerrada e o mata-mata gerado.
        response = organizer.post("/torneios/t1/empate-restantes", data={"csrf_token": CSRF, "jogo": rest})
        self.assertTrue(response.headers["Location"].endswith("/torneios/t1/gerenciar"))
        for m in ms[1:]:
            row = self.match(m["id"])
            self.assertEqual((row["status"], row["home_goals"], row["away_goals"]), ("confirmed", 0, 0))
        self.assertEqual((self.match(ms[0]["id"])["home_goals"], self.match(ms[0]["id"])["away_goals"]), (2, 1))
        stages = store.stages_of(self.db, tid)
        self.assertEqual([s["kind"] for s in stages], ["league", "knockout"])
        self.assertEqual(stages[0]["status"], "done")
        comment = self.db.execute("SELECT comment FROM match_reports WHERE match_id = ? ORDER BY id DESC",
                                  (ms[1]["id"],)).fetchone()[0]
        self.assertEqual(comment, "Empate em jogos restantes, definido no Gerenciar.")
        page = organizer.get("/torneios/t1/gerenciar").get_data(as_text=True)
        self.assertIn("5 jogos empatados em 0 x 0. Próxima fase gerada.", page)

    def test_draw_remaining_in_the_last_stage_finishes_the_tournament(self):
        tid = self.tournament(players=3, legs=1)
        ms = self.matches(tid)
        home = self.db.execute("SELECT player_id FROM tournament_entries WHERE id = ?",
                               (ms[0]["home_entry_id"],)).fetchone()[0]
        reports.report(self.db, self.t(tid), ms[0]["id"], home, (2, 1, None, None))
        self.db.commit()
        organizer = self.client(self.players[0])
        page = organizer.get("/torneios/t1/gerenciar").get_data(as_text=True)
        self.assertIn("Empate em jogos restantes (3)</button>", page)
        self.assertIn("Tinha um placar reportado (2 x 1), que é descartado.", page)
        self.assertIn("Confirmar e encerrar o campeonato", page)
        response = organizer.post("/torneios/t1/empate-restantes",
                                  data={"csrf_token": CSRF, "jogo": [str(m["id"]) for m in ms]})
        self.assertTrue(response.headers["Location"].endswith("/torneios/t1?aba=geral"))
        self.assertEqual(self.t(tid)["status"], "finished")
        self.assertEqual([(self.match(m["id"])["home_goals"], self.match(m["id"])["away_goals"]) for m in ms],
                         [(0, 0)] * 3)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM tournament_entries WHERE tournament_id = ? AND "
                                         "final_position IS NOT NULL", (tid,)).fetchone()[0], 3)

    def test_pending_games_have_one_leg_toggle_for_every_card(self):
        tid = self.tournament(legs=2)
        me = self.players[1]

        def pending():
            page = self.client(me).get("/torneios/t1").get_data(as_text=True)
            start = page.index("<h2>Seus jogos pendentes</h2>")
            return page[start:page.index("</section>", start)]
        part = pending()
        self.assertEqual(part.count("data-leg-all"), 1)
        self.assertIn('<button type="button" data-leg="0" aria-pressed="true">Ida</button>', part)
        self.assertEqual(part.count('class="leg-toggle'), 1)  # só o de cima, nenhum nos cards
        self.assertEqual(part.count('<div class="leg-box">'), 3)  # os 3 adversários, ida e volta
        self.assertNotIn("tie-flip flipped", part)
        self.assertLess(part.index("talk-legend"), part.index("data-leg-all"))  # embaixo da legenda
        # Com as idas confirmadas, todos os cards (e o botão) abrem na volta.
        entry = store.entry_of(self.db, tid, me)["id"]
        for m in self.matches(tid):
            if entry in (m["home_entry_id"], m["away_entry_id"]) and m["round"] <= 3:
                store.record_result(self.db, self.t(tid), m["id"], 1, 0)
        self.db.commit()
        part = pending()
        self.assertIn('<button type="button" data-leg="1" aria-pressed="true">Volta</button>', part)
        self.assertEqual(part.count("tie-flip flipped"), 3)


if __name__ == "__main__":
    unittest.main()
