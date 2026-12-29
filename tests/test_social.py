"""Os @ dos jogadores nas redes (app/social.py), a marcação deles no Instagram e o Threads
(app/threads.py)."""
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from app.db import get_db, set_setting
from app.social import clean_handle
from tests.test_broadcaster import G, FakeInstagram, FakeTikTok, InstagramTest, TikTokTest, _Inline
from tests.test_live import CSRF

T = "graph.threads.com"
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"x" * 5000


class FakeThreads:
    """O Threads dos testes: responde cada chamada de app.threads._request e guarda todas."""

    def __init__(self):
        self.calls, self.container_status = [], "FINISHED"

    def __call__(self, method, url, body=None, timeout=120):
        from urllib.parse import parse_qs, urlsplit
        parts = urlsplit(url)
        params = {k: v[0] for k, v in parse_qs(body.decode() if body else parts.query).items()}
        path = parts.netloc + parts.path
        self.calls.append((method, path, params))
        if params.get("access_token") == "revogado":
            return 400, json.dumps({"error": {"message": "Error validating access token", "code": 190}})
        if path == T + "/oauth/access_token":
            # O ID do usuário vem como número (grande): o site guarda como texto, sem perder dígitos.
            return 200, '{"access_token": "curto", "user_id": 17841400123456789}'
        if path == T + "/access_token":
            return 200, json.dumps({"access_token": "longo", "token_type": "bearer", "expires_in": 5183944})
        if path == T + "/refresh_access_token":
            return 200, json.dumps({"access_token": "renovado", "token_type": "bearer", "expires_in": 5183944})
        if path == T + "/v1.0/17841400123456789" and params.get("fields") == "id,username":
            return 200, '{"id": 17841400123456789, "username": "we2002camp"}'
        if path == T + "/v1.0/17841400123456789/threads":
            return 200, json.dumps({"id": "tc-9"})
        if path == T + "/v1.0/tc-9":
            return 200, json.dumps({"status": self.container_status, "error_message": "INVALID_DURATION"})
        if path == T + "/v1.0/17841400123456789/threads_publish":
            return 200, json.dumps({"id": "tm-3"})
        if path == T + "/v1.0/tm-3":
            return 200, json.dumps({"permalink": "https://www.threads.com/@we2002camp/post/XYZ"})
        return 400, json.dumps({"error": {"message": "unknown path " + path, "code": 100}})

    def paths(self):
        return [path for _, path, _ in self.calls]


class FakeFacebook:
    """O Facebook dos testes: responde cada chamada de app.facebook._request e guarda todas."""

    def __init__(self):
        self.calls, self.publish_status, self.expires = [], "published", None

    def __call__(self, method, url, body=None, timeout=120, headers=None):
        from urllib.parse import parse_qs, urlsplit
        parts = urlsplit(url)
        params = {k: v[0] for k, v in parse_qs(body.decode() if body else parts.query).items()}
        if headers and "file_url" in headers:
            params.update(file_url=headers["file_url"], authorization=headers.get("Authorization", ""))
        path = parts.netloc + parts.path
        self.calls.append((method, path, params))
        if path == G + "/oauth/access_token" and params.get("grant_type") == "fb_exchange_token":
            return 200, json.dumps({"access_token": "usuario-longo", "token_type": "bearer", "expires_in": 5183944})
        if path == G + "/oauth/access_token":
            reply = {"access_token": "usuario", "token_type": "bearer"}
            if self.expires:
                reply["expires_in"] = self.expires
            return 200, json.dumps(reply)
        if path == G + "/me/accounts":
            return 200, json.dumps({"data": [{"id": "500", "name": "Outra Página", "access_token": "pagina-outra"},
                                             {"id": "777", "name": "WE Camp", "access_token": "pagina"}]})
        if path == G + "/777/video_reels" and params.get("upload_phase") == "start":
            return 200, json.dumps({"video_id": "v-1", "upload_url": "https://rupload.facebook.com/video-upload/v-1"})
        if path == "rupload.facebook.com/video-upload/v27.0/v-1":
            return 200, json.dumps({"success": True})
        if path == G + "/777/video_reels" and params.get("upload_phase") == "finish":
            return 200, json.dumps({"success": True})
        if path == G + "/777/videos":
            return 200, json.dumps({"id": "v-2"})
        if path in (G + "/v-1", G + "/v-2") and params.get("fields") == "status":
            if self.publish_status == "error":
                return 200, json.dumps({"status": {"video_status": "error", "uploading_phase": {"status": "complete"},
                                                   "processing_phase": {"status": "error", "error": {
                                                       "message": "Resolution too low"}}}})
            return 200, json.dumps({"status": {"video_status": "ready", "uploading_phase": {"status": "complete"},
                                               "publishing_phase": {"status": "complete", "publish_status": self.publish_status}}})
        if path in (G + "/v-1", G + "/v-2") and params.get("fields") == "permalink_url":
            return 200, json.dumps({"permalink_url": "/reel/123456/", "id": path[-3:]})
        return 400, json.dumps({"error": {"message": "unknown path " + path, "code": 100}})

    def paths(self):
        return [path for _, path, _ in self.calls]


