"""Transmissão das partidas no YouTube (app/broadcaster.py): a fila (jogos de
campeonato sozinhos, os outros pelo "Transmitir" do administrador), o que o
agente do broadcaster recebe e conta (POST /api/broadcaster/poll) e o link no card."""
import io
import json
import socket
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from app.broadcaster import LEAD_FRAMES, TAIL_FRAMES, _hash, _wake_loop, send_wake
from app.db import get_db, now, set_setting
from tests import test_live as base
from tests.test_live import CSRF, state

ROOM = "PCSX ReARMed: Euro vs Copa America 2004.bin"
TOKEN = "token-do-notebook"


def _ago(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).replace(microsecond=0).isoformat()


class BroadcasterTest(unittest.TestCase):
    # Os ajudantes dos testes do Ao vivo (sem herdar os testes deles).
    tearDown = base.LiveMatchesTest.tearDown
    token = base.LiveMatchesTest.token
    post = base.LiveMatchesTest.post
    rows = base.LiveMatchesTest.rows
    admin = base.LiveMatchesTest.admin
    cards = base.LiveMatchesTest.cards
    make_tournament = base.LiveMatchesTest.make_tournament

    def setUp(self):
        base.LiveMatchesTest.setUp(self)
        self.app.config["PUBLIC_URL"] = "https://we2002.example"
        with self.app.app_context():
            db = get_db()
            db.execute("INSERT INTO broadcast_agents (name, token_hash, created_at) VALUES ('notebook', ?, ?)",
                       (_hash(TOKEN), now()))
            db.commit()

    # --- ajudantes ---------------------------------------------------------------

    def session(self, sid="sess1", players="TIERES, ANDERSHOW", game=ROOM, minutes=5, status="live", resume_of=None):
        """O Stream ao vivo da sala (começou nos menus, antes do card). resume_of: a
        sessão de um Reconectar (o replay que ela continua)."""
        with self.app.app_context():
            db = get_db()
            db.execute("INSERT INTO live_sessions (session_id, game_name, player_names, status, stored_name, started_at, "
                       "updated_at, resume_of) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (sid, game, players, status, sid + ".krec", _ago(minutes), now(), resume_of))
            db.commit()

    def poll(self, jobs=(), token=TOKEN, slots=1, **status):
        reply = self.app.test_client().post("/api/broadcaster/poll", headers={"Authorization": "Bearer " + token},
                                            json={"version": "agent-1", "slots": slots, "status": status,
                                                  "jobs": list(jobs)})
        return reply.status_code, reply.get_json()

    def broadcast(self):
        return self.rows("SELECT * FROM broadcasts ORDER BY id")

    # --- testes ------------------------------------------------------------------

    def test_poll_needs_the_agent_token(self):
        reply = self.app.test_client().post("/api/broadcaster/poll", json={})
        self.assertEqual(reply.status_code, 401)
        self.assertEqual(self.poll(token="errado")[0], 401)
        code, data = self.poll(cpu=12)
        self.assertEqual((code, data["ok"], data["jobs"]), (200, 1, []))
        agent = self.rows("SELECT * FROM broadcast_agents")[0]
        self.assertEqual((agent["version"], json.loads(agent["status_json"])["cpu"]), ("agent-1", 12))
        self.assertIsNotNone(agent["last_seen_at"])

    def test_tournament_match_goes_live_and_stops_after_the_end(self):
        self.make_tournament()
        self.post(state(kickoff=5000, frame=8000))
        # Sem o Stream ao vivo da partida ainda: fica na fila.
        self.assertEqual(self.poll()[1]["jobs"], [])
        self.assertEqual((self.broadcast()[0]["reason"], self.broadcast()[0]["status"]), ("campeonato", "queued"))
        self.session()
        jobs = self.poll()[1]["jobs"]
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual((job["action"], job["session_id"], job["start_frame"], job["room"], job["game_file"]),
                         ("start", "sess1", 5000 - LEAD_FRAMES, ROOM, "Euro vs Copa America 2004.bin"))
        self.assertEqual(job["title"], "TIERES x ANDERSHOW | Euro WE Camp - Final: Ida | WE Camp")
        self.assertEqual(job["players"], ["TIERES", "ANDERSHOW"])  # ordem da sala: o overlay do vídeo
        self.assertIn("RetroArch TIERES V.0.13 com Kaillera Netplay", job["description"])
        self.assertIn("https://we2002.example/ao-vivo?partida=%d" % self.rows("SELECT id FROM live_matches")[0]["id"],
                      job["description"])
        self.assertEqual(job["privacy"], "unlisted")
        self.assertIsNone(job["iso"])  # campeonato sem ISO enviada
        self.assertIsNone(job["ending"])  # ainda ao vivo: o vídeo do fim vem com a parada
        self.assertEqual(self.broadcast()[0]["status"], "assigned")
        # O agente ainda não confirmou: manda de novo; confirmou (starting), não manda mais.
        self.assertEqual(self.poll()[1]["jobs"][0]["action"], "start")
        bid = job["id"]
        self.assertEqual(self.poll([{"id": bid, "state": "starting", "youtube_id": "abc",
                                     "youtube_url": "https://youtu.be/abc"}])[1]["jobs"], [])
        self.assertIn("Assistir no YouTube", self.cards())
        self.poll([{"id": bid, "state": "live"}])
        row = self.broadcast()[0]
        self.assertEqual((row["status"], row["youtube_url"]), ("live", "https://youtu.be/abc"))
        self.assertIsNotNone(row["started_at"])
        # Fim da partida: para 10 s depois do último quadro informado, com o vídeo de fim.
        self.assertEqual(TAIL_FRAMES, 600)
        self.post(state(kickoff=5000, frame=120000, period=1, clock=0, final=True))
        stop = self.poll([{"id": bid, "state": "live"}])[1]["jobs"]
        self.assertEqual(stop, [{"id": bid, "action": "stop", "stop_frame": 120000 + TAIL_FRAMES, "ending": "fim"}])
        self.poll([{"id": bid, "state": "ended"}])
        row = self.broadcast()[0]
        self.assertEqual(row["status"], "done")
        self.assertIsNotNone(row["ended_at"])
        html = self.cards()
        self.assertIn("Ver no YouTube", html)
        self.assertIn("https://youtu.be/abc", html)

    def test_player_who_left_stops_with_the_interrupted_video(self):
        self.make_tournament()
        self.post(state(kickoff=5000, frame=8000))
        self.session()
        job = self.poll()[1]["jobs"][0]
        self.poll([{"id": job["id"], "state": "live"}])
        reply = self.app.test_client().post("/api/live/match", headers={"Authorization": "Bearer " + self.token("TIERES")},
                                            data={"state": state(kickoff=5000, frame=30000), "players": "TIERES,ANDERSHOW",
                                                  "reporter": "TIERES", "left": "1", "room": ROOM})
        self.assertEqual(reply.status_code, 200)
        stop = self.poll([{"id": job["id"], "state": "live"}])[1]["jobs"]
        self.assertEqual(stop, [{"id": job["id"], "action": "stop", "stop_frame": 30000 + TAIL_FRAMES,
                                 "ending": "interrompida"}])

    def test_only_matching_session_is_used(self):
        self.make_tournament()
        self.post(state())
        self.session("outro-jogo", game="PCSX ReARMed: Outra ISO.bin")
        self.session("outros-jogadores", players="TIERES, FULANO")
        self.session("depois", minutes=-10)  # começou depois do card: não é dela
        self.session("acabou", status="finished")
        self.assertEqual(self.poll()[1]["jobs"], [])
        self.session("certa", players="ANDERSHOW,tieres")
        self.assertEqual(self.poll()[1]["jobs"][0]["session_id"], "certa")

    def test_auto_off_and_free_matches_need_the_admin(self):
        with self.app.app_context():
            set_setting("broadcast_auto", "0")
        self.make_tournament()
        self.post(state())
        self.session()
        self.assertEqual(self.poll()[1]["jobs"], [])
        self.assertEqual(self.broadcast(), [])
        live_id = self.rows("SELECT id FROM live_matches")[0]["id"]
        admin = self.admin()
        self.assertIn(">Transmitir<", self.cards(admin))
        self.assertNotIn(">Transmitir<", self.cards())  # visitante não vê o botão
        admin.post("/ao-vivo/%d/transmitir" % live_id, data={"csrf_token": CSRF, "transmitir": "1"})
        self.assertEqual((self.broadcast()[0]["reason"], self.broadcast()[0]["status"]), ("admin", "queued"))
        self.assertIn("Parar transmissão", self.cards(admin))
        job = self.poll()[1]["jobs"][0]
        self.poll([{"id": job["id"], "state": "live", "youtube_url": "https://youtu.be/x"}])
        # Parar: o agente recebe stop no quadro 0 (para já).
        admin.post("/ao-vivo/%d/transmitir" % live_id, data={"csrf_token": CSRF, "transmitir": "0"})
        self.assertEqual(self.broadcast()[0]["status"], "cancelled")
        self.assertEqual(self.poll([{"id": job["id"], "state": "live"}])[1]["jobs"],
                         [{"id": job["id"], "action": "stop", "stop_frame": 0, "ending": "interrompida"}])
        self.poll([{"id": job["id"], "state": "ended"}])
        row = self.broadcast()[0]
        self.assertEqual(row["status"], "cancelled")
        self.assertIsNotNone(row["ended_at"])
        # Transmitir de novo (cancelada): volta para a fila.
        admin.post("/ao-vivo/%d/transmitir" % live_id, data={"csrf_token": CSRF, "transmitir": "1"})
        self.assertEqual(self.broadcast()[0]["status"], "queued")

    def test_friendly_with_youtube_is_broadcast_until_someone_leaves(self):
        """Amistoso com "Transmissão com o YouTube": as partidas ligadas a ele entram na
        fila sozinhas (mesmo com o automático dos campeonatos desligado), com o time de
        cada um no card; o amistoso sem a opção, não; depois que a sessão acaba (placar
        para confirmar), as partidas novas não ficam mais ligadas a ele."""
        with self.app.app_context():
            set_setting("broadcast_auto", "0")
            db = get_db()
            team = db.execute("INSERT INTO teams (name, kind, created_at, updated_at) "
                              "VALUES ('Tieres FC', 'custom', ?, ?)", (now(), now())).lastrowid
            fid = db.execute("INSERT INTO friendly_matches (home_id, away_id, status, youtube, home_team_id, "
                             "created_at, updated_at) VALUES (?, ?, 'accepted', 1, ?, ?, ?)",
                             (self.tieres, self.anders, team, now(), now())).lastrowid
            db.commit()
        self.post(state(kickoff=5000, frame=8000))
        self.session()
        live = self.rows("SELECT * FROM live_matches")[0]
        self.assertEqual(live["friendly_id"], fid)
        jobs = self.poll()[1]["jobs"]
        self.assertEqual(len(jobs), 1)
        self.assertEqual((self.broadcast()[0]["reason"], jobs[0]["title"]),
                         ("amistoso", "TIERES x ANDERSHOW | Amistoso | WE Camp"))
        self.assertIn("Tieres FC", self.cards())  # o time vinculado ao amistoso no card
        self.assertIn("Amistoso com transmissão", self.admin().get("/admin/transmissoes").get_data(as_text=True))
        # Sem a opção (ou com o amistoso já fora de "aceito"): não entra na fila.
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE friendly_matches SET youtube = 0")
            db.execute("DELETE FROM broadcasts")
            db.commit()
        self.poll()
        self.assertEqual(self.broadcast(), [])
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE friendly_matches SET youtube = 1, status = 'reported'")
            db.commit()
        self.poll()
        self.assertEqual(self.broadcast(), [])

    def test_migration_adds_the_friendly_reason(self):
        """Banco de antes da opção: o CHECK de broadcasts.reason sem 'amistoso' - o
        migrate_db refaz a tabela com as mesmas linhas."""
        from app.db import BROADCAST_DDL, migrate_db
        self.make_tournament()
        self.post(state())
        live_id = self.rows("SELECT id FROM live_matches")[0]["id"]
        with self.app.app_context():
            db = get_db()
            old = BROADCAST_DDL.replace(", 'amistoso'", "")
            db.executescript("DROP TABLE broadcasts;" + old)
            db.execute("INSERT INTO broadcasts (live_match_id, reason, youtube_url, created_at, updated_at) "
                       "VALUES (?, 'campeonato', 'https://youtu.be/a', ?, ?)", (live_id, now(), now()))
            db.commit()
            migrate_db()
            db = get_db()
            self.assertIn("'amistoso'", db.execute("SELECT sql FROM sqlite_master WHERE name = 'broadcasts'").fetchone()[0])
            self.assertEqual(tuple(db.execute("SELECT live_match_id, reason, youtube_url FROM broadcasts").fetchone()),
                             (live_id, "campeonato", "https://youtu.be/a"))
            self.assertIsNotNone(db.execute("SELECT 1 FROM sqlite_master WHERE name = 'broadcasts_status_idx'").fetchone())
            db.execute("UPDATE broadcasts SET reason = 'amistoso'")
            db.commit()

    def test_one_slot_and_lost_jobs(self):
        self.post(state(kickoff=100))
        self.post(state(kickoff=200), players="TIERES,outro")
        self.session("s1")
        self.session("s2", players="TIERES, outro")
        admin = self.admin()
        for row in self.rows("SELECT id FROM live_matches ORDER BY id"):
            admin.post("/ao-vivo/%d/transmitir" % row["id"], data={"csrf_token": CSRF, "transmitir": "1"})
        jobs = self.poll()[1]["jobs"]
        self.assertEqual(len(jobs), 1)  # uma vaga
        self.assertEqual(jobs[0]["start_frame"], 0)  # pontapé antes dos 10 s de folga
        # O agente sumiu com ela (não fala dela há mais de 2 min): falha, e a próxima entra.
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE broadcasts SET updated_at = ? WHERE id = ?", (_ago(3), jobs[0]["id"]))
            db.commit()
        jobs2 = self.poll()[1]["jobs"]
        self.assertEqual([j["action"] for j in jobs2], ["start"])
        self.assertNotEqual(jobs2[0]["id"], jobs[0]["id"])
        failed = self.rows("SELECT * FROM broadcasts WHERE id = ?", jobs[0]["id"])[0]
        self.assertEqual(failed["status"], "failed")
        self.assertIn("deixou de informar", failed["error"])

    def test_queued_match_that_ended_is_cancelled(self):
        self.make_tournament()
        self.post(state())
        self.poll()  # na fila, sem sessão
        self.post(state(period=1, clock=0, final=True))
        self.poll()
        row = self.broadcast()[0]
        self.assertEqual(row["status"], "cancelled")
        self.assertIn("terminou antes", row["error"])

    def test_iso_of_the_tournament_and_the_catalog_list(self):
        self.make_tournament()
        with self.app.app_context():
            db = get_db()
            tid = db.execute("SELECT id FROM tournaments").fetchone()["id"]
            db.execute("INSERT INTO tournament_isos (tournament_id, stored_name, original_filename, file_size, md5, "
                       "archive_name, archive_status, archive_url, content_id, created_at, updated_at) "
                       "VALUES (?, 'x.bin', 'Euro 2004.bin', 1234, 'ABCDEF', 'euro.bin', 'done', "
                       "'https://archive.org/download/one-two-iso/euro.bin', 'BA9BDE21:1C473F60', ?, ?)", (tid, now(), now()))
            game = db.execute("SELECT id FROM game_titles LIMIT 1").fetchone()["id"]
            db.execute("INSERT INTO catalog_isos (name, game_title_id, original_filename, file_size, md5, archive_url, "
                       "is_active, approved_at, created_at, updated_at) VALUES ('Copa 26', ?, 'Copa26.bin', 99, 'fff', "
                       "'https://archive.org/download/one-two-iso/copa26.bin', 1, ?, ?, ?)", (game, now(), now(), now()))
            db.execute("INSERT INTO catalog_isos (name, game_title_id, original_filename, file_size, md5, archive_url, "
                       "is_active, created_at, updated_at) VALUES ('Pendente', ?, 'p.bin', 1, 'eee', 'u', 1, ?, ?)",
                       (game, now(), now()))
            db.commit()
        self.post(state())
        self.session()
        iso = self.poll()[1]["jobs"][0]["iso"]
        self.assertEqual(iso, {"ref": "torneio:%d" % tid, "name": "Euro WE Camp", "file": "Euro 2004.bin",
                               "md5": "abcdef", "size": 1234, "url": "https://archive.org/download/one-two-iso/euro.bin",
                               "content_id": "BA9BDE21:1C473F60"})
        reply = self.app.test_client().get("/api/broadcaster/isos", headers={"Authorization": "Bearer " + TOKEN})
        names = sorted(item["name"] for item in reply.get_json()["isos"])
        self.assertEqual(names, ["Copa 26", "Euro WE Camp"])  # a não liberada fica de fora
        self.assertEqual(self.app.test_client().get("/api/broadcaster/isos").status_code, 401)

    def finished_session(self, sid="replay1", keep_file=True):
        """O Stream ao vivo de uma sala que já fechou (o replay no servidor ou já apagado)."""
        from pathlib import Path
        self.session(sid, minutes=60, status="finished")
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE live_sessions SET ended_at = ? WHERE session_id = ?", (now(), sid))
            db.commit()
        if keep_file:
            live_dir = Path(self.app.config["LIVE_DIR"])
            live_dir.mkdir(parents=True, exist_ok=True)
            (live_dir / (sid + ".krec")).write_bytes(b"KRC1")

    def finished_free_match(self):
        self.post(state(kickoff=5000, frame=8000))
        self.post(state(kickoff=5000, frame=120000, period=1, clock=0, final=True))
        return self.rows("SELECT id FROM live_matches")[0]["id"]

    def test_replay_of_a_finished_match(self):
        live_id = self.finished_free_match()
        admin = self.admin()
        self.assertIn(">Transmitir<", self.cards(admin))  # encerrada: o administrador pode transmitir a reprise
        # Sem o replay no servidor: não dá.
        self.finished_session("apagado", keep_file=False)
        reply = admin.post("/ao-vivo/%d/transmitir" % live_id, data={"csrf_token": CSRF, "transmitir": "1"},
                           follow_redirects=True).get_data(as_text=True)
        self.assertIn("não está no servidor", reply)
        self.assertEqual(self.broadcast(), [])
        self.finished_session()
        admin.post("/ao-vivo/%d/transmitir" % live_id, data={"csrf_token": CSRF, "transmitir": "1"})
        row = self.broadcast()[0]
        self.assertEqual((row["reason"], row["replay"], row["status"]), ("admin", 1, "queued"))
        job = self.poll()[1]["jobs"][0]  # não é cancelada por a partida já ter terminado
        self.assertEqual((job["action"], job["session_id"], job["replay"]), ("start", "replay1", True))
        # Só o card: do começo dele (sem o state do começo - fork antigo: LEAD_FRAMES antes do
        # pontapé, em avanço rápido) até TAIL_FRAMES depois do último quadro informado.
        self.assertEqual((job["start_frame"], job["checkpoint"], job["stop_frame"]),
                         (5000 - LEAD_FRAMES, 0, 120000 + TAIL_FRAMES))
        self.assertEqual(job["ending"], "fim")  # terminou no apito: o vídeo de fim no fim do replay
        self.assertTrue(job["title"].startswith("Reprise: TIERES x ANDERSHOW | Partida livre"))
        self.assertIn("Reprise da partida de ", job["description"])
        self.assertIn("Placar da partida: https://we2002.example/ao-vivo?partida=%d" % live_id, job["description"])
        # Rodando: nada a fazer até o replay acabar (o RetroArch sai sozinho).
        jobs = self.poll([{"id": job["id"], "state": "live", "youtube_url": "https://youtu.be/r"}])[1]["jobs"]
        self.assertEqual(jobs, [])
        self.poll([{"id": job["id"], "state": "ended"}])
        self.assertEqual(self.broadcast()[0]["status"], "done")
        html = self.cards(admin)
        self.assertIn("Ver no YouTube", html)
        self.assertNotIn(">Transmitir<", html)  # já foi ao ar
        self.assertIn("(reprise)", admin.get("/admin/transmissoes").get_data(as_text=True))

    def test_replay_of_one_card_among_several_in_the_same_session(self):
        """A sala jogou duas partidas no mesmo Stream ao vivo: a reprise de cada card é
        só ele - do state do começo dele (ou avanço rápido até lá) ao fim dele."""
        self.post(self.played_state(setup=900, whistle=1900, kickoff=1800, frame=8000))
        self.post(self.played_state(setup=900, whistle=1900, kickoff=1800, frame=60000, period=1, clock=0,
                                    final=True))
        self.post(self.wait_state(setup=70000, frame=70100))
        self.post(self.played_state(setup=70000, whistle=71000, kickoff=70800, frame=80000))
        self.post(self.played_state(setup=70000, whistle=71000, kickoff=70800, frame=130000, period=1, clock=0,
                                    final=True))
        cards = self.rows("SELECT id, status, setup_frame FROM live_matches ORDER BY id")
        self.assertEqual([(c["status"], c["setup_frame"]) for c in cards], [("finished", 900), ("finished", 70000)])
        self.finished_session()
        self.assertEqual(self.upload_checkpoint(70000, sid="replay1").status_code, 204)
        admin = self.admin()
        admin.post("/ao-vivo/%d/transmitir" % cards[1]["id"], data={"csrf_token": CSRF, "transmitir": "1"})
        job = self.poll()[1]["jobs"][0]
        self.assertEqual((job["session_id"], job["replay"], job["start_frame"], job["checkpoint"], job["stop_frame"]),
                         ("replay1", True, 70000, 70000, 130000 + TAIL_FRAMES))
        self.assertEqual(job["ending"], "fim")
        self.poll([{"id": job["id"], "state": "ended"}])
        # O 1º card, sem o state do começo no servidor: avança rápido até ele.
        admin.post("/ao-vivo/%d/transmitir" % cards[0]["id"], data={"csrf_token": CSRF, "transmitir": "1"})
        job = self.poll()[1]["jobs"][0]
        self.assertEqual((job["start_frame"], job["checkpoint"], job["stop_frame"]), (900, 0, 60000 + TAIL_FRAMES))

    def test_replay_of_a_reconnected_match_goes_to_the_end_of_the_first_replay(self):
        """A partida que caiu e foi retomada: o replay da sessão em que começou acaba na
        queda (o resto está na sessão do Reconectar) - do começo do card até o fim dele."""
        from app.broadcaster import replay_frames
        self.post(state(kickoff=5000, frame=8000))
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE live_matches SET status = 'finished', frame_base = 30000")
            match = db.execute("SELECT * FROM live_matches").fetchone()
            self.assertEqual(replay_frames(db, match), (5000 - LEAD_FRAMES, None))

    def test_card_savestates_stay_longer_than_the_go_live_one(self):
        """O state do começo de um card fica CHECKPOINT_KEEP (a reprise começa por ele);
        o do "Ir ao vivo!" e o .part de um envio parado, STATE_KEEP."""
        import os
        import time
        from app.spectate import _live_states_dir, prune_live_states
        with self.app.app_context():
            folder = _live_states_dir()
            ages = {"s1.c900.state": 3, "s1.c900.state.n02z": 3, "s1.c5000.state": 8, "s1.state": 3,
                    "s1.state.n02z": 3, "s1.c7000.state.part": 3, "s2.state": 0}
            for name, days in ages.items():
                path = folder / name
                path.write_bytes(b"x")
                stamp = time.time() - days * 86400 - 60
                os.utime(path, (stamp, stamp))
            prune_live_states(force=True)
            self.assertEqual(sorted(p.name for p in folder.iterdir()),
                             ["s1.c900.state", "s1.c900.state.n02z", "s2.state"])

    def test_live_match_takes_the_only_slot_from_a_replay(self):
        replay_id = self.finished_free_match()
        self.finished_session()
        self.admin().post("/ao-vivo/%d/transmitir" % replay_id, data={"csrf_token": CSRF, "transmitir": "1"})
        replay = self.poll()[1]["jobs"][0]
        self.poll([{"id": replay["id"], "state": "live"}])
        # Começa um jogo de campeonato ao vivo (com o Stream ao vivo dele): a reprise para.
        self.make_tournament()
        self.post(state(kickoff=200000, frame=201000))
        self.session("ao-vivo", minutes=2)
        jobs = self.poll([{"id": replay["id"], "state": "live"}])[1]["jobs"]
        self.assertEqual(jobs, [{"id": replay["id"], "action": "stop", "stop_frame": 0, "ending": "interrompida"}])
        row = self.rows("SELECT * FROM broadcasts WHERE id = ?", replay["id"])[0]
        self.assertEqual(row["status"], "cancelled")
        self.assertIn("partida ao vivo", row["error"])
        # A reprise parou: a vaga vai para o jogo ao vivo.
        jobs = self.poll([{"id": replay["id"], "state": "ended"}])[1]["jobs"]
        self.assertEqual([(j["action"], j["session_id"], j["replay"]) for j in jobs], [("start", "ao-vivo", False)])

    def test_two_slots_run_a_replay_and_a_live_match_together(self):
        replay_id = self.finished_free_match()
        self.finished_session()
        self.admin().post("/ao-vivo/%d/transmitir" % replay_id, data={"csrf_token": CSRF, "transmitir": "1"})
        replay = self.poll(slots=2)[1]["jobs"][0]
        self.make_tournament()
        self.post(state(kickoff=200000, frame=201000))
        self.session("ao-vivo", minutes=2)
        jobs = self.poll([{"id": replay["id"], "state": "live"}], slots=2)[1]["jobs"]
        # A reprise segue (nada para ela); a outra vaga vai para o jogo ao vivo.
        self.assertEqual([(j["action"], j["session_id"]) for j in jobs], [("start", "ao-vivo")])
        self.assertEqual(self.rows("SELECT status FROM broadcasts WHERE id = ?", replay["id"])[0]["status"], "live")

    def test_check_with_zero_slots_gets_no_job(self):
        self.make_tournament()
        self.post(state())
        self.session()
        self.assertEqual(self.poll(slots=0)[1]["jobs"], [])
        self.assertEqual(self.broadcast()[0]["status"], "queued")

    def test_admin_page_cpu_only_when_measured(self):
        # A 1ª leitura do agente (e o agente antigo, que nunca media no PowerShell 5.1) manda cpu = null.
        self.poll(cpu=None, youtube="autorizado")
        html = self.admin().get("/admin/transmissoes").get_data(as_text=True)
        self.assertNotIn("CPU None", html)
        self.assertIn("YouTube: autorizado", html)
        self.poll(cpu=37, youtube="autorizado")
        self.assertIn("CPU 37% · YouTube: autorizado", self.admin().get("/admin/transmissoes").get_data(as_text=True))

    def test_admin_page_token_and_settings(self):
        admin = self.admin()
        self.assertEqual(self.app.test_client().get("/admin/transmissoes").status_code, 302)
        html = admin.get("/admin/transmissoes").get_data(as_text=True)
        self.assertIn("notebook", html)
        self.assertIn("Desconectado", html)
        reply = admin.post("/admin/transmissoes", data={"csrf_token": CSRF, "acao": "agente", "nome": "notebook"},
                           follow_redirects=True).get_data(as_text=True)
        token = reply.split("config.json do agente): ")[1].split("<")[0].strip()
        self.assertEqual(self.poll(token=token)[0], 200)
        self.assertEqual(self.poll()[0], 401)  # o token antigo deixou de valer
        # "Novo broadcaster...": o nome vem do campo "novo".
        reply = admin.post("/admin/transmissoes", data={"csrf_token": CSRF, "acao": "agente", "nome": "",
                                                        "novo": "desktop"}, follow_redirects=True).get_data(as_text=True)
        self.assertIn("Token do broadcaster desktop", reply)
        self.assertIn('<option value="desktop">desktop</option>', reply)
        admin.post("/admin/transmissoes", data={"csrf_token": CSRF, "acao": "ajustes", "privacidade": "public"})
        # A versão do RetroArch TIERES: a do último pacote do atualizador (a mesma da página inicial).
        from pathlib import Path
        pacote = Path(self.app.config["PACOTE_DIR"])
        pacote.mkdir(parents=True, exist_ok=True)
        (pacote / "x64.txt").write_text("versao\tv.TIERES.0.37\npacote\tRetroArch-1.16.0.FFW.TIERES.0.15\n",
                                        encoding="utf-8")
        with self.app.app_context():
            from app.broadcaster import settings
            self.assertEqual(settings(), {"auto": False, "privacy": "public", "version": "0.15"})
        self.assertIn("<strong>0.15</strong>", admin.get("/admin/transmissoes").get_data(as_text=True))
        self.assertIn('<span class="badge">Conectado</span>', admin.get("/admin/transmissoes").get_data(as_text=True))

    # --- O card que começa na tela de configuração (fork novo) ---------------------

    wait_state = base.LiveMatchesTest.wait_state
    played_state = base.LiveMatchesTest.played_state
    left = base.LiveMatchesTest.left

    def upload_checkpoint(self, card, body=b"\x01\x00\x00\x00\x40\x00\x00\x00STATE", sid="sess1"):
        """O PC do host sobe o state save do começo do card (a DLL: n02_stream_upload_checkpoint)."""
        return self.app.test_client().post("/spectate/%s/checkpoint?card=%d" % (sid, card), data=body,
                                           headers={"X-Api-Key": base.KEY})

    def test_card_from_the_settings_screen_starts_from_the_hosts_savestate(self):
        self.make_tournament()
        self.session()
        self.post(self.wait_state(setup=900))
        # A transmissão começa no "Aguardando" - mas o state save do começo do card ainda subindo: espera.
        self.assertEqual(self.poll()[1]["jobs"], [])
        self.assertEqual(self.broadcast()[0]["status"], "queued")
        self.assertEqual(self.upload_checkpoint(900).status_code, 204)
        job = self.poll()[1]["jobs"][0]
        self.assertEqual((job["action"], job["start_frame"], job["checkpoint"]), ("start", 900, 900))
        bid = job["id"]
        self.poll([{"id": bid, "state": "live"}])
        # Voltaram ao "Aguardando o reinício" (saíram com 0x0 no 1º minuto): a transmissão segue.
        self.post(self.played_state(setup=900, kickoff=1000, frame=5000, goals=(0, 0)))
        self.post(self.wait_state(setup=900, waiting=2, frame=6000))
        self.assertEqual(self.poll([{"id": bid, "state": "live"}])[1]["jobs"], [])
        # Saíram da sala antes de a partida valer: o card é descartado e a live acaba com "interrompida".
        self.left(self.wait_state(setup=900, waiting=2, frame=7000))
        stop = self.poll([{"id": bid, "state": "live"}])[1]["jobs"]
        self.assertEqual((stop[0]["action"], stop[0]["ending"]), ("stop", "interrompida"))

    def test_savestate_that_does_not_arrive_falls_back_to_fast_forward(self):
        self.make_tournament()
        self.session()
        self.post(self.wait_state(setup=900))
        with self.app.app_context():
            get_db().execute("UPDATE live_matches SET started_at = ?", (_ago(2),))
            get_db().commit()
        job = self.poll()[1]["jobs"][0]
        self.assertEqual((job["start_frame"], job["checkpoint"]), (900, 0))

    def test_packed_states_go_packed_to_a_new_dll_and_raw_to_an_older_one(self):
        """Compactados desde o kaillera-client de 2026-12-03 (app/state_pack.py):
        o state do "Ir ao vivo!" e o do começo do card."""
        import lzma
        from app.spectate import has_checkpoint
        self.session()
        client = self.app.test_client()
        self.app.config["SERVE_DOWNLOADS_LOCALLY"] = True
        raw = b"savestate " * 500
        header = b"\x01\x00\x00\x00\x40\x00\x00\x00"  # [quadro][offset no stream]
        packed = header + b"N02Z" + lzma.compress(raw, format=lzma.FORMAT_ALONE)
        key = {"X-Api-Key": base.KEY}
        new_dll = dict(key, **{"X-N02-State-Accept": "lzma"})
        self.assertEqual(self.upload_checkpoint(900, body=packed).status_code, 204)
        self.assertEqual(client.post("/spectate/sess1/state", data=packed, headers=key).status_code, 204)
        for path in ("/spectate/sess1/checkpoint?card=900", "/spectate/sess1/state"):
            for headers, want in ((new_dll, packed), (key, header + raw)):
                reply = client.get(path, headers=headers)
                data = reply.data
                reply.close()  # (no Windows, o arquivo aberto não deixa apagar a pasta do teste)
                self.assertEqual(data, want, (path, headers))
        # Danificado: recusado, e esse card continua sem state (o broadcaster espera ou avança).
        self.assertEqual(self.upload_checkpoint(5000, body=packed[:len(packed) // 2]).status_code, 400)
        with self.app.app_context():
            self.assertFalse(has_checkpoint("sess1", 5000))
            self.assertTrue(has_checkpoint("sess1", 900))
        # Um DLL antigo manda cru: o compactado de antes sai, todo mundo recebe o novo.
        older = header + b"raw-from-an-older-dll"
        self.assertEqual(self.upload_checkpoint(900, body=older).status_code, 204)
        for headers in (new_dll, key):
            reply = client.get("/spectate/sess1/checkpoint?card=900", headers=headers)
            data = reply.data
            reply.close()
            self.assertEqual(data, older)

    # --- A partida retomada pelo Reconectar ------------------------------------------

    reconnect = base.LiveMatchesTest.reconnect

    def dropped_broadcast(self):
        """Liga: TIERES x ANDERSHOW ao vivo no YouTube (sessão sess1) até o TIERES
        cair aos 30000 quadros; a live acabou com "interrompida" há 2 minutos."""
        self.make_tournament()
        self.post(state(kickoff=5000, frame=8000))
        self.session()
        bid = self.poll()[1]["jobs"][0]["id"]
        self.poll([{"id": bid, "state": "live", "youtube_url": "https://youtu.be/antes"}])
        self.left(state(kickoff=5000, frame=30000))
        self.assertEqual(self.poll([{"id": bid, "state": "live"}])[1]["jobs"][0]["ending"], "interrompida")
        self.poll([{"id": bid, "state": "ended"}])
        with self.app.app_context():
            get_db().execute("UPDATE broadcasts SET ended_at = ?", (_ago(2),))
            get_db().execute("UPDATE live_sessions SET status = 'finished', ended_at = ?", (now(),))
            get_db().commit()
        return bid

    def resume(self, frame=30, **changes):
        """O host escolheu o replay sess1 no Reconectar e liberou os controles: a sessão
        nova (sess2) e o placar retomado (os quadros do 1)."""
        if not self.rows("SELECT 1 FROM live_sessions WHERE session_id = 'sess2'"):
            self.reconnect("sess1")
            self.session("sess2", resume_of="sess1", minutes=1)
        self.post(state(kickoff=0, frame=frame, clock=6000, goals=(0, 1), **changes), resume="sess1")

    def test_reconnected_match_starts_from_the_hosts_go_live_savestate(self):
        from app.broadcaster import RECONNECT_CARD
        bid = self.dropped_broadcast()
        self.resume()
        # A transmissão volta para a fila, mas o state do 1º quadro ao vivo ainda está subindo.
        self.assertEqual(self.poll()[1]["jobs"], [])
        row = self.broadcast()[0]
        self.assertEqual((row["id"], row["status"], row["youtube_url"]), (bid, "queued", None))
        # Chegou: a sessão nova, do state (nunca do quadro 0, que mostraria o boot e os menus do jogo).
        self.assertEqual(self.upload_checkpoint(RECONNECT_CARD, sid="sess2").status_code, 204)
        job = self.poll()[1]["jobs"][0]
        self.assertEqual((job["id"], job["session_id"], job["start_frame"], job["checkpoint"]),
                         (bid, "sess2", 0, RECONNECT_CARD))
        self.assertEqual(job["players"], ["TIERES", "ANDERSHOW"])
        self.poll([{"id": bid, "state": "live", "youtube_url": "https://youtu.be/depois"}])
        # O fim: o quadro de parada na contagem da partida retomada (a do state).
        self.resume(frame=90000, period=1, final=True)
        stop = self.poll([{"id": bid, "state": "live"}])[1]["jobs"]
        self.assertEqual(stop, [{"id": bid, "action": "stop", "stop_frame": 90000 + TAIL_FRAMES, "ending": "fim"}])

    def test_reconnected_match_without_the_savestate_is_not_broadcast(self):
        bid = self.dropped_broadcast()
        self.resume()
        self.assertEqual(self.poll()[1]["jobs"], [])
        with self.app.app_context():
            get_db().execute("UPDATE broadcasts SET updated_at = ?", (_ago(4),))
            get_db().commit()
        # Host com um RetroArch TIERES antigo: do quadro 0 o vídeo sairia errado - não vai ao ar.
        self.assertEqual(self.poll()[1]["jobs"], [])
        row = self.broadcast()[0]
        self.assertEqual((row["id"], row["status"], row["session_id"]), (bid, "failed", "sess2"))
        self.assertIn("Reconectar", row["error"])
        # E não volta para a fila a cada poll (a mesma sessão).
        with self.app.app_context():
            get_db().execute("UPDATE broadcasts SET ended_at = ?", (_ago(2),))
            get_db().commit()
        self.assertEqual(self.poll()[1]["jobs"], [])
        self.assertEqual(self.broadcast()[0]["status"], "failed")

    def test_new_card_played_in_a_reconnect_session_uses_its_own_start(self):
        """Depois da partida retomada, a revanche na mesma sala (sessão do Reconectar)
        começa pelo state do começo do card dela, como sempre."""
        from app.broadcaster import reconnected
        self.session("sess2", resume_of="sess1")
        self.make_tournament()
        self.post(self.wait_state(setup=40000, frame=40300))
        with self.app.app_context():
            match = get_db().execute("SELECT * FROM live_matches").fetchone()
            self.assertFalse(reconnected(get_db(), match, "sess2"))
        self.assertEqual(self.upload_checkpoint(40000, sid="sess2").status_code, 204)
        job = self.poll()[1]["jobs"][0]
        self.assertEqual((job["session_id"], job["start_frame"], job["checkpoint"]), ("sess2", 40000, 40000))

    def test_checkpoint_upload_and_download(self):
        self.session()
        client = self.app.test_client()
        self.assertEqual(client.get("/spectate/sess1/checkpoint?card=900", headers={"X-Api-Key": base.KEY}).status_code, 404)
        self.assertEqual(self.upload_checkpoint(900, body=b"\x01\x00\x00\x00\x40\x00\x00\x00ABC").status_code, 204)
        self.assertEqual(self.upload_checkpoint(5000, body=b"\x02\x00\x00\x00\x50\x00\x00\x00DEF").status_code, 204)
        self.app.config["SERVE_DOWNLOADS_LOCALLY"] = True
        reply = client.get("/spectate/sess1/checkpoint?card=900", headers={"X-Api-Key": base.KEY})
        data = reply.data
        reply.close()  # (no Windows, o arquivo aberto não deixa apagar a pasta do teste)
        self.assertEqual(data,b"\x01\x00\x00\x00\x40\x00\x00\x00ABC")  # cada card o seu
        self.assertEqual(client.get("/spectate/sess1/checkpoint?card=x", headers={"X-Api-Key": base.KEY}).status_code, 400)
        self.assertEqual(client.post("/spectate/sess1/checkpoint?card=900", data=b"1234").status_code, 401)
        self.assertEqual(self.upload_checkpoint(900, sid="nao-existe").status_code, 404)

    # --- ligar e desligar sozinho ---------------------------------------------------

    def power(self, **values):
        values = {"power_auto": 1, "idle_minutes": 60, "wol_mac": "f0:00:00:00:00:01", "wol_host": "casa.example",
                  "wol_port": 1279, **values}
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE broadcast_agents SET " + ", ".join(key + " = ?" for key in values), tuple(values.values()))
            db.commit()

    def agent(self):
        return self.rows("SELECT * FROM broadcast_agents")[0]

    def test_idle_broadcaster_is_told_to_shut_down(self):
        self.power()
        self.assertNotIn("power", self.poll(desliga=True)[1])  # ligou agora
        self.power(idle_since=_ago(59))
        self.assertNotIn("power", self.poll(desliga=True)[1])
        self.power(idle_since=_ago(61))
        self.assertNotIn("power", self.poll()[1])  # agente antigo: não sabe desligar
        self.assertEqual(self.poll(desliga=True)[1]["power"], "shutdown")
        self.assertIsNotNone(self.agent()["shutdown_at"])
        # Voltou: a hora conta de novo.
        self.assertNotIn("power", self.poll(desliga=True)[1])
        self.assertIsNone(self.agent()["shutdown_at"])
        self.assertGreater(self.agent()["idle_since"], _ago(1))

    def test_no_shutdown_when_off_incomplete_or_busy(self):
        self.poll(desliga=True)
        for values in ({"power_auto": 0}, {"wol_mac": ""}, {"wol_host": ""}):
            self.power(idle_since=_ago(300), **values)
            self.assertNotIn("power", self.poll(desliga=True)[1])
        # Jenkins compilando: não desliga, e a hora recomeça quando acabar.
        self.power(idle_since=_ago(300))
        self.assertNotIn("power", self.poll(desliga=True, ocupado="Jenkins")[1])
        self.assertNotIn("power", self.poll(desliga=True)[1])

    def test_no_shutdown_with_a_match_to_broadcast(self):
        self.make_tournament()
        self.power()
        self.poll(desliga=True)
        self.post(state(kickoff=5000, frame=8000))  # sem o Stream ao vivo ainda: na fila
        self.power(idle_since=_ago(300))
        self.assertNotIn("power", self.poll(desliga=True)[1])
        self.assertEqual(self.broadcast()[0]["status"], "queued")

    def test_match_wakes_the_sleeping_broadcaster(self):
        self.make_tournament()
        self.power(last_seen_at=_ago(90), shutdown_at=_ago(90))
        with mock.patch("app.broadcaster.threading.Thread") as thread:
            self.post(state(kickoff=5000, frame=8000))
            self.post(state(kickoff=5000, frame=8900))
        self.assertEqual(thread.call_count, 1)  # um envio por vez
        self.assertEqual(self.broadcast()[0]["status"], "queued")
        # Mandou desligar há instantes (ainda "visto" há pouco): também acorda.
        self.power(last_seen_at=now(), shutdown_at=now(), wake_sent_at=None)
        with mock.patch("app.broadcaster.threading.Thread") as thread:
            self.post(state(kickoff=5000, frame=9800))
        self.assertEqual(thread.call_count, 1)

    def test_no_wake_without_need(self):
        self.make_tournament()
        with mock.patch("app.broadcaster.threading.Thread") as thread:
            self.power(power_auto=0)
            self.post(state(kickoff=5000, frame=8000))
            self.power()
            self.poll(desliga=True)  # ligado
            self.post(state(kickoff=5000, frame=8900))
        self.assertEqual(thread.call_count, 0)

    def test_free_match_does_not_wake(self):
        self.power(last_seen_at=_ago(90))
        with mock.patch("app.broadcaster.threading.Thread") as thread:
            self.post(state(kickoff=5000, frame=8000))
        self.assertEqual(thread.call_count, 0)

    def test_wake_repeats_until_the_agent_answers(self):
        self.power(last_seen_at=_ago(90), shutdown_at=_ago(90))
        sent = []

        def send(*args):
            sent.append(args)
            if len(sent) == 3:
                self.poll(desliga=True)
        with mock.patch("app.broadcaster.send_wake", send), mock.patch("app.broadcaster.time.sleep"):
            _wake_loop(self.app, self.agent()["id"])
        self.assertEqual(sent, [("f0:00:00:00:00:01", "casa.example", 1279)] * 3)

    def test_magic_packet_is_sent_by_udp(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server:
            server.bind(("127.0.0.1", 0))
            server.settimeout(5)
            send_wake("f0:00:00:00:00:01", "127.0.0.1", server.getsockname()[1])
            data = server.recv(2048)
        self.assertEqual(data, b"\xff" * 6 + bytes.fromhex("f00000000001") * 16)

    def test_power_form(self):
        admin = self.admin()

        def send(**data):
            return admin.post("/admin/transmissoes", data={"csrf_token": CSRF, **data},
                              follow_redirects=True).get_data(as_text=True)
        ident = str(self.agent()["id"])
        self.assertIn("informe o MAC", send(acao="energia", id=ident, power_auto="1"))
        self.assertIn("12 dígitos", send(acao="energia", id=ident, wol_mac="xyz"))
        self.assertIn("sem http", send(acao="energia", id=ident, wol_host="http://casa"))
        page = send(acao="energia", id=ident, power_auto="1", idle_minutes="45", wol_mac="F0-00-00-00-00-01",
                    wol_host="casa.example", wol_port="1279")
        self.assertIn("Energia do broadcaster notebook salva", page)
        row = self.agent()
        self.assertEqual((row["power_auto"], row["idle_minutes"], row["wol_mac"], row["wol_host"], row["wol_port"]),
                         (1, 45, "f0:00:00:00:00:01", "casa.example", 1279))
        with mock.patch("app.broadcaster.threading.Thread") as thread:
            self.assertIn("Ligando o broadcaster", send(acao="ligar", id=ident))
        self.assertEqual(thread.call_count, 1)
        # Novo, já com a energia; gerar outro token de um da lista não mexe nela.
        send(acao="agente", novo="sala", power_auto="1", wol_mac="f00000000002", wol_host="10.0.0.1", wol_port="9")
        send(acao="agente", nome="notebook")
        rows = {r["name"]: r for r in self.rows("SELECT * FROM broadcast_agents")}
        self.assertEqual((rows["sala"]["power_auto"], rows["sala"]["wol_mac"]), (1, "f0:00:00:00:00:02"))
        self.assertEqual(rows["notebook"]["wol_port"], 1279)

    # --- melhores momentos ------------------------------------------------------------

    def send_highlights(self, bid, video=None, token=TOKEN, bom=False, **meta):
        data = {"meta": ("\ufeff" if bom else "") + json.dumps(meta)}  # bom: como o agente (PowerShell 5.1) grava
        if video is not None:
            data["video"] = (io.BytesIO(video), "melhores-momentos.mp4", "video/mp4")
        reply = self.app.test_client().post("/api/broadcaster/destaques/%d" % bid, data=data,
                                            headers={"Authorization": "Bearer " + token},
                                            content_type="multipart/form-data")
        return reply.status_code, reply.get_json()

    def highlights(self):
        return self.rows("SELECT * FROM broadcast_highlights ORDER BY id")

    def stored(self):
        folder = Path(self.app.config["HIGHLIGHTS_DIR"])
        return sorted(p.name for p in folder.iterdir()) if folder.exists() else []

    def test_the_goals_for_the_highlights_captions(self):
        self.make_tournament()
        scorers = ([["Rivaldo", 28, "Redonda"], ["Gol contra", 36, "Cannavaro", "og"], ["#8", 61, ""]],
                   [["Del Piero", 62, "", "pen"]])
        self.post(state(goals=(3, 1), scorers=scorers, kickoff=5000, frame=8000, pens=(4, 3)))
        self.session()
        bid = self.poll()[1]["jobs"][0]["id"]
        client = self.app.test_client()
        self.assertEqual(client.get("/api/broadcaster/destaques/%d/gols" % bid).status_code, 401)
        reply = client.get("/api/broadcaster/destaques/%d/gols" % bid, headers={"Authorization": "Bearer " + TOKEN})
        self.assertEqual(reply.get_json()["sides"], [
            [{"scorer": "Rivaldo 28'", "assist": "Assistência: Redonda"},
             {"scorer": "Gol contra de Cannavaro 36'", "assist": ""},
             {"scorer": "Número 8 61'", "assist": ""}],
            [{"scorer": "Del Piero 62' (pênalti)", "assist": ""}]])
        self.assertEqual(reply.get_json()["pens"], [4, 3])
        self.assertEqual(reply.get_json()["score"], [3, 1])
        self.assertEqual(client.get("/api/broadcaster/destaques/999/gols",
                                    headers={"Authorization": "Bearer " + TOKEN}).status_code, 404)

    def test_highlights_from_the_agent_to_the_admins_card(self):
        self.make_tournament()
        self.post(state(kickoff=5000, frame=8000))
        self.session()
        job = self.poll()[1]["jobs"][0]
        # O que vai escrito no vídeo: os jogadores, o contexto, os times (LOCAL, VISITA) e o site.
        hl = job["highlight"]
        self.assertEqual((hl["title"], hl["context"], hl["site"]),
                         ("TIERES x ANDERSHOW", "Euro WE Camp - Final: Ida", "we2002.example"))
        self.assertEqual(len(hl["teams"]), 2)
        self.assertEqual(hl["players"], ["TIERES", "ANDERSHOW"])
        bid = job["id"]
        live_id = self.rows("SELECT id FROM live_matches")[0]["id"]
        mp4 = b"\x00\x00\x00\x18ftypmp42" + b"x" * 5000

        self.assertEqual(self.send_highlights(bid, mp4, token="errado")[0], 401)
        self.assertEqual(self.send_highlights(999, mp4)[0], 404)
        self.assertEqual(self.send_highlights(bid, mp4, goals=3, duration=95.4, cuts=2), (200, {"ok": 1}))
        row = self.highlights()[0]
        self.assertEqual((row["live_match_id"], row["goals"], row["duration"], row["size"], row["error"]),
                         (live_id, 3, 95.4, len(mp4), ""))
        self.assertEqual(self.stored(), [row["stored_name"]])
        expires = datetime.fromisoformat(row["expires_at"]) - datetime.fromisoformat(row["created_at"])
        self.assertEqual(expires, timedelta(hours=48))

        # Só o administrador vê (e baixa) os melhores momentos.
        self.assertNotIn("Melhores momentos", self.cards())
        admin = self.admin()
        html = self.cards(admin)
        self.assertIn("Melhores momentos: 3 gols, 1:35", html)
        self.assertIn("Baixar vídeo", html)
        url = "/ao-vivo/%d/melhores-momentos" % live_id
        self.assertEqual(self.app.test_client().get(url).status_code, 302)  # o login
        reply = admin.get(url)
        self.assertEqual((reply.status_code, reply.mimetype, reply.data), (200, "video/mp4", mp4))
        reply.close()
        reply = admin.get(url + "?baixar=1")
        self.assertIn("attachment; filename=melhores-momentos-%d.mp4" % live_id, reply.headers["Content-Disposition"])
        reply.close()

        # Um arquivo que não é MP4, ou um erro da montagem, não apaga o vídeo que já veio.
        self.assertEqual(self.send_highlights(bid, b"nada disso" * 10, goals=1), (200, {"ok": 1, "kept": 1}))
        self.assertEqual(self.send_highlights(bid, error="o ffmpeg falhou"), (200, {"ok": 1, "kept": 1}))
        self.assertEqual(self.highlights()[0]["goals"], 3)
        # Um vídeo novo (a reprise, a parte depois do Reconectar) substitui o anterior.
        old = self.highlights()[0]["stored_name"]
        self.assertEqual(self.send_highlights(bid, mp4 + b"y", goals=4, duration=120)[1], {"ok": 1})
        row = self.highlights()[0]
        self.assertEqual((row["goals"], len(self.highlights())), (4, 1))
        self.assertNotEqual(row["stored_name"], old)
        self.assertEqual(self.stored(), [row["stored_name"]])

        # 48 h depois: o vídeo e a linha somem (na consulta do agente).
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE broadcast_highlights SET expires_at = ?", (_ago(1),))
            db.commit()
        self.assertNotIn("Melhores momentos", self.cards(admin))
        self.assertEqual(admin.get(url).status_code, 404)
        self.poll()
        self.assertEqual((self.highlights(), self.stored()), ([], []))

    def test_highlights_that_failed_show_the_error(self):
        self.make_tournament()
        self.post(state(kickoff=5000, frame=8000))
        self.session()
        bid = self.poll()[1]["jobs"][0]["id"]
        self.assertEqual(self.send_highlights(bid, error="o ffmpeg falhou (1): sem memória")[1], {"ok": 1})
        row = self.highlights()[0]
        self.assertEqual((row["stored_name"], row["error"]), ("", "o ffmpeg falhou (1): sem memória"))
        html = self.cards(self.admin())
        self.assertIn("Melhores momentos: falhou", html)
        self.assertIn("o ffmpeg falhou (1): sem memória", html)
        self.assertNotIn("Baixar vídeo", html)
        # Sem vídeo nem erro: o agente não mandou o vídeo.
        self.assertEqual(self.send_highlights(bid, goals=2)[1], {"ok": 1})
        self.assertEqual(self.highlights()[0]["error"], "O agente não enviou o vídeo.")


class FakeTikTok:
    """O TikTok dos testes: responde cada chamada de app.tiktok._request e guarda todas."""

    def __init__(self, fail_reason=None):
        self.calls, self.fail_reason, self.scope = [], fail_reason, "user.info.basic,video.upload"

    def __call__(self, method, url, headers=None, body=None, timeout=120):
        path = url.replace("https://open.tiktokapis.com", "")
        payload = body if method == "PUT" else (json.loads(body) if body and body[:1] == b"{" else body)
        self.calls.append((method, path, headers or {}, payload))
        ok = {"code": "ok", "message": ""}
        if path == "/v2/oauth/token/":
            return 200, json.dumps({"access_token": "acesso-%d" % len(self.calls), "refresh_token": "renova",
                                    "expires_in": 86400, "refresh_expires_in": 31536000, "open_id": "abc",
                                    "scope": self.scope})
        if path.startswith("/v2/user/info/"):
            return 200, json.dumps({"data": {"user": {"display_name": "WE Camp"}}, "error": ok})
        if path == "/v2/post/publish/inbox/video/init/":
            return 200, json.dumps({"data": {"publish_id": "v_pub_1", "upload_url": "https://upload.example/v"}, "error": ok})
        if method == "PUT":
            return 201, ""
        if path == "/v2/post/publish/status/fetch/":
            data = {"status": "FAILED", "fail_reason": self.fail_reason} if self.fail_reason else {"status": "SEND_TO_USER_INBOX"}
            return 200, json.dumps({"data": data, "error": ok})
        return 404, "{}"

    def paths(self):
        return [path for _, path, _, _ in self.calls]


class _Inline:
    """threading.Thread que roda na hora (o envio ao TikTok, nos testes)."""

    def __init__(self, target, args=(), daemon=None):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


class TikTokTest(unittest.TestCase):
    # Os ajudantes dos testes do broadcaster (sem herdar os testes deles).
    tearDown, token, post = BroadcasterTest.tearDown, BroadcasterTest.token, BroadcasterTest.post
    rows, admin, cards = BroadcasterTest.rows, BroadcasterTest.admin, BroadcasterTest.cards
    make_tournament, session, poll = BroadcasterTest.make_tournament, BroadcasterTest.session, BroadcasterTest.poll
    send_highlights, highlights = BroadcasterTest.send_highlights, BroadcasterTest.highlights
    stored = BroadcasterTest.stored

    def setUp(self):
        BroadcasterTest.setUp(self)
        self.fake = FakeTikTok()
        for target, value in (("app.tiktok._request", self.fake), ("app.tiktok.threading.Thread", _Inline)):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def connect(self, admin):
        self.app.config.update(TIKTOK_CLIENT_KEY="chave", TIKTOK_CLIENT_SECRET="segredo")
        reply = admin.post("/admin/transmissoes/tiktok/conectar", data={"csrf_token": CSRF})
        self.assertTrue(reply.headers["Location"].startswith("https://www.tiktok.com/v2/auth/authorize/"))
        state = reply.headers["Location"].split("state=")[1]
        return admin.get("/admin/transmissoes/tiktok/retorno?code=c0d1g0&state=" + state)

    def video(self):
        self.make_tournament()
        self.post(state(kickoff=5000, frame=8000))
        self.session()
        return self.poll()[1]["jobs"][0]["id"]

    def test_connect_the_account_and_the_video_goes_by_itself(self):
        admin = self.admin()
        self.assertIn("Falta o app do TikTok", admin.get("/admin/transmissoes").get_data(as_text=True))
        # Um retorno que não veio do "Conectar" desta sessão é recusado.
        self.app.config.update(TIKTOK_CLIENT_KEY="chave", TIKTOK_CLIENT_SECRET="segredo")
        admin.get("/admin/transmissoes/tiktok/retorno?code=x&state=forjado")
        self.assertEqual(self.fake.calls, [])
        self.connect(admin)
        page = admin.get("/admin/transmissoes").get_data(as_text=True)
        self.assertIn("Conta conectada: <strong>WE Camp</strong>", page)
        token_call = self.fake.calls[0]
        self.assertIn(b"grant_type=authorization_code", token_call[3])
        self.assertIn(b"redirect_uri=https%3A%2F%2Fwe2002.example%2Fadmin%2Ftransmissoes%2Ftiktok%2Fretorno", token_call[3])

        bid = self.video()
        mp4 = b"\x00\x00\x00\x18ftypmp42" + b"x" * 5000
        self.fake.calls.clear()
        self.assertEqual(self.send_highlights(bid, mp4, goals=3, duration=95.4)[1], {"ok": 1})
        # Como rascunho (inbox), igual ao "Enviar ao meu TikTok" do jogador: sem post_info (o Direct Post
        # de um app sem auditoria só publica em conta privada).
        self.assertEqual(self.fake.paths(), ["/v2/post/publish/inbox/video/init/", "https://upload.example/v",
                                             "/v2/post/publish/status/fetch/"])
        init = self.fake.calls[0][3]
        self.assertEqual(init, {"source_info": {"source": "FILE_UPLOAD", "video_size": len(mp4), "chunk_size": len(mp4),
                                                "total_chunk_count": 1}})
        put = self.fake.calls[1]
        self.assertEqual((put[2]["Content-Range"], put[3]), ("bytes 0-%d/%d" % (len(mp4) - 1, len(mp4)), mp4))
        row = self.highlights()[0]
        self.assertEqual((row["tiktok_status"], row["tiktok_publish_id"], row["tiktok_error"]), ("sent", "v_pub_1", ""))
        # A legenda continua pronta (Instagram, Threads, Facebook); no TikTok, ela vai no app.
        self.assertTrue(row["tiktok_caption"].startswith(
            "Melhores momentos: TIERES x ANDERSHOW - Euro WE Camp - Final: Ida | WE Camp"))
        self.assertIn("TikTok: enviado como rascunho", self.cards(admin))

        # Um vídeo novo da mesma partida (a reprise) não vai de novo sozinho.
        self.fake.calls.clear()
        self.send_highlights(bid, mp4 + b"y", goals=4, duration=120)
        self.assertEqual(self.fake.calls, [])

    def test_a_refused_video_can_be_sent_again_from_the_card(self):
        admin = self.admin()
        self.connect(admin)
        self.fake.fail_reason = "file_format_check_failed"
        bid = self.video()
        self.send_highlights(bid, b"\x00\x00\x00\x18ftypmp42" + b"x" * 5000, goals=1, duration=30)
        row = self.highlights()[0]
        self.assertEqual((row["tiktok_status"], row["tiktok_error"]),
                         ("failed", "o TikTok recusou o vídeo: file_format_check_failed"))
        html = self.cards(admin)
        self.assertIn("Enviar de novo ao TikTok", html)
        self.assertNotIn("Enviar de novo ao TikTok", self.cards())  # só o administrador

        # O token vencido é renovado antes do envio.
        with self.app.app_context():
            data = json.loads(get_db().execute("SELECT value FROM site_settings WHERE key = 'tiktok'").fetchone()[0])
            data["expires_at"] = _ago(1)
            set_setting("tiktok", json.dumps(data))
        self.fake.fail_reason, self.fake.calls[:] = None, []
        live_id = row["live_match_id"]
        admin.post("/ao-vivo/%d/tiktok" % live_id, data={"csrf_token": CSRF})
        self.assertEqual(self.fake.paths()[0], "/v2/oauth/token/")
        self.assertIn(b"grant_type=refresh_token", self.fake.calls[0][3])
        self.assertEqual(self.highlights()[0]["tiktok_status"], "sent")
        # Enviado: o card não oferece de novo, e o endereço recusa.
        self.assertIn("TikTok: enviado como rascunho", self.cards(admin))
        self.fake.calls.clear()
        admin.post("/ao-vivo/%d/tiktok" % live_id, data={"csrf_token": CSRF})
        self.assertEqual(self.fake.calls, [])

    def test_disconnected_or_automatic_off_sends_nothing(self):
        admin = self.admin()
        self.connect(admin)
        admin.post("/admin/transmissoes/tiktok", data={"csrf_token": CSRF})  # sem "auto"
        bid = self.video()
        self.fake.calls.clear()
        self.send_highlights(bid, b"\x00\x00\x00\x18ftypmp42" + b"x" * 5000, goals=1, duration=30)
        self.assertEqual((self.fake.calls, self.highlights()[0]["tiktok_status"]), ([], ""))
        self.assertIn("Enviar ao TikTok", self.cards(admin))
        admin.post("/admin/transmissoes/tiktok", data={"csrf_token": CSRF, "acao": "desconectar"})
        self.assertEqual(self.fake.paths(), ["/v2/oauth/revoke/"])
        self.assertIn("Conectar a conta do TikTok", admin.get("/admin/transmissoes").get_data(as_text=True))
        self.assertNotIn("Enviar ao TikTok", self.cards(admin))

    def test_the_account_connected_for_direct_post_must_reconnect(self):
        admin = self.admin()
        # Conectar sem a permissão do rascunho: recusado.
        self.fake.scope = "user.info.basic,video.publish"
        self.connect(admin)
        self.assertIn("não deu a permissão de enviar vídeos (video.upload)",
                      admin.get("/admin/transmissoes").get_data(as_text=True))
        self.assertIn("Conectar a conta do TikTok", admin.get("/admin/transmissoes").get_data(as_text=True))
        # A conta conectada antes da troca (só video.publish, como a de produção): não envia nada e pede para reconectar.
        with self.app.app_context():
            set_setting("tiktok", json.dumps({"access_token": "velho", "refresh_token": "renova", "expires_at": _ago(-3600),
                                              "scope": "user.info.basic,video.publish", "name": "WE Camp", "auto": True,
                                              "privacy": "SELF_ONLY", "privacy_options": ["SELF_ONLY"]}))
        page = admin.get("/admin/transmissoes").get_data(as_text=True)
        self.assertIn("Reconectar a conta do TikTok", page)
        self.assertIn("Conta conectada: <strong>WE Camp</strong>", page)
        bid = self.video()
        self.fake.calls.clear()
        self.send_highlights(bid, b"\x00\x00\x00\x18ftypmp42" + b"x" * 5000, goals=1, duration=30)
        self.assertEqual((self.fake.calls, self.highlights()[0]["tiktok_status"]), ([], ""))
        self.assertNotIn("Enviar ao TikTok", self.cards(admin))
        live_id = self.highlights()[0]["live_match_id"]
        reply = admin.post("/ao-vivo/%d/tiktok" % live_id, data={"csrf_token": CSRF}, follow_redirects=True)
        self.assertIn("Reconecte a conta do TikTok", reply.get_data(as_text=True))
        self.assertEqual(self.fake.calls, [])
        # Reconectada com video.upload: o botão volta, o envio é como rascunho e o "auto" foi mantido.
        self.fake.scope = "user.info.basic,video.upload"
        self.connect(admin)
        page = admin.get("/admin/transmissoes").get_data(as_text=True)
        self.assertNotIn("Reconectar a conta do TikTok", page)
        self.assertIn('name="auto" value="1" checked', page)
        self.assertIn("Enviar ao TikTok", self.cards(admin))
        self.fake.calls.clear()
        admin.post("/ao-vivo/%d/tiktok" % live_id, data={"csrf_token": CSRF})
        self.assertEqual(self.fake.paths()[0], "/v2/post/publish/inbox/video/init/")
        self.assertEqual(self.highlights()[0]["tiktok_status"], "sent")

    def test_chunks_follow_the_tiktok_rules(self):
        from app.tiktok import CHUNK, _chunks
        mb = 1024 ** 2
        self.assertEqual(_chunks(4 * mb), (4 * mb, 1))      # abaixo de 5 MB: um pedaço só
        self.assertEqual(_chunks(15 * mb), (CHUNK, 1))      # o último leva o resto (até 2x o pedaço)
        self.assertEqual(_chunks(62 * mb), (CHUNK, 6))


class LegalPagesTest(unittest.TestCase):
    tearDown = base.LiveMatchesTest.tearDown

    def setUp(self):
        base.LiveMatchesTest.setUp(self)
        self.app.config["PUBLIC_URL"] = "https://we2002.example"

    def test_terms_and_privacy_are_public_and_linked_in_the_footer(self):
        client = self.app.test_client()
        for url, title in (("/termos", "Termos de Uso"), ("/privacidade", "Política de Privacidade")):
            reply = client.get(url)
            html = reply.get_data(as_text=True)
            self.assertEqual(reply.status_code, 200)
            self.assertIn("<h1>%s</h1>" % title, html)
            self.assertIn('href="/termos"', html)
            self.assertIn('href="/privacidade"', html)
        self.assertIn("we2002.example", client.get("/termos").get_data(as_text=True))
        self.assertIn("TikTok", client.get("/privacidade").get_data(as_text=True))

    def test_tiktok_site_verification_file(self):
        client = self.app.test_client()
        reply = client.get("/tiktokuALWNtsqY8yRx6psKlroO0berCmoyeK6.txt")
        self.assertEqual((reply.status_code, reply.mimetype), (200, "text/plain"))
        self.assertEqual(reply.data, b"tiktok-developers-site-verification=uALWNtsqY8yRx6psKlroO0berCmoyeK6")
        self.assertEqual(client.get("/tiktokOUTRO.txt").status_code, 404)


G = "graph.facebook.com/v27.0"


class FakeInstagram:
    """O Instagram dos testes: responde cada chamada de app.instagram._request e guarda todas."""

    def __init__(self):
        self.calls, self.container_status = [], "FINISHED"
        self.accounts = [{"id": "1784", "username": "wecamp"}]

    def __call__(self, method, url, body=None, timeout=120):
        from urllib.parse import parse_qs, urlsplit
        parts = urlsplit(url)
        params = {k: v[0] for k, v in parse_qs(body.decode() if body else parts.query).items()}
        path = parts.netloc + parts.path
        self.calls.append((method, path, params))
        if params.get("access_token") == "revogado":
            return 400, json.dumps({"error": {"message": "Error validating access token", "code": 190}})
        if path == G + "/oauth/access_token":
            return 200, json.dumps({"access_token": "suat", "token_type": "bearer"})
        if path == G + "/me/assigned_instagram_accounts":
            return 200, json.dumps({"data": self.accounts})
        if path == G + "/1784/media":
            return 200, json.dumps({"id": "c-55"})
        if path == G + "/c-55":
            return 200, json.dumps({"status_code": self.container_status, "status": "Error: video too long"})
        if path == G + "/1784/media_publish":
            return 200, json.dumps({"id": "m-77"})
        if path == G + "/m-77":
            return 200, json.dumps({"permalink": "https://www.instagram.com/reel/ABC/"})
        return 400, json.dumps({"error": {"message": "unknown path " + path, "code": 100}})

    def paths(self):
        return [path for _, path, _ in self.calls]


class InstagramTest(unittest.TestCase):
    tearDown, token, post = BroadcasterTest.tearDown, BroadcasterTest.token, BroadcasterTest.post
    rows, admin, cards = BroadcasterTest.rows, BroadcasterTest.admin, BroadcasterTest.cards
    make_tournament, session, poll = BroadcasterTest.make_tournament, BroadcasterTest.session, BroadcasterTest.poll
    send_highlights, highlights = BroadcasterTest.send_highlights, BroadcasterTest.highlights
    stored = BroadcasterTest.stored
    video = TikTokTest.video

    def setUp(self):
        BroadcasterTest.setUp(self)
        self.fake = FakeInstagram()
        for target, value in (("app.instagram._request", self.fake), ("app.instagram.threading.Thread", _Inline),
                              ("app.instagram.STATUS_WAIT", 0)):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def connect(self, admin):
        self.app.config.update(INSTAGRAM_APP_ID="123", INSTAGRAM_APP_SECRET="segredo", INSTAGRAM_CONFIG_ID="1504")
        reply = admin.post("/admin/transmissoes/instagram/conectar", data={"csrf_token": CSRF})
        location = reply.headers["Location"]
        self.assertTrue(location.startswith("https://www.facebook.com/v27.0/dialog/oauth?"))
        self.assertIn("config_id=1504", location)
        self.assertIn("client_id=123", location)
        state = location.split("state=")[1]
        return admin.get("/admin/transmissoes/instagram/retorno?code=c0d1g0%23_&state=" + state)

    def test_connect_and_the_reel_is_published_by_itself(self):
        admin = self.admin()
        self.assertIn("Falta o app do Instagram", admin.get("/admin/transmissoes").get_data(as_text=True))
        self.connect(admin)
        self.assertEqual(self.fake.paths(), [G + "/oauth/access_token", G + "/me/assigned_instagram_accounts"])
        self.assertEqual(self.fake.calls[0][2]["code"], "c0d1g0")  # sem o "#_" do fim
        self.assertEqual(self.fake.calls[0][2]["redirect_uri"], "https://we2002.example/admin/transmissoes/instagram/retorno")
        self.assertEqual((self.fake.calls[0][2]["client_id"], self.fake.calls[0][2]["client_secret"]), ("123", "segredo"))
        self.assertEqual(self.fake.calls[1][2]["access_token"], "suat")
        self.assertIn("Conta conectada: <strong>@wecamp</strong>", admin.get("/admin/transmissoes").get_data(as_text=True))

        bid = self.video()
        mp4 = b"\x00\x00\x00\x18ftypmp42" + b"x" * 5000
        self.fake.calls.clear()
        self.send_highlights(bid, mp4, bom=True, goals=3, duration=95.4)
        self.assertEqual((self.highlights()[0]["goals"], self.highlights()[0]["duration"]), (3, 95.4))
        self.assertEqual(self.fake.paths(), [G + "/1784/media", G + "/c-55", G + "/1784/media_publish", G + "/m-77"])
        container = self.fake.calls[0][2]
        row = self.highlights()[0]
        self.assertEqual((container["media_type"], container["share_to_feed"], container["access_token"]),
                         ("REELS", "true", "suat"))
        self.assertTrue(container["caption"].startswith("Melhores momentos: TIERES x ANDERSHOW"))
        self.assertEqual(container["video_url"], "https://we2002.example/destaques/%s.mp4" % row["public_token"])
        self.assertEqual((row["instagram_status"], row["instagram_media_id"], row["instagram_url"]),
                         ("sent", "m-77", "https://www.instagram.com/reel/ABC/"))
        self.assertIn("Ver no Instagram", self.cards(admin))
        # Para todos, mesmo sem login: o link do post (e não os botões do administrador).
        public = self.cards()
        self.assertIn('href="https://www.instagram.com/reel/ABC/"', public)
        self.assertNotIn("Baixar vídeo", public)

        # O link secreto entrega o vídeo sem login (é de onde o Instagram busca); outro token, não.
        client = self.app.test_client()
        reply = client.get("/destaques/%s.mp4" % row["public_token"])
        self.assertEqual((reply.status_code, reply.data), (200, mp4))
        reply.close()
        self.assertEqual(client.get("/destaques/%s.mp4" % ("x" * 32)).status_code, 404)
        # Vencido (48 h): o link some junto.
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE broadcast_highlights SET expires_at = ?", (_ago(1),))
            db.commit()
        self.assertEqual(client.get("/destaques/%s.mp4" % row["public_token"]).status_code, 404)
        # Na limpeza, o vídeo sai, mas a linha publicada fica: o "Ver no Instagram" continua no card.
        self.poll()
        kept = self.highlights()
        self.assertEqual((len(kept), kept[0]["stored_name"], kept[0]["public_token"]), (1, "", ""))
        self.assertEqual(self.stored(), [])
        self.assertIn('href="https://www.instagram.com/reel/ABC/"', self.cards())
        admin_cards = self.cards(admin)
        self.assertIn("Ver no Instagram", admin_cards)
        self.assertNotIn("Baixar vídeo", admin_cards)

    def test_a_refused_reel_shows_the_error_and_can_go_again(self):
        admin = self.admin()
        self.connect(admin)
        self.fake.container_status = "ERROR"
        bid = self.video()
        self.send_highlights(bid, b"\x00\x00\x00\x18ftypmp42" + b"x" * 5000, goals=1, duration=30)
        row = self.highlights()[0]
        self.assertEqual((row["instagram_status"], row["instagram_error"]),
                         ("failed", "o Instagram recusou o vídeo: Error: video too long"))
        self.assertIn("Enviar de novo ao Instagram", self.cards(admin))
        self.fake.container_status, self.fake.calls[:] = "FINISHED", []
        admin.post("/ao-vivo/%d/instagram" % row["live_match_id"], data={"csrf_token": CSRF})
        self.assertEqual(self.fake.paths()[0], G + "/1784/media")
        self.assertEqual(self.highlights()[0]["instagram_status"], "sent")

    def test_no_instagram_account_chosen_and_a_revoked_token(self):
        admin = self.admin()
        self.fake.accounts = []
        self.connect(admin)
        page = admin.get("/admin/transmissoes").get_data(as_text=True)
        self.assertIn("nenhuma conta do Instagram foi escolhida", page)
        self.assertNotIn("Conta conectada", page)
        self.fake.accounts = [{"id": "1784", "username": "wecamp"}]
        self.connect(admin)
        # A Meta revogou o token (código 190): o card mostra a falha pedindo para conectar de novo.
        with self.app.app_context():
            data = json.loads(get_db().execute("SELECT value FROM site_settings WHERE key = 'instagram'").fetchone()[0])
            data["access_token"] = "revogado"
            set_setting("instagram", json.dumps(data))
        bid = self.video()
        self.send_highlights(bid, b"\x00\x00\x00\x18ftypmp42" + b"x" * 5000, goals=1, duration=30)
        row = self.highlights()[0]
        self.assertEqual(row["instagram_status"], "failed")
        self.assertIn("conecte a conta do Instagram de novo", row["instagram_error"])

    def test_automatic_off_shows_the_button_and_expired_asks_to_reconnect(self):
        admin = self.admin()
        self.connect(admin)
        admin.post("/admin/transmissoes/instagram", data={"csrf_token": CSRF})  # sem "auto"
        bid = self.video()
        self.fake.calls.clear()
        self.send_highlights(bid, b"\x00\x00\x00\x18ftypmp42" + b"x" * 5000, goals=1, duration=30)
        self.assertEqual(self.fake.calls, [])
        self.assertIn("Enviar ao Instagram", self.cards(admin))
        with self.app.app_context():
            data = json.loads(get_db().execute("SELECT value FROM site_settings WHERE key = 'instagram'").fetchone()[0])
            data["expires_at"] = _ago(1)
            set_setting("instagram", json.dumps(data))
        self.assertIn("venceu: conecte a conta de novo", admin.get("/admin/transmissoes").get_data(as_text=True))

    def test_old_highlights_table_gets_the_instagram_columns(self):
        from app.db import migrate_db
        with self.app.app_context():
            db = get_db()
            db.execute("DROP TABLE broadcast_highlights")
            db.execute("CREATE TABLE broadcast_highlights (id INTEGER PRIMARY KEY, live_match_id INTEGER NOT NULL UNIQUE, "
                       "broadcast_id INTEGER, stored_name TEXT NOT NULL DEFAULT '', size INTEGER NOT NULL DEFAULT 0, "
                       "duration REAL NOT NULL DEFAULT 0, goals INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '', "
                       "created_at TEXT NOT NULL, expires_at TEXT NOT NULL, tiktok_caption TEXT NOT NULL DEFAULT '', "
                       "tiktok_status TEXT NOT NULL DEFAULT '', tiktok_error TEXT NOT NULL DEFAULT '', "
                       "tiktok_publish_id TEXT NOT NULL DEFAULT '', tiktok_at TEXT NOT NULL DEFAULT '')")
            db.commit()
            migrate_db()
            columns = {c["name"] for c in get_db().execute("PRAGMA table_info(broadcast_highlights)")}
        self.assertTrue({"public_token", "instagram_status", "instagram_error", "instagram_media_id", "instagram_url",
                         "instagram_at"} <= columns)
