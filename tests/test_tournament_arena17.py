"""Criar campeonato > "Importar campeonato do Arena17" (app/tournament/arena17.py).

Sem rede: arena17.get é trocada por páginas montadas aqui no formato das do Arena17
(a aba Info com as inscrições abertas em /campeonato/<id>; depois do início a página
só carrega /campeonato/detalhe/<id>) e por um índice pequeno do football-logos.cc."""
import json
import tempfile
import unittest
from pathlib import Path

from app.db import get_db, init_db
from app.tournament import arena17, formats
from app.wallet import ensure_wallet
from tests.test_tournament_store import add_player, make_app

CSRF = "test-csrf"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


def _info(fields):
    return "".join(f'<div><label>{label}</label><div class="card-text">{value}</div></div>' for label, value in fields)


def _table(heading, columns, rows):
    head = "".join(f"<th>{c}</th>" for c in columns)
    body = "".join("<tr>" + "".join(f"<td{cls}>{cell}</td>" for cls, cell in row) + "</tr>" for row in rows)
    return f'<h4 style="display: block">{heading}</h4><table class="table tabela-inscritos"><thead><tr>{head}' \
           f'</tr></thead><tbody>{body}</tbody></table>'


def _player(nick):
    return "", f'<a href="https://www.arena17.com/perfil/{nick}"><img src="x.jpg"> {nick}</a>'


def _team(name, crest=1):
    return (' class="img-icone nome-equipe-inscricao"',
            f'<img alt="-" src="https://api.arena17.com/uploads/equipes/{crest}.png?=2016"> {name}'
            '<div class="hidden-sm-up"><a href="https://www.arena17.com/perfil/esconde">esconde</a></div>')


# Eliminatórias com as inscrições abertas: jogadores e times a sortear (com um repetido).
KNOCKOUT = f"""<html><head><title>Arena17 -  LIGA EUROPÉIA 2007 </title></head><body>
<h3 class="hidden-md-down">Outro</h3><img class="img-fluid card-img" src="https://api.arena17.com/uploads/campeonatos/111.jpg?=1">
<h3>LIGA EUROPÉIA 2007</h3>
{_info([("Administrador", "SLWE"), ("Jogo", "Outro"), ("Plataforma", "PC"), ("Taxa de Inscrição", "Grátis"),
        ("Status", '<span class="label">inscrição pública</span>'), ("Formato", "Mata-Mata"),
        ("Jogadores , Equipes", "2/4 , 4/4")])}
<h4>Configurações</h4><div class="card">
{_info([("Formato MATA-MATA", "As equipes se enfrentam no esquema de mata-mata."), ("Equipes", "4"),
        ("Fase de grupos", "Não"),
        ("Finais", '<i class="fa"></i> Mata-mata: Ida + volta <i class="fa"></i> Jogo final: Jogo único '
                   '<i class="fa"></i> Disputa do terceiro lugar: Sim '
                   '<i class="fa"></i> Desempate por gols fora de casa: Sim')])}
</div>
<h4>Outras informações</h4><div class="card"><div id="informacoes-completo">Bem-vindos!<br>Que vença o melhor.</div></div>
{_table("Jogadores inscritos", ["#", "Jogador", ""], [[("", "1"), _player("Amigo"), ("", "-")],
                                                      [("", "2"), _player("Estranho"), ("", "-")],
                                                      [("", "3"), _player("Organiza"), ("", "-")],
                                                      [("", "4"), _player("Fantasma"), ("", "-")]])}
{_table("Equipes a sortear", ["#", "Equipe"], [[("", "1"), _team("Barcelona", 99)], [("", "2"), _team("Porto", 146)],
                                              [("", "3"), _team("Porto", 146)], [("", "4"), _team("Shakhtar Donetsk", 290)],
                                              [("", "5"), _team("Clube Inventado", 777)]])}
</body></html>"""

# Já começou: a página só carrega a aba de detalhes (grupos, "Time Aleatório" e as estatísticas).
STARTED = '<html><head><title>Arena17 -  TORNEIO THE BEST </title></head><body>' \
          '<script>$("#x").load("https://www.arena17.com/campeonato/detalhe/222")</script></body></html>'
