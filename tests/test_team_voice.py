"""Temporada: o narrador fala o nome dos jogadores com os clipes da ISO de mercado (voice.py)."""
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.db import get_db, init_db, now
from app.team_editor import catalog, disc as layout, kit, market, voice
from tests.test_tournament_store import add_player, make_app

AREAS, ORIGIN, END = ((1200, 3200), (3200, 5200)), 1100, 5200      # os clipes perto do começo: o disco fica pequeno
SPOTS = [(team, slot) for team in range(63) for slot in range(23)] + list(range(catalog.EXCLUSIVE))
SMALL = mock.patch.multiple(voice, AREAS=AREAS, ORIGIN=ORIGIN)


def save(path, image, sectors):
    image = bytearray(image)
    for number in sectors:
        image[number * layout.SECTOR:(number + 1) * layout.SECTOR] = sectors.get(number)
    path.write_bytes(image)
    return path


def make_iso(path, tag, names=None, shared=False):
    """Uma ISO de mentira: em cada uma das SPOTS, um jogador ("Jogador" e o número dela, ou o de names) e os dois
    clipes dele, chamados "tag número p" e "tag número s". shared: o jogo usa o primeiro clipe em todas."""
    image = b"".join(b"\0" + b"\xff" * 10 + b"\0" + n.to_bytes(3, "big") + b"\2" + bytes(2336) for n in range(END))
    patch = layout.Patch(mock.Mock(m=image))

    def entry(name, lba, size, folder=0):
        return struct.pack("<BxI4xI4x7xB6xB", 33 + len(name), lba, size, folder, len(name)) + name
    patch.file(16, 1, b"CD001")
    patch.file(16, 156, entry(b"\0", 20, 2048, 2))
    patch.file(20, 0, entry(b"SELECT.BIN;1", 850, 300 * 2048) + entry(b"SD", 21, 2048, 2))
    patch.file(21, 0, entry(b"W2002J00.RA;1", 1000, 150 * 2048))
    for k, spot in enumerate(SPOTS):
        name, attr = (names or {}).get(k, f"Jogador{k}").encode().ljust(10, b"\0"), (k + 1).to_bytes(12, "little")
        if isinstance(spot, int):
            patch.linear(layout.SKILLS_BASE, 0x1808 + spot * 10, name)
            patch.linear(layout.SKILLS_BASE, 0x2B908 + spot * 12, attr)
        else:
            patch.linear(layout.NAMES_BASE, layout.name_offset(*spot), name)
            patch.linear(layout.SKILLS_BASE, layout.skills_offset(*spot), attr)
        for side, (start, _end) in enumerate(AREAS):
            patch.file(start + 1 + k, 0, b"VAGp" + bytes(28) + f"{tag} {k} {'ps'[side]}".encode())
            patch.file(1000 + voice.TABLES[side], (k + 1) * 4, struct.pack("<H2B", start + 1 + k - ORIGIN, 1, 1))
    for row in range(voice.ROW_COUNT):
        team = row + 2 * (row > 53)
        patch.file(850, voice.ROWS + row * voice.ROW, struct.pack("<H", 1 if shared else 1 + team * 23) + bytes(23 if shared else range(23)))
    patch.file(850, voice.EXCLUSIVES, struct.pack("<462H", *([1] * 462 if shared else range(1450, 1912))))
    return save(path, image, patch.sectors)


def player(k, source, name=None):
    return {"name": name or f"Jogador{k}"[:10], "attr": (k + 1).to_bytes(12, "little").hex(), "source": source}


