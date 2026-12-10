import hashlib
import json
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from tests.test_replays import build_header, frame_record

from app import create_app, replay_backup
from app.archive_org import ArchiveOrgError, meta_header_value
from app.db import get_db, get_setting, init_db, set_setting
from app.timeutil import LOCAL_TZ


class FakeArchive:
    """archive.org de mentira: guarda o que foi enviado (nome -> md5) e o
    conteúdo de cada .zip no momento do envio (ele é apagado depois)."""

    def __init__(self, listed_after_upload=True, fail=None):
        self.files = {}
        self.uploads = []
        self.listed_after_upload = listed_after_upload
        self.fail = fail
        self.unlisted = {}

    def upload_file(self, identifier, file_path, access_key, secret_key, remote_name=None,
                    content_type="application/octet-stream", item_metadata=None, progress=None):
        if self.fail:
            raise self.fail
        data = Path(file_path).read_bytes()
        with zipfile.ZipFile(file_path) as zf:
            names = zf.namelist()
            index = json.loads(zf.read("replays.json")) if "replays.json" in names else None
        self.uploads.append({"identifier": identifier, "name": remote_name, "metadata": item_metadata,
                             "content_type": content_type, "zip_names": names, "index": index})
        md5 = hashlib.md5(data).hexdigest()
        if self.listed_after_upload:
            self.files[remote_name] = {"md5": md5, "size": len(data)}
        else:
            self.unlisted[remote_name] = {"md5": md5, "size": len(data)}
        if progress:
            progress(len(data), len(data))
        return f"https://archive.org/download/{identifier}/{remote_name}"

    def publish(self):
        """A fila do archive.org terminou: o que foi enviado passa a aparecer na lista."""
        self.files.update(self.unlisted)
        self.unlisted = {}

    def list_item_files(self, identifier):
        return dict(self.files)


def local_moment(day, hour, month=12, year=2026):
    return datetime(year, month, day, hour, 0, tzinfo=LOCAL_TZ).astimezone(timezone.utc)


class AdminReplaysTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.live_dir = root / "live"
        self.backups_dir = root / "replay-backups"
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test",
            "DATABASE": str(root / "arena17.db"),
            "DOWNLOADS_DIR": str(root / "downloads"),
            "UPLOAD_TMP_DIR": str(root / "tmp"),
            "LIVE_DIR": str(self.live_dir),
            "REPLAY_BACKUPS_DIR": str(self.backups_dir),
            "SPECTATE_API_KEY": "",
            "SERVE_DOWNLOADS_LOCALLY": True,
            "IA_ACCESS_KEY": "",
            "IA_SECRET_KEY": "",
            "ARCHIVE_VERIFY_TIMEOUT": 0,
            "ARCHIVE_VERIFY_INTERVAL": 0,
        })
        with self.app.app_context():
            init_db()
        self.client = self.app.test_client()

    def tearDown(self):
        self.temp.cleanup()

    def _login(self):
        with self.client.session_transaction() as session:
            session["user_id"] = 1
            session["csrf_token"] = "test-csrf-token"

    def _with_keys(self):
        self.app.config.update(IA_ACCESS_KEY="access", IA_SECRET_KEY="secret")

    def _finish_session(self, session_id, started_ago_days=0, started_ago_seconds=400):
        self.client.post(
            "/spectate/ingest",
            data=build_header(),
            headers={"X-Session-Id": session_id, "X-Sequence": "0"},
            content_type="application/octet-stream",
        )
        with self.app.app_context():
            started_at = (
                datetime.now(timezone.utc) - timedelta(days=started_ago_days, seconds=started_ago_seconds)
            ).replace(microsecond=0).isoformat()
            get_db().execute("UPDATE live_sessions SET started_at = ? WHERE session_id = ?", (started_at, session_id))
            get_db().commit()
        self.client.post(
            "/spectate/ingest",
            data=frame_record(),
            headers={"X-Session-Id": session_id, "X-Sequence": "1", "X-Session-End": "true"},
            content_type="application/octet-stream",
        )

    def _session_ids(self):
        with self.app.app_context():
            return {r["session_id"] for r in get_db().execute("SELECT session_id FROM live_sessions").fetchall()}

    def _setting(self, key):
        with self.app.app_context():
            return get_setting(key)

    def _status(self):
        return json.loads(self._setting(replay_backup.SETTING_STATUS) or "{}")

    def _run(self, fake, now_local=None):
        """Uma execução com o archive.org falso; now_local fixa o "agora" (hora de São Paulo)."""
        real_local = replay_backup._local
        clock = (lambda moment=None: real_local(moment) if moment else now_local) if now_local else real_local
        with mock.patch.object(replay_backup, "upload_file", fake.upload_file), \
                mock.patch.object(replay_backup, "list_item_files", fake.list_item_files), \
                mock.patch.object(replay_backup, "_local", clock):
            return replay_backup.run(self.app, "manual")

    # -- lista, edição, exclusão ------------------------------------------------

    def test_replays_list_requires_login(self):
        response = self.client.get("/admin/replays")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login", response.headers["Location"])

    def test_replays_list_shows_backup_panel(self):
        self._finish_session("111-222", started_ago_days=90)
        self._finish_session("recent-1", started_ago_days=1)
        self._login()
        response = self.client.get("/admin/replays")
        self.assertEqual(response.status_code, 200)
        html = response.data.decode("utf-8")
        self.assertIn("host, guest", html)
        self.assertIn("Backup automático no archive.org", html)
        self.assertIn("1 replay(s) com mais de 60 dias", html)
        self.assertIn("chaves do archive.org não estão configuradas", html.lower())
        self.assertNotIn("Gerar backup", html)

    def test_replays_list_renders_with_no_replays(self):
        self._login()
        response = self.client.get("/admin/replays")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Nenhum replay finalizado ainda".encode("utf-8"), response.data)

    def test_edit_form_renders(self):
        self._finish_session("111-222")
        self._login()
        response = self.client.get("/admin/replays/111-222/edit")
        self.assertEqual(response.status_code, 200)
        self.assertIn("host, guest".encode("utf-8"), response.data)

    def test_edit_replaces_player_names(self):
        self._finish_session("111-222")
        self._login()

        response = self.client.post(
            "/admin/replays/111-222/edit",
            data={"csrf_token": "test-csrf-token", "player_names": "Novo Nome, Outro Nome"},
        )
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            row = get_db().execute("SELECT player_names FROM live_sessions WHERE session_id=?", ("111-222",)).fetchone()
        self.assertEqual(row["player_names"], "Novo Nome, Outro Nome")

    def test_bulk_delete_removes_a_single_selected_replay(self):
        self._finish_session("333-444")
        self._login()
        self.assertTrue((self.live_dir / "333-444.krec").exists())

        response = self.client.post(
            "/admin/replays/bulk-delete",
            data={"csrf_token": "test-csrf-token", "session_ids": ["333-444"]},
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse((self.live_dir / "333-444.krec").exists())
        self.assertEqual(self._session_ids(), set())

    def test_bulk_delete_removes_multiple_selected_replays(self):
        self._finish_session("333-444")
        self._finish_session("555-666")
        self._finish_session("777-888")
        self._login()

        response = self.client.post(
            "/admin/replays/bulk-delete",
            data={"csrf_token": "test-csrf-token", "session_ids": ["333-444", "555-666"]},
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse((self.live_dir / "333-444.krec").exists())
        self.assertFalse((self.live_dir / "555-666.krec").exists())
        self.assertTrue((self.live_dir / "777-888.krec").exists())
        self.assertEqual(self._session_ids(), {"777-888"})

    def test_bulk_delete_without_any_selection_does_nothing(self):
        self._finish_session("555-666")
        self._login()

        self.client.post("/admin/replays/bulk-delete", data={"csrf_token": "test-csrf-token"})
        self.assertTrue((self.live_dir / "555-666.krec").exists())
        self.assertEqual(self._session_ids(), {"555-666"})

    def test_admin_download_works_for_short_replays_unlike_public_route(self):
        # started_ago_days pushes started_at back, but ended_at is always
        # "real now" (see _finish_session) - so duration_seconds naturally
        # comes out large. Force it short explicitly to isolate what this
        # test actually checks: the admin route ignoring the 5-minute
        # public minimum, independent of how old the replay is.
        self._finish_session("short-1", started_ago_days=90)
        with self.app.app_context():
            get_db().execute("UPDATE live_sessions SET duration_seconds=10 WHERE session_id=?", ("short-1",))
            get_db().commit()
        self._login()

        public = self.client.get("/replays/short-1/download")
        self.assertEqual(public.status_code, 404)

        with self.client.get("/admin/replays/short-1/download") as admin_download:
            self.assertEqual(admin_download.status_code, 200)
            admin_download.get_data()

    # -- backup automático -------------------------------------------------------

    def test_backup_uploads_confirms_and_removes_only_old_replays(self):
        self._finish_session("old-1", started_ago_days=90)
        self._finish_session("old-2", started_ago_days=80)
        self._finish_session("recent-1", started_ago_days=5)
        self._with_keys()
        fake = FakeArchive()

        self.assertEqual(self._run(fake), "ok")

        self.assertEqual(len(fake.uploads), 1)
        upload = fake.uploads[0]
        self.assertEqual(upload["identifier"], "wecamp-replays")
        self.assertRegex(upload["name"], r"^\d{4}-\d{2}-\d{2}_a_\d{4}-\d{2}-\d{2}\.zip$")
        self.assertEqual(upload["content_type"], "application/zip")
        # Item novo: o primeiro envio leva os dados do item.
        self.assertEqual(upload["metadata"]["collection"], "opensource_media")
        self.assertEqual(upload["metadata"]["title"], replay_backup.ITEM_TITLE)
        self.assertEqual(sorted(upload["zip_names"]), ["old-1.krec", "old-2.krec", "replays.json"])
        self.assertEqual([entry["session_id"] for entry in upload["index"]], ["old-1", "old-2"])
        self.assertEqual(upload["index"][0]["player_names"], "host, guest")
        self.assertTrue(upload["index"][0]["no_zip"])

        # Confirmado (mesmo MD5): os antigos e o .zip saem do servidor, o recente fica.
        self.assertEqual(self._session_ids(), {"recent-1"})
        self.assertFalse((self.live_dir / "old-1.krec").exists())
        self.assertTrue((self.live_dir / "recent-1.krec").exists())
        self.assertEqual([p.name for p in self.backups_dir.iterdir() if p.name != ".backup.lock"], [])

        status = self._status()
        self.assertEqual(status["state"], "ok")
        self.assertIn("2 replay(s)", status["message"])
        history = json.loads(self._setting(replay_backup.SETTING_HISTORY))
        self.assertEqual(history[0]["name"], upload["name"])
        self.assertEqual(history[0]["replays"], 2)
        self.assertEqual(history[0]["url"], f"https://archive.org/download/wecamp-replays/{upload['name']}")

    def test_second_backup_goes_into_the_existing_item_without_touching_its_metadata(self):
        self._finish_session("old-1", started_ago_days=90)
        self._with_keys()
        fake = FakeArchive()
        fake.files["2026-01-01_a_2026-01-31.zip"] = {"md5": "x", "size": 1}

        self.assertEqual(self._run(fake), "ok")
        self.assertIsNone(fake.uploads[0]["metadata"])

    def test_backup_marks_the_month_done_only_from_day_10(self):
        self._with_keys()
        early = datetime(2026, 12, 5, 12, 0, tzinfo=LOCAL_TZ)
        self.assertEqual(self._run(FakeArchive(), now_local=early), "nothing")
        self.assertIsNone(self._setting(replay_backup.SETTING_DONE))

        tenth = datetime(2026, 12, 10, 12, 0, tzinfo=LOCAL_TZ)
        self.assertEqual(self._run(FakeArchive(), now_local=tenth), "nothing")
        self.assertEqual(self._setting(replay_backup.SETTING_DONE), "2026-12")

    def test_upload_failure_deletes_nothing_and_retries_later(self):
        self._finish_session("old-1", started_ago_days=90)
        self._with_keys()
        fake = FakeArchive(fail=ArchiveOrgError("archive.org retornou 500: erro"))

        self.assertEqual(self._run(fake), "error")

        self.assertEqual(self._session_ids(), {"old-1"})
        self.assertTrue((self.live_dir / "old-1.krec").exists())
        self.assertEqual(len(list(self.backups_dir.glob("*.zip"))), 1)
        self.assertEqual(len(list(self.backups_dir.glob("*.json"))), 1)
        status = self._status()
        self.assertEqual(status["state"], "error")
        self.assertIn("500", status["message"])
        self.assertIsNone(self._setting(replay_backup.SETTING_DONE))

        finished = datetime.fromisoformat(status["finished_at"])
        with self.app.app_context(), mock.patch.object(replay_backup, "_local", lambda moment=None: local_moment(15, 12)):
            self.assertFalse(replay_backup.due(finished + timedelta(hours=1)))
            self.assertTrue(replay_backup.due(finished + replay_backup.RETRY))

        # Na nova tentativa o mesmo .zip (não um segundo) é enviado.
        fake.fail = None
        self.assertEqual(self._run(fake), "ok")
        self.assertEqual(len(fake.uploads), 1)
        self.assertEqual(self._session_ids(), set())

    def test_slow_archive_waits_and_next_run_confirms_without_resending(self):
        self._finish_session("old-1", started_ago_days=90)
        self._with_keys()
        fake = FakeArchive(listed_after_upload=False)

        self.assertEqual(self._run(fake), "waiting")
        self.assertEqual(len(fake.uploads), 1)
        self.assertEqual(self._session_ids(), {"old-1"})
        manifest = json.loads(next(self.backups_dir.glob("*.json")).read_text())
        self.assertTrue(manifest["uploaded_at"])

        # Ainda fora da lista: não envia de novo (RESEND_AFTER), só confere.
        self.assertEqual(self._run(fake), "waiting")
        self.assertEqual(len(fake.uploads), 1)

        fake.publish()
        self.assertEqual(self._run(fake), "ok")
        self.assertEqual(len(fake.uploads), 1)
        self.assertEqual(self._session_ids(), set())

    def test_name_taken_on_archive_with_other_content_gets_a_suffix(self):
        self._finish_session("old-1", started_ago_days=90)
        self._with_keys()
        with self.app.app_context():
            label = replay_backup.format_local(replay_backup.stale_replays(get_db())[0]["started_at"], "%Y-%m-%d")
        fake = FakeArchive()
        fake.files[f"{label}_a_{label}.zip"] = {"md5": "outro-conteudo", "size": 1}

        self.assertEqual(self._run(fake), "ok")
        self.assertEqual(fake.uploads[0]["name"], f"{label}_a_{label}-2.zip")

    def test_legacy_manual_backup_is_rebuilt_with_the_index(self):
        self._finish_session("old-1", started_ago_days=90)
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        legacy = "2026-09-20_a_2026-10-10"
        with zipfile.ZipFile(self.backups_dir / f"{legacy}.zip", "w") as zf:
            zf.writestr("old-1.krec", b"x")
        (self.backups_dir / f"{legacy}.json").write_text(json.dumps({
            "label": legacy, "created_at": "2026-12-10T13:12:00+00:00", "session_ids": ["old-1"],
            "stored_names": ["old-1.krec"], "deleted_from_server": False}))
        self._with_keys()
        fake = FakeArchive()

        self.assertEqual(self._run(fake), "ok")
        self.assertEqual(len(fake.uploads), 1)
        self.assertNotEqual(fake.uploads[0]["name"], f"{legacy}.zip")
        self.assertIn("replays.json", fake.uploads[0]["zip_names"])
        self.assertFalse((self.backups_dir / f"{legacy}.zip").exists())
        self.assertEqual(self._session_ids(), set())

    def test_backup_already_removed_from_server_is_still_sent(self):
        """Manifesto da rotina antiga com os replays já excluídos: o .zip é a
        única cópia - vai como está, e só sai daqui depois de confirmado."""
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        label = "2026-08-01_a_2026-08-31"
        with zipfile.ZipFile(self.backups_dir / f"{label}.zip", "w") as zf:
            zf.writestr("gone-1.krec", b"x")
        (self.backups_dir / f"{label}.json").write_text(json.dumps({
            "label": label, "created_at": "2026-10-01T00:00:00+00:00", "session_ids": ["gone-1"],
            "stored_names": ["gone-1.krec"], "deleted_from_server": True}))
        self._with_keys()
        fake = FakeArchive()

        self.assertEqual(self._run(fake), "ok")
        self.assertEqual(fake.uploads[0]["name"], f"{label}.zip")
        self.assertFalse((self.backups_dir / f"{label}.zip").exists())

    def test_nothing_old_means_nothing_sent(self):
        self._finish_session("recent-1", started_ago_days=5)
        self._with_keys()
        fake = FakeArchive()
        self.assertEqual(self._run(fake), "nothing")
        self.assertEqual(fake.uploads, [])
        self.assertEqual(self._session_ids(), {"recent-1"})

    def test_only_one_run_at_a_time(self):
        self._finish_session("old-1", started_ago_days=90)
        self._with_keys()
        with self.app.app_context():
            held = replay_backup._try_lock()
            try:
                self.assertTrue(replay_backup.is_running())
                self.assertIsNone(self._run(FakeArchive()))
            finally:
                replay_backup._unlock(held)
            self.assertFalse(replay_backup.is_running())
        self.assertEqual(self._session_ids(), {"old-1"})

    def test_due_from_day_10_at_4h_once_per_month(self):
        with self.app.app_context():
            self.assertFalse(replay_backup.due(local_moment(9, 23)))
            self.assertFalse(replay_backup.due(local_moment(10, 3)))
            self.assertTrue(replay_backup.due(local_moment(10, 4)))
            self.assertTrue(replay_backup.due(local_moment(25, 12)))
            set_setting(replay_backup.SETTING_DONE, "2026-12")
            self.assertFalse(replay_backup.due(local_moment(25, 12)))
            self.assertFalse(replay_backup.due(local_moment(9, 12, month=1, year=2027)))
            self.assertTrue(replay_backup.due(local_moment(10, 4, month=1, year=2027)))
            self.assertEqual(replay_backup.next_check_text(local_moment(25, 12)), "10/01/2027 a partir das 4h")

    def test_run_now_button(self):
        self._finish_session("old-1", started_ago_days=90)
        self._login()
        response = self.client.post("/admin/replays/backup/run", data={"csrf_token": "test-csrf-token"}, follow_redirects=True)
        self.assertIn("Chaves do archive.org não configuradas", response.data.decode("utf-8"))
        self.assertEqual(self._session_ids(), {"old-1"})

        self._with_keys()
        fake = FakeArchive()
        with mock.patch.object(replay_backup, "upload_file", fake.upload_file), \
                mock.patch.object(replay_backup, "list_item_files", fake.list_item_files):
            response = self.client.post("/admin/replays/backup/run", data={"csrf_token": "test-csrf-token"}, follow_redirects=True)
        html = response.data.decode("utf-8")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Backup dos replays iniciado", html)
        self.assertIn("Backups enviados (1)", html)
        self.assertIn("manual", html)
        self.assertEqual(self._session_ids(), set())

    def test_pending_backup_can_be_downloaded_and_old_page_redirects(self):
        self._finish_session("old-1", started_ago_days=90)
        self._with_keys()
        self._run(FakeArchive(fail=ArchiveOrgError("fora do ar")))
        label = next(self.backups_dir.glob("*.json")).stem
        self._login()

        page = self.client.get("/admin/replays").data.decode("utf-8")
        self.assertIn(f"{label}.zip", page)
        self.assertIn("falhou", page)
        with self.client.get(f"/admin/replays/cleanup/{label}/download") as download:
            self.assertEqual(download.status_code, 200)
            self.assertEqual(download.mimetype, "application/zip")
            download.get_data()  # fully consume so Werkzeug releases the file handle (matters on Windows)
        old_page = self.client.get(f"/admin/replays/cleanup/{label}")
        self.assertEqual(old_page.status_code, 302)
        self.assertTrue(old_page.headers["Location"].endswith("/admin/replays"))

    def test_backup_label_path_traversal_is_rejected(self):
        self._login()
        response = self.client.get("/admin/replays/cleanup/..%2f..%2f..%2fetc%2fpasswd/download")
        self.assertIn(response.status_code, (400, 404))


class ArchiveMetaHeaderTest(unittest.TestCase):
    def test_ascii_goes_as_is(self):
        self.assertEqual(meta_header_value("WE Camp - Backups de Replays"), "WE Camp - Backups de Replays")

    def test_accents_go_uri_encoded(self):
        # Acento cru no cabeçalho = 500 do archive.org (2026-12-10).
        value = meta_header_value("Backups mensais, duração")
        self.assertEqual(value, "uri(Backups%20mensais%2C%20dura%C3%A7%C3%A3o)")
        value.encode("ascii")

    def test_line_breaks_are_flattened(self):
        self.assertEqual(meta_header_value("linha 1\nlinha 2"), "linha 1 linha 2")


if __name__ == "__main__":
    unittest.main()
