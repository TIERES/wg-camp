"""Pacote do broadcaster no archive.org (app/broadcaster_package.py): o envio pela
página Transmissões vai para o item one-two-iso com o nome da versão e
como broadcaster.zip, e o botão de download aponta para a última versão."""
import io
import json
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from app.broadcaster_package import LATEST_NAME, version_from_filename, versioned_name
from app.db import get_setting
from tests import test_live as base
from tests.test_live import CSRF


def package_zip(*names):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for name in names or ("broadcaster/retroarch.exe", "broadcaster/kailleraclient.dll", "broadcaster/BUILD.txt"):
            archive.writestr(name, "x")
    return data.getvalue()


def remote(md5):
    return {"md5": md5, "crc32": None, "size": 1, "mtime": None}


class BroadcasterPackageTest(unittest.TestCase):
    tearDown = base.LiveMatchesTest.tearDown
    admin = base.LiveMatchesTest.admin

    def setUp(self):
        base.LiveMatchesTest.setUp(self)
        self.app.config.update(IA_ACCESS_KEY="a", IA_SECRET_KEY="s", ARCHIVE_VERIFY_INTERVAL=0,
                               ARCHIVE_VERIFY_TIMEOUT=0)

    def send(self, body=None, filename="WE-Camp-Broadcaster-2026.11.29.zip"):
        return self.admin().post("/admin/transmissoes/pacote", data={
            "csrf_token": CSRF,
            "pacote": (io.BytesIO(body if body is not None else package_zip()), filename)},
            content_type="multipart/form-data", follow_redirects=True).get_data(as_text=True)

    def setting(self, key):
        with self.app.app_context():
            return json.loads(get_setting(key, "{}"))

    def tmp_files(self):
        return list(Path(self.app.config["UPLOAD_TMP_DIR"]).glob("broadcaster-*"))

    def test_version_from_filename(self):
        self.assertEqual(version_from_filename("WE-Camp-Broadcaster-2026.11.29-2.zip"), "2026.11.29-2")
        self.assertEqual(version_from_filename(r"C:\x\we-camp-broadcaster-0.3.zip"), "0.3")
        self.assertEqual(version_from_filename("broadcaster.zip"), "")

    def test_page_without_upload_links_broadcaster_zip(self):
        html = self.admin().get("/admin/transmissoes").get_data(as_text=True)
        self.assertIn("https://archive.org/download/one-two-iso/broadcaster/broadcaster.zip", html)
        self.assertIn("Baixar a última versão", html)
        self.assertIn("Enviar para o archive.org", html)

    @mock.patch("app.broadcaster_package.upload_file",
                side_effect=lambda item, path, remote_name, **kw: "https://archive.org/download/%s/%s" % (item, remote_name))
    @mock.patch("app.broadcaster_package.list_item_files")
    def test_upload_sends_versioned_and_latest(self, listing, upload):
        body = package_zip()
        import hashlib
        md5 = hashlib.md5(body).hexdigest()
        listing.side_effect = [{}, {versioned_name("2026.11.29"): remote(md5), LATEST_NAME: remote(md5)}]
        html = self.send(body)
        self.assertIn("Enviando a versão 2026.11.29", html)
        self.assertEqual([call.kwargs["remote_name"] for call in upload.call_args_list],
                         ["broadcaster/WE-Camp-Broadcaster-2026.11.29.zip", "broadcaster/broadcaster.zip"])
        current = self.setting("broadcast_package")
        self.assertEqual(current["version"], "2026.11.29")
        self.assertEqual(current["md5"], md5)
        self.assertEqual(self.setting("broadcast_package_upload")["state"], "done")
        self.assertEqual(self.tmp_files(), [])  # o zip temporário foi apagado
        html = self.admin().get("/admin/transmissoes").get_data(as_text=True)
        self.assertIn("<strong>2026.11.29</strong>", html)
        self.assertIn("one-two-iso/broadcaster/WE-Camp-Broadcaster-2026.11.29.zip", html)
        self.assertEqual(self.admin().get("/admin/transmissoes/pacote/status").get_json()["state"], "done")

    @mock.patch("app.broadcaster_package.upload_file")
    @mock.patch("app.broadcaster_package.list_item_files", return_value={versioned_name("2026.11.29"): remote("x")})
    def test_existing_version_is_refused(self, listing, upload):
        self.assertIn("já existe no archive.org", self.send())
        upload.assert_not_called()

    @mock.patch("app.broadcaster_package.upload_file")
    @mock.patch("app.broadcaster_package.list_item_files", return_value={})
    def test_wrong_files_are_refused(self, listing, upload):
        self.assertIn("não é um zip", self.send(b"nada"))
        self.assertIn("falta kailleraclient.dll", self.send(package_zip("broadcaster/retroarch.exe")))
        self.assertIn("O nome do zip precisa ser", self.send(filename="broadcaster.zip"))
        self.assertIn("O nome do zip precisa ser", self.send(filename="WE-Camp-Broadcaster-a b.zip"))
        upload.assert_not_called()
        self.assertEqual(self.tmp_files(), [])

    @mock.patch("app.broadcaster_package.upload_file")
    @mock.patch("app.broadcaster_package.list_item_files", return_value={})
    def test_unverified_upload_keeps_the_last_version(self, listing, upload):
        upload.return_value = "u"
        self.send(filename="WE-Camp-Broadcaster-0.4.zip")
        self.assertEqual(upload.call_args_list[0].kwargs["remote_name"], "broadcaster/WE-Camp-Broadcaster-0.4.zip")
        # O archive.org não listou com o MD5 (prazo 0): erro, e a "última versão" não muda.
        self.assertEqual(self.setting("broadcast_package_upload")["state"], "error")
        self.assertEqual(self.setting("broadcast_package"), {})
        self.assertIn("Último envio (0.4)", self.admin().get("/admin/transmissoes").get_data(as_text=True))

    @mock.patch("app.broadcaster_package.list_item_files", return_value={})
    def test_archive_error_is_shown(self, listing):
        from app.archive_org import ArchiveOrgError
        with mock.patch("app.broadcaster_package.upload_file", side_effect=ArchiveOrgError("archive.org retornou 503")):
            self.send()
        self.assertEqual(self.admin().get("/admin/transmissoes/pacote/status").get_json(),
                         {"state": "error", "error": "archive.org retornou 503"})
        self.assertEqual(self.tmp_files(), [])

    @mock.patch("app.broadcaster_package.upload_file")
    @mock.patch("app.broadcaster_package.list_item_files", return_value={})
    def test_jenkins_version_waiting_for_archive_org(self, listing, upload):
        """A versão da Jenkins ainda no servidor: a página avisa e o envio à mão espera."""
        state = Path(self.app.instance_path) / "broadcaster-envio.json"
        state.write_text(json.dumps({"versao": "2026.12.30", "desde": "2026-12-30T01:00:00+00:00",
                                     "erro": "archive.org retornou 503"}), encoding="utf-8")
        self.addCleanup(state.unlink, missing_ok=True)
        html = self.admin().get("/admin/transmissoes").get_data(as_text=True)
        self.assertIn("A versão 2026.12.30 já está neste servidor", html)
        self.assertIn("archive.org retornou 503", html)
        self.assertNotIn('action="/admin/transmissoes/pacote"', html)
        self.assertIn("A versão 2026.12.30 da Jenkins ainda está indo", self.send())
        upload.assert_not_called()
        state.unlink()
        self.assertIn('action="/admin/transmissoes/pacote"',
                      self.admin().get("/admin/transmissoes").get_data(as_text=True))

    def test_not_configured(self):
        self.app.config.update(IA_ACCESS_KEY="", IA_SECRET_KEY="")
        self.assertIn("chaves do archive.org não estão configuradas", self.send())
        self.assertIn("(não configurado)", self.admin().get("/admin/transmissoes").get_data(as_text=True))

    def test_requires_login(self):
        client = self.app.test_client()
        self.assertEqual(client.get("/admin/transmissoes/pacote/status").status_code, 302)
        self.assertEqual(client.post("/admin/transmissoes/pacote").status_code, 302)


if __name__ == "__main__":
    unittest.main()