@SMALL
class VoiceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.base = make_iso(self.folder / "base.bin", "base", {5: "Totti", 1500: "Ivanov"})

    def test_only_isos_with_their_own_voice_are_kept(self):
        target = voice.path_of(self.folder, "m1")
        # Só os nomes mudaram: o narrador dela fala o nome de quem estava na vaga antes.
        renamed = make_iso(self.folder / "nomes.bin", "base", {k: f"Novo{k}" for k in range(1911)})
        mute = make_iso(self.folder / "muda.bin", "mudo", shared=True)
        target.write_bytes(b"de antes")
        for iso in (renamed, mute):
            self.assertEqual((voice.extract(iso, self.base, target), target.exists(), voice.count(target)), (0, False, 0))
        own = make_iso(self.folder / "voz.bin", "voz")
        self.assertEqual((voice.extract(own, self.base, target), voice.count(target)), (1911, 1911))
        self.assertEqual([p.name for p in self.folder.glob("*.part")], [])

    def test_season_iso_says_the_right_names(self):
        voice.extract(make_iso(self.folder / "voz.bin", "voz"), self.base, voice.path_of(self.folder, "m1"))
        people = [[player(k, "m1") for k in range(100, 123)], [player(k, "m1") for k in range(200, 223)]]
        people[0][1] = player(54 * 23, "m1")                    # da seleção de craques, que não tem linha na tabela
        people[0][2] = player(1600, "m1")                       # dos exclusivos dos clubes
        people[0][3] = people[1][3] = player(0, "inicial", "Ivanov")      # do elenco inicial, nos dois times
        people[1][4] = player(7, "m2", "TOTTI")                 # de uma ISO sem voz própria
        people[1][5] = player(7, "m2", "Fulano")
        with layout.Disc(self.base) as disc:
            patch = layout.Patch(disc)
            with voice.write(patch, [{"tactics": {"lineup": lineup}} for lineup in people], self.folder) as audio:
                new = save(self.folder / "nova.bin", disc.m[:], voice.Sectors(disc, patch.changes(), audio))
        with layout.Disc(new) as disc:
            said = {spot: [head[32:].split(b"\0")[0].decode() for head in heads] for spot, (_clips, heads) in voice.voices(disc).items()}
            places = {spot: clips for spot, (clips, _heads) in voice.voices(disc).items()}
            self.assertEqual([disc.m[n * 2352:n * 2352 + 16] for n in (1201, 3201)], [b"\0" + b"\xff" * 10 + b"\0" + n.to_bytes(3, "big") + b"\2" for n in (1201, 3201)])
        self.assertEqual(said[0, 0], ["voz 100 p", "voz 100 s"])
        self.assertEqual([said[0, i][0] for i in range(1, 5)], [f"voz {54 * 23} p", "voz 1600 p", "base 1500 p", "voz 104 p"])
        self.assertEqual([said[1, i][1] for i in range(3, 7)], ["base 1500 s", "base 5 s", "mudo", "voz 206 s"])
        self.assertEqual(places[0, 3], places[1, 3])
        # Ninguém mais fala: nem os times que não estão na temporada, nem os exclusivos.
        self.assertEqual({tuple(said[spot]) for spot in said if spot not in {(t, i) for t in (0, 1) for i in range(23)}}, {("mudo", "mudo")})
        self.assertEqual(len(said), 61 * 23 + catalog.EXCLUSIVE)

    def test_voice_file_from_before_the_names_were_repaired(self):
        iso, target = make_iso(self.folder / "voz.bin", "voz", {3: "A??t-Nouri"}), voice.path_of(self.folder, "m1")
        with mock.patch.object(catalog, "clean_name", lambda name: name):
            voice.extract(iso, self.base, target)
        self.assertIn(b"A??t-Nouri", target.read_bytes())
        bank = voice._Bank(target)
        self.addCleanup(bank.file.close)
        self.assertIsNotNone(bank.find(player(3, "m1", "Ait-Nouri")))
        self.assertEqual(len(bank.players), 1911)

    def test_market_iso_is_read_with_its_voice(self):
        app = make_app(self.folder)
        with app.app_context():
            app.config.update(EDITOR_DIR=str(self.folder / "editor"), EDITOR_ISOS_DIR=str(self.folder / "isos"))
            init_db()
            db = get_db()
            me = add_player(db, "dono")
            for name in ("editor", "isos", "editor/mercado"):
                (self.folder / name).mkdir()
            (self.folder / "editor" / kit.MAP_FILE).write_bytes(b"x")
            self.base.replace(self.folder / "isos" / catalog.BASE_ISO)
            market.allow(db, me, True, 2, None)
            for key, tag in (("m1", "voz"), ("m2", "base")):
                db.execute("INSERT INTO editor_sources (key, organizer_id, name, status, created_at, updated_at) VALUES (?, ?, ?, 'reading', ?, ?)", (key, me, tag, now(), now()))
                db.commit()
                make_iso(market.path_of(app, key), tag)
                market._read(app, key)
            self.assertEqual([tuple(row) for row in db.execute("SELECT key, status, players FROM editor_sources ORDER BY key")], [("m1", "ready", 1911), ("m2", "ready", 1911)])
            client = app.test_client()
            with client.session_transaction() as session:
                session["player_id"] = me
            self.assertEqual(client.get("/temporada/minhas").get_data(as_text=True).count("com a narração dos nomes"), 1)
            self.assertTrue(market.voice_of(app, "m1").exists())
            market.remove(db, app, me, "m1")
            self.assertEqual((market.voice_of(app, "m1").exists(), market.path_of(app, "m1").exists()), (False, False))


if __name__ == "__main__":
    unittest.main()