class HandleTest(unittest.TestCase):
    def test_the_handle_is_cleaned(self):
        self.assertEqual(clean_handle("@Michell.Craveiro ", "instagram"), "michell.craveiro")
        self.assertEqual(clean_handle("https://www.instagram.com/michellcraveiro/?hl=pt", "instagram"), "michellcraveiro")
        self.assertEqual(clean_handle("https://www.threads.com/@uyio_we", "threads"), "uyio_we")
        self.assertEqual(clean_handle("tiktok.com/@we.camp", "tiktok"), "we.camp")
        self.assertEqual(clean_handle("https://www.facebook.com/Tieres.Walter/", "facebook"), "tieres.walter")
        self.assertEqual(clean_handle("https://www.facebook.com/profile.php?id=100012345678901&sk=about", "facebook"),
                         "100012345678901")
        self.assertEqual(clean_handle("fb.com/wecamp", "facebook"), "wecamp")
        self.assertEqual(clean_handle("", "instagram"), "")
        self.assertEqual(clean_handle("  @ ", "instagram"), "")
        for wrong in ("tem espaço", "acentuação", "a..b", ".ponto", "x" * 31, "@@a#b"):
            self.assertIsNone(clean_handle(wrong, "instagram"), wrong)
        self.assertIsNone(clean_handle("x" * 25, "tiktok"))


