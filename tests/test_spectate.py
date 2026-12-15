import struct
import tempfile
import unittest
from pathlib import Path

from app import create_app
from app.db import get_db


def build_header(app_name=b"n64emu", game_name=b"Winning Eleven 2002", playerno=1, numplayers=2):
    header = bytearray(400)
    header[0:4] = b"KRC1"
    header[4:4 + len(app_name)] = app_name
    header[132:132 + len(game_name)] = game_name
    header[260:264] = struct.pack("<i", 1234567890)
    header[264:268] = struct.pack("<i", playerno)
    header[268:272] = struct.pack("<i", numplayers)
    names = b"host\x00\x00guest\x00"
    header[272:272 + len(names)] = names
    return bytes(header)


def frame_record(payload=b"\x01\x02"):
    return b"\x12" + struct.pack("<h", len(payload)) + payload


class SpectateIngestTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.live_dir = root / "live"
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test",
            "DATABASE": str(root / "arena17.db"),
            "DOWNLOADS_DIR": str(root / "downloads"),
            "UPLOAD_TMP_DIR": str(root / "tmp"),
            "LIVE_DIR": str(self.live_dir),
            "SPECTATE_API_KEY": "",
        })
        with self.app.app_context():
            from app.db import init_db
            init_db()
        self.client = self.app.test_client()

    def tearDown(self):
        self.temp.cleanup()

    def test_full_session_writes_finished_krec_and_db_row(self):
        first_body = build_header() + frame_record()
        r1 = self.client.post(
            "/spectate/ingest",
            data=first_body,
            headers={"X-Session-Id": "111-222", "X-Sequence": "0"},
            content_type="application/octet-stream",
        )
        self.assertEqual(r1.status_code, 204)
        self.assertTrue((self.live_dir / "111-222.krec.part").exists())

        second_body = frame_record(b"\x03\x04")
        r2 = self.client.post(
            "/spectate/ingest",
            data=second_body,
            headers={"X-Session-Id": "111-222", "X-Sequence": "1", "X-Session-End": "true"},
            content_type="application/octet-stream",
        )
        self.assertEqual(r2.status_code, 204)

        final_path = self.live_dir / "111-222.krec"
        self.assertTrue(final_path.exists())
        self.assertFalse((self.live_dir / "111-222.krec.part").exists())
        self.assertEqual(final_path.read_bytes(), first_body + second_body)

        with self.app.app_context():
            row = get_db().execute("SELECT * FROM live_sessions WHERE session_id = ?", ("111-222",)).fetchone()
        self.assertEqual(row["status"], "finished")
        self.assertEqual(row["game_name"], "Winning Eleven 2002")
        self.assertEqual(row["bytes_received"], len(first_body) + len(second_body))

    def test_old_states_are_pruned_by_the_ingest_at_most_hourly(self):
        import os
        import time
        from app import spectate
        states = self.live_dir / "live_states"
        states.mkdir(parents=True)
        day_ago = time.time() - 25 * 3600
        week_ago = time.time() - 8 * 24 * 3600
        # O do começo de um card fica 7 dias (spectate.CHECKPOINT_KEEP: a reprise do card começa por
        # ele); o do "Ir ao vivo!" e o .part de um envio parado, 1 dia.
        names = {"old-golive": "1-1.state", "old-part": "1-1.c900.state.part",
                 "week-card": "1-1.c3450.state",
                 "week-packed": "1-1.c3450.state.n02z",  # a cópia compactada (app/state_pack.py)
                 "new-golive": "2-2.state", "new-card": "2-2.c41070.state",
                 "day-card": "3-3.c900.state", "day-packed": "3-3.c900.state.n02z"}
        for key, name in names.items():
            (states / name).write_bytes(b"x")
            stamp = {"old": day_ago, "week": week_ago, "day": day_ago}.get(key.split("-")[0])
            if stamp:
                os.utime(states / name, (stamp, stamp))
        spectate._last_prune = 0.0
        reply = self.client.post("/spectate/ingest", data=build_header() + frame_record(),
                                 headers={"X-Session-Id": "111-222", "X-Sequence": "0"},
                                 content_type="application/octet-stream")
        self.assertEqual(reply.status_code, 204)
        self.assertEqual(sorted(p.name for p in states.iterdir()),
                         sorted([names["new-golive"], names["new-card"], names["day-card"], names["day-packed"]]))
        # De novo dentro da hora: não varre a pasta outra vez.
        (states / "3-3.state").write_bytes(b"x")
        os.utime(states / "3-3.state", (day_ago, day_ago))
        self.client.post("/spectate/ingest", data=frame_record(), headers={"X-Session-Id": "111-222", "X-Sequence": "1"},
                         content_type="application/octet-stream")
        self.assertTrue((states / "3-3.state").exists())
        with self.app.app_context():
            self.assertEqual(spectate.prune_live_states(force=True), 1)

    def test_rejects_bad_session_id(self):
        response = self.client.post(
            "/spectate/ingest",
            data=b"x",
            headers={"X-Session-Id": "not valid!", "X-Sequence": "0"},
        )
        self.assertEqual(response.status_code, 400)

    def test_rejects_missing_sequence(self):
        response = self.client.post(
            "/spectate/ingest",
            data=b"x",
            headers={"X-Session-Id": "111-222"},
        )
        self.assertEqual(response.status_code, 400)

    def test_requires_api_key_when_configured(self):
        self.app.config["SPECTATE_API_KEY"] = "s3cret"
        no_key = self.client.post(
            "/spectate/ingest",
            data=build_header(),
            headers={"X-Session-Id": "111-222", "X-Sequence": "0"},
        )
        self.assertEqual(no_key.status_code, 401)

        with_key = self.client.post(
            "/spectate/ingest",
            data=build_header(),
            headers={"X-Session-Id": "111-222", "X-Sequence": "0", "X-Api-Key": "s3cret"},
        )
        self.assertEqual(with_key.status_code, 204)