DETAIL = f"""<html><head><title>Arena17 - Gerenciador de Campeonatos</title></head><body>
<h4>Melhor ataque</h4>
{_table("Melhor Ataque", ["#", "Equipe", "Jogador"], [[("", "1"), _team("Time Aleatório", 5), _player("Intruso")]])}
<h4>GRUPO A</h4>
{_info([("Status", "em andamento"), ("Jogo", "Futebol Campo"), ("Plataforma", "PC"), ("Taxa de Inscrição", "R$ 10,00"),
        ("Formato", "Grupos + Mata-Mata"), ("Equipes", "8/8")])}
<h4>Configurações</h4><div class="card">
{_info([("Formato GRUPOS + MATA-MATA", "Grupos."), ("Equipes", "8"), ("Fase de grupos", "Sim"),
        ("Grupos", "Ida + Volta,<br> equipes divididas em <b>2</b> grupos, classificam-se <b>2</b> de cada grupo"),
        ("Chaves Mata-Mata", "Melhor x Pior [2] <small>(Considerando a classificação geral...)</small>"),
        ("Finais", "Mata-mata: Jogo único Jogo final: Ida + volta Disputa do terceiro lugar: Não")])}
</div>
<h4>Outras informações</h4><div class="card"><div class="text-muted">O administrador deste campeonato não incluiu
informações adicionais.</div></div>
{_table("Equipes inscritas", ["#", "Equipe", '<span>Grupo</span><span>G</span>', "Jogador", ""],
        [[("", "1"), _team("Time Aleatório", 5), ("", "A"), _player("Amigo"), ("", "")],
         [("", "2"), _team("Time Aleatório", 5), ("", "B"), ("", "x"), ("", "")]])}
</body></html>"""

# Pontos corridos (somente ida) com os times dos inscritos.
LEAGUE = f"""<html><head><title>Arena17 -  MLS 2000 </title></head><body>
{_info([("Status", "inscrição pública"), ("Formato", "Pontos Corridos")])}
<h4>Configurações</h4><div class="card">
{_info([("Formato PONTOS CORRIDOS", "Todos contra todos."), ("Equipes", "3"), ("Grupos", "Somente ida")])}</div>
{_table("Equipes inscritas", ["#", "Equipe", "Jogador", ""],
        [[("", "1"), _team("Barcelona", 99), _player("Amigo"), ("", "")],
         [("", "2"), _team("Villareal", 98), _player("Estranho"), ("", "")]])}
</body></html>"""

# O índice do football-logos.cc (só o que os testes usam).
INDEX = [
    {"id": "barcelona", "name": "Barcelona", "categoryId": "spain", "alt": ["FC Barcelona"], "h": "aa"},
    {"id": "fc-porto", "name": "FC Porto", "categoryId": "portugal", "alt": ["Porto", "Dragões"], "h": "bb"},
    {"id": "shakhtar", "name": "Shakhtar", "categoryId": "ukraine", "alt": ["Shakhtar Donetsk"], "h": "cc"},
    {"id": "villarreal", "name": "Villarreal", "categoryId": "spain", "alt": ["Villarreal CF"], "h": "dd"},
    {"id": "inter", "name": "Inter", "categoryId": "italy", "alt": ["inter Milan"], "h": "ee"},
    {"id": "colon-fc", "name": "Colón FC", "categoryId": "uruguay", "h": "ff"},
    {"id": "colon-santa-fe", "name": "Club Atlético Colón", "categoryId": "argentina", "h": "gg"},
    {"id": "estudiantes-merida", "name": "Estudiantes Mérida", "categoryId": "venezuela", "h": "hh"},
    {"id": "estudiantes-de-la-plata", "name": "Estudiantes de La Plata", "categoryId": "argentina", "h": "ii"},
    {"id": "uefa-champions-league", "name": "Shakhtar Cup", "categoryId": "tournaments", "h": "jj"},
]


class FakeWeb:
    """Troca arena17.get: as páginas acima, o índice e os escudos; anota as URLs pedidas."""

    def __init__(self):
        self.calls = []
        self.pages = {"https://www.arena17.com/campeonato/111": KNOCKOUT,
                      "https://www.arena17.com/campeonato/222": STARTED,
                      "https://www.arena17.com/campeonato/detalhe/222": DETAIL,
                      "https://www.arena17.com/campeonato/333": LEAGUE}

    def __call__(self, url, max_bytes=0):
        self.calls.append(url)
        if url in self.pages:
            return self.pages[url].encode("utf-8"), "text/html"
        if url == arena17.FL_INDEX:
            return json.dumps(INDEX).encode("utf-8"), "application/json"
        if url.startswith("https://football-logos.cc/"):
            category, team = url.strip("/").split("/")[-2:]
            return (f'<img src="https://assets.football-logos.cc/logos/{category}/128x128/{team}.abc123.png">'
                    .encode("utf-8"), "text/html")
        if url.startswith("https://assets.football-logos.cc/") or "/uploads/equipes/" in url:
            return PNG, "image/png"
        if url == arena17.IMAGE_URL.format(id=111):
            return b"\xff\xd8\xff" + b"1" * 32, "image/jpeg"
        if url.startswith("https://api.arena17.com/uploads/campeonatos/"):
            return b'{"erro": "sem imagem"}', "application/json"
        raise arena17.Arena17Error("Não foi possível abrir %s." % url)