class SocialTest(unittest.TestCase):
    tearDown, token, post = InstagramTest.tearDown, InstagramTest.token, InstagramTest.post
    rows, admin, cards = InstagramTest.rows, InstagramTest.admin, InstagramTest.cards
    make_tournament, session, poll = InstagramTest.make_tournament, InstagramTest.session, InstagramTest.poll
    send_highlights, highlights, stored = InstagramTest.send_highlights, InstagramTest.highlights, InstagramTest.stored
    video, connect = InstagramTest.video, InstagramTest.connect

    def setUp(self):
        InstagramTest.setUp(self)
        self.threads, self.facebook = FakeThreads(), FakeFacebook()
        for target, value in (("app.threads._request", self.threads), ("app.threads.threading.Thread", _Inline),
                              ("app.threads.STATUS_WAIT", 0), ("app.facebook._request", self.facebook),
                              ("app.facebook.threading.Thread", _Inline), ("app.facebook.STATUS_WAIT", 0)):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def player(self, name, **values):
        with self.app.app_context():
            db = get_db()
            row = db.execute("SELECT id FROM players WHERE username = ? COLLATE NOCASE", (name,)).fetchone()
            pid = row["id"] if row else db.execute(
                "INSERT INTO players (username, email, password_hash, email_verified_at, created_at, updated_at) "
                "VALUES (?, ?, 'h', 'x', 'x', 'x')", (name, name.lower() + "@social.test")).lastrowid
            if values:
                db.execute("UPDATE players SET %s WHERE id = ?" % ", ".join(k + " = ?" for k in values),
                           (*values.values(), pid))
            db.commit()
        return pid

    def as_player(self, pid):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["csrf_token"] = CSRF
            session["player_id"] = pid
        return client

    def saved(self, pid):
        with self.app.app_context():
            row = get_db().execute("SELECT * FROM players WHERE id = ?", (pid,)).fetchone()
            return row["instagram_user"], row["threads_user"], row["tiktok_user"], row["social_tag"]

    def test_the_player_saves_the_handles_in_the_account(self):
        pid = self.player("Michell")
        client = self.as_player(pid)
        page = client.get("/conta/").get_data(as_text=True)
        self.assertIn("Redes sociais", page)
        self.assertIn("Quero ser marcado nos melhores momentos", page)
        client.post("/conta/redes", data={"csrf_token": CSRF, "instagram": "https://www.instagram.com/MichellCraveiro/",
                                          "threads": "@michellcraveiro", "tiktok": "", "marcar": "1"})
        self.assertEqual(self.saved(pid), ("michellcraveiro", "michellcraveiro", "", 1))
        page = client.get("/conta/").get_data(as_text=True)
        self.assertIn('value="@michellcraveiro"', page)
        # Um @ com espaço: nada muda e o jogador vê o aviso.
        reply = client.post("/conta/redes", data={"csrf_token": CSRF, "instagram": "michell craveiro", "threads": "",
                                                  "tiktok": ""}, follow_redirects=True)
        self.assertIn("Confira o @ do Instagram", reply.get_data(as_text=True))
        self.assertEqual(self.saved(pid), ("michellcraveiro", "michellcraveiro", "", 1))
        # Sem a caixa marcada: os @ ficam, mas não marca.
        client.post("/conta/redes", data={"csrf_token": CSRF, "instagram": "michellcraveiro", "threads": "", "tiktok": ""})
        self.assertEqual(self.saved(pid), ("michellcraveiro", "", "", 0))
        # O Facebook: o link do perfil vira o nome de usuário.
        self.assertIn('name="facebook"', page)
        client.post("/conta/redes", data={"csrf_token": CSRF, "instagram": "michellcraveiro", "threads": "", "tiktok": "",
                                          "facebook": "https://www.facebook.com/Michell.Craveiro", "marcar": "1"})
        with self.app.app_context():
            self.assertEqual(get_db().execute("SELECT facebook_user FROM players WHERE id = ?", (pid,)).fetchone()[0],
                             "michell.craveiro")
        self.assertIn('value="michell.craveiro"', client.get("/conta/").get_data(as_text=True))
        # Sem login: para o login.
        self.assertEqual(self.app.test_client().post("/conta/redes", data={"csrf_token": CSRF}).status_code, 302)

    def test_the_players_are_tagged_in_the_reel(self):
        # TIERES quer ser marcado; ANDERSHOW informou o @ mas não marcou a caixa.
        self.player("tieres", instagram_user="tieres.we", threads_user="tieres.we", social_tag=1)
        self.player("ANDERSHOW", instagram_user="andershow", social_tag=0)
        admin = self.admin()
        self.connect(admin)
        bid = self.video()
        self.fake.calls.clear()
        self.send_highlights(bid, MP4, goals=2, duration=60)
        container = self.fake.calls[0][2]
        self.assertEqual(container["caption"].split("\n")[:2],
                         [container["caption"].split("\n")[0], "Jogadores: TIERES (@tieres.we) x ANDERSHOW"])
        self.assertEqual(json.loads(container["user_tags"]), [{"username": "tieres.we"}])
        self.assertNotIn("collaborators", container)
        self.assertEqual(self.highlights()[0]["instagram_status"], "sent")

    def test_collaborators_and_a_refused_tag_still_publishes(self):
        self.player("TIERES", instagram_user="tieres.we", social_tag=1)
        self.player("ANDERSHOW", instagram_user="andershow", social_tag=1)
        admin = self.admin()
        self.connect(admin)
        admin.post("/admin/transmissoes/instagram", data={"csrf_token": CSRF, "auto": "1", "collab": "1"})
        self.assertIn('name="collab" value="1" checked', admin.get("/admin/transmissoes").get_data(as_text=True))
        # O Instagram recusa a marcação (um @ que não existe): o vídeo vai só com o @ na legenda.
        original = FakeInstagram.__call__

        def refuse_tags(fake, method, url, body=None, timeout=120):
            if body and b"user_tags" in body:
                fake.calls.append((method, "recusado", {}))
                return 400, json.dumps({"error": {"message": "Invalid user tag", "code": 100}})
            return original(fake, method, url, body, timeout)
        bid = self.video()
        self.fake.calls.clear()
        with mock.patch.object(FakeInstagram, "__call__", refuse_tags):
            with mock.patch("app.instagram._request", lambda *a, **k: refuse_tags(self.fake, *a, **k)):
                self.send_highlights(bid, MP4, goals=2, duration=60)
        self.assertEqual(self.fake.paths()[:2], ["recusado", G + "/1784/media"])
        retry = self.fake.calls[1][2]
        self.assertNotIn("user_tags", retry)
        self.assertNotIn("collaborators", retry)
        self.assertIn("Jogadores: TIERES (@tieres.we) x ANDERSHOW (@andershow)", retry["caption"])
        self.assertEqual(self.highlights()[0]["instagram_status"], "sent")

    def test_collaborators_go_with_the_tags(self):
        self.player("TIERES", instagram_user="tieres.we", social_tag=1)
        admin = self.admin()
        self.connect(admin)
        admin.post("/admin/transmissoes/instagram", data={"csrf_token": CSRF, "auto": "1", "collab": "1"})
        self.connect(admin)  # reconectar não esquece a opção
        bid = self.video()
        self.fake.calls.clear()
        self.send_highlights(bid, MP4, goals=1, duration=30)
        self.assertEqual(json.loads(self.fake.calls[0][2]["collaborators"]), ["tieres.we"])

    def connect_threads(self, admin):
        self.app.config.update(THREADS_APP_ID="th-123", THREADS_APP_SECRET="th-segredo")
        reply = admin.post("/admin/transmissoes/threads/conectar", data={"csrf_token": CSRF})
        location = reply.headers["Location"]
        self.assertTrue(location.startswith("https://threads.com/oauth/authorize?"))
        self.assertIn("client_id=th-123", location)
        self.assertIn("scope=threads_basic%2Cthreads_content_publish", location)
        state = location.split("state=")[1]
        return admin.get("/admin/transmissoes/threads/retorno?code=abc%23_&state=" + state)

    def test_threads_connect_publish_and_refresh(self):
        self.player("TIERES", threads_user="tieres.we", social_tag=1)
        admin = self.admin()
        self.assertIn("Falta o app do Threads", admin.get("/admin/transmissoes").get_data(as_text=True))
        self.connect_threads(admin)
        self.assertEqual(self.threads.paths(), [T + "/oauth/access_token", T + "/access_token",
                                                T + "/v1.0/17841400123456789"])
        first = self.threads.calls[0][2]
        self.assertEqual((first["code"], first["grant_type"], first["client_secret"]), ("abc", "authorization_code", "th-segredo"))
        self.assertEqual(self.threads.calls[1][2]["access_token"], "curto")
        page = admin.get("/admin/transmissoes").get_data(as_text=True)
        self.assertIn("Perfil conectado: <strong>@we2002camp</strong>", page)
        self.assertEqual(self.threads.paths()[-1], T + "/v1.0/17841400123456789")  # recém-conectado: sem renovar

        bid = self.video()
        self.threads.calls.clear()
        self.send_highlights(bid, MP4, goals=2, duration=60)
        self.assertEqual(self.threads.paths(), [T + "/v1.0/17841400123456789/threads", T + "/v1.0/tc-9",
                                                T + "/v1.0/17841400123456789/threads_publish", T + "/v1.0/tm-3"])
        container = self.threads.calls[0][2]
        row = self.highlights()[0]
        self.assertEqual((container["media_type"], container["access_token"], container["topic_tag"]),
                         ("VIDEO", "longo", "WE Camp"))
        self.assertEqual(container["video_url"], "https://we2002.example/destaques/%s.mp4" % row["public_token"])
        self.assertTrue(container["text"].startswith("Melhores momentos: TIERES x ANDERSHOW"))
        self.assertIn("\nJogadores: TIERES (@tieres.we) x ANDERSHOW", container["text"])
        self.assertNotIn("#", container["text"])
        self.assertLessEqual(len(container["text"]), 500)
        self.assertEqual((row["threads_status"], row["threads_url"]), ("sent", "https://www.threads.com/@we2002camp/post/XYZ"))
        self.assertIn('href="https://www.threads.com/@we2002camp/post/XYZ"', self.cards())

        # Uma semana depois, o token é renovado (e o novo fica guardado).
        with self.app.app_context():
            data = json.loads(get_db().execute("SELECT value FROM site_settings WHERE key = 'threads'").fetchone()[0])
            data["refreshed_at"] = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat(timespec="seconds")
            set_setting("threads", json.dumps(data))
            get_db().commit()
        self.threads.calls.clear()
        admin.get("/admin/transmissoes")
        self.assertEqual(self.threads.paths(), [T + "/refresh_access_token"])
        with self.app.app_context():
            data = json.loads(get_db().execute("SELECT value FROM site_settings WHERE key = 'threads'").fetchone()[0])
        self.assertEqual(data["access_token"], "renovado")
        self.assertEqual(data["user_id"], "17841400123456789")

    def test_threads_refused_video_and_button(self):
        admin = self.admin()
        self.connect_threads(admin)
        admin.post("/admin/transmissoes/threads", data={"csrf_token": CSRF})  # sem "auto"
        bid = self.video()
        self.threads.calls.clear()
        self.send_highlights(bid, MP4, goals=1, duration=30)
        self.assertEqual(self.threads.calls, [])
        self.assertIn("Enviar ao Threads", self.cards(admin))
        self.threads.container_status = "ERROR"
        live_id = self.highlights()[0]["live_match_id"]
        admin.post("/ao-vivo/%d/threads" % live_id, data={"csrf_token": CSRF})
        row = self.highlights()[0]
        self.assertEqual((row["threads_status"], row["threads_error"]), ("failed", "o Threads recusou o vídeo: INVALID_DURATION"))
        self.assertIn("Enviar de novo ao Threads", self.cards(admin))
        # O filtro "Somente não enviados" (só do administrador), na página e na recarga dos cards.
        def filtered(client):
            return ["Enviar de novo ao Threads" in client.get(url + "?nao_enviados=1").get_data(as_text=True)
                    for url in ("/ao-vivo", "/ao-vivo/cards")]
        self.assertEqual(filtered(admin), [True, True])
        visitor = self.app.test_client()
        self.assertNotIn("nao_enviados", visitor.get("/ao-vivo").get_data(as_text=True))
        self.assertIn("live-card", visitor.get("/ao-vivo/cards?nao_enviados=1").get_data(as_text=True))  # ignorado

        def update(**values):
            with self.app.app_context():
                db = get_db()
                db.execute("UPDATE broadcast_highlights SET " + ", ".join(k + " = ?" for k in values), tuple(values.values()))
                db.commit()

        def listed():
            return "live-card" in admin.get("/ao-vivo/cards?nao_enviados=1").get_data(as_text=True)
        old, future = (datetime.now(timezone.utc) + timedelta(days=d) for d in (-1, 1))
        update(threads_status="sending", threads_at=datetime.now(timezone.utc).replace(microsecond=0).isoformat())
        self.assertFalse(listed())
        update(threads_at=old.replace(microsecond=0).isoformat())  # parado em "enviando": o card mostra como falha
        self.assertTrue(listed())
        update(threads_status="failed", expires_at=old.replace(microsecond=0).isoformat())  # sem o vídeo, não dá para reenviar
        self.assertFalse(listed())
        update(expires_at=future.replace(microsecond=0).isoformat())
        self.assertTrue(listed())
        # Pelo JavaScript da página: a mensagem em JSON, sem redirecionar (nem repetir na próxima página).
        self.threads.container_status = "FINISHED"
        reply = admin.post("/ao-vivo/%d/threads" % live_id, data={"csrf_token": CSRF}, headers={"X-Requested-With": "fetch"})
        self.assertEqual((reply.status_code, reply.json["messages"][0][0]), (200, "success"))
        self.assertNotIn(reply.json["messages"][0][1], admin.get("/ao-vivo").get_data(as_text=True))
        self.assertEqual(self.highlights()[0]["threads_status"], "sent")
        self.assertFalse(listed())


    def connect_facebook(self, admin):
        self.app.config.update(INSTAGRAM_APP_ID="123", INSTAGRAM_APP_SECRET="segredo", FACEBOOK_CONFIG_ID="2600")
        reply = admin.post("/admin/transmissoes/facebook/conectar", data={"csrf_token": CSRF})
        location = reply.headers["Location"]
        self.assertTrue(location.startswith("https://www.facebook.com/v27.0/dialog/oauth?"))
        self.assertIn("config_id=2600", location)
        self.assertIn("client_id=123", location)
        state = location.split("state=")[1]
        return admin.get("/admin/transmissoes/facebook/retorno?code=fb%23_&state=" + state)

    def test_facebook_connect_and_the_reel_is_published(self):
        self.player("TIERES", facebook_user="tieres.walter", instagram_user="tieres.we", social_tag=1)
        admin = self.admin()
        self.assertIn("Falta a configuração do Facebook", admin.get("/admin/transmissoes").get_data(as_text=True))
        self.connect_facebook(admin)
        # Token de usuário do sistema (sem validade): direto às Páginas; a do WE Camp é a escolhida.
        self.assertEqual(self.facebook.paths(), [G + "/oauth/access_token", G + "/me/accounts"])
        self.assertEqual(self.facebook.calls[0][2]["code"], "fb")
        self.assertIn("Página conectada: <strong>WE Camp</strong>", admin.get("/admin/transmissoes").get_data(as_text=True))

        bid = self.video()
        self.facebook.calls.clear()
        self.send_highlights(bid, MP4, goals=2, duration=60)
        self.assertEqual(self.facebook.paths(), [G + "/777/video_reels", "rupload.facebook.com/video-upload/v27.0/v-1",
                                                 G + "/v-1", G + "/777/video_reels", G + "/v-1", G + "/v-1"])
        row = self.highlights()[0]
        upload = self.facebook.calls[1][2]
        self.assertEqual(upload["file_url"], "https://we2002.example/destaques/%s.mp4" % row["public_token"])
        self.assertEqual(upload["authorization"], "OAuth pagina")
        finish = self.facebook.calls[3][2]
        self.assertEqual((finish["upload_phase"], finish["video_state"], finish["video_id"], finish["access_token"]),
                         ("finish", "PUBLISHED", "v-1", "pagina"))
        self.assertTrue(finish["description"].startswith("Melhores momentos: TIERES x ANDERSHOW"))
        # O link do Facebook de quem pediu para ser marcado (não o @ do Instagram).
        self.assertIn("\nJogadores: TIERES (facebook.com/tieres.walter) x ANDERSHOW", finish["description"])
        self.assertNotIn("tieres.we", finish["description"])
        self.assertEqual((row["facebook_status"], row["facebook_url"]), ("sent", "https://www.facebook.com/reel/123456/"))
        self.assertIn('href="https://www.facebook.com/reel/123456/"', self.cards())

    def test_facebook_long_video_user_token_and_refused(self):
        self.facebook.expires = 5000
        admin = self.admin()
        self.connect_facebook(admin)
        # Token de usuário comum: trocado pelo longo antes de pegar o token da Página.
        self.assertEqual(self.facebook.paths(), [G + "/oauth/access_token", G + "/oauth/access_token", G + "/me/accounts"])
        self.assertEqual(self.facebook.calls[2][2]["access_token"], "usuario-longo")
        admin.post("/admin/transmissoes/facebook", data={"csrf_token": CSRF})  # sem "auto"
        bid = self.video()
        self.facebook.calls.clear()
        self.send_highlights(bid, MP4, goals=4, duration=120)
        self.assertEqual(self.facebook.calls, [])
        self.assertIn("Enviar ao Facebook", self.cards(admin))
        live_id = self.highlights()[0]["live_match_id"]
        self.facebook.publish_status = "error"
        admin.post("/ao-vivo/%d/facebook" % live_id, data={"csrf_token": CSRF})
        row = self.highlights()[0]
        self.assertEqual((row["facebook_status"], row["facebook_error"]), ("failed", "o Facebook recusou o vídeo: Resolution too low"))
        self.assertIn("Enviar de novo ao Facebook", self.cards(admin))
        # Mais de 90 s: vídeo comum da Página, não Reels.
        self.facebook.publish_status, self.facebook.calls = "published", []
        admin.post("/ao-vivo/%d/facebook" % live_id, data={"csrf_token": CSRF})
        self.assertEqual(self.facebook.paths(), [G + "/777/videos", G + "/v-2", G + "/v-2"])
        self.assertEqual(self.facebook.calls[0][2]["access_token"], "pagina")
        self.assertEqual(self.highlights()[0]["facebook_status"], "sent")


