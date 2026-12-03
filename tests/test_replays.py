import lzma
import struct
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app import create_app
from app.db import get_db


def build_header(app_name=b"n64emu", game_name=b"Winning Eleven 2002", player_slots=(b"host", b"guest")):
    header = bytearray(400)
    header[0:4] = b"KRC1"
    header[4:4 + len(app_name)] = app_name
    header[132:132 + len(game_name)] = game_name
    header[260:264] = struct.pack("<i", 1234567890)
    header[264:268] = struct.pack("<i", 1)
    header[268:272] = struct.pack("<i", 2)
    for index, name in enumerate(player_slots):
        offset = 272 + index * 32
        header[offset:offset + len(name)] = name
    return bytes(header)


def frame_record(payload=b"\x01\x02"):
    return b"\x12" + struct.pack("<h", len(payload)) + payload


class ReplaysTest(unittest.TestCase):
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
            "SERVE_DOWNLOADS_LOCALLY": True,
        })
        with self.app.app_context():
            from app.db import init_db
            init_db()
        self.client = self.app.test_client()

    def tearDown(self):
        self.temp.cleanup()

    def _finish_session(self, session_id, started_ago_seconds):
        self.client.post(
            "/spectate/ingest",
            data=build_header(),
            headers={"X-Session-Id": session_id, "X-Sequence": "0"},
            content_type="application/octet-stream",
        )
        with self.app.app_context():
            started_at = (datetime.now(timezone.utc) - timedelta(seconds=started_ago_seconds)).replace(microsecond=0).isoformat()
            get_db().execute("UPDATE live_sessions SET started_at = ? WHERE session_id = ?", (started_at, session_id))
            get_db().commit()
        self.client.post(
            "/spectate/ingest",
            data=frame_record(),
            headers={"X-Session-Id": session_id, "X-Sequence": "1", "X-Session-End": "true"},
            content_type="application/octet-stream",
        )

    def test_long_session_appears_in_replay_list_with_duration(self):
        self._finish_session("111-222", started_ago_seconds=310)

        response = self.client.get("/replays/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"host, guest", response.data)
        self.assertIn(b"Winning Eleven 2002", response.data)
        self.assertIn(b"5m", response.data)

        with self.app.app_context():
            row = get_db().execute("SELECT duration_seconds FROM live_sessions WHERE session_id = ?", ("111-222",)).fetchone()
        self.assertGreaterEqual(row["duration_seconds"], 300)

    def test_short_session_is_excluded_from_list_and_download(self):
        self._finish_session("333-444", started_ago_seconds=10)

        response = self.client.get("/replays/")
        self.assertNotIn(b"333-444", response.data)

        download = self.client.get("/replays/333-444/download")
        self.assertEqual(download.status_code, 404)

    def test_download_serves_the_krec_file(self):
        self._finish_session("555-666", started_ago_seconds=400)

        download = self.client.get("/replays/555-666/download")
        self.assertEqual(download.status_code, 200)
        self.assertTrue((self.live_dir / "555-666.krec").exists())

    def test_unknown_session_download_is_404(self):
        response = self.client.get("/replays/does-not-exist/download")
        self.assertEqual(response.status_code, 404)

    def test_list_txt_returns_tsv_line_per_qualifying_replay(self):
        self._finish_session("111-222", started_ago_seconds=310)
        self._finish_session("333-444", started_ago_seconds=10)  # too short, excluded

        response = self.client.get("/replays/list.txt")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "text/plain")

        lines = response.data.decode("utf-8").strip("\n").split("\n")
        self.assertEqual(len(lines), 1)
        fields = lines[0].split("\t")
        self.assertEqual(len(fields), 7)
        session_id, when, game_name, player_names, duration_seconds, download_name, bytes_received = fields
        self.assertEqual(session_id, "111-222")
        self.assertEqual(game_name, "Winning Eleven 2002")
        self.assertEqual(player_names, "host, guest")
        self.assertGreaterEqual(int(duration_seconds), 300)
        self.assertTrue(download_name.endswith(".krec"))
        self.assertNotIn("\t", when)
        self.assertGreater(int(bytes_received), 0)

    def test_list_txt_respects_limit(self):
        for i in range(3):
            self._finish_session(f"s{i}-1", started_ago_seconds=400)

        response = self.client.get("/replays/list.txt?limit=2")
        lines = response.data.decode("utf-8").strip("\n").split("\n")
        self.assertEqual(len(lines), 2)

    def test_list_txt_sanitizes_tabs_and_newlines_in_free_text_fields(self):
        self._finish_session("111-222", started_ago_seconds=310)
        with self.app.app_context():
            get_db().execute(
                "UPDATE live_sessions SET game_name = ?, player_names = ? WHERE session_id = ?",
                ("Evil\tGame\nName", "Player\tOne", "111-222"),
            )
            get_db().commit()

        response = self.client.get("/replays/list.txt")
        lines = response.data.decode("utf-8").strip("\n").split("\n")
        self.assertEqual(len(lines), 1)
        self.assertEqual(len(lines[0].split("\t")), 7)

    def _replay(self, session_id, players, game="PCSX ReARMed: WE2002.chd", hours_ago=1, duration=1800):
        with self.app.app_context():
            at = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).replace(microsecond=0).isoformat()
            get_db().execute(
                "INSERT INTO live_sessions (session_id, game_name, player_names, status, stored_name, started_at, "
                "updated_at, ended_at, duration_seconds) VALUES (?, ?, ?, 'finished', 'x.krec', ?, ?, ?, ?)",
                (session_id, game, players, at, at, at, duration))
            get_db().commit()

    def _listed(self, query):
        text = self.client.get("/replays/list.txt?" + query).get_data(as_text=True)
        return [line.split("\t")[0] for line in text.strip("\n").split("\n") if line]

    def test_resumed_match_under_five_minutes_is_listed_for_reconectar_only(self):
        """Uma partida retomada pelo Reconectar (resume_of) começa no meio do
        jogo: de 3 min ainda é partida, e o Reconectar pode retomá-la de novo
        (Walter, 2026-12-03). Fora do Reconectar continua o mínimo de 5 min - o
        replay dela começa no ponto salvo, não do começo."""
        players = "TUTORIAL, TIERES"
        self._replay("original", players, hours_ago=2, duration=418)
        self._replay("retomada", players, hours_ago=1, duration=199)
        self._replay("curta", players, hours_ago=1.5, duration=199)  # 3 min, sem resume_of
        self._replay("tentativa", players, hours_ago=0.5, duration=20)  # retomada, mas 20 s
        with self.app.app_context():
            get_db().execute("UPDATE live_sessions SET resume_of = 'original' WHERE session_id IN ('retomada', 'tentativa')")
            get_db().commit()

        reconectar = "players=TIERES,TUTORIAL&game=PCSX%20ReARMed%3A%20WE2002.chd"
        self.assertEqual(self._listed(reconectar), ["retomada", "original"])
        self.live_dir.mkdir(parents=True, exist_ok=True)
        (self.live_dir / "x.krec").write_bytes(build_header())  # o arquivo dos _replay()
        for sid, status in (("retomada", 200), ("tentativa", 404), ("curta", 404)):
            reply = self.client.get("/replays/%s/download" % sid)
            reply.close()  # (no Windows, o arquivo aberto não deixa apagar a pasta do teste)
            self.assertEqual(reply.status_code, status, sid)
        # Replays Online (sem jogadores) e a página: só a de 5 min.
        self.assertEqual(self._listed("limit=20"), ["original"])
        self.assertNotIn("retomada", self.client.get("/replays/").get_data(as_text=True))

    def test_ingest_keeps_the_replay_a_resumed_match_continues(self):
        for sid, header in (("232-1", "111-222"), ("232-2", "../etc"), ("232-3", None)):
            headers = {"X-Session-Id": sid, "X-Sequence": "0"}
            if header:
                headers["X-Resume-Of"] = header
            self.client.post("/spectate/ingest", data=build_header(), headers=headers,
                             content_type="application/octet-stream")
        with self.app.app_context():
            rows = dict(get_db().execute("SELECT session_id, resume_of FROM live_sessions").fetchall())
        self.assertEqual(rows, {"232-1": "111-222", "232-2": None, "232-3": None})

    def test_list_txt_with_players_brings_the_last_replays_between_them(self):
        """O Reconectar: as 20 últimas partidas entre os jogadores da sala, no
        jogo da sala, mesmo com muitas outras partidas do servidor depois."""
        self._replay("old", "ANDERSHOW16, JohBorba", hours_ago=72)
        self._replay("short", "ANDERSHOW16, JohBorba", hours_ago=50, duration=120)  # menos de 5 min
        self._replay("iso", "ANDERSHOW16, JohBorba", game="PCSX ReARMed: Outro.bin", hours_ago=48)
        self._replay("third", "ANDERSHOW16, JohBorba, TIERES", hours_ago=40)  # alguém a mais
        self._replay("alone", "ANDERSHOW16, luiz", hours_ago=30)  # alguém a menos/outro
        self._replay("case", "johborba, andershow16", hours_ago=24)
        for i in range(30):
            self._replay("n%d" % i, "outro, terceiro", hours_ago=i / 10)

        query = "limit=20&players=ANDERSHOW16,JohBorba&game=PCSX%20ReARMed%3A%20WE2002.chd"
        self.assertEqual(self._listed(query), ["case", "old"])
        self.assertEqual(self._listed(query.replace("limit=20", "limit=1")), ["case"])
        # Sem o jogo, todas as partidas entre os dois (de qualquer ISO).
        self.assertEqual(self._listed("players=JohBorba,%20ANDERSHOW16"), ["case", "iso", "old"])
        # Sem os jogadores: as mais novas do servidor, como antes (Replays Online, DLLs antigos).
        self.assertEqual(self._listed("limit=20"), ["n%d" % i for i in range(20)])

    def test_list_txt_players_with_accents_match_the_recording_header(self):
        """O DLL manda os bytes da sala (Windows-1252) percent-encoded, os
        mesmos do cabeçalho do .krec: "José" chega como Jos%E9."""
        self.client.post("/spectate/ingest", data=build_header(player_slots=(b"Jos\xe9", b"guest")),
                         headers={"X-Session-Id": "acc-1", "X-Sequence": "0"}, content_type="application/octet-stream")
        with self.app.app_context():
            get_db().execute("UPDATE live_sessions SET status = 'finished', duration_seconds = 600 "
                             "WHERE session_id = 'acc-1'")
            get_db().commit()
        self.assertEqual(self._listed("players=Jos%E9,guest&game=Winning%20Eleven%202002"), ["acc-1"])
        self.assertEqual(self._listed("players=Jose,guest"), [])

    def _state_blob(self, frame_index=1234, payload=b"fake-savestate-bytes"):
        return struct.pack("<I", frame_index) + payload

    def test_state_round_trip(self):
        self._finish_session("777-888", started_ago_seconds=400)
        blob = self._state_blob()

        upload = self.client.post("/replays/777-888/state", data=blob, content_type="application/octet-stream")
        self.assertEqual(upload.status_code, 204)

        download = self.client.get("/replays/777-888/state")
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.data, blob)

    def test_state_upload_overwrites_previous_one(self):
        self._finish_session("777-888", started_ago_seconds=400)
        self.client.post("/replays/777-888/state", data=self._state_blob(1000, b"old"), content_type="application/octet-stream")
        new_blob = self._state_blob(2000, b"new")
        self.client.post("/replays/777-888/state", data=new_blob, content_type="application/octet-stream")

        download = self.client.get("/replays/777-888/state")
        self.assertEqual(download.data, new_blob)

    def test_state_download_before_any_upload_is_404(self):
        self._finish_session("777-888", started_ago_seconds=400)
        download = self.client.get("/replays/777-888/state")
        self.assertEqual(download.status_code, 404)

    def test_state_upload_rejects_replay_that_does_not_qualify(self):
        self._finish_session("333-444", started_ago_seconds=10)  # too short, not a real replay
        upload = self.client.post("/replays/333-444/state", data=self._state_blob(), content_type="application/octet-stream")
        self.assertEqual(upload.status_code, 404)

    def test_state_upload_rejects_oversized_body(self):
        self._finish_session("777-888", started_ago_seconds=400)
        from app import replays as replays_module
        too_big = b"\x00" * (replays_module.MAX_STATE_BYTES + 1)
        upload = self.client.post("/replays/777-888/state", data=too_big, content_type="application/octet-stream")
        self.assertEqual(upload.status_code, 413)

    def test_state_upload_rejects_invalid_session_id(self):
        upload = self.client.post("/replays/../../etc/state", data=self._state_blob(), content_type="application/octet-stream")
        self.assertIn(upload.status_code, (400, 404))

    # Compactado (kaillera-client 2026-12-03, common/n02_pack.h): depois do
    # frame vem "N02Z" + o formato .lzma ("alone").
    def _packed_blob(self, frame_index=1234, raw=b"savestate " * 500):
        return struct.pack("<I", frame_index) + b"N02Z" + lzma.compress(raw, format=lzma.FORMAT_ALONE)

    def test_packed_state_goes_packed_to_a_client_that_asks_and_raw_to_an_older_one(self):
        self._finish_session("777-888", started_ago_seconds=400)
        raw = b"savestate " * 500
        packed = self._packed_blob(1234, raw)
        self.assertLess(len(packed), len(raw))
        upload = self.client.post("/replays/777-888/state", data=packed, content_type="application/octet-stream")
        self.assertEqual(upload.status_code, 204)

        new_dll = self.client.get("/replays/777-888/state", headers={"X-N02-State-Accept": "lzma"})
        self.assertEqual(new_dll.status_code, 200)
        self.assertEqual(new_dll.data, packed)
        new_dll.close()

        old_dll = self.client.get("/replays/777-888/state")
        self.assertEqual(old_dll.status_code, 200)
        self.assertEqual(old_dll.data, struct.pack("<I", 1234) + raw)
        old_dll.close()

    def test_raw_state_after_a_packed_one_replaces_it_for_everyone(self):
        self._finish_session("777-888", started_ago_seconds=400)
        self.client.post("/replays/777-888/state", data=self._packed_blob(1000), content_type="application/octet-stream")
        newer = self._state_blob(2000, b"raw-from-an-older-dll")
        self.client.post("/replays/777-888/state", data=newer, content_type="application/octet-stream")

        for headers in ({"X-N02-State-Accept": "lzma"}, {}):
            download = self.client.get("/replays/777-888/state", headers=headers)
            self.assertEqual(download.data, newer)
            download.close()

    def test_damaged_packed_state_is_rejected_and_keeps_the_previous_one(self):
        self._finish_session("777-888", started_ago_seconds=400)
        good = self._packed_blob(1000)
        self.client.post("/replays/777-888/state", data=good, content_type="application/octet-stream")

        damaged = good[:len(good) // 2]
        upload = self.client.post("/replays/777-888/state", data=damaged, content_type="application/octet-stream")
        self.assertEqual(upload.status_code, 400)
        download = self.client.get("/replays/777-888/state", headers={"X-N02-State-Accept": "lzma"})
        self.assertEqual(download.data, good)
        download.close()

    def test_packed_state_that_unpacks_past_the_limit_is_rejected(self):
        self._finish_session("777-888", started_ago_seconds=400)
        from app import replays as replays_module
        bomb = self._packed_blob(1, b"\x00" * 5000)
        with mock.patch.object(replays_module, "MAX_STATE_BYTES", 4096):
            upload = self.client.post("/replays/777-888/state", data=bomb, content_type="application/octet-stream")
        self.assertEqual(upload.status_code, 400)


if __name__ == "__main__":
    unittest.main()