class SpectateIngestSequenceTest(SpectateIngestTest):
    """The host resends a batch until it gets a 2xx (n02_stream.cpp), so the
    same X-Sequence can arrive more than once - and an older DLL could skip
    one (a 502 it never noticed). Inherits the setUp and the basic tests."""

    def _post(self, sequence, body, end=False, client=None):
        headers = {"X-Session-Id": "111-222", "X-Sequence": str(sequence)}
        if end:
            headers["X-Session-End"] = "true"
        return (client or self.client).post("/spectate/ingest", data=body, headers=headers,
                                             content_type="application/octet-stream")

    def _row(self):
        with self.app.app_context():
            return get_db().execute("SELECT * FROM live_sessions WHERE session_id = ?", ("111-222",)).fetchone()

    def _part(self):
        return (self.live_dir / "111-222.krec.part").read_bytes()

    def test_resent_batch_is_written_once(self):
        first = build_header() + frame_record()
        second = frame_record(b"\x03\x04")
        self.assertEqual(self._post(0, first).status_code, 204)
        self.assertEqual(self._post(1, second).status_code, 204)
        again = self._post(1, second)  # its reply got lost - the host sends it again
        self.assertEqual(again.status_code, 204)
        self.assertEqual(again.headers.get("X-Duplicate"), "1")
        self.assertEqual(self._post(2, frame_record(b"\x05\x06")).status_code, 204)

        self.assertEqual(self._part(), first + second + frame_record(b"\x05\x06"))
        row = self._row()
        self.assertEqual(row["bytes_received"], len(self._part()))
        self.assertEqual(row["last_sequence"], 2)
        self.assertEqual(row["lost_batches"], 0)

    def test_late_duplicate_of_first_batch_does_not_truncate(self):
        first = build_header() + frame_record()
        self._post(0, first)
        self._post(1, frame_record(b"\x03\x04"))
        self.assertEqual(self._post(0, first).headers.get("X-Duplicate"), "1")
        self.assertEqual(self._part(), first + frame_record(b"\x03\x04"))

    def test_resent_final_batch_keeps_the_finished_replay(self):
        first = build_header() + frame_record()
        last = frame_record(b"\x03\x04")
        self._post(0, first)
        self._post(1, last, end=True)
        self.assertEqual(self._post(1, last, end=True).status_code, 204)
        self.assertEqual((self.live_dir / "111-222.krec").read_bytes(), first + last)
        self.assertFalse((self.live_dir / "111-222.krec.part").exists())
        self.assertEqual(self._row()["status"], "finished")

    def test_skipped_sequence_is_counted_and_data_kept(self):
        first = build_header() + frame_record()
        self._post(0, first)
        self._post(1, frame_record(b"\x03\x04"))
        with self.assertLogs(self.app.logger, level="WARNING") as logs:
            self._post(4, frame_record(b"\x09\x09"))  # 2 and 3 never arrived
        self.assertIn("2 lote(s) perdido(s)", logs.output[0])
        row = self._row()
        self.assertEqual(row["lost_batches"], 2)
        self.assertEqual(row["last_sequence"], 4)
        self.assertEqual(self._part(), first + frame_record(b"\x03\x04") + frame_record(b"\x09\x09"))

    def test_session_from_before_the_sequence_column_is_not_a_gap(self):
        first = build_header() + frame_record()
        self._post(0, first)
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE live_sessions SET last_sequence = -1 WHERE session_id = '111-222'")
            db.commit()
        self._post(37, frame_record(b"\x03\x04"))
        row = self._row()
        self.assertEqual(row["lost_batches"], 0)
        self.assertEqual(row["last_sequence"], 37)

    def test_bytes_past_bytes_received_are_overwritten(self):
        """A batch written to disk whose commit then failed leaves bytes past
        bytes_received; its resend must land on top of them, not after."""
        first = build_header() + frame_record()
        self._post(0, first)
        with (self.live_dir / "111-222.krec.part").open("ab") as f:
            f.write(b"\x12\x02\x00\xAA")  # the failed attempt's (partial) bytes
        self._post(1, frame_record(b"\x03\x04"))
        self.assertEqual(self._part(), first + frame_record(b"\x03\x04"))
        self.assertEqual(self._row()["bytes_received"], len(self._part()))

    def test_same_batch_on_two_threads_at_once_is_written_once(self):
        import threading
        first = build_header() + frame_record()
        self._post(0, first)
        body = frame_record(b"\x07" * 400)
        barrier = threading.Barrier(2)
        codes = []

        def send():
            client = self.app.test_client()
            barrier.wait()
            codes.append(self._post(1, body, client=client).status_code)

        threads = [threading.Thread(target=send) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(codes, [204, 204])
        self.assertEqual(self._part(), first + body)
        self.assertEqual(self._row()["bytes_received"], len(first + body))


class SpectateWatchTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.live_dir = root / "live"
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test",
            "DATABASE": str(root / "arena17.db"),
            "DOWNLOADS_DIR": str(root / "downloads"),
            "UPLOAD_TMP_DIR": str(root / "tmp"),
            "LIVE_DIR": str(self.live_dir),
            "SPECTATE_API_KEY": "",
        })
        with self.app.app_context():
            from app.db import init_db
            init_db()
        self.client = self.app.test_client()

    def tearDown(self):
        self.temp.cleanup()

    def _ingest(self, session_id, body, sequence=0, end=False, api_key=None, owner=None):
        headers = {"X-Session-Id": session_id, "X-Sequence": str(sequence)}
        if end:
            headers["X-Session-End"] = "true"
        if api_key:
            headers["X-Api-Key"] = api_key
        if owner:
            headers["X-Owner-Name"] = owner
        return self.client.post("/spectate/ingest", data=body, headers=headers, content_type="application/octet-stream")

    def test_lookup_finds_live_session_by_room_name(self):
        self._ingest("111-222", build_header(game_name=b"Sala do Fulano"))

        found = self.client.get("/spectate/lookup?room=Sala+do+Fulano")
        self.assertEqual(found.status_code, 200)
        data = found.get_json()
        self.assertEqual(data["session_id"], "111-222")
        self.assertEqual(data["status"], "live")

        missing = self.client.get("/spectate/lookup?room=Sala+Inexistente")
        self.assertEqual(missing.status_code, 404)

    def test_lookup_prefers_live_over_finished_for_same_room_name(self):
        self._ingest("old-session", build_header(game_name=b"Sala Reused"), sequence=0, end=True)
        self._ingest("new-session", build_header(game_name=b"Sala Reused"))

        found = self.client.get("/spectate/lookup?room=Sala+Reused")
        self.assertEqual(found.get_json()["session_id"], "new-session")

    def test_lookup_with_owner_disambiguates_same_room_name(self):
        # Two different hosts both named their room "We2002.bin" at the same
        # time - without `owner`, lookup can only guess (most recent live);
        # with it, it must resolve to the exact host the spectator picked.
        self._ingest("session-a", build_header(game_name=b"We2002.bin"), owner="HostA")
        self._ingest("session-b", build_header(game_name=b"We2002.bin"), owner="HostB")

        found_a = self.client.get("/spectate/lookup?room=We2002.bin&owner=HostA")
        self.assertEqual(found_a.get_json()["session_id"], "session-a")

        found_b = self.client.get("/spectate/lookup?room=We2002.bin&owner=HostB")
        self.assertEqual(found_b.get_json()["session_id"], "session-b")

        missing_owner = self.client.get("/spectate/lookup?room=We2002.bin&owner=HostC")
        self.assertEqual(missing_owner.status_code, 404)

    def test_lookup_matches_accented_owner_and_room_sent_by_the_dll(self):
        # The DLL speaks the Windows code page: the host sends X-Owner-Name
        # (and the room, inside the KRC1 header) as raw cp1252 bytes, and the
        # spectator percent-encodes the lobby's owner/room byte by byte - so
        # "é" arrives as %E9, which isn't valid UTF-8. Seen live 2026-09-28:
        # owner "pelé x jeff bezos" -> "No live stream found for room".
        self._ingest("session-accent", build_header(game_name="Pelé WE2002.bin".encode("cp1252")), owner="pelé x jeff bezos")

        dll_style = self.client.get("/spectate/lookup?room=Pel%E9%20WE2002.bin&owner=pel%E9%20x%20jeff%20bezos")
        self.assertEqual(dll_style.status_code, 200)
        self.assertEqual(dll_style.get_json()["session_id"], "session-accent")

        utf8_style = self.client.get("/spectate/lookup?room=Pel%C3%A9%20WE2002.bin&owner=pel%C3%A9%20x%20jeff%20bezos")
        self.assertEqual(utf8_style.status_code, 200)
        self.assertEqual(utf8_style.get_json()["session_id"], "session-accent")

    def test_stream_returns_bytes_from_offset_and_status_headers(self):
        first_body = build_header() + frame_record()
        self._ingest("111-222", first_body)

        r1 = self.client.get("/spectate/stream/111-222?offset=0")
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.data, first_body)
        self.assertEqual(r1.headers["X-Status"], "live")
        self.assertEqual(r1.headers["X-Next-Offset"], str(len(first_body)))

        second_body = frame_record(b"\x03\x04")
        self._ingest("111-222", second_body, sequence=1, end=True)

        r2 = self.client.get(f"/spectate/stream/111-222?offset={len(first_body)}")
        self.assertEqual(r2.data, second_body)
        self.assertEqual(r2.headers["X-Status"], "finished")

        r3 = self.client.get(f"/spectate/stream/111-222?offset={len(first_body) + len(second_body)}")
        self.assertEqual(r3.data, b"")
        self.assertEqual(r3.headers["X-Status"], "finished")

    def test_stream_never_reads_past_committed_bytes_received(self):
        """Guards against the race this clamp was added for: a concurrent
        ingest() append can grow the file on disk before its bytes_received
        UPDATE commits, so stream() must never serve bytes past the DB's
        count even if the file itself is already longer (a torn/in-flight
        write parked at the tail otherwise desyncs the spectator's parser)."""
        first_body = build_header() + frame_record()
        self._ingest("111-222", first_body)

        # Simulate a write that landed on disk but hasn't updated
        # bytes_received yet (the in-flight window this bug lived in).
        stray_bytes = frame_record(b"\x99\x99")
        with (self.live_dir / "111-222.krec.part").open("ab") as f:
            f.write(stray_bytes)

        response = self.client.get(f"/spectate/stream/111-222?offset={len(first_body)}")
        self.assertEqual(response.data, b"")
        self.assertEqual(response.headers["X-Next-Offset"], str(len(first_body)))

        # Once bytes_received actually catches up (the write's own ingest()
        # call finishing and committing its UPDATE), the same bytes become
        # servable - update it directly here rather than re-ingesting
        # stray_bytes, which would append it to the file a second time.
        with self.app.app_context():
            db = get_db()
            db.execute(
                "UPDATE live_sessions SET bytes_received = bytes_received + ? WHERE session_id = ?",
                (len(stray_bytes), "111-222"),
            )
            db.commit()
        response2 = self.client.get(f"/spectate/stream/111-222?offset={len(first_body)}")
        self.assertEqual(response2.data, stray_bytes)

    def test_stream_unknown_session_is_404(self):
        response = self.client.get("/spectate/stream/does-not-exist?offset=0")
        self.assertEqual(response.status_code, 404)

    def test_lookup_and_stream_require_api_key_when_configured(self):
        self.app.config["SPECTATE_API_KEY"] = "s3cret"
        self._ingest("111-222", build_header(game_name=b"Sala Protegida"), api_key="s3cret")

        self.assertEqual(self.client.get("/spectate/lookup?room=Sala+Protegida").status_code, 401)
        self.assertEqual(
            self.client.get("/spectate/lookup?room=Sala+Protegida", headers={"X-Api-Key": "s3cret"}).status_code, 200
        )
        self.assertEqual(self.client.get("/spectate/stream/111-222?offset=0").status_code, 401)
        self.assertEqual(
            self.client.get("/spectate/stream/111-222?offset=0", headers={"X-Api-Key": "s3cret"}).status_code, 200
        )


if __name__ == "__main__":
    unittest.main()