class Arena17Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.app = make_app(root)
        self.app.config["TEAM_LOGOS_DIR"] = str(root / "team-logos")
        Path(self.app.config["TEAM_LOGOS_DIR"]).mkdir()
        self.web = FakeWeb()
        self.old_get, arena17.get = arena17.get, self.web
        arena17._index.update(at=0.0, items=[])
        with self.app.app_context():
            init_db()
            db = get_db()
            self.owner = add_player(db, "Organiza")
            self.friend = add_player(db, "amigo")  # o nick do Arena17 sem diferenciar maiúsculas
            self.stranger = add_player(db, "Estranho")
            for player in (self.owner, self.friend, self.stranger):
                ensure_wallet(db, player)
            db.execute("INSERT INTO friendships (requester_id, addressee_id, status, created_at, responded_at) "
                       "VALUES (?, ?, 'accepted', '2026-01-01', '2026-01-01')", (self.owner, self.friend))
            self.games = [r[0] for r in db.execute("SELECT id FROM game_titles WHERE is_active = 1 ORDER BY id")]
            db.commit()

    def tearDown(self):
        arena17.get = self.old_get
        arena17._index.update(at=0.0, items=[])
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

    def team_id(self, source_key):
        return self.query("SELECT id FROM teams WHERE source_key = ?", source_key)[0][0]


class ReadTest(Arena17Base):
    def test_knockout_with_registration_open(self):
        data = arena17.read("https://www.arena17.com/campeonato/111")
        self.assertEqual(data["name"], "LIGA EUROPÉIA 2007")
        self.assertEqual((data["format"], data["slots"], data["status"]), ("Mata-Mata", 4, "inscrição pública"))
        self.assertEqual(data["rules"], "Bem-vindos!\nQue vença o melhor.")
        self.assertEqual([r["player"] for r in data["entries"]], ["Amigo", "Estranho", "Organiza", "Fantasma"])
        self.assertEqual([r["team"] for r in data["to_draw"]],
                         ["Barcelona", "Porto", "Porto", "Shakhtar Donetsk", "Clube Inventado"])
        self.assertTrue(data["image"])
        # Com as inscrições abertas não precisa da aba de detalhes.
        self.assertNotIn("https://www.arena17.com/campeonato/detalhe/111", self.web.calls)

    def test_started_reads_the_detail_page_and_skips_the_stats_tables(self):
        data = arena17.read("http://arena17.com/campeonato/222/")
        self.assertIn("https://www.arena17.com/campeonato/detalhe/222", self.web.calls)
        self.assertEqual(data["name"], "TORNEIO THE BEST")
        self.assertEqual((data["format"], data["slots"], data["status"]), ("Grupos + Mata-Mata", 8, "em andamento"))
        self.assertEqual(data["rules"], "")  # o aviso "não incluiu informações" não conta
        self.assertEqual([(r["team"], r["group"], r["player"]) for r in data["entries"]],
                         [("Time Aleatório", "A", "Amigo"), ("Time Aleatório", "B", None)])

    def test_bad_links(self):
        for url in ("https://example.com/campeonato/111", "https://www.arena17.com/perfil/TIERES", ""):
            with self.assertRaises(arena17.Arena17Error):
                arena17.read(url)
        with self.assertRaisesRegex(arena17.Arena17Error, "Não foi possível abrir"):
            arena17.read("https://www.arena17.com/campeonato/999")


