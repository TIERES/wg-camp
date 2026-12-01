"""Convite para a partida e Central de mensagens (tournament/messages.py): as
regras (mensagem, datas, 24 h, confirmação), a ida e a volta na mesma conversa,
os e-mails, as telas (Seus jogos pendentes, jogo, Meus jogos, aba Mensagens) e
as abas por fase na aba Jogos."""
import json
import random
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.db import get_db, init_db, now
from app.tournament import formats, messages, store
from app.tournament.store import TournamentError
from tests.test_tournament_store import add_player, make_app

CSRF = "test-csrf"
TEXT = "Vamos jogar a nossa partida? Estou livre quinta à noite."


def later(hours):
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).replace(microsecond=0).isoformat()


def day(offset):
    return (messages.today() + timedelta(days=offset)).isoformat()


class Base(unittest.TestCase):
    """Copa com 2 grupos de 4, grupos em ida e volta: cada dupla do grupo tem 2 jogos."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = make_app(Path(self.temp.name))
        with self.app.app_context():
            init_db()
            db = get_db()
            self.players = [add_player(db, f"jog{i}") for i in range(10)]
            self.nick = {pid: f"jog{i}" for i, pid in enumerate(self.players)}
            game = db.execute("SELECT id FROM game_titles WHERE is_active = 1 ORDER BY id LIMIT 1").fetchone()[0]
            cfg = formats.normalize("world_cup", {"groups": "2", "qualifiers": "2", "group_legs": "2"})
            self.tid = db.execute(
                "INSERT INTO tournaments (slug, name, game_title_id, organizer_id, format, status, max_players, "
                "settings_json, ends_on, created_at, updated_at) VALUES ('copa-msg', 'Copa Mensagens', ?, ?, "
                "'world_cup', 'registration', 8, ?, ?, ?, ?)",
                (game, self.players[0], json.dumps(cfg), day(20), now(), now())).lastrowid
            for pid in self.players[1:9]:
                store.enroll(db, store.get_tournament(db, self.tid), pid, f"Time {pid}")
            store.start(db, store.get_tournament(db, self.tid), random.Random(5))
            db.commit()
            # Uma dupla do grupo: o primeiro jogo dela e as duas inscrições.
            self.match = db.execute("SELECT * FROM tournament_matches ORDER BY round, id LIMIT 1").fetchone()
            entries = {row["id"]: row["player_id"] for row in store.entries_of(db, self.tid)}
            self.home, self.away = self.match["home_entry_id"], self.match["away_entry_id"]
            self.home_player, self.away_player = entries[self.home], entries[self.away]
            # Alguém de fora da dupla (do mesmo grupo ou não).
            self.third = next(e for e in entries if e not in (self.home, self.away))
            self.third_player = entries[self.third]

    def tearDown(self):
        self.temp.cleanup()


class MessagesStoreTest(Base):
    def setUp(self):
        super().setUp()
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.db = get_db()

    def tearDown(self):
        self.db.close()
        self.ctx.pop()
        super().tearDown()

    def t(self):
        return store.get_tournament(self.db, self.tid)

    def entry(self, entry_id):
        return self.db.execute("SELECT * FROM tournament_entries WHERE id = ?", (entry_id,)).fetchone()

    def thread(self, me):
        return messages.thread_for_match(self.db, self.t(), self.match, me)

    def invite(self, entry_id, date_from=None, date_to=None, text=TEXT, at=None):
        message_id = messages.invite(self.db, self.t(), self.match["id"], self.entry(entry_id), date_from, date_to,
                                     text, at=at)
        self.db.commit()
        return message_id

    def test_text_and_dates_are_checked(self):
        bad = [((None, None), "curto"), ((None, None), "  " + "x" * 9 + "  "), ((None, None), "x" * 501),
               ((day(-1), None), TEXT), ((None, day(21)), TEXT), ((day(5), day(3)), TEXT), (("31/12", None), TEXT)]
        for dates, text in bad:
            with self.assertRaises(TournamentError):
                messages.invite(self.db, self.t(), self.match["id"], self.entry(self.home), *dates, text)
            self.db.rollback()
        self.assertEqual(self.thread(self.home)["status"], "none")
        self.invite(self.home, day(0), day(20), text="  " + "y" * 10 + "  ")
        row = self.db.execute("SELECT * FROM tournament_messages").fetchone()
        self.assertEqual((row["body"], row["date_from"], row["date_to"], row["kind"]), ("y" * 10, day(0), day(20), "invite"))
        self.assertEqual((row["entry_a"], row["entry_b"]), messages.pair(self.home, self.away))

    def test_one_thread_for_both_legs(self):
        th = self.thread(self.home)
        self.assertEqual(len(th["open"]), 2)
        self.assertEqual(sorted(th["labels"].values()), ["Ida", "Volta"])
        other_leg = next(m for m in th["open"] if m["id"] != self.match["id"])
        self.invite(self.home, day(1), None)
        # Pelo outro jogo (a volta), é a mesma conversa.
        again = messages.thread_for_match(self.db, self.t(), other_leg, self.away)
        self.assertEqual(again["key"], th["key"])
        self.assertTrue(again["can_accept"])

    def test_resend_after_24_hours_or_a_reply(self):
        self.invite(self.home)
        mine = self.thread(self.home)
        self.assertFalse(mine["can_invite"])
        self.assertIsNotNone(mine["invite_after"])
        with self.assertRaisesRegex(TournamentError, "liberado em"):
            self.invite(self.home)
        self.db.rollback()
        # 24 h depois, pode convidar de novo.
        self.assertTrue(messages.thread_for_match(self.db, self.t(), self.match, self.home, later(24.1))["can_invite"])
        self.invite(self.home, at=later(24.1))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM tournament_messages").fetchone()[0], 2)

    def test_reply_unlocks_the_inviter(self):
        self.invite(self.home)
        # O adversário propõe outra data: quem convidou já pode responder.
        theirs = self.thread(self.away)
        self.assertTrue(theirs["can_invite"] and theirs["can_accept"] and theirs["replying"])
        self.invite(self.away, day(2), day(2))
        mine = self.thread(self.home)
        self.assertTrue(mine["can_invite"] and mine["can_accept"])
        self.assertFalse(self.thread(self.away)["can_accept"])  # não confirma o próprio convite
        with self.assertRaises(TournamentError):
            messages.accept(self.db, self.t(), self.match["id"], self.entry(self.away))
        self.db.rollback()
        messages.accept(self.db, self.t(), self.match["id"], self.entry(self.home), "Fechado, às 21h!")
        self.db.commit()
        th = self.thread(self.home)
        self.assertEqual(th["status"], "accepted")
        self.assertEqual((th["answer"]["date_from"], th["answer"]["body"]), (day(2), "Fechado, às 21h!"))
        self.assertFalse(th["can_accept"])
        self.assertTrue(th["can_invite"])  # outra data: o convite dele (o 1º) já foi respondido

    def test_only_the_two_players_while_there_are_games(self):
        with self.assertRaisesRegex(TournamentError, "Só os jogadores"):
            self.invite(self.third)
        self.db.rollback()
        for m in messages.pair_matches(self.db, self.match["stage_id"], self.home, self.away):
            store.record_result(self.db, self.t(), m["id"], 1, 0)
        self.db.commit()
        self.assertFalse(self.thread(self.home)["active"])
        with self.assertRaisesRegex(TournamentError, "não tem mais jogos"):
            self.invite(self.home)

    def test_end_date_passed_means_no_dates(self):
        self.db.execute("UPDATE tournaments SET ends_on = ? WHERE id = ?", (day(-1), self.tid))
        self.assertEqual(messages.date_bounds(self.t()), (None, None))
        with self.assertRaisesRegex(TournamentError, "sem datas"):
            self.invite(self.home, day(0), None)
        self.db.rollback()
        self.db.execute("UPDATE tournaments SET ends_on = ? WHERE id = ?", (day(-1), self.tid))
        self.invite(self.home)
        self.db.execute("UPDATE tournaments SET ends_on = NULL WHERE id = ?", (self.tid,))
        self.assertEqual(messages.date_bounds(self.t()), (day(0), None))

    def test_threads_and_summary(self):
        mine = messages.threads(self.db, self.t(), self.home, with_empty=True)
        self.assertEqual(len(mine), 3)  # os 3 adversários do grupo, sem mensagem ainda (Seus jogos pendentes)
        self.assertEqual(messages.threads(self.db, self.t(), self.home), [])  # a Central: só com mensagem
        self.assertEqual(messages.threads(self.db, self.t(), everyone=True), [])
        self.invite(self.home, day(1), day(3))
        everyone = messages.threads(self.db, self.t(), everyone=True)
        self.assertEqual([th["key"] for th in everyone], [self.thread(None)["key"]])
        self.assertEqual(messages.waiting_count(self.db, self.t(), self.away), 1)
        # Quem espera a resposta fica em primeiro.
        self.assertTrue(messages.threads(self.db, self.t(), self.away)[0]["waiting_me"])
        rows = {r["entry_id"]: r for r in messages.summary(self.db, self.t())}
        self.assertEqual((rows[self.home]["sent"], rows[self.home]["open"]), (1, 6))
        self.assertEqual(rows[self.away]["unanswered"], 1)
        self.assertIsNone(rows[self.away]["last_at"])
        # Confronto jogado (ida e volta confirmadas): sai da Central, para todos.
        for m in messages.pair_matches(self.db, self.match["stage_id"], self.home, self.away):
            store.record_result(self.db, self.t(), m["id"], 1, 0)
        self.db.commit()
        self.assertEqual(messages.threads(self.db, self.t(), everyone=True), [])
        self.assertEqual(messages.threads(self.db, self.t(), self.home), [])
        self.assertEqual(len(messages.threads(self.db, self.t(), self.home, with_empty=True)), 2)
        self.assertEqual(sum(r["sent"] for r in messages.summary(self.db, self.t())), 1)  # o resumo continua contando

    def test_period_text(self):
        self.assertEqual(messages.period_text("2026-12-03", "2026-12-05"), "de 03/12/2026 a 05/12/2026")
        self.assertEqual(messages.period_text("2026-12-03", "2026-12-03"), "no dia 03/12/2026")
        self.assertEqual(messages.period_text("2026-12-03", None), "a partir de 03/12/2026")
        self.assertEqual(messages.period_text(None, "2026-12-05"), "até 05/12/2026")
        self.assertEqual(messages.period_text(None, None), "sem data definida")


class MessagesWebTest(Base):
    def client(self, player=None):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["csrf_token"] = CSRF
            if player:
                session["player_id"] = player
        return client

    def mails(self):
        box = self.app.extensions.setdefault("mail_outbox", [])
        sent = [(m["To"], m["Subject"], (m.get_body(("plain",)) or m).get_content()) for m in box]
        box.clear()
        return sent

    def count(self):
        with self.app.app_context():
            return get_db().execute("SELECT COUNT(*) FROM tournament_messages").fetchone()[0]

    def post_invite(self, client, **data):
        form = {"csrf_token": CSRF, "mensagem": TEXT, "voltar": "pendentes", **data}
        return client.post(f"/torneios/copa-msg/jogos/{self.match['id']}/convidar", data=form)

    def test_invite_and_confirm_flow(self):
        home, away = self.client(self.home_player), self.client(self.away_player)
        page = home.get("/torneios/copa-msg").get_data(as_text=True)
        self.assertIn("Seus jogos pendentes", page)
        self.assertIn("Convidar para a partida", page)
        self.assertIn('name="data_inicio" min="%s" max="%s"' % (day(0), day(20)), page)

        response = self.post_invite(home, data_inicio=day(1), data_fim=day(3))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/torneios/copa-msg"))
        [(to, subject, body)] = self.mails()
        self.assertEqual(to, self.nick[self.away_player] + "@x.com")
        self.assertEqual(subject, f"{self.nick[self.home_player]} chamou você para a partida no campeonato "
                                  "Copa Mensagens")
        self.assertIn("Ida: ", body)
        self.assertIn("Volta: ", body)
        self.assertIn("(O convite vale para os 2 jogos.)", body)
        self.assertIn("Quando: de %s a %s" % tuple(messages._br(day(n)) for n in (1, 3)), body)
        self.assertIn(TEXT, body)
        self.assertIn("confirmando a partida ou escolhendo uma nova data", body)
        self.assertRegex(body, r"/torneios/copa-msg\?aba=mensagens#conversa-\d+-\d+-\d+")

        # De novo, logo em seguida: bloqueado por 24 h, sem e-mail.
        self.post_invite(home)
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.mails(), [])
        page = home.get("/torneios/copa-msg").get_data(as_text=True)
        # Seus jogos pendentes: com convite, só o botão "Mensagens" (a conversa na Central).
        key = messages.thread_key(self.match["stage_id"], self.home, self.away)
        self.assertIn(f'<a class="button secondary" href="/torneios/copa-msg?aba=mensagens#conversa-{key}">'
                      'Mensagens</a>', page)
        self.assertNotIn(f'data-dialog="pconvite-{key}"', page)
        self.assertIn('data-dialog="pconvite-', page)  # os outros adversários do grupo, ainda sem convite
        self.assertNotIn("Você convidou", page)  # a frase de situação fica fora do card
        match_page = home.get(f"/torneios/copa-msg/jogos/{self.match['id']}").get_data(as_text=True)
        self.assertIn("Você convidou", match_page)
        self.assertIn("Novo convite a partir de", match_page)

        # O adversário: o número na aba Mensagens, o convite e "Confirmar a partida".
        page = away.get("/torneios/copa-msg").get_data(as_text=True)
        self.assertIn('title="Convites esperando a sua resposta">1</span>', page)
        self.assertIn("espera a sua resposta\">Mensagens</a>", page)  # laranja: a resposta é dele
        self.assertNotIn("Confirmar a partida", page)  # confirma na Central
        mine = away.get("/torneios/meus-jogos").get_data(as_text=True)
        self.assertIn("espera a sua resposta\">Mensagens</a>", mine)
        self.assertIn('<div class="mm-grid">', mine)
        # Com mensagem: o card amarelo (mm-talk) e o adversário no filtro.
        self.assertIn('class="my-match mm-talk" id="jogo-%d"' % self.match["id"], mine)
        self.assertIn('data-kind="talk" data-people="%s"' % self.nick[self.home_player], mine)
        self.assertIn('class="my-match mm-none"', mine)  # os outros jogos, sem mensagem
        self.assertIn('id="filtro-adversario-op-%s"' % self.nick[self.home_player], mine)
        self.assertIn('<option value="talk">Informar o placar · com mensagens</option>', mine)
        center = away.get("/torneios/copa-msg?aba=mensagens").get_data(as_text=True)
        self.assertIn("Central de mensagens", center)
        self.assertIn(TEXT, center)
        self.assertIn("Aguardando você", center)
        self.assertNotIn("Quem está tentando jogar", center)

        response = away.post(f"/torneios/copa-msg/jogos/{self.match['id']}/confirmar-convite",
                             data={"csrf_token": CSRF, "mensagem": "Fechado!", "voltar": "mensagens"})
        self.assertRegex(response.headers["Location"], r"\?aba=mensagens#conversa-")
        [(to, subject, body)] = self.mails()
        self.assertEqual(to, self.nick[self.home_player] + "@x.com")
        self.assertIn("confirmou a partida no campeonato Copa Mensagens", subject)
        self.assertIn("Fechado!", body)
        page = home.get(f"/torneios/copa-msg/jogos/{self.match['id']}").get_data(as_text=True)
        self.assertIn("Combinar a partida", page)
        self.assertIn("Partida combinada", page)

        # Respondido: quem convidou já pode propor outra data (e o assunto diz isso ao adversário? não -
        # a última mensagem é a confirmação dele, então é "chamou você").
        self.post_invite(home)
        self.assertEqual(self.count(), 3)
        self.assertEqual(len(self.mails()), 1)

    def test_counter_proposal_subject(self):
        self.post_invite(self.client(self.home_player))
        self.mails()
        self.post_invite(self.client(self.away_player), data_inicio=day(2))
        [(_, subject, body)] = self.mails()
        self.assertIn("propôs outra data para a partida", subject)
        self.assertIn("Quando: a partir de", body)

    def test_who_sees_the_center(self):
        self.post_invite(self.client(self.home_player))
        self.mails()
        # O organizador: todas as conversas e o resumo.
        center = self.client(self.players[0]).get("/torneios/copa-msg?aba=mensagens").get_data(as_text=True)
        self.assertIn("Quem está tentando jogar", center)
        self.assertIn(TEXT, center)
        self.assertNotIn("Confirmar a partida", center)  # ele só lê
        # Outro inscrito: a Central, sem a conversa dos outros.
        other = self.client(self.third_player).get("/torneios/copa-msg?aba=mensagens").get_data(as_text=True)
        self.assertIn("Central de mensagens", other)
        self.assertNotIn(TEXT, other)
        self.assertIn("Nenhuma conversa ainda", other)  # os jogos dele sem mensagem não aparecem
        self.assertNotIn('class="talk-thread', other)
        # Quem não está no campeonato: sem a aba (volta para a Visão geral).
        outsider = self.client(self.players[9]).get("/torneios/copa-msg?aba=mensagens").get_data(as_text=True)
        self.assertNotIn("Central de mensagens", outsider)
        self.assertNotIn("?aba=mensagens", outsider)
        # Sem login (o link do e-mail): pede o login.
        response = self.client().get("/torneios/copa-msg?aba=mensagens")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/entrar", response.headers["Location"])

    def test_message_is_escaped(self):
        self.post_invite(self.client(self.home_player), mensagem="<script>alert(1)</script> combinado?")
        center = self.client(self.away_player).get("/torneios/copa-msg?aba=mensagens").get_data(as_text=True)
        self.assertNotIn("<script>alert(1)", center)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt; combinado?", center)

    def test_phase_tabs_on_games(self):
        client = self.client(self.home_player)
        page = client.get("/torneios/copa-msg?aba=jogos").get_data(as_text=True)
        self.assertNotIn("data-phase-tabs", page)  # uma fase só
        # As abas trocam sem recarregar (static/js/tab-nav.js troca só o [data-tab-region]).
        self.assertIn("<div data-tab-region>", page)
        self.assertIn("js/tab-nav.js", page)
        self.assertLess(page.index("<div data-tab-region>"), page.index('<nav class="tabs">'))
        with self.app.app_context():
            db = get_db()
            t = store.get_tournament(db, self.tid)
            for m in db.execute("SELECT id FROM tournament_matches ORDER BY id").fetchall():
                store.record_result(db, t, m["id"], 2, 1)
            store.advance(db, store.get_tournament(db, self.tid))
            db.commit()
            groups, knockout = [s["name"] for s in store.stages_of(db, self.tid)]
        page = client.get("/torneios/copa-msg?aba=jogos").get_data(as_text=True)
        self.assertIn("data-phase-tabs", page)
        tabs = re.findall(r'<a role="tab"[^>]*aria-selected="(true|false)"[^>]*>([^<]+)</a>', page)
        self.assertEqual(tabs, [("false", groups), ("true", knockout)])  # abre na fase em andamento
        self.assertRegex(page, r'data-phase-panel="1" hidden')
        # Um filtro por fase, embaixo do título, só com quem joga nela; os grupos em cards por rodada,
        # cada um com o seu Ida/Volta (grupos em ida e volta).
        self.assertEqual(page.count('id="filtro-jogador-1-op-'), 8)
        self.assertEqual(page.count('id="filtro-jogador-2-op-'), 4)
        self.assertIn('name="jogador-2" value=""', page)
        self.assertIn('class="round-grid"', page)
        self.assertIn('aria-label="Escolher os jogos da Rodada 3"', page)
        self.assertNotIn("Rodada 4", page.split('data-phase-panel="2"')[0])  # 3 rodadas no grupo de 4
        # O mata-mata também em cards por rodada (a Semifinal num card próprio).
        knockout_panel = page.split('data-phase-panel="2"')[1]
        self.assertIn('class="round-grid"', knockout_panel)
        self.assertRegex(knockout_panel, r'<div class="round-legs round-box">\s*<div class="leg-head"><h4 class="round-title">Semifina')
        page = client.get("/torneios/copa-msg?aba=jogos&fase=1").get_data(as_text=True)
        tabs = re.findall(r'<a role="tab"[^>]*aria-selected="(true|false)"[^>]*>([^<]+)</a>', page)
        self.assertEqual(tabs, [("true", groups), ("false", knockout)])
        self.assertRegex(page, r'data-phase-panel="2" hidden')


if __name__ == "__main__":
    unittest.main()
