import json
import re
from html import unescape as html_unescape
import random
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from app.db import get_db, init_db, now
from app.tournament import formats, friends, stats, store
from tests.test_tournament_store import add_player, make_app


class StatsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = make_app(Path(self.temp.name))
        self.ctx = self.app.app_context()
        self.ctx.push()
        init_db()
        self.db = get_db()
        self.game = self.add_game("WE 2002")
        self.players = [add_player(self.db, f"p{i}") for i in range(4)]
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.ctx.pop()
        self.temp.cleanup()

    def add_game(self, name):
        return self.db.execute("INSERT INTO game_titles (name, created_at, updated_at) VALUES (?, ?, ?)",
                               (name, now(), now())).lastrowid

    def league(self, players, game=None):
        cfg = formats.normalize("league", {"legs": "1"})
        tid = self.db.execute(
            "INSERT INTO tournaments (slug, name, game_title_id, organizer_id, format, status, max_players, "
            "settings_json, created_at, updated_at) VALUES (?, 'Liga', ?, ?, 'league', 'registration', ?, ?, ?, ?)",
            (f"liga-{random.random()}", game or self.game, players[0], len(players), json.dumps(cfg), now(),
             now())).lastrowid
        for i, pid in enumerate(players):
            store.enroll(self.db, store.get_tournament(self.db, tid), pid, f"Time {i}")
        store.start(self.db, store.get_tournament(self.db, tid), random.Random(1))
        self.db.commit()
        return tid

    def befriend(self, a, b):
        friends.request(self.db, a, b)
        friends.respond(self.db, b, a, True)
        self.db.commit()

    def play(self, tid, a, b, goals_a, goals_b):
        """Placar do jogo entre os jogadores a e b, seja quem for o mandante."""
        match = self.db.execute(
            "SELECT m.id, he.player_id AS home FROM tournament_matches m "
            "JOIN tournament_stages s ON s.id = m.stage_id JOIN tournament_entries he ON he.id = m.home_entry_id "
            "JOIN tournament_entries ae ON ae.id = m.away_entry_id WHERE s.tournament_id = ? "
            "AND ((he.player_id = ? AND ae.player_id = ?) OR (he.player_id = ? AND ae.player_id = ?))",
            (tid, a, b, b, a)).fetchone()
        score = (goals_a, goals_b) if match["home"] == a else (goals_b, goals_a)
        store.record_result(self.db, store.get_tournament(self.db, tid), match["id"], *score)
        self.db.commit()
        return match["id"]

    def test_record_ranking_and_head_to_head(self):
        p0, p1, p2 = self.players[:3]
        tid = self.league([p0, p1, p2])
        self.play(tid, p0, p1, 3, 1)
        self.play(tid, p0, p2, 2, 2)
        self.play(tid, p1, p2, 1, 0)

        r0 = stats.player_record(self.db, p0)
        self.assertEqual((r0["played"], r0["wins"], r0["draws"], r0["losses"]), (2, 1, 1, 0))
        self.assertEqual((r0["goals_for"], r0["goals_against"], r0["goal_diff"], r0["points"]), (5, 3, 2, 4))
        self.assertEqual(r0["efficiency"], 67)
        r2 = stats.player_record(self.db, p2)
        self.assertEqual((r2["wins"], r2["draws"], r2["losses"]), (0, 1, 1))
        self.assertEqual(stats.player_record(self.db, self.players[3])["played"], 0)

        top = stats.ranking(self.db)
        self.assertEqual([r["player_id"] for r in top], [p0, p1, p2])
        self.assertEqual(stats.position(self.db, p1), 2)
        self.assertIsNone(stats.position(self.db, self.players[3]))

        h2h = stats.compare(self.db, p1, p0)
        self.assertEqual((h2h["head_to_head"]["wins"], h2h["head_to_head"]["losses"]), (0, 1))
        meetings = stats.history(self.db, p1, opponent_id=p0, limit=5)
        self.assertEqual(len(meetings), 1)
        row = meetings[0]
        self.assertEqual((row["goals_for"], row["goals_against"], stats.outcome(row)), (1, 3, "D"))
        self.assertEqual(sorted(stats.form(stats.history(self.db, p0))), ["E", "V"])

    def test_cleared_result_and_cancelled_tournament_do_not_count(self):
        p0, p1 = self.players[:2]
        tid = self.league([p0, p1])
        match_id = self.play(tid, p0, p1, 1, 0)
        self.assertEqual(stats.player_record(self.db, p0)["wins"], 1)
        store.clear_result(self.db, store.get_tournament(self.db, tid), match_id)
        self.db.commit()
        self.assertEqual(stats.player_record(self.db, p0)["played"], 0)

        self.play(tid, p0, p1, 0, 2)  # corrigido: agora p1 venceu
        self.assertEqual(stats.player_record(self.db, p1)["wins"], 1)
        self.assertEqual(stats.player_record(self.db, p0)["losses"], 1)
        store.cancel(self.db, store.get_tournament(self.db, tid))
        self.db.commit()
        self.assertEqual(stats.player_record(self.db, p1)["played"], 0)
        self.assertEqual(stats.ranking(self.db), [])

    def test_game_filter(self):
        p0, p1 = self.players[:2]
        other = self.add_game("PES 6")
        self.play(self.league([p0, p1]), p0, p1, 2, 0)
        self.play(self.league([p0, p1], game=other), p0, p1, 0, 1)
        self.assertEqual(stats.player_record(self.db, p0)["played"], 2)
        self.assertEqual(stats.player_record(self.db, p0, self.game)["wins"], 1)
        self.assertEqual(stats.player_record(self.db, p0, other)["losses"], 1)
        self.assertEqual(stats.ranking(self.db, other)[0]["player_id"], p1)
        self.assertEqual(stats.compare(self.db, p0, p1, other)["head_to_head"]["losses"], 1)

    def test_ranking_limit_is_ten(self):
        players = self.players + [add_player(self.db, f"x{i}") for i in range(8)]
        tid = self.league(players)
        for i, a in enumerate(players):
            for b in players[i + 1:]:
                self.play(tid, a, b, 1, 0)
        self.assertEqual(len(stats.ranking(self.db)), 10)
        self.assertEqual(stats.ranking(self.db)[0]["player_id"], players[0])
        self.assertEqual(stats.position(self.db, players[-1]), 12)

    def test_pages(self):
        p0, p1 = self.players[:2]
        tid = self.league([p0, p1])
        match_id = self.play(tid, p0, p1, 2, 1)
        slug = store.get_tournament(self.db, tid)["slug"]
        client = self.app.test_client()
        page = client.get("/torneios/ranking")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"p0", page.data)
        page = client.get(f"/torneios/ranking?jogo={self.game}")
        self.assertEqual(page.status_code, 200)
        page = client.get("/torneios/jogadores/P0")  # nome sem diferenciar maiúsculas
        self.assertEqual(page.status_code, 200)
        self.assertIn("Histórico de partidas".encode(), page.data)
        self.assertEqual(client.get("/torneios/jogadores/ninguem").status_code, 404)
        # Comparar: só com login (volta para a mesma comparação depois de entrar).
        page = client.get("/torneios/comparar?a=p0&b=p1")
        self.assertEqual(page.status_code, 302)
        self.assertIn("/conta/entrar?next=/torneios/comparar?a%3Dp0%26b%3Dp1", page.headers["Location"])
        page = client.get(f"/torneios/{slug}/jogos/{match_id}")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("Comparar os dois".encode(), page.data)  # sem login
        with client.session_transaction() as session:
            session["player_id"] = p1
        page = client.get("/torneios/ranking")
        self.assertIn(b"qualified", page.data)  # a linha de quem está logado fica marcada
        self.assertIn(b'value="p1"', client.get("/torneios/comparar").data)
        # Ainda sem amigos: só ele mesmo na escolha.
        page = client.get("/torneios/comparar?a=p1&b=p0").get_data(as_text=True)
        self.assertIn("Só dá para comparar você e os seus amigos.", page)
        self.assertNotIn("Confronto direto", page)
        self.assertIn("Você ainda não tem amigos para comparar", page)
        self.assertNotIn("Comparar os dois", client.get(f"/torneios/{slug}/jogos/{match_id}").get_data(as_text=True))
        self.befriend(p0, p1)
        page = client.get("/torneios/comparar?a=p0&b=p1").get_data(as_text=True)
        self.assertIn("Confronto direto", page)
        self.assertNotIn("Gols pró", page)
        self.assertIn('data-nick="p0"', page)
        self.assertNotIn('data-nick="p2"', page)  # só você e os seus amigos na escolha
        self.assertIn("Comparar os dois", client.get(f"/torneios/{slug}/jogos/{match_id}").get_data(as_text=True))
        self.assertIn("Jogador não encontrado", client.get("/torneios/comparar?a=p0&b=zzz").get_data(as_text=True))
        self.assertIn("dois jogadores diferentes", client.get("/torneios/comparar?a=p0&b=P0").get_data(as_text=True))
        self.assertIn("Só dá para comparar você e os seus amigos.",
                      client.get("/torneios/comparar?a=p0&b=p2").get_data(as_text=True))

    def test_compare_shows_my_last_results_against_each_player(self):
        p0, p1, p2 = self.players[:3]
        tid = self.league([p0, p1, p2])
        self.play(tid, p0, p1, 2, 1)
        self.play(tid, p0, p2, 0, 1)
        self.befriend(p0, p1)
        self.befriend(p2, p0)
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["player_id"] = p0
        # Comparando a si mesmo com outro: um card só.
        page = client.get("/torneios/comparar?a=p0&b=p1").get_data(as_text=True)
        self.assertEqual(page.count('class="my-last"'), 1)
        self.assertIn("Seus últimos resultados contra", page)
        self.assertEqual(page.count('class="match-dialog result-dialog"'), 1)
        self.assertIn('class="f-btn f-V"', page)
        # O popup (result_card): o campeonato e a fase, os times da inscrição, as fotos
        # com o rank e o XP de cada um (p1 tinha 0 XP: perde 0, o XP nunca fica negativo).
        from app.tournament import xp
        dialog = page[page.index('<dialog class="match-dialog result-dialog"'):page.index("</dialog>")]
        self.assertIn(">Liga</a>", dialog)
        self.assertRegex(dialog, r"<small>Pontos corridos · Rodada \d</small>")
        self.assertIn("<strong>Time 0</strong>", dialog)
        self.assertIn("<strong>Time 1</strong>", dialog)
        self.assertLess(dialog.index("Time 0"), dialog.index("Time 1"))  # quem está logado à esquerda
        self.assertEqual(dialog.count('class="rank-badge'), 2)
        self.assertIn('<span class="xp-delta up" title="p0 ganhou XP nesta partida">+%d XP</span>'
                      % xp.points(0, 0), dialog)
        self.assertIn('title="p1 não ganhou nem perdeu XP nesta partida">+0 XP</span>', dialog)
        self.assertRegex(dialog, r'<a class="button" href="/torneios/liga-[^"]+/jogos/\d+">Ver partida</a>')
        # Comparando dois outros jogadores: um card para cada.
        page = client.get("/torneios/comparar?a=p1&b=p2").get_data(as_text=True)
        self.assertEqual(page.count('class="my-last"'), 2)
        self.assertEqual(page.count('class="match-dialog result-dialog"'), 2)
        self.assertIn('class="f-btn f-D"', page)  # perdeu para p2


    def test_reported_score_is_shown_with_status_color(self):
        from app.tournament import reports
        p0, p1 = self.players[:2]
        tid = self.league([p0, p1])
        t = store.get_tournament(self.db, tid)
        match_id = self.db.execute("SELECT id FROM tournament_matches").fetchone()[0]
        home = self.db.execute("SELECT e.player_id FROM tournament_matches m JOIN tournament_entries e "
                               "ON e.id = m.home_entry_id WHERE m.id = ?", (match_id,)).fetchone()[0]
        reports.report(self.db, t, match_id, home, (4, 2, None, None))
        self.db.commit()
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["player_id"] = home
        for url in (f"/torneios/{t['slug']}?aba=jogos", f"/torneios/{t['slug']}/jogos/{match_id}"):
            page = client.get(url).get_data(as_text=True)
            self.assertIn('score-val score-reported', page, url)
            self.assertIn("<strong>4 x 2</strong>", page, url)
            self.assertIn("aguardando a confirmação do adversário", page, url)
        page = client.get(f"/torneios/{t['slug']}/jogos/{match_id}").get_data(as_text=True)
        self.assertIn("Você reportou o placar", page)
        self.assertNotIn("Enviar placar", page)
        self.assertEqual(stats.player_record(self.db, home)["played"], 0)  # só conta depois de confirmado

    def test_my_matches_shows_only_what_waits_for_me(self):
        """Meus jogos: só os jogos de campeonato com uma ação minha ("Esperando
        você") e o Histórico de partidas; o jogo confirmado fica no gráfico."""
        p0, p1, p2 = self.players[:3]
        tid = self.league([p0, p1, p2])
        self.play(tid, p0, p1, 2, 0)  # confirmado
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["player_id"] = p0
        page = client.get("/torneios/meus-jogos").get_data(as_text=True)
        self.assertEqual(page.count('class="my-match mm-'), 1)  # só o que falta reportar
        self.assertIn('my-match mm-none', page)
        self.assertIn("Esperando você (1)", page)
        self.assertIn(">Informar placar</a>", page)
        self.assertNotIn("mm-ok", page)
        self.assertIn('<section id="historico">', page)
        self.assertIn('class="todo-badge" title="Jogos esperando você">1<', page)  # o mesmo número do menu

    def test_home_and_away_league_shows_two_blocks(self):
        cfg = formats.normalize("league", {"legs": "2"})
        tid = self.db.execute(
            "INSERT INTO tournaments (slug, name, game_title_id, organizer_id, format, status, max_players, "
            "settings_json, created_at, updated_at) VALUES ('liga-iv', 'Liga', ?, ?, 'league', 'registration', 4, "
            "?, ?, ?)", (self.game, self.players[0], json.dumps(cfg), now(), now())).lastrowid
        for i, pid in enumerate(self.players[:4]):
            store.enroll(self.db, store.get_tournament(self.db, tid), pid, f"Time {i}")
        store.start(self.db, store.get_tournament(self.db, tid), random.Random(1))
        self.db.commit()
        page = self.app.test_client().get("/torneios/liga-iv?aba=jogos").get_data(as_text=True)
        # Um card por rodada (4 times: 3 rodadas), cada um com os botões Ida/Volta girando entre
        # a rodada do turno e a mesma do returno, com o mando invertido.
        self.assertEqual(page.count('data-leg="0" aria-pressed="true">Ida</button>'), 3)
        self.assertEqual(page.count('data-leg="1" aria-pressed="false">Volta</button>'), 3)
        for n in (1, 2, 3):
            self.assertIn(f'<h4 class="round-title">Rodada {n}</h4>', page)
        self.assertNotIn("Rodada 4", page)
        self.assertNotIn("<details", page)
        cards = page.split('class="round-legs round-box"')[1:]
        self.assertEqual(len(cards), 3)
        for card in cards:
            ida, volta = card.split('class="leg-face back"')
            self.assertEqual(ida.count('class="match-line'), 2)  # 2 jogos por rodada em cada turno
            self.assertEqual(volta.count('class="match-line'), 2)
            # Os mesmos confrontos, com o mando invertido.
            pairs = [re.findall(r'data-entries="(\d+) (\d+)"', face) for face in (ida, volta)]
            self.assertEqual(sorted(pairs[0]), sorted((b, a) for a, b in pairs[1]))

    def test_manage_results_filter_by_two_players(self):
        """Gerenciar > Resultados: o filtro Time/Jogador 1 e 2 (static/js/result-filter.js), com
        quem joga a fase, e cada linha de resultado com as duas inscrições do jogo."""
        cfg = formats.normalize("league", {"legs": "2"})
        tid = self.db.execute(
            "INSERT INTO tournaments (slug, name, game_title_id, organizer_id, format, status, max_players, "
            "settings_json, created_at, updated_at) VALUES ('liga-f', 'Liga', ?, ?, 'league', 'registration', 4, "
            "?, ?, ?)", (self.game, self.players[0], json.dumps(cfg), now(), now())).lastrowid
        for i, pid in enumerate(self.players[:4]):
            store.enroll(self.db, store.get_tournament(self.db, tid), pid, f"Time {i}")
        store.start(self.db, store.get_tournament(self.db, tid), random.Random(1))
        self.db.commit()
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["player_id"] = self.players[0]
        page = client.get("/torneios/liga-f/gerenciar").get_data(as_text=True)
        self.assertIn('data-result-filter="liga-f"', page)
        self.assertIn('<label for="filtro-jogador-1">Time/Jogador 1</label>', page)
        self.assertIn('<label for="filtro-jogador-2">Time/Jogador 2</label>', page)
        self.assertIn("js/result-filter.js", page)
        listed = page.split('data-result-filter="liga-f"')[1].split("data-result-filter-clear")[0]
        for i in range(4):
            self.assertEqual(listed.count(f'data-value="Time {i} · p{i}"'), 2)  # nos dois campos
        entries = {str(r["id"]) for r in self.db.execute("SELECT id FROM tournament_entries WHERE tournament_id = ?", (tid,))}
        games = re.findall(r'class="result-form[^"]*" id="jogo-\d+" data-entries="(\d+) (\d+)"', page)
        self.assertEqual(len(games), 12)  # 6 jogos no turno e 6 no returno
        self.assertTrue(all(a in entries and b in entries and a != b for a, b in games))
        self.assertLess(page.index("data-result-filter-list"), page.index('class="result-form'))