class FormTest(Arena17Base):
    def to_form(self, url, candidates=None):
        with self.app.app_context():
            from app.tournaments import _save_logo
            db = get_db()
            return arena17.to_form(db, arena17.read(url), self.owner,
                                   {self.friend} if candidates is None else candidates, formats.DEFAULTS, _save_logo)

    def test_knockout_values_teams_and_players(self):
        values, team_ids, invite_ids, report = self.to_form("https://www.arena17.com/campeonato/111")
        self.assertEqual((values["format"], values["max_players"], values["team_mode"]), ("knockout", "4", "draw"))
        self.assertEqual((values["ko_legs"], values["final_legs"], values["third_place"]), ("2", "1", "on"))
        self.assertEqual(values["rules"], "Bem-vindos!\nQue vença o melhor.\n\n"
                                          "Importado do Arena17: https://www.arena17.com/campeonato/111")
        # Barcelona e Porto (FC Porto, pelo apelido no football-logos.cc) da base; Shakhtar novo com o escudo de
        # lá; o inventado com o escudo do Arena17; os dois em "Outros".
        shakhtar = self.query("SELECT * FROM teams WHERE source_key = 'ukraine/shakhtar'")[0]
        invented = self.query("SELECT * FROM teams WHERE source_key = 'arena17/777'")[0]
        self.assertEqual(team_ids, [self.team_id("spain/barcelona"), self.team_id("portugal/fc-porto"),
                                    shakhtar["id"], invented["id"]])
        self.assertEqual((shakhtar["name"], shakhtar["country"], invented["name"]),
                         ("Shakhtar", "ua", "Clube Inventado"))
        for team in (shakhtar, invented):
            self.assertTrue(team["logo"].startswith("upload:"))
            self.assertEqual(Path(self.app.config["TEAM_LOGOS_DIR"], team["logo"][7:]).read_bytes(), PNG)
        others = {r[0] for r in self.query("SELECT m.team_id FROM team_group_members m JOIN team_groups g "
                                           "ON g.id = m.group_id WHERE g.slug = 'outros'")}
        self.assertEqual(others, {shakhtar["id"], invented["id"]})
        self.assertIn("https://assets.football-logos.cc/logos/ukraine/128x128/shakhtar.abc123.png", self.web.calls)
        self.assertEqual(report["teams"]["repeated"], ["Porto"])
        text = "\n".join(report["filled"] + report["check"])
        self.assertIn("FC Porto (Porto)", text)
        self.assertIn("Shakhtar (escudo do football-logos.cc)", text)
        self.assertIn("Clube Inventado (escudo do Arena17)", text)
        self.assertIn("gols fora de casa", text)
        # Amigo é convidável (amigo do organizador); Estranho tem conta mas não é candidato;
        # Fantasma não tem conta; o organizador não se convida.
        self.assertEqual(invite_ids, [self.friend])
        self.assertEqual([p["username"] for p in report["players"]["not_candidates"]], ["Estranho"])
        self.assertEqual(report["players"]["unknown"], ["Fantasma"])
        self.assertTrue(report["players"]["me"])

    def test_importing_again_reuses_the_teams(self):
        first = self.to_form("https://www.arena17.com/campeonato/111")[1]
        count = self.query("SELECT COUNT(*) FROM teams")[0][0]
        self.assertEqual(self.to_form("https://www.arena17.com/campeonato/111")[1], first)
        self.assertEqual(self.query("SELECT COUNT(*) FROM teams")[0][0], count)

    def test_groups_with_random_team(self):
        values, team_ids, invite_ids, report = self.to_form("https://www.arena17.com/campeonato/222")
        self.assertEqual((values["format"], values["groups"], values["group_legs"], values["qualifiers"]),
                         ("world_cup", "2", "2", "2"))
        self.assertEqual((values["ko_legs"], values["final_legs"], values["third_place"]), ("1", "2", ""))
        self.assertEqual((values["team_mode"], team_ids), ("round", []))
        self.assertEqual(values["rules"], "Importado do Arena17: https://www.arena17.com/campeonato/222")
        text = "\n".join(report["check"])
        self.assertIn("Melhor x Pior [2]", text)
        self.assertNotIn("Considerando", text)
        self.assertIn("R$ 10,00", text)
        self.assertIn("em andamento", text)
        self.assertEqual(invite_ids, [self.friend])

    def test_league_with_the_players_teams(self):
        values, team_ids, invite_ids, report = self.to_form("https://www.arena17.com/campeonato/333", candidates=set())
        self.assertEqual((values["format"], values["legs"], values["team_mode"]), ("league", "1", "choose"))
        # "Villareal" (erro de digitação) acha o Villarreal da base pelo football-logos.cc.
        self.assertEqual(team_ids, [self.team_id("spain/barcelona"), self.team_id("spain/villarreal")])
        self.assertIn("A lista ficou com 2 time(s) para 3 vagas", "\n".join(report["check"]))
        self.assertEqual(invite_ids, [])

    def test_find_logo(self):
        with self.app.app_context():
            items = arena17.football_logos_index()
        names = lambda name, country=None: (arena17.find_logo(name, items, country) or {}).get("id")
        self.assertEqual(names("Porto"), "fc-porto")
        self.assertEqual(names("Inter de Milão"), "inter")
        self.assertEqual(names("Villareal"), "villarreal")
        self.assertEqual(names("Colon"), "colon-fc")
        self.assertEqual(names("Colon", "argentina"), "colon-santa-fe")  # o país da maioria pesa
        self.assertEqual(names("Estudiantes", "argentina"), "estudiantes-de-la-plata")
        self.assertIsNone(names("Shakhtar Cup"))  # torneios e marcas ficam fora
        self.assertIsNone(names("Time Que Não Existe"))