class FakePlayerTikTok(FakeTikTok):
    """O TikTok do jogador: o token com video.upload e o envio como rascunho (inbox)."""

    def __init__(self, fail_reason=None, scope="user.info.basic,video.upload", open_id="tt-tieres"):
        super().__init__(fail_reason)
        self.scope, self.open_id = scope, open_id

    def __call__(self, method, url, headers=None, body=None, timeout=120):
        path = url.replace("https://open.tiktokapis.com", "")
        if path == "/v2/oauth/token/":
            self.calls.append((method, path, headers or {}, body))
            return 200, json.dumps({"access_token": "jogador-%d" % len(self.calls), "refresh_token": "renova-jogador",
                                    "expires_in": 86400, "refresh_expires_in": 31536000, "open_id": self.open_id,
                                    "scope": self.scope})
        if path == "/v2/user/info/?fields=open_id,display_name":
            self.calls.append((method, path, headers or {}, body))
            return 200, json.dumps({"data": {"user": {"display_name": "Tieres no TikTok"}}, "error": {"code": "ok"}})
        if path == "/v2/post/publish/inbox/video/init/":
            self.calls.append((method, path, headers or {}, json.loads(body)))
            return 200, json.dumps({"data": {"publish_id": "v_inbox_1", "upload_url": "https://upload.example/i"},
                                    "error": {"code": "ok"}})
        if path == "/v2/post/publish/status/fetch/" and not self.fail_reason:
            self.calls.append((method, path, headers or {}, json.loads(body)))
            return 200, json.dumps({"data": {"status": "SEND_TO_USER_INBOX"}, "error": {"code": "ok"}})
        return super().__call__(method, url, headers, body, timeout)