class TrophyGalleryTest(unittest.TestCase):
    """Galeria de troféus (1º, 2º e 3º dos campeonatos encerrados) no Status e na
    página do jogador, e o filtro de jogo em cards, só com os liberados."""

    # Os helpers do StatsTest, sem herdar (e repetir) os testes dele.
    setUp, tearDown, add_game, league, play = (StatsTest.setUp, StatsTest.tearDown, StatsTest.add_game,
                                               StatsTest.league, StatsTest.play)

    def finished_league(self, players, game=None):
        """Liga encerrada: players[0] campeão, players[1] vice, players[2] 3º."""
        tid = self.league(players, game)
        for i, a in enumerate(players):
            for b in players[i + 1:]:
                self.play(tid, a, b, 2, 0)
        store.finish(self.db, store.get_tournament(self.db, tid))
        self.db.commit()
        return tid

    def test_trophies_pages_and_game_filter(self):
        p0, p1, p2, p3 = self.players
        other = self.add_game("WE 4 Teste")
        retired = self.db.execute("INSERT INTO game_titles (name, is_active, created_at, updated_at) "
                                  "VALUES ('Jogo Antigo', 0, ?, ?)", (now(), now())).lastrowid
        self.db.commit()
        first = self.finished_league([p0, p1, p2])
        second = self.finished_league([p1, p0, p2], game=other)
        self.league([p0, p1, p3])  # em andamento: não dá troféu

        trophies = stats.trophies(self.db, p0)
        self.assertEqual([(t["tournament_id"], t["final_position"]) for t in trophies], [(second, 2), (first, 1)])
        self.assertEqual([t["tournament_id"] for t in stats.trophies(self.db, p0, other)], [second])
        self.assertEqual([t["final_position"] for t in stats.trophies(self.db, p2)], [3, 3])
        self.assertEqual(stats.trophies(self.db, p3), [])

        client = self.app.test_client()
        page = client.get("/torneios/jogadores/p0").get_data(as_text=True)
        self.assertIn("Galeria de troféus", page)
        self.assertIn("Campeão", page)
        self.assertIn("Vice-campeão", page)
        self.assertIn(f'href="/torneios/{store.get_tournament(self.db, first)["slug"]}"', page)
        # Filtro em cards: os jogos liberados (com o atual marcado), sem os desativados.
        self.assertIn('class="game-chip all active"', page)
        self.assertIn(f'href="/torneios/jogadores/p0?jogo={other}"', page)
        self.assertNotIn(f"jogo={retired}", page)
        self.assertNotIn('<select name="jogo"', page)
        filtered = client.get(f"/torneios/jogadores/p0?jogo={other}").get_data(as_text=True)
        self.assertIn("Vice-campeão", filtered)
        self.assertNotIn(">Campeão<", filtered)
        self.assertIn("Nenhum troféu ainda", client.get("/torneios/jogadores/p3").get_data(as_text=True))
        # Jogo desativado no ?jogo=: vale como "Todos os jogos".
        self.assertIn('class="game-chip all active"',
                      client.get(f"/torneios/ranking?jogo={retired}").get_data(as_text=True))

        with client.session_transaction() as session:
            session["player_id"] = p0
        self.assertEqual(client.get("/torneios/status").headers["Location"], "/torneios/jogadores/p0")
        status = client.get("/torneios/status", follow_redirects=True).get_data(as_text=True)
        self.assertIn("Galeria de troféus", status)
        self.assertIn("<strong>1</strong><span>título</span>", status)
        self.assertIn("<strong>1</strong><span>vice</span>", status)
        # Os quadros dos totais filtram os cards: 3º lugar sem troféu fica desabilitado.
        self.assertIn("Selecione o troféu para filtrar.", status)
        self.assertIn('data-trophy-filter="1" aria-pressed="false" title', status)
        self.assertIn('data-trophy-filter="3" aria-pressed="false" disabled', status)
        self.assertIn('data-place="2"', status)
        with client.session_transaction() as session:
            session["player_id"] = p3
        self.assertIn("Nenhum troféu ainda", client.get("/torneios/status", follow_redirects=True).get_data(as_text=True))

    def test_compare_titles_and_best_numbers(self):
        """Comparar (rankeada): títulos, vices e 3º lugares dos dois, e o número
        vencedor de cada linha destacado, como nos Stats do Ao vivo."""
        import re
        p0, p1, p2, _ = self.players
        other = self.add_game("WE 4 Teste")
        self.finished_league([p0, p1, p2])
        self.finished_league([p0, p2, p1])
        self.finished_league([p1, p0, p2], game=other)
        result = stats.compare(self.db, p0, p1)
        self.assertEqual((result["a_podium"], result["b_podium"]), ({1: 2, 2: 1, 3: 0}, {1: 1, 2: 1, 3: 1}))
        self.assertEqual(stats.compare(self.db, p0, p1, other)["a_podium"], {1: 0, 2: 1, 3: 0})
        self.assertIsNone(stats.compare(self.db, p0, p1, scope="friendly")["a_podium"])

        friends.request(self.db, p0, p1)
        friends.respond(self.db, p1, p0, True)
        self.db.commit()
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["player_id"] = p0

        def rows(url):
            """{rótulo da linha: (célula do p0, célula do p1)} da Campanha geral."""
            page = client.get(url).get_data(as_text=True)
            found = re.findall(r"<tr><td>(.*?)</td><th>(.*?)</th>\s*<td>(.*?)</td></tr>", page, re.S)
            return {re.sub(r"<[^>]+>", "", re.sub(r"<svg.*?</svg>", "", th, flags=re.S)): (a, b) for a, th, b in found}

        table = rows("/torneios/comparar?b=p1")
        best, plain = '<span class="cmp-v best">%s</span>', '<span class="cmp-v">%s</span>'
        self.assertEqual(table["Títulos"], (best % 2, plain % 1))
        self.assertEqual(table["Vices"], (plain % 1, plain % 1))  # empate: nenhum destacado
        self.assertEqual(table["3º lugares"], (plain % 0, best % 1))
        self.assertEqual(table["Jogos"], (plain % 6, plain % 6))  # sem vencedor
        self.assertEqual(table["Vitórias"], (best % 5, plain % 3))
        self.assertEqual(table["Derrotas"], (best % 1, plain % 3))  # menos é melhor
        self.assertEqual(table["Ranking"], (best % "1º", plain % "2º"))
        # Últimos jogos: no HTML do mais recente para o mais antigo (o CSS .recent-fit desenha na
        # ordem certa e, sem espaço no celular, esconde os mais antigos em vez de quebrar a linha).
        for cell, form in zip(table["Últimos jogos"], (result["a_form"], result["b_form"])):
            self.assertIn('class="recent recent-fit"', cell)
            self.assertEqual(re.findall(r'class="f-([VED])"', cell), form[::-1])
        self.assertNotIn("Títulos", rows("/torneios/comparar?b=p1&modalidade=friendly"))  # só na rankeada
        self.assertEqual(rows(f"/torneios/comparar?b=p1&jogo={other}")["Títulos"], (plain % 0, best % 1))

    def test_player_history_filters_and_opponent_photos(self):
        from datetime import timedelta
        from app.timeutil import to_local
        p0, p1, p2, _ = self.players
        liga = self.league([p0, p1, p2])
        copa = self.league([p0, p1])
        self.db.execute("UPDATE tournaments SET name = 'Copa Lendária' WHERE id = ?", (copa,))
        self.db.commit()
        self.play(liga, p0, p1, 1, 0)
        self.play(liga, p0, p2, 2, 2)
        self.play(copa, p0, p1, 0, 3)
        client = self.app.test_client()
        with client.session_transaction() as session:  # os filtros são só para quem está logado
            session["player_id"] = self.players[3]

        def history(**args):
            page = client.get("/torneios/jogadores/p0", query_string=args).get_data(as_text=True)
            return page[page.index('id="historico"'):]

        # O Histórico é o gráfico da evolução: uma bolinha (evo-pt) por jogo filtrado
        # (o mesmo jogo aparece no carrossel de cada tamanho de tela: conta os distintos).
        points = lambda page: len(set(re.findall(r'<g class="evo-pt" data-i="(\d+)"', page)))  # noqa: E731
        one = "O gráfico aparece a partir da segunda partida com esses filtros."
        page = history()
        self.assertEqual(points(page), 3)
        self.assertIn('data-nick="p1"', page)  # adversários no autocompletar com foto
        self.assertIn("Copa Lend\\u00e1ria", page)  # campeonatos no autocompletar
        self.assertIn('"url": "/torneios/', page)  # cada bolinha abre a partida
        # Adversário: o nick escolhido (exato) ou um trecho.
        self.assertEqual(points(history(adversario="P1")), 2)
        self.assertEqual(points(history(adversario="p")), 3)
        # Campeonato: trecho do nome, sem acento (um jogo só: sem gráfico, com o aviso).
        self.assertIn(one, history(campeonato="lendaria"))
        self.assertIn(one, history(campeonato="liga", adversario="p2"))
        self.assertEqual(points(history(campeonato="liga")), 2)
        self.assertEqual(points(history(campeonato="Rankeado")), 3)
        self.assertIn("Nenhum jogo com esses filtros.", history(campeonato="Partida livre"))
        # Datas (dia local do jogo).
        today = to_local(now()).date()
        self.assertEqual(points(history(de=today.isoformat(), ate=today.isoformat())), 3)
        self.assertIn("Nenhum jogo com esses filtros.", history(de=(today + timedelta(days=1)).isoformat()))
        self.assertIn("Nenhum jogo com esses filtros.", history(ate=(today - timedelta(days=1)).isoformat()))
        # Os cards de jogo mantêm os filtros do histórico.
        full = client.get("/torneios/jogadores/p0?adversario=p1").get_data(as_text=True)
        self.assertIn(f"/torneios/jogadores/p0?jogo={self.game}&amp;adversario=p1", full)
        # Adversários mais enfrentados: com a foto, sem a coluna "Confronto".
        top = full[full.index("Adversários mais enfrentados"):full.index('id="historico"')]
        self.assertIn('class="avatar-btn"', top)
        self.assertNotIn("Confronto", top)

    def test_player_history_chart_and_top_ten_opponents(self):
        """Histórico (o gráfico): todos os jogos, em páginas com setas - 50, 30 ou 20
        partidas conforme a tela (tournaments.EVOLUTION_PAGE_SIZES, um carrossel por
        tela); sem login, só as últimas HISTORY_PUBLIC_LIMIT. Adversários mais
        enfrentados: sempre os 10 primeiros."""
        p0 = self.players[0]
        others = self.players[1:] + [add_player(self.db, f"x{i:02d}") for i in range(18)]
        tid = self.league([p0] + others)
        for other in others:  # 21 jogos do p0
            self.play(tid, p0, other, 1, 0)
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["player_id"] = p0
        def points(html):  # jogos distintos no gráfico
            return len(set(re.findall(r'<g class="evo-pt" data-i="(\d+)"', html)))

        def screen(html, name):  # o quadro de um tamanho de tela
            part = html.split(f'<div class="evo-size-{name} evo-stage"')[1]
            return part.split('<div class="evo-size-')[0].split('id="evo-tip"')[0]

        def pages(part):  # as páginas [início, fim) do quadro
            return json.loads(html_unescape(re.search(r'data-pages="([^"]+)"', part).group(1)))

        page = client.get("/torneios/jogadores/p0").get_data(as_text=True)
        history = page[page.index('id="historico"'):]
        self.assertEqual(points(history), 21)
        self.assertIn(">1º jogo</text>", history)
        self.assertIn(">21º jogo</text>", history)
        self.assertNotIn("Ver em tabela", history)
        self.assertNotIn("per-page-form", history)
        # 21 partidas: uma página só na tela larga (50) e na média (30), sem setas; na estreita (20), duas.
        self.assertEqual([pages(screen(history, s)) for s in ("wide", "mid", "narrow")],
                         [[[0, 21]], [[0, 21]], [[0, 20], [1, 21]]])
        self.assertNotIn("carousel-arrow", screen(history, "wide"))
        self.assertIn("carousel-arrow prev", screen(history, "narrow"))
        self.assertNotIn("50 por vez", history)
        self.assertNotIn("30 por vez", history)
        self.assertIn('<span class="evo-size-narrow"> · 21 partidas, 20 por vez: use as setas', history)
        self.assertIn('"xp": "+20 XP"', history)  # o XP de cada jogo no balão
        top = page[page.index("Adversários mais enfrentados"):page.index('id="historico"')]
        self.assertEqual(top.count("<tr><td class=\"name-col\">"), 10)
        # Páginas de 5, 4 e 3 (um quadro por tela): a última com as mais recentes (abre nela)
        # e a mais antiga começando na 1ª, completada com as seguintes (como a última tela do
        # carrossel). O quadro é um só: a faixa com todas as bolinhas desliza por trás do
        # recorte, e os rótulos do eixo X começam na página mais recente.
        with mock.patch("app.tournaments.EVOLUTION_PAGE_SIZES", (("wide", 5), ("mid", 4), ("narrow", 3))):
            history = client.get("/torneios/jogadores/p0").get_data(as_text=True).split('id="historico"')[1]
        expected = {"wide": [[0, 5], [1, 6], [6, 11], [11, 16], [16, 21]],
                    "mid": [[0, 4], [1, 5], [5, 9], [9, 13], [13, 17], [17, 21]],
                    "narrow": [[0, 3], [3, 6], [6, 9], [9, 12], [12, 15], [15, 18], [18, 21]]}
        for name, ranges in expected.items():
            part = screen(history, name)
            self.assertEqual(pages(part), ranges, name)  # da mais antiga à mais recente
            self.assertEqual(part.count('<div class="evo-chart">'), 1, name)
            self.assertEqual(part.count('<g class="evo-pt"'), 21, name)  # todas na faixa
            first = ranges[-1][0] + 1
            self.assertIn(f'aria-label="Aproveitamento acumulado do {first}º ao 21º jogo', part)
            self.assertIn(f'class="evo-axis evo-from" x="40" y="212">{first}º jogo</text>', part)
            self.assertIn('class="evo-axis evo-to" x="628" y="212" text-anchor="end">21º jogo</text>', part)
            self.assertIn(f'clip-path="url(#evo-clip-{name})"', part)
            self.assertRegex(part, r'class="evo-strip" style="transform:translateX\(-[\d.]+px\)"')
            self.assertIn('data-carousel-next aria-label="Partidas seguintes" disabled', part)  # já na mais recente
            self.assertNotIn("data-carousel-count", part)
        for name, size in (("wide", 5), ("mid", 4), ("narrow", 3)):
            self.assertIn(f'<span class="evo-size-{name}"> · 21 partidas, {size} por vez: use as setas para ver as anteriores',
                          history)

        # Sem login: só as 10 últimas partidas, sem filtros (os parâmetros são ignorados).
        page = self.app.test_client().get("/torneios/jogadores/p0?adversario=x01").get_data(as_text=True)
        history = page[page.index('id="historico"'):]
        self.assertEqual(points(history), 10)
        self.assertNotIn("history-filters", history)
        self.assertIn("últimas 10 de 21 partidas", history)
        self.assertIn("para ver o histórico completo", history)


if __name__ == "__main__":
    unittest.main()


class EvolutionTest(unittest.TestCase):
    def test_cumulative_efficiency_oldest_first(self):
        from app.tournament.stats import evolution
        rows = [  # history(): mais recente primeiro
            {"goals_for": 0, "goals_against": 1, "opponent_name": "c", "played_at": "3", "kind": "t", "match_id": 3},
            {"goals_for": 1, "goals_against": 1, "opponent_name": "b", "played_at": "2", "kind": "t", "match_id": 2},
            {"goals_for": 2, "goals_against": 0, "opponent_name": "a", "played_at": "1", "kind": "t", "match_id": 1},
        ]
        rows = [dict(row, game_number=None, match_key=row["match_id"]) for row in rows]
        points = evolution(rows)
        self.assertEqual([p["outcome"] for p in points], ["V", "E", "D"])
        self.assertEqual([p["efficiency"] for p in points], [100, 67, 44])
        self.assertEqual((points[0]["opponent"], points[0]["key"]), ("a", "t1-0"))
        self.assertEqual(evolution([]), [])