class WebTest(Arena17Base):
    def test_import_fills_the_create_page(self):
        response = self.client(self.owner).post("/torneios/novo/arena17", data={
            "csrf_token": CSRF, "arena17_url": "https://www.arena17.com/campeonato/111"})
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertIn("Importado do Arena17", page)
        self.assertIn('value="LIGA EUROPÉIA 2007"', page)
        self.assertIn('action="/torneios/novo"', page)  # "Criar campeonato" volta para a tela de sempre
        self.assertIn('data-show-chosen', page)
        self.assertIn('"/torneios/novo/arena17/imagem/111"', page)
        barcelona = self.team_id("spain/barcelona")
        self.assertRegex(page, rf'name="team_ids" value="{barcelona}" checked')
        self.assertRegex(page, rf'name="invite_ids" value="{self.friend}"[^>]*checked')
        self.assertIn('"format": "knockout"', page)  # o script aplica a configuração das fases
        # Nada foi criado ainda.
        self.assertEqual(self.query("SELECT COUNT(*) FROM tournaments")[0][0], 0)

    def test_create_after_importing(self):
        client = self.client(self.owner)
        client.post("/torneios/novo/arena17", data={"csrf_token": CSRF,
                                                    "arena17_url": "https://www.arena17.com/campeonato/111"})
        teams = [r[0] for r in self.query("SELECT id FROM teams WHERE source_key IN "
                                          "('spain/barcelona', 'portugal/fc-porto', 'ukraine/shakhtar', 'arena17/777')")]
        response = client.post("/torneios/novo", data={
            "csrf_token": CSRF, "name": "LIGA EUROPÉIA 2007", "starts_on": "2026-12-20", "rules": "Regras",
            "game_title_id": str(self.games[0]), "format": "knockout", "max_players": "4", "entry_fee": "0,00",
            "prize_split": "60,30,10", "ko_legs": "2", "final_legs": "1", "third_place": "on", "team_mode": "draw",
            "team_ids": [str(t) for t in teams], "invite_ids": [str(self.friend)]},
            content_type="multipart/form-data")
        self.assertEqual(response.status_code, 302)
        tournament = self.query("SELECT * FROM tournaments")[0]
        self.assertEqual((tournament["format"], tournament["team_mode"]), ("knockout", "draw"))
        self.assertEqual(len(self.query("SELECT * FROM tournament_teams WHERE tournament_id = ?", tournament["id"])), 4)
        self.assertEqual(len(self.query("SELECT * FROM tournament_invites WHERE tournament_id = ?", tournament["id"])), 1)

    def test_bad_link_goes_back_with_the_message(self):
        client = self.client(self.owner)
        response = client.post("/torneios/novo/arena17", data={
            "csrf_token": CSRF, "arena17_url": "https://example.com/campeonato/1"}, follow_redirects=True)
        self.assertEqual(response.request.path, "/torneios/novo")
        self.assertIn("Informe uma URL válida de campeonato do Arena17.", response.get_data(as_text=True))
        self.assertEqual(self.web.calls, [])

    def test_needs_login_and_csrf(self):
        response = self.app.test_client().post("/torneios/novo/arena17", data={
            "arena17_url": "https://www.arena17.com/campeonato/111"})
        self.assertIn(response.status_code, (302, 400, 403))
        response = self.client(self.owner).post("/torneios/novo/arena17", data={
            "arena17_url": "https://www.arena17.com/campeonato/111"})
        self.assertIn(response.status_code, (400, 403))
        self.assertNotIn("https://www.arena17.com/campeonato/111", self.web.calls)

    def test_image_proxy(self):
        client = self.client(self.owner)
        response = client.get("/torneios/novo/arena17/imagem/111")
        self.assertEqual((response.status_code, response.mimetype), (200, "image/jpeg"))
        self.assertTrue(response.data.startswith(b"\xff\xd8\xff"))
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(client.get("/torneios/novo/arena17/imagem/333").status_code, 404)  # sem imagem lá
        self.assertNotEqual(self.app.test_client().get("/torneios/novo/arena17/imagem/111").status_code, 200)


if __name__ == "__main__":
    unittest.main()