class PlayerTikTokTest(unittest.TestCase):
    """Minha conta > Vincular TikTok e o "Enviar ao meu TikTok" no card (rascunho)."""
    tearDown, token, post = TikTokTest.tearDown, TikTokTest.token, TikTokTest.post
    rows, admin, cards = TikTokTest.rows, TikTokTest.admin, TikTokTest.cards
    make_tournament, session, poll = TikTokTest.make_tournament, TikTokTest.session, TikTokTest.poll
    send_highlights, highlights, stored = TikTokTest.send_highlights, TikTokTest.highlights, TikTokTest.stored
    video, as_player = TikTokTest.video, SocialTest.as_player

    def setUp(self):
        TikTokTest.setUp(self)
        self.fake = FakePlayerTikTok()
        for target, value in (("app.tiktok._request", self.fake), ("app.tiktok.STATUS_WAIT", 0)):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.app.config.update(TIKTOK_CLIENT_KEY="chave", TIKTOK_CLIENT_SECRET="segredo")

    def link(self, client):
        reply = client.post("/conta/tiktok/vincular", data={"csrf_token": CSRF})
        location = reply.headers["Location"]
        self.assertTrue(location.startswith("https://www.tiktok.com/v2/auth/authorize/?"))
        self.assertIn("scope=user.info.basic%2Cvideo.upload", location)
        self.assertIn("redirect_uri=https%3A%2F%2Fwe2002.example%2Fconta%2Ftiktok%2Fretorno", location)
        state = location.split("state=")[1].split("&")[0]
        return client.get("/conta/tiktok/retorno?code=c0d1g0&state=" + state, follow_redirects=True)

    def linked(self):
        with self.app.app_context():
            return get_db().execute("SELECT * FROM player_tiktok").fetchall()

    def test_link_send_draft_and_unlink(self):
        tieres = self.as_player(self.tieres)
        page = tieres.get("/conta/").get_data(as_text=True)
        self.assertIn("Vincular TikTok", page)
        self.assertNotIn('name="tiktok"', page)  # o @ do TikTok deu lugar ao vínculo
        # Um retorno que não veio do "Vincular" desta sessão é recusado.
        tieres.get("/conta/tiktok/retorno?code=x&state=forjado")
        self.assertEqual((self.fake.calls, self.linked()), ([], []))
        page = self.link(tieres).get_data(as_text=True)
        self.assertIn("TikTok vinculado: Tieres no TikTok", page)
        self.assertIn("Desvincular TikTok", page)
        row = self.linked()[0]
        self.assertEqual((row["player_id"], row["open_id"], row["refresh_token"]), (self.tieres, "tt-tieres", "renova-jogador"))
        self.assertIn(b"redirect_uri=https%3A%2F%2Fwe2002.example%2Fconta%2Ftiktok%2Fretorno", self.fake.calls[0][3])

        # Os melhores momentos da partida de TIERES: o botão no card só para ele (e não para quem não jogou).
        bid = self.video()
        self.send_highlights(bid, MP4, goals=2, duration=60)
        live_id = self.highlights()[0]["live_match_id"]
        self.assertIn("Enviar ao meu TikTok", self.cards(tieres))
        self.assertNotIn("Enviar ao meu TikTok", self.cards())
        stranger = self.as_player(SocialTest.player(self, "Visitante"))
        self.assertNotIn("Enviar ao meu TikTok", self.cards(stranger))
        reply = stranger.post("/ao-vivo/%d/meu-tiktok" % live_id, data={"csrf_token": CSRF}, follow_redirects=True)
        self.assertIn("não tem melhores momentos seus", reply.get_data(as_text=True))

        self.fake.calls.clear()
        tieres.post("/ao-vivo/%d/meu-tiktok" % live_id, data={"csrf_token": CSRF})
        self.assertEqual(self.fake.paths(), ["/v2/post/publish/inbox/video/init/", "https://upload.example/i",
                                             "/v2/post/publish/status/fetch/"])
        init = self.fake.calls[0]
        self.assertEqual(init[2]["Authorization"], "Bearer " + row["access_token"])
        self.assertEqual(init[3], {"source_info": {"source": "FILE_UPLOAD", "video_size": len(MP4), "chunk_size": len(MP4),
                                                   "total_chunk_count": 1}})
        self.assertEqual(self.fake.calls[1][3], MP4)
        with self.app.app_context():
            draft = get_db().execute("SELECT * FROM tiktok_drafts").fetchone()
        self.assertEqual((draft["status"], draft["publish_id"], draft["player_id"]), ("sent", "v_inbox_1", self.tieres))
        cards = self.cards(tieres)
        self.assertIn("TikTok: rascunho no seu TikTok", cards)
        self.assertNotIn("Enviar ao meu TikTok", cards)
        # A conta do WE Camp (a do administrador) não foi usada.
        self.assertEqual(self.highlights()[0]["tiktok_status"], "")

        # Outro jogador não vincula o mesmo TikTok.
        anders = self.as_player(self.anders)
        page = self.link(anders).get_data(as_text=True)
        self.assertIn("já está vinculado à conta TIERES", page)
        self.assertEqual(len(self.linked()), 1)
        # Desvincular: revoga e apaga.
        self.fake.calls.clear()
        tieres.post("/conta/tiktok/desvincular", data={"csrf_token": CSRF})
        self.assertEqual(self.fake.paths(), ["/v2/oauth/revoke/"])
        self.assertEqual(self.linked(), [])
        self.assertNotIn("Enviar ao meu TikTok", self.cards(tieres))

    def test_refused_scope_and_failed_draft(self):
        tieres = self.as_player(self.tieres)
        self.fake.scope = "user.info.basic"
        page = self.link(tieres).get_data(as_text=True)
        self.assertIn("não deu a permissão de enviar vídeos", page)
        self.assertEqual(self.linked(), [])
        self.fake.scope = "user.info.basic,video.upload"
        self.link(tieres)
        bid = self.video()
        self.send_highlights(bid, MP4, goals=1, duration=30)
        live_id = self.highlights()[0]["live_match_id"]
        self.fake.fail_reason = "file_format_check_failed"
        tieres.post("/ao-vivo/%d/meu-tiktok" % live_id, data={"csrf_token": CSRF})
        with self.app.app_context():
            draft = get_db().execute("SELECT * FROM tiktok_drafts").fetchone()
        self.assertEqual((draft["status"], draft["error"]), ("failed", "o TikTok recusou o vídeo: file_format_check_failed"))
        self.assertIn("Enviar de novo ao meu TikTok", self.cards(tieres))
        self.fake.fail_reason = None
        tieres.post("/ao-vivo/%d/meu-tiktok" % live_id, data={"csrf_token": CSRF})
        with self.app.app_context():
            self.assertEqual(get_db().execute("SELECT status FROM tiktok_drafts").fetchone()[0], "sent")


if __name__ == "__main__":
    unittest.main()
