import json
import re
import struct
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.accounts import issue_token
from app.db import get_db, init_db, now
from tests.test_tournament_store import add_player, make_app


def without_suggestions(html):
    """A página sem as listas de sugestão de nick (_user_picker.html), para conferir só os cards."""
    return re.sub(r'<ul class="user-options".*?</ul>', '', html, flags=re.S)

KEY = "chave-do-dll"
CSRF = "test-csrf"


def state(kickoff=1000, frame=20000, period=0, clock=9000, goals=(1, 0), final=False, pads=(0, 1),
          names=("GRECIA", "CROACIA"), slots=(16, 18), scorers=None, v=1, engine=None, pens=None):
    scorers = scorers or ([["S.Vryzas", 17, "Karagounis"]] * goals[0], [["J.Leko", 20, ""]] * goals[1])
    return json.dumps({
        "v": v, "engine": engine, "content": "BA9BDE21:1C473F60", "kickoff": kickoff, "frame": frame, "period": period,
        "clock": clock, "half": 18000, "final": int(final), "pads": list(pads),
        "teams": [{"id": slots[i], "name": names[i], "goals": goals[i], "scorers": scorers[i]} for i in (0, 1)],
        **({"pens": list(pens)} if pens else {}),
    })


def dict_state(raw, **changes):
    """O estado JSON de state() com alguns campos trocados."""
    data = json.loads(raw)
    data.update(changes)
    return json.dumps(data)


def krec(drops):
    """Replay KRC1 da transmissão: registros de controles vazios (0x12, um por
    quadro) e as saídas (0x14) nos quadros pedidos [(nick, quadro)]."""
    out, frame = [b"KRC1" + b"\0" * 396], 0
    for nick, at in sorted(drops, key=lambda drop: drop[1]):
        out.append(b"\x12\x00\x00" * (at - frame))
        frame = at
        out.append(b"\x14" + nick.encode() + b"\0" + struct.pack("<i", 1))
    out.append(b"\x12\x00\x00" * 10)
    return b"".join(out)


class LiveMatchesTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = make_app(Path(self.temp.name))
        self.app.config["SPECTATE_API_KEY"] = KEY
        with self.app.app_context():
            init_db()
            db = get_db()
            self.tieres, self.anders = add_player(db, "TIERES"), add_player(db, "ANDERSHOW")
            db.execute("INSERT INTO users (username, password_hash, created_at, updated_at) VALUES ('adm', 'x', ?, ?)",
                       (now(), now()))
            db.commit()
        self.tokens = {}

    def tearDown(self):
        self.temp.cleanup()

    def token(self, name):
        """Token de API da conta (criada se faltar) - o login do DLL."""
        if name not in self.tokens:
            with self.app.app_context():
                db = get_db()
                row = db.execute("SELECT id FROM players WHERE username = ? COLLATE NOCASE", (name,)).fetchone()
                self.tokens[name] = issue_token(db, row["id"] if row else add_player(db, name), "api")
                db.commit()
        return self.tokens[name]

    def post(self, st, reporter=None, players="TIERES,ANDERSHOW", test=False, key=None, resume=None):
        """Como o DLL manda: com o token da conta de quem manda (reporter; sem
        ele, o PC de cada jogador, todos logados). Simulação (test) ou key: a
        chave do DLL. resume: a partida retomada pelo Reconectar (a sessão do replay)."""
        data = {"state": st, "players": players, "room": "PCSX ReARMed: Euro vs Copa America 2004.bin",
                "test": "1" if test else "0"}
        if resume:
            data["resume"] = resume
        client = self.app.test_client()
        if test or key:
            return client.post("/api/live/match", headers={"X-Api-Key": key or KEY}, data=dict(data, reporter=reporter or "TIERES"))
        reply = None
        for name in ([reporter] if reporter else players.split(",")):
            reply = client.post("/api/live/match", headers={"Authorization": "Bearer " + self.token(name)},
                                data=dict(data, reporter=name))
        return reply

    def rows(self, sql, *args):
        with self.app.app_context():
            return get_db().execute(sql, args).fetchall()

    def admin(self):
        client = self.app.test_client()
        with client.session_transaction() as s:
            s["user_id"] = 1
            s["csrf_token"] = CSRF
        return client

    def cards(self, client=None, **params):
        return (client or self.app.test_client()).get("/ao-vivo/cards", query_string=params).get_data(as_text=True)

    def test_auth_and_bad_state(self):
        self.assertEqual(self.post(state(), key="errada").status_code, 401)
        # Partida de verdade só com a conta: a chave do DLL vale só para simulação.
        reply = self.app.test_client().post("/api/live/match", headers={"X-Api-Key": KEY}, data={
            "state": state(), "players": "TIERES,ANDERSHOW", "reporter": "TIERES", "room": "x", "test": "0"})
        self.assertEqual(reply.status_code, 401)
        # Logado, mas sem ser um dos jogadores da partida.
        self.assertEqual(self.post(state(), reporter="ESTRANHO").status_code, 400)
        self.assertEqual(self.post("{nada").status_code, 400)
        self.assertEqual(self.post(json.dumps({"content": "x", "teams": []})).status_code, 400)

    def test_needs_both_players_logged_in(self):
        self.post(state(), reporter="TIERES")  # o adversário sem login: o DLL dele não manda
        match = self.rows("SELECT * FROM live_matches")[0]
        self.assertEqual((match["verified"], match["reporters"]), (0, 1))
        self.assertEqual(self.cards(), "")
        self.post(state(frame=20030), reporter="ANDERSHOW")
        self.assertEqual(self.rows("SELECT verified FROM live_matches")[0]["verified"], 1)
        self.assertIn("TIERES", self.cards())

    def test_two_pcs_one_match_and_card(self):
        self.assertIn("ok=1", self.post(state()).get_data(as_text=True))
        self.post(state(frame=20060), reporter="ANDERSHOW")
        match = self.rows("SELECT * FROM live_matches")
        self.assertEqual(len(match), 1)
        self.assertEqual((match[0]["reporters"], match[0]["local_goals"], match[0]["status"]), (2, 1, "live"))
        html = self.cards()
        # Sem campeonato nem cadastro, o nome da tabela da ISO não vale sozinho - e o card
        # não mostra nome nenhum (o nick fica no lugar dele).
        self.assertNotIn("Não identificado", html)
        for text in ("TIERES", "ANDERSHOW", "1º tempo · 22&#39;", "S.Vryzas 17'",
                     "17' <small>(Karagounis)</small>", "Partida livre", "Ao vivo", "Euro vs Copa America 2004.bin"):
            self.assertIn(text, html)
        self.assertNotIn("Grecia", html)
        # Nome do arquivo longo: |fit (o começo corta com "…" se não couber, o fim fica; o inteiro no title).
        self.assertRegex(html, r'\d\d/\d\d/\d{4} \d\d:\d\d ·</span><span class="fit" title="Euro vs Copa America 2004\.bin">'
                               '<span class="fit-head">Euro vs Copa America </span><span class="fit-tail">2004\\.bin</span>')
        self.assertIn("TIERES", self.app.test_client().get("/ao-vivo").get_data(as_text=True))

    def test_v1_names_are_ignored(self):
        # v1: o nome vinha de uma tabela que patches como o CAN não renomeiam (FINLAND = Camarões).
        self.post(state(names=("FINLAND", "CROACIA")))
        self.assertNotIn("FINLAND", self.cards())
        self.assertEqual(self.rows("SELECT ram_name FROM iso_team_slots WHERE slot = 16")[0]["ram_name"], "")

    def test_unknown_team_shows_the_players_photos(self):
        """Time não identificado: no lugar do escudo "?", as fotos de quem joga o lado - no
        2 x 2, as duas, na ordem dos jogadores no lado (live._crest_people)."""
        with self.app.app_context():
            db = get_db()
            for nick in ("GUT", "MTG", "JEFF"):
                add_player(db, nick)
            db.execute("UPDATE players SET avatar = 'abcdef0123456789abcdef01.webp' WHERE username = 'JEFF'")
            db.commit()
        # 2 x 2: TIERES e GUT no LOCAL; MTG e JEFF (com foto) na VISITA.
        self.post(state(pads=(0, 1, 0, 1)), players="TIERES,MTG,GUT,JEFF")
        html = self.cards()
        crests = [html[i:html.index("\n", i)] for i in [m.start() for m in re.finditer('class="live-crest-people"', html)]]
        self.assertEqual(len(crests), 2)
        self.assertEqual(re.findall(r'avatar-initial" aria-hidden="true">(\w)<', crests[0]), ["T", "G"])
        self.assertIn('<img class="avatar avatar-crest" src="/imagens/avatar/abcdef0123456789abcdef01.webp"', crests[1])
        self.assertLess(crests[1].index(">M<"), crests[1].index("<img"))  # a foto do JEFF não passa na frente
        self.assertNotIn('class="live-crest"', html)  # sem o escudo "?"
        # As fotos no lugar do escudo têm o rank; embaixo, só o nick (grande, como o nome do time), sem foto.
        self.assertEqual(sum(crest.count('class="rank-badge') for crest in crests), 4)
        self.assertEqual(html.count('class="live-nick"'), 4)
        self.assertNotIn("avatar-sm", html)
        # Time identificado: o escudo dele, sem as fotos.
        self.post(state(kickoff=50000, names=("PAL99", "IND84"), slots=(20, 22), v=2))
        html = self.cards()
        self.assertEqual(html.count('class="live-crest"'), 2)
        self.assertEqual(html.count('class="live-crest-people"'), 2)  # só os do card do 2 x 2

    def test_select_screen_names(self):
        # v2: o nome da tela de seleção de times ("PAL99", "IND84"), como o jogo mostra.
        self.post(state(names=("PAL99", "IND84"), v=2))
        html = self.cards()
        self.assertIn("PAL99", html)
        self.assertIn("IND84", html)
        self.assertNotIn("Não identificado", html)
        # Um estado sem o nome (PC que entrou no meio) usa o último visto do slot.
        self.post(state(frame=40000, period=1, names=("", ""), v=2), reporter="ANDERSHOW")
        self.assertIn("PAL99", self.cards())
        # O cadastro do admin ganha do nome do jogo.
        self.admin().post("/admin/ao-vivo/times", data={"csrf_token": CSRF, "content_id": "BA9BDE21:1C473F60",
                                                        "slot": "16", "name": "Palmeiras"})
        html = self.cards()
        self.assertIn("Palmeiras", html)
        self.assertNotIn("PAL99", html)

    def test_admin_uses_the_game_names(self):
        self.post(state(v=2))
        self.admin().post("/admin/ao-vivo/times", data={"csrf_token": CSRF, "content_id": "BA9BDE21:1C473F60",
                                                        "acao": "nomes_do_jogo"})
        rows = self.rows("SELECT name, source FROM iso_team_slots ORDER BY slot")
        self.assertEqual([(r["name"], r["source"]) for r in rows], [("Grecia", "admin"), ("Croacia", "admin")])
        self.assertIn("Grecia", self.cards())

    def test_cpu_and_unknown_players(self):
        self.post(state(pads=(0, 255)))
        html = self.cards()
        self.assertIn("CPU", html)
        self.post(state(kickoff=7000, pads=(255, 255)))
        self.assertIn("Player 2", self.cards())

    def test_player_filter_exact_nick_and_underscore(self):
        """Filtro "Jogador": o nick de uma conta traz só as partidas dele (com "_"
        no nick, inclusive); um pedaço do nick procura em todos, com "_" como letra."""
        self.post(state(kickoff=1000), players="TIERES_ART,TUTORIAL")
        self.post(state(kickoff=2000), players="TIERES,ANDERSHOW")

        def count(text):
            return self.cards(jogador=text).count('<article class="live-card')
        self.assertEqual(count("TIERES_ART"), 1)
        self.assertEqual(count("tieres_art"), 1)
        self.assertEqual(count("TIERES"), 1)  # não traz as do TIERES_ART
        self.assertEqual(count("TIER"), 2)  # pedaço do nick: os dois
        self.assertEqual(count("S_"), 1)  # "_" não é curinga (senão "TIERES" + aspas também casaria)

    def test_player_filter_with_two_players_in_any_side(self):
        """Jogador 1 e Jogador 2: as partidas entre os dois, com qualquer um como P1 ou P2."""
        self.post(state(kickoff=1000), players="TIERES,ANDERSHOW")
        self.post(state(kickoff=2000), players="ANDERSHOW,TIERES")
        self.post(state(kickoff=3000), players="TIERES,TERCEIRO")

        def count(**filters):
            return self.cards(**filters).count('<article class="live-card')
        self.assertEqual(count(jogador="TIERES", jogador2="ANDERSHOW"), 2)
        self.assertEqual(count(jogador="ANDERSHOW", jogador2="TIERES"), 2)
        self.assertEqual(count(jogador2="TIERES"), 3)  # só o Jogador 2: as partidas dele
        self.assertEqual(count(jogador="ANDERSHOW", jogador2="TERCEIRO"), 0)
        page = self.app.test_client().get("/ao-vivo?jogador=TIERES&jogador2=TERCEIRO").get_data(as_text=True)
        self.assertIn('<label for="live-jogador">Jogador 1</label>', page)
        self.assertIn('<label for="live-jogador2">Jogador 2</label>', page)
        self.assertIn('id="live-jogador2" name="jogador2" value="TERCEIRO"', page)
        self.assertIn("/ao-vivo/cards?jogador=TIERES&amp;jogador2=TERCEIRO", page)
        self.assertEqual(without_suggestions(page).count('<article class="live-card'), 1)

    def test_filters_and_limit(self):
        for n in range(12):
            self.post(state(kickoff=1000 + n, goals=(n % 3, 0), final=True), players="TIERES,P%d" % n)
        self.post(state(kickoff=99), players="Fulano,Beltrano")
        html = self.cards()
        self.assertEqual(html.count('<article class="live-card'), 10)
        self.assertEqual(self.cards(jogador="beltr").count('<article class="live-card'), 1)
        self.assertEqual(self.cards(jogador="P11").count('<article class="live-card'), 1)
        today = datetime.now().strftime("%Y-%m-%d")
        self.assertEqual(self.cards(de="2000-01-01", ate="2000-01-02"), "")
        self.assertEqual(self.cards(de=today, ate=today, jogador="Fulano").count('<article class="live-card'), 1)
        page = self.app.test_client().get("/ao-vivo?jogador=Fulano").get_data(as_text=True)
        self.assertIn("Beltrano", page)
        self.assertIn("/ao-vivo/cards?jogador=Fulano", page)
        self.assertNotIn("P11", without_suggestions(page))
        self.assertIn('data-nick="Fulano"', page)  # o filtro "Jogador" sugere quem já jogou logado

    def test_iso_filter(self):
        """Filtro "ISO": a do cadastro de amistosos (pelo CRC32 ou, sem ele, pelo
        nome do arquivo), a do campeonato, "Sem ISO" e um pedaço do nome (da ISO
        ou do arquivo). As sugestões: só as ISOs com partidas no Ao vivo."""
        with self.app.app_context():
            db = get_db()
            game = db.execute("SELECT id FROM game_titles WHERE code = 'we2002'").fetchone()["id"]
            for name, content, filename in (("EUROCOPA 2004", "BA9BDE21:1C473F60", "Euro vs Copa America 2004.bin"),
                                            ("Copa Africana 2025", None, "Copa_Africana.bin"),
                                            ("World Cup 2026", "EEEE:5", "WorldCup26.chd")):
                db.execute("INSERT INTO catalog_isos (name, game_title_id, content_id, original_filename, created_at, "
                           "updated_at) VALUES (?, ?, ?, ?, ?, ?)", (name, game, content, filename, now(), now()))
            t = db.execute("INSERT INTO tournaments (slug, name, game_title_id, organizer_id, format, status, max_players, "
                           "created_at, updated_at) VALUES ('liga-m', 'Liga Master', ?, ?, 'league', 'running', 4, ?, ?)",
                           (game, self.tieres, now(), now())).lastrowid
            db.execute("INSERT INTO tournament_isos (tournament_id, stored_name, original_filename, file_size, md5, "
                       "archive_name, content_id, created_at, updated_at) VALUES (?, 'x', 'Liga.bin', 1, 'x', 'x', "
                       "'cccc:3', ?, ?)", (t, now(), now()))
            db.commit()
        # (CRC32, arquivo): EUROCOPA pelo CRC32, a Copa Africana pelo arquivo, uma sem ISO
        # cadastrada e duas da Liga - a 2ª com o arquivo da Copa Africana, mas o CRC32 manda.
        for n, (content, room) in enumerate((("BA9BDE21:1C473F60", "Euro vs Copa America 2004.bin"),
                                             ("AAAA:1", "Copa_Africana.bin"), ("BBBB:2", "Master Liga 12.bin"),
                                             ("CCCC:3", "Liga.bin"), ("CCCC:3", "Copa_Africana.bin"))):
            self.post(state(kickoff=1000 * (n + 1)), players="TIERES,P%d" % n)
            with self.app.app_context():
                db = get_db()
                db.execute("UPDATE live_matches SET content_id = ?, room = ? WHERE id = (SELECT MAX(id) FROM live_matches)",
                           (content, "PCSX ReARMed: " + room))
                db.commit()

        def players(text, **params):
            return sorted(re.findall(r'class="live-nick">(P\d)<', self.cards(iso=text, **params)))
        self.assertEqual(players("EUROCOPA 2004"), ["P0"])
        self.assertEqual(players("eurocopa 2004"), ["P0"])
        self.assertEqual(players("Copa Africana 2025"), ["P1"])
        self.assertEqual(players("Liga Master"), ["P3", "P4"])
        self.assertEqual(players("Sem ISO"), ["P2"])
        self.assertEqual(players("sem iso", campeonato="Partida livre"), ["P2"])
        # Pedaço do nome: as ISOs com ele e as partidas com ele no nome do arquivo.
        self.assertEqual(players("copa"), ["P0", "P1", "P4"])
        self.assertEqual(players("master"), ["P2", "P3", "P4"])
        self.assertEqual(players("World Cup 2026"), [])
        self.assertEqual(players("xyz"), [])
        page = self.app.test_client().get("/ao-vivo?iso=Sem+ISO").get_data(as_text=True)
        self.assertIn('id="live-iso" value="Sem ISO"', page)
        self.assertIn('data-fixed="[&#34;Sem ISO&#34;]"', page)
        self.assertIn('data-options="[&#34;Copa Africana 2025&#34;, &#34;EUROCOPA 2004&#34;, &#34;Liga Master&#34;]"', page)
        self.assertIn("/ao-vivo/cards?iso=Sem+ISO", page)
        self.assertIn('class="live-nick">P2<', page)
        self.assertNotIn('class="live-nick">P0<', page)

    def test_final_agreement(self):
        self.post(state(period=1, clock=0, goals=(4, 4), final=True))
        self.post(state(period=1, clock=0, goals=(4, 4), final=True), reporter="ANDERSHOW")
        match = self.rows("SELECT * FROM live_matches")[0]
        self.assertEqual((match["status"], match["agreed"]), ("finished", 1))
        self.assertIn("Placar conferido nos 2 PCs", self.cards())
        self.assertIn("Encerrado", self.cards())
        # Partida seguinte da sessão: outro pontapé inicial, outra partida.
        self.post(state(kickoff=64201, goals=(0, 0)))
        self.assertEqual(len(self.rows("SELECT * FROM live_matches")), 2)

    def test_disagreeing_finals_are_not_agreed(self):
        self.post(state(period=1, clock=0, goals=(2, 1), final=True))
        self.post(state(period=1, clock=0, goals=(2, 2), final=True), reporter="ANDERSHOW")
        self.assertEqual(self.rows("SELECT agreed FROM live_matches")[0]["agreed"], 0)

    def test_pc_joining_midway_joins_the_live_match(self):
        self.post(state())
        self.post(state(kickoff=0, frame=30000, goals=(2, 0)), reporter="ANDERSHOW")
        match = self.rows("SELECT * FROM live_matches")
        self.assertEqual(len(match), 1)
        self.assertEqual(match[0]["local_goals"], 2)

    def make_tournament(self):
        with self.app.app_context():
            db = get_db()
            game = db.execute("INSERT INTO game_titles (name, created_at, updated_at) VALUES ('Euro 2004', ?, ?)",
                              (now(), now())).lastrowid
            t = db.execute("INSERT INTO tournaments (slug, name, game_title_id, organizer_id, format, status, max_players, "
                           "created_at, updated_at) VALUES ('euro-1', 'Euro WE Camp', ?, ?, 'knockout', 'running', 2, ?, ?)",
                           (game, self.tieres, now(), now())).lastrowid
            greece = db.execute("SELECT id FROM teams WHERE name = 'Grécia' LIMIT 1").fetchone()
            ea = db.execute("INSERT INTO tournament_entries (tournament_id, player_id, team_name, team_id, created_at) "
                            "VALUES (?, ?, 'Grécia', ?, ?)", (t, self.tieres, greece["id"] if greece else None, now())).lastrowid
            eb = db.execute("INSERT INTO tournament_entries (tournament_id, player_id, team_name, created_at) "
                            "VALUES (?, ?, 'Croácia', ?)", (t, self.anders, now())).lastrowid
            stage = db.execute("INSERT INTO tournament_stages (tournament_id, seq, kind, name, created_at) "
                               "VALUES (?, 1, 'knockout', 'Final', ?)", (t, now())).lastrowid
            tie = db.execute("INSERT INTO tournament_ties (stage_id, round, position, legs, entry_a, entry_b) "
                             "VALUES (?, 1, 1, 2, ?, ?)", (stage, eb, ea)).lastrowid
            legs = []
            for leg, (home, away) in enumerate(((eb, ea), (ea, eb)), 1):
                legs.append(db.execute(
                    "INSERT INTO tournament_matches (stage_id, tie_id, round, leg, home_entry_id, away_entry_id, created_at, "
                    "updated_at) VALUES (?, ?, 1, ?, ?, ?, ?, ?)", (stage, tie, leg, home, away, now(), now())).lastrowid)
            db.commit()
            return legs

    def test_tournament_ida_then_volta(self):
        ida, volta = self.make_tournament()
        # CAN-like: a tabela da ISO diz FINLAND/CROACIA, mas a inscrição manda.
        self.post(state(goals=(4, 4), names=("FINLAND", "CROACIA"), v=2))
        first = self.rows("SELECT * FROM live_matches")[0]
        self.assertEqual(first["tournament_match_id"], ida)
        html = self.cards()
        self.assertIn('<span class="live-context-line">Euro WE Camp</span><span class="live-context-line">Final: Ida</span>', html)
        self.assertIn("Grécia", html)
        self.assertNotIn("Finland", html)
        learned = self.rows("SELECT * FROM iso_team_slots WHERE slot = 16")[0]
        self.assertEqual((learned["name"], learned["source"], learned["ram_name"]), ("Grécia", "aprendido", "FINLAND"))
        self.post(state(period=1, clock=0, goals=(4, 4), final=True))
        self.post(state(kickoff=64201, goals=(0, 1)))
        second = self.rows("SELECT * FROM live_matches ORDER BY id")[1]
        self.assertEqual(second["tournament_match_id"], volta)
        self.assertIn('<span class="live-context-line">Euro WE Camp</span><span class="live-context-line">Final: Volta</span>', self.cards())
        tournament_id = self.rows("SELECT id FROM tournaments")[0]["id"]
        self.assertIn("Euro WE Camp", self.cards(campeonato=tournament_id))
        self.assertIn("Euro 2004", self.cards())  # jogo base do campeonato
        profile = self.rows("SELECT * FROM iso_profiles")[0]
        self.assertEqual((profile["tournament_id"], profile["source"]), (tournament_id, "aprendido"))
        # Partida livre depois (amistoso/ISO): o slot aprendido dá o nome, a ISO dá o jogo e o campeonato.
        self.post(state(kickoff=99000, goals=(0, 0)), players="TIERES,outro")
        html = self.cards(jogador="outro")
        self.assertIn("Grécia", html)
        self.assertIn("Partida livre", html)
        self.assertIn("Euro 2004", html)
        self.assertIn("Euro WE Camp", html)
        # Campeonato = só os jogos dele (pelo id - link da tabela - ou pelo nome digitado);
        # as opções fixas: Rankeado (campeonatos e amistosos rankeados), Amistoso e Partida livre.
        count = lambda **params: self.cards(**params).count('<article class="live-card')  # noqa: E731
        self.assertEqual(count(campeonato=tournament_id), 2)
        self.assertEqual(count(campeonato=tournament_id, recentes="1"), 2)
        self.assertEqual((count(campeonato="Euro WE Camp"), count(campeonato="we camp"), count(campeonato="Copa X")),
                         (2, 2, 0))
        self.assertEqual((count(campeonato="Rankeado"), count(campeonato="amistoso"), count(campeonato="Partida livre")),
                         (2, 0, 1))
        self.assertIn("outro", self.cards(campeonato="partidas livres"))
        page = self.app.test_client().get("/ao-vivo?campeonato=%d" % tournament_id).get_data(as_text=True)
        self.assertIn('id="live-campeonato" value="Euro WE Camp"', page)  # o id vira o nome no campo
        self.assertIn('data-fixed="[&#34;Rankeado&#34;, &#34;Amistoso&#34;, &#34;Partida livre&#34;]"', page)
        self.assertIn('data-options="[&#34;Euro WE Camp&#34;]"', page)
        self.assertIn("Limpar filtro", page)

    def make_league(self):
        """Pontos corridos em andamento, 3 inscritos: TIERES x ANDERSHOW na rodada 1."""
        with self.app.app_context():
            db = get_db()
            third = add_player(db, "TERCEIRO")
            game = db.execute("SELECT id FROM game_titles WHERE code = 'we2002'").fetchone()["id"]
            t = db.execute("INSERT INTO tournaments (slug, name, game_title_id, organizer_id, format, status, max_players, "
                           "settings_json, created_at, updated_at) VALUES ('liga-1', 'Liga WE Camp', ?, ?, 'league', 'running', 4, "
                           "'{\"legs\": 1}', ?, ?)",
                           (game, self.tieres, now(), now())).lastrowid
            entries = [db.execute("INSERT INTO tournament_entries (tournament_id, player_id, team_name, created_at) "
                                  "VALUES (?, ?, ?, ?)", (t, player, team, now())).lastrowid
                       for player, team in ((self.tieres, "Grécia"), (self.anders, "Croácia"), (third, "Itália"))]
            stage = db.execute("INSERT INTO tournament_stages (tournament_id, seq, kind, name, created_at) "
                               "VALUES (?, 1, 'league', 'Liga', ?)", (t, now())).lastrowid
            group = db.execute("INSERT INTO tournament_groups (stage_id, name, seq) VALUES (?, 'Liga', 1)", (stage,)).lastrowid
            for order, entry in enumerate(entries):
                db.execute("INSERT INTO tournament_group_members (group_id, entry_id, draw_order) VALUES (?, ?, ?)",
                           (group, entry, order))
            # Mandante no campeonato = ANDERSHOW, mas no jogo o LOCAL é o TIERES (controle 1).
            db.execute("INSERT INTO tournament_matches (stage_id, group_id, round, home_entry_id, away_entry_id, "
                       "created_at, updated_at) VALUES (?, ?, 1, ?, ?, ?, ?)", (stage, group, entries[1], entries[0], now(), now()))
            db.commit()
            return t, group, entries

    def table(self):
        return self.app.test_client().get("/torneios/liga-1/tabela-ao-vivo").get_data(as_text=True)

    def test_league_table_shows_the_live_score(self):
        t, group, (tieres, anders, third) = self.make_league()
        page = self.app.test_client().get("/torneios/liga-1").get_data(as_text=True)
        self.assertIn('data-live-stage=', page)
        for tab in ("tabela", "geral", "jogos"):  # sem card do Ao vivo na página do torneio
            self.assertNotIn("data-live-section", self.app.test_client().get("/torneios/liga-1?aba=" + tab).get_data(as_text=True))
        self.assertNotIn("live-mini", page)
        self.assertNotIn("standings-live", page)
        self.post(state(goals=(1, 0)))  # LOCAL = TIERES (Grécia), visitante no campeonato
        live_id = self.rows("SELECT id FROM live_matches")[0]["id"]
        html = self.table()
        self.assertIn('<a class="standings-live" href="/ao-vivo?campeonato=%d"' % t, html)
        self.assertIn('<a class="live-mini win" href="/ao-vivo?partida=%d" title="Jogando agora: ver a partida no Ao vivo">1-0</a>' % live_id, html)
        self.assertIn('<a class="live-mini loss" href="/ao-vivo?partida=%d" title="Jogando agora: ver a partida no Ao vivo">0-1</a>' % live_id, html)
        # A classificação já soma o jogo, em amarelo, com a legenda.
        first_row = html[html.index("<tbody>"):].split("</tr>")[0]
        self.assertIn("provisional", first_row)
        self.assertIn("Grécia", first_row)
        self.assertIn("<td><strong>3</strong></td>", first_row)
        self.assertIn("em laranja", html)
        self.assertIn("24 h depois do jogo", html)
        self.assertIn('<span class="f-V prov">V</span>', html)
        # Aba Jogos e página do jogo: o placar ao vivo (mandante ANDERSHOW: 0 x 1), em laranja,
        # "Ao vivo" com link para a partida e a legenda.
        games = self.app.test_client().get("/torneios/liga-1?aba=jogos").get_data(as_text=True)
        self.assertIn('<a class="match-live standings-live" href="/ao-vivo?partida=%d"' % live_id, games)
        self.assertIn('score-reported score-live', games)
        self.assertIn("<strong>0 x 1</strong>", games)
        self.assertIn("em laranja", games)
        match_id = self.rows("SELECT id FROM tournament_matches")[0]["id"]
        detail = self.app.test_client().get("/torneios/liga-1/jogos/%d" % match_id).get_data(as_text=True)
        self.assertIn("<strong>0 x 1</strong>", detail)
        self.assertIn("Ao vivo agora", detail)
        self.assertIn('href="/ao-vivo?partida=%d"' % live_id, detail)
        self.assertIn("em laranja", detail)
        # O card do Ao vivo leva à aba Tabela do torneio.
        self.assertIn('href="/torneios/liga-1?aba=tabela"', self.cards())
        # O placar leva ao Ao vivo filtrado naquela partida.
        self.assertEqual(self.cards(partida=str(live_id)).count('<article class="live-card'), 1)
        self.assertEqual(self.cards(partida="999").count('<article class="live-card'), 0)
        filtered = self.app.test_client().get("/ao-vivo?partida=%d" % live_id).get_data(as_text=True)
        self.assertIn("Mostrando só a partida", filtered)
        self.assertIn('<a class="button" href="/ao-vivo">Ver todas</a>', filtered)  # botão, não link solto
        # Sem sinal há mais de 2 minutos: some da tabela (e da conta).
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE live_matches SET updated_at = ?", ((datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat(),))
            db.commit()
        html = self.table()
        self.assertNotIn("live-mini", html)
        self.assertNotIn("provisional", html)
        self.post(state(goals=(1, 1), frame=20500))
        self.assertIn('<a class="live-mini draw"', self.table())
        self.assertNotIn("TERCEIRO</small></span></span><a", self.table())

    def finish_live(self, goals=(2, 1), test=False, other_final=None):
        """Partida ao vivo da liga até o fim (os 2 PCs), encerrada há 2 minutos."""
        self.post(state(goals=goals), test=test)
        self.post(state(goals=goals, period=1, clock=0, final=True, frame=90000), test=test)
        self.post(state(goals=other_final or goals, period=1, clock=0, final=True, frame=90000), reporter="ANDERSHOW", test=test)
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE live_matches SET finished_at = ?", ((datetime.now(timezone.utc) - timedelta(minutes=2)).replace(microsecond=0).isoformat(),))
            db.commit()
        self.cards()  # reap -> report_finished

    def test_games_tab_filter_by_player_or_team(self):
        t, group, (tieres, anders, third) = self.make_league()
        client = self.app.test_client()
        games = client.get("/torneios/liga-1?aba=jogos").get_data(as_text=True)
        # Um inscrito por opção: foto, escudo, time e nick; a busca vale para o time e o nick.
        self.assertIn('data-match-filter', games)
        self.assertEqual(games.count('id="filtro-jogador-op-'), 3)
        self.assertIn('data-value="Grécia · TIERES" data-search="Grécia TIERES"', games)
        self.assertIn('id="filtro-jogador" value=""', games)
        # Cada linha de jogo diz quem joga (static/js/match-filter.js esconde as outras).
        self.assertIn('data-entries="%d %d"' % (anders, tieres), games)
        # ?jogador=<inscrição> no link: já vem escolhido; valor inválido é ignorado.
        chosen = client.get("/torneios/liga-1?aba=jogos&jogador=%d" % anders).get_data(as_text=True)
        self.assertIn('id="filtro-jogador" value="Croácia · ANDERSHOW"', chosen)
        self.assertIn('name="jogador" value="%d" data-user-id' % anders, chosen)
        self.assertIn('id="filtro-jogador" value=""',
                      client.get("/torneios/liga-1?aba=jogos&jogador=abc").get_data(as_text=True))

    def test_cards_from_the_game_break_a_tie_in_the_table(self):
        from app.tournament import reports, store
        t, group, (tieres, anders, third) = self.make_league()

        def with_cards(st):
            data = json.loads(st)
            data["teams"][0]["cards"] = [["Karagounis", 30, "y"], ["Karagounis", 60, "y2"]]  # TIERES (LOCAL)
            data["teams"][1]["cards"] = [["J.Leko", 70, "y"]]
            return json.dumps(data)
        self.post(with_cards(state(goals=(1, 1))))
        for reporter in ("TIERES", "ANDERSHOW"):
            self.post(with_cards(state(goals=(1, 1), period=1, clock=0, final=True, frame=90000)), reporter=reporter)
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE live_matches SET finished_at = ?",
                       ((datetime.now(timezone.utc) - timedelta(minutes=2)).replace(microsecond=0).isoformat(),))
            db.commit()
        self.cards()  # reap -> report_finished
        with self.app.app_context():
            db = get_db()
            stage = db.execute("SELECT stage_id FROM tournament_groups WHERE id = ?", (group,)).fetchone()[0]
            # Reportado, ainda sem confirmar: os cartões não contam (empate na ordem do sorteio).
            self.assertEqual([row["entry_id"] for row in store.group_tables(db, stage)[0][1]], [tieres, anders, third])
            reports.auto_confirm(db, at=datetime.now(timezone.utc) + timedelta(hours=25))
            db.commit()
            table = store.group_tables(db, stage)[0][1]
        # 1 x 1, tudo igual: TIERES tem 3 pontos de cartão (expulso por 2 amarelos), ANDERSHOW 1.
        self.assertEqual([row["entry_id"] for row in table], [anders, tieres, third])
        self.assertEqual([(row["yellow"], row["red"], row["discipline"]) for row in table], [(1, 0, 1), (2, 1, 3), (0, 0, 0)])
        html = self.app.test_client().get("/torneios/liga-1?aba=tabela").get_data(as_text=True)
        self.assertIn('<span class="card-chip card-r" title="1 vermelho(s)">1</span>', html)
        self.assertIn("Desempate: vitórias, saldo, gols pró, confronto direto, cartões", html)
        # Placar corrigido à mão (outro que o lido do jogo): os cartões lidos não valem.
        with self.app.app_context():
            db = get_db()
            match_id = db.execute("SELECT id FROM tournament_matches").fetchone()[0]
            reports.resolve(db, store.get_tournament(db, t), match_id, (2, 1, None, None))
            db.commit()
            self.assertEqual(store.group_tables(db, stage)[0][1][0]["discipline"], 0)

    def player(self, player_id):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["player_id"] = player_id
            sess["csrf_token"] = CSRF
        return client

    def test_card_confirm_and_contest_buttons_for_a_championship_game(self):
        """Card do Ao vivo de jogo de campeonato reportado: Confirmar/Contestar para quem
        joga e ainda não respondeu; confirmar pelo card (JSON + toast) tira os botões e põe o
        selo verde "TIERES confirmou" embaixo do status, para todos."""
        t, group, (tieres, anders, third) = self.make_league()
        self.finish_live(goals=(2, 1))
        live_id = self.rows("SELECT id FROM live_matches")[0]["id"]
        match_id = self.rows("SELECT id FROM tournament_matches")[0]["id"]
        me = self.player(self.tieres)
        # A página do jogo tem a janela que o "#contestar" do card abre (dialogs.js).
        page = me.get("/torneios/liga-1/jogos/%d" % match_id).get_data(as_text=True)
        self.assertIn('data-dialog="contestar"', page)
        self.assertIn('id="contestar"', page)
        html = self.cards(me)
        self.assertIn('data-live-confirm="/ao-vivo/%d/confirmar"' % live_id, html)
        self.assertIn('href="/torneios/liga-1/jogos/%d#contestar" title="Contestar o placar"' % match_id, html)
        # Na linha de botões embaixo do placar (depois dele, antes dos gols), só com o texto.
        actions = html[html.index('class="live-actions"'):html.index('class="live-card-foot"')]
        self.assertLess(html.index('class="live-score"'), html.index('class="live-actions"'))
        self.assertIn('class="live-confirm"', actions)
        self.assertIn('aria-label="Contestar o placar"><span class="live-act-text">Contestar</span>', actions)
        self.assertIn('aria-label="Confirmar o placar"><span class="live-act-text">Confirmar</span>', actions)
        self.assertNotIn('aria-hidden', actions)  # sem ícone
        self.assertNotIn("data-live-confirm", self.cards())  # quem não está logado
        self.assertNotIn("data-live-confirm", self.cards(self.player(third)))  # quem não joga
        self.assertNotIn("live-confirmed-by", html)  # ninguém confirmou ainda
        reply = me.post("/ao-vivo/%d/confirmar" % live_id, data={"csrf_token": CSRF})
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(reply.json["message"], "Obrigado por confirmar a partida Grécia x Croácia")
        self.assertEqual(reply.json["url"], "/torneios/liga-1/jogos/%d" % match_id)
        self.assertEqual(reply.json["confirmed_by"], ["TIERES"])
        html = self.cards(me)
        self.assertNotIn("data-live-confirm", html)
        self.assertNotIn("Você confirmou</span></a>", html)  # sem o botão "Você confirmou"
        self.assertNotIn('class="live-actions"', html)  # nenhum botão: sem a linha
        self.assertIn('<span class="badge live-confirmed-by" title="TIERES confirmou o placar desta partida">TIERES confirmou</span>', html)
        # O selo, para todos: o visitante e o adversário (que ainda tem os botões).
        self.assertIn('>TIERES confirmou</span>', self.cards())
        self.assertIn("TIERES confirmou</span>", self.cards(self.player(self.anders)))
        self.assertIn("data-live-confirm", self.cards(self.player(self.anders)))
        self.assertEqual(me.post("/ao-vivo/%d/confirmar" % live_id, data={"csrf_token": CSRF}).status_code, 400)
        self.assertEqual(self.rows("SELECT status FROM tournament_matches")[0]["status"], "reported")
        # O adversário confirma pelo card: o jogo fecha e os botões somem.
        other = self.player(self.anders)
        self.assertEqual(other.post("/ao-vivo/%d/confirmar" % live_id, data={"csrf_token": CSRF}).json["ok"], 1)
        self.assertEqual(self.rows("SELECT status FROM tournament_matches")[0]["status"], "confirmed")
        self.assertNotIn('class="live-confirm"', self.cards(other))
        self.assertNotIn("live-actions", self.cards(other))  # sem botão nenhum: sem a linha
        # O jogo fechado mantém os selos, um por jogador, na ordem em que confirmaram.
        html = self.cards()
        self.assertLess(html.index(">TIERES confirmou</span>"), html.index(">ANDERSHOW confirmou</span>"))
        # Sem o token do formulário: recusado.
        self.assertEqual(self.player(self.tieres).post("/ao-vivo/%d/confirmar" % live_id).status_code, 400)

    def test_card_confirm_for_friendly_games(self):
        """Amistoso sem placar agregado: cada partida confirmada pelo card (friendly.confirm_game);
        com placar agregado, depois de reportado, o card confirma o amistoso inteiro."""
        with self.app.app_context():
            db = get_db()
            fid = db.execute("INSERT INTO friendly_matches (home_id, away_id, status, created_at, updated_at) "
                             "VALUES (?, ?, 'accepted', ?, ?)", (self.tieres, self.anders, now(), now())).lastrowid
            db.commit()
        self.play(1000, (2, 1))
        self.post(state(kickoff=40000, goals=(0, 0)))  # o 2º ainda rolando: sem botões nele
        live = [r["id"] for r in self.rows("SELECT id FROM live_matches ORDER BY id")]
        me = self.player(self.tieres)
        html = self.cards(me)
        self.assertEqual(html.count("data-live-confirm="), 1)
        self.assertIn('href="/torneios/amistosos/%d" title="Contestar o placar"' % fid, html)  # sessão aberta: sem a janela
        reply = me.post("/ao-vivo/%d/confirmar" % live[0], data={"csrf_token": CSRF})
        self.assertEqual(reply.json["message"], "Obrigado por confirmar a partida TIERES x ANDERSHOW")
        self.assertEqual(tuple(self.rows("SELECT live_match_id, player_id FROM friendly_game_confirms")[0]),
                         (live[0], self.tieres))
        self.assertIn('>TIERES confirmou</span>', self.cards(me))
        # Placar agregado: depois de reportado, o card confirma o amistoso inteiro (o 1º dos dois).
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE friendly_matches SET aggregate = 1 WHERE id = ?", (fid,))
            db.commit()
        self.post(state(kickoff=40000, goals=(0, 0), period=1, clock=0, final=True, frame=90000))
        self.play(40000, (0, 0))
        self.end_session()
        self.cards()
        self.assertEqual(self.rows("SELECT status FROM friendly_matches WHERE id = ?", fid)[0]["status"], "reported")
        html = self.cards(me)
        self.assertIn('href="/torneios/amistosos/%d#rejeitar-%d" title="Contestar o placar"' % (fid, fid), html)
        reply = me.post("/ao-vivo/%d/confirmar" % live[0], data={"csrf_token": CSRF})
        self.assertEqual(reply.json["message"], "Obrigado por confirmar o amistoso TIERES x ANDERSHOW")
        self.assertEqual(self.rows("SELECT first_confirmed_by FROM friendly_matches WHERE id = ?", fid)[0][0], self.tieres)
        self.assertEqual(self.cards(me).count('>TIERES confirmou</span>'), 2)  # os dois cards do amistoso

    def test_finished_match_becomes_the_report_and_confirms_in_24h(self):
        from app.tournament import reports, store
        t, group, (tieres, anders, third) = self.make_league()
        self.finish_live(goals=(2, 1))
        match = self.rows("SELECT * FROM tournament_matches WHERE status != 'confirmed'")[0]
        live = self.rows("SELECT * FROM live_matches")[0]
        self.assertEqual((match["status"], match["reported_by_entry_id"], match["reported_at"]),
                         ("reported", None, live["finished_at"]))
        self.assertEqual(live["game_report"], "reportado")
        report = self.rows("SELECT * FROM match_reports WHERE match_id = ?", match["id"])[0]
        # Mandante no campeonato = ANDERSHOW (Croácia): 1 x 2.
        self.assertEqual((report["action"], report["home_goals"], report["away_goals"], report["entry_id"]), ("report", 1, 2, None))
        self.assertIn("RetroArch TIERES", report["comment"])
        # Tabela: conta o placar reportado, em laranja.
        self.assertIn("em laranja", self.table())
        # Página do jogo: placar lido do jogo, qualquer um dos dois confirma ou contesta.
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["player_id"] = self.anders
        html = client.get("/torneios/liga-1/jogos/%d" % match["id"]).get_data(as_text=True)
        self.assertIn("Placar lido do jogo", html)
        self.assertIn("O jogo terminou 1 x 2", html)
        self.assertIn("Confirmar este placar", html)
        # "Não aceitar o placar" à esquerda do confirmar, abrindo a janela com o motivo obrigatório.
        self.assertIn('<button type="button" class="secondary" data-dialog="contestar">Não aceitar o placar</button><form', html)
        self.assertIn('<dialog class="form-dialog" id="contestar"', html)
        self.assertIn('name="comment" rows="3" minlength="3" maxlength="500" required', html)
        # Os dois confirmam: o primeiro só marca a confirmação dele.
        with self.app.app_context():
            db = get_db()
            tournament = store.get_tournament(db, t)
            self.assertFalse(reports.confirm(db, tournament, match["id"], self.anders))
            db.commit()
            with self.assertRaises(store.TournamentError):
                reports.confirm(db, tournament, match["id"], self.anders)
        self.assertEqual(self.rows("SELECT status FROM tournament_matches WHERE id = ?", match["id"])[0]["status"], "reported")
        html = client.get("/torneios/liga-1/jogos/%d" % match["id"]).get_data(as_text=True)
        self.assertIn("Você confirmou o placar 1 x 2", html)
        self.assertNotIn("Confirmar este placar", html)
        other = self.app.test_client()
        with other.session_transaction() as sess:
            sess["player_id"] = self.tieres
        page = other.get("/torneios/liga-1/jogos/%d" % match["id"]).get_data(as_text=True)
        self.assertIn("o adversário já confirmou", page)
        self.assertIn("Confirmar este placar", page)
        mine = other.get("/torneios/meus-jogos").get_data(as_text=True)
        self.assertIn("Esperando você (1)", mine)
        self.assertIn("Confirme o placar do adversário", mine)
        self.assertIn('data-dialog="contestar-%d">Não aceitar o placar</button>' % match["id"], mine)
        self.assertIn('<input type="hidden" name="voltar" value="meus-jogos">', mine)
        waiting = client.get("/torneios/meus-jogos").get_data(as_text=True)
        self.assertNotIn("Esperando você", waiting)  # já confirmou: falta o adversário, nada para ele fazer
        # Sem a 2ª confirmação: confirmado sozinho 24 h depois do fim do jogo.
        with self.app.app_context():
            db = get_db()
            self.assertEqual(reports.auto_confirm(db, at=datetime.now(timezone.utc) + timedelta(hours=23)), 0)
            self.assertEqual(reports.auto_confirm(db, at=datetime.now(timezone.utc) + timedelta(hours=24, minutes=1)), 1)
        done = self.rows("SELECT * FROM tournament_matches WHERE id = ?", match["id"])[0]
        self.assertEqual((done["status"], done["home_goals"], done["away_goals"]), ("confirmed", 1, 2))
        self.assertNotIn("em laranja", self.table())

    def test_game_report_needs_both_confirmations(self):
        from app.tournament import reports, store
        t, group, entries = self.make_league()
        self.finish_live(goals=(2, 1))
        match_id = self.rows("SELECT id FROM tournament_matches WHERE status = 'reported'")[0]["id"]
        with self.app.app_context():
            db = get_db()
            tournament = store.get_tournament(db, t)
            self.assertFalse(reports.confirm(db, tournament, match_id, self.tieres))
            self.assertTrue(reports.confirm(db, tournament, match_id, self.anders))
            db.commit()
        done = self.rows("SELECT * FROM tournament_matches WHERE id = ?", match_id)[0]
        self.assertEqual((done["status"], done["home_goals"], done["away_goals"]), ("confirmed", 1, 2))

    def test_game_report_can_be_disputed_and_accepted_by_the_other(self):
        from app.tournament import reports, store
        t, group, (tieres, anders, third) = self.make_league()
        self.finish_live(goals=(2, 1))
        match_id = self.rows("SELECT id FROM tournament_matches WHERE status = 'reported'")[0]["id"]
        with self.app.app_context():
            db = get_db()
            tournament = store.get_tournament(db, t)
            reports.dispute(db, tournament, match_id, self.anders, "foi 2 x 2", (2, 2, None, None))
            db.commit()
            with self.assertRaises(store.TournamentError):
                reports.accept_dispute(db, tournament, match_id, self.anders)  # quem contestou não aceita
            reports.accept_dispute(db, tournament, match_id, self.tieres)
            db.commit()
        done = self.rows("SELECT * FROM tournament_matches WHERE id = ?", match_id)[0]
        self.assertEqual((done["status"], done["home_goals"], done["away_goals"]), ("confirmed", 2, 2))

    def test_no_game_report_for_tests_or_disagreeing_pcs(self):
        t, group, entries = self.make_league()
        self.finish_live(goals=(2, 1), other_final=(2, 2))
        self.assertEqual(self.rows("SELECT status FROM tournament_matches WHERE status != 'confirmed'")[0]["status"], "scheduled")
        self.assertEqual(self.rows("SELECT game_report FROM live_matches")[0]["game_report"], "os PCs discordam do placar")
        with self.app.app_context():
            db = get_db()
            db.execute("DELETE FROM live_matches")
            db.commit()
        self.finish_live(goals=(3, 0), test=True)
        self.assertEqual(self.rows("SELECT status FROM tournament_matches WHERE status != 'confirmed'")[0]["status"], "scheduled")
        self.assertIsNone(self.rows("SELECT game_report FROM live_matches")[0]["game_report"])

    def test_extra_time_and_penalties_on_the_card(self):
        self.post(state(period=2, clock=3000, goals=(5, 5)))
        self.assertIn("Prorrogação · 1º tempo", self.cards())
        self.post(state(period=4, clock=0, goals=(5, 5), pens=(2, 1), frame=30000))
        html = self.cards()
        self.assertIn('title="Disputa de pênaltis: 2 × 1"', html)
        self.assertIn('live-clock on">Pênaltis<', html)
        self.assertNotIn("live-pk-ball", html)  # fork sem a lista de cobranças: só o placar

    def test_shootout_kicks_as_balls_on_the_card(self):
        def balls():
            return re.findall(r'live-pk-ball (\w+)', self.cards())
        # Fork novo: cada cobrança (1 convertida, 0 perdida); 5 bolas de cada lado, as que faltam brancas.
        self.post(dict_state(state(v=2, period=4, clock=0, goals=(3, 3), pens=(2, 1), frame=30000), pk=[[1, 1], [0, 1]]))
        self.assertEqual(balls(), ["goal", "goal"] + ["todo"] * 3 + ["miss", "goal"] + ["todo"] * 3)
        html = self.cards()
        self.assertIn("GRECIA: 1ª cobrança convertida", html)
        self.assertIn("CROACIA: 1ª cobrança perdida", html)
        # Lista que não serve (3 lados): só o placar.
        self.post(dict_state(state(v=2, period=4, clock=0, goals=(3, 3), pens=(3, 1), frame=30100), pk=[[1, 1, 1], [0, 1], [1]]))
        self.assertEqual(balls(), [])
        # Alternadas: uma bola a mais por rodada, nos dois lados - a 6ª do VISITA, branca até a vez dele.
        self.post(dict_state(state(v=2, period=4, clock=0, goals=(3, 3), pens=(5, 4), frame=30900),
                             pk=[[1, 1, 1, 0, 1, 1], [0, 1, 1, 1, 1]]))
        self.assertEqual(balls(), ["goal"] * 3 + ["miss"] + ["goal"] * 2 + ["miss"] + ["goal"] * 4 + ["todo"])
        self.assertNotIn("live-win", self.cards())  # ao vivo: ainda sem vencedor
        self.post(dict_state(state(v=2, period=4, clock=0, goals=(3, 3), pens=(5, 4), frame=31000, final=True),
                             pk=[[1, 1, 1, 0, 1, 1], [0, 1, 1, 1, 1, 0]]))
        self.assertEqual(balls(), ["goal"] * 3 + ["miss"] + ["goal"] * 2 + ["miss"] + ["goal"] * 4 + ["miss"])
        # Encerrada: o placar de quem ganhou a disputa (LOCAL, 5 x 4) em verde, o grande e o dos pênaltis.
        html = self.cards()
        self.assertIn('<span class="live-win">3</span><span class="live-x">', html)
        self.assertIn('<span class="live-pens-n live-win">5</span>', html)
        self.assertIn('<span class="live-pens-n">4</span>', html)

    def test_second_leg_card_shows_the_aggregate(self):
        from app.tournament import store
        ida, volta = self.make_tournament()
        with self.app.app_context():
            db = get_db()
            # Ida: ANDERSHOW (mandante) 3 x 1 TIERES.
            store.record_result(db, store.get_tournament(db, self.rows("SELECT id FROM tournaments")[0]["id"]), ida, 3, 1)
            db.commit()
        self.post(state(goals=(1, 1)))  # volta: TIERES (LOCAL) 1 x 1 ANDERSHOW
        html = self.cards()
        self.assertIn("Final · Jogo 2 de 2", html)
        self.assertIn("Total com jogo de ida: 2 - 4", html)
        self.assertNotIn("ida não confirmada", html)

    def test_first_leg_card_shows_game_1_of_2(self):
        self.make_tournament()
        self.post(state(goals=(0, 0)))
        html = self.cards()
        self.assertIn("Final · Jogo 1 de 2", html)
        self.assertNotIn("Total com jogo de ida", html)

    def test_penalties_of_the_second_leg_do_not_decide_the_tie(self):
        """Pênaltis ligados no menu do jogo na volta: não entram no reporte (só os 90
        minutos valem); o confronto empatado ganha o jogo de desempate."""
        from app.tournament import store
        ida, volta = self.make_tournament()
        with self.app.app_context():
            db = get_db()
            store.record_result(db, store.get_tournament(db, self.rows("SELECT id FROM tournaments")[0]["id"]), ida, 1, 1)
            db.commit()
        # Volta: mandante TIERES (o LOCAL do jogo), 2 x 2 e 4 x 3 nos pênaltis.
        self.post(state(goals=(2, 2)))
        self.post(state(period=4, clock=0, goals=(2, 2), pens=(4, 3), final=True, frame=90000))
        self.assertEqual(self.rows("SELECT tournament_match_id FROM live_matches")[0]["tournament_match_id"], volta)
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE live_matches SET finished_at = ?",
                       ((datetime.now(timezone.utc) - timedelta(minutes=2)).replace(microsecond=0).isoformat(),))
            db.commit()
        cards = self.cards()
        self.assertIn('title="Disputa de pênaltis: 4 × 3"', cards)
        self.assertIn("Vale o placar dos 90 minutos: 2 x 2", cards)
        report = self.rows("SELECT * FROM match_reports WHERE match_id = ? AND action = 'report'", volta)[0]
        self.assertEqual((report["home_goals"], report["away_goals"], report["home_pens"], report["away_pens"]),
                         (2, 2, None, None))
        self.assertEqual(len(self.rows("SELECT id FROM tournament_matches WHERE decider IS NOT NULL")), 1)

    def test_tied_tie_sends_the_screen_notice(self):
        """O fim da volta que empata o agregado: a resposta ao DLL traz o aviso para a
        tela do jogo (notice1, notice2...), com o que fazer pela regra do campeonato."""
        from app.tournament import store
        ida, volta = self.make_tournament()
        final = lambda goals, frame=90000, **kw: state(goals=goals, period=1, clock=0, final=True, frame=frame, **kw)
        # A ida empatada não avisa nada: falta a volta.
        self.assertNotIn("notice", self.post(final((1, 1))).get_data(as_text=True))
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE live_matches SET tournament_match_id = NULL")  # a partida da ida já foi
            store.record_result(db, store.get_tournament(db, self.rows("SELECT id FROM tournaments")[0]["id"]), ida, 1, 1)
            db.commit()
        # Antes do fim, só o aviso do que a partida vale (context_screen_notice).
        self.assertIn("notice1=Partida valida pelo campeonato Euro WE Camp - mata-mata, jogo de volta\n",
                      self.post(state(goals=(2, 2), kickoff=95000, frame=100000)).get_data(as_text=True))
        reply = self.post(final((2, 2), kickoff=95000, frame=190000)).get_data(as_text=True)
        self.assertEqual(self.rows("SELECT tournament_match_id FROM live_matches ORDER BY id DESC")[0]["tournament_match_id"],
                         volta)
        self.assertIn("notice1=Mata-mata empatado no agregado (3 x 3).\n"
                      "notice2=Pela regra do campeonato, voltem ao menu e iniciem uma nova partida com:\n"
                      "notice3=Prorrogacao ON, Gol de ouro OFF, Penaltis ON.\n", reply)
        # Desempate só de pênaltis (opção 1): o caminho do modo Pênaltis.
        with self.app.app_context():
            get_db().execute("UPDATE tournaments SET settings_json = '{\"ko_tiebreak\": 1}'")
            get_db().commit()
        reply = self.post(final((2, 2), kickoff=95000, frame=190000)).get_data(as_text=True)
        self.assertIn("notice2=Pela regra do campeonato, voltem ao menu e iniciem a disputa de penaltis:\n"
                      "notice3=a 2a opcao da partida (Penaltis / Penales / Penalti).\n", reply)

    def test_untied_second_leg_has_no_screen_notice(self):
        from app.tournament import store
        ida, volta = self.make_tournament()
        with self.app.app_context():
            db = get_db()
            store.record_result(db, store.get_tournament(db, self.rows("SELECT id FROM tournaments")[0]["id"]), ida, 1, 1)
            db.commit()
        reply = self.post(state(goals=(2, 1), period=1, clock=0, final=True, frame=90000)).get_data(as_text=True)
        self.assertEqual(self.rows("SELECT tournament_match_id FROM live_matches")[0]["tournament_match_id"], volta)
        self.assertNotIn("notice", reply)

    def test_profile_from_iso_file_name(self):
        with self.app.app_context():
            db = get_db()
            game = db.execute("SELECT id FROM game_titles WHERE code = 'we2002'").fetchone()["id"]
            db.execute("INSERT INTO catalog_isos (name, game_title_id, original_filename, is_active, created_at, "
                       "updated_at) VALUES ('Euro', ?, 'Euro vs Copa America 2004.bin', 1, ?, ?)", (game, now(), now()))
            db.commit()
        self.post(state())
        html = self.cards()
        self.assertIn("Winning Eleven 2002", html)
        self.assertIn("images/games/", html)

    def add_catalog_iso(self, filename="Euro vs Copa America 2004.bin", image="euro.webp"):
        with self.app.app_context():
            db = get_db()
            game = db.execute("SELECT id FROM game_titles WHERE code = 'we2002'").fetchone()["id"]
            catalog = db.execute("INSERT INTO catalog_isos (name, game_title_id, image, original_filename, is_active, "
                                 "approved_at, created_at, updated_at) VALUES ('EUROCOPA 2004', ?, ?, ?, 1, ?, ?, ?)",
                                 (game, image, filename, now(), now(), now())).lastrowid
            db.commit()
        return catalog, game

    def test_old_games_use_the_base_national_team_and_flag(self):
        """WE3/WE4/WE2000/WE2001 (quase sem patch): o nome que o jogo mostra vira a
        seleção da base - nome e bandeira - e o slot da ISO aprende (vale para as
        partidas que já passaram); o WE2002 (patches) continua com o nome do jogo; o
        que o admin cadastrou não muda; as antigas se ajustam pelo learn_base_teams."""
        from app.live import learn_base_teams
        we4 = "SLPM_862.91"
        self.post(state(engine=we4, names=("Germany", "United Arab Emir"), slots=(7, 50), v=2))
        html = self.cards()
        self.assertIn("Alemanha", html)
        self.assertIn("Emirados Árabes Unidos", html)
        self.assertIn("/static/flags/de.svg", html)
        self.assertIn("/static/flags/ae.svg", html)
        slots = {r["slot"]: r for r in self.rows("SELECT s.*, t.name AS tname FROM iso_team_slots s "
                                                 "LEFT JOIN teams t ON t.id = s.team_id")}
        self.assertEqual((slots[7]["name"], slots[7]["tname"], slots[7]["source"]), ("Alemanha", "Alemanha", "aprendido"))
        # O WE2002 (com patch, o slot pode ser outro time): o nome do jogo, sem a base.
        with self.app.app_context():
            db = get_db()
            db.execute("DELETE FROM live_matches")
            db.execute("DELETE FROM iso_team_slots")
            db.commit()
        self.post(state(engine="SLPM_870.56", names=("Germany", "France"), slots=(7, 8), v=2))
        html = self.cards()
        self.assertNotIn("Alemanha", html)
        self.assertNotIn("/static/flags/de.svg", html)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM iso_team_slots WHERE team_id IS NOT NULL")[0][0], 0)
        # Partidas que já passaram (antes da regra): o migrate_db ajusta os slots; o do admin fica.
        with self.app.app_context():
            db = get_db()
            db.execute("DELETE FROM live_matches")
            db.execute("DELETE FROM iso_team_slots")
            db.commit()
        self.post(state(engine=we4, names=("Brazil", "Croacia"), slots=(40, 10), v=2))
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE iso_team_slots SET name = '', team_id = NULL, source = ''")
            db.execute("UPDATE iso_team_slots SET name = 'Time do admin', source = 'admin' WHERE slot = 10")
            self.assertEqual(learn_base_teams(db), 1)
            self.assertEqual(learn_base_teams(db), 0)  # de novo: nada a fazer
            db.commit()
        html = self.cards()
        self.assertIn("Brasil", html)
        self.assertIn("/static/flags/br.svg", html)
        self.assertIn("Time do admin", html)
        self.assertNotIn("Croácia", html)

    def test_card_shows_the_friendly_catalog_iso_image(self):
        """Amistoso com a ISO do cadastro escolhida no convite: o card mostra a imagem dela."""
        catalog, game = self.add_catalog_iso(filename="Outro nome.bin")
        with self.app.app_context():
            db = get_db()
            db.execute("INSERT INTO friendly_matches (home_id, away_id, status, iso_catalog_id, game_title_id, "
                       "created_at, updated_at) VALUES (?, ?, 'accepted', ?, ?, ?, ?)",
                       (self.tieres, self.anders, catalog, game, now(), now()))
            db.commit()
        self.post(state())
        html = self.cards()
        self.assertRegex(html, r'<img class="live-tournament" src="[^"]*euro\.webp" alt="EUROCOPA 2004"')
        # Embaixo do "Amistoso", só a ISO: o jogo base já está na capa ao lado.
        self.assertIn('<small><a href="/torneios/isos/%d">EUROCOPA 2004</a></small>' % catalog, html)
        self.assertNotIn("Winning Eleven 2002 ·", html)
        # ISO identificada: os logos, o nome e o arquivo levam à página da ISO.
        self.assertIn('<a href="/torneios/isos/%d" title="Ver a ISO EUROCOPA 2004">' % catalog, html)
        self.assertIn('·</span><a href="/torneios/isos/%d" title="Ver a ISO EUROCOPA 2004"><span class="fit"' % catalog, html)

    def test_card_shows_the_championship_image_or_else_the_catalog_iso(self):
        """Jogo de campeonato: a imagem do campeonato; sem ela, a da mesma ISO no cadastro."""
        self.make_tournament()
        self.add_catalog_iso()  # a mesma ISO (pelo nome do arquivo) no cadastro de amistosos
        self.post(state())
        self.assertIsNotNone(self.rows("SELECT tournament_match_id FROM live_matches")[0]["tournament_match_id"])
        self.assertRegex(self.cards(), r'<img class="live-tournament" src="[^"]*euro\.webp"')
        with self.app.app_context():
            get_db().execute("UPDATE tournaments SET image = 'camp.webp'")
            get_db().commit()
        html = self.cards()
        # Campeonato: os logos (a capa do jogo e a imagem dele) e o arquivo levam à página do campeonato.
        self.assertRegex(html, r'(?s)<a href="[^"]*/euro-1\?aba=tabela" title="Ver o campeonato Euro WE Camp">\s*'
                               r'<img class="live-game"[^>]*>\s*<img class="live-tournament" src="[^"]*camp\.webp" '
                               r'alt="Euro WE Camp"')
        self.assertRegex(html, r'·</span><a href="[^"]*/euro-1\?aba=tabela" title="Ver o campeonato Euro WE Camp">')
        self.assertNotIn("euro.webp", html)
        # Jogo de campeonato: o nome já está no título - não se repete embaixo dele.
        self.assertNotRegex(html, r'<small><a href="[^"]*/euro-1\?aba=tabela">Euro WE Camp</a></small>')

    def test_friendly_card_shows_the_championship_of_its_iso(self):
        """Amistoso com a ISO de um campeonato: o nome do campeonato embaixo de "Amistoso" -
        também para os dois jogadores, que têm o link do amistoso no título."""
        self.make_tournament()
        with self.app.app_context():
            db = get_db()
            t = db.execute("SELECT id, game_title_id FROM tournaments").fetchone()
            fid = db.execute("INSERT INTO friendly_matches (home_id, away_id, status, iso_tournament_id, game_title_id, "
                             "created_at, updated_at) VALUES (?, ?, 'accepted', ?, ?, ?, ?)",
                             (self.tieres, self.anders, t["id"], t["game_title_id"], now(), now())).lastrowid
            db.commit()
        self.post(state())
        self.assertEqual(self.rows("SELECT friendly_id FROM live_matches")[0]["friendly_id"], fid)
        name = r'<small><a href="[^"]*/euro-1\?aba=tabela">Euro WE Camp</a></small>'
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["player_id"] = self.tieres
        html = self.cards(client)
        self.assertRegex(html, r'<span class="live-context"><a href="[^"]*/amistosos/%d"><span class="live-context-line">Amistoso</span></a>' % fid)
        self.assertRegex(html, name)
        self.assertRegex(self.cards(), name)  # quem não joga: o título sem link, o nome embaixo

    def test_championship_iso_must_match(self):
        ida, volta = self.make_tournament()
        with self.app.app_context():
            db = get_db()
            t = db.execute("SELECT id FROM tournaments").fetchone()["id"]
            db.execute("INSERT INTO tournament_isos (tournament_id, stored_name, original_filename, file_size, md5, "
                       "archive_name, content_id, created_at, updated_at) VALUES (?, 'x.bin', 'Outra.bin', 1, 'm', "
                       "'torneios/x/Outra.bin', '11111111:10', ?, ?)", (t, now(), now()))
            db.commit()
        self.post(state())  # BA9BDE21:1C473F60 não é a ISO do campeonato
        self.assertIsNone(self.rows("SELECT tournament_match_id FROM live_matches")[0]["tournament_match_id"])
        self.assertIn("Partida livre", self.cards())
        # O admin liga esta ISO (outra versão) ao campeonato: o próximo informe já liga a partida.
        self.admin().post("/admin/ao-vivo/times", data={"csrf_token": CSRF, "content_id": "BA9BDE21:1C473F60",
                                                        "acao": "perfil", "tournament_id": str(t)})
        self.post(state(frame=20100))
        self.assertEqual(self.rows("SELECT tournament_match_id FROM live_matches")[0]["tournament_match_id"], ida)
        # Com a ISO certa (content_id dela), liga sem precisar do admin.
        with self.app.app_context():
            db = get_db()
            db.execute("DELETE FROM iso_profiles")
            db.execute("UPDATE tournament_isos SET content_id = 'ba9bde21:1c473f60'")
            db.commit()
        # (o jogo de ida termina antes; partida nova sem o fim da anterior = jogar de novo o mesmo jogo)
        self.post(state(frame=90000, period=1, clock=0, final=True))
        self.post(state(kickoff=64000))
        second = self.rows("SELECT * FROM live_matches ORDER BY id")[1]
        self.assertEqual(second["tournament_match_id"], volta)

    def test_two_open_friendlies_each_game_goes_to_its_iso(self):
        """Dois amistosos aceitos entre os dois (um sem ISO, mais antigo, e um com a ISO da
        partida): a partida vai para o da ISO exata."""
        with self.app.app_context():
            db = get_db()
            game = db.execute("SELECT id FROM game_titles WHERE code = 'we2002'").fetchone()["id"]
            loose = db.execute("INSERT INTO friendly_matches (home_id, away_id, status, created_at, updated_at) "
                               "VALUES (?, ?, 'accepted', ?, ?)", (self.tieres, self.anders, now(), now())).lastrowid
            catalog = db.execute("INSERT INTO catalog_isos (name, game_title_id, original_filename, content_id, is_active, "
                                 "created_at, updated_at) VALUES ('Euro', ?, 'Euro.bin', 'ba9bde21:1c473f60', 1, ?, ?)",
                                 (game, now(), now())).lastrowid
            euro = db.execute("INSERT INTO friendly_matches (home_id, away_id, status, iso_catalog_id, game_title_id, "
                              "created_at, updated_at) VALUES (?, ?, 'accepted', ?, ?, ?, ?)",
                              (self.anders, self.tieres, catalog, game, now(), now())).lastrowid
            db.commit()
        self.post(state())  # BA9BDE21:1C473F60 = a ISO do amistoso "Euro"
        self.assertEqual(self.rows("SELECT friendly_id FROM live_matches")[0]["friendly_id"], euro)
        self.post(dict_state(state(kickoff=40000), content="11111111:10"))  # outra ISO: o sem ISO
        self.assertEqual(self.rows("SELECT friendly_id FROM live_matches ORDER BY id")[1]["friendly_id"], loose)

    def test_friendly_iso_must_match(self):
        with self.app.app_context():
            db = get_db()
            game = db.execute("SELECT id FROM game_titles WHERE code = 'we2002'").fetchone()["id"]
            catalog = db.execute("INSERT INTO catalog_isos (name, game_title_id, original_filename, content_id, is_active, "
                                 "created_at, updated_at) VALUES ('Euro', ?, 'Euro.bin', '22222222:20', 1, ?, ?)",
                                 (game, now(), now())).lastrowid
            db.execute("INSERT INTO friendly_matches (home_id, away_id, status, iso_catalog_id, game_title_id, created_at, "
                       "updated_at) VALUES (?, ?, 'accepted', ?, ?, ?, ?)", (self.anders, self.tieres, catalog, game,
                                                                              now(), now()))
            db.commit()
        self.post(state())
        self.assertIsNone(self.rows("SELECT friendly_id FROM live_matches")[0]["friendly_id"])
        with self.app.app_context():
            get_db().execute("UPDATE catalog_isos SET content_id = 'BA9BDE21:1C473F60'")
            get_db().commit()
        self.post(state(frame=20100))
        self.assertIsNotNone(self.rows("SELECT friendly_id FROM live_matches")[0]["friendly_id"])
        self.assertIn("Amistoso", self.cards())

    def test_logos_from_the_exact_iso(self):
        with self.app.app_context():
            db = get_db()
            game = db.execute("SELECT id FROM game_titles WHERE code = 'we2002'").fetchone()["id"]
            db.execute("INSERT INTO catalog_isos (name, game_title_id, original_filename, content_id, is_active, "
                       "created_at, updated_at) VALUES ('Euro', ?, 'nome diferente.bin', 'BA9BDE21:1C473F60', 1, ?, ?)",
                       (game, now(), now()))
            db.commit()
        self.post(state())
        self.assertIn("Winning Eleven 2002", self.cards())
        page = self.admin().get("/admin/ao-vivo/times").get_data(as_text=True)
        self.assertIn("É a ISO de amistoso Euro", page)

    def test_engine_gives_the_base_game(self):
        self.post(state(engine="SLPM_862.91"))
        self.assertIn("Winning Eleven 4", self.cards())

    def test_we3_engine_gives_we3_final_version(self):
        self.post(state(engine="SLPM_861.62"))
        self.assertIn("Winning Eleven 3: Final Version", self.cards())

    def test_jleague_2001_engine_gives_its_base_game(self):
        self.post(state(engine="SLPM_868.35"))
        cards = self.cards()
        self.assertIn("J.League Winning Eleven 2001", cards)
        self.assertIn("images/games/we2001.svg", cards)

    def test_we2000_u23_engine_gives_its_base_game(self):
        self.post(state(engine="SLPM_866.00"))
        cards = self.cards()
        self.assertIn("Winning Eleven 2000 U-23", cards)
        self.assertIn("images/games/we2000u23.svg", cards)

    def test_new_kickoff_abandons_the_open_match(self):
        self.post(state(period=1, clock=12000, goals=(1, 0)))  # WE4: saíram pelo menu de pausa
        self.post(state(kickoff=62550, goals=(0, 0)))
        first, second = self.rows("SELECT status FROM live_matches ORDER BY id")
        self.assertEqual((first["status"], second["status"]), ("abandoned", "live"))
        self.assertIn("Interrompido", self.cards())
        # Um informe atrasado do outro PC sobre a partida abandonada não a reabre.
        self.post(state(period=1, clock=11900, goals=(1, 0), frame=20030), reporter="ANDERSHOW")
        self.assertEqual(self.rows("SELECT status FROM live_matches ORDER BY id")[0]["status"], "abandoned")

    def test_only_the_five_base_games(self):
        rows = self.rows("SELECT code FROM game_titles WHERE is_active = 1 ORDER BY year")
        self.assertEqual([r["code"] for r in rows], ["we3fv", "we4", "we2000u23", "we2001", "we2002"])

    def test_simulation_does_not_take_the_real_leg(self):
        ida, volta = self.make_tournament()
        self.post(state(), test=True)
        self.assertEqual(self.rows("SELECT tournament_match_id FROM live_matches")[0]["tournament_match_id"], ida)
        self.assertEqual(self.rows("SELECT source FROM iso_team_slots WHERE slot = 16")[0]["source"], "")
        self.post(state(kickoff=5000))
        real = self.rows("SELECT * FROM live_matches WHERE is_test = 0")[0]
        self.assertEqual(real["tournament_match_id"], ida)

    def test_friendly_context(self):
        with self.app.app_context():
            db = get_db()
            db.execute("INSERT INTO friendly_matches (home_id, away_id, status, created_at, updated_at) "
                       "VALUES (?, ?, 'accepted', ?, ?)", (self.anders, self.tieres, now(), now()))
            db.commit()
        self.post(state())
        friendly_id = self.rows("SELECT friendly_id FROM live_matches")[0]["friendly_id"]
        self.assertIsNotNone(friendly_id)
        self.assertIn("Amistoso", self.cards())
        # A página do amistoso é só dos dois: o link, só para eles.
        link = 'href="/torneios/amistosos/%d"' % friendly_id
        self.assertNotIn(link, self.cards())
        player = self.app.test_client()
        with player.session_transaction() as sess:
            sess["player_id"] = self.tieres
        self.assertIn(link, self.cards(player))

    def test_friendly_gets_the_game_score_and_needs_both(self):
        from app.tournament import friendly
        with self.app.app_context():
            db = get_db()
            fid = db.execute("INSERT INTO friendly_matches (home_id, away_id, status, created_at, updated_at) "
                             "VALUES (?, ?, 'accepted', ?, ?)", (self.anders, self.tieres, now(), now())).lastrowid
            db.commit()
        # LOCAL do jogo = TIERES (visitante no amistoso): 3 x 1 no jogo = 1 x 3 no amistoso.
        self.post(state(goals=(3, 1)))
        self.post(state(goals=(3, 1), period=1, clock=0, final=True, frame=90000))
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE live_matches SET finished_at = ?",
                       ((datetime.now(timezone.utc) - timedelta(minutes=2)).replace(microsecond=0).isoformat(),))
            db.commit()
        self.cards()  # a sessão ainda pode continuar (outro jogo): nada lançado
        self.assertEqual(self.rows("SELECT status FROM friendly_matches WHERE id = ?", fid)[0]["status"], "accepted")
        self.end_session()
        self.cards()  # reap -> report_finished
        row = self.rows("SELECT * FROM friendly_matches WHERE id = ?", fid)[0]
        live = self.rows("SELECT finished_at, game_report FROM live_matches")[0]
        self.assertEqual((row["status"], row["home_goals"], row["away_goals"], row["reported_by"], row["game_report"],
                          row["reported_at"]), ("reported", 1, 3, None, 1, live["finished_at"]))
        self.assertEqual(live["game_report"], "reportado (soma de 1 jogo)")
        # Os dois confirmam: o primeiro só marca a dele.
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["player_id"] = self.tieres
            sess["csrf_token"] = CSRF
        page = client.get("/torneios/amistosos/%d" % fid).get_data(as_text=True)
        self.assertIn("placar lido do jogo", page)
        client.post("/torneios/amistosos/%d/confirmar" % fid, data={"csrf_token": CSRF})
        row = self.rows("SELECT * FROM friendly_matches WHERE id = ?", fid)[0]
        self.assertEqual((row["status"], row["first_confirmed_by"]), ("reported", self.tieres))
        # Sem "Placar agregado": o botão de antes (o placar inteiro) conta como todos os jogos confirmados.
        page = client.get("/torneios/amistosos/%d" % fid).get_data(as_text=True)
        self.assertIn("Você confirmou o jogo. Aguardando ANDERSHOW confirmar", page)
        self.assertNotIn("Confirmar jogo 1", page)
        self.assertIn('title="Você confirmou; falta ANDERSHOW">✓</span>', page)
        with self.app.app_context():
            db = get_db()
            friendly.confirm(db, fid, self.anders)
            db.commit()
        self.assertEqual(self.rows("SELECT status FROM friendly_matches WHERE id = ?", fid)[0]["status"], "confirmed")

    def end_session(self, nicks="TIERES, ANDERSHOW"):
        """A transmissão do Stream ao vivo dos dois terminou: um deles saiu da sessão."""
        with self.app.app_context():
            db = get_db()
            db.execute("INSERT INTO live_sessions (session_id, player_names, status, stored_name, started_at, updated_at, "
                       "ended_at) VALUES (?, ?, 'finished', 'x.krec', ?, ?, ?)",
                       ("s%d" % len(self.rows("SELECT id FROM live_sessions")), nicks, now(), now(), now()))
            db.commit()

    def stream(self, drops, nicks="TIERES, ANDERSHOW", ended=None):
        """A transmissão do Stream ao vivo da sessão (começou antes das
        partidas, terminou agora ou em `ended`) com quem saiu e em que quadro."""
        with self.app.app_context():
            db = get_db()
            sid = "t%d" % len(self.rows("SELECT id FROM live_sessions"))
            live_dir = Path(self.app.config["LIVE_DIR"])
            live_dir.mkdir(parents=True, exist_ok=True)
            (live_dir / (sid + ".krec")).write_bytes(krec(drops))
            started = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(microsecond=0).isoformat()
            db.execute("INSERT INTO live_sessions (session_id, player_names, status, stored_name, started_at, updated_at, "
                       "ended_at) VALUES (?, ?, 'finished', ?, ?, ?, ?)", (sid, nicks, sid + ".krec", started, now(), ended or now()))
            db.commit()

    def abandon(self, kickoff, minutes=3):
        """reap(): sem sinal, a partida vira interrompida com o fim no último informe."""
        old = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).replace(microsecond=0).isoformat()
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE live_matches SET status = 'abandoned', finished_at = ?, updated_at = ? "
                       "WHERE kickoff_frame = ?", (old, old, kickoff))
            db.commit()

    def settle(self):
        """Os fins mandados há 2 minutos (passou o REPORT_SETTLE)."""
        old = (datetime.now(timezone.utc) - timedelta(minutes=2)).replace(microsecond=0).isoformat()
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE live_matches SET finished_at = ? WHERE finished_at IS NOT NULL", (old,))
            db.commit()

    def last_report(self):
        return self.rows("SELECT * FROM match_reports WHERE action = 'report' ORDER BY id DESC LIMIT 1")[0]

    def test_half_time_shows_interval_until_the_clock_runs(self):
        self.post(state(period=0, clock=9000))
        self.assertIn("1º tempo · 22&#39;", self.cards())
        self.post(state(period=0, clock=0, frame=30000))  # WE 2002: fim do 1º tempo
        html = self.cards()
        self.assertIn(">Intervalo<", html)
        self.assertNotIn("live-clock on", html)  # sem o risco animado no intervalo
        self.post(state(period=1, clock=18000, frame=31000))  # 2º tempo ainda não começou
        self.assertIn(">Intervalo<", self.cards())
        self.post(state(period=1, clock=17900, frame=32000))  # começou
        html = self.cards()
        self.assertIn("2º tempo · 45&#39;", html)
        self.assertIn("live-clock on", html)

    def test_interval_only_after_the_whistle(self):
        # Fork novo: com o relógio em 0 o jogo segue (um gol ainda pode sair); o
        # "Intervalo" só depois do apito ("over").
        self.post(state(period=0, clock=0, frame=26940, goals=(3, 2)).replace('"period"', '"over": 0, "period"'))
        html = self.cards()
        self.assertIn("1º tempo · 45+&#39;", html)
        self.assertIn("live-clock on", html)
        self.post(state(period=0, clock=0, frame=28170, goals=(3, 2)).replace('"period"', '"over": 1, "period"'))
        self.assertIn(">Intervalo<", self.cards())
        # Fim do 2º tempo empatado (prorrogação ou pênaltis a seguir).
        self.post(state(period=1, clock=0, frame=40000, goals=(3, 3)).replace('"period"', '"over": 1, "period"'))
        html = self.cards()
        self.assertIn(">Fim do tempo normal<", html)
        self.assertNotIn("live-clock on", html)

    def test_player_who_left_interrupts_the_match_at_once(self):
        self.post(state(goals=(1, 0)))
        client = self.app.test_client()
        reply = client.post("/api/live/match", headers={"Authorization": "Bearer " + self.token("TIERES")}, data={
            "state": state(goals=(1, 0)), "players": "TIERES,ANDERSHOW", "reporter": "TIERES", "left": "1",
            "room": "PCSX ReARMed: Euro vs Copa America 2004.bin"})
        self.assertEqual(reply.status_code, 200)
        row = self.rows("SELECT status, finished_at FROM live_matches")[0]
        self.assertEqual(row["status"], "abandoned")
        self.assertIsNotNone(row["finished_at"])
        self.assertIn(">Interrompido<", self.cards())
        # O PC de quem ficou (modo Server) ainda manda o fim: a partida é encerrada.
        self.post(state(goals=(2, 0), period=1, clock=0, final=True, frame=90000), reporter="ANDERSHOW")
        self.assertEqual(self.rows("SELECT status FROM live_matches")[0]["status"], "finished")

    def test_own_goal_scorer_and_penalty_on_the_card(self):
        scorers = ([["Gol contra", 17, "Z.Suzuki", "og"], ["Guesung", 28, "", "pen"]], [["D.Maeda", 8, "Y.Nagatomo"]])
        self.post(state(goals=(2, 1), scorers=scorers))
        html = self.cards()
        self.assertIn("Gol contra 17' <small>(Z.Suzuki)</small>", html)
        self.assertIn("Guesung 28' <small>(Pênalti)</small>", html)
        self.assertIn("D.Maeda 8' <small>(Y.Nagatomo)</small>", html)
        # Fork antigo: gol contra sem o autor, como antes.
        self.post(state(kickoff=50000, goals=(1, 0), scorers=([["Gol contra", 17, ""]], [])))
        self.assertIn("Gol contra 17'</li>", self.cards())

    def we2002_state(self, final=False, frame=20000, goals=(0, 5), scorers=None, stats=True):
        """Estado do fork com o que só o WE 2002 manda: estatísticas, cartões e contusões."""
        data = json.loads(state(v=2, engine="SLPM_870.56", goals=goals, final=final, frame=frame,
                                period=1 if final else 0, clock=0 if final else 9000,
                                scorers=scorers or ([], [["Heinz", 40, "Koller"]] * goals[1])))
        extras = (
            {"stats": {"shots": 0, "offsides": 0, "fouls": 13, "yellow": 3, "red": 2, "corners": 0},
             "cards": [["Casemiro", 9, "y"], ["M.Cunha", 27, "r"], ["Casemiro", 43, "y2"], ["Douglas S.", 59, "y"],
                       ["Bola", 60, "x"]],
             "injuries": []},
            {"stats": {"shots": 28, "offsides": 1, "fouls": 1, "yellow": 1, "red": 0, "corners": 5},
             "cards": [["C.Romero", 88, "y"]], "injuries": [["Enzo Fdez.", 42, "y"], ["Messi", 70, "r"]]})
        for team, extra in zip(data["teams"], extras):
            team.update(extra if stats else {k: v for k, v in extra.items() if k != "stats"})
        return json.dumps(data)

    def test_cards_and_injuries_on_the_card(self):
        self.post(self.we2002_state())
        saved = json.loads(self.rows("SELECT state_json FROM live_matches")[0]["state_json"])
        # Tipo desconhecido (fork mais novo) fica de fora; o resto, como veio.
        self.assertEqual(saved["teams"][0]["cards"], [["Casemiro", 9, "y"], ["M.Cunha", 27, "r"],
                                                      ["Casemiro", 43, "y2"], ["Douglas S.", 59, "y"]])
        self.assertEqual(saved["teams"][1]["stats"]["shots"], 28)
        html = self.cards()
        # Um grupo por tipo abaixo dos gols, o ícone no meio: expulsos (vermelho direto e 2º
        # amarelo), amarelos, contusões de cruz vermelha e de cruz amarela - nessa ordem.
        icons = [html.index('aria-label="%s"' % label) for label in (
            "Gols", "Expulsos (cartão vermelho)", "Cartões amarelos",
            "Contusões graves (cruz vermelha): saíram de campo", "Contusões leves (cruz amarela): seguiram em campo")]
        self.assertEqual(icons, sorted(icons))
        # O 2º amarelo: entre os expulsos, sem dizer como; e nos amarelos, na linha do jogador ("9', 43'").
        self.assertRegex(html, r"<ul><li>M\.Cunha 27'</li><li>Casemiro 43'</li></ul>\s*"
                               r'<svg class="live-ico"[^>]*aria-label="Expulsos \(cartão vermelho\)"')
        self.assertRegex(html, r"<ul><li>Casemiro 9', 43'</li><li>Douglas S\. 59'</li></ul>\s*"
                               r'<svg class="live-ico"[^>]*aria-label="Cartões amarelos">.*?</svg>\s*'
                               r"<ul class=\"right\"><li>C\.Romero 88'</li></ul>")
        self.assertRegex(html, r"<ul></ul>\s*<svg class=\"live-ico\"[^>]*aria-label=\"Contusões graves[^\"]*\">.*?</svg>\s*"
                               r"<ul class=\"right\"><li>Messi 70'</li></ul>")
        self.assertRegex(html, r"aria-label=\"Contusões leves[^\"]*\">.*?</svg>\s*<ul class=\"right\"><li>Enzo Fdez\. 42'</li>")
        # Rolando: sem as estatísticas (só no fim).
        self.assertNotIn("live-toggle", html)
        self.assertNotIn("Chutes ao gol", html)

    def test_unreadable_player_shows_the_shirt_number(self):
        # O fork manda "#8" quando não lê o nome (os japoneses do WE3, em Shift-JIS).
        scorers = ([["#8", 17, "#10"], ["Gol contra", 30, "#2", "og"]], [])
        data = json.loads(state(v=2, goals=(2, 0), scorers=scorers))
        data["teams"][0]["cards"] = [["#5", 73, "y"], ["#5", 80, "y2"], ["Nakata", 85, "r"]]
        self.post(json.dumps(data))
        html = self.cards()
        self.assertIn("Número 8 17' <small>(Número 10)</small>", html)
        self.assertIn("Gol contra 30' <small>(Número 2)</small>", html)
        self.assertIn("<li>Número 5 73', 80'</li>", html)
        self.assertIn("<li>Número 5 80'</li>", html)
        self.assertIn("<li>Nakata 85'</li>", html)
        self.assertNotIn("#8", html)

    def test_finished_card_has_goals_and_stats_buttons(self):
        self.post(self.we2002_state(final=True, frame=90000))
        html = self.cards()
        self.assertIn('data-face="0" aria-pressed="true">Gols</button>', html)
        self.assertIn('data-face="1" aria-pressed="false" title="Estatísticas">Stats</button>', html)
        self.assertIn("Heinz 40'", html)
        stats = html.split('class="live-face back"')[1]
        # Só as linhas: sem título nem escudos.
        self.assertNotIn("<img", stats.split('class="live-card-foot"')[0])
        # Na ordem das estatísticas da TV, o melhor de cada linha no balão: mais chutes e
        # escanteios, menos faltas, cartões e impedimentos.
        rows = (("Chutes ao gol", 0, 28, 1), ("Faltas", 13, 1, 1), ("Cartões amarelos", 3, 1, 1),
                ("Cartões vermelhos", 2, 0, 1), ("Impedimentos", 0, 1, 0), ("Escanteios", 0, 5, 1))
        at = [stats.index('<span class="live-stat-name">%s</span>' % label) for label, *_ in rows]
        self.assertEqual(at, sorted(at))
        for label, a, b, best in rows:
            self.assertIn('<span class="live-stat-v%s">%d</span><span class="live-stat-name">%s</span>'
                          '<span class="live-stat-v right%s">%d</span>'
                          % (" best" if best == 0 else "", a, label, " best" if best == 1 else "", b), stats)
        # Sem gol, cartão nem contusão (e um empate numa estatística): o lado dos gols diz.
        data = json.loads(self.we2002_state(final=True, frame=90000, goals=(0, 0)))
        data["kickoff"] = 60000
        for team in data["teams"]:
            team.update(cards=[], injuries=[], scorers=[])
            team["stats"]["fouls"] = 4
        self.post(json.dumps(data))
        html = self.cards()
        self.assertIn('<p class="live-none">Sem gols</p>', html)
        self.assertIn('<span class="live-stat-v">4</span><span class="live-stat-name">Faltas</span>'
                      '<span class="live-stat-v right">4</span>', html)

    def test_finished_card_without_stats_has_no_buttons(self):
        # Outros motores (e o fork antigo) não mandam as estatísticas.
        self.post(self.we2002_state(final=True, frame=90000, stats=False))
        html = self.cards()
        self.assertNotIn("live-toggle", html)
        self.assertIn("Heinz 40'", html)
        self.assertIn("Casemiro 9'", html)
        self.post(state(kickoff=50000, final=True, frame=90000, period=1, clock=0))
        self.assertNotIn("live-toggle", self.cards())

    def test_championship_game_left_mid_game_counts_and_marks_who_left(self):
        from app.tournament import reports, store, xp
        self.make_league()  # mandante no campeonato = ANDERSHOW; no jogo o LOCAL é o TIERES
        self.post(state(kickoff=1000, frame=5000, goals=(0, 2)))  # ANDERSHOW ganhava 2 x 0...
        self.abandon(1000)
        self.stream([("TIERES", 5400)])  # ... e o TIERES saiu
        self.cards()
        match = self.rows("SELECT * FROM tournament_matches")[0]
        report = self.last_report()
        self.assertEqual((match["status"], match["quitter_id"], report["home_goals"], report["away_goals"]),
                         ("reported", self.tieres, 2, 0))
        self.assertIn("o placar de quando parou vale se um dos jogadores confirmar", report["comment"])
        self.assertEqual(match["interrupted"], 1)
        self.assertEqual(self.rows("SELECT game_report FROM live_matches")[0]["game_report"],
                         "reportado; TIERES saiu no meio do jogo")
        page = self.app.test_client().get("/torneios/liga-1/jogos/%d" % match["id"]).get_data(as_text=True)
        self.assertIn("TIERES saiu da partida no meio do jogo", page)
        self.assertIn("perde o triplo de XP - mesmo que tenha sido queda de conexão", page)
        self.assertIn("usem o Reconectar do Kaillera para continuar de onde parou ou joguem de novo", page)
        # Um dos dois confirma (até quem saiu): já vale, e no XP o jogo vai com quem saiu.
        with self.app.app_context():
            db = get_db()
            tournament = store.get_tournament(db, self.rows("SELECT id FROM tournaments")[0]["id"])
            self.assertTrue(reports.confirm(db, tournament, match["id"], self.tieres))
            db.commit()
            rows = [dict(r) for r in db.execute(xp._MATCHES)]
        self.assertEqual(self.rows("SELECT status FROM tournament_matches")[0]["status"], "confirmed")
        self.assertEqual([(r["id"], r["quitter"]) for r in rows], [(match["id"], self.tieres)])

    def test_championship_game_finished_by_who_stayed_marks_who_left(self):
        self.make_league()
        self.post(state(kickoff=1000, frame=5000, goals=(0, 1)))
        # Modo Server: o TIERES caiu no quadro 6000 e o jogo seguiu no PC do
        # ANDERSHOW, que mandou o fim sozinho.
        self.post(state(kickoff=1000, frame=90000, goals=(0, 3), period=1, clock=0, final=True), reporter="ANDERSHOW")
        self.settle()
        self.stream([("TIERES", 6000)])
        self.cards()
        match = self.rows("SELECT * FROM tournament_matches")[0]
        report = self.last_report()
        self.assertEqual((match["status"], match["quitter_id"], report["home_goals"], report["away_goals"]),
                         ("reported", self.tieres, 3, 0))

    def test_leaving_after_the_final_whistle_is_not_quitting(self):
        self.make_league()
        self.post(state(kickoff=1000, frame=5000, goals=(1, 1)))
        self.post(state(kickoff=1000, frame=90000, goals=(1, 1), period=1, clock=0, final=True))
        self.settle()
        self.stream([("TIERES", 90400)])
        self.cards()
        match = self.rows("SELECT * FROM tournament_matches")[0]
        self.assertEqual((match["status"], match["quitter_id"]), ("reported", None))
        self.assertEqual(self.rows("SELECT game_report FROM live_matches")[0]["game_report"], "reportado")

    def test_playing_again_after_a_drop_counts_the_new_game(self):
        self.make_league()
        self.post(state(kickoff=1000, frame=5000, goals=(0, 2)))
        # O TIERES caiu; voltaram com o ANDERSHOW de host (1P) e jogaram de novo:
        # a anterior vira interrompida e a nova vai para o mesmo jogo do campeonato.
        again = dict(kickoff=3000, pads=(1, 0), goals=(1, 0))  # LOCAL = TIERES (controle 2)
        self.post(state(frame=9000, **again), players="ANDERSHOW,TIERES")
        rows = self.rows("SELECT status, tournament_match_id FROM live_matches ORDER BY id")
        self.assertEqual([r["status"] for r in rows], ["abandoned", "live"])
        self.assertEqual(rows[0]["tournament_match_id"], rows[1]["tournament_match_id"])
        self.post(state(frame=90000, period=1, clock=0, final=True, **again), players="ANDERSHOW,TIERES")
        self.settle()
        # A transmissão da 1ª sessão acabou quando ele caiu (a da nova não tem saída).
        self.stream([("TIERES", 5400)], ended=(datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat())
        self.cards()
        match = self.rows("SELECT * FROM tournament_matches")[0]
        report = self.last_report()
        self.assertEqual((match["status"], match["quitter_id"], report["home_goals"], report["away_goals"]),
                         ("reported", None, 0, 1))
        self.assertEqual([r["game_report"] for r in self.rows("SELECT game_report FROM live_matches ORDER BY id")],
                         ["jogaram de novo: vale a partida seguinte", "reportado"])

    def quit_state(self, pad, **changes):
        """O último estado do fork quando a partida foi abandonada pelo menu de
        pausa do jogo (EXIT MATCH): "quit" = o controle (1-4) de quem abriu a pausa."""
        return dict_state(state(**changes), quit=pad)

    def test_left_from_the_game_menu_keeps_the_score_and_marks_who_left(self):
        from app.live import _can_reopen, undeletable
        from app.tournament import reports
        self.make_league()  # mandante no campeonato = ANDERSHOW; no jogo o LOCAL é o TIERES (controle 1)
        self.post(state(kickoff=1000, frame=5000, goals=(0, 2)))
        # ANDERSHOW ganhava 2 x 0; o TIERES (controle 1) abriu a pausa e saiu da partida pelo menu.
        self.post(self.quit_state(1, kickoff=1000, frame=5400, goals=(0, 2)))
        live = self.rows("SELECT * FROM live_matches")[0]
        self.assertEqual((live["status"], live["quit_nick"]), ("abandoned", "TIERES"))  # na hora, sem esperar o sinal
        self.assertIsNotNone(live["finished_at"])
        html = self.cards()
        self.assertIn(">Interrompido<", html)
        self.assertIn(">TIERES saiu pelo menu</span>", html)
        # A revanche logo em seguida (o TIERES ganha) não fica com o jogo do campeonato...
        self.post(state(kickoff=3000, frame=9000, goals=(3, 0)))
        rows = self.rows("SELECT id, status, tournament_match_id FROM live_matches ORDER BY id")
        self.assertIsNotNone(rows[0]["tournament_match_id"])
        self.assertIsNone(rows[1]["tournament_match_id"])  # (o único jogo entre os dois é o da abandonada)
        self.stream([])  # a transmissão da sessão, sem queda do Kaillera
        self.abandon(1000)  # (passou o minuto de espera)
        self.cards()
        # ... e o placar de quando ela parou vira o reporte, como um jogo terminado: os dois
        # confirmam (ou o prazo), sem "jogar de novo" nem Reconectar, e o TIERES perde o triplo de XP.
        match = self.rows("SELECT * FROM tournament_matches")[0]
        report = self.last_report()
        self.assertEqual((match["status"], match["interrupted"], match["quitter_id"], report["home_goals"],
                          report["away_goals"]), ("reported", 0, self.tieres, 2, 0))
        self.assertIn("Partida abandonada pelo menu do jogo no RetroArch TIERES (Ao vivo nº %d)" % rows[0]["id"],
                      report["comment"])
        self.assertIn("TIERES saiu da partida pelo menu do jogo: perde o triplo de XP se este placar valer.",
                      report["comment"])
        self.assertEqual(self.rows("SELECT game_report FROM live_matches WHERE id = ?", rows[0]["id"])[0]["game_report"],
                         "reportado; TIERES saiu da partida pelo menu do jogo")
        with self.app.app_context():
            db = get_db()
            self.assertIsNotNone(reports.deadline(db, match))  # o prazo normal de confirmação
            game = db.execute("SELECT * FROM live_matches WHERE id = ?", (rows[0]["id"],)).fetchone()
            self.assertIsNone(undeletable(db, game))  # os dois ainda podem excluir o card (e o placar sai)
            self.assertFalse(_can_reopen(db, game))  # o Reconectar não a reabre
        page =self.app.test_client().get("/torneios/liga-1/jogos/%d" % match["id"]).get_data(as_text=True)
        self.assertIn("TIERES saiu da partida no meio do jogo", page)

    def test_left_from_the_game_menu_by_the_second_pad(self):
        self.make_league()
        # Na sala o ANDERSHOW é o 1P: o controle 2 (quem abriu a pausa) é o TIERES.
        self.post(self.quit_state(2, kickoff=1000, frame=5400, goals=(1, 1), pads=(1, 0)), players="ANDERSHOW,TIERES")
        self.assertEqual(self.rows("SELECT quit_nick FROM live_matches")[0]["quit_nick"], "TIERES")

    def test_old_fork_without_quit_still_plays_again(self):
        # Sem "quit" (fork antigo, ou saiu sem o menu): continua a regra da interrompida.
        self.make_league()
        self.post(state(kickoff=1000, frame=5000, goals=(0, 2)))
        self.post(state(kickoff=3000, frame=9000, goals=(1, 0)))
        rows = self.rows("SELECT status, tournament_match_id, quit_nick FROM live_matches ORDER BY id")
        self.assertEqual([r["status"] for r in rows], ["abandoned", "live"])
        self.assertEqual(rows[0]["tournament_match_id"], rows[1]["tournament_match_id"])
        self.assertIsNone(rows[0]["quit_nick"])

    def test_friendly_game_left_from_the_game_menu_marks_who_left(self):
        with self.app.app_context():
            db = get_db()
            fid = db.execute("INSERT INTO friendly_matches (home_id, away_id, status, created_at, updated_at) "
                             "VALUES (?, ?, 'accepted', ?, ?)", (self.tieres, self.anders, now(), now())).lastrowid
            db.commit()
        # 1º jogo: o ANDERSHOW (controle 2) saiu pelo menu perdendo de 1 x 0; o 2º foi até o fim.
        self.post(state(kickoff=1000, goals=(1, 0)))
        self.post(self.quit_state(2, kickoff=1000, frame=21000, goals=(1, 0)))
        self.abandon(1000)
        self.play(40000, (0, 3))
        self.end_session()
        self.cards()
        row = self.rows("SELECT * FROM friendly_matches WHERE id = ?", fid)[0]
        self.assertEqual((row["status"], row["home_goals"], row["away_goals"], row["quitter_id"]),
                         ("reported", 1, 3, self.anders))
        games = self.rows("SELECT number, quit FROM friendly_games WHERE friendly_id = ? ORDER BY number", fid)
        self.assertEqual([(g["number"], g["quit"]) for g in games], [(1, 1), (2, 0)])  # só no jogo de que ele saiu
        self.assertEqual({r["game_report"] for r in self.rows("SELECT game_report FROM live_matches")},
                         {"reportado (soma de 2 jogos); ANDERSHOW saiu de um jogo pelo menu do jogo"})

    def test_manual_report_clears_who_left(self):
        from app.tournament import reports, store
        self.make_league()
        self.post(state(kickoff=1000, frame=5000, goals=(0, 2)))
        self.abandon(1000)
        self.stream([("TIERES", 5400)])
        self.cards()
        with self.app.app_context():
            db = get_db()
            tournament = store.get_tournament(db, self.rows("SELECT id FROM tournaments")[0]["id"])
            match_id = self.rows("SELECT id FROM tournament_matches")[0]["id"]
            # Contestado e o organizador decide outro placar: sem a penalidade.
            reports.dispute(db, tournament, match_id, self.tieres, "a internet caiu, vamos jogar de novo")
            reports.resolve(db, tournament, match_id, (1, 1, None, None))
            db.commit()
        self.assertEqual(self.rows("SELECT quitter_id FROM tournament_matches")[0]["quitter_id"], None)

    def play(self, kickoff, goals, pads=(0, 1), finish=True):
        """Uma partida inteira dos dois PCs (terminada há 2 minutos)."""
        self.post(state(kickoff=kickoff, goals=goals, pads=pads))
        if finish:
            self.post(state(kickoff=kickoff, goals=goals, pads=pads, period=1, clock=0, final=True, frame=90000))
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE live_matches SET finished_at = ? WHERE kickoff_frame = ? AND finished_at IS NOT NULL",
                       ((datetime.now(timezone.utc) - timedelta(minutes=2)).replace(microsecond=0).isoformat(), kickoff))
            db.commit()

    def tiebreak_friendly(self, tiebreak=2, games=None):
        """Amistoso aceito com placar agregado e regra do desempate: TIERES (1P, LOCAL) x ANDERSHOW.
        games: quantos jogos somam (None = os de antes da opção)."""
        with self.app.app_context():
            db = get_db()
            fid = db.execute("INSERT INTO friendly_matches (home_id, away_id, status, aggregate, tiebreak, games_count, "
                             "created_at, updated_at) VALUES (?, ?, 'accepted', 1, ?, ?, ?, ?)",
                             (self.tieres, self.anders, tiebreak, games, now(), now())).lastrowid
            db.commit()
        return fid

    def test_friendly_games_count(self):
        """Quantidade de jogos (2): a soma só decide depois deles - o 1º empatado não
        pede desempate, a sessão que acaba no meio espera o resto; empatada depois
        dos 2, o desempate; partida depois do amistoso decidido não conta."""
        fid = self.tiebreak_friendly(5, games=2)
        reply = self.play_with(1000, (1, 1))
        self.assertNotIn("notice", reply)  # falta o 2º jogo
        self.assertIn("Amistoso · Jogo 1 de 2", self.cards())
        self.end_session()
        self.cards()
        row = self.rows("SELECT * FROM friendly_matches WHERE id = ?", fid)[0]
        self.assertEqual(row["status"], "accepted")
        self.assertEqual(self.rows("SELECT game_report FROM live_matches")[0]["game_report"],
                         "esperando os outros jogos do amistoso")
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["player_id"] = self.tieres
        self.assertIn("Jogos: 1 de 2 (soma 1 x 1) - falta 1 jogo.",
                      client.get("/torneios/amistosos/%d" % fid).get_data(as_text=True))
        self.new_session()
        reply = self.play_with(40000, (0, 0))
        self.assertIn("notice1=Amistoso empatado no agregado (1 x 1).\n", reply)
        self.assertIn("Amistoso · Jogo 2 de 2", self.cards())
        self.play_with(80000, (2, 1))  # o desempate (regra 5: nova partida, tudo OFF)
        self.assertIn("Amistoso · Desempate", self.cards())
        reply = self.play_with(120000, (0, 3))  # já decidido: não conta
        self.assertIn("notice1=Esta partida NAO conta: o amistoso ja estava decidido.\n", reply)
        self.end_session()
        self.cards()
        row = self.rows("SELECT * FROM friendly_matches WHERE id = ?", fid)[0]
        self.assertEqual((row["status"], row["home_goals"], row["away_goals"]), ("reported", 3, 2))
        notes = [r["game_report"] for r in self.rows("SELECT game_report FROM live_matches ORDER BY id")]
        self.assertTrue(notes[3].startswith("Não valeu: o amistoso já tinha terminado"), notes)

    def test_context_screen_notice(self):
        """Partida ligada a um jogo de campeonato ou a um amistoso: o aviso na tela do que ela
        vale, uma vez para cada PC (o 1º PC recebe no informe seguinte à ligação)."""
        self.make_league()
        first = self.post(state(goals=(0, 0)), reporter="TIERES").get_data(as_text=True)
        self.assertNotIn("notice", first)  # só um PC mandou: ainda não está ligada
        second = self.post(state(goals=(0, 0), frame=20100), reporter="ANDERSHOW").get_data(as_text=True)
        self.assertIn("notice1=Partida valida pelo campeonato Liga WE Camp - fase de liga\n", second)
        again = self.post(state(goals=(0, 0), frame=20200), reporter="TIERES").get_data(as_text=True)
        self.assertIn("notice1=Partida valida pelo campeonato Liga WE Camp - fase de liga\n", again)
        for reporter in ("TIERES", "ANDERSHOW"):
            self.assertNotIn("notice", self.post(state(goals=(1, 0), frame=20300), reporter=reporter).get_data(as_text=True))

    def test_context_screen_notice_knockout_and_friendly(self):
        from app.tournament import store
        ida, volta = self.make_tournament()
        reply = self.post(state(goals=(0, 0))).get_data(as_text=True)
        self.assertIn("notice1=Partida valida pelo campeonato Euro WE Camp - mata-mata, jogo de ida\n", reply)
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE live_matches SET tournament_match_id = NULL")
            store.record_result(db, store.get_tournament(db, self.rows("SELECT id FROM tournaments")[0]["id"]), ida, 1, 0)
            db.commit()
        reply = self.post(state(goals=(0, 0), kickoff=50000, frame=60000)).get_data(as_text=True)
        self.assertIn("notice1=Partida valida pelo campeonato Euro WE Camp - mata-mata, jogo de volta\n", reply)
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE tournaments SET status = 'finished'")
            db.commit()
        self.tiebreak_friendly(2, games=3)
        reply = self.post(state(goals=(0, 0), kickoff=90000, frame=95000)).get_data(as_text=True)
        self.assertIn("notice1=Partida valida pelo amistoso cadastrado no portal (jogo 1 de 3)\n", reply)

    def play_with(self, kickoff, goals, settings=0, mode=None, pens=None, scorers=None, period=1):
        """Uma partida inteira dos dois PCs com as opções do jogo (fork novo), terminada
        há 2 minutos; devolve a resposta ao estado final (o aviso na tela, notice1...)."""
        extra = {"settings": settings, **({"mode": mode} if mode else {})}
        self.post(dict_state(state(kickoff=kickoff, goals=goals, scorers=scorers), **extra))
        reply = self.post(dict_state(state(kickoff=kickoff, goals=goals, period=period, clock=0, final=True,
                                           frame=kickoff + 89000, pens=pens, scorers=scorers), **extra))
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE live_matches SET finished_at = ? WHERE kickoff_frame = ? AND finished_at IS NOT NULL",
                       ((datetime.now(timezone.utc) - timedelta(minutes=2)).replace(microsecond=0).isoformat(), kickoff))
            db.commit()
        return reply.get_data(as_text=True)

    def new_session(self):
        """A sessão anterior acabou há tempo: a próxima só fecha com um end_session novo."""
        with self.app.app_context():
            get_db().execute("UPDATE live_sessions SET ended_at = '2000-01-01T00:00:00+00:00'")
            get_db().commit()

    def test_friendly_tiebreak_needs_a_winner(self):
        """Placar agregado com regra do desempate (2: nova partida com prorrogação e pênaltis): a soma
        empatada não fecha o amistoso; o próximo jogo é o desempate, conferido como no
        mata-mata; os pênaltis dele decidem a soma que continua empatada."""
        fid = self.tiebreak_friendly(2)
        reply = self.play_with(1000, (1, 1))
        self.assertIn("notice1=Amistoso empatado no agregado (1 x 1).\n"
                      "notice2=Pela regra do amistoso, voltem ao menu e iniciem uma nova partida com:\n"
                      "notice3=Prorrogacao ON, Gol de ouro OFF, Penaltis ON.\n", reply)
        self.assertIn("Empate no agregado (1 x 1): decisão por nova partida, com prorrogação e pênaltis - no jogo: Prorrogação ON, "
                      "Gol de ouro OFF, Pênaltis ON.", self.cards())
        self.end_session()
        self.cards()
        row = self.rows("SELECT * FROM friendly_matches WHERE id = ?", fid)[0]
        self.assertEqual((row["status"], row["home_goals"]), ("accepted", None))  # esperando o desempate
        self.assertEqual(self.rows("SELECT game_report FROM live_matches")[0]["game_report"],
                         "empate no agregado: esperando o jogo de desempate")
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["player_id"] = self.tieres
        page = client.get("/torneios/amistosos/%d" % fid).get_data(as_text=True)
        self.assertIn('title="Regra do desempate: Decisão por nova partida, com prorrogação e pênaltis', page)
        self.assertIn("Empate no agregado (1 x 1): decisão por nova partida, com prorrogação e pênaltis", page)
        # Outra sessão: o desempate jogado sem os pênaltis não vale; o certo, empatado, vai aos pênaltis.
        self.new_session()
        reply = self.play_with(40000, (2, 0))
        self.assertIn("notice1=Este desempate NAO valeu: foi jogado de outro jeito.\n", reply)
        reply = self.play_with(80000, (1, 1), settings=5, pens=(4, 3), period=4)
        self.assertNotIn("notice", reply)
        self.assertIn("Amistoso · Desempate", self.cards())
        self.end_session()
        self.cards()
        row = self.rows("SELECT * FROM friendly_matches WHERE id = ?", fid)[0]
        self.assertEqual((row["status"], row["home_goals"], row["away_goals"], row["home_pens"], row["away_pens"]),
                         ("reported", 2, 2, 4, 3))
        games = self.rows("SELECT * FROM friendly_games WHERE friendly_id = ? ORDER BY number", fid)
        self.assertEqual([(g["number"], g["home_goals"], g["away_goals"], g["home_pens"], g["decider"]) for g in games],
                         [(1, 1, 1, None, None), (3, 1, 1, 4, "match")])
        notes = [r["game_report"] for r in self.rows("SELECT game_report FROM live_matches ORDER BY id")]
        self.assertTrue(notes[1].startswith("Não valeu para o desempate: jogado com Prorrogação OFF, Gol de ouro OFF, "
                                            "Pênaltis OFF"), notes)
        page = client.get("/torneios/amistosos/%d" % fid).get_data(as_text=True)
        self.assertIn("(pên. 4 x 3)", page)
        self.assertIn('class="fg-decider"', page)
        self.assertEqual(page.count('class="fg-row not-summed'), 1)

    def test_friendly_tiebreak_counts_only_ninety_minutes_and_penalty_mode(self):
        """Regra 1 (pênaltis direto): fora do desempate só os 90 minutos valem e o modo
        Pênaltis não vale; com a soma empatada, a partida no modo Pênaltis decide (fora do XP)."""
        fid = self.tiebreak_friendly(1)
        # O 1º jogo foi à prorrogação: o gol dela (minuto 104) não vale - 1 x 1 na soma.
        scorers = ([["S.Vryzas", 17, ""], ["S.Vryzas", 104, ""]], [["J.Leko", 20, ""]])
        reply = self.play_with(1000, (2, 1), settings=5, scorers=scorers, period=3)
        self.assertIn("notice1=Amistoso empatado no agregado (1 x 1) - so valem os 90 minutos.\n"
                      "notice2=Pela regra do amistoso, voltem ao menu e iniciem a disputa de penaltis:\n", reply)
        reply = self.play_with(40000, (0, 0), mode="pk", pens=(5, 4), period=4)
        self.assertEqual(self.rows("SELECT friendly_id FROM live_matches ORDER BY id")[1]["friendly_id"], fid)
        self.assertNotIn("notice", reply)
        self.end_session()
        self.cards()
        row = self.rows("SELECT * FROM friendly_matches WHERE id = ?", fid)[0]
        self.assertEqual((row["status"], row["home_goals"], row["away_goals"], row["home_pens"], row["away_pens"]),
                         ("reported", 1, 1, 5, 4))
        games = self.rows("SELECT * FROM friendly_games WHERE friendly_id = ? ORDER BY number", fid)
        self.assertEqual([(g["home_goals"], g["away_goals"], g["decider"]) for g in games], [(1, 1, None), (0, 0, "pk")])
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE friendly_matches SET status = 'confirmed', ranked = 1, confirmed_at = ? WHERE id = ?",
                       (now(), fid))
            from app.tournament.xp import FRIENDLY_RESULTS
            keys = [r["match_key"] for r in db.execute(FRIENDLY_RESULTS)]
        self.assertEqual(keys, ["a%d-1" % fid])  # o desempate no modo Pênaltis fica fora do XP

    def test_friendly_penalty_mode_outside_the_decider_does_not_count(self):
        fid = self.tiebreak_friendly(1)
        reply = self.play_with(1000, (0, 0), mode="pk", pens=(5, 4), period=4)  # sem empate antes: não é desempate
        self.assertIn("notice1=Esta partida no modo Penaltis NAO valeu: ele so vale para o desempate.\n", reply)
        self.play_with(40000, (2, 1))
        self.end_session()
        self.cards()
        row = self.rows("SELECT * FROM friendly_matches WHERE id = ?", fid)[0]
        self.assertEqual((row["status"], row["home_goals"], row["away_goals"], row["home_pens"]), ("reported", 2, 1, None))

    def test_friendly_tiebreak_choice_on_the_invite(self):
        from app.tournament import friendly
        from app.tournament.store import TournamentError
        from unittest import mock
        with self.app.app_context():
            db = get_db()
            with mock.patch("app.tournament.friendly.are_friends", return_value=True):
                plain = friendly.invite(db, self.tieres, self.anders)
                db.execute("UPDATE friendly_matches SET status = 'cancelled' WHERE id = ?", (plain,))
                summed = friendly.invite(db, self.tieres, self.anders, aggregate=True, games="1")
                db.execute("UPDATE friendly_matches SET status = 'cancelled' WHERE id = ?", (summed,))
                chosen = friendly.invite(db, self.tieres, self.anders, aggregate=True, tiebreak="5", games=3)
                with self.assertRaises(TournamentError):
                    friendly.invite(db, self.tieres, self.anders, aggregate=True, tiebreak="9", games=3)
                for games in (None, "", "0", "6", "x"):
                    with self.assertRaises(TournamentError):  # a quantidade de jogos é obrigatória (1 a 5)
                        friendly.invite(db, self.tieres, self.anders, aggregate=True, games=games)
            rows = {r["id"]: (r["tiebreak"], r["games_count"])
                    for r in db.execute("SELECT id, tiebreak, games_count FROM friendly_matches")}
            self.assertEqual((rows[plain], rows[summed], rows[chosen]), ((None, None), (2, 1), (5, 3)))
            # Placar informado à mão empatado: não fecha o amistoso com regra do desempate.
            db.execute("UPDATE friendly_matches SET status = 'accepted' WHERE id = ?", (chosen,))
            with self.assertRaises(TournamentError):
                friendly.report(db, chosen, self.tieres, 1, 1)
            friendly.report(db, chosen, self.tieres, 2, 1)

    def test_friendly_sums_the_games_of_the_session(self):
        t, group, entries = self.make_league()  # há jogo de campeonato em aberto entre os dois
        with self.app.app_context():
            db = get_db()
            fid = db.execute("INSERT INTO friendly_matches (home_id, away_id, status, created_at, updated_at) "
                             "VALUES (?, ?, 'accepted', ?, ?)", (self.tieres, self.anders, now(), now())).lastrowid
            db.commit()
        # P1 = TIERES, P2 = ANDERSHOW (controles 1 e 2): 2 x 1, 0 x 3, 1 x 3.
        self.play(1000, (2, 1))
        self.play(40000, (0, 3))
        self.play(80000, (1, 3))
        rows = self.rows("SELECT friendly_id, tournament_match_id FROM live_matches")
        self.assertEqual({(r["friendly_id"], r["tournament_match_id"]) for r in rows}, {(fid, None)})  # amistoso primeiro
        self.assertEqual(self.cards().count('<article class="live-card'), 3)  # um card por jogo
        self.cards()
        self.assertEqual(self.rows("SELECT status FROM friendly_matches WHERE id = ?", fid)[0]["status"], "accepted")
        self.end_session()
        self.cards()
        row = self.rows("SELECT * FROM friendly_matches WHERE id = ?", fid)[0]
        self.assertEqual((row["status"], row["home_goals"], row["away_goals"]), ("reported", 3, 7))
        self.assertEqual({r["game_report"] for r in self.rows("SELECT game_report FROM live_matches")},
                         {"reportado (soma de 3 jogos)"})
        # A página do amistoso lista as partidas e a soma, para conferir.
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["player_id"] = self.tieres
        page = client.get("/torneios/amistosos/%d" % fid).get_data(as_text=True)
        self.assertEqual(page.count('class="fg-row'), 3)  # uma linha por partida, inteira um link
        self.assertNotIn("<td>Soma</td>", page)
        self.assertIn('data-dialog="rejeitar-%d">Não aceitar o placar</button>' % fid, page)
        self.assertIn('name="motivo" rows="3" minlength="3" maxlength="300" required', page)
        self.assertNotIn("Não aceito este placar", page)
        for score in ("2 x 1", "0 x 3", "1 x 3"):
            self.assertIn("<strong>%s</strong>" % score, page)
        self.assertEqual(page.count('title="Ver o card no Ao vivo (quem fez os gols)"'), 3)
        # Times não identificados: no lugar do escudo, a foto de cada um com o rank e, no lugar do nome, o nick.
        self.assertEqual(page.count('class="fg-crest"'), 0)
        self.assertEqual(page.count('class="fg-people"'), 6)
        # ...e no verso, na coluna Time da artilharia e das assistências (2 artilheiros, 1 assistente).
        self.assertEqual(page.count('class="scorer-people"'), 3)
        self.assertEqual(page.count('class="avatar-wrap avatar-wrap-fg"'), 9)
        self.assertEqual(page.count('<span class="fg-name">TIERES</span>'), 3)
        self.assertEqual(page.count('<span class="fg-name">ANDERSHOW</span>'), 3)
        self.assertNotIn("Não identificado", page)
        self.assertRegex(page, r'class="fg-when"><span>\d{2}/\d{2}/\d{4}</span><span>\d{2}:\d{2}</span>')
        # Na lista de amistosos: as partidas no card e, no topo, "Esperando você".
        listing = client.get("/torneios/amistosos").get_data(as_text=True)
        self.assertIn("Esperando você (1)", listing)
        self.assertLess(listing.index("Esperando você"), listing.index("Chamar para um amistoso"))
        self.assertEqual(listing.count('class="fg-row'), 3)
        # O jogo de campeonato entre os dois continua sem placar.
        self.assertEqual(self.rows("SELECT status FROM tournament_matches WHERE status != 'confirmed'")[0]["status"],
                         "scheduled")

    def test_friendly_without_aggregate_confirms_each_game(self):
        """Sem "Placar agregado" não há placar para informar: cada jogador
        confirma cada jogo lido do Ao vivo (durante a sessão ou depois); com
        todos confirmados pelos dois, o amistoso fecha quando a sessão acaba."""
        from unittest import mock
        from app.tournament import friendly
        with self.app.app_context():
            db = get_db()
            fid = db.execute("INSERT INTO friendly_matches (home_id, away_id, status, created_at, updated_at) "
                             "VALUES (?, ?, 'accepted', ?, ?)", (self.tieres, self.anders, now(), now())).lastrowid
            db.commit()
        clients = {}
        for pid in (self.tieres, self.anders):
            clients[pid] = self.app.test_client()
            with clients[pid].session_transaction() as sess:
                sess["player_id"] = pid
                sess["csrf_token"] = CSRF
        tieres, anders = clients[self.tieres], clients[self.anders]
        url = "/torneios/amistosos/%d" % fid
        confirm = lambda client, live_id: client.post(url + "/confirmar-jogo", data={"csrf_token": CSRF, "jogo": live_id},
                                                      follow_redirects=True).get_data(as_text=True)
        # Sem jogos lidos ainda: o placar à mão continua como reserva.
        self.assertIn('form="placar-%d"' % fid, tieres.get(url).get_data(as_text=True))
        self.play(1000, (2, 1))
        self.post(state(kickoff=40000, goals=(0, 1)))  # o 2º ainda rolando
        self.cards()
        live = [r["id"] for r in self.rows("SELECT id FROM live_matches WHERE friendly_id = ? ORDER BY id", fid)]
        page = tieres.get(url).get_data(as_text=True)
        self.assertNotIn('form="placar-%d"' % fid, page)  # nada de "Enviar placar"
        self.assertNotIn("Enviar placar", page)
        self.assertIn("Cada jogo vale o placar com que terminou", page)
        self.assertEqual(page.count("Confirmar jogo "), 1)  # o que está rolando ainda não
        self.assertIn("ainda está rolando", confirm(tieres, live[1]))
        self.assertIn("Jogo confirmado.", confirm(tieres, live[0]))
        page = tieres.get(url).get_data(as_text=True)
        self.assertNotIn("Confirmar jogo 1", page)
        self.assertIn('title="Você confirmou; falta ANDERSHOW">✓</span>', page)
        confirm(anders, live[0])
        page = anders.get(url).get_data(as_text=True)
        self.assertIn('title="Confirmado pelos dois">✓✓</span>', page)
        # O 2º termina; o TIERES confirma, o ANDERSHOW ainda não: a sessão acaba, o amistoso espera ele.
        self.play(40000, (0, 1))
        self.cards()
        confirm(tieres, live[1])
        page = anders.get(url).get_data(as_text=True)
        self.assertIn("TIERES já confirmou", page)
        self.end_session()
        self.cards()
        row = self.rows("SELECT * FROM friendly_matches WHERE id = ?", fid)[0]
        self.assertEqual((row["status"], row["first_confirmed_by"]), ("reported", self.tieres))
        page = tieres.get(url).get_data(as_text=True)
        self.assertIn("Você confirmou todos os jogos. Aguardando ANDERSHOW confirmar", page)
        self.assertIn("Não aceitar o placar", anders.get(url).get_data(as_text=True))
        with mock.patch.object(friendly, "MIN_XP", 0):
            self.assertIn("Todos os jogos confirmados pelos dois: amistoso fechado!", confirm(anders, live[1]))
        row = self.rows("SELECT status, ranked FROM friendly_matches WHERE id = ?", fid)[0]
        self.assertEqual(row["status"], "confirmed")
        self.assertEqual(tieres.get(url).get_data(as_text=True).count("Confirmar jogo "), 0)
        # Já confirmados todos durante a sessão: fecha sozinho quando ela acaba.
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE live_sessions SET ended_at = ?",
                       ((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds"),))
            fid2 = db.execute("INSERT INTO friendly_matches (home_id, away_id, status, created_at, updated_at) "
                              "VALUES (?, ?, 'accepted', ?, ?)", (self.tieres, self.anders, now(), now())).lastrowid
            db.commit()
        url = "/torneios/amistosos/%d" % fid2
        self.play(120000, (3, 3))
        self.cards()
        game = self.rows("SELECT id FROM live_matches WHERE friendly_id = ?", fid2)[0]["id"]
        confirm(tieres, game)
        confirm(anders, game)
        self.assertEqual(self.rows("SELECT status FROM friendly_matches WHERE id = ?", fid2)[0]["status"], "accepted")
        self.end_session()
        self.cards()
        self.assertEqual(self.rows("SELECT status FROM friendly_matches WHERE id = ?", fid2)[0]["status"], "confirmed")
        # Com "Placar agregado": o placar do amistoso, como antes (sem confirmar jogo a jogo).
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE live_sessions SET ended_at = ?",
                       ((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds"),))
            fid3 = db.execute("INSERT INTO friendly_matches (home_id, away_id, status, aggregate, created_at, updated_at) "
                              "VALUES (?, ?, 'accepted', 1, ?, ?)", (self.tieres, self.anders, now(), now())).lastrowid
            db.commit()
        self.play(160000, (1, 0))
        self.cards()
        page = tieres.get("/torneios/amistosos/%d" % fid3).get_data(as_text=True)
        self.assertIn('form="placar-%d"' % fid3, page)
        self.assertNotIn("Confirmar jogo ", page)
        game = self.rows("SELECT id FROM live_matches WHERE friendly_id = ?", fid3)[0]["id"]
        self.assertIn("placar agregado", tieres.post("/torneios/amistosos/%d/confirmar-jogo" % fid3,
                                                     data={"csrf_token": CSRF, "jogo": game},
                                                     follow_redirects=True).get_data(as_text=True))

    def test_friendly_each_game_counts_for_xp_and_the_total_only_with_aggregate(self):
        """Cada jogo do amistoso vale sozinho no XP e no V/E/D, com o (i) do XP
        de cada um; a soma (placar agregado) só aparece com a opção do convite."""
        from unittest import mock
        from app.db import migrate_db
        from app.tournament import friendly, stats, xp
        with self.app.app_context():
            db = get_db()
            fid = db.execute("INSERT INTO friendly_matches (home_id, away_id, status, created_at, updated_at) "
                             "VALUES (?, ?, 'accepted', ?, ?)", (self.tieres, self.anders, now(), now())).lastrowid
            db.commit()
        # TIERES (mandante, P1) x ANDERSHOW: 2 x 1, 0 x 3, 1 x 3 - somados, 3 x 7.
        self.play(1000, (2, 1))
        self.play(40000, (0, 3))
        self.play(80000, (1, 3))
        self.end_session()
        self.cards()
        sql = "SELECT number, home_goals, away_goals, quit FROM friendly_games WHERE friendly_id = ? ORDER BY number"
        games = [tuple(r) for r in self.rows(sql, fid)]
        self.assertEqual(games, [(1, 2, 1, 0), (2, 0, 3, 0), (3, 1, 3, 0)])
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["player_id"] = self.tieres
            sess["csrf_token"] = CSRF
        page = client.get("/torneios/amistosos/%d" % fid).get_data(as_text=True)
        # Sem "Placar agregado": na linha, só os jogadores; os placares, na lista de jogos.
        self.assertIn('<strong class="friendly-score-text">x</strong>', page)
        self.assertNotIn("3 x 7", page)
        self.assertIn("Os 3 jogos terminaram: confirme cada jogo na lista", page)
        self.assertEqual(page.count("Confirmar jogo "), 3)  # sem "Placar agregado": cada jogo, não o placar
        self.assertIn("<li>Jogo 2: 0 x 3</li>", page)  # na janela "Não aceitar o placar"
        # Cada jogo só com o (i): a situação na janela dele; o XP só depois de confirmado.
        self.assertEqual(page.count('data-dialog="jogo-%d-' % fid), 3)
        self.assertNotIn('class="fg-status-text"', page)
        self.assertIn('class="fg-dialog-status">Encerrado em', page)
        self.assertNotIn('class="fg-xp-list"', page)
        # A bola no título (no lugar do (i)) troca os jogos pelos artilheiros; sem o (i) do amistoso nem "Voltar".
        self.assertIn('class="flip-ball" data-card-flip', page)
        self.assertIn('<div class="slide-pane back friendly-back" inert>', page)
        self.assertNotIn('amistoso-info-%d' % fid, page)
        self.assertNotIn("Voltar aos jogos", page)
        with mock.patch.object(friendly, "MIN_XP", 0):
            client.post("/torneios/amistosos/%d/confirmar" % fid, data={"csrf_token": CSRF})
            with self.app.app_context():
                db = get_db()
                friendly.confirm(db, fid, self.anders)
                db.commit()
        row = self.rows("SELECT status, ranked FROM friendly_matches WHERE id = ?", fid)[0]
        self.assertEqual((row["status"], row["ranked"]), ("confirmed", 1))
        with self.app.app_context():
            db = get_db()
            totals, deltas = xp.compute(db)
            # 1º: TIERES +20; 2º e 3º: ANDERSHOW +20 - no Rank F a derrota não tira XP.
            self.assertEqual([deltas["a%d-%d" % (fid, n)] for n in (1, 2, 3)],
                             [{self.tieres: 20, self.anders: 0}, {self.tieres: 0, self.anders: 20},
                              {self.tieres: 0, self.anders: 20}])
            self.assertNotIn("a%d" % fid, deltas)  # nada do agregado
            self.assertEqual((totals[self.tieres], totals[self.anders]), (20, 40))  # no Rank F a derrota não tira XP
            record = stats.player_record(db, self.tieres)
            self.assertEqual((record["played"], record["wins"], record["losses"]), (3, 1, 2))
        page = client.get("/torneios/amistosos/%d" % fid).get_data(as_text=True)
        for n in (1, 2, 3):
            self.assertIn('data-dialog="jogo-%d-%d"' % (fid, n), page)
        self.assertIn("Vale para o Ranking e o XP (soma dos 3 jogos)", page)
        dialog = page[page.index('id="jogo-%d-2"' % fid):]
        dialog = dialog[:dialog.index("</dialog>")]
        self.assertIn("TIERES 0 x 3 ANDERSHOW", dialog)
        self.assertIn(">+0 XP</span>", dialog)
        self.assertIn(">+20 XP</span>", dialog)
        status = client.get("/torneios/status", follow_redirects=True).get_data(as_text=True)  # = a página do jogador
        self.assertIn("Amistoso rankeado · jogo 3", status)  # o 3º jogo nos últimos jogos
        self.assertIn('"origin": "Amistoso rankeado \\u00b7 jogo 3"', status)  # e no gráfico do Histórico
        # Com "Placar agregado": a soma aparece; o XP continua jogo a jogo.
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE friendly_matches SET aggregate = 1 WHERE id = ?", (fid,))
            db.commit()
            self.assertEqual(xp.compute(db)[0][self.anders], 40)
        page = client.get("/torneios/amistosos/%d" % fid).get_data(as_text=True)
        self.assertIn(">3 x 7</strong>", page)
        self.assertIn("Placar agregado</span>", page)
        # Amistosos de antes da tabela: os jogos são refeitos das partidas no início (migrate_db).
        with self.app.app_context():
            get_db().execute("DELETE FROM friendly_games")
            get_db().commit()
            migrate_db()
        self.assertEqual([tuple(r) for r in self.rows(sql, fid)], games)

    def test_friendly_history_filter_and_limit(self):
        from tests.test_tournament_store import add_player as add
        with self.app.app_context():
            db = get_db()
            third = add(db, "RIVAL")
            for i in range(22):  # 22 amistosos encerrados, os 2 mais antigos contra o RIVAL
                away = third if i < 2 else self.anders
                at = "2026-10-%02dT12:00:00+00:00" % (i + 1)
                db.execute("INSERT INTO friendly_matches (home_id, away_id, status, home_goals, away_goals, reported_at, "
                           "confirmed_at, created_at, updated_at) VALUES (?, ?, 'confirmed', 1, 0, ?, ?, ?, ?)",
                           (self.tieres, away, at, at, at, at))
            db.commit()
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["player_id"] = self.tieres
        page = client.get("/torneios/amistosos").get_data(as_text=True)
        self.assertIn("Mostrando os 20 mais recentes de 22", page)
        self.assertEqual(page.count('class="friendly-card'), 20)
        self.assertNotIn(">RIVAL<", without_suggestions(page))  # os dois mais antigos ficaram de fora
        self.assertIn('data-nick="RIVAL"', page)  # mas o filtro "Adversário" sugere o RIVAL
        page = client.get("/torneios/amistosos?adversario=riv").get_data(as_text=True)
        self.assertEqual(page.count('class="friendly-card'), 2)
        self.assertNotIn("Mostrando os", page)
        page = client.get("/torneios/amistosos?de=2026-10-21T00:00&ate=2026-10-22T23:59").get_data(as_text=True)
        self.assertEqual(page.count('class="friendly-card'), 2)
        page = client.get("/torneios/amistosos?adversario=ninguem").get_data(as_text=True)
        self.assertIn("Nenhum amistoso com esses filtros", page)

    def test_friendly_session_ends_after_a_gap_without_games(self):
        with self.app.app_context():
            db = get_db()
            fid = db.execute("INSERT INTO friendly_matches (home_id, away_id, status, created_at, updated_at) "
                             "VALUES (?, ?, 'accepted', ?, ?)", (self.anders, self.tieres, now(), now())).lastrowid
            db.commit()
        self.play(1000, (2, 2))
        self.play(40000, (1, 0), finish=False)  # o segundo ficou pela metade: um saiu
        with self.app.app_context():
            db = get_db()
            old = (datetime.now(timezone.utc) - timedelta(minutes=25)).replace(microsecond=0).isoformat()
            db.execute("UPDATE live_matches SET status = CASE WHEN kickoff_frame = 40000 THEN 'abandoned' ELSE status END, "
                       "finished_at = ?, updated_at = ?", (old, old))
            db.commit()
        self.cards()
        # O interrompido soma com o placar de quando parou: 2x2 + (ANDERSHOW 0 x 1 TIERES) = 2 x 3.
        row = self.rows("SELECT * FROM friendly_matches WHERE id = ?", fid)[0]
        self.assertEqual((row["status"], row["home_goals"], row["away_goals"], row["quitter_id"]), ("reported", 2, 3, None))
        notes = {r["game_report"] for r in self.rows("SELECT game_report FROM live_matches")}
        self.assertEqual(notes, {"reportado (soma de 2 jogos)"})

    def test_who_left_mid_game_is_marked_and_loses_triple_xp(self):
        from app.tournament import xp
        with self.app.app_context():
            db = get_db()
            fid = db.execute("INSERT INTO friendly_matches (home_id, away_id, status, created_at, updated_at) "
                             "VALUES (?, ?, 'accepted', ?, ?)", (self.tieres, self.anders, now(), now())).lastrowid
            db.commit()
        self.play(1000, (1, 1))
        self.post(state(kickoff=40000, frame=41000, goals=(0, 2)))  # ANDERSHOW ganhava 2 x 0...
        self.abandon(40000)
        self.stream([("ANDERSHOW", 20000), ("TIERES", 41500)])  # ... e o TIERES saiu (a do 1º jogo não conta)
        self.cards()
        row = self.rows("SELECT * FROM friendly_matches WHERE id = ?", fid)[0]
        self.assertEqual((row["status"], row["home_goals"], row["away_goals"], row["quitter_id"]), ("reported", 1, 3, self.tieres))
        self.assertIn("TIERES saiu no meio do último jogo", self.rows("SELECT game_report FROM live_matches")[0]["game_report"])
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["player_id"] = self.anders
        page = client.get("/torneios/amistosos/%d" % fid).get_data(as_text=True)
        # O adversário decide, ao confirmar o jogo de que ele saiu, se quem saiu perde o triplo de XP (caixa marcada).
        self.assertEqual(page.count('name="penalizar" value="1" checked'), 1)
        self.assertEqual(page.count('<input type="hidden" name="quem_saiu" value="%d">' % self.tieres), 1)
        self.assertIn("TIERES saiu da partida no meio deste jogo (o placar até ali conta) e perde o triplo de XP.", page)
        quit_form = page[page.index('name="quem_saiu"') - 400:page.index('name="quem_saiu"')]
        quit_game = self.rows("SELECT live_match_id FROM friendly_games WHERE friendly_id = ? AND quit = 1", fid)[0][0]
        self.assertIn('name="jogo" value="%d"' % quit_game, quit_form)
        self.assertIn("voltem em até 20 minutos e terminem outra partida", page)
        with client.session_transaction() as sess:
            sess["player_id"] = self.tieres
        page = client.get("/torneios/amistosos/%d" % fid).get_data(as_text=True)
        self.assertNotIn('name="penalizar"', page)  # quem saiu não decide
        self.assertIn("ANDERSHOW decide se você perde o triplo de XP", page)
        # XP: quem saiu perde o triplo; quem ganhou ganha o normal.
        start = {self.tieres: 300, self.anders: 300}
        normal = xp.replay([{"id": "a1", "home": self.tieres, "away": self.anders, "home_goals": 1, "away_goals": 3,
                             "quitter": None}], dict(start))[1]["a1"]
        quit_ = xp.replay([{"id": "a1", "home": self.tieres, "away": self.anders, "home_goals": 1, "away_goals": 3,
                            "quitter": self.tieres}], dict(start))[1]["a1"]
        self.assertEqual(quit_[self.anders], normal[self.anders])
        self.assertEqual(quit_[self.tieres], normal[self.tieres] * 3)
        # Jogo a jogo: o triplo só no jogo de que ele saiu (o 2º).
        sql = "SELECT number, home_goals, away_goals, quit FROM friendly_games WHERE friendly_id = ? ORDER BY number"
        self.assertEqual([tuple(r) for r in self.rows(sql, fid)], [(1, 1, 1, 0), (2, 0, 2, 1)])
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE friendly_matches SET status = 'confirmed', ranked = 1, confirmed_at = ? WHERE id = ?",
                       (now(), fid))
            rows = [dict(r) for r in db.execute(xp._MATCHES)]
        self.assertEqual({r["id"]: r["quitter"] for r in rows}, {"a%d-1" % fid: None, "a%d-2" % fid: self.tieres})
        tripled = set()
        deltas = xp.replay(rows, {self.tieres: 300, self.anders: 300}, tripled=tripled)[1]
        self.assertEqual(deltas["a%d-2" % fid], {self.tieres: -3 * xp.loss(300), self.anders: 20})
        self.assertEqual(tripled, {"a%d-2" % fid})
        # Desmarcando a caixa ao confirmar o jogo de que ele saiu: sem o triplo.
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE friendly_matches SET status = 'reported', ranked = 0, confirmed_at = NULL WHERE id = ?", (fid,))
            db.commit()
        with client.session_transaction() as sess:
            sess["player_id"] = self.anders
            sess["csrf_token"] = CSRF
        client.post("/torneios/amistosos/%d/confirmar-jogo" % fid,
                    data={"csrf_token": CSRF, "jogo": quit_game, "quem_saiu": self.tieres})
        self.assertIsNone(self.rows("SELECT quitter_id FROM friendly_matches WHERE id = ?", fid)[0]["quitter_id"])

    def test_friendly_game_score_confirms_by_itself_in_24h(self):
        from app.tournament import friendly
        with self.app.app_context():
            db = get_db()
            fid = db.execute("INSERT INTO friendly_matches (home_id, away_id, status, created_at, updated_at) "
                             "VALUES (?, ?, 'accepted', ?, ?)", (self.tieres, self.anders, now(), now())).lastrowid
            friendly.report_from_game(db, fid, 2, 0, now())
            db.commit()
            self.assertEqual(friendly.auto_confirm(db, at=datetime.now(timezone.utc) + timedelta(hours=23)), 0)
            self.assertEqual(friendly.auto_confirm(db, at=datetime.now(timezone.utc) + timedelta(hours=24, minutes=1)), 1)
        row = self.rows("SELECT * FROM friendly_matches WHERE id = ?", fid)[0]
        self.assertEqual((row["status"], row["home_goals"], row["away_goals"]), ("confirmed", 2, 0))

    def test_test_matches_only_for_admin(self):
        self.post(state(), test=True)
        self.assertNotIn("S.Vryzas", self.cards())
        admin = self.admin()
        self.assertIn("S.Vryzas", self.cards(admin))
        self.assertIn("Teste", self.cards(admin))
        admin.post("/ao-vivo/limpar-testes", data={"csrf_token": CSRF})
        self.assertEqual(len(self.rows("SELECT * FROM live_matches")), 0)

    def test_stale_then_reaped(self):
        self.post(state(period=1, clock=0))
        old = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(timespec="seconds")
        with self.app.app_context():
            get_db().execute("UPDATE live_matches SET updated_at = ?", (old,))
            get_db().commit()
        self.assertIn("Sem sinal", self.cards())
        older = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat(timespec="seconds")
        with self.app.app_context():
            get_db().execute("UPDATE live_matches SET updated_at = ?", (older,))
            get_db().commit()
        self.cards()
        self.assertEqual(self.rows("SELECT status FROM live_matches")[0]["status"], "finished")
        self.assertEqual(self.cards(so_ao_vivo="1"), "")

    def test_admin_names_a_slot(self):
        self.post(state(names=("FINLAND", "CROACIA"), v=2))
        admin = self.admin()
        self.assertIn("FINLAND", admin.get("/admin/ao-vivo/times").get_data(as_text=True))
        admin.post("/admin/ao-vivo/times", data={"csrf_token": CSRF, "content_id": "BA9BDE21:1C473F60", "slot": "16",
                                                 "name": "Camarões"})
        row = self.rows("SELECT * FROM iso_team_slots WHERE slot = 16")[0]
        self.assertEqual(row["source"], "admin")
        self.assertIn("Camarões", self.cards())

    def test_leaderboard_skips_own_goals_and_ranks_ties(self):
        from app import live
        match = {"id": 7, "state_json": json.dumps({"teams": [
            {"id": 1, "goals": 4, "scorers": [["Gol contra", 5, "J.Leko", "og"], ["Gol contra", 9, ""],
                                              ["S.Vryzas", 17, "Karagounis"], ["S.Vryzas", 60, "", "pen"]]},
            {"id": 2, "goals": 2, "scorers": [["J.Leko", 20, "Modric"], ["", 30, ""]]}]}),
                 "local_players_json": '["TIERES"]', "visita_players_json": '["ANDERSHOW"]',
                 "tournament_match_id": None, "content_id": "x"}
        with self.app.app_context():
            events = live.goal_events(get_db(), match)
        self.assertEqual([(e["name"], e["assist"], e["pen"], e["nick"]) for e in events],
                         [("S.Vryzas", "Karagounis", False, "TIERES"), ("S.Vryzas", "", True, "TIERES"),
                          ("J.Leko", "Modric", False, "ANDERSHOW")])
        # O mesmo jogador do jogo com outro dono (os dois de Grécia) é outra linha.
        events.append(dict(events[0], nick="ANDERSHOW", assist="Modric", match_id=8))
        board = live.leaderboard(events)
        self.assertEqual([(r["position"], r["name"], r["nick"], r["goals"], r["pens"]) for r in board["scorers"]],
                         [(1, "S.Vryzas", "TIERES", 2, 1), (2, "J.Leko", "ANDERSHOW", 1, 0),
                          (2, "S.Vryzas", "ANDERSHOW", 1, 0)])
        self.assertEqual([(r["position"], r["name"], r["assists"], r["games"]) for r in board["assists"]],
                         [(1, "Modric", 2, 2), (2, "Karagounis", 1, 1)])

    def test_championship_scorers_only_from_confirmed_games_with_the_same_score(self):
        from app.tournament import reports
        self.make_league()
        self.finish_live(goals=(2, 1))  # TIERES (Grécia, LOCAL) 2 x 1 ANDERSHOW
        client = self.app.test_client()
        html = client.get("/torneios/liga-1?aba=artilharia").get_data(as_text=True)
        self.assertIn('class="active">Artilharia</a>', html)
        # Reportado, ainda não confirmado: os gols já somam, em laranja, "a confirmar".
        self.assertIn("Soma de 1 a confirmar do campeonato", html)
        self.assertIn('<tr class="scorer-pending">', html)
        self.assertIn('data-tip="S.Vryzas possui 2 gols a serem confirmados">i</span>', html)
        self.assertIn('data-tip="J.Leko possui 1 gol a ser confirmado">i</span>', html)
        self.assertNotIn("a confirmar</small>", html)
        self.assertIn("provisional-legend", html)
        # Página do jogo reportado: os gols em laranja, com o (i) de que faltam confirmar, e o card no Ao vivo.
        match_id = self.rows("SELECT id FROM tournament_matches")[0]["id"]
        page = client.get("/torneios/liga-1/jogos/%d" % match_id).get_data(as_text=True)
        self.assertIn('class="live-scorers match-scorers pending"', page)
        self.assertIn('data-dialog="gols-a-confirmar"', page)
        self.assertIn(">Ver placar</a>", page)
        self.assertNotIn(">Gols</a>", page)
        with self.app.app_context():
            reports.auto_confirm(get_db(), at=datetime.now(timezone.utc) + timedelta(hours=25))
        html = client.get("/torneios/liga-1?aba=artilharia").get_data(as_text=True)
        self.assertIn("Soma de 1 jogo confirmado do campeonato", html)
        self.assertNotIn("scorer-pending", html)
        self.assertNotIn("provisional-legend", html)
        scorers, assists = html.split("<h2>Assistências</h2>")
        self.assertIn("<strong>S.Vryzas</strong><small>TIERES</small>", scorers)
        self.assertRegex(scorers, r"(?s)S\.Vryzas.*?Grécia.*?<strong>2</strong>")
        self.assertRegex(scorers, r"(?s)J\.Leko.*?Croácia.*?<strong>1</strong>")
        self.assertRegex(assists, r"(?s)Karagounis.*?<strong>2</strong>")
        self.assertNotIn("J.Leko", assists)  # gol sem assistência
        # Página do jogo: os gols de cada lado do ponto de vista do campeonato (mandante = ANDERSHOW).
        page = client.get("/torneios/liga-1/jogos/%d" % match_id).get_data(as_text=True)
        self.assertNotIn("gols-a-confirmar", page)
        self.assertIn(">Ver placar</a>", page)
        home, away = page.split('class="match-ball"')
        self.assertIn("<li>J.Leko 20'</li>", home)
        self.assertEqual(away.count("<li>S.Vryzas 17' <small>(Karagounis)</small></li>"), 2)
        # Placar corrigido à mão (outro que o lido do jogo): os gols lidos não valem.
        with self.app.app_context():
            get_db().execute("UPDATE tournament_matches SET home_goals = 3 WHERE status = 'confirmed'")
            get_db().commit()
        self.assertNotIn("S.Vryzas", client.get("/torneios/liga-1?aba=artilharia").get_data(as_text=True))

    def test_scorer_prize_goes_to_the_entry_that_controlled_the_scorer(self):
        """Premiação para artilheiro e assistência: o gol lido do jogo vira a inscrição de
        quem controlava o lado (o mandante do campeonato, ANDERSHOW, é a VISITA no jogo)."""
        from app.tournament import reports, store
        t, group, (tieres, anders, third) = self.make_league()
        with self.app.app_context():
            get_db().execute("UPDATE tournaments SET scorer_prize = 1")
            get_db().commit()
        self.finish_live(goals=(2, 1))  # TIERES (LOCAL) 2 x 1 ANDERSHOW
        with self.app.app_context():
            db = get_db()
            reports.auto_confirm(db, at=datetime.now(timezone.utc) + timedelta(hours=25))
            db.commit()
            db.execute("UPDATE tournament_matches SET bonus_cents = 51")  # um bônus ímpar
            db.commit()
            plan = store.scorer_prize_plan(db, store.get_tournament(db, t))
        self.assertEqual(plan["goals"], 2)
        self.assertEqual(plan["scorers"], [(tieres, 26)])  # S.Vryzas, de TIERES: metade + o centavo
        self.assertEqual(plan["assists"], [(tieres, 25)])  # Karagounis

    def test_championship_game_page_while_live(self):
        self.make_league()
        self.post(state(goals=(1, 0)))  # rolando agora
        match_id = self.rows("SELECT id FROM tournament_matches")[0]["id"]
        page = self.app.test_client().get("/torneios/liga-1/jogos/%d" % match_id).get_data(as_text=True)
        self.assertIn(">Placar Ao Vivo</a>", page)
        self.assertIn('class="live-scorers match-scorers pending"', page)
        self.assertIn("A partida está rolando agora", page)

    def test_friendly_scorers_on_the_back_of_the_card(self):
        with self.app.app_context():
            db = get_db()
            fid = db.execute("INSERT INTO friendly_matches (home_id, away_id, status, created_at, updated_at) "
                             "VALUES (?, ?, 'accepted', ?, ?)", (self.tieres, self.anders, now(), now())).lastrowid
            db.commit()
        client = self.app.test_client()
        # Sem jogos ainda: o (i) do amistoso no título, sem a bola.
        with client.session_transaction() as sess:
            sess["player_id"] = self.tieres
        page = client.get("/torneios/amistosos/%d" % fid).get_data(as_text=True)
        self.assertNotIn("flip-ball", page)
        self.assertIn('data-dialog="amistoso-info-%d"' % fid, page)
        # Um jogo já basta para a bola e o verso (uma vez só na página).
        self.play(1000, (2, 1))
        self.end_session()
        self.cards()
        page = client.get("/torneios/amistosos/%d" % fid).get_data(as_text=True)
        self.assertIn('class="flip-ball" data-card-flip', page)
        self.assertEqual(page.count("<h2>Artilharia</h2>"), 1)
        with self.app.app_context():
            db = get_db()
            fid = db.execute("INSERT INTO friendly_matches (home_id, away_id, status, created_at, updated_at) "
                             "VALUES (?, ?, 'accepted', ?, ?)", (self.tieres, self.anders, now(), now())).lastrowid
            db.execute("UPDATE live_sessions SET ended_at = ?",
                       ((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds"),))
            db.commit()
        self.play(40000, (1, 0))
        self.play(80000, (2, 2))
        self.end_session()
        self.cards()
        page = client.get("/torneios/amistosos/%d" % fid).get_data(as_text=True)
        self.assertIn("Soma de 2 a confirmar deste amistoso", page)  # amistoso reportado, ainda sem confirmação
        scorers, assists = page.split("<h2>Assistências</h2>")
        # Time não identificado: na coluna Time, a foto de quem jogou (com o rank) e o nick; o nick embaixo
        # do jogador do jogo só aparece no celular (no lugar do da coluna Time - site.css .scorer-nick).
        self.assertRegex(scorers, r"(?s)S\.Vryzas</strong><small class=\"scorer-nick-under\">TIERES</small></span></td>\s*<td><span class=\"entry\"><span class=\"scorer-people\">.*?rank-badge.*?<span class=\"scorer-nick\" title=\"TIERES\">TIERES</span>.*?<strong>3</strong>")
        self.assertRegex(scorers, r"(?s)J\.Leko</strong><small class=\"scorer-nick-under\">ANDERSHOW</small></span></td>\s*<td><span class=\"entry\"><span class=\"scorer-people\">.*?<span class=\"scorer-nick\" title=\"ANDERSHOW\">ANDERSHOW</span>.*?<strong>2</strong>")
        self.assertNotIn("Não identificado", page)
        self.assertRegex(assists, r"(?s)Karagounis.*?<strong>3</strong>")

    # --- Partida interrompida sem prazo e o Reconectar ---------------------------

    def reconnect(self, session_id, phase="start", name="TIERES"):
        """O aviso do Reconectar que o DLL de um PC manda: o host escolheu o
        replay (start) ou o jogo acabou antes de ele liberar os controles (cancel)."""
        return self.app.test_client().post(
            "/api/live/reconnect", headers={"Authorization": "Bearer " + self.token(name)},
            data={"session": session_id, "phase": phase})

    def interrupted_league_game(self):
        """Liga: TIERES x ANDERSHOW parou em 0 x 2 (o TIERES saiu) e o placar
        de quando parou virou o reporte. O replay da sessão é o t0."""
        self.make_league()
        self.post(state(kickoff=1000, frame=5000, goals=(0, 2)))
        self.abandon(1000)
        self.stream([("TIERES", 5400)])
        self.cards()
        return self.rows("SELECT id FROM live_matches")[0]["id"], self.rows("SELECT id FROM tournament_matches")[0]["id"]

    def test_interrupted_game_has_no_deadline_and_one_confirmation_releases_it(self):
        from app.tournament import reports
        live_id, match_id = self.interrupted_league_game()
        match = self.rows("SELECT * FROM tournament_matches")[0]
        self.assertEqual((match["status"], match["interrupted"], match["quitter_id"]), ("reported", 1, self.tieres))
        with self.app.app_context():
            db = get_db()
            self.assertIsNone(reports.deadline(db, match))
            # Nem dias depois ele vale sozinho.
            self.assertEqual(reports.auto_confirm(db, at=datetime.now(timezone.utc) + timedelta(days=10)), 0)
        self.assertEqual(self.rows("SELECT status FROM tournament_matches")[0]["status"], "reported")
        anders = self.player(self.anders)
        page = anders.get("/torneios/liga-1/jogos/%d" % match_id).get_data(as_text=True)
        self.assertIn("A partida foi interrompida com 2 x 0", page)
        self.assertIn("Ele não é confirmado automaticamente: vale quando um dos dois confirmar", page)
        self.assertNotIn("sem resposta até", page)
        mine = anders.get("/torneios/meus-jogos").get_data(as_text=True)
        self.assertIn("Partida interrompida: vale se um dos dois confirmar", mine)
        self.assertNotIn("Confirmação automática em", mine)
        # Um dos dois confirma pelo card: já vale.
        reply = anders.post("/ao-vivo/%d/confirmar" % live_id, data={"csrf_token": CSRF})
        self.assertEqual(reply.json["ok"], 1)
        self.assertEqual(self.rows("SELECT status FROM tournament_matches")[0]["status"], "confirmed")
        # Liberado: o Reconectar não reabre mais a partida.
        self.assertIn("id=0", self.reconnect("t0").get_data(as_text=True))
        self.assertEqual(self.rows("SELECT status FROM live_matches")[0]["status"], "abandoned")

    def test_reconnect_reopens_the_interrupted_game_and_continues_it(self):
        live_id, match_id = self.interrupted_league_game()
        # Outra partida ao vivo, mais nova: a que está "Reconectando" fica em primeiro mesmo assim.
        self.post(state(kickoff=7000, goals=(0, 0)), players="TERCEIRO,outro")
        self.assertIn("id=%d" % live_id, self.reconnect("t0").get_data(as_text=True))
        self.reconnect("t0", name="ANDERSHOW")  # o outro PC avisa também
        live = self.rows("SELECT * FROM live_matches WHERE id = ?", live_id)[0]
        self.assertEqual((live["status"], live["reconnect_session"], live["game_report"]), ("live", "t0", None))
        self.assertIsNotNone(live["reconnecting_at"])
        # O placar de quando parou sai (sem confirmação): vale o fim da partida retomada.
        match = self.rows("SELECT * FROM tournament_matches")[0]
        self.assertEqual((match["status"], match["interrupted"], match["quitter_id"]), ("scheduled", 0, None))
        last = self.rows("SELECT * FROM match_reports ORDER BY id DESC LIMIT 1")[0]
        self.assertEqual(last["action"], "clear")
        self.assertIn("Reconectaram a partida no RetroArch TIERES (Ao vivo nº %d)" % live_id, last["comment"])
        cards = self.cards().split('<article class="live-card')
        self.assertEqual(len(cards), 3)
        first = cards[1]
        self.assertTrue(first.startswith('">'))  # não é "ended"
        self.assertIn("ANDERSHOW", first)
        self.assertIn('<span class="live-clock on">Reconectando</span>', first)
        self.assertIn('<span class="live-context-line">Liga WE Camp</span><span class="live-context-line">Liga: Rodada 1</span>', first)
        self.assertNotIn('class="live-badge"', first)
        self.assertNotIn("Sem sinal", first)  # sem informe há 3 minutos, mas esperando o host
        self.assertNotIn("data-live-confirm", self.cards(self.player(self.anders)))
        # O host liberou os controles: os PCs mandam a partida retomada (pontapé 0, os
        # quadros do 1) com a sessão do replay - na sala nova, o ANDERSHOW é o 1P.
        resumed = dict(kickoff=0, pads=(1, 0), clock=6000)
        self.post(state(frame=30, goals=(0, 2), **resumed), players="ANDERSHOW,TIERES", resume="t0")
        rows = self.rows("SELECT * FROM live_matches WHERE players_json LIKE '%TIERES%'")
        self.assertEqual(len(rows), 1)  # o mesmo card
        self.assertEqual((rows[0]["status"], rows[0]["reconnecting_at"], rows[0]["frame_base"]), ("live", None, 5000))
        first = self.cards().split('<article class="live-card')[1]
        self.assertIn('<span class="live-badge">Ao vivo</span>', first)
        self.assertNotIn("Reconectando", first)
        # Os quadros novos somam os de antes: o informe retomado é o mais adiantado.
        self.post(state(frame=600, goals=(1, 2), **resumed), players="ANDERSHOW,TIERES", resume="t0")
        self.assertEqual(self.rows("SELECT local_goals FROM live_matches WHERE id = ?", live_id)[0]["local_goals"], 1)
        # O fim da partida retomada nos 2 PCs: ela reporta o jogo (como um jogo terminado).
        self.post(state(frame=90000, goals=(1, 2), period=1, final=True, **dict(resumed, clock=0)),
                  players="ANDERSHOW,TIERES", resume="t0")
        self.settle()
        self.cards()
        match = self.rows("SELECT * FROM tournament_matches")[0]
        report = self.last_report()
        self.assertEqual((match["status"], match["interrupted"], report["home_goals"], report["away_goals"]),
                         ("reported", 0, 2, 1))
        self.assertEqual(self.rows("SELECT game_report FROM live_matches WHERE id = ?", live_id)[0]["game_report"],
                         "reportado")

    def test_resumed_game_does_not_blame_the_drop_that_was_reconnected(self):
        """A saída que interrompeu a partida (no replay da sessão retomada) não é
        "saiu no meio do jogo" da partida retomada que terminou - nem com aquela
        sessão ainda aberta (o PC caiu e ela não fechou). O teste de cima falhava
        de vez em quando por isso: a sessão fechada no mesmo segundo do fim."""
        live_id, match_id = self.interrupted_league_game()
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE live_sessions SET status = 'live', ended_at = NULL WHERE session_id = 't0'")
            db.commit()
        self.reconnect("t0")
        resumed = dict(kickoff=0, pads=(1, 0), clock=6000)
        self.post(state(frame=30, goals=(0, 2), **resumed), players="ANDERSHOW,TIERES", resume="t0")
        self.post(state(frame=90000, goals=(1, 2), period=1, final=True, **dict(resumed, clock=0)),
                  players="ANDERSHOW,TIERES", resume="t0")
        self.settle()
        self.cards()
        self.assertEqual(self.rows("SELECT game_report FROM live_matches WHERE id = ?", live_id)[0]["game_report"],
                         "reportado")
        match = self.rows("SELECT * FROM tournament_matches")[0]
        self.assertEqual((match["status"], match["quitter_id"]), ("reported", None))

    def test_second_reconnect_of_the_resumed_replay_continues_the_same_card(self):
        """O 2º Reconectar escolhe o replay da partida retomada (live_sessions.
        resume_of = o replay do 1º): continua o mesmo card. Abria outro - o card
        guardava o replay do 1º e o fim da retomada anterior ficava fora da
        janela de tempo (TUTORIAL x TIERES, 03/12/2026)."""
        self.post(state(kickoff=1000, frame=5000, goals=(0, 2)))
        self.abandon(1000)
        self.stream([("TIERES", 5400)])  # t0: o replay da partida
        live_id = self.rows("SELECT id FROM live_matches")[0]["id"]
        resumed = dict(kickoff=0, clock=6000)
        self.assertIn("id=%d" % live_id, self.reconnect("t0").get_data(as_text=True))
        self.post(state(frame=30, goals=(0, 2), **resumed), resume="t0")
        self.post(state(frame=900, goals=(1, 2), **resumed), resume="t0")
        self.abandon(1000, minutes=5)  # a partida retomada parou também, há 5 min
        self.stream([("TIERES", 1000)])  # t1: o replay da partida retomada, que começou depois
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE live_sessions SET resume_of = 't0', started_at = ? WHERE session_id = 't1'",
                       ((datetime.now(timezone.utc) - timedelta(minutes=2)).replace(microsecond=0).isoformat(),))
            db.commit()
        self.assertIn("id=%d" % live_id, self.reconnect("t1").get_data(as_text=True))
        self.post(state(frame=30, goals=(1, 2), **resumed), resume="t1")
        rows = self.rows("SELECT * FROM live_matches")
        self.assertEqual(len(rows), 1)  # o mesmo card
        self.assertEqual((rows[0]["status"], rows[0]["reconnect_session"], rows[0]["local_goals"]), ("live", "t1", 1))

    def test_resumed_score_reopens_even_without_the_reconnect_notice(self):
        live_id, match_id = self.interrupted_league_game()
        self.post(state(kickoff=0, frame=30, goals=(0, 2), clock=6000), resume="t0")
        live = self.rows("SELECT * FROM live_matches")
        self.assertEqual(len(live), 1)
        self.assertEqual((live[0]["status"], live[0]["reconnect_session"]), ("live", "t0"))
        self.assertEqual(self.rows("SELECT status FROM tournament_matches")[0]["status"], "scheduled")

    def test_reconnect_cancelled_goes_back_to_the_interrupted_game(self):
        live_id, match_id = self.interrupted_league_game()
        before = self.rows("SELECT finished_at, updated_at FROM live_matches")[0]
        self.reconnect("t0")
        self.assertIn("id=%d" % live_id, self.reconnect("t0", phase="cancel").get_data(as_text=True))
        live = self.rows("SELECT * FROM live_matches")[0]
        self.assertEqual((live["status"], live["reconnecting_at"], live["finished_at"], live["updated_at"]),
                         ("abandoned", None, before["finished_at"], before["updated_at"]))
        self.assertIn(">Interrompido<", self.cards())
        # O placar de quando parou volta, sem prazo, com quem saiu.
        match = self.rows("SELECT * FROM tournament_matches")[0]
        self.assertEqual((match["status"], match["interrupted"], match["quitter_id"]), ("reported", 1, self.tieres))

    def test_reconnect_without_releasing_the_controls_times_out(self):
        live_id, match_id = self.interrupted_league_game()
        self.reconnect("t0")
        self.assertIn("Reconectando", self.cards())
        old = (datetime.now(timezone.utc) - timedelta(minutes=21)).replace(microsecond=0).isoformat()
        with self.app.app_context():
            db = get_db()
            # (O último informe também é velho: sem ele, conta o mais novo dos dois.)
            db.execute("UPDATE live_matches SET reconnecting_at = ?, updated_at = ?", (old, old))
            db.commit()
        self.assertIn(">Interrompido<", self.cards())
        self.assertEqual(self.rows("SELECT reconnecting_at FROM live_matches")[0]["reconnecting_at"], None)
        self.assertEqual(self.rows("SELECT status, interrupted FROM tournament_matches")[0]["interrupted"], 1)

    def test_reconnect_needs_a_player_of_the_match(self):
        live_id, match_id = self.interrupted_league_game()
        self.assertEqual(self.app.test_client().post("/api/live/reconnect", data={"session": "t0"}).status_code, 401)
        self.assertIn("id=0", self.reconnect("t0", name="TERCEIRO").get_data(as_text=True))
        self.assertIn("id=0", self.reconnect("nao-existe").get_data(as_text=True))
        self.assertEqual(self.reconnect("", name="TIERES").status_code, 400)
        self.assertEqual(self.rows("SELECT status FROM live_matches")[0]["status"], "abandoned")

    def test_playing_again_replaces_a_pending_interrupted_report(self):
        live_id, match_id = self.interrupted_league_game()
        # Depois (sem o Reconectar), jogaram de novo: a partida nova vai para o
        # mesmo jogo, e o placar de quando a outra parou sai.
        self.post(state(kickoff=3000, frame=9000, goals=(1, 0)))
        rows = self.rows("SELECT * FROM live_matches ORDER BY id")
        self.assertEqual(rows[1]["tournament_match_id"], match_id)
        self.assertEqual(rows[0]["game_report"], "jogaram de novo: vale a partida seguinte")
        match = self.rows("SELECT * FROM tournament_matches")[0]
        self.assertEqual((match["status"], match["interrupted"], match["quitter_id"]), ("scheduled", 0, None))
        last = self.rows("SELECT * FROM match_reports ORDER BY id DESC LIMIT 1")[0]
        self.assertIn("Jogaram de novo no RetroArch TIERES (Ao vivo nº %d)" % rows[1]["id"], last["comment"])
        self.post(state(kickoff=3000, frame=90000, goals=(1, 0), period=1, clock=0, final=True))
        self.settle()
        self.cards()
        report = self.last_report()
        self.assertEqual((report["home_goals"], report["away_goals"]), (0, 1))
        self.assertEqual(self.rows("SELECT status, interrupted FROM tournament_matches")[0]["interrupted"], 0)

    def test_reconnect_a_friendly_game(self):
        with self.app.app_context():
            db = get_db()
            fid = db.execute("INSERT INTO friendly_matches (home_id, away_id, status, created_at, updated_at) "
                             "VALUES (?, ?, 'accepted', ?, ?)", (self.tieres, self.anders, now(), now())).lastrowid
            db.commit()
        self.post(state(kickoff=1000, frame=5000, goals=(1, 0)))
        self.abandon(1000)
        self.stream([("TIERES", 5400)])
        live_id = self.rows("SELECT id FROM live_matches")[0]["id"]
        self.assertIn("id=%d" % live_id, self.reconnect("t0").get_data(as_text=True))
        self.assertIn("Reconectando", self.cards())
        self.post(state(kickoff=0, frame=30, goals=(1, 0), clock=6000), resume="t0")
        live = self.rows("SELECT * FROM live_matches")
        self.assertEqual([(r["id"], r["status"], r["friendly_id"]) for r in live], [(live_id, "live", fid)])

    def test_reconnect_a_friendly_game_after_the_session_ended(self):
        """Amistoso de 2 jogos: o 1º parou e a sessão acabou - ele fica esperando
        os outros jogos. O Reconectar continua o mesmo card (é o jogo 1, não o 2º)
        e o fim dele entra na soma (TIERES x JeffersonCoimbra, 30/11/2026)."""
        fid = self.tiebreak_friendly(5, games=2)
        self.post(state(kickoff=1000, frame=5000, goals=(0, 1)))
        self.abandon(1000)
        self.stream([("TIERES", 5400)])  # o replay t0, a sessão acabou
        self.cards()
        live_id = self.rows("SELECT id FROM live_matches")[0]["id"]
        self.assertEqual(self.rows("SELECT game_report FROM live_matches")[0]["game_report"],
                         "esperando os outros jogos do amistoso")
        self.assertIn("id=%d" % live_id, self.reconnect("t0").get_data(as_text=True))
        self.assertIn("Reconectando", self.cards())
        resumed = dict(kickoff=0, clock=6000)
        self.post(state(frame=30, goals=(0, 1), **resumed), resume="t0")
        live = self.rows("SELECT * FROM live_matches")
        self.assertEqual([(r["id"], r["status"], r["game_report"]) for r in live], [(live_id, "live", None)])
        self.assertIn("Amistoso · Jogo 1 de 2", self.cards())
        # O fim da partida retomada nos 2 PCs: o jogo 1 vale 3 x 2, e o amistoso espera o 2º.
        self.post(state(frame=90000, goals=(3, 2), period=1, final=True, **dict(resumed, clock=0)), resume="t0")
        self.settle()
        self.end_session()
        self.cards()
        self.assertEqual(self.rows("SELECT status FROM friendly_matches WHERE id = ?", fid)[0]["status"], "accepted")
        self.assertEqual(self.rows("SELECT game_report FROM live_matches")[0]["game_report"],
                         "esperando os outros jogos do amistoso")
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["player_id"] = self.tieres
        self.assertIn("Jogos: 1 de 2 (soma 3 x 2) - falta 1 jogo.",
                      client.get("/torneios/amistosos/%d" % fid).get_data(as_text=True))

    def test_reconnect_reopens_an_unconfirmed_reported_friendly_game_and_recalculates(self):
        """Reconectar após a soma não confirmada continua o mesmo jogo e recompõe o agregado."""
        fid = self.tiebreak_friendly(5, games=1)
        self.post(state(kickoff=1000, frame=5000, goals=(0, 1)))
        self.abandon(1000)
        self.stream([("TIERES", 5400)])
        self.cards()
        live_id = self.rows("SELECT id FROM live_matches WHERE friendly_id = ?", fid)[0]["id"]
        friendly = self.rows("SELECT * FROM friendly_matches WHERE id = ?", fid)[0]
        self.assertEqual((friendly["status"], friendly["game_report"], friendly["home_goals"], friendly["away_goals"]),
                         ("reported", 1, 0, 1))

        self.assertIn("id=%d" % live_id, self.reconnect("t0").get_data(as_text=True))
        friendly = self.rows("SELECT * FROM friendly_matches WHERE id = ?", fid)[0]
        live = self.rows("SELECT * FROM live_matches WHERE id = ?", live_id)[0]
        self.assertEqual((friendly["status"], friendly["game_report"], friendly["quitter_id"]),
                         ("accepted", 0, None))
        self.assertEqual((live["status"], live["reconnect_session"], live["game_report"]),
                         ("live", "t0", None))

        resumed = dict(kickoff=0, clock=6000)
        self.post(state(frame=30, goals=(1, 0), **resumed), resume="t0")
        self.post(state(frame=90000, goals=(2, 1), period=1, final=True,
                        **dict(resumed, clock=0)), resume="t0")
        self.settle()
        self.end_session()
        self.cards()

        live = self.rows("SELECT * FROM live_matches WHERE id = ?", live_id)[0]
        friendly = self.rows("SELECT * FROM friendly_matches WHERE id = ?", fid)[0]
        game = self.rows("SELECT * FROM friendly_games WHERE friendly_id = ? AND live_match_id = ?",
                         fid, live_id)[0]
        self.assertEqual((live["status"], live["local_goals"], live["visita_goals"], live["agreed"]),
                         ("finished", 2, 1, 1))
        self.assertEqual((friendly["status"], friendly["home_goals"], friendly["away_goals"], friendly["quitter_id"]),
                         ("reported", 2, 1, None))
        self.assertEqual((game["home_goals"], game["away_goals"], game["quit"]), (2, 1, 0))
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM live_matches WHERE friendly_id = ?", fid)[0]["n"], 1)

    def test_old_pending_interrupted_reports_lose_the_deadline(self):
        from app.db import ensure_live_columns
        self.make_league()
        with self.app.app_context():
            db = get_db()
            match_id = db.execute("SELECT id FROM tournament_matches").fetchone()["id"]
            db.execute("UPDATE tournament_matches SET status = 'reported', reported_at = ? WHERE id = ?", (now(), match_id))
            db.execute("INSERT INTO match_reports (match_id, action, home_goals, away_goals, comment, created_at) "
                       "VALUES (?, 'report', 0, 0, ?, ?)",
                       (match_id, "Partida interrompida no RetroArch TIERES (Ao vivo nº 7): vale o placar de quando parou.",
                        now()))
            db.execute("ALTER TABLE tournament_matches DROP COLUMN interrupted")
            ensure_live_columns(db)
            db.commit()
        self.assertEqual(self.rows("SELECT interrupted FROM tournament_matches")[0]["interrupted"], 1)


    # --- Administrador: ocultar o card -------------------------------------------

    def test_admin_hides_a_card_from_players_and_visitors(self):
        t, group, entries = self.make_league()
        self.post(state(goals=(1, 0)))
        live_id = self.rows("SELECT id FROM live_matches")[0]["id"]
        admin, player = self.admin(), self.player(self.tieres)
        self.assertIn("live-mini", self.table())
        self.assertNotIn("live-hide-form", self.cards())  # visitantes e jogadores não têm o botão
        self.assertNotIn("live-hide-form", self.cards(player))
        self.assertIn('<button type="submit" class="secondary live-act" title="Ocultar o card para jogadores e visitantes"><span class="live-act-text">Ocultar</span></button>',
                      self.cards(admin))
        # Só o administrador oculta.
        self.assertEqual(player.post("/ao-vivo/%d/ocultar" % live_id, data={"csrf_token": CSRF, "ocultar": "1"}).status_code, 302)
        self.assertEqual(self.rows("SELECT hidden FROM live_matches")[0]["hidden"], 0)
        reply = admin.post("/ao-vivo/%d/ocultar" % live_id, data={"csrf_token": CSRF, "ocultar": "1", "voltar": "/ao-vivo?jogador=TIERES"})
        self.assertEqual((reply.status_code, reply.headers["Location"]), (302, "/ao-vivo?jogador=TIERES"))
        self.assertEqual(self.rows("SELECT hidden FROM live_matches")[0]["hidden"], 1)
        # Some para visitantes e jogadores: cards, a partida pelo link e o placar ao vivo da tabela.
        for client in (None, player):
            self.assertNotIn("TIERES", without_suggestions(self.cards(client)))
            page = (client or self.app.test_client()).get("/ao-vivo?partida=%d" % live_id).get_data(as_text=True)
            self.assertIn('<p class="muted" data-live-empty >Nenhuma partida com esses filtros.</p>', page)
        self.assertNotIn("live-mini", self.table())
        # O administrador continua vendo, esmaecido, com "Oculto" e "Mostrar".
        html = self.cards(admin)
        self.assertIn('class="live-card is-hidden"', html)
        self.assertIn('title="Só o administrador vê este card">Oculto</span>', html)
        self.assertIn(">Mostrar</span></button>", html)
        # O selo "Oculto" embaixo do status (depois do tempo de jogo), como os outros selos.
        self.assertLess(html.index('class="live-clock'), html.index(">Oculto</span>"))
        self.assertIn("live-mini", admin.get("/torneios/liga-1/tabela-ao-vivo").get_data(as_text=True))
        # O resultado não muda: a partida segue valendo para o jogo do campeonato.
        self.assertIsNotNone(self.rows("SELECT tournament_match_id FROM live_matches")[0]["tournament_match_id"])
        # Mostrar de novo (sem "voltar", nem de outro site: o Ao vivo).
        reply = admin.post("/ao-vivo/%d/ocultar" % live_id, data={"csrf_token": CSRF, "ocultar": "0", "voltar": "//outro.site/x"})
        self.assertEqual(reply.headers["Location"], "/ao-vivo")
        self.assertIn("TIERES", self.cards())
        self.assertIn("live-mini", self.table())
        # Sem o token do formulário: recusado.
        self.assertEqual(admin.post("/ao-vivo/%d/ocultar" % live_id, data={"ocultar": "1"}).status_code, 400)

    # --- Excluir o card de uma partida interrompida (live.delete_card) ---------------

    def interrupted(self, kickoff=1000, goals=(0, 0)):
        """Partida interrompida (sem sinal: reap) entre TIERES e ANDERSHOW; devolve o id."""
        self.post(state(kickoff=kickoff, frame=kickoff + 3000, goals=goals))
        self.abandon(kickoff)
        return self.rows("SELECT id FROM live_matches WHERE kickoff_frame = ?", kickoff)[0]["id"]

    def test_interrupted_filter(self):
        """A caixa "Partidas interrompidas" do filtro (interrompidas=1): só as interrompidas."""
        stopped = self.interrupted()
        self.post(state(kickoff=9000, period=1, clock=0, goals=(1, 0), final=True))
        self.assertEqual(self.cards().count('<article class="live-card'), 2)
        html = self.cards(interrompidas="1")
        self.assertEqual(html.count('<article class="live-card'), 1)
        self.assertIn("Interrompido", html)
        self.assertEqual(self.cards(interrompidas="1", jogador="ninguem"), "")
        page = self.app.test_client().get("/ao-vivo?interrompidas=1").get_data(as_text=True)
        self.assertIn('name="interrompidas" value="1" checked', page)
        self.assertIn("/ao-vivo/cards?interrompidas=1", page)  # a recarga dos cards mantém o filtro
        self.assertNotIn('value="1" checked', self.app.test_client().get("/ao-vivo").get_data(as_text=True))
        self.assertEqual(stopped, self.rows("SELECT id FROM live_matches WHERE status = 'abandoned'")[0]["id"])

    def test_interrupted_championship_card_buttons_in_one_row(self):
        """Jogo de campeonato interrompido: Contestar, Confirmar e Excluir na mesma linha
        de botões, embaixo do placar; o Excluir com a cor de perigo."""
        live_id, match_id = self.interrupted_league_game()
        html = self.cards(self.player(self.anders))
        actions = html[html.index('class="live-actions"'):html.index('class="live-card-foot"')]
        self.assertEqual(actions.count('class="button secondary live-act"'), 1)  # Contestar
        self.assertEqual(actions.count('class="live-act" data-live-confirm='), 1)  # Confirmar
        self.assertIn('class="danger live-delete live-act" data-dialog="excluir-%d"' % live_id, actions)
        self.assertIn('interrompida"><span class="live-act-text">Excluir</span>', actions)
        foot = html[html.index('class="live-card-foot"'):]
        self.assertNotIn("live-act", foot)  # nada de botão de jogador no rodapé

    def mails(self):
        box = self.app.extensions.setdefault("mail_outbox", [])
        sent = [(m["To"], m["Subject"], m.get_body(("plain",)).get_content()) for m in box]
        box.clear()
        return sent

    def delete(self, client, live_id, **data):
        return client.post("/ao-vivo/%d/excluir" % live_id, data={"csrf_token": CSRF, **data})

    def test_both_players_delete_an_interrupted_card(self):
        from app import live
        from app.tournament import free
        live_id = self.interrupted()
        self.post(state(kickoff=50000, frame=60000, goals=(1, 0)))  # a partida seguinte, ao vivo: sem "Excluir"
        with self.app.app_context():
            outsider = add_player(get_db(), "OUTRO")
            get_db().commit()
        tieres, anders, admin = self.player(self.tieres), self.player(self.anders), self.admin()
        # Só quem jogou a partida interrompida vê o "Excluir" (e a janela dele).
        for client in (None, admin, self.player(outsider)):
            self.assertNotIn('data-dialog="excluir-', self.cards(client))
        html = self.cards(tieres)
        self.assertEqual(html.count('data-dialog="excluir-'), 1)
        self.assertIn('data-dialog="excluir-%d"' % live_id, html)
        self.assertIn('<dialog class="form-dialog" id="excluir-%d"' % live_id, html)
        self.assertIn("Ele só sai do site quando ANDERSHOW excluir também: avisamos por e-mail que você excluiu.", html)
        # Em Meus jogos e no número do menu dos dois.
        for client in (tieres, anders):
            page = client.get("/torneios/meus-jogos").get_data(as_text=True)
            self.assertIn('id="card-%d"' % live_id, page)
            self.assertIn("Partida interrompida: o card pode ser excluído", page)
            self.assertIn('title="Jogos esperando você">1</span>', page)
            self.assertIn("Esperando você (1)", page)
        # Quem não jogou não exclui.
        self.delete(self.player(outsider), live_id)
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM live_match_deletions")[0]["n"], 0)
        # O TIERES exclui (em Meus jogos): o ANDERSHOW recebe o e-mail com o link do card.
        self.mails()
        reply = self.delete(tieres, live_id, voltar="meus-jogos")
        self.assertEqual((reply.status_code, reply.headers["Location"]), (302, "/torneios/meus-jogos"))
        [(to, subject, body)] = self.mails()
        self.assertEqual((to, subject), ("ANDERSHOW@x.com", "TIERES excluiu o card da partida interrompida"))
        self.assertIn("TIERES excluiu do Ao vivo o card da partida interrompida TIERES x ANDERSHOW, de ", body)
        self.assertIn("O card só sai do site quando vocês dois excluírem.", body)
        self.assertIn("/ao-vivo?partida=%d#excluir-%d" % (live_id, live_id), body)
        # O card segue no site até o outro excluir, com o selo "TIERES excluiu" embaixo do
        # "Interrompido" para todos; o TIERES não tem mais o botão e vê quem falta no selo.
        self.assertIn('id="excluir-%d"' % live_id, self.cards(anders))
        self.assertIn('data-dialog="excluir-%d"' % live_id, self.cards(anders))
        html = self.cards(tieres)
        self.assertNotIn('data-dialog="excluir-%d"' % live_id, html)
        self.assertIn('title="Você excluiu este card: ele sai do site quando ANDERSHOW excluir também">TIERES excluiu</span>',
                      html)
        self.assertIn('title="O card sai do site quando todos os jogadores excluírem">TIERES excluiu</span>', self.cards())
        self.assertEqual(self.cards().count('<article class="live-card'), 2)
        page = tieres.get("/torneios/meus-jogos").get_data(as_text=True)
        self.assertNotIn('id="card-%d"' % live_id, page)
        self.assertNotIn('title="Jogos esperando você"', page)
        # Excluir de novo não manda outro e-mail.
        self.delete(tieres, live_id)
        self.assertEqual(self.mails(), [])
        page = anders.get("/torneios/meus-jogos").get_data(as_text=True)
        self.assertIn("TIERES já excluiu o card: exclua também", page)
        self.assertIn("<strong>TIERES</strong> já excluiu este card. Excluindo, ele sai do site.", page)
        # O ANDERSHOW exclui também: o card sai do site e a partida livre não conta mais.
        reply = self.delete(anders, live_id, voltar="/ao-vivo?jogador=ANDERSHOW")
        self.assertEqual(reply.headers["Location"], "/ao-vivo?jogador=ANDERSHOW")
        row = self.rows("SELECT * FROM live_matches WHERE id = ?", live_id)[0]
        self.assertEqual((row["hidden"], row["game_report"]), (1, "excluída pelos jogadores"))
        self.assertIsNotNone(row["deleted_at"])
        self.assertEqual(self.mails(), [])
        for client in (None, tieres, anders):
            html = self.cards(client)
            self.assertEqual(html.count('<article class="live-card'), 1)  # só a partida ao vivo
            self.assertNotIn("excluir-%d" % live_id, html)
            page = (client or self.app.test_client()).get("/ao-vivo?partida=%d" % live_id).get_data(as_text=True)
            self.assertIn('<p class="muted" data-live-empty >Nenhuma partida com esses filtros.</p>', page)
        for client in (tieres, anders):
            self.assertNotIn('id="card-%d"' % live_id, client.get("/torneios/meus-jogos").get_data(as_text=True))
        with self.app.test_request_context("/"):
            db = get_db()
            self.assertEqual(free.matches(db), [])
            self.assertFalse(live._can_reopen(db, row))  # o Reconectar abre outro card
        # O administrador ainda vê, com "Excluído"; o "Mostrar" desfaz a exclusão.
        html = self.cards(admin)
        self.assertIn('title="Os jogadores excluíram este card: só o administrador vê">Excluído</span>', html)
        self.assertIn('title="Mostrar o card para todos de novo (desfaz a exclusão dos jogadores)"><span class="live-act-text">Mostrar</span></button>', html)
        admin.post("/ao-vivo/%d/ocultar" % live_id, data={"csrf_token": CSRF, "ocultar": "0"})
        row = self.rows("SELECT * FROM live_matches WHERE id = ?", live_id)[0]
        self.assertEqual((row["hidden"], row["deleted_at"]), (0, None))
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM live_match_deletions")[0]["n"], 0)
        self.assertEqual(self.cards().count('<article class="live-card'), 2)

    def test_deleting_a_championship_card_withdraws_the_score_at_the_stop(self):
        self.make_league()  # mandante no campeonato = ANDERSHOW; no jogo o LOCAL é o TIERES
        self.post(state(kickoff=1000, frame=5000, goals=(0, 2)))
        self.abandon(1000)
        self.stream([("TIERES", 5400)])
        self.cards()
        match = self.rows("SELECT * FROM tournament_matches")[0]
        self.assertEqual((match["status"], match["interrupted"], match["quitter_id"]), ("reported", 1, self.tieres))
        live_id = self.rows("SELECT id FROM live_matches")[0]["id"]
        tieres, anders = self.player(self.tieres), self.player(self.anders)
        self.assertIn("O placar de quando a partida parou (0 x 2) deixa de valer no jogo do campeonato", self.cards(anders))
        self.mails()
        self.delete(tieres, live_id)
        [(to, _, body)] = self.mails()
        self.assertEqual(to, "ANDERSHOW@x.com")
        self.assertIn("o placar de quando a partida parou deixa de valer no jogo do campeonato", body)
        self.assertEqual(self.rows("SELECT status FROM tournament_matches")[0]["status"], "reported")
        self.delete(anders, live_id)
        match = self.rows("SELECT * FROM tournament_matches")[0]
        self.assertEqual((match["status"], match["interrupted"], match["quitter_id"], match["reported_at"]),
                         ("scheduled", 0, None, None))
        clear = self.rows("SELECT * FROM match_reports ORDER BY id DESC LIMIT 1")[0]
        self.assertEqual(clear["action"], "clear")
        self.assertIn("Os jogadores excluíram o card da partida interrompida no Ao vivo (nº %d)" % live_id, clear["comment"])
        self.assertNotIn("live-mini", self.table())
        # Jogam de novo: a partida nova vai para o mesmo jogo do campeonato.
        self.post(state(kickoff=90000, frame=95000, goals=(1, 1)))
        self.assertEqual(self.rows("SELECT tournament_match_id FROM live_matches WHERE kickoff_frame = 90000")[0][0],
                         match["id"])

    def test_both_delete_the_card_of_a_game_left_from_the_menu(self):
        """A abandonada pelo menu do jogo: com os dois excluindo o card (antes de
        o placar valer), o placar de quando parou sai e quem saiu não perde o
        triplo de XP - como na interrompida."""
        self.make_league()  # mandante no campeonato = ANDERSHOW; no jogo o LOCAL é o TIERES (controle 1)
        self.post(state(kickoff=1000, frame=5000, goals=(0, 2)))
        self.post(self.quit_state(1, kickoff=1000, frame=5400, goals=(0, 2)))
        self.stream([])
        self.abandon(1000)
        self.cards()
        match = self.rows("SELECT * FROM tournament_matches")[0]
        self.assertEqual((match["status"], match["interrupted"], match["quitter_id"]), ("reported", 0, self.tieres))
        live_id = self.rows("SELECT id FROM live_matches")[0]["id"]
        tieres, anders = self.player(self.tieres), self.player(self.anders)
        html = self.cards(anders)
        self.assertIn('data-dialog="excluir-%d"' % live_id, html)
        self.assertIn("O placar de quando a partida parou (0 x 2) deixa de valer no jogo do campeonato: o jogo volta a "
                      "ficar sem placar, para vocês jogarem de novo. E TIERES, que saiu da partida, não perde o "
                      "triplo de XP.", html)
        self.delete(tieres, live_id)
        self.assertEqual(self.rows("SELECT status FROM tournament_matches")[0]["status"], "reported")  # falta um
        self.delete(anders, live_id)
        match = self.rows("SELECT * FROM tournament_matches")[0]
        self.assertEqual((match["status"], match["quitter_id"], match["reported_at"]), ("scheduled", None, None))
        clear = self.rows("SELECT * FROM match_reports ORDER BY id DESC LIMIT 1")[0]
        self.assertEqual(clear["action"], "clear")
        self.assertIn("Os jogadores excluíram o card da partida interrompida no Ao vivo (nº %d)" % live_id, clear["comment"])
        # Jogam de novo: a partida nova vai para o mesmo jogo do campeonato.
        self.post(state(kickoff=90000, frame=95000, goals=(1, 1)))
        self.assertEqual(self.rows("SELECT tournament_match_id FROM live_matches WHERE kickoff_frame = 90000")[0][0],
                         match["id"])

    def test_confirmed_game_left_from_the_menu_cannot_be_deleted(self):
        from app.tournament import reports, store
        self.make_league()
        self.post(state(kickoff=1000, frame=5000, goals=(0, 2)))
        self.post(self.quit_state(1, kickoff=1000, frame=5400, goals=(0, 2)))
        self.stream([])
        self.abandon(1000)
        self.cards()
        match = self.rows("SELECT * FROM tournament_matches")[0]
        with self.app.app_context():
            db = get_db()
            tournament = store.get_tournament(db, self.rows("SELECT id FROM tournaments")[0]["id"])
            self.assertFalse(reports.confirm(db, tournament, match["id"], self.anders))  # falta o outro
            self.assertTrue(reports.confirm(db, tournament, match["id"], self.tieres))
            db.commit()
        match = self.rows("SELECT * FROM tournament_matches")[0]
        self.assertEqual((match["status"], match["quitter_id"]), ("confirmed", self.tieres))
        live_id = self.rows("SELECT id FROM live_matches")[0]["id"]
        self.assertNotIn("excluir-%d" % live_id, self.cards(self.player(self.anders)))
        self.delete(self.player(self.tieres), live_id)
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM live_match_deletions")[0]["n"], 0)

    def test_cards_that_count_cannot_be_deleted(self):
        from app.tournament import free, reports, store
        # Partida livre com o placar final sendo combinado: o card ainda exclui, mas ela fica em
        # Meus jogos só pelo placar (não duas vezes)...
        live_id = self.interrupted()
        tieres, anders = self.player(self.tieres), self.player(self.anders)
        with self.app.app_context():
            db = get_db()
            free.report(db, live_id, self.tieres, 1, 0)
            db.commit()
        self.assertIn('data-dialog="excluir-%d"' % live_id, self.cards(anders))
        self.assertIn("O placar final proposto para esta partida sai junto.", self.cards(anders))
        page = anders.get("/torneios/meus-jogos").get_data(as_text=True)
        self.assertIn('id="partida-livre-%d"' % live_id, page)
        self.assertNotIn('id="card-%d"' % live_id, page)
        # ... e, com o placar final combinado pelos dois, ela vale: não exclui mais.
        with self.app.app_context():
            db = get_db()
            free.confirm(db, live_id, self.anders)
            db.commit()
        self.assertNotIn('data-dialog="excluir-', self.cards(tieres))
        self.assertNotIn('id="card-', tieres.get("/torneios/meus-jogos").get_data(as_text=True))
        self.delete(tieres, live_id)
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM live_match_deletions")[0]["n"], 0)
        # Jogo de campeonato com o placar de quando parou já confirmado.
        self.make_league()
        self.post(state(kickoff=7000, frame=9000, goals=(0, 1)))
        self.abandon(7000)
        self.cards()
        match = self.rows("SELECT * FROM tournament_matches")[0]
        with self.app.app_context():
            db = get_db()
            reports.confirm(db, store.get_tournament(db, self.rows("SELECT id FROM tournaments")[0]["id"]),
                            match["id"], self.anders)
            db.commit()
        self.assertEqual(self.rows("SELECT status FROM tournament_matches")[0]["status"], "confirmed")
        championship = self.rows("SELECT id FROM live_matches WHERE kickoff_frame = 7000")[0]["id"]
        self.assertNotIn("excluir-%d" % championship, self.cards(tieres))
        self.delete(tieres, championship)
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM live_match_deletions")[0]["n"], 0)

    # --- Fork novo: o card começa antes do pontapé (Walter, 2026-11-22) ---------------

    def wait_state(self, setup=900, waiting=1, frame=1200, **changes):
        """O card "Aguardando" do fork novo: aberto na tela de configuração da
        partida (ou no "Repeat") - os times escolhidos, sem placar."""
        return dict_state(state(kickoff=0, frame=frame, clock=0, goals=(0, 0), v=2, **changes), setup=setup, waiting=waiting)

    def played_state(self, setup=900, whistle=1900, **changes):
        """Um estado da partida do card que começou em `setup`, com o apito em `whistle`."""
        changes.setdefault("v", 2)
        return dict_state(state(**changes), setup=setup, whistle=whistle)

    def left(self, st, reporter="TIERES"):
        """A DLL avisa que o jogador saiu da sala (Leave, fechou o Kaillera) com o último estado."""
        return self.app.test_client().post("/api/live/match", headers={"Authorization": "Bearer " + self.token(reporter)},
                                           data={"state": st, "players": "TIERES,ANDERSHOW", "reporter": reporter, "left": "1",
                                                 "room": "PCSX ReARMed: Euro vs Copa America 2004.bin"})

    def test_card_waits_for_the_kickoff_and_keeps_its_key(self):
        self.post(self.wait_state())
        row = self.rows("SELECT * FROM live_matches")[0]
        self.assertEqual((row["status"], row["waiting"], row["setup_frame"], row["kickoff_frame"]), ("live", 1, 900, 0))
        html = self.cards()
        self.assertIn(">Aguardando o início da partida<", html)
        self.assertNotIn('class="live-badge"', html)  # sem o "Ao vivo" ...
        self.assertNotIn("live-clock on", html)  # ... nem o risco animado
        self.assertIn("GRECIA", html)
        # A partida começa: o mesmo card (a chave é o começo dele), agora ao vivo.
        self.post(self.played_state(kickoff=1000, frame=20000, goals=(1, 0)))
        rows = self.rows("SELECT * FROM live_matches")
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["waiting"], rows[0]["kickoff_frame"], rows[0]["whistle_frame"]), (0, 1000, 1900))
        html = self.cards()
        self.assertNotIn("Aguardando", html)
        self.assertIn('class="live-badge"', html)

    def test_restart_within_two_minutes_waits_again_on_the_same_card(self):
        self.post(self.wait_state())
        self.post(self.played_state(kickoff=1000, frame=5000, goals=(0, 0)))
        # Saíram pelo menu com 1 min de jogo e 0x0: o fork devolve o card ao "Aguardando".
        self.post(self.wait_state(waiting=2, frame=6000))
        row = self.rows("SELECT * FROM live_matches")[0]
        self.assertEqual((row["status"], row["waiting"], row["whistle_frame"]), ("live", 2, 0))
        self.assertIn(">Aguardando o reinício da partida<", self.cards())
        # O pontapé seguinte continua o mesmo card.
        self.post(self.played_state(kickoff=8000, whistle=8800, frame=30000, goals=(2, 1)))
        rows = self.rows("SELECT * FROM live_matches")
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["status"], rows[0]["waiting"], rows[0]["kickoff_frame"], rows[0]["local_goals"]),
                         ("live", 0, 8000, 2))

    def assert_discarded(self):
        row = self.rows("SELECT * FROM live_matches")[0]
        self.assertEqual((row["status"], row["hidden"], row["waiting"]), ("abandoned", 1, 0))
        self.assertTrue(row["game_report"].startswith("descartada"))
        self.assertIsNotNone(row["deleted_at"])
        self.assertIsNone(row["tournament_match_id"])
        self.assertNotIn("live-card", self.cards())  # sai do site ...
        self.assertIn(">Descartado<", self.cards(self.admin()))  # ... e o administrador vê

    def test_leaving_the_room_before_the_kickoff_discards_the_card(self):
        self.post(self.wait_state())
        self.assertEqual(self.left(self.wait_state(frame=3000)).status_code, 200)
        self.assert_discarded()
        # O outro PC ainda mandando o card: fica descartado.
        self.post(self.wait_state(frame=3300), reporter="ANDERSHOW")
        self.assert_discarded()

    def test_leaving_in_the_first_two_minutes_at_0x0_discards_the_card(self):
        self.post(self.wait_state())
        self.post(self.played_state(kickoff=1000, frame=1900 + 7000, goals=(0, 0)))
        self.left(self.played_state(kickoff=1000, frame=1900 + 7100, goals=(0, 0)))
        self.assert_discarded()

    def test_leaving_after_two_minutes_or_with_a_goal_interrupts_the_match(self):
        for frame, goals in ((1900 + 7300, (0, 0)), (1900 + 3000, (1, 0))):
            with self.app.app_context():
                get_db().execute("DELETE FROM live_matches")
                get_db().commit()
            self.post(self.wait_state())
            self.post(self.played_state(kickoff=1000, frame=frame, goals=goals))
            self.left(self.played_state(kickoff=1000, frame=frame + 30, goals=goals))
            row = self.rows("SELECT * FROM live_matches")[0]
            self.assertEqual((row["status"], row["hidden"], row["game_report"]), ("abandoned", 0, None), (frame, goals))
            self.assertIn(">Interrompido<", self.cards())

    def test_old_fork_left_early_still_interrupts(self):
        self.post(state(kickoff=1000, frame=2000, goals=(0, 0)))  # sem "setup": a regra de antes
        self.left(state(kickoff=1000, frame=2030, goals=(0, 0)))
        row = self.rows("SELECT * FROM live_matches")[0]
        self.assertEqual((row["status"], row["hidden"]), ("abandoned", 0))

    def test_cancelled_waiting_card_is_discarded(self):
        self.post(self.wait_state())
        self.post(dict_state(self.wait_state(frame=60000), cancel=1))
        self.assert_discarded()

    def test_silent_waiting_card_is_discarded(self):
        self.post(self.wait_state())
        old = (datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat(timespec="seconds")
        with self.app.app_context():
            get_db().execute("UPDATE live_matches SET updated_at = ?", (old,))
            get_db().commit()
        self.cards()  # (o reap)
        self.assert_discarded()

    def test_new_card_discards_the_waiting_one_and_interrupts_the_played_one(self):
        self.post(self.wait_state(setup=900))
        self.post(self.wait_state(setup=5000, frame=5100))  # outro card dos dois (o anterior nem começou)
        rows = self.rows("SELECT * FROM live_matches ORDER BY id")
        self.assertTrue(rows[0]["game_report"].startswith("descartada"))
        self.assertEqual((rows[1]["status"], rows[1]["waiting"]), ("live", 1))
        self.post(self.played_state(setup=5000, whistle=6000, kickoff=5900, frame=20000, goals=(1, 1)))
        self.post(self.wait_state(setup=30000, frame=30100))  # o fim não veio: interrompida
        rows = self.rows("SELECT * FROM live_matches ORDER BY id")
        self.assertEqual([(r["status"], r["hidden"]) for r in rows], [("abandoned", 1), ("abandoned", 0), ("live", 0)])

    def test_waiting_card_keeps_the_interrupted_score_until_it_counts(self):
        live_id, match_id = self.interrupted_league_game()
        self.assertEqual(self.rows("SELECT status FROM tournament_matches WHERE id = ?", match_id)[0]["status"], "reported")
        # Voltaram: o card novo espera o pontapé no mesmo jogo do campeonato, sem tirar o placar ...
        self.post(self.wait_state(setup=40000, frame=40100))
        new = self.rows("SELECT * FROM live_matches WHERE id != ?", live_id)[0]
        self.assertEqual(new["tournament_match_id"], match_id)
        self.assertEqual(self.rows("SELECT status FROM tournament_matches WHERE id = ?", match_id)[0]["status"], "reported")
        # ... nem no primeiro minuto da partida, 0x0 ...
        self.post(self.played_state(setup=40000, whistle=41000, kickoff=40800, frame=44000, goals=(0, 0)))
        self.assertEqual(self.rows("SELECT status FROM tournament_matches WHERE id = ?", match_id)[0]["status"], "reported")
        # ... e, saindo da sala, o card some e o placar de quando a anterior parou continua.
        self.left(self.played_state(setup=40000, whistle=41000, kickoff=40800, frame=44100, goals=(0, 0)))
        self.assertTrue(self.rows("SELECT game_report FROM live_matches WHERE id = ?", new["id"])[0]["game_report"]
                        .startswith("descartada"))
        self.assertEqual(self.rows("SELECT status FROM tournament_matches WHERE id = ?", match_id)[0]["status"], "reported")
        # Jogaram de novo, de verdade (gol): agora a partida nova é que vale.
        self.post(self.wait_state(setup=60000, frame=60100))
        self.post(self.played_state(setup=60000, whistle=61000, kickoff=60800, frame=63000, goals=(1, 0)))
        self.assertEqual(self.rows("SELECT status FROM tournament_matches WHERE id = ?", match_id)[0]["status"], "scheduled")
        self.assertEqual(self.rows("SELECT game_report FROM live_matches WHERE id = ?", live_id)[0]["game_report"],
                         "jogaram de novo: vale a partida seguinte")

    def test_waiting_card_has_no_provisional_score_in_the_table(self):
        self.make_league()
        self.post(self.wait_state())
        tournament_id = self.rows("SELECT id FROM tournaments")[0]["id"]
        with self.app.test_request_context():
            from app import live
            self.assertFalse(live.tournament_live(get_db(), tournament_id)["matches"])

    def test_round_mode_takes_the_teams_from_the_game(self):
        """Campeonato com um time diferente a cada rodada: a inscrição não tem time,
        o card mostra o time do jogo, e o placar lido do jogo leva o time de cada um."""
        t, group, (tieres, anders, third) = self.make_league()
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE tournaments SET team_mode = 'round' WHERE id = ?", (t,))
            db.execute("UPDATE tournament_entries SET team_name = '', team_id = NULL")
            db.commit()
        self.post(state(goals=(1, 0), v=2))
        cards = self.cards()
        self.assertIn("GRECIA", cards)  # o nome da tela de seleção (a inscrição não tem time)
        self.assertIn("CROACIA", cards)
        self.finish_live(goals=(2, 1))
        match = self.rows("SELECT * FROM tournament_matches")[0]
        # Mandante no campeonato = ANDERSHOW, que jogou de VISITA (CROACIA): o nome da base, com a bandeira.
        self.assertEqual((match["status"], match["home_team_name"], match["away_team_name"]),
                         ("reported", "Croácia", "Grécia"))
        self.assertIsNotNone(match["home_team_id"])
        games = self.app.test_client().get("/torneios/liga-1?aba=jogos").get_data(as_text=True)
        self.assertIn("<span>Croácia</span><small>ANDERSHOW</small>", games)
        self.assertIn("<span>Grécia</span><small>TIERES</small>", games)

    def decider_league(self, settings_json='{"legs": 1, "ko_tiebreak": 2}'):
        """O jogo da liga feito de desempate de um confronto (store._sync_deciders): o
        RetroArch TIERES manda as opções do jogo e o campeonato pede Prorrogação e Pênaltis ON (opção 2)."""
        t, group, entries = self.make_league()
        with self.app.app_context():
            db = get_db()
            stage = db.execute("SELECT stage_id FROM tournament_matches").fetchone()[0]
            tie = db.execute("INSERT INTO tournament_ties (stage_id, round, position, legs, entry_a, entry_b) "
                             "VALUES (?, 1, 1, 1, ?, ?)", (stage, entries[1], entries[0])).lastrowid
            db.execute("UPDATE tournament_matches SET tie_id = ?, leg = 2, decider = 'match'", (tie,))
            # O jogo do confronto, confirmado e empatado (1 x 1), antes do desempate.
            db.execute("INSERT INTO tournament_matches (stage_id, tie_id, round, leg, home_entry_id, away_entry_id, "
                       "home_goals, away_goals, status, created_at, updated_at) "
                       "VALUES (?, ?, 1, 1, ?, ?, 1, 1, 'confirmed', ?, ?)", (stage, tie, entries[1], entries[0], now(), now()))
            db.execute("UPDATE tournaments SET settings_json = ?", (settings_json,))
            db.commit()
        return t

    def test_decider_played_with_other_game_settings_does_not_count(self):
        self.decider_league()
        wrong = dict_state(state(goals=(1, 0)), settings=0)
        self.post(wrong)
        cards = self.cards()
        self.assertIn("Atenção: assim não vale para o desempate", cards)
        self.assertIn("Jogado com Prorrogação OFF, Gol de ouro OFF, Pênaltis OFF; o desempate pede "
                      "Prorrogação ON, Gol de ouro OFF, Pênaltis ON.", cards)
        self.post(dict_state(state(goals=(2, 1), period=1, clock=0, final=True, frame=90000), settings=0))
        self.post(dict_state(state(goals=(2, 1), period=1, clock=0, final=True, frame=90000), settings=0),
                  reporter="ANDERSHOW")
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE live_matches SET finished_at = ?",
                       ((datetime.now(timezone.utc) - timedelta(minutes=2)).replace(microsecond=0).isoformat(),))
            db.commit()
        cards = self.cards()
        self.assertIn("Não valeu para o desempate", cards)
        self.assertEqual(self.rows("SELECT status FROM tournament_matches WHERE decider IS NOT NULL")[0]["status"], "scheduled")
        self.assertIsNone(self.rows("SELECT tournament_match_id FROM live_matches")[0]["tournament_match_id"])
        # Jogado de novo com Prorrogação e Pênaltis ON: vale.
        right = lambda **kw: dict_state(state(kickoff=5000, **kw), settings=5)
        self.post(right(goals=(1, 0)))
        self.post(right(goals=(2, 1), period=1, clock=0, final=True, frame=90000))
        self.post(right(goals=(2, 1), period=1, clock=0, final=True, frame=90000), reporter="ANDERSHOW")
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE live_matches SET finished_at = ?",
                       ((datetime.now(timezone.utc) - timedelta(minutes=2)).replace(microsecond=0).isoformat(),))
            db.commit()
        self.cards()
        self.assertEqual(self.rows("SELECT status FROM tournament_matches WHERE decider IS NOT NULL")[0]["status"], "reported")

    def test_only_the_ninety_minutes_count_outside_the_decider(self):
        """Prorrogação e pênaltis ligados no menu do jogo num jogo de campeonato que
        não é o desempate: vale o placar dos 90 minutos (o gol da prorrogação, no
        minuto 90+ da lista do fork, sai do placar, da artilharia e da página do jogo)."""
        self.make_league()
        scorers = ([["S.Vryzas", 17, "Karagounis"], ["S.Vryzas", 104, ""]], [["J.Leko", 20, ""]])
        extra = lambda **kw: dict_state(state(**kw), settings=5)
        self.post(extra(goals=(1, 1), period=2, clock=6000, scorers=(scorers[0][:1], scorers[1])))
        cards = self.cards()
        self.assertIn("Vale o placar dos 90 minutos: 1 x 1", cards)
        self.assertIn("A prorrogação e os pênaltis não contam neste jogo do campeonato.", cards)
        for reporter in ("TIERES", "ANDERSHOW"):
            self.post(extra(goals=(2, 1), period=3, clock=0, final=True, frame=90000, scorers=scorers), reporter=reporter)
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE live_matches SET finished_at = ?",
                       ((datetime.now(timezone.utc) - timedelta(minutes=2)).replace(microsecond=0).isoformat(),))
            db.commit()
        cards = self.cards()
        self.assertIn("Vale o placar dos 90 minutos: 1 x 1", cards)
        match = self.rows("SELECT * FROM tournament_matches")[0]
        report = self.rows("SELECT * FROM match_reports WHERE action = 'report'")[0]
        self.assertEqual((match["status"], report["home_goals"], report["away_goals"]), ("reported", 1, 1))
        tournament_id = self.rows("SELECT id FROM tournaments")[0]["id"]
        with self.app.test_request_context():
            from app import live
            db = get_db()
            board = live.tournament_scorers(db, tournament_id)
            self.assertEqual([(r["name"], r["goals"]) for r in board["scorers"]], [("J.Leko", 1), ("S.Vryzas", 1)])
            tm = db.execute("SELECT * FROM tournament_matches").fetchone()
            goals = live.match_goals(db, tm, (1, 1))
            self.assertEqual((goals["home"], goals["away"]), ([["J.Leko", 20, ""]], [["S.Vryzas", 17, "Karagounis"]]))

    def test_decider_screen_notices(self):
        """Desempate empatado sem vencedor (opção 5: até desempatar) e desempate jogado
        com outras opções: o aviso na tela do jogo."""
        self.decider_league('{"legs": 1, "ko_tiebreak": 5}')
        final = lambda settings, **kw: dict_state(state(goals=(1, 1), period=1, clock=0, final=True, frame=90000, **kw),
                                                  settings=settings)
        reply = self.post(final(4)).get_data(as_text=True)
        self.assertIn("notice1=Este desempate NAO valeu: foi jogado de outro jeito.\n"
                      "notice2=Pela regra do campeonato, voltem ao menu e iniciem uma nova partida com:\n"
                      "notice3=Prorrogacao OFF, Gol de ouro OFF, Penaltis OFF.\n", reply)
        with self.app.app_context():
            get_db().execute("UPDATE live_matches SET tournament_match_id = NULL")  # (report_finished a solta)
            get_db().commit()
        reply = self.post(final(0, kickoff=95000)).get_data(as_text=True)
        self.assertIn("notice1=Desempate empatado (1 x 1): vai ter outro desempate.\n", reply)

    def test_golden_goal_counts_in_the_decider(self):
        """No desempate com gol de ouro (opção 3: Prorrogação, Gol de ouro e Pênaltis ON),
        o gol da prorrogação vale."""
        self.decider_league('{"legs": 1, "ko_tiebreak": 3}')
        scorers = ([["S.Vryzas", 17, "Karagounis"], ["S.Vryzas", 96, ""]], [["J.Leko", 20, ""]])
        for reporter in ("TIERES", "ANDERSHOW"):
            self.post(dict_state(state(scorers=scorers, goals=(2, 1), period=2, clock=4000, final=True, frame=90000),
                                 settings=7), reporter=reporter)
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE live_matches SET finished_at = ?",
                       ((datetime.now(timezone.utc) - timedelta(minutes=2)).replace(microsecond=0).isoformat(),))
            db.commit()
        self.assertNotIn("Vale o placar dos 90 minutos", self.cards())
        decider = self.rows("SELECT * FROM tournament_matches WHERE decider IS NOT NULL")[0]
        report = self.rows("SELECT * FROM match_reports WHERE action = 'report' AND match_id = ?", decider["id"])[0]
        # Mandante no campeonato = ANDERSHOW (VISITA no jogo): 1 x 2.
        self.assertEqual((decider["status"], report["home_goals"], report["away_goals"]), ("reported", 1, 2))

    def test_penalty_mode_only_counts_for_the_penalties_decider(self):
        self.decider_league('{"legs": 1, "ko_tiebreak": 1}')
        with self.app.app_context():
            get_db().execute("UPDATE tournament_matches SET decider = 'pk' WHERE leg = 2")
            get_db().commit()
        self.post(dict_state(state(goals=(0, 0)), settings=0))  # partida normal, não o modo Pênaltis
        self.assertIn("desempate é só de pênaltis", self.cards())
        with self.app.app_context():
            from app import live
            get_db().execute("UPDATE live_matches SET state_json = ?",
                             (json.dumps(dict(json.loads(state(goals=(0, 0))), mode="pk")),))
            get_db().commit()
            match = get_db().execute("SELECT * FROM live_matches").fetchone()
            self.assertIsNone(live._decider_mismatch(get_db(), match))
            # O modo Pênaltis num jogo que não é o desempate por pênaltis não vale.
            get_db().execute("UPDATE tournament_matches SET decider = NULL WHERE leg = 2")
            self.assertIn("só vale para o desempate por pênaltis", live._decider_mismatch(get_db(), match))

    def test_round_mode_scorers_by_we_camp_player(self):
        """Um time diferente a cada rodada: artilharia e assistências por jogador do WE Camp
        (como os pontos), com a bola que abre os jogadores do jogo/times com que fez os gols."""
        t, group, (tieres, anders, third) = self.make_league()
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE tournaments SET team_mode = 'round' WHERE id = ?", (t,))
            db.execute("UPDATE tournament_entries SET team_name = '', team_id = NULL")
            db.commit()
        self.post(state(goals=(1, 0), v=2))  # a tela de seleção: GRECIA x CROACIA
        self.finish_live(goals=(2, 1))  # TIERES (Grécia) 2 x 1 ANDERSHOW (Croácia)
        html = self.app.test_client().get("/torneios/liga-1?aba=artilharia").get_data(as_text=True)
        scorers, assists = html.split("<h2>Assistências</h2>")
        self.assertIn("<th>Times</th>", scorers)
        self.assertIn("<strong>TIERES</strong>", scorers)  # o nick, não o jogador do jogo
        self.assertIn("<strong>ANDERSHOW</strong>", scorers)
        self.assertNotIn("<strong>S.Vryzas</strong><small>TIERES</small>", scorers)
        self.assertIn("<strong>S.Vryzas</strong><small>2 a confirmar</small>", scorers)  # na janela
        self.assertIn('data-dialog="artilharia-goals-1"', scorers)
        self.assertIn('id="artilharia-goals-1"', scorers)
        self.assertIn("Gols de TIERES: 2", scorers)
        self.assertRegex(scorers, r"(?s)id=\"artilharia-goals-1\".*?<strong>S\.Vryzas</strong>.*?Grécia.*?<strong>2</strong>")
        self.assertIn("Assistências de TIERES: 2", assists)
        self.assertIn("Um time diferente a cada rodada", html)
        # Sem o modo: como antes, por jogador do jogo e sem a bola.
        with self.app.app_context():
            get_db().execute("UPDATE tournaments SET team_mode = 'choose'")
            get_db().commit()
        html = self.app.test_client().get("/torneios/liga-1?aba=artilharia").get_data(as_text=True)
        self.assertIn("<strong>S.Vryzas</strong><small>TIERES</small>", html)
        self.assertNotIn("scorer-ball", html)

    def test_leaderboard_by_owner_sums_game_players_and_teams(self):
        from app import live
        base = {"assist": "", "pen": False, "nick": "TIERES", "image": "/x.png", "entry_id": 1, "side": 0}
        events = [dict(base, name="Ronaldo", team="Brasil", match_id=1),
                  dict(base, name="Ronaldo", team="Brasil", match_id=1, assist="Rivaldo"),
                  dict(base, name="Batistuta", team="Argentina", match_id=2, pending=True),
                  dict(base, name="Ronaldo", team="Brasil", match_id=3),
                  dict(base, name="Overmars", team="Holanda", match_id=4, entry_id=2, nick="RICARDO"),
                  dict(base, name="Kluivert", team="Holanda", match_id=4, entry_id=None, nick="SEM_INSCRICAO")]
        board = live.leaderboard(events, {1: "TIERES", 2: "Ricardo_Naka"})
        self.assertEqual([(r["position"], r["name"], r["goals"], r["pending_goals"]) for r in board["scorers"]],
                         [(1, "TIERES", 4, 1), (2, "Ricardo_Naka", 1, 0), (2, "SEM_INSCRICAO", 1, 0)])
        top = board["scorers"][0]
        self.assertEqual([(p["name"], p["team"], p["count"], p["pending"]) for p in top["parts"]],
                         [("Ronaldo", "Brasil", 3, 0), ("Batistuta", "Argentina", 1, 1)])
        self.assertEqual([team["name"] for team in top["teams"]], ["Brasil", "Argentina"])
        self.assertEqual([(r["name"], r["assists"], r["parts"][0]["name"]) for r in board["assists"]],
                         [("TIERES", 1, "Rivaldo")])

    # --- "Selecionar placar" (Gerenciar e página do jogo) ---------------------------------

    def free_league_game(self, goals=(2, 1)):
        """O jogo da liga jogado antes de o campeonato ser liberado: a partida fica como "Partida livre"."""
        self.make_league()
        with self.app.app_context():
            get_db().execute("UPDATE tournaments SET status = 'registration'")
            get_db().commit()
        self.finish_live(goals=goals)
        with self.app.app_context():
            get_db().execute("UPDATE tournaments SET status = 'running'")
            get_db().commit()
        return self.rows("SELECT id FROM live_matches")[0]["id"], self.rows("SELECT id FROM tournament_matches")[0]["id"]

    def test_pick_score_turns_a_free_match_card_into_the_game_result(self):
        live_id, match_id = self.free_league_game(goals=(2, 1))  # TIERES (LOCAL) 2 x 1 ANDERSHOW
        self.assertIsNone(self.rows("SELECT tournament_match_id FROM live_matches")[0]["tournament_match_id"])
        self.assertIn("Partida livre", self.cards())
        admin = self.admin()
        pick_url = "/torneios/liga-1/partidas/%d/placares" % match_id
        page = admin.get("/torneios/liga-1/gerenciar").get_data(as_text=True)
        # Sem card ligado: "Selecionar placar" no jogo (o Salvar placares é um só, embaixo); "Detalhes" vira botão.
        self.assertIn('data-pick-score="%s"' % pick_url, page)
        self.assertIn('data-game="ANDERSHOW x TIERES"', page)
        self.assertNotIn('name="jogador1"', page)  # a janela já vem filtrada: sem campos de filtro
        self.assertLess(page.index("Selecionar placar</button>"), page.index("data-batch-save>Salvar placares</button>"))
        self.assertIn('<a class="button secondary" href="/torneios/liga-1/jogos/%d">Detalhes</a>' % match_id, page)
        self.assertIn('id="selecionar-placar"', page)
        self.assertIn("js/pick-score.js", page)
        detail = admin.get("/torneios/liga-1/jogos/%d" % match_id).get_data(as_text=True)
        self.assertIn('data-pick-score="%s?voltar=jogo"' % pick_url, detail)
        self.assertNotIn("Ver placar", detail)
        # A janela: o card sem os botões dele e o placar do ponto de vista do jogo (mandante = ANDERSHOW).
        cards = admin.get(pick_url).get_data(as_text=True)
        self.assertEqual(cards.count('<article class="live-card'), 1)
        self.assertIn("No jogo: <strong>ANDERSHOW 1 x 2 TIERES</strong>", cards)
        self.assertIn('<input type="hidden" name="partida" value="%d">' % live_id, cards)
        self.assertIn("Usar este placar", cards)
        self.assertNotIn("Ocultar", cards)
        # O organizador também vê os controles e pode escolher o card do próprio jogo.
        organizer = self.player(self.tieres)
        organizer_page = organizer.get("/torneios/liga-1/gerenciar").get_data(as_text=True)
        self.assertIn('data-pick-score="%s"' % pick_url, organizer_page)
        self.assertNotIn("Seu jogo: reporte na", organizer_page)
        response = organizer.post("/torneios/liga-1/partidas/%d/placar-ao-vivo" % match_id,
                                  data={"csrf_token": CSRF, "partida": live_id})
        self.assertTrue(response.headers["Location"].endswith("/torneios/liga-1/gerenciar#jogo-%d" % match_id))
        match = self.rows("SELECT * FROM tournament_matches")[0]
        self.assertEqual((match["status"], match["home_goals"], match["away_goals"]), ("confirmed", 1, 2))
        live = self.rows("SELECT * FROM live_matches")[0]
        self.assertEqual((live["tournament_match_id"], live["game_report"]),
                         (match_id, "reportado: card escolhido pelo organizador"))
        last = self.rows("SELECT * FROM match_reports ORDER BY id DESC LIMIT 1")[0]
        self.assertEqual((last["action"], last["comment"]),
                         ("resolve", "Placar do card nº %d do Ao vivo, escolhido pelo organizador." % live_id))
        # Agora "Ver placar" (o card no Ao vivo), no Gerenciar e na página do jogo.
        page = admin.get("/torneios/liga-1/gerenciar").get_data(as_text=True)
        self.assertIn('<a class="button secondary" href="/ao-vivo?partida=%d" title="Ver o card desta partida no Ao vivo">'
                      'Ver placar</a>' % live_id, page)
        self.assertNotIn("Selecionar placar</button>", page)
        detail = admin.get("/torneios/liga-1/jogos/%d" % match_id).get_data(as_text=True)
        self.assertIn('href="/ao-vivo?partida=%d">Ver placar</a>' % live_id, detail)
        self.assertNotIn("data-pick-score", detail)
        # O card é do campeonato: sai da janela, leva ao campeonato e os gols vão para a artilharia.
        self.assertEqual(admin.get(pick_url).get_data(as_text=True).strip(),
                         '<p class="pick-empty">Não foram encontrados jogos entre ANDERSHOW e TIERES nesse campeonato.</p>')
        self.assertIn("Liga WE Camp", self.cards())
        self.assertIn("S.Vryzas", self.app.test_client().get("/torneios/liga-1?aba=artilharia").get_data(as_text=True))
        # O mesmo card de novo: recusado, o resultado continua.
        admin.post("/torneios/liga-1/partidas/%d/placar-ao-vivo" % match_id, data={"csrf_token": CSRF, "partida": live_id})
        self.assertEqual(len(self.rows("SELECT * FROM match_reports WHERE action = 'resolve'")), 1)

    def test_pick_score_from_the_match_page_and_cards_that_cannot_be_picked(self):
        live_id, match_id = self.free_league_game(goals=(1, 1))
        admin = self.admin()
        url = "/torneios/liga-1/partidas/%d/placar-ao-vivo" % match_id
        # Card de simulação, de outros jogadores ou que não existe: nada muda.
        self.post(state(goals=(3, 0), kickoff=5000), players="TIERES,TERCEIRO")
        other = self.rows("SELECT id FROM live_matches WHERE id != ?", live_id)[0]["id"]
        with self.app.app_context():
            get_db().execute("UPDATE live_matches SET status = 'finished' WHERE id = ?", (other,))
            get_db().commit()
        for card in (other, 999, "x"):
            admin.post(url, data={"csrf_token": CSRF, "partida": card})
        self.assertEqual(self.rows("SELECT status FROM tournament_matches")[0]["status"], "scheduled")
        # A janela: só as partidas entre os dois do jogo (a do TERCEIRO não); a dos dois do mesmo lado
        # aparece, sem o "Usar este placar".
        self.post(state(goals=(2, 2), kickoff=9000, pads=(0, 0, 1)), players="TIERES,ANDERSHOW,TERCEIRO")
        with self.app.app_context():
            get_db().execute("UPDATE live_matches SET status = 'finished'")
            get_db().commit()
        pick_url = "/torneios/liga-1/partidas/%d/placares" % match_id
        cards = admin.get(pick_url).get_data(as_text=True)
        self.assertEqual(cards.count('<article class="live-card'), 2)
        self.assertNotIn('name="partida" value="%d"' % other, cards)
        self.assertEqual(cards.count("Usar este placar"), 1)
        self.assertIn("ANDERSHOW e TIERES não estão um de cada lado nesta partida.", cards)
        # Com a ISO do campeonato, só as partidas com ela.
        with self.app.app_context():
            db = get_db()
            t = db.execute("SELECT id FROM tournaments").fetchone()["id"]
            db.execute("INSERT INTO tournament_isos (tournament_id, stored_name, original_filename, file_size, md5, "
                       "archive_name, content_id, created_at, updated_at) VALUES (?, 'x', 'Outra.bin', 1, 'x', 'x', "
                       "'AAAA0000:1', ?, ?)", (t, now(), now()))
            db.commit()
        self.assertIn("Não foram encontrados jogos entre ANDERSHOW e TIERES nesse campeonato.",
                      admin.get(pick_url).get_data(as_text=True))
        with self.app.app_context():
            get_db().execute("UPDATE tournament_isos SET content_id = 'BA9BDE21:1C473F60'")
            get_db().commit()
        self.assertEqual(admin.get(pick_url).get_data(as_text=True).count('<article class="live-card'), 2)
        # Da página do jogo: volta para ela.
        response = admin.post(url, data={"csrf_token": CSRF, "partida": live_id, "voltar": "jogo"})
        self.assertTrue(response.headers["Location"].endswith("/torneios/liga-1/jogos/%d" % match_id))
        match = self.rows("SELECT * FROM tournament_matches")[0]
        self.assertEqual((match["status"], match["home_goals"], match["away_goals"]), ("confirmed", 1, 1))

    def test_picked_score_from_the_game_point_of_view(self):
        from app import live
        row = {"id": 0, "status": "finished", "local_goals": 1, "visita_goals": 1, "state_json": json.dumps({"pens": [4, 3]}),
               "local_players_json": '["TIERES"]', "visita_players_json": '["ANDERSHOW"]',
               "home_nick": "andershow", "away_nick": "TIERES"}
        with self.app.app_context():
            db = get_db()
            self.assertEqual(live.picked_score(db, row), (1, 1, 3, 4))  # pênaltis do mandante (VISITA) primeiro
            self.assertEqual(live.picked_score(db, dict(row, status="abandoned")), (1, 1, None, None))
            self.assertIsNone(live.picked_score(db, dict(row, visita_players_json='["TERCEIRO"]')))


if __name__ == "__main__":
    unittest.main()
