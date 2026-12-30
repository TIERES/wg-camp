import hashlib
import json
import re
import tempfile
import unittest
import zlib
from pathlib import Path

from app import create_app
from app.db import init_db


class UpdatesTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.updates_dir = root / "updates"
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test",
            "DATABASE": str(root / "arena17.db"),
            "DOWNLOADS_DIR": str(root / "downloads"),
            "UPLOAD_TMP_DIR": str(root / "tmp"),
            "UPDATES_DIR": str(self.updates_dir),
        })
        with self.app.app_context():
            init_db()

    def tearDown(self):
        self.temp.cleanup()

    def _publish(self, version="v.TIERES.0.15", data=b"fake-dll-bytes"):
        self.updates_dir.mkdir(parents=True, exist_ok=True)
        (self.updates_dir / "version.txt").write_text(version, encoding="utf-8")
        (self.updates_dir / "kailleraclient-x64.dll").write_bytes(data)

    def test_latest_returns_version_size_and_crc(self):
        self._publish(data=b"hello-world")
        response = self.app.test_client().get("/updates/latest?arch=x64")
        self.assertEqual(response.status_code, 200)
        version, size, crc = response.data.decode("utf-8").strip().split("\t")
        self.assertEqual(version, "v.TIERES.0.15")
        self.assertEqual(int(size), len(b"hello-world"))
        self.assertEqual(crc, f"{zlib.crc32(b'hello-world') & 0xffffffff:08x}")

    def test_latest_404_when_nothing_published(self):
        response = self.app.test_client().get("/updates/latest?arch=x64")
        self.assertEqual(response.status_code, 404)

    def test_latest_rejects_invalid_arch(self):
        response = self.app.test_client().get("/updates/latest?arch=arm64")
        self.assertEqual(response.status_code, 400)

    def test_download_serves_dll_bytes(self):
        self._publish(data=b"dll-content")
        response = self.app.test_client().get("/updates/download/x64")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"dll-content")
        self.assertIn("filename=kailleraclient.dll", response.headers["Content-Disposition"])

    def test_download_404_for_missing_arch(self):
        response = self.app.test_client().get("/updates/download/x64")
        self.assertEqual(response.status_code, 404)

    def test_public_page_hides_kailleraclient_download_even_when_published(self):
        # Hidden since the DLL updates the whole package by itself
        # (mostrar_atualizacao_manual in public/index.html); the route stays
        # for the DLL-only self-updater.
        self._publish(version="v.TIERES.0.15")
        response = self.app.test_client().get("/")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"kailleraclient.dll (x64)", response.data)
        self.assertNotIn(b'/updates/download/x64', response.data)
        self.assertEqual(self.app.test_client().get("/updates/download/x64").status_code, 200)

    def test_public_page_hides_kailleraclient_download_when_not_published(self):
        response = self.app.test_client().get("/")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"kailleraclient.dll (x64)", response.data)

    def _write_pacote_manifest(self, pacote, versao):
        pacote_dir = self.updates_dir.parent / "pacote"
        pacote_dir.mkdir(parents=True, exist_ok=True)
        (pacote_dir / "x64.txt").write_bytes(f"versao\t{versao}\npacote\t{pacote}\n".encode("utf-8"))

    def _full_zip_links(self, page):
        return re.findall(rb"https://archive\.org/download/one-two-iso/(RetroArch-1\.16\.[^\"]+?\.zip)", page)

    def test_public_page_links_full_retroarch_download_and_hides_the_light(self):
        # no manifest published (development, tests): the last release
        response = self.app.test_client().get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Emulador RetroArch FFW TIERES 0.19".encode("utf-8"), response.data)
        self.assertEqual(self._full_zip_links(response.data), [b"RetroArch-1.16.0.FFW.TIERES.0.19.zip"])
        self.assertIn("ele se atualiza sozinho".encode("utf-8"), response.data)
        self.assertIn(b"plugin Kaillera netplay v.TIERES.0.41", response.data)
        self.assertIn("Reconectar com até 3 pontos salvos por partida".encode("utf-8"), response.data)
        # light card hidden (mostrar_atualizacao_manual): the DLL updates the package
        self.assertNotIn("Atualização light".encode("utf-8"), response.data)
        self.assertNotIn(b"Baixar atualiza", response.data)
        self.assertNotIn(b".light.zip", response.data)
        self.assertNotIn("Chamada de voz no Discord.".encode("utf-8"), response.data)
        # signing up is still one click away, in the header
        self.assertIn(b'href="/conta/cadastro"', response.data)
        self.assertNotIn(b"RetroArch-TIERES-light.zip", response.data)

    def test_retroarch_cards_follow_the_published_package(self):
        # the release swaps the updater's manifest only after the zips are on this server
        self._write_pacote_manifest("RetroArch-1.16.0.FFW.TIERES.0.20", "v.TIERES.0.42")
        page = self.app.test_client().get("/").data
        self.assertIn("Emulador RetroArch FFW TIERES 0.20".encode("utf-8"), page)
        self.assertIn("Baixe o RetroArch FFW TIERES 0.20 completo".encode("utf-8"), page)
        self.assertIn(b"plugin Kaillera netplay v.TIERES.0.42", page)
        self.assertEqual(self._full_zip_links(page), [b"RetroArch-1.16.0.FFW.TIERES.0.20.zip"])
        self.assertNotIn(b"TIERES 0.19<", page)

        admin = self._admin_client()
        admin.post("/admin/pagina-inicial/atualizacao-manual", data={"csrf_token": "test-csrf-token", "mostrar": "1"})
        page = self.app.test_client().get("/").data
        self.assertIn("Atualização light: TIERES 0.20".encode("utf-8"), page)
        self.assertIn("Já tem o RetroArch FFW TIERES (0.1 a 0.19)?".encode("utf-8"), page)
        self.assertEqual(self._full_zip_links(page), [b"RetroArch-1.16.0.FFW.TIERES.0.20.zip",
                                                      b"RetroArch-1.16.0.FFW.TIERES.0.20.light.zip"])

    def test_release_links_point_here_until_archive_org_confirms(self):
        """Enquanto o pacote está no release-envio.json, os zips dele saem deste servidor."""
        nome = "RetroArch-1.16.0.FFW.TIERES.0.20"
        aqui = f'href="/updates/release/{nome}/{nome}.zip"'.encode()
        archive = b'href="https://archive.org/download/one-two-iso/'
        moderno = b"RetroArch-TIERES-Graficos-PC-Moderno.zip"
        estado = Path(self.app.instance_path) / "release-envio.json"
        estado.write_text(json.dumps({nome: {"publicado": False, "arquivos": [
            {"nome": f"{nome}.zip"}, {"nome": f"{nome}.light.zip"}, {"nome": moderno.decode()}]}}), encoding="utf-8")
        self.addCleanup(estado.unlink, missing_ok=True)
        get = lambda: self.app.test_client().get("/").data  # noqa: E731
        # ainda não publicado no atualizador: o card continua na versão anterior
        self._write_pacote_manifest("RetroArch-1.16.0.FFW.TIERES.0.19", "v.TIERES.0.41")
        self.assertNotIn(b"/updates/release/", get())
        self._write_pacote_manifest(nome, "v.TIERES.0.42")
        page = get()
        self.assertIn(aqui, page)
        self.assertIn(f'href="/updates/release/{nome}/'.encode() + moderno, page)
        self.assertIn(archive + b"RetroArch-TIERES-Graficos-PC-Antigo.zip", page)
        # confirmado (sem o pacote) ou arquivo estragado: archive.org
        for texto in ("{}", "x", "[]", json.dumps({nome: None})):
            estado.write_text(texto, encoding="utf-8")
            page = get()
            self.assertNotIn(b"/updates/release/", page)
            self.assertIn(archive + nome.encode() + b".zip", page)

    def _set_package_news(self, valor):
        from app.db import set_setting
        with self.app.app_context():
            set_setting("novidades_pacote", valor)

    def test_package_news_follow_the_version_prefix_and_stay_until_replaced(self):
        # Walter, 2026-12-09: "Baixe o RetroArch FFW TIERES 0.xx completo, novidades:" + NOVIDADES
        self._write_pacote_manifest("RetroArch-1.16.0.FFW.TIERES.0.20", "v.TIERES.0.42")
        self._set_package_news(json.dumps({"versao": "0.20", "texto": "Primeira  linha <b>x</b>\n\n  Segunda linha\n"}))
        page = self.app.test_client().get("/").data.decode("utf-8")
        self.assertIn("Emulador RetroArch FFW TIERES 0.20</h2>", page)
        self.assertIn("<p>Baixe o RetroArch FFW TIERES 0.20 completo, novidades: Primeira linha &lt;b&gt;x&lt;/b&gt;</p>"
                      "<p>Segunda linha</p>", page)
        self.assertNotIn("<b>x</b>", page)
        # the default description is replaced
        self.assertNotIn("já configurado com o plugin", page)
        self.assertEqual(self._full_zip_links(page.encode("utf-8")), [b"RetroArch-1.16.0.FFW.TIERES.0.20.zip"])
        # the light card (hidden by default) keeps its own text
        admin = self._admin_client()
        admin.post("/admin/pagina-inicial/atualizacao-manual", data={"csrf_token": "test-csrf-token", "mostrar": "1"})
        page = self.app.test_client().get("/").data.decode("utf-8")
        self.assertEqual(page.count("Primeira linha"), 1)
        self.assertIn("Atualização light: TIERES 0.20", page)

        # the next release without NOVIDADES keeps the last ones, with the new version
        self._write_pacote_manifest("RetroArch-1.16.0.FFW.TIERES.0.21", "v.TIERES.0.43")
        page = self.app.test_client().get("/").data.decode("utf-8")
        self.assertIn("Emulador RetroArch FFW TIERES 0.21</h2>", page)
        self.assertIn("<p>Baixe o RetroArch FFW TIERES 0.21 completo, novidades: Primeira linha", page)
        self.assertNotIn("TIERES 0.20 completo", page)

    def test_card_without_any_package_news_uses_the_default_description(self):
        self._write_pacote_manifest("RetroArch-1.16.0.FFW.TIERES.0.20", "v.TIERES.0.42")
        page = self.app.test_client().get("/").data.decode("utf-8")
        self.assertIn("Baixe o RetroArch FFW TIERES 0.20 completo, já configurado com o plugin Kaillera netplay v.TIERES.0.42", page)
        self.assertNotIn("novidades:", page)

    def test_package_news_ignore_a_setting_out_of_format(self):
        self._write_pacote_manifest("RetroArch-1.16.0.FFW.TIERES.0.20", "v.TIERES.0.42")
        for valor in ("nao e json", json.dumps(["0.20", "texto"]), json.dumps({"versao": "0.20", "texto": 5}),
                      json.dumps({"versao": "0.20", "texto": " \n \n"})):
            with self.subTest(valor=valor):
                self._set_package_news(valor)
                response = self.app.test_client().get("/")
                self.assertEqual(response.status_code, 200)
                self.assertNotIn(b"novidades:", response.data)
                self.assertIn(b"Baixe o RetroArch FFW TIERES 0.20 completo", response.data)

    def test_retroarch_cards_ignore_a_manifest_out_of_format(self):
        for pacote, versao in (("../../etc/passwd", "v.TIERES.0.42"),
                               ("RetroArch-1.16.0.FFW.TIERES.0.20\" onclick=\"x", "v.TIERES.0.42"),
                               ("RetroArch-1.16.0.FFW.TIERES.0.20", ""),
                               ("RetroArch-1.16.0.FFW.TIERES.0.20", "<b>v.TIERES.0.42</b>")):
            with self.subTest(pacote=pacote, versao=versao):
                self._write_pacote_manifest(pacote, versao)
                page = self.app.test_client().get("/").data
                self.assertIn("Emulador RetroArch FFW TIERES 0.19".encode("utf-8"), page)
                self.assertIn(b"plugin Kaillera netplay v.TIERES.0.41", page)
                self.assertEqual(self._full_zip_links(page), [b"RetroArch-1.16.0.FFW.TIERES.0.19.zip"])
                self.assertNotIn(b"0.42", page)

    def test_public_page_links_the_graphics_packs(self):
        response = self.app.test_client().get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Pack de Gráficos".encode("utf-8"), response.data)
        self.assertIn(b"https://archive.org/download/one-two-iso/RetroArch-TIERES-Graficos-PC-Antigo.zip", response.data)
        self.assertIn(b"https://archive.org/download/one-two-iso/RetroArch-TIERES-Graficos-PC-Moderno.zip", response.data)
        self.assertIn(b"Baixar PC Antigo (VGA onboard)", response.data)
        self.assertIn(b"Baixar PC Moderno (VGA dedicada)", response.data)
        self.assertNotIn(b"Casanova", response.data)

    def test_public_page_links_the_tutorial_pdf(self):
        response = self.app.test_client().get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Tutorial RetroArch FFW TIERES 0.2 (PDF)", response.data)
        self.assertIn(b"https://archive.org/download/one-two-iso/Tutorial_RetroArch_FFW_TIERES_0.2.pdf", response.data)

    def _admin_client(self):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = 1
            session["csrf_token"] = "test-csrf-token"
        return client

    def test_admin_shows_and_hides_the_manual_update_cards(self):
        self._publish(version="v.TIERES.0.24")
        admin = self._admin_client()
        dashboard = admin.get("/admin/").data.decode("utf-8")
        self.assertIn("<strong>ocultos</strong>", dashboard)
        self.assertIn("Mostrar os cards", dashboard)

        response = admin.post("/admin/pagina-inicial/atualizacao-manual",
                              data={"csrf_token": "test-csrf-token", "mostrar": "1"}, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("<strong>visíveis</strong>", response.data.decode("utf-8"))
        self.assertIn("Ocultar os cards", response.data.decode("utf-8"))
        page = self.app.test_client().get("/").data
        self.assertIn("Atualização light: TIERES 0.19".encode("utf-8"), page)
        self.assertIn("Já tem o RetroArch FFW TIERES (0.1 a 0.18)?".encode("utf-8"), page)
        self.assertIn(b"https://archive.org/download/one-two-iso/RetroArch-1.16.0.FFW.TIERES.0.19.light.zip", page)
        self.assertNotIn(b"RetroArch-1.16.0.FFW.TIERES.0.18.light.zip", page)
        self.assertNotIn(b"RetroArch-1.16.0.FFW.TIERES.0.17.light.zip", page)
        self.assertNotIn(b"RetroArch-1.16.0.FFW.TIERES.0.16.light.zip", page)
        self.assertNotIn(b"RetroArch-1.16.0.FFW.TIERES.0.14.light.zip", page)
        self.assertNotIn(b"RetroArch-1.16.0.FFW.TIERES.0.13.light.zip", page)
        self.assertNotIn(b"RetroArch-1.16.0.FFW.TIERES.0.12.light.zip", page)
        self.assertNotIn(b"RetroArch-1.16.0.FFW.TIERES.0.10.light.zip", page)
        self.assertNotIn(b"RetroArch-1.16.0.FFW.TIERES.0.9.light.zip", page)
        self.assertIn("<strong>Reconectar com 3 pontos salvos (0.19).</strong>".encode("utf-8"), page)
        self.assertIn(b'"Reconectar por timeline"', page)
        self.assertIn("<strong>Reconectar automaticamente no ponto salvo da partida (0.18).</strong>".encode("utf-8"), page)
        self.assertIn("<strong>Desempate do mata-mata com aviso na tela (0.16).</strong>".encode("utf-8"), page)
        self.assertIn("vale o placar dos 90 minutos".encode("utf-8"), page)
        self.assertIn("<strong>Volta automática no desync (0.15).</strong>".encode("utf-8"), page)
        self.assertIn("Desync detectado! Voltando a partida em N segundos atrás".encode("utf-8"), page)
        self.assertIn("<strong>Card da partida desde a configuração (0.14).</strong>".encode("utf-8"), page)
        self.assertIn("<strong>Pênaltis cobrança a cobrança (0.14).</strong>".encode("utf-8"), page)
        self.assertIn("<strong>Saída pelo menu do jogo (0.14).</strong>".encode("utf-8"), page)
        self.assertIn("<strong>Contusões no Master League (0.14).</strong>".encode("utf-8"), page)
        self.assertIn(b"<strong>Memory Card no state save (0.14).</strong>", page)
        self.assertIn("<strong>Aviso das contas WE Camp no início da partida (0.13).</strong>".encode("utf-8"), page)
        self.assertIn(b"<strong>Empate no WE 2002 (0.13).</strong>", page)
        self.assertIn(b"<strong>Avisos de ISO na sala (0.12).</strong>", page)
        self.assertIn("<strong>Reconectar no Ao vivo.</strong>".encode("utf-8"), page)
        self.assertIn(b"<strong>Placar ao vivo do J.League 2001 e do WE2000 U-23.</strong>", page)
        self.assertIn("<strong>A janela não abre mais como uma barrinha (0.11).</strong>".encode("utf-8"), page)
        self.assertIn("<strong>Cartões e estatísticas no placar ao vivo.</strong>".encode("utf-8"), page)
        self.assertIn(b"<strong>Plugin v.TIERES.0.41.</strong>", page)
        self.assertIn(b"<strong>Placar ao vivo.</strong>", page)
        self.assertIn('pelo botão "Conta WE Camp"'.encode("utf-8"), page)
        self.assertNotIn('pelo botão "M. Card Online"'.encode("utf-8"), page)
        self.assertNotIn(b"RetroArch-1.16.0.FFW.TIERES.0.8.light.zip", page)
        self.assertNotIn(b"RetroArch-1.16.0.FFW.TIERES.0.7.light.zip", page)
        self.assertNotIn(b"RetroArch-1.16.0.FFW.TIERES.0.6.light.zip", page)
        self.assertNotIn(b"RetroArch-1.16.0.FFW.TIERES.0.5.light.zip", page)
        self.assertIn(b"kailleraclient.dll (x64)", page)
        self.assertIn(b"v.TIERES.0.24", page)
        self.assertIn(b"/updates/download/x64", page)

        admin.post("/admin/pagina-inicial/atualizacao-manual", data={"csrf_token": "test-csrf-token", "mostrar": "0"})
        page = self.app.test_client().get("/").data
        self.assertNotIn("Atualização light".encode("utf-8"), page)
        self.assertNotIn(b"kailleraclient.dll (x64)", page)

    def test_manual_update_cards_toggle_needs_admin_and_csrf(self):
        anonymous = self.app.test_client()
        response = anonymous.post("/admin/pagina-inicial/atualizacao-manual", data={"mostrar": "1"})
        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login", response.headers["Location"])
        admin = self._admin_client()
        response = admin.post("/admin/pagina-inicial/atualizacao-manual", data={"csrf_token": "errado", "mostrar": "1"})
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("Atualização light".encode("utf-8"), self.app.test_client().get("/").data)

    def _publish_pacote(self, files, version="v.TIERES.0.25"):
        pacote = self.updates_dir.parent / "pacote"
        (pacote / "arquivos").mkdir(parents=True, exist_ok=True)
        lines = [f"versao\t{version}", "pacote\tRetroArch-1.16.0.FFW.TIERES.0.6"]
        for path, data in files.items():
            sha = hashlib.sha256(data).hexdigest()
            (pacote / "arquivos" / sha).write_bytes(data)
            lines.append(f"arquivo\t{sha}\t{len(data)}\t{path}")
        manifest = "\n".join(lines) + "\n"
        (pacote / "x64.txt").write_bytes(manifest.encode("utf-8"))
        return manifest

    def test_pacote_dir_defaults_next_to_updates_dir(self):
        # /var/www/arena17/pacote in production, which Caddy serves directly
        self.assertEqual(Path(self.app.config["PACOTE_DIR"]), self.updates_dir.parent / "pacote")

    def test_pacote_manifest_is_served_uncached(self):
        manifest = self._publish_pacote({"retroarch.exe": b"exe", "kailleraclient.dll": b"dll"})
        response = self.app.test_client().get("/updates/pacote/x64.txt")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data.decode("utf-8"), manifest)
        self.assertEqual(response.mimetype, "text/plain")
        self.assertEqual(response.headers["Cache-Control"], "no-cache")
        response.close()

    def test_pacote_manifest_404_when_not_published_or_other_arch(self):
        client = self.app.test_client()
        self.assertEqual(client.get("/updates/pacote/x64.txt").status_code, 404)
        self._publish_pacote({"retroarch.exe": b"exe"})
        self.assertEqual(client.get("/updates/pacote/x86.txt").status_code, 404)

    def test_pacote_file_is_served_by_its_sha256(self):
        self._publish_pacote({"cores/pcsx_rearmed_libretro.dll": b"core-bytes"})
        sha = hashlib.sha256(b"core-bytes").hexdigest()
        response = self.app.test_client().get(f"/updates/pacote/arquivos/{sha}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"core-bytes")
        self.assertEqual(response.mimetype, "application/octet-stream")
        response.close()

    def test_pacote_file_only_answers_sha256_names(self):
        self._publish_pacote({"retroarch.exe": b"exe"})
        client = self.app.test_client()
        sha = hashlib.sha256(b"exe").hexdigest()
        self.assertEqual(client.get(f"/updates/pacote/arquivos/{sha.upper()}").status_code, 404)
        self.assertEqual(client.get("/updates/pacote/arquivos/x64.txt").status_code, 404)
        self.assertEqual(client.get("/updates/pacote/arquivos/..%2Fx64.txt").status_code, 404)
        self.assertEqual(client.get(f"/updates/pacote/arquivos/{'0' * 64}").status_code, 404)


if __name__ == "__main__":
    unittest.main()
