"""Temporada: mercado com um dono por versão do jogador, identidade do time, administração e o motor da ISO."""
import hashlib
import io
import json
import random
import re
import struct
import tempfile
import unittest
import urllib.error
import zlib
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from app import mailer, wallet
from app.db import get_db, init_db, now
from app.team_editor import brand, cards, catalog, chd, contracts, flags, formation, kit, kit_ai, lz, market, origins, pixels, starters, store, trade
from tests.test_tournament_store import add_player, make_app

CSRF = "test-csrf"


def details(name, **changes):
    """Os dados de uma temporada (store.DETAILS)."""
    return {"name": name, "image": None, "starts_on": "2027-01-10", "ends_on": "2027-02-10", "access": "public", "legs": 1,
            "entry_fee": 0, "prize_split": "70,20,10", "scorer_prize": 0, **changes}


def add_catalog(db, name, position=6, price=40, source="lendas", key=None, attr=None, teams=""):
    """Um jogador no mercado do primeiro cadastrado, que é o organizador nos testes."""
    attr = attr or f"{random.randrange(1 << 88):024x}"
    db.execute("INSERT OR IGNORE INTO editor_sources (key, organizer_id, name, created_at, updated_at) SELECT ?, MIN(id), ?, ?, ? FROM players", (source, source.title(), now(), now()))
    done = db.execute("INSERT INTO editor_players (source, name, search, person_key, position, skills, attr, price, teams) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (source, name, catalog.normal(name), key or catalog.normal(name),
                                                          position, json.dumps([3] * 16), attr, price, teams))
    db.commit()
    return done.lastrowid


def png(size, color=(200, 10, 10, 255)):
    return pixels.write_png(*size, [color] * (size[0] * size[1]))


class EngineTest(unittest.TestCase):
    def test_lz_round_trip(self):
        rnd = random.Random(1)
        for data in (b"", b"a", b"\0" * 5000, bytes(rnd.randrange(256) for _ in range(900)),
                     bytes(rnd.choice(b"aabbccd") for _ in range(3000))):
            self.assertEqual(lz.decode(lz.encode(data))[0], data)

    def test_png_round_trip_and_size(self):
        rnd = random.Random(2)
        wanted = [tuple(rnd.randrange(256) for _ in range(4)) for _ in range(12 * 5)]
        data = pixels.write_png(12, 5, wanted)
        self.assertEqual(pixels.read_png(data), (12, 5, wanted))
        for bad in (b"", b"GIF89a", data[:60]):
            with self.assertRaises(pixels.PngError):
                pixels.read_png(bad)
        with self.assertRaisesRegex(pixels.PngError, "64 x 44"):
            pixels.read_png(data, (64, 44))

    def test_quantize_keeps_few_colors_and_limits_many(self):
        palette, index = pixels.quantize([1, 1, 31], 15)
        self.assertEqual({palette[index[v]] for v in (1, 31)}, {1, 31})
        palette, index = pixels.quantize(range(4000), 15)
        self.assertEqual((len(palette), len(index), max(index.values())), (15, 4000, 14))

    def test_flag_sheet_uses_indexes_one_to_fifteen(self):
        rnd = random.Random(3)
        colors, drawn = flags.split([(rnd.randrange(256), rnd.randrange(256), 0, 255) for _ in range(64 * 44)])
        self.assertEqual(len(colors), 32)
        self.assertEqual(struct.unpack("<16H", colors)[0], 0)
        self.assertEqual([len(drawn[b]) for b in (flags.BIG, flags.MENU, flags.SMALL)], [1792, 320, 176])
        self.assertTrue(all(1 <= v <= 15 for piece in drawn.values() for v in piece))

    def test_digits_come_from_the_drawing(self):
        """A fonte do número: os pontos opacos do desenho. Um desenho sem algarismos deixa os do molde."""
        x0, y0, x1, y1 = kit.DIGITS
        before = bytearray([7]) * (kit.WIDTH * kit.HEIGHT)
        pixels_, drawn = bytearray(before), [(0, 0, 0, 0)] * len(before)
        kit.draw_digits(pixels_, drawn)
        self.assertEqual(pixels_, before)
        drawn[y0 * kit.WIDTH + x0] = drawn[0] = (9, 9, 9, 255)
        kit.draw_digits(pixels_, drawn)
        self.assertEqual((pixels_[y0 * kit.WIDTH + x0], pixels_[(y1 - 1) * kit.WIDTH + x1 - 1], pixels_[0]), (2, 0, 7))
        self.assertEqual(sum(a != b for a, b in zip(pixels_, before)), (x1 - x0) * (y1 - y0))

    def test_goalkeeper_has_his_own_pieces(self):
        """As peças do goleiro na folha, conferidas no jogo: calção, meião, antebraço e luva não são mais os do molde."""
        spots = kit.parts(bytearray([7]) * (kit.WIDTH * kit.HEIGHT))
        for spot, part in (((70, 15), kit.KEEPER), ((64, 30), kit.KEEPER_SHORTS), ((95, 47), kit.KEEPER_SHORTS), ((60, 50), kit.KEEPER_SHORTS), ((120, 2), kit.KEEPER_SHORTS),
                           ((50, 60), kit.KEEPER), ((96, 30), kit.KEEPER_SOCKS), ((127, 47), kit.KEEPER_SOCKS), ((64, 48), kit.KEEPER_SLEEVE), ((100, 56), kit.KEEPER_SLEEVE),
                           ((40, 190), kit.KEEPER_SLEEVE), ((100, 57), kit.GLOVES), ((127, 67), kit.GLOVES), ((30, 15), kit.SHIRT), ((10, 50), kit.SOCKS)):
            self.assertEqual(spots[spot][0], part, spot)

    def test_captain_band_rows(self):
        """A faixa de capitão tem 5 linhas em cada manga de capitão; as vizinhas são da manga."""
        spots = kit.parts(bytearray([7]) * (kit.WIDTH * kit.HEIGHT))
        for rows, part in (((148, 152, 205, 209), kit.BAND), ((191, 195), kit.KEEPER_BAND),
                           ((147, 153, 204, 210, 212), kit.SLEEVE), ((190, 196, 198), kit.KEEPER_SLEEVE)):
            for y in rows:
                self.assertEqual({spots[x, y][0] for x in range(32, 64)}, {part}, y)

    def test_captain_band_keeps_its_colors(self):
        """Uma camisa com cores demais perde cores; a faixa e a letra, não. A do goleiro é outra."""
        rnd, sheets = random.Random(5), []
        bands = (((0, 120, 0), (248, 248, 248)), ((200, 0, 0), (0, 0, 80))), (((0, 0, 200), (248, 248, 0)), ((80, 0, 80), (0, 200, 200)))
        for colors in bands:
            squares = [(*(rnd.randrange(0, 256, 8) for _ in range(3)), 255) for _ in range(2048)]      # de 4 x 4 pontos, cada um de uma cor
            sheet = [squares[y // 4 * 32 + x // 4] for y in range(kit.HEIGHT) for x in range(kit.WIDTH)]
            for first, part in kit.BANDS.items():
                band, detail = colors[part == kit.KEEPER_BAND]
                for y in range(kit.BAND_ROWS):
                    for x in range(32, 64):
                        sheet[(first + y) * kit.WIDTH + x] = (*(detail if y == 2 and x == 50 else band), 255)
            sheets.append(sheet)
        data, _pointers, heads = self.opened(kit.build_tex(self.blank_template(), *sheets, ((9, 9, 9),) * 2, ((9, 9, 9),) * 2)[0])
        for (_top, bottom, colors, keeper), wanted in zip((kit.HOME, kit.AWAY), bands):
            drawn = kit._image(data, heads, bottom)
            for first, part in kit.BANDS.items():
                palette = kit._palette(data, heads, keeper if part == kit.KEEPER_BAND else colors)
                for spot, color in ((40, 0), (50, 1)):
                    self.assertEqual(palette[drawn[(first - 128 + 2) * kit.WIDTH + spot]], pixels.to15(wanted[part == kit.KEEPER_BAND][color]), (first, spot))

    @staticmethod
    def blank_template():
        """Um TEX de mentira, com todos os pontos da mesma cor."""
        def block(data):
            return data + bytes(-len(data) % 4)
        out, heads, pointers = bytearray(48), [], []
        for i in range(12):
            image = i in (0, 2, 9, 10)
            start = len(out)
            out += block(lz.encode(bytes([7]) * (kit.WIDTH * kit.HEIGHT // 2)) if image else bytes(512))
            pointers.append(len(out))
            heads.append((10 if image else 9, 0, 0, 0, 0, 0, kit.TEX_BASE + start))
            out += struct.pack("<6HI", *heads[-1]) + bytes(16)
        return bytes(out), pointers, heads

    @staticmethod
    def opened(tex):
        """Um TEX gerado, como kit.open_tex devolve."""
        pointers = [p - kit.TEX_BASE for p in struct.unpack_from("<12I", tex)]
        return tex, pointers, [struct.unpack_from("<6HI", tex, p) if 0 <= p < len(tex) - 16 else None for p in pointers]

    def test_goalkeeper_number_has_its_own_color(self):
        """O mesmo algarismo (a cor 2) sai com uma cor na paleta dos jogadores e outra na do goleiro."""
        sheet = [(200, 100, 0, 255)] * (kit.WIDTH * kit.HEIGHT)
        tex, _home, _away = kit.build_tex(self.blank_template(), sheet, sheet, ((255, 0, 0), (0, 255, 0)), ((0, 0, 255), (255, 255, 255)))
        data, _pointers, heads = self.opened(tex)
        found = [kit._palette(data, heads, i)[2] for i in (1, 4, 3, 5)]
        self.assertEqual(found, [pixels.to15(c) for c in ((255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 255))])

    def test_brand_goes_to_the_menu_and_to_the_scoreboard(self):
        """A logo no menu e o selo AO VIVO como a última peça do placar, num disco de mentira."""
        rnd = random.Random(4)
        blank = lz.encode(bytes(rnd.randrange(256) for _ in range(8192)))

        def textures(places, size):
            data = bytearray(size)
            for i, place in enumerate(places):
                data[i * 10000:i * 10000 + len(blank)] = blank
                struct.pack_into("<6HI", data, 30000 + i * 16, 10, *place, 32, 128, 0, flags.BASE + i * 10000)
            return data
        program = bytearray(0x51000)
        struct.pack_into("<I", program, brand.SCORE_POINTER, brand.SCORE_LIST)
        score = brand.SCORE_LIST - brand.PROGRAM_BASE
        program[score:score + 70] = b"".join(bytes([i + 1] * 8 + [255 if i == 6 else 0, 16]) for i in range(7))
        program[brand.SPARE:brand.SPARE + len(brand.SPARE_TEXT)] = brand.SPARE_TEXT
        for (at, piece), _step in brand.MOVES:
            program[at:at + 8] = struct.pack("<4B2h", *piece, 100, 50)
        menu, first = bytearray(brand.LOGO_POINTERS + 12), brand.LOGO_BASE + brand.LOGO_AT
        for k, (piece, _step) in enumerate(brand.LOGO):
            struct.pack_into("<4B2h2B", menu, brand.LOGO_AT + k * 10, *piece, 45, 16, 255 if k in (1, 5, 6) else 0, 0x68)
        struct.pack_into("<3I", menu, brand.LOGO_POINTERS, first, first + 20, first + 60)
        files = {brand.MENU: textures([(384, 0), (416, 0)], 40000), brand.MATCH: textures([(640, 128)], 80000),
                 brand.PROGRAM: program, brand.LOGO_FILE: menu}

        class Fake:
            disc = mock.Mock(file=lambda name: bytes(files[name]), lba=lambda name: name)

            def file(self, name, offset, data):
                files[name][offset:offset + len(data)] = data
        brand.write(Fake())
        pointer = struct.unpack_from("<I", program, brand.SCORE_POINTER)[0] - brand.PROGRAM_BASE
        pieces = [program[pointer + i * 10:pointer + i * 10 + 10] for i in range(8)]
        self.assertEqual([p[8] for p in pieces], [0] * 7 + [255])
        self.assertEqual([p[0] for p in pieces], [*range(1, 8), 78])
        self.assertEqual([struct.unpack_from("<2h", program, at + 4) for (at, _p), _s in brand.MOVES],
                         [(100 + x, 50 + y) for _p, (x, y) in brand.MOVES])
        self.assertEqual({y - struct.unpack("<h", bytes([i + 1] * 2))[0] for i, p in enumerate(pieces[:7])
                          for y in struct.unpack_from("<h", p, 6)}, {brand.SCORE_DOWN})
        # o escudo e o degradê numa lista só, nessa ordem (o jogo desenha de trás para a frente), e o título por último
        self.assertEqual(struct.unpack_from("<3I", menu, brand.LOGO_POINTERS), (first + 60, first, first + 60))
        pieces = [struct.unpack_from("<4B2h2B", menu, brand.LOGO_AT + k * 10) for k in range(7)]
        self.assertEqual([p[6] for p in pieces], [0, 0, 0, 0, 0, 255, 255])
        self.assertEqual([p[4:6] for p in pieces], [(45 + x, 16 + y) for _p, (x, y) in brand.LOGO])
        block = lz.decode(files[brand.MATCH], struct.unpack_from("<I", files[brand.MATCH], 30012)[0] - flags.BASE)[0]
        colors = struct.unpack_from("<16H", files[brand.MATCH], brand.PALETTES + (8 * 16 + 12) * 32)
        live = pixels.read_png((brand.FOLDER / "live.png").read_bytes())[2]
        for x, y in ((20, 8), (40, 22), (70, 10)):
            index = block[(y + 4) * 64 + x // 2] >> (x % 2 * 4) & 15
            self.assertEqual(colors[index] or None, pixels.to15(live[y * 78 + x]) or 1)
        with self.assertRaisesRegex(ValueError, "não tem o menu"):       # outra ISO base, ou a marca já gravada
            brand.write(Fake())

    def test_arrange_puts_keeper_first_and_best_fit(self):
        roster = [{"name": f"j{i}", "position": p, "price": 10 + i} for i, p in enumerate([6, 0, 1, 0, 2])]
        out = formation.arrange([0, 1, 2, 6, 0], roster)
        self.assertEqual([p["position"] for p in out], [0, 1, 2, 6, 0])
        self.assertEqual(out[0]["name"], "j3")

    def roster(self, positions=(0, 0, 1, 1, 1, 1, 2, 2, 2, 2, 3, 3, 3, 4, 4, 5, 5, 6, 6, 6, 6, 7, 7)):
        return [{"id": i + 1, "name": f"j{i}", "position": p, "price": 10 + i, "skills": [i % 8] * 16} for i, p in enumerate(positions)]

    def test_formation_presets_fit_their_own_limits(self):
        players = self.roster()
        for scheme in range(len(formation.SCHEMES)):
            whole = formation.resolve({"scheme": scheme}, players)
            value = dict(whole, lineup=[p["id"] for p in whole["lineup"]])
            value = json.loads(json.dumps(value))
            self.assertEqual(formation.clean(value, players), {k: value[k] for k in ("scheme", "spots", "lineup", "numbers", "radar")})
            self.assertEqual(whole["lineup"][0]["position"], 0)
            self.assertEqual(sorted(formation.shirt_numbers(scheme)), list(range(1, 24)))

    def test_formation_survives_sales_and_purchases(self):
        players = self.roster()
        whole = formation.resolve(None, players)
        saved = dict(whole, lineup=[p["id"] for p in whole["lineup"]])
        striker, keeper = whole["lineup"][10], whole["lineup"][0]
        rest = [p for p in players if p not in (striker, keeper)] + [dict(striker, id=90, position=1), dict(keeper, id=91)]
        after = formation.resolve(saved, rest)["lineup"]
        self.assertEqual({p["id"] for p in after}, {p["id"] for p in rest})
        self.assertEqual((len(after), after[0]["position"], after[10]["position"]), (23, 0, 6))
        self.assertEqual([p["id"] for p in after[1:10]], saved["lineup"][1:10])
        no_keeper = [p for p in players if p["position"] != 0] + [dict(keeper, id=91), dict(keeper, id=92)]
        self.assertEqual(formation.resolve(saved, no_keeper)["lineup"][0]["id"], 91)

    def test_shirt_numbers_belong_to_the_player(self):
        players = self.roster()
        whole = formation.resolve(None, players)
        self.assertEqual(whole["numbers"], formation.shirt_numbers(whole["scheme"]))
        saved = dict(whole, lineup=[p["id"] for p in whole["lineup"]], numbers=list(range(32, 9, -1)))
        sold = saved["lineup"][0]
        rest = [p for p in players if p["id"] != sold] + [dict(players[0], id=90)]
        after = formation.resolve(saved, rest)
        numbers = {p["id"]: n for p, n in zip(after["lineup"], after["numbers"])}
        self.assertEqual({i: n for i, n in numbers.items() if i != 90}, dict(zip(saved["lineup"][1:], saved["numbers"][1:])))
        self.assertEqual(len(set(numbers.values())), 23)

    def test_formation_bytes(self):
        class Fake(dict):
            def linear(self, base, offset, data):
                self[offset] = data

            def file(self, lba, offset, data):
                self[lba, offset] = data
        patch, whole = Fake(), formation.resolve(None, self.roster())
        whole["numbers"][10], whole["numbers"][22] = 32, whole["numbers"][10]
        whole.update(buttons=[11, 2, 12, 9], formations=[10, 13], kickers=[3, 3, 5, 8, 9, 7], radar=[formation.AUTO, 4])
        formation.write(patch, 2, whole, [0x03A2, 0])
        self.assertEqual(patch[formation.PLACES + 60].hex(), "020607080a0c0d0f1113" "09090b0b121a1a222b2b" "293f1355341d4b342642")
        self.assertEqual(patch[formation.BUTTONS + 10].hex(), "0702b2c9ad")
        self.assertEqual(patch[formation.KICKERS + 12], bytes([3, 3, 5, 8, 9, 7]))
        self.assertEqual((patch[formation.RADAR_HOME + 4].hex(), patch[formation.RADAR_AWAY + 4].hex()), ("e003", "1f00"))
        words = struct.unpack("<4I", patch[formation.NUMBERS_LBA, formation.NUMBERS + 32])
        self.assertEqual([(w >> 5 * i & 31) + 1 for w in words for i in range(6)][:23], whole["numbers"])

    def test_formations_of_the_buttons(self):
        """O remendo entra no lugar certo, e uma ISO base com outro código não passa."""
        at, size = formation.LOADER - formation.LOADER_BASE, 4 * len(formation.LOADER_BEFORE)
        self.assertEqual(len(formation.LOADER_AFTER), len(formation.LOADER_BEFORE))
        self.assertEqual(formation.STRATEGIES[formation.FIRST_FORMATION:], ("Formação 1", "Formação 2"))
        patch = mock.Mock()
        patch.disc.lba.return_value = 850
        patch.disc.file.return_value = bytes(at) + struct.pack("<13I", *formation.LOADER_BEFORE) + bytes(9)
        formation.install(patch)
        patch.file.assert_called_once_with(850, at, struct.pack("<13I", *formation.LOADER_AFTER))
        patch.disc.file.return_value = bytes(at + size)
        with self.assertRaisesRegex(ValueError, "ISO base"):
            formation.install(patch)

    def test_names_only_with_letters_of_the_game(self):
        for name, clean in (("A??t-Nouri", "Ait-Nouri"), ("Edmilson $", "Edmilson"), ("J,Cabral", "J.Cabral"), ("Sigursson", "Sigurdsson"),
                            ("N.O'Reilly", "N.O'Reilly"), ("Ødegård", "Odegard"), ("Þór", "Thor"), ("Kökçü", "Kokcu"), ("Łukasz", "Lukasz"),
                            ("???", ""), ("Muñoz  Jr.", "Munoz Jr."), ("van de Ven", "van de Ven")):
            self.assertEqual(catalog.clean_name(name), clean)
            self.assertEqual(catalog.clean_name(clean), clean)
        for name in catalog.LOST_LETTERS.values():
            self.assertEqual((catalog.clean_name(name), len(name) <= 10), (name, True))
        self.assertEqual([catalog._decode("José".encode(code)) for code in ("utf-8", "latin-1")], ["José"] * 2)

    def test_chd_keeps_what_did_not_change(self):
        """tests/data/mini.chd: estes 38 blocos pelo chdman 0.257, com blocos zerados e repetidos."""
        rnd, size = random.Random(7), 8 * 2352
        blocks = [bytes(size)] * 30 + [bytes(rnd.choice(b"WECAMP") for _ in range(size // 16)) * 16 for _ in range(4)] + [bytes(size)] * 3
        blocks.append(blocks[31])
        sample = Path(__file__).with_name("data") / "mini.chd"
        new = [bytes([n]) * 2352 for n in (1, 2)]
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "novo.chd"
            # Um setor no primeiro bloco (os outros zerados apontavam para ele) e um no original de um repetido.
            chd.write(b"".join(blocks), sample, target, {3: new[0], 31 * 8: new[1]})
            blocks[0] = blocks[0][:3 * 2352] + new[0] + blocks[0][4 * 2352:]
            blocks[31] = new[1] + blocks[31][2352:]
            raw = [b"".join(block[i:i + 2352] + bytes(96) for i in range(0, size, 2352)) for block in blocks]
            with chd.Base(sample) as before, chd.Base(target) as after:
                self.assertEqual([entry[3] for entry in after.hunks], [chd._crc(block) for block in raw])
                for number, (old, entry) in enumerate(zip(before.hunks, after.hunks)):
                    blob = after.at(entry[1], entry[2])
                    if number in (0, 31):
                        self.assertEqual(entry[0], after.zlib)
                        self.assertEqual(zlib.decompress(blob[3:3 + int.from_bytes(blob[1:3], "big")], -15), blocks[number])
                    else:
                        self.assertEqual((entry[0], blob), (old[0], before.at(old[1], old[2])))
                self.assertEqual(len({entry[1] for entry in after.hunks}), 7)      # os repetidos são gravados uma vez só
                self.assertEqual(after.at(64, 20), hashlib.sha1(b"".join(raw)).digest())
            # Sem mudança nenhuma sai a mesma assinatura do chdman; com outra ISO, nada sai.
            chd.write(b"".join(blocks[2:3] * 30 + [blocks[30], blocks[37]] + blocks[32:]), sample, target, {})
            self.assertEqual(target.read_bytes()[64:104], sample.read_bytes()[64:104])
            for other in (b"".join(blocks), b"".join(blocks[1:])):
                with self.assertRaisesRegex(chd.ChdError, "mesma ISO"):
                    chd.write(other, sample, target, {})
            for bad in (b"", b"MComprHD" + bytes(200), sample.read_bytes()[:-20]):
                (Path(folder) / "ruim.chd").write_bytes(bad)
                with self.assertRaises(chd.ChdError):
                    chd.Base(Path(folder) / "ruim.chd")

    def test_origin_names(self):
        self.assertEqual(origins._wide("Ｓａｏ".encode("shift_jis") + b"\x82\x80" + "Ｐａｕｌｏ".encode("shift_jis") + b"\x82\x80"), "Sao Paulo")
        self.assertEqual(sum(origins._EXCLUSIVES.values()), catalog.EXCLUSIVE)

    def test_price_range(self):
        def cost(position, level):
            return catalog.price({"position": position, "skills": [level] * 16})
        self.assertEqual((cost(6, 0), cost(6, 7)), (3, 50))      # só do meia-atacante para a frente se chega ao teto
        self.assertEqual((catalog.MIN_PRICE, catalog.MAX_PRICE), (3, 50))
        for position in range(8):
            for level in range(8):
                self.assertTrue(3 <= cost(position, level) <= 50)

    def test_card_look_reads_the_game_bits(self):
        # O Pelé de 1962 da ISO de lendas: cabelo curto e rente, sem barba, pele escura.
        self.assertEqual(cards.look(bytes.fromhex("460170a56b587dfff37fdb84")), (20, 0, 3, 0, 0))
        every = (31, 6, 3, 7, 6)
        hair, beard, skin, hair_color, beard_color = every
        attr = bytes(((hair & 15) << 4, hair >> 4 | hair_color << 1 | beard << 5, beard_color << 1, 0, skin, *[0] * 7))
        self.assertEqual(cards.look(attr), every)
        self.assertEqual(cards.look(b"\xff" * 12), every)      # 7 não existe na barba nem na cor dela: fica a última

    def test_card_photo(self):
        def photo(code):
            width, height, points = pixels.read_png(cards.png(code), (cards.WIDTH, cards.HEIGHT))
            return points
        plain, other = photo("20-0-0-0-0-102030"), photo("20-0-3-0-0-102030")
        self.assertEqual(plain[0][3], 0)                        # fundo transparente
        self.assertIn((0x10, 0x20, 0x30, 255), plain)           # a camisa do time
        self.assertEqual([p[3] for p in plain], [p[3] for p in other])      # a pele só muda a cor
        self.assertNotEqual(plain, other)
        self.assertNotEqual(plain, photo("20-5-0-0-0-102030"))
        self.assertIn((0x30, 0x30, 0x30, 255), plain)           # cabelo preto
        for code in ("32-0-0-0-0-102030", "1-7-0-0-0-102030", "1-0-4-0-0-102030", "1-0-0-8-0-102030", "1-0-0-0-7-102030", "1-0-0-0-0-10203", "1-0-0-0-0-10203g", "", "../1"):
            self.assertIsNone(cards.png(code), code)
        for hair in range(cards.HAIRS):
            self.assertTrue(cards.png(f"{hair}-{hair % cards.BEARDS}-1-1-1-ffffff"))

    def test_card_rating_and_kind(self):
        def player(position, level, **changes):
            return {"position": position, "skills": [level] * 16, "price": 20, "price_fixed": 0, "source": "pw26", **changes}
        for position in range(8):
            notes = [cards.rating(player(position, level)) for level in range(8)]
            self.assertEqual(notes, sorted(notes))
            self.assertTrue(all(cards.LOW <= note <= cards.HIGH for note in notes))
            # A régua é da posição: o jogador do meio vale 65 em qualquer uma.
            with mock.patch.object(catalog, "worth", return_value=cards.SCALE[position][0]):
                self.assertEqual(cards.rating(player(position, 4)), 65)
        # Preço corrigido pelo organizador: a nota acompanha.
        cheap, fixed = player(6, 3), player(6, 3, price=50, price_fixed=1)
        self.assertLess(cards.rating(cheap), cards.rating(fixed))
        common, strong, twice = [4] * 16, [4] * 15 + [7], [4] * 14 + [6, 6]
        for note, skills, limits, legends, expected in (
                (64, common, {}, False, ("k-bronze", "Bronze")), (65, common, {}, True, ("k-prata", "Prata")), (75, common, {}, False, ("k-ouro", "Ouro")),
                (74, strong, {}, False, ("k-prata k-raro", "Prata rara")), (89, twice, {}, False, ("k-ouro k-raro", "Ouro raro")),
                (80, strong, {6: 20}, True, ("k-ouro k-elite", "Alto nível")), (80, common, {6: 21}, False, ("k-ouro", "Ouro")),
                (90, common, {6: 20}, False, ("k-craque", "Craque")), (99, strong, {}, True, ("k-lenda", "Lenda"))):
            self.assertEqual(cards.kind(dict(player(6, 4), skills=skills), note, limits, legends), expected)
        # O elenco inicial não entra no sorteio: nunca é de alto nível.
        self.assertEqual(cards.kind(dict(player(6, 4), source=starters.SOURCE), 70, {6: 1}, False)[1], "Prata")

    def test_namesakes(self):
        def one(name, price, level, position=6, height=180):
            return {"name": name, "price": price, "skills": [level] * 16, "position": position, "attr": (height - 148 << 20).to_bytes(12, "little").hex()}
        data = {"lendas": [one("Zico", 90, 7), one("Zico", 70, 4)],
                "brasil": [one("Silva", 60, 6), one("Silva", 20, 2, height=170), one("Zico", 50, 5), one("Silva", 59, 6)],
                "europa": [one("Silva", 40, 4)]}
        catalog.person_keys(data, ("lendas",))
        self.assertEqual({p["key"] for p in data["lendas"]} | {data["brasil"][2]["key"]}, {"zico"})
        self.assertEqual([p["key"] for p in data["brasil"]], ["silva", "silva#brasil2", "zico", "silva"])
        self.assertEqual(data["europa"][0]["key"], "silva")
        # Mesma altura e pé, em posição próxima: a mesma pessoa, por mais que as habilidades mudem.
        data = {"brasil": [one("Endrick", 99, 7), one("Endrick", 30, 1), one("Endrick", 25, 1, position=0), one("Endrick", 20, 4, height=190)]}
        catalog.person_keys(data, ())
        self.assertEqual([p["key"] for p in data["brasil"]], ["endrick", "endrick", "endrick#brasil3", "endrick#brasil4"])


class SeasonTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = make_app(Path(self.temp.name))
        self.app.config.update(EDITOR_DIR=str(Path(self.temp.name) / "editor"), EDITOR_ISOS_DIR=str(Path(self.temp.name) / "isos"))
        self.context = self.app.app_context()
        self.context.push()
        init_db()
        self.db = get_db()
        self.players = [add_player(self.db, f"jog{i}") for i in range(3)]
        self.db.execute("INSERT INTO users (username, password_hash, created_at, updated_at) VALUES ('adm', 'x', ?, ?)", (now(), now()))
        self.db.commit()
        self.default_squad = starters.PLAYERS
        patch = mock.patch.object(starters, "PLAYERS", ())      # os testes montam o elenco do zero
        patch.start()
        self.addCleanup(patch.stop)
        self.season = store.create_season(self.db, self.players[0], details("Temporada 1"))[0]
        store.update_season(self.db, self.season, max_teams=2)
        for i, name in enumerate(("LOBOS", "RAIO FC")):
            store.join(self.db, self.season, self.players[i], name, name[:3])
        self.one, self.two = (store.team_of(self.db, self.season, p) for p in self.players[:2])
        self.money(200, *self.players)

    def tearDown(self):
        self.books_match()
        self.context.pop()
        self.temp.cleanup()

    def money(self, value, *players):
        """Deixa a carteira de cada um com W$ value."""
        for player in players:
            wallet.ensure_wallet(self.db, player)
            wallet.post(self.db, player, value * 100 - wallet.balance(self.db, player), "ajuste_admin", f"t{random.random()}", allow_negative=True)
        self.db.commit()

    def books_match(self):
        """O saldo de cada um é a soma do extrato, e o dinheiro só entra ou sai pelo mercado, taxas e ajuda."""
        for player in self.players:
            total = self.db.execute("SELECT COALESCE(SUM(amount_cents), 0) FROM wallet_entries WHERE player_id = ?", (player,)).fetchone()[0]
            self.assertEqual(total, wallet.balance(self.db, player))

    def client(self, player=None, admin=False):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["csrf_token"] = CSRF
            if player:
                session["player_id"] = player
            if admin:
                session["user_id"] = 1
        return client

    def fails(self, text, call, *args, **kwargs):
        with self.assertRaisesRegex(store.EditorError, text):
            call(self.db, *args, **kwargs)

    def test_one_owner_per_version_and_one_version_per_squad(self):
        old, new = (add_catalog(self.db, "Ronaldo", price=price, teams=teams) for price, teams in ((50, "Brasil 1994"), (60, "Brasil 2002")))
        trade.buy(self.db, self.one, old)
        self.fails(r"Ronaldo \(Brasil 1994\) já é do LOBOS", trade.buy, self.two, old)
        self.fails("já está no seu time", trade.buy, self.one, old)
        self.fails(r"Uma variante de Ronaldo já existe no seu elenco: Ronaldo \(Brasil 1994\)", trade.buy, self.one, new)
        page = self.client(self.players[0]).get(f"/temporada/{self.season}/mercado?nome=ronaldo").get_data(as_text=True)
        card = page[page.index('data-name="ronaldo"'):].split("</article>")[0]
        self.assertIn('<p class="te-from" title="Brasil 2002">Brasil 2002</p>', card)
        self.assertIn("Uma variante já existe no seu elenco: Brasil 1994", card)
        self.assertNotIn("<button", card)
        self.assertIn("Comprar", self.client(self.players[1]).get(f"/temporada/{self.season}/mercado?nome=ronaldo").get_data(as_text=True))
        trade.buy(self.db, self.two, new)
        self.assertEqual((self.owner(old), self.owner(new)), (self.one["id"], self.two["id"]))
        self.fails("não está no seu time", trade.offer, self.one, new, "fixed", 10)
        # Venda fixa e leilão da outra versão: também bloqueados.
        trade.offer(self.db, self.two, new, "fixed", 10)
        self.fails("Uma variante", trade.take, self.one, trade.listings(self.db, self.season)[0]["listing_id"], 10)
        page = self.client(self.players[0]).get(f"/temporada/{self.season}/negocios").get_data(as_text=True)
        self.assertIn("Uma variante já existe", page)
        self.assertNotIn("Comprar por", page)
        trade.withdraw(self.db, self.two, trade.listings(self.db, self.season)[0]["listing_id"])
        trade.offer(self.db, self.two, new, "auction", 10)
        self.fails("Uma variante", trade.bid, self.one, trade.listings(self.db, self.season)[0]["listing_id"], 10)

    def share(self, on=1):
        store.update_details(self.db, self.season, details("Temporada 1", shared_players=on))

    def test_same_player_in_several_teams(self):
        zico = add_catalog(self.db, "Zico", price=20, teams="Brasil 1982")
        other = add_catalog(self.db, "Zico", price=10, teams="Brasil 1986")
        trade.buy(self.db, self.one, zico)
        market = f"/temporada/{self.season}/mercado?situacao="
        cards = lambda state, team=1: self.client(self.players[team]).get(market + state).get_data(as_text=True)
        self.assertIn("LOBOS", cards("todos"))
        self.assertIn(">Com dono<", cards("todos"))
        self.share()
        page = cards("")
        self.assertNotIn("LOBOS", page)                       # ninguém vê de quem ele é
        self.assertNotIn("dono<", page)
        self.assertIn(">Fora do elenco<", page)
        self.assertEqual(page.count('data-name="zico"'), 2)
        self.assertIn(f'name="jogador" value="{zico}"', page)
        self.assertNotIn(f'name="jogador" value="{zico}"', cards("", 0))     # quem já o tem não compra de novo
        self.assertEqual(cards("donos", 0).count("No seu time</p>"), 1)
        self.fails("já está no seu time", trade.buy, self.one, zico)
        trade.buy(self.db, self.two, zico)
        self.fails("Uma variante de Zico", trade.buy, self.two, other)
        owners = lambda: {row[0]: row[1] for row in self.db.execute("SELECT team_id, paid FROM editor_squad WHERE catalog_id = ?", (zico,))}
        self.assertEqual(owners(), {self.one["id"]: 20, self.two["id"]: 20})
        # Cada um vende o seu: a venda de um não aparece no elenco do outro, e só o exemplar vendido muda de time.
        store.update_season(self.db, self.season, max_teams=3)
        store.join(self.db, self.season, self.players[2], "TITAS", "TIT")
        three = store.team_of(self.db, self.season, self.players[2])
        self.money(200, self.players[2])
        trade.offer(self.db, self.one, zico, "fixed", 15)
        self.assertEqual([p["listed"] for team in (self.one, self.two) for p in store.squad(self.db, team["id"])], ["fixed", None])
        trade.offer(self.db, self.two, zico, "auction", 5)
        sales = {row["seller_id"]: row["listing_id"] for row in trade.listings(self.db, self.season)}
        self.assertEqual(len(sales), 2)
        self.fails("já está no seu time", trade.take, self.two, sales[self.one["id"]], 15)
        self.assertIn("Já está no seu elenco", self.client(self.players[1]).get(f"/temporada/{self.season}/negocios").get_data(as_text=True))
        trade.bid(self.db, three, sales[self.two["id"]], 5)
        self.fails("já está ganhando um leilão de Zico", trade.take, three, sales[self.one["id"]], 15)
        self.fails("já está ganhando um leilão de Zico", trade.buy, three, zico)
        self.assertIn("Você está ganhando um leilão dele", cards("", 2))
        # O organizador tira o de um time: a venda do outro continua, e o lance também.
        trade.take_out(self.db, self.one, zico)
        self.assertEqual([row["seller_id"] for row in trade.listings(self.db, self.season)], [self.two["id"]])
        trade.give(self.db, self.one, zico)
        self.db.execute("UPDATE editor_listings SET ends_at = '2020-01-01T00:00:00+00:00'")
        self.db.commit()
        trade.settle(self.db, self.season)
        self.assertEqual(owners(), {self.one["id"]: 0, three["id"]: 5})
        self.assertIn(f'name="jogador" value="{zico}"', cards(""))
        manage = self.client(admin=True).get(f"/temporada/{self.season}/gerenciar/time/{self.two['id']}").get_data(as_text=True)
        self.assertNotIn("TITAS", manage)
        self.assertIn("Incluir Zico", manage)
        prices = self.client(admin=True).get(f"/temporada/{self.season}/gerenciar/jogadores").get_data(as_text=True)
        self.assertEqual((prices.count('data-name="zico"'), prices.count("Fora do elenco")), (2, 0))

    def test_shared_players_from_season_to_season(self):
        zico, rai = (add_catalog(self.db, name, price=20) for name in ("Zico", "Rai"))
        self.share()
        for team in (self.one, self.two):
            trade.buy(self.db, team, zico)
        trade.buy(self.db, self.one, rai)
        self.fails(r"em mais de um time \(Zico\)", store.update_details, self.season, details("Temporada 1", shared_players=0))
        store.update_season(self.db, self.season, "closed")
        self.fails("em mais de um time", store.create_season, self.players[0], details("Temporada 2"))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM editor_seasons").fetchone()[0], 1)
        new = store.create_season(self.db, self.players[0], details("Temporada 2", shared_players=1))[0]
        one, two = (store.team_of(self.db, new, player) for player in self.players[:2])
        # O contrato de cada time é dele: um renova, o outro põe à venda, e o prazo só solta quem não fez nada.
        contracts.sell(self.db, one, zico)
        self.assertEqual(contracts.renew(self.db, two), (1, 20 * 20))
        self.assertEqual([row["seller_id"] for row in trade.listings(self.db, new)], [one["id"]])
        self.db.execute("UPDATE editor_seasons SET created_at = '2020-01-01T00:00:00+00:00' WHERE id = ?", (new,))
        self.db.commit()
        contracts.settle(self.db, store.season(self.db, new))
        self.assertEqual([[p["name"] for p in store.squad(self.db, team["id"])] for team in (one, two)], [["Zico"], ["Zico"]])
        contracts.release(self.db, one, zico)
        self.assertFalse(trade.listings(self.db, new))
        store.update_details(self.db, new, details("Temporada 2", shared_players=0))      # já não há repetidos
        self.fails("já é do RAIO FC", trade.buy, one, zico)

    def test_shared_players_on_an_old_database(self):
        """O banco de antes da opção: um dono e uma venda por versão viram regra do código, e nada se perde."""
        zico = add_catalog(self.db, "Zico", price=20)
        trade.buy(self.db, self.one, zico)
        trade.offer(self.db, self.one, zico, "auction", 7)
        trade.bid(self.db, self.two, trade.listings(self.db, self.season)[0]["listing_id"], 8)
        before = [tuple(row) for row in self.db.execute("SELECT * FROM editor_listings")]
        old_table = self.db.execute("SELECT sql FROM sqlite_master WHERE name = 'editor_listings'").fetchone()[0].replace("UNIQUE (seller_id,", "UNIQUE (season_id,")
        old_index = "CREATE UNIQUE INDEX IF NOT EXISTS editor_squad_owner_idx ON editor_squad (season_id, catalog_id) WHERE starter = 0"
        self.db.executescript("CREATE TABLE copia AS SELECT * FROM editor_listings; DROP TABLE editor_listings;" + old_table + ";"
                              "INSERT INTO editor_listings SELECT * FROM copia; DROP TABLE copia; DROP INDEX editor_squad_owner_idx;" + old_index + ";"
                              "ALTER TABLE editor_seasons DROP COLUMN shared_players; ALTER TABLE editor_seasons DROP COLUMN squad_caps;")
        for _again in range(2):
            store.ensure_schema(self.db)
            self.assertEqual([tuple(row) for row in self.db.execute("SELECT * FROM editor_listings")], before)
        self.assertEqual(store.season(self.db, self.season)["shared_players"], 0)
        self.assertEqual(store.squad_caps(store.season(self.db, self.season)), [[None] * 4] * 3)
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())
        self.share()
        third = add_catalog(self.db, "Rai", price=20)
        for team in (self.one, self.two):
            trade.buy(self.db, team, third)
            trade.offer(self.db, team, third, "fixed", 9)
        self.db.executescript(old_index)      # voltar à versão anterior do site não falha com jogadores repetidos

    def test_leading_auction_blocks_the_other_version(self):
        ids = [add_catalog(self.db, "Ronaldo", price=20, teams=f"Brasil {year}") for year in (1994, 1998, 2002)]
        trade.buy(self.db, self.one, ids[0])
        trade.offer(self.db, self.one, ids[0], "auction", 5)
        trade.bid(self.db, self.two, trade.listings(self.db, self.season)[0]["listing_id"], 5)
        self.fails(r"ganhando o leilão de uma variante de Ronaldo: Ronaldo \(Brasil 1994\)", trade.buy, self.two, ids[1])
        # Homônimos: unir criaria duas versões no mesmo time quando o leilão terminasse.
        store.separate(self.db, ids[2], self.players[0])
        trade.buy(self.db, self.two, ids[2])
        self.fails("um time já tem duas", store.unite, ids[2], self.players[0])
        self.db.execute("UPDATE editor_listings SET ends_at = '2020-01-01T00:00:00+00:00'")
        self.db.commit()
        trade.settle(self.db, self.season)
        self.assertEqual(self.owner(ids[0]), self.two["id"])
        trade.buy(self.db, self.one, ids[1])      # quem vendeu pode comprar outra versão

    def test_new_team_starts_with_the_default_squad(self):
        store.update_season(self.db, self.season, "open", max_teams=4)
        with mock.patch.object(starters, "PLAYERS", self.default_squad):
            fourth = add_player(self.db, "quarto")
            self.db.commit()
            store.join(self.db, self.season, self.players[2], "TITAS", "TIT")
            store.join(self.db, self.season, fourth, "QUARTO", "QUA")
        three, four = (self.db.execute("SELECT * FROM editor_teams WHERE name = ?", (name,)).fetchone() for name in ("TITAS", "QUARTO"))
        self.money(200, self.players[2])
        squad = store.squad(self.db, three["id"])
        self.assertEqual({p["name"] for p in squad}, {name for name, _attr in self.default_squad})
        self.assertEqual([p["name"] for p in squad if p["position"] == 0], ["Ivanov", "Zamepov", "Kelsen"])
        self.assertEqual({p["id"] for p in squad}, {p["id"] for p in store.squad(self.db, four["id"])})      # cada time tem os seus
        info = store.summary(self.db, three, squad)
        self.assertEqual((info["signed"], info["steps"]["squad"], info["spent"], info["left"]), (23, True, 0, 200))
        ids = {p["name"]: p["id"] for p in squad}
        for sale in (lambda *a: trade.offer(*a, "fixed", 10), lambda *a: trade.offer(*a, "auction", 10), trade.quick_sell):
            self.fails("só dispensados", sale, three, ids["Castoro"])
        self.fails("não tem contrato a renovar", contracts.renew, three, ids["Castoro"])
        trade.buy(self.db, three, add_catalog(self.db, "Miranda", price=5))              # o de verdade é outra pessoa
        trade.buy(self.db, three, add_catalog(self.db, "Zico", price=5))
        self.fails("dispense um", trade.buy, three, add_catalog(self.db, "Rai", price=5))
        client, url = self.client(self.players[2]), f"/temporada/{self.season}/contrato/dispensar"
        page = client.get(f"/temporada/{self.season}/elenco").get_data(as_text=True)
        self.assertEqual((page.count('data-dialog="dispensar-inicial"'), page.count('data-dialog="vender"')), (23, 2))
        self.assertNotIn("Elenco inicial", client.get(f"/temporada/{self.season}/mercado?situacao=todos").get_data(as_text=True))
        client.post(url, data={"csrf_token": CSRF, "jogador": ids["Kelsen"]})
        self.assertIn("Kelsen saiu do seu elenco.", client.get(f"/temporada/{self.season}/elenco").get_data(as_text=True))
        self.assertEqual((len(store.squad(self.db, three["id"])), len(store.squad(self.db, four["id"]))), (24, 23))
        client.post(url, data={"csrf_token": CSRF, "jogador": next(p["id"] for p in store.squad(self.db, three["id"]) if p["name"] == "Zico")})
        self.assertEqual(len(store.squad(self.db, three["id"])), 24)      # comprado e com contrato: não se dispensa
        self.assertEqual(len(formation.resolve({}, store.roster(store.squad(self.db, four["id"])))["lineup"]), 23)
        # Na temporada seguinte o time vem com eles, sem contrato a renovar; quem foi comprado tem.
        store.update_season(self.db, self.season, "closed")
        new = store.create_season(self.db, self.players[0], details("Temporada 2"))[0]
        rows = store.squad(self.db, store.team_of(self.db, new, self.players[2])["id"])
        self.assertEqual((sum(p["starter"] for p in rows), {p["name"] for p in rows if p["pending"]}), (22, {"Miranda", "Zico"}))

    def test_draw_skips_people_the_team_has(self):
        for year in (1994, 1998, 2002):
            add_catalog(self.db, "Ronaldo", price=90, teams=f"Brasil {year}")
        add_catalog(self.db, "Zico", price=90)
        for i in range(4):
            add_catalog(self.db, f"Comum{i}", price=10)
        store.update_season(self.db, self.season, "open", max_teams=2, elite_percent=50)
        self.db.execute("INSERT INTO editor_squad SELECT ?, person_key, ?, id, ?, price, 0, 0 FROM editor_players WHERE teams = 'Brasil 1994'",
                        (self.season, self.one["id"], now()))
        self.db.commit()
        self.assertEqual(trade.draw(self.db, self.one), 1)      # só o Zico
        self.assertEqual(trade.draw(self.db, self.two), 2)      # o Zico também, e uma versão só do Ronaldo

    def test_budget_squad_size_and_keepers(self):
        self.fails("Saldo insuficiente", trade.buy, self.one, add_catalog(self.db, "Caro", price=201))
        for i in range(23):
            trade.buy(self.db, self.one, add_catalog(self.db, f"Linha{i}", price=5))
        self.assertFalse(store.summary(self.db, self.one, store.squad(self.db, self.one["id"]))["steps"]["squad"])      # sem goleiro
        self.fails("goleiros", trade.buy, self.one, add_catalog(self.db, "Linha99", price=5))
        for i in range(2):
            trade.buy(self.db, self.one, add_catalog(self.db, f"Gol{i}", position=0, price=5))
        self.fails("já tem 25", trade.buy, self.one, add_catalog(self.db, "Extra", price=5))
        info = store.summary(self.db, self.one, store.squad(self.db, self.one["id"]))
        self.assertEqual((info["count"], info["left"], info["steps"]["squad"], info["ready"]), (25, 75, True, False))
        self.db.execute("UPDATE editor_players SET price = 9 WHERE name = 'Gol0'")      # preço novo não muda o que já foi pago
        self.db.commit()
        self.assertEqual(self.left(self.one), (75, 0))
        self.assertEqual(wallet.balance(self.db, self.players[0]), 7500)      # é a mesma carteira dos campeonatos

    def test_names_and_places(self):
        self.fails("Todas as vagas", store.join, self.season, self.players[2], "TITAS", "TIT")
        self.fails("Já existe um time com esse nome", store.rename, self.one, "raio fc", "LOB")
        self.fails("sigla", store.rename, self.one, "LOBOS", "rai")
        for bad in ("", "AÇÃO", "NOME GRANDE DEMAIS", "-X", "A;B"):
            self.fails("Nome do time", store.rename, self.one, bad, "LOB")
        store.rename(self.db, self.one, "lobos  do mar", "ldm")
        self.assertEqual(store.team_of(self.db, self.season, self.players[0])["name"], "LOBOS DO MAR")

    def test_closed_season_blocks_changes(self):
        player = add_catalog(self.db, "Zico")
        client, base = self.client(self.players[0]), f"/temporada/{self.season}/"
        pages = [(client.get(base + path).get_data(as_text=True), button) for path, button in (("bandeira", "Salvar nome e bandeira"), ("uniformes", "Salvar uniformes"))]
        self.assertTrue(all(button in page and " inert" not in page for page, button in pages))
        store.update_season(self.db, self.season, "closed", max_teams=2)
        for path in ("bandeira", "uniformes"):
            page = client.get(base + path).get_data(as_text=True)
            self.assertIn("edições desta temporada estão encerradas", page)
            self.assertIn(" inert", page)
        self.fails("encerradas", trade.buy, self.one, player)
        self.fails("encerradas", store.rename, self.one, "OUTRO", "OUT")

    def test_nothing_changes_after_closing(self):
        """Todas as ações das abas do time, pelo site: depois de encerrar, nenhuma muda o banco."""
        ids = self.full(self.one, self.players[0])
        free, client, base = add_catalog(self.db, "Livre", price=2), self.client(self.players[0]), f"/temporada/{self.season}/"
        trade.offer(self.db, self.one, ids[5], "fixed", 9)
        sale = trade.listings(self.db, self.season)[0]["listing_id"]
        for path in ("formacao", "estrategia"):
            page = client.get(base + path).get_data(as_text=True)
            self.assertIn("data-save", page)
            self.assertNotIn("te-view", page)
        store.update_season(self.db, self.season, "closed")
        self.money(900, self.players[0])
        tables = ("editor_teams", "editor_squad", "editor_listings", "editor_deals", "editor_draws", "wallet_entries")

        def state():
            return [[tuple(row) for row in self.db.execute(f"SELECT * FROM {table}")] for table in tables]
        before, design = state(), json.dumps({"home": {"number": "#ffffff"}, "away": {"number": "#ffffff"}})
        forms = {"comprar": {"jogador": free}, "sortear": {}, "formacao": {"formacao": "{}"}, "estrategia": {"estrategia": "{}"},
                 "vender": {"jogador": ids[6], "tipo": "fixa", "valor": 5}, "vender?rapida": {"jogador": ids[6], "tipo": "rapida"},
                 f"negocios/{sale}/comprar": {"valor": 9}, f"negocios/{sale}/lance": {"valor": 9}, f"negocios/{sale}/cancelar": {},
                 **{f"contrato/{action}": {"jogador": ids[6]} for action in ("inscricao", "renovar", "renovar-todos", "vender", "dispensar")}}
        for path, values in forms.items():
            sent = client.post(base + path, data={"csrf_token": CSRF, **values}, follow_redirects=True)
            self.assertIn("encerradas", sent.get_json()["error"] if sent.is_json else sent.get_data(as_text=True), path)
        client.post(base + "bandeira", data={"csrf_token": CSRF, "nome": "OUTRO", "sigla": "OUT", "desenho": "{}", "bandeira": (io.BytesIO(png(flags.SHEET)), "f.png")})
        client.post(base + "uniformes", data={"csrf_token": CSRF, "desenho": design, "uniforme1": (io.BytesIO(png(kit.SIZE)), "a.png"),
                                              "uniforme2": (io.BytesIO(png(kit.SIZE)), "b.png")})
        self.assertEqual(state(), before)
        buttons = ("data-save", "data-drag", "data-drop", "data-reset", "data-renumber", "data-dialog=\"vender\"", "data-dialog=\"sortear\"", "Comprar", "Salvar")
        for path in ("elenco", "formacao", "estrategia", "mercado", "negocios", "bandeira", "uniformes"):
            page = client.get(base + path).get_data(as_text=True)
            self.assertEqual([b for b in buttons if b in page.split("<h1>")[1]], [], path)

    def test_visit_another_team(self):
        ids = self.full(self.one, self.players[0])
        trade.offer(self.db, self.one, ids[5], "fixed", 9)
        self.db.execute("UPDATE editor_teams SET home = x'01', away = x'01', kit_design = ? WHERE id = ?",
                        (json.dumps({"home": {"number": "#ffffff", "image": "data:segredo"}, "away": {"number": "#101010"}}), self.one["id"]))
        self.db.commit()
        base, visit = f"/temporada/{self.season}", f"/temporada/{self.season}/time/{self.one['id']}/"
        season = self.client(self.players[1]).get(base).get_data(as_text=True)
        self.assertIn(f'href="{visit}"', season)
        self.assertIn(f'href="{base}/elenco" aria-label="Ver o time RAIO FC"', season)
        self.assertNotIn(">A5<", season)                       # sem nomes de jogadores no card
        for client in (self.client(self.players[1]), self.client(self.players[2]), self.client()):
            for path, text in (("", "te-player"), ("elenco", "Venda fixa"), ("formacao", "te-view"), ("uniformes", "data-kit-view")):
                page = client.get(visit + path).get_data(as_text=True).split("<h1>")[1]
                self.assertIn(text, page, path)
                self.assertIn("Time de <strong>jog0</strong> · 23 jogadores", page)
                for hidden in ("<form method=\"post\" enctype", "data-save", "data-drag", "data-dialog=\"vender\"", "Cancelar", "segredo", "Saldo", "contrato"):
                    self.assertNotIn(hidden, page, path)
            for path in ("estrategia", "mercado", "bandeira"):
                self.assertEqual(client.get(visit + path).status_code, 404)
        own = self.client(self.players[0])
        self.assertEqual([own.get(visit + path).location for path in ("", "formacao")], [base + "/elenco", base + "/formacao"])
        self.assertEqual(self.client().get(f"{base}/time/999/").status_code, 404)
        empty = self.client(self.players[0]).get(f"{base}/time/{self.two['id']}/")
        self.assertIn("ainda não tem jogadores", empty.get_data(as_text=True))
        for path in ("formacao", "uniformes"):
            self.assertIn("Este time ainda não tem", own.get(f"{base}/time/{self.two['id']}/{path}").get_data(as_text=True))

    def test_formation_page(self):
        client, page = self.client(self.players[0]), f"/temporada/{self.season}/formacao"

        def send(value):
            return client.post(page, data={"csrf_token": CSRF, "formacao": json.dumps(value)}).get_json()
        self.assertIn("pelo menos 11 jogadores", client.get(page).get_data(as_text=True))
        self.assertIn("error", client.post(page, data={"csrf_token": CSRF, "formacao": "{}"}).get_json())
        for i, position in enumerate([0, 0] + [1] * 5 + [3] * 8 + [6] * 8):
            trade.buy(self.db, self.one, add_catalog(self.db, f"J{i}", position=position, price=5))
        self.assertIn("data-formation", client.get(page).get_data(as_text=True))
        players = store.roster(store.squad(self.db, self.one["id"]))
        whole = formation.resolve(None, players)
        good = json.loads(json.dumps({"scheme": whole["scheme"], "spots": whole["spots"], "lineup": [p["id"] for p in whole["lineup"]],
                                      "numbers": whole["numbers"], "radar": whole["radar"]}))
        for change, text in (({"scheme": 16}, "inválida"), ({"scheme": True}, "inválida"), ({"spots": [[1, 1]] * 10}, "inválida"),
                             ({"radar": [0, 8]}, "inválida"),
                             ({"lineup": good["lineup"][:-1]}, "elenco mudou"), ({"lineup": good["lineup"][::-1]}, "goleiro"),
                             ({"lineup": [[1]] * 23}, "inválida"), ({"numbers": [0, *range(2, 24)]}, "de 1 a 32"),
                             ({"numbers": [33, *range(2, 24)]}, "de 1 a 32"), ({"numbers": [5, *range(2, 24)]}, "mesmo número")):
            self.assertIn(text, send({**good, **change})["error"], change)
        self.assertEqual(send(good), {"ok": True})
        team = store.team_of(self.db, self.season, self.players[0])
        self.assertEqual(json.loads(team["tactics"]), good)

        # A outra página grava só os cobradores e os botões; o goleiro também cobra.
        other, eleven = page.replace("formacao", "estrategia"), good["lineup"][:11]
        self.assertIn("data-plan", client.get(other).get_data(as_text=True))

        def send_plan(value):
            return client.post(other, data={"csrf_token": CSRF, "estrategia": json.dumps(value)}).get_json()
        plan = {"takers": [eleven[0], eleven[3], eleven[3], eleven[8], eleven[10], eleven[5]], "buttons": [0, 1, 11, 12],
                "formations": [0, 15]}
        for change, text in (({"buttons": [0, 1, 2, 13]}, "Estratégias inválidas"), ({"formations": [0, 16]}, "Estratégias inválidas"),
                             ({"formations": None}, "Estratégias inválidas"), ({"takers": eleven[:5]}, "Cobradores inválidos"),
                             ({"takers": [[1]] * 6}, "Cobradores inválidos"), ({"takers": [good["lineup"][15]] * 6}, "escalação mudou")):
            self.assertIn(text, send_plan({**plan, **change})["error"], change)
        self.assertEqual(send_plan(plan), {"ok": True})

        def saved():
            row = store.team_of(self.db, self.season, self.players[0])
            return row, json.loads(row["tactics"]), formation.resolve(json.loads(row["tactics"]), store.roster(store.squad(self.db, row["id"])))
        self.assertEqual(saved()[1], {**good, **plan})
        self.assertEqual((saved()[2]["kickers"], saved()[2]["formations"]), ([0, 3, 3, 8, 10, 5], [0, 15]))
        # Trocar o titular de lugar não muda quem cobra; no banco, outro titular assume.
        moved = list(good["lineup"])
        moved[3], moved[9], moved[8], moved[20] = moved[9], moved[3], moved[20], moved[8]
        self.assertEqual(send({**good, "lineup": moved}), {"ok": True})
        self.assertEqual((saved()[1]["takers"], saved()[1]["buttons"]), (plan["takers"], plan["buttons"]))
        self.assertEqual(saved()[2]["kickers"][:3], [0, 9, 9])
        self.assertIn(saved()[2]["kickers"][3], range(1, 11))
        trade.offer(self.db, team, eleven[5], "fixed", 5)
        trade.take(self.db, self.two, trade.listings(self.db, self.season)[0]["listing_id"], 5)
        self.assertEqual([client.get(p).status_code for p in (page, other)], [200, 200])

    def test_names_already_in_the_market_are_repaired(self):
        nouri, other = add_catalog(self.db, "A??t-Nouri", attr="01" * 12), add_catalog(self.db, "Sigursson", key="sigursson#lendas2")
        trade.buy(self.db, self.one, nouri)
        for _ in range(2):
            store.ensure_schema(self.db)
            rows = {row["id"]: tuple(row)[1:] for row in self.db.execute("SELECT id, name, search, person_key FROM editor_players WHERE id IN (?, ?)", (nouri, other))}
            self.assertEqual(rows, {nouri: ("Ait-Nouri", "aitnouri", "aitnouri"), other: ("Sigurdsson", "sigurdsson", "sigurdsson#lendas2")})
            self.assertEqual(self.db.execute("SELECT person_key FROM editor_squad WHERE catalog_id = ?", (nouri,)).fetchone()[0], "aitnouri")

    def test_players_for_sale_do_not_play(self):
        ids = [add_catalog(self.db, f"J{i}", position=p, price=5) for i, p in enumerate([0, 0, 0] + [1] * 5 + [3] * 8 + [6] * 8)]
        store.update_season(self.db, self.season, "open", max_teams=2, elite_percent=0)
        for i in ids:
            trade.buy(self.db, self.one, i)
        client, page = self.client(self.players[0]), f"/temporada/{self.season}/formacao"

        def team():
            return store.team_of(self.db, self.season, self.players[0])

        def info():
            return store.summary(self.db, team(), store.squad(self.db, self.one["id"]))

        def lineup():
            return formation.resolve(formation.load(team()["tactics"]), store.roster(store.active(store.squad(self.db, self.one["id"]))))
        whole = lineup()
        good = {k: whole[k] for k in ("scheme", "spots", "numbers", "radar")} | {"lineup": [p["id"] for p in whole["lineup"]]}

        def send(value):
            return client.post(page, data={"csrf_token": CSRF, "formacao": json.dumps(value)}).get_json()
        self.assertEqual(send(good), {"ok": True})
        self.assertNotIn("Jogadores à venda", client.get(page).get_data(as_text=True))
        self.assertTrue(info()["steps"]["squad"])
        # Um titular à venda sai da escalação, e a página o mostra à parte.
        sold = good["lineup"][4]
        trade.offer(self.db, team(), sold, "fixed", 9)
        html = client.get(page).get_data(as_text=True)
        self.assertIn("Jogadores à venda", html)
        self.assertEqual(html.count('aria-disabled="true"'), 1)
        self.assertNotIn(sold, [p["id"] for p in lineup()["lineup"]])
        self.assertIn("elenco mudou", send(good)["error"])
        self.assertEqual((info()["count"], info()["signed"]), (24, 23))
        # Cancelou sem mexer em nada: volta para a vaga e com o número dele.
        trade.withdraw(self.db, team(), trade.listings(self.db, self.season)[0]["listing_id"])
        self.assertEqual(([p["id"] for p in lineup()["lineup"]], lineup()["numbers"]), (good["lineup"], good["numbers"]))
        # Salvou sem ele: volta como reserva.
        trade.offer(self.db, team(), sold, "auction", 9)
        now_ = lineup()
        self.assertEqual(send({**good, "lineup": [p["id"] for p in now_["lineup"]], "numbers": now_["numbers"]}), {"ok": True})
        trade.withdraw(self.db, team(), trade.listings(self.db, self.season)[0]["listing_id"])
        self.assertEqual(lineup()["lineup"][-1]["id"], sold)
        # Fora da ISO enquanto está à venda; menos de 23 disponíveis deixa o time incompleto.
        self.db.execute("UPDATE editor_teams SET flag = x'01', home = x'01', away = x'01', kit_design = ? WHERE id = ?",
                        (json.dumps({s: {"number": "#ffffff"} for s in ("home", "away")}), self.one["id"]))
        self.db.commit()
        trade.offer(self.db, team(), sold, "fixed", 9)
        self.assertNotIn(sold, [p["id"] for p in store.for_build(self.db, self.season)[0]["tactics"]["lineup"]])
        trade.offer(self.db, team(), good["lineup"][5], "fixed", 9)
        self.assertEqual((info()["steps"]["squad"], store.for_build(self.db, self.season)), (False, []))
        for i in ids[:3]:
            trade.offer(self.db, team(), i, "fixed", 9)
        for p in (page, page.replace("formacao", "estrategia")):
            self.assertIn("que não estejam à venda", client.get(p).get_data(as_text=True))
        # Edições encerradas: quem não foi vendido volta a jogar.
        store.update_season(self.db, self.season, "closed", max_teams=2)
        self.assertEqual((info()["signed"], info()["steps"]["squad"]), (24, True))

    def test_flag_and_kits_forms(self):
        client = self.client(self.players[0])
        page = f"/temporada/{self.season}/"
        kits = {"home": {"number": "#ffffff"}, "away": {"number": "#101010"}}

        def send_kits(size=kit.SIZE, design=kits):
            return client.post(page + "uniformes", data={
                "csrf_token": CSRF, "desenho": json.dumps(design), "uniforme1": (io.BytesIO(png(size)), "a.png"),
                "uniforme2": (io.BytesIO(png(size)), "b.png")}, follow_redirects=True).get_data(as_text=True)
        self.assertIn("128 x 256", send_kits((64, 64)))
        self.assertIn("cor do número", send_kits(design={"home": {"number": "red"}, "away": {}}))
        self.assertIn("dois goleiros", send_kits(design={"home": {"number": "#ffffff", "gk": {"number": "azul"}}, "away": {"number": "#101010"}}))
        self.assertIn("Uniformes salvos", send_kits())
        html = client.post(page + "bandeira", data={"csrf_token": CSRF, "nome": "LOBOS", "sigla": "LOB", "desenho": '{"a": "</script>"}',
                                                    "bandeira": (io.BytesIO(png(flags.SHEET)), "f.png")}, follow_redirects=True).get_data(as_text=True)
        self.assertIn("Nome e bandeira salvos", html)
        self.assertNotIn('"</script>"', html)
        team = store.team_of(self.db, self.season, self.players[0])
        self.assertTrue(team["flag"] and team["home"] and team["away"])
        self.assertEqual(client.get(f"/temporada/time/{team['id']}/home.png").mimetype, "image/png")
        cards = client.get(f"/temporada/{self.season}").get_data(as_text=True)      # o card tem os dois uniformes; o time sem uniforme, nenhum
        self.assertEqual([cards.count(f'data-kit="/temporada/time/{t["id"]}/{kind}.png') for t in (team, self.two) for kind in ("home", "away")], [1, 1, 0, 0])
        self.assertEqual(client.get(f"/temporada/time/{team['id']}/kit_design.png").status_code, 404)

    KEY = "AIza-chave.de_teste-0123456789"

    def test_kit_ai_uses_the_key_of_each_player(self):
        """Modo IA: a foto é lida com a chave que veio no pedido, e a chave não fica em lugar nenhum."""
        client, page = self.client(self.players[0]), f"/temporada/{self.season}/uniformes"
        points = {k: [100 * i + 100, 200 + 300 * (k.startswith("right"))] for i, k in enumerate(kit_ai.POINTS)}
        answer = {"front": points, "back": None, "shorts": {"left_top": [1]}, "crest": [300, 400, 350, 1200], "font": "fina",
                  "cover": [{"what": "numero", "box": [10, 10, 90, 90]}, {"what": "torta", "box": [9, 9, 9, 9]}, "x"],
                  "color_shirt": "#FFCC00", "color_number": "vermelho"}

        def send(side="home", data=b"\xff\xd8\xff-foto", token=CSRF, key=self.KEY):
            sent = client.post(page + "/ia", data={"csrf_token": token, "lado": side, "chave": key, "foto": (io.BytesIO(data), "f.jpg")})
            return sent.get_json() if sent.is_json else sent.status_code
        with mock.patch.object(kit_ai, "ask", return_value=answer) as ask:
            self.assertIn("Foto não recebida", send(data=b"\x89PNG")["error"])
            self.assertIn("Escolha o Uniforme", send("outro")["error"])
            self.assertEqual(send(token="errado"), 400)
            for bad in ("", "curta", "com espaço no meio da chave aqui", "chave-com-linha-nova\nX-Outro: 1"):
                self.assertIn("Informe a sua chave do Google", send(key=bad)["error"])
            self.assertEqual(ask.call_count, 0)
            first = send()["id"]
            ask.assert_called_once_with(self.KEY, b"\xff\xd8\xff-foto", False)
            got = client.get(f"/temporada/uniformes/ia/{first}").get_json()
            result = got["result"]
            self.assertEqual((got["status"], result["found"], result["front"]["left_top"], result["back"], result["shorts"]), ("done", True, [200, 100], None, None))
            self.assertEqual((result["crest"], result["cover"], result["colors"], result["font"]), ([400, 300, 1000, 350], [[10, 10, 90, 90]], {"shirt": "#ffcc00"}, "fina"))
            self.assertEqual(client.get(f"/temporada/uniformes/ia/{first}.jpg").status_code, 404)      # a foto só é guardada ao salvar
            self.assertNotIn("-foto", "\n".join(self.db.iterdump()))
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM editor_kit_ai WHERE photo IS NOT NULL").fetchone()[0], 0)
            for other in (self.client(self.players[1]), self.client()):      # o resultado é só de quem enviou
                self.assertIn(other.get(f"/temporada/uniformes/ia/{first}").status_code, (302, 404))
            self.assertIn("id", send("home_gk"))
            self.assertTrue(ask.call_args[0][2])      # o goleiro tem o pedido dele
            html = client.get(page).get_data(as_text=True)
            self.assertIn('id="como-chave"', html)
            self.assertNotIn(self.KEY, html)
            self.assertNotIn(self.KEY, "\n".join(self.db.iterdump()))
            store.update_season(self.db, self.season, "closed")
            self.assertIn("encerradas", send("away")["error"])

    def test_kit_ai_photo_is_kept_only_with_the_saved_kit(self):
        """A foto e os pontos só ficam guardados no Salvar uniformes, e só do uniforme que está no Modo IA."""
        client = self.client(self.players[0])

        def save(modes, photos=(), status="Uniformes salvos", season=self.season):
            design = {side: {"number": "#ffffff", "gk": {"number": "#ffffff"}} for side in ("home", "away")}
            for side, (mode, ai) in modes.items():
                kit_of = design[side[:4]]["gk"] if side.endswith("_gk") else design[side]
                kit_of.update(mode=mode, ai=ai)
            sent = {"csrf_token": CSRF, "desenho": json.dumps(design), "uniforme1": (io.BytesIO(png(kit.SIZE)), "1.png"), "uniforme2": (io.BytesIO(png(kit.SIZE)), "2.png"),
                    **{f"foto_{side}": (io.BytesIO(data), "foto.jpg") for side, data in photos}}
            self.assertIn(status, client.post(f"/temporada/{season}/uniformes", data=sent, follow_redirects=True).get_data(as_text=True))
            return json.loads(self.db.execute("SELECT kit_design FROM editor_teams WHERE id = ?", (self.one["id"],)).fetchone()[0])

        def kept():
            return {row["id"]: bytes(row["photo"]) for row in self.db.execute("SELECT id, photo FROM editor_kit_ai WHERE photo IS NOT NULL")}
        one, two, three = (b"\xff\xd8\xff" + name for name in (b"um", b"dois", b"tres"))
        # Uniforme 1 e o goleiro dele no Modo IA; o Uniforme 2 tem rascunho, mas está no Simples.
        saved = save({"home": ("ai", {"id": 7, "front": 1}), "home_gk": ("ai", {"id": 8}), "away": ("simple", {"id": 9})}, [("home", one), ("home_gk", two)])
        home, keeper = saved["home"]["ai"]["id"], saved["home"]["gk"]["ai"]["id"]
        self.assertEqual((saved["home"]["ai"]["front"], saved["away"]["ai"], kept()), (1, None, {home: one, keeper: two}))
        self.assertEqual(client.get(f"/temporada/uniformes/ia/{home}.jpg").data, one)
        for other in (self.client(self.players[1]), self.client()):      # a foto é só do dono
            self.assertIn(other.get(f"/temporada/uniformes/ia/{home}.jpg").status_code, (302, 404))
        # Salvar de novo sem foto nova mantém a mesma; uma foto nova entra no lugar.
        again = save({"home": ("ai", {"id": home}), "home_gk": ("ai", {"id": keeper})}, [("home_gk", three)])
        self.assertEqual((again["home"]["ai"]["id"], kept()), (home, {home: one, again["home"]["gk"]["ai"]["id"]: three}))
        self.assertNotEqual(again["home"]["gk"]["ai"]["id"], keeper)
        # Foto errada: nada muda.
        before = kept()
        self.assertEqual(save({"home": ("ai", {"id": 5})}, [("home", b"texto")], "Foto não recebida"), again)
        self.assertEqual(kept(), before)
        # A temporada nova traz o uniforme com a foto: salvo nela em outro modo, o rascunho sai, mas a foto fica para a antiga.
        store.update_season(self.db, self.season, "closed")
        new = store.create_season(self.db, self.players[0], details("Temporada 2"))[0]
        self.one = store.team_of(self.db, new, self.players[0])
        self.assertIsNone(save({"home": ("simple", {"id": home})}, season=new)["home"]["ai"])
        self.assertEqual(kept(), before)
        self.db.execute("UPDATE editor_teams SET kit_design = ''")
        self.db.commit()
        store.ensure_schema(self.db)      # a publicação apaga as que não estão em nenhum uniforme
        self.assertEqual(kept(), {})

    def test_kit_ai_waits_its_turn_and_recovers(self):
        insert = "INSERT INTO editor_kit_ai (season_id, player_id, side, status, photo, at) VALUES (?, ?, 'home', 'running', x'ffd8ff', ?)"
        self.db.execute(insert, (self.season, self.players[0], now()))
        self.db.commit()
        photo = lambda: mock.Mock(read=lambda _n: b"\xff\xd8\xff")
        self.fails("ainda está lendo", lambda db: kit_ai.start(self.app, db, self.one, "away", photo(), self.KEY))
        self.db.execute("UPDATE editor_kit_ai SET at = '2020-01-01'")      # o servidor reiniciou no meio
        self.db.commit()
        lost = self.db.execute("SELECT id FROM editor_kit_ai").fetchone()[0]
        self.assertEqual(kit_ai.status(self.db, self.players[0], lost), ("failed", None))
        for _ in range(kit_ai.HOURLY):
            self.db.execute("INSERT INTO editor_kit_ai (season_id, player_id, side, status, at) VALUES (?, ?, 'home', 'failed', ?)", (self.season, self.players[0], now()))
        self.db.commit()
        self.fails("Espere uma hora", lambda db: kit_ai.start(self.app, db, self.one, "away", photo(), self.KEY))

    def test_kit_map_is_rebuilt_from_the_base_iso(self):
        """Depois de uma atualização que muda o mapa do uniforme, a primeira visita o refaz."""
        folder = Path(self.app.config["EDITOR_DIR"])
        client = self.app.test_client()
        with mock.patch.object(catalog, "prepare", side_effect=ValueError("Falta a ISO base")):
            self.assertEqual(client.get("/temporada/mapa-uniforme.bin").status_code, 404)

        def prepare(_isos, assets):
            Path(assets).mkdir(parents=True, exist_ok=True)
            (Path(assets) / kit.MAP_FILE).write_bytes(b"mapa")
        with mock.patch.object(catalog, "prepare", side_effect=prepare) as call:
            for _ in range(2):
                with client.get("/temporada/mapa-uniforme.bin") as got:
                    self.assertEqual(got.data, b"mapa")
        self.assertEqual(call.call_count, 1)
        self.assertTrue((folder / kit.MAP_FILE).exists())

    def test_kit_ai_falls_back_to_the_next_model(self):
        good = {"candidates": [{"content": {"parts": [{"text": '{"front": null}'}]}}]}
        down = urllib.error.HTTPError("u", 503, "x", {}, io.BytesIO(b"cheio"))
        with mock.patch.object(kit_ai.urllib.request, "urlopen", side_effect=[down, io.BytesIO(json.dumps(good).encode())]) as call:
            self.assertEqual(kit_ai.ask("segredo", b"foto"), {"front": None})
        self.assertIn(kit_ai.MODELS[1], call.call_args[0][0].full_url)
        self.assertNotIn("segredo", call.call_args[0][0].full_url)
        for last, reason in ((OSError("sem rede"), ""), (None, "full")):      # full: só se todos disserem que a cota acabou
            down = [urllib.error.HTTPError("u", 429, "x", {}, io.BytesIO(b"cota")) for _ in kit_ai.MODELS]
            down[-1] = last or down[-1]
            with mock.patch.object(kit_ai.urllib.request, "urlopen", side_effect=down), self.assertRaisesRegex(kit_ai.AiDown, "429 cota") as caught:
                kit_ai.ask("segredo", b"foto")
            self.assertEqual(caught.exception.reason, reason)
        for code, said in ((400, b'{"reason": "API_KEY_INVALID", "chave": "segredo"}'), (401, b"x"), (403, b"x")):      # chave recusada: nem tenta os outros
            down = urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(said))
            with mock.patch.object(kit_ai.urllib.request, "urlopen", side_effect=down) as call, self.assertRaises(kit_ai.AiDown) as caught:
                kit_ai.ask("segredo", b"foto")
            self.assertEqual((caught.exception.reason, call.call_count), ("key", 1))
            self.assertNotIn("segredo", str(caught.exception))
        self.assertFalse(kit_ai.clean({"front": None})["found"])

    def test_squad_cards_show_body_and_position_groups(self):
        # Altura: bits 20-25 (+148 cm); pé: bits 94-95.
        for name, height, foot, position in (("Canhoto", 168, 1, 2), ("Destro", 202, 0, 6), ("Ambidestro", 185, 2, 6)):
            attr = (position | height - 148 << 20 | foot << 94).to_bytes(12, "little")
            self.assertEqual(catalog.body(attr), {"height": height, "foot": foot})
            trade.buy(self.db, store.team_of(self.db, self.season, self.players[0]),
                      add_catalog(self.db, name, position=position, price=10, attr=attr.hex()))
        client, page = self.client(self.players[0]), f"/temporada/{self.season}/"
        html = client.get(page + "elenco").get_data(as_text=True)
        self.assertEqual(html.count("data-group>"), 2)
        self.assertLess(html.index("Zagueiros e laterais"), html.index("Atacantes e pontas"))
        self.assertIn('<option value="2">Lateral</option><option value="6">Atacante</option></select>', html)
        card = html[html.index('data-name="canhoto"'):].split("</article>")[0]
        for text in ("168 cm", "Esquerdo", "Lendas", "Velocidade", "Vender"):
            self.assertIn(text, card)
        market = client.get(page + "mercado?situacao=todos").get_data(as_text=True)
        for name, text in (("destro", "202 cm</dd></div><div><dt>Pé preferido</dt><dd>Direito"), ("ambidestro", "Ambos")):
            card = market[market.index(f'data-name="{name}"'):].split("</article>")[0]
            self.assertIn(text, card)
            self.assertIn("No seu time", card)
            self.assertNotIn("Comprar", card)

    def test_player_card(self):
        add_catalog(self.db, "Arda", attr="460170a56b587dfff37fdb84", price=10, teams="Real Madrid · Turkiye")
        add_catalog(self.db, "Danilo", price=10, teams="América 2026")
        keeper = add_catalog(self.db, "Muralha", position=0, attr="400170a56b587dfff37fdb84", price=10, teams="Turquia 2002")
        client, page = self.client(self.players[0]), f"/temporada/{self.season}/"

        def card(path, name):
            html = client.get(page + path).get_data(as_text=True)
            return html[html.index(f'data-name="{name}"'):].split("</article>")[0]
        free = card("mercado", "arda")
        self.assertIn(f"/temporada/rosto/20-0-3-0-0-{cards.PLAIN}.png", free)
        self.assertIn("flags/tr.svg", free)
        # O preço e a ação ficam dentro do card, à direita da foto: antes do nome. Na ponta de baixo, de quem ele é.
        top, rest = free.split("<h3>")
        self.assertLess(top.index("te-face"), top.index("W$ 10"))
        self.assertLess(top.index("W$ 10"), top.index(">Comprar</button>"))
        self.assertIn('data-tip="Preço de tabela"', top)
        self.assertNotIn("<button", rest)
        self.assertIn('<p class="te-foot"></p>', rest)
        self.assertNotIn("flags/", card("mercado", "danilo"))      # "América" é clube, não os Estados Unidos
        # No time, a foto veste o uniforme dele, e o goleiro, o de goleiro. Cor inválida não chega ao endereço.
        trade.buy(self.db, self.one, keeper)
        design = {"home": {"shirt": "#0A7A2A", "keeper": "#f59e0b"}}
        self.db.execute("UPDATE editor_teams SET kit_design = ? WHERE id = ?", (json.dumps(design), self.one["id"]))
        self.db.commit()
        for path in ("elenco", "mercado?situacao=todos"):
            self.assertIn("/temporada/rosto/20-0-3-0-0-f59e0b.png", card(path, "muralha"))
        self.assertIn('<p class="te-foot" title="No seu time">No seu time</p>', card("mercado?situacao=todos", "muralha"))
        self.assertIn(">Vender</button>", card("elenco", "muralha").split("<h3>")[0])
        self.assertEqual(client.get(page + "elenco").get_data(as_text=True).count("O primeiro time que pagar o seu preço leva."), 2)      # só no (i): a dica e o nome acessível
        other = self.client(self.players[1]).get(page + "mercado?situacao=todos").get_data(as_text=True)      # nos outros, só a bandeira e o nome
        self.assertIn(f'<p class="te-foot" title="{self.one["name"]}">{self.one["name"]}</p>', other)
        # O goleiro com uniforme próprio: a cor escolhida ou, no Modo IA, a que saiu da foto.
        for keeper_kit, color in (({"shirt": "#112233"}, "112233"), ({"mode": "ai", "shirt": "#112233", "ai": {"colors": {"shirt": "#445566"}}}, "445566")):
            design["home"]["gk"] = keeper_kit
            self.db.execute("UPDATE editor_teams SET kit_design = ? WHERE id = ?", (json.dumps(design), self.one["id"]))
            self.db.commit()
            self.assertIn(f"/temporada/rosto/20-0-3-0-0-{color}.png", card("elenco", "muralha"))
        self.db.execute("UPDATE editor_teams SET kit_design = ? WHERE id = ?", (json.dumps({"home": {"keeper": '"><b>'}}), self.one["id"]))
        self.db.commit()
        self.assertIn(f"-{cards.PLAIN}.png", card("elenco", "muralha"))
        photo = self.app.test_client().get(f"/temporada/rosto/20-0-3-0-0-{cards.PLAIN}.png")      # sem login: a página do time é pública
        self.assertEqual((photo.status_code, photo.mimetype), (200, "image/png"))
        self.assertIn("immutable", photo.headers["Cache-Control"])
        self.assertEqual(self.app.test_client().get("/temporada/rosto/99-0-0-0-0-ffffff.png").status_code, 404)

    def test_market_groups_show_up_to_100(self):
        for i in range(120):
            add_catalog(self.db, f"Zaga{i:03}", position=1 + i % 2, price=10 + i)
        page = self.client(self.players[0]).get(f"/temporada/{self.season}/mercado").get_data(as_text=True)
        group = page[page.index('id="grupo-2"'):].split("</section>")[0]
        self.assertEqual(group.count("<article"), 100)
        self.assertIn('Zagueiros e laterais <span class="badge">120</span>', group)
        self.assertLess(group.index("Zaga100"), group.index("Zaga020"))      # do mais caro para o mais barato
        self.assertNotIn("Zaga000", group)
        self.assertNotIn("Zaga119", group)      # alto nível: depois dos que dá para comprar
        self.assertIn("mercado?#grupo-2", group)
        self.assertIn("até 100 jogadores", page)
        self.assertIn("Zaga000", self.client(self.players[0]).get(f"/temporada/{self.season}/mercado?nome=zaga000").get_data(as_text=True))
        self.assertIn("Somente por sorteio</p>", self.client(self.players[0]).get(f"/temporada/{self.season}/mercado?nome=zaga119").get_data(as_text=True))
        self.assertIn("Nenhum jogador com esse filtro", self.client(self.players[0]).get(f"/temporada/{self.season}/mercado?nome=xyz").get_data(as_text=True))

    def left(self, team):
        info = store.summary(self.db, team, store.squad(self.db, team["id"]))
        return info["left"], info["reserved"]

    def owner(self, catalog_id):
        row = self.db.execute("SELECT team_id FROM editor_squad WHERE catalog_id = ?", (catalog_id,)).fetchone()
        return row and row[0]

    def test_fixed_sale(self):
        zico = add_catalog(self.db, "Zico", price=50)
        trade.buy(self.db, self.one, zico)
        for value in (None, 0, -5, 10000):
            self.fails("valor inteiro", trade.offer, self.one, zico, "fixed", value)
        self.fails("venda fixa ou leilão", trade.offer, self.one, zico, None, 10)
        trade.offer(self.db, self.one, zico, "fixed", 80)
        self.fails("já está à venda", trade.offer, self.one, zico, "auction", 80)
        sale = trade.listings(self.db, self.season)[0]["listing_id"]
        self.fails("já é seu", trade.take, self.one, sale, 80)
        self.fails("O preço mudou", trade.take, self.two, sale, 10)
        self.fails("não está mais aberta", trade.bid, self.two, sale, 90)
        self.fails("Só o dono", trade.withdraw, self.two, sale)
        trade.withdraw(self.db, self.one, sale)
        self.assertEqual(self.owner(zico), self.one["id"])
        trade.offer(self.db, self.one, zico, "fixed", 201)
        sale = trade.listings(self.db, self.season)[0]["listing_id"]
        self.fails("Saldo insuficiente", trade.take, self.two, sale, 201)
        trade.withdraw(self.db, self.one, sale)
        trade.offer(self.db, self.one, zico, "fixed", 80)
        trade.take(self.db, self.two, trade.listings(self.db, self.season)[0]["listing_id"], 80)
        self.assertEqual(self.owner(zico), self.two["id"])
        self.assertEqual((self.left(self.one), self.left(self.two)), ((230, 0), (120, 0)))
        self.assertEqual([(h["seller"], h["buyer"], h["cents"]) for h in trade.history(self.db, self.season)], [("LOBOS", "RAIO FC", 8000)])

    def test_blocked_buy_button_says_why(self):
        store.update_season(self.db, self.season, "open", max_teams=2, elite_percent=0)
        ids = [add_catalog(self.db, f"P{i}", position=0 if i < 3 else 6, price=5) for i in range(26)]
        rich = add_catalog(self.db, "Caro", price=9000)
        self.db.commit()
        client, base = self.client(self.players[0]), f"/temporada/{self.season}/"

        def page(name="mercado"):
            return client.get(base + name).get_data(as_text=True)
        self.assertIn("Saldo insuficiente: Caro custa 9000", page())
        for i in ids[:24]:
            trade.buy(self.db, self.one, i)
        self.assertNotIn("já tem 25 jogadores. Venda", page())
        trade.buy(self.db, self.one, ids[24])
        self.assertIn('data-tip="Seu elenco já tem 25 jogadores. Venda ou dispense um antes de comprar outro."', page())
        trade.offer(self.db, self.one, ids[24], "fixed", 9)
        html = page()
        self.assertIn('comprar outro. Quem está à venda conta até ser vendido."', html)
        self.assertIn("<strong>25</strong> jogadores · 23 na ISO", html)
        for i in ids[20:22]:
            trade.offer(self.db, self.one, i, "fixed", 9)
        self.assertIn("<strong>25</strong> jogadores · 22/23 na ISO", page())
        self.fails("conta até ser vendido", trade.buy, self.one, ids[25])
        trade.buy(self.db, self.two, ids[25])
        trade.offer(self.db, self.two, ids[25], "auction", 5)
        self.assertIn('data-tip="Seu elenco já tem 25', page("negocios"))

    def test_quick_sale(self):
        zico = add_catalog(self.db, "Zico", price=33, position=6)
        rai = add_catalog(self.db, "Rai", price=20, position=6)
        self.db.commit()
        store.update_season(self.db, self.season, "open", max_teams=2, elite_percent=0)
        trade.buy(self.db, self.one, zico)
        trade.offer(self.db, self.one, zico, "fixed", 50)
        self.fails("Cancele a venda antes", trade.quick_sell, self.one, zico)
        self.fails("não está no seu time", trade.quick_sell, self.two, zico)
        trade.take(self.db, self.two, trade.listings(self.db, self.season)[0]["listing_id"], 50)
        before = wallet.balance(self.db, self.players[1])
        client, base = self.client(self.players[1]), f"/temporada/{self.season}/"
        squad = client.get(base + "elenco").get_data(as_text=True)
        self.assertIn('data-quick="40,00"', squad)
        ask = squad[squad.index('id="vender-rapida"'):].split("</dialog>")[0]      # a pergunta antes de vender, com o próprio formulário
        self.assertIn(f'action="{base}vender"', ask)
        self.assertIn('name="tipo" value="rapida"', ask)
        self.assertIn("Não dá para desfazer.", ask)
        page = client.post(base + "vender", data={"csrf_token": CSRF, "jogador": zico, "tipo": "rapida"}, follow_redirects=True).get_data(as_text=True)
        self.assertIn("Você recebeu W$40,00", page)      # 80% dos 50 que este dono pagou, não da tabela
        self.assertEqual(wallet.balance(self.db, self.players[1]) - before, 4000)
        self.assertIsNone(self.owner(zico))
        self.fails("não está no seu time", trade.quick_sell, self.two, zico)
        self.books_match()
        trade.buy(self.db, self.one, zico)              # voltou ao mercado pelo preço de tabela
        store.update_season(self.db, self.season, "open", max_teams=2, quick_percent=55)
        self.assertEqual(trade.quick_sell(self.db, self.one, zico)[1], 33 * 55)
        self.fails("Venda rápida", store.update_season, self.season, "open", max_teams=2, quick_percent=101)
        trade.buy(self.db, self.one, rai)
        self.db.execute("UPDATE editor_squad SET pending = 1")
        self.db.commit()
        self.fails("contrato dele venceu", trade.quick_sell, self.one, rai)
        store.update_season(self.db, self.season, "closed", max_teams=2)
        self.fails("encerradas", trade.quick_sell, self.one, rai)

    def test_squad_of_25_sends_23_to_the_iso(self):
        ids = [add_catalog(self.db, f"Gol{i}", position=0, price=5 + i) for i in range(3)]
        ids += [add_catalog(self.db, f"L{i}", position=1 + i % 7, price=7 + i % 3) for i in range(22)]
        store.update_season(self.db, self.season, "open", max_teams=2, elite_percent=0)
        for i in ids:
            trade.buy(self.db, self.one, i)
        players = store.roster(store.squad(self.db, self.one["id"]))

        def inside(saved):
            whole = formation.resolve(saved, players)
            self.assertEqual((len(whole["lineup"]), len(set(whole["numbers"]))), (25, 25))
            return whole["lineup"][:23], whole
        chosen, whole = inside(None)
        self.assertEqual(sum(p["position"] == 0 for p in chosen), 2)
        # Quem escalou com os 3 goleiros no fim: um volta para dentro.
        lineup = [p["id"] for p in whole["lineup"]]
        bench = [i for i in lineup[11:] if i not in ids[:3]] + [i for i in lineup[11:] if i in ids[:3]]
        chosen, _w = inside({"scheme": whole["scheme"], "lineup": lineup[:11] + bench})
        self.assertEqual(sum(p["position"] == 0 for p in chosen), 2)
        value = {"scheme": whole["scheme"], "spots": whole["spots"], "numbers": whole["numbers"], "radar": [-1, -1]}
        with self.assertRaisesRegex(formation.FormationError, "2 goleiros entre os 23"):
            formation.clean({**value, "lineup": lineup[:11] + bench}, players)
        out = lineup[:11] + bench[:10] + bench[12:] + bench[10:12]
        self.assertEqual(formation.clean({**value, "lineup": out}, players)["lineup"], out)
        self.db.execute("UPDATE editor_teams SET flag = x'01', home = x'01', away = x'01', tactics = ?, kit_design = ? WHERE id = ?",
                        (json.dumps({**value, "lineup": out}), json.dumps({"home": {"number": "#ffffff", "gk": {"number": "#102030"}}, "away": {"number": "#000000"}}), self.one["id"]))
        built = store.for_build(self.db, self.season)
        self.assertEqual([p["id"] for p in built[0]["tactics"]["lineup"]], out[:23])
        self.assertEqual(len(built[0]["tactics"]["numbers"]), 23)
        self.assertEqual((built[0]["home_numbers"], built[0]["away_numbers"]), (((255, 255, 255), (16, 32, 48)), ((0, 0, 0), (255, 255, 255))))
        page = self.client(self.players[0]).get(f"/temporada/{self.season}/formacao").get_data(as_text=True)
        self.assertIn("Fora da ISO", page)
        self.assertIn("<strong>25</strong> jogadores · 23 na ISO", page)

    def test_auction_mails(self):
        store.update_season(self.db, self.season, "open", max_teams=3)
        store.join(self.db, self.season, self.players[2], "TITAS", "TIT")
        zico = add_catalog(self.db, "Zico", price=50)
        trade.buy(self.db, self.one, zico)
        trade.offer(self.db, self.one, zico, "auction", 60)
        path = f"/temporada/{self.season}/negocios/{trade.listings(self.db, self.season)[0]['listing_id']}/lance"
        box, negocios = mailer.outbox(), f"/temporada/{self.season}/negocios"
        self.client(self.players[1]).post(path, data={"csrf_token": CSRF, "valor": 60})
        self.mail(box, self.players[0], "Seu leilão de Zico recebeu o primeiro lance", "RAIO FC deu W$ 60", "não pode mais ser cancelado",
                  "lances novos não mudam esse prazo", negocios)
        self.client(self.players[2]).post(path, data={"csrf_token": CSRF, "valor": 60})
        self.assertEqual(len(box), 0)                    # lance recusado
        self.client(self.players[2]).post(path, data={"csrf_token": CSRF, "valor": 75})      # o vendedor só sabe do primeiro
        self.mail(box, self.players[1], "Seu lance por Zico foi coberto", "TITAS deu W$ 75", "seu lance de W$ 60", "lances novos não mudam esse prazo", negocios)
        self.client().get(f"/temporada/{self.season}")
        self.assertEqual(len(box), 0)                    # ainda não terminou
        self.db.execute("UPDATE editor_listings SET ends_at = '2020-01-01T00:00:00+00:00'")
        self.db.commit()
        self.client().get(f"/temporada/{self.season}")      # quem abre a página não precisa ser dos times
        self.mail(box, self.players[0], "Zico foi vendido por W$ 75", "TITAS ficou com Zico", "no leilão", negocios, left=1)
        self.mail(box, self.players[2], "Você ganhou o leilão de Zico", "é do TITAS por W$ 75", f"/temporada/{self.season}/elenco")
        self.client().get(f"/temporada/{self.season}")
        self.assertEqual(len(box), 0)                    # uma vez só

    def test_fixed_sale_mail(self):
        zico = add_catalog(self.db, "Zico", price=50)
        trade.buy(self.db, self.one, zico)
        trade.offer(self.db, self.one, zico, "fixed", 80)
        path = f"/temporada/{self.season}/negocios/{trade.listings(self.db, self.season)[0]['listing_id']}/comprar"
        box = mailer.outbox()
        self.client(self.players[1]).post(path, data={"csrf_token": CSRF, "valor": 10})
        self.assertEqual(len(box), 0)                    # o preço não era esse: nada foi vendido
        self.client(self.players[1]).post(path, data={"csrf_token": CSRF, "valor": 80})
        self.mail(box, self.players[0], "Zico foi vendido por W$ 80", "RAIO FC ficou com Zico", "na venda fixa", f"/temporada/{self.season}/negocios")
        self.assertEqual(self.owner(zico), self.two["id"])

    def mail(self, box, player, subject, *parts, left=0):
        """O próximo e-mail da caixa é para player, com esse assunto e esses trechos; depois dele sobram left."""
        message = box.pop(0)
        to = self.db.execute("SELECT email FROM players WHERE id = ?", (player,)).fetchone()[0]
        self.assertEqual((message["To"], message["Subject"], len(box)), (to, subject, left))
        text = message.get_body(("plain",)).get_content()
        for part in parts:
            self.assertIn(part, text)

    def test_auction(self):
        store.update_season(self.db, self.season, "open", max_teams=3)
        store.join(self.db, self.season, self.players[2], "TITAS", "TIT")
        self.money(200, self.players[2])
        three = store.team_of(self.db, self.season, self.players[2])
        zico = add_catalog(self.db, "Zico", price=50)
        trade.buy(self.db, self.one, zico)
        trade.offer(self.db, self.one, zico, "auction", 60)
        sale = trade.listings(self.db, self.season)[0]["listing_id"]
        self.assertIsNone(trade.listings(self.db, self.season)[0]["ends_at"])       # sem lance, não termina
        self.fails("próprio leilão", trade.bid, self.one, sale, 70)
        self.fails("pelo menos 60", trade.bid, self.two, sale, 59)
        self.fails("Saldo insuficiente", trade.bid, self.two, sale, 201)
        trade.bid(self.db, self.two, sale, 60)
        ends = datetime.fromisoformat(trade.listings(self.db, self.season)[0]["ends_at"])
        self.assertAlmostEqual((ends - datetime.now(timezone.utc)).total_seconds() / 3600, 72, delta=.1)      # 3 dias, do primeiro lance
        self.fails("já é seu", trade.bid, self.two, sale, 70)
        self.fails("não pode mais ser cancelado", trade.withdraw, self.one, sale)
        self.assertEqual(self.left(self.two), (140, 60))
        self.fails("Saldo insuficiente", trade.buy, self.two, add_catalog(self.db, "Caro", price=150))
        self.fails("pelo menos 61", trade.bid, three, sale, 60)
        self.db.execute("UPDATE editor_listings SET ends_at = '2020-01-01T00:00:00+00:00'")
        self.db.commit()
        self.fails("já terminou", trade.bid, three, sale, 90)
        self.db.execute("UPDATE editor_listings SET ends_at = '2999-01-01T00:00:00+00:00'")
        self.db.commit()
        trade.bid(self.db, three, sale, 90)
        self.assertEqual((self.left(self.two), self.left(three)), ((200, 0), (110, 90)))
        self.assertEqual(trade.listings(self.db, self.season)[0]["ends_at"], "2999-01-01T00:00:00+00:00")      # o lance novo não muda o prazo
        trade.settle(self.db, self.season)
        self.assertEqual(self.owner(zico), self.one["id"])
        self.db.execute("UPDATE editor_listings SET ends_at = '2020-01-01T00:00:00+00:00'")
        self.db.commit()
        page = self.client(self.players[1]).get(f"/temporada/{self.season}/negocios").get_data(as_text=True)      # abrir a página entrega
        self.assertIn("<td>TITAS</td><td>W$90,00</td><td>Leilão</td>", page)
        self.assertEqual(self.owner(zico), three["id"])
        self.assertEqual((self.left(self.one), self.left(three)), ((240, 0), (110, 0)))

    def test_leading_auctions_hold_a_squad_place(self):
        zico = add_catalog(self.db, "Zico", price=50)
        trade.buy(self.db, self.one, zico)
        trade.offer(self.db, self.one, zico, "auction", 5)
        for i in range(2):
            trade.buy(self.db, self.two, add_catalog(self.db, f"Gol{i}", position=0, price=5))
        for i in range(22):
            trade.buy(self.db, self.two, add_catalog(self.db, f"L{i}", price=5))
        trade.bid(self.db, self.two, trade.listings(self.db, self.season)[0]["listing_id"], 5)
        self.fails("já somam 25", trade.buy, self.two, add_catalog(self.db, "Mais", price=5))

    def test_removed_leader_and_closed_season(self):
        zico, pele = add_catalog(self.db, "Zico", price=50), add_catalog(self.db, "Pele", price=50)
        trade.buy(self.db, self.one, zico)
        trade.buy(self.db, self.one, pele)
        trade.offer(self.db, self.one, zico, "auction", 60)
        trade.bid(self.db, self.two, trade.listings(self.db, self.season)[0]["listing_id"], 70)
        self.assertTrue(store.remove_team(self.db, self.season, self.two["id"]))
        row = trade.listings(self.db, self.season)[0]
        self.assertEqual((row["top_id"], row["top_bid"], row["bids"], row["ends_at"]), (None, None, 0, None))
        store.update_season(self.db, self.season, "closed", max_teams=2)
        self.assertEqual(trade.listings(self.db, self.season), [])
        self.assertEqual(self.owner(zico), self.one["id"])
        self.fails("encerradas", trade.offer, self.one, pele, "fixed", 5)
        self.fails("encerradas", trade.draw, self.one)

    def test_draws(self):
        ids = {}
        for position in range(8):
            for i in range(40):
                ids[position, i] = add_catalog(self.db, f"P{position}N{i}", position=position, price=10 + i)
        limits = trade.cutoffs(self.db, store.season(self.db, self.season))
        self.assertEqual(limits, {p: 46 for p in range(8)})                         # 10% de 40 = os 4 mais caros
        self.fails("só quem o sorteia", trade.buy, self.one, ids[6, 36])
        trade.buy(self.db, self.two, ids[6, 35])
        self.assertEqual(trade.draw(self.db, self.one), 10)
        first = trade.released(self.db, self.one)
        rows = self.db.execute(f"SELECT * FROM editor_players WHERE id IN ({','.join(map(str, first))})").fetchall()
        self.assertEqual(len(rows), 10)
        self.assertTrue(all(r["price"] >= 46 for r in rows))
        self.assertEqual({r["position"] for r in rows}, set(range(8)))              # todas as posições
        self.assertEqual(trade.draw(self.db, self.two), 10)
        other = trade.released(self.db, self.two)
        self.assertEqual(trade.released(self.db, self.one), first)                  # um não mexe no do outro
        line = next(r for r in rows if r["position"])
        self.db.execute("DELETE FROM editor_releases WHERE catalog_id = ? AND draw_id = (SELECT id FROM editor_draws WHERE team_id = ?)", (line["id"], self.two["id"]))
        self.db.commit()
        self.fails("só quem o sorteia", trade.buy, self.two, line["id"])            # cada um compra só os seus
        self.db.execute("INSERT INTO editor_releases SELECT id, ? FROM editor_draws WHERE team_id = ?", (line["id"], self.two["id"]))
        self.db.commit()
        trade.buy(self.db, self.two, line["id"])                                    # os dois sortearam: leva o primeiro
        self.fails("já é do RAIO FC", trade.buy, self.one, line["id"])
        page = self.client(self.players[0]).get(f"/temporada/{self.season}/mercado").get_data(as_text=True)
        self.assertIn("2 de 3 sorteios restantes", page)
        self.assertIn('Seus sorteados <span class="badge">9</span>', page)
        trade.draw(self.db, self.one)
        self.assertFalse(first & trade.released(self.db, self.one))                 # troca os que tinha
        self.assertEqual(trade.released(self.db, self.two), other | {line["id"]})
        sent = self.client(self.players[0]).post(f"/temporada/{self.season}/sortear", data={"csrf_token": CSRF}, follow_redirects=True)
        self.assertIn("Sorteio feito", sent.get_data(as_text=True))
        self.fails("já usou os 3", trade.draw, self.one)
        store.update_season(self.db, self.season, draws=4, draw_size=2)             # os dois números são ajustáveis
        self.assertEqual(trade.draw(self.db, self.one), 2)
        self.fails("já usou os 4", trade.draw, self.one)
        store.update_season(self.db, self.season, "open", max_teams=2, elite_percent=0)
        self.assertEqual(trade.cutoffs(self.db, store.season(self.db, self.season)), {})
        self.fails("Alto nível", store.update_season, self.season, "open", max_teams=2, elite_percent=51)

    def cap(self, value):
        store.update_details(self.db, self.season, details("Temporada 1", squad_caps=value))

    def capped(self, team):
        return {group["rule"] + ": " + group["title"]: (group["count"], group["cap"]) for group in trade.capped(self.db, store.season(self.db, self.season), team)}

    def test_elite_limit_per_position_group(self):
        """Volantes e meias: no máximo 2 de alto nível, por qualquer caminho. Os outros grupos e os comuns não mudam."""
        ids = {(position, i): add_catalog(self.db, f"P{position}N{i}", position=position, price=(30 if i < 6 else 5) + i % 6)
               for position in (3, 4, 6) for i in range(20)}
        store.update_season(self.db, self.season, elite_percent=30)
        self.money(900, *self.players)
        season = store.season(self.db, self.season)
        self.assertEqual(trade.cutoffs(self.db, season), {3: 11, 4: 11, 6: 11})
        self.assertEqual(trade.capped(self.db, season, self.one), [])                # sem limite, nada a mostrar
        for team in (self.one, self.two):
            draw = self.db.execute("INSERT INTO editor_draws (season_id, team_id, at) VALUES (?, ?, ?)", (self.season, team["id"], now())).lastrowid
            self.db.executemany("INSERT INTO editor_releases VALUES (?, ?)", [(draw, ids[p, i]) for p in (3, 4, 6) for i in range(6)])
        self.db.commit()
        for key in ((3, 0), (3, 1), (4, 0)):
            trade.buy(self.db, self.one, ids[key])
        self.cap(",,2,;,,,;,,,")
        self.assertEqual(self.capped(self.one), {"alto nível: Volantes e meias": (3, 2)})         # quem já passou fica com os que tem
        self.fails("Volantes e meias: 2 por time. O seu já tem 3. Venda 2 antes", trade.buy, self.one, ids[4, 1])
        trade.buy(self.db, self.one, ids[6, 0])                                      # outro grupo
        trade.buy(self.db, self.one, ids[4, 10])                                     # comum do mesmo grupo
        trade.quick_sell(self.db, self.one, ids[3, 0])
        self.fails("Venda um antes", trade.buy, self.one, ids[4, 1])
        trade.offer(self.db, self.one, ids[3, 1], "auction", 9)
        self.fails("conta até ser vendido", trade.buy, self.one, ids[4, 1])
        # O outro time: o leilão que está ganhando conta, e a venda fixa também é bloqueada.
        trade.bid(self.db, self.two, trade.listings(self.db, self.season)[0]["listing_id"], 9)
        trade.buy(self.db, self.two, ids[4, 1])
        self.assertEqual(self.capped(self.two), {"alto nível: Volantes e meias": (2, 2)})
        self.fails("O seu já tem 2, com os leilões que está ganhando", trade.buy, self.two, ids[4, 2])
        trade.offer(self.db, self.one, ids[4, 0], "fixed", 9)
        sale = next(row["listing_id"] for row in trade.listings(self.db, self.season) if row["kind"] == "fixed")
        self.fails("Limite de alto nível", trade.take, self.two, sale, 9)
        client, base = self.client(self.players[1]), f"/temporada/{self.season}/"
        self.assertIn('data-tip="Limite de alto nível em Volantes e meias: 2 por time.', client.get(base + "negocios").get_data(as_text=True))
        page = client.get(base + "mercado").get_data(as_text=True)
        self.assertIn('<li class="full">Volantes e meias: 2 de 2</li>', page)
        self.assertIn('data-tip="Limite de alto nível em Volantes e meias: 2 por time.', page)
        trade.withdraw(self.db, self.one, sale)
        trade.offer(self.db, self.one, ids[4, 0], "auction", 9)
        sale = next(row["listing_id"] for row in trade.listings(self.db, self.season) if not row["bids"])
        self.fails("Limite de alto nível", trade.bid, self.two, sale, 9)
        # O sorteio não gasta vaga com quem o time não pode comprar; o organizador inclui mesmo assim.
        self.db.execute("DELETE FROM editor_releases")
        self.db.commit()
        trade.draw(self.db, self.two)
        rows = self.db.execute("SELECT DISTINCT p.position FROM editor_releases r JOIN editor_players p ON p.id = r.catalog_id").fetchall()
        self.assertEqual([row[0] for row in rows], [6])
        trade.give(self.db, self.two, ids[4, 3])
        self.assertEqual(self.capped(self.two), {"alto nível: Volantes e meias": (3, 2)})
        self.cap(",,2,1;,,,;,,,")
        trade.give(self.db, self.two, ids[6, 2])
        self.fails("no limite de alto nível em volantes e meias. O sorteio não foi gasto", trade.draw, self.two)
        self.cap("")
        trade.take(self.db, self.two, self.fixed(ids[3, 2]), 9)

    def test_limit_of_speed_and_shot_19(self):
        """Conta quem tem 19 na habilidade, de sorteio ou não e por qualquer caminho, menos goleiro; quem tem nas duas conta nas duas."""
        def player(name, position, **skills):
            attr = position | sum(value << byte * 8 + shift for (byte, shift), value in
                                  ((catalog._BITS[4], skills.get("speed", 6)), (catalog._BITS[7], skills.get("shot", 6))))
            return add_catalog(self.db, name, position=position, price=10, attr=attr.to_bytes(12, "little").hex())
        both, fast, strong, near = player("Ambos", 6, speed=7, shot=7), player("Veloz", 7, speed=7), player("Forte", 6, shot=7), player("Quase", 6)
        keeper, back = player("Goleiro", 0, speed=7, shot=7), player("Lateral", 2, speed=7)
        self.money(900, *self.players)
        self.cap(",,,;,1,,1;,,,1")
        trade.buy(self.db, self.one, both)
        attack = {"velocidade 19: Atacantes e pontas": (1, 1), "potência do chute 19: Atacantes e pontas": (1, 1)}
        self.assertEqual(self.capped(self.one), {"velocidade 19: Zagueiros e laterais": (0, 1), **attack})
        self.fails("Limite de velocidade 19 em Atacantes e pontas: 1 por time. O seu já tem 1. Venda um antes", trade.buy, self.one, fast)
        self.fails("Limite de potência do chute 19 em Atacantes e pontas: 1 por time", trade.buy, self.one, strong)
        for free in (near, keeper, back):
            trade.buy(self.db, self.one, free)
        self.assertEqual(self.capped(self.one), {"velocidade 19: Zagueiros e laterais": (1, 1), **attack})
        # Venda fixa, leilão que está ganhando e as telas.
        trade.buy(self.db, self.two, fast)
        trade.offer(self.db, self.two, fast, "fixed", 9)
        self.fails("Limite de velocidade 19", trade.take, self.one, trade.listings(self.db, self.season)[0]["listing_id"], 9)
        trade.withdraw(self.db, self.two, trade.listings(self.db, self.season)[0]["listing_id"])
        trade.offer(self.db, self.two, fast, "auction", 9)
        sale = trade.listings(self.db, self.season)[0]["listing_id"]
        self.fails("Limite de velocidade 19", trade.bid, self.one, sale, 9)
        client, base = self.client(self.players[0]), f"/temporada/{self.season}/"
        self.assertIn('data-tip="Limite de velocidade 19 em Atacantes e pontas: 1 por time.', client.get(base + "negocios").get_data(as_text=True))
        page = client.get(base + "mercado").get_data(as_text=True)
        self.assertIn('data-tip="Limite de potência do chute 19 em Atacantes e pontas: 1 por time.', page)
        self.assertEqual(re.findall(r'<p>(Jogadores [^<]+)</p><ul class="te-status">(.*?)</ul>', page), [
            ("Jogadores com velocidade 19", '<li class="full">Zagueiros e laterais: 1 de 1</li><li class="full">Atacantes e pontas: 1 de 1</li>'),
            ("Jogadores com potência do chute 19", '<li class="full">Atacantes e pontas: 1 de 1</li>')])
        trade.quick_sell(self.db, self.one, both)
        trade.bid(self.db, self.one, sale, 9)
        self.fails("O seu já tem 1, com os leilões que está ganhando", trade.buy, self.one, both)
        # No sorteio só há pontas com 19 de chute, e o time já está no limite deles.
        trade.buy(self.db, self.one, strong)
        for number in range(8):
            star = number < 4
            self.db.execute("UPDATE editor_players SET price = ? WHERE id = ?", (40 if star else 10, player(f"Ponta {number}", 7, shot=7 if star else 6)))
        self.db.commit()
        store.update_season(self.db, self.season, elite_percent=50, draw_size=10)
        self.fails("no limite de potência do chute 19 em atacantes e pontas. O sorteio não foi gasto", trade.draw, self.one)
        self.cap(",,,;,1,,1;,,,2")
        self.assertEqual(trade.draw(self.db, self.one), 4)

    def fixed(self, catalog_id):
        """O primeiro time recebe o jogador e o põe em venda fixa por W$ 9."""
        trade.give(self.db, self.one, catalog_id)
        trade.offer(self.db, self.one, catalog_id, "fixed", 9)
        return next(row["listing_id"] for row in trade.listings(self.db, self.season) if row["catalog_id"] == catalog_id)

    def test_draw_without_players_is_not_spent(self):
        self.fails("não foi gasto", trade.draw, self.one)
        self.assertEqual(trade.draws_left(self.db, store.season(self.db, self.season), self.one), 3)

    def test_deal_routes(self):
        zico = add_catalog(self.db, "Zico", price=50)
        trade.buy(self.db, self.one, zico)
        base, seller, buyer = f"/temporada/{self.season}/", self.client(self.players[0]), self.client(self.players[1])

        def post(client, path, **data):
            return client.post(base + path, data={"csrf_token": CSRF, **data}, follow_redirects=True).get_data(as_text=True)
        self.assertEqual(seller.post(base + "vender", data={"jogador": zico}).status_code, 400)
        self.assertIn("valor inteiro", post(seller, "vender", jogador=zico, tipo="fixa", valor="abc"))
        self.assertIn("Leilão aberto", post(seller, "vender", jogador=zico, tipo="leilao", valor=60))
        sale = trade.listings(self.db, self.season)[0]["listing_id"]
        self.assertIn("Cancelar venda", seller.get(base + "elenco").get_data(as_text=True))
        self.assertIn("O maior lance é seu", post(buyer, f"negocios/{sale}/lance", valor=61))
        page = seller.get(base + "elenco").get_data(as_text=True)
        self.assertIn("W$ 61", page)
        self.assertNotIn("Cancelar venda", page)
        self.assertIn("<strong>W$ 61</strong> em lances", buyer.get(base + "negocios").get_data(as_text=True))
        self.assertEqual(buyer.post(base + f"negocios/{sale}/outro", data={"csrf_token": CSRF}).status_code, 404)
        self.assertIn("em leilão", buyer.get(base + "mercado?situacao=donos").get_data(as_text=True))
        # A bandeira do dono aparece junto do nome dele, quando já existe.
        mini = f'te-flag-mini"><img src="/temporada/time/{self.one["id"]}/flag.png'
        self.assertNotIn(mini, buyer.get(base + "negocios").get_data(as_text=True))
        self.db.execute("UPDATE editor_teams SET flag = ? WHERE id = ?", (png(flags.SHEET), self.one["id"]))
        self.db.commit()
        for path in ("negocios", "mercado?situacao=donos"):
            self.assertIn(mini, buyer.get(base + path).get_data(as_text=True), path)

    def test_pages_and_access(self):
        zico = add_catalog(self.db, "Zico", price=50)
        add_catalog(self.db, "Goleirao", position=0, price=20)
        self.db.commit()
        page, client = f"/temporada/{self.season}/", self.client(self.players[0])
        for path in ("elenco", "formacao", "estrategia", "mercado", "negocios", "bandeira", "uniformes"):
            self.assertEqual(client.get(page + path).status_code, 200, path)
            self.assertEqual(self.client(self.players[2]).get(page + path).location, f"/temporada/{self.season}")
            self.assertIn("/conta/entrar", self.client().get(page + path).location)
        self.assertNotIn("Goleirao", client.get(page + "mercado?nome=zíco").get_data(as_text=True))
        for order in ("nome", "barato", "VEL", "x"):
            self.assertIn("Goleirao", client.get(page + f"mercado?posicao=0&ordem={order}").get_data(as_text=True))
        self.assertEqual(client.post(page + "comprar", data={"jogador": zico}).status_code, 400)
        sent = client.post(page + "comprar", data={"csrf_token": CSRF, "jogador": zico, "voltar": "//outro.site"})
        self.assertEqual(sent.location, page + "mercado")
        self.assertNotIn("Zico", self.client(self.players[1]).get(page + "mercado").get_data(as_text=True))
        self.assertIn("Zico", self.client(self.players[1]).get(page + "mercado?situacao=todos").get_data(as_text=True))
        self.assertIn("LOBOS", self.client().get("/temporada/").get_data(as_text=True))

    def test_admin(self):
        zico = add_catalog(self.db, "Zico", price=50)
        other = add_catalog(self.db, "Zico", price=30, source="brasil")
        trade.buy(self.db, self.one, zico)
        client, manage = self.client(admin=True), f"/temporada/{self.season}/gerenciar"
        home = client.get("/admin/temporadas/").get_data(as_text=True)
        self.assertIn(manage, home)
        self.assertNotIn("Nova temporada", home)
        self.assertEqual(self.client(self.players[0]).get("/admin/temporadas/").status_code, 302)
        for path in ("nova", f"{self.season}/gerar", str(self.season)):      # a administração não cria nem gera mais
            self.assertEqual(client.post("/admin/temporadas/" + path, data={"csrf_token": CSRF}).status_code, 404, path)
        boss = self.players[0]
        store.separate(self.db, other, boss)
        trade.buy(self.db, self.one, other)
        self.fails("um time já tem duas", store.unite, other, boss)
        self.db.execute("UPDATE editor_squad SET team_id = ? WHERE catalog_id = ?", (self.two["id"], other))
        self.db.commit()
        store.unite(self.db, other, boss)      # em times diferentes, pode
        market.allow(self.db, boss, True, 1, None)
        page = self.client(boss).get("/temporada/homonimos?nome=zico").get_data(as_text=True)
        data = json.loads(page.split("data-namesakes>")[1].split("</script>")[0])
        self.assertEqual(set(data["players"]), {str(zico), str(other)})
        self.assertEqual((len(data["players"][str(zico)]["skills"]), data["players"][str(other)]["price"]), (16, 30))
        self.assertIn(f'data-namesake="{zico}" data-group="zico"', page)
        client.post(f"/temporada/{self.season}/time/{self.one['id']}/remover", data={"csrf_token": CSRF})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM editor_squad").fetchone()[0], 1)
        self.fails("Encerre a temporada", store.create_season, boss, details("Outra"))

    def test_settings(self):
        admin, boss = self.client(admin=True), self.client(self.players[0])
        manage, url = f"/temporada/{self.season}/gerenciar", f"/admin/temporadas/{self.season}/configuracoes"
        self.assertIn('id="configuracoes"', admin.get(manage).get_data(as_text=True))
        self.assertNotIn('id="configuracoes"', boss.get(manage).get_data(as_text=True))      # só a administração
        values = {"csrf_token": CSRF, "max_teams": 5, "elite_percent": 0, "draws": 2, "draw_size": 5, "bonus": 100, "renew_percent": 15, "discount_percent": 25,
                  "quick_percent": 60, "renew_days": 9, "situacao": "closed"}
        self.assertEqual(boss.post(url, data=values).status_code, 302)
        self.assertEqual(store.season(self.db, self.season)["max_teams"], 2)
        self.assertIn("Vagas: de 2 a 44.", admin.post(url, data={**values, "max_teams": 1}, follow_redirects=True).get_data(as_text=True))
        self.assertEqual(admin.post(url, data=values).location, manage)
        season = store.season(self.db, self.season)
        self.assertEqual([season[k] for k in (*(k for k, *_r in store.RULES), "status")], [5, 0, 2, 5, 100, 15, 25, 60, 9, "closed"])
        del values["situacao"]                                                 # sem o campo, fica como está
        admin.post(url, data=values)
        self.assertEqual(store.season(self.db, self.season)["status"], "closed")

    # --- Carteira e contratos ---------------------------------------------------

    def full(self, team, player, price=2, prefix="A"):
        """Um elenco de 23 com 2 goleiros."""
        self.money(500, player)
        return [trade.buy(self.db, team, add_catalog(self.db, f"{prefix}{i}", position=0 if i < 2 else 6, price=price))["id"] for i in range(23)]

    def next_season(self, **changes):
        store.update_season(self.db, self.season, "closed")
        new = store.create_season(self.db, self.players[0], details("Temporada 2", **changes))[0]
        return new, *(store.team_of(self.db, new, p) for p in self.players[:2])

    def late(self, season):
        self.db.execute("UPDATE editor_seasons SET created_at = '2020-01-01T00:00:00+00:00' WHERE id = ?", (season,))
        self.db.commit()

    def test_first_participation_gives_money_once(self):
        store.update_season(self.db, self.season, "open", max_teams=3, bonus=300)
        self.db.execute("UPDATE editor_seasons SET entry_fee = 50")
        self.db.commit()
        page = self.client(self.players[2]).get("/temporada/").get_data(as_text=True)
        self.assertIn("você ganha W$300,00", page)
        sent = self.client(self.players[2]).post(f"/temporada/{self.season}/participar", follow_redirects=True,
                                                 data={"csrf_token": CSRF, "nome": "TITAS", "sigla": "TIT"}).get_data(as_text=True)
        self.assertIn("Você ganhou W$300,00", sent)
        self.assertEqual(wallet.balance(self.db, self.players[2]), 45000)      # ganha a ajuda e paga a inscrição
        store.remove_team(self.db, self.season, store.team_of(self.db, self.season, self.players[2])["id"])
        self.assertEqual(wallet.balance(self.db, self.players[2]), 50000)
        self.assertIn("A inscrição custa W$50,00", self.client(self.players[2]).get("/temporada/").get_data(as_text=True))
        store.join(self.db, self.season, self.players[2], "TITAS", "TIT")      # de novo: paga, não ganha
        self.assertEqual(wallet.balance(self.db, self.players[2]), 45000)
        store.remove_team(self.db, self.season, store.team_of(self.db, self.season, self.players[2])["id"])
        self.assertEqual(wallet.balance(self.db, self.players[2]), 50000)      # a inscrição volta
        self.money(10, self.players[2])
        self.fails("inscrição custa W\\$50,00", store.join, self.season, self.players[2], "TITAS", "TIT")

    def test_removed_team_gets_back_what_it_spent(self):
        zico, pele = add_catalog(self.db, "Zico", price=50), add_catalog(self.db, "Pele", price=30)
        trade.buy(self.db, self.one, zico)
        trade.buy(self.db, self.two, pele)
        trade.offer(self.db, self.one, zico, "auction", 20)
        trade.bid(self.db, self.two, trade.listings(self.db, self.season)[0]["listing_id"], 25)
        self.assertEqual(wallet.balance(self.db, self.players[1]), 14500)
        store.remove_team(self.db, self.season, self.one["id"])                # quem vendia: o lance do outro volta
        self.assertEqual([wallet.balance(self.db, p) for p in self.players[:2]], [20000, 17000])
        store.remove_team(self.db, self.season, self.two["id"])
        self.assertEqual(wallet.balance(self.db, self.players[1]), 20000)

    def test_closing_returns_the_leading_bid(self):
        zico = add_catalog(self.db, "Zico", price=50)
        trade.buy(self.db, self.one, zico)
        trade.offer(self.db, self.one, zico, "auction", 20)
        trade.bid(self.db, self.two, trade.listings(self.db, self.season)[0]["listing_id"], 25)
        store.update_season(self.db, self.season, "closed")
        self.assertEqual(wallet.balance(self.db, self.players[1]), 20000)
        self.assertEqual(self.owner(zico), self.one["id"])

    def test_new_season_brings_teams_with_contracts_to_renew(self):
        ids = self.full(self.one, self.players[0], price=9)
        self.money(20, self.players[0])
        box = mailer.outbox()
        store.update_season(self.db, self.season, "closed", quick_percent=70, max_teams=2)
        market.allow(self.db, self.players[0], True, 1, None)
        boss = self.client(self.players[0])
        self.assertIn("Os 2 times da Temporada 1 passam para a nova", boss.get("/temporada/nova").get_data(as_text=True))
        made = boss.post("/temporada/nova", follow_redirects=True, data={
            "csrf_token": CSRF, "nome": "Temporada 2", "inicio": "2027-03-01", "fim": "2027-04-01", "acesso": "public", "premio": "70,20,10"}).get_data(as_text=True)
        self.assertIn("2 times vieram da anterior", made)
        self.assertEqual(len(box), 1)      # o outro não tem jogadores
        self.assertIn("W$41,40", box[0].get_body(("plain",)).get_content())
        new = self.db.execute("SELECT MAX(id) FROM editor_seasons").fetchone()[0]
        self.assertEqual([store.season(self.db, new)[k] for k in ("quick_percent", "max_teams")], [70, 44])      # as configurações vêm, menos as vagas
        team = store.team_of(self.db, new, self.players[0])
        self.assertEqual((team["name"], team["abbr"], team["fee_due"]), ("LOBOS", "LOB", 0))
        info = store.summary(self.db, team, store.squad(self.db, team["id"]))
        self.assertEqual((info["count"], info["signed"], info["pending"], info["steps"]["squad"]), (23, 0, 23, False))
        self.fails("já é do LOBOS", trade.buy, store.team_of(self.db, new, self.players[1]), ids[0])      # ninguém tira antes do prazo
        client, base = self.client(self.players[0]), f"/temporada/{new}/"

        def post(action, **data):
            return client.post(base + "contrato/" + action, data={"csrf_token": CSRF, **data}, follow_redirects=True).get_data(as_text=True)
        page = client.get(base + "elenco").get_data(as_text=True)
        for text in ("23 contratos a renovar", "Renovar por W$1,80", "Vender por W$ 6", "Renovar todos por W$41,40", "não paga todos"):
            self.assertIn(text, page)
        self.assertIn("Saldo insuficiente", post("renovar-todos"))
        self.assertEqual(wallet.balance(self.db, self.players[0]), 2000)       # nada pela metade
        self.assertIn("Contrato renovado por W$1,80", post("renovar", jogador=ids[0]))
        self.assertIn("não tem contrato a renovar", post("renovar", jogador=ids[0]))
        self.assertEqual(wallet.balance(self.db, self.players[0]), 1820)
        self.assertIn("voltou ao mercado", post("dispensar", jogador=ids[1]))
        self.assertIsNone(self.db.execute("SELECT 1 FROM editor_squad WHERE season_id = ? AND catalog_id = ?", (new, ids[1])).fetchone())
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM editor_squad WHERE season_id = ?", (self.season,)).fetchone()[0], 23)      # a anterior fica como estava
        self.assertEqual(client.post(base + "contrato/outra", data={"csrf_token": CSRF}).status_code, 404)
        self.assertEqual(client.post(base + "contrato/renovar", data={"jogador": ids[2]}).status_code, 400)
        self.money(100, self.players[0])
        self.assertIn("21 contratos renovados por W$37,80", post("renovar-todos"))
        self.assertEqual(wallet.balance(self.db, self.players[0]), 6220)
        self.assertEqual(self.client(admin=True).get(f"/temporada/{new}/gerenciar").status_code, 200)

    def test_contract_sale_with_discount_and_deadline(self):
        zico = add_catalog(self.db, "Zico", price=50)
        trade.buy(self.db, self.two, zico)
        trade.offer(self.db, self.two, zico, "fixed", 90)
        trade.take(self.db, self.one, trade.listings(self.db, self.season)[0]["listing_id"], 90)
        others = [trade.buy(self.db, self.one, add_catalog(self.db, f"N{i}", price=10))["id"] for i in range(3)]
        self.money(200, *self.players[:2])
        new, one, two = self.next_season()
        self.fails("venda com desconto", trade.offer, one, zico, "fixed", 90)
        self.assertEqual(contracts.sell(self.db, one, zico), 63)               # 90 pagos - 30%
        self.fails("já está à venda", contracts.sell, one, zico)
        self.assertEqual(contracts.renew(self.db, one, others[0]), (1, 200))
        contracts.sell(self.db, one, others[1])
        contracts.sell(self.db, one, others[2])
        self.fails("Não há contratos a renovar", contracts.renew, one)         # "todos" pula quem está à venda
        trade.withdraw(self.db, one, next(r["listing_id"] for r in trade.listings(self.db, new) if r["catalog_id"] == others[2]))
        contracts.renew(self.db, one, others[1])                               # renovar tira da venda
        self.assertEqual([r["catalog_id"] for r in trade.listings(self.db, new)], [zico])
        self.late(new)
        page = self.client(self.players[0]).get(f"/temporada/{new}/elenco").get_data(as_text=True)      # abrir a página solta quem venceu
        self.assertIn("O prazo terminou", page)
        self.assertNotIn("Cancelar venda", page)
        self.assertEqual({p["id"] for p in store.squad(self.db, one["id"])}, {zico, others[0], others[1]})
        sale = trade.listings(self.db, new)[0]["listing_id"]
        self.fails("prazo da renovação já passou", trade.withdraw, one, sale)
        trade.buy(self.db, two, others[2])                                     # o que saiu já está no mercado
        trade.take(self.db, two, sale, 63)
        self.assertEqual([wallet.balance(self.db, p) for p in self.players[:2]], [20000 - 400 + 6300, 20000 - 1000 - 6300])
        row = next(p for p in store.squad(self.db, two["id"]) if p["id"] == zico)
        self.assertEqual((row["paid"], row["pending"]), (63, 0))               # quem compra já tem contrato

    def test_closing_frees_who_was_not_renewed(self):
        ids = [trade.buy(self.db, self.one, add_catalog(self.db, f"N{i}", price=10))["id"] for i in range(3)]
        new, one, _two = self.next_season()
        contracts.renew(self.db, one, ids[0])
        contracts.sell(self.db, one, ids[1])
        store.update_season(self.db, new, "closed")
        self.assertEqual([p["id"] for p in store.squad(self.db, one["id"])], [ids[0]])
        self.fails("mais nova", store.update_season, self.season, "open")

    def test_entry_fee_of_the_second_season(self):
        zico = trade.buy(self.db, self.one, add_catalog(self.db, "Zico", price=10))["id"]
        self.money(30, self.players[0])
        new, one, _two = self.next_season(entry_fee=25)
        self.assertEqual(one["fee_due"], 2500)
        self.fails("Pague a inscrição", contracts.renew, one, zico)
        self.fails("Pague a inscrição", trade.buy, one, add_catalog(self.db, "Pele", price=5))
        page = self.client(self.players[0]).get(f"/temporada/{new}/elenco").get_data(as_text=True)
        self.assertIn("custa W$25,00", page)
        self.client(self.players[0]).post(f"/temporada/{new}/contrato/inscricao", data={"csrf_token": CSRF})
        self.assertEqual(wallet.balance(self.db, self.players[0]), 500)
        one = store.team_of(self.db, new, self.players[0])
        self.fails("já está paga", store.pay_fee, one)
        contracts.renew(self.db, one, zico)
        self.assertEqual(wallet.balance(self.db, self.players[0]), 300)

    def test_free_renewal(self):
        trade.buy(self.db, self.one, add_catalog(self.db, "Zico", price=10))
        store.update_season(self.db, self.season, "open", max_teams=3)
        store.join(self.db, self.season, self.players[2], "TITAS", "TIT")
        store.update_season(self.db, self.season, "closed", renew_percent=0)
        new = store.create_season(self.db, self.players[0], details("Temporada 2"))[0]
        self.assertEqual(self.db.execute("SELECT pending FROM editor_squad WHERE season_id = ?", (new,)).fetchone()[0], 0)

    def test_old_wallet_table_accepts_the_season(self):
        from app.db import allow_season_wallet
        before = [tuple(r) for r in self.db.execute("SELECT * FROM wallet_entries ORDER BY id")]
        sql = self.db.execute("SELECT sql FROM sqlite_master WHERE name = 'wallet_entries'").fetchone()[0]
        self.db.executescript("ALTER TABLE wallet_entries RENAME TO x;" + sql[:sql.index(", 'temporada_bonus'")] + sql[sql.index("'temporada_renovacao'") + 21:]
                              + "; INSERT INTO wallet_entries SELECT * FROM x WHERE kind NOT LIKE 'temporada%'; DROP TABLE x;")
        allow_season_wallet(self.db)
        allow_season_wallet(self.db)      # repetir não muda nada
        self.assertEqual([tuple(r) for r in self.db.execute("SELECT * FROM wallet_entries ORDER BY id")], [b for b in before if not b[3].startswith("temporada")])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type = 'index' AND name LIKE 'wallet_entries_%idx'").fetchone()[0], 3)
        self.db.execute("DELETE FROM wallet_entries")
        self.db.execute("UPDATE players SET wallet_cents = 0, wallet_started_at = 'x'")
        self.money(1, *self.players)
        wallet.post(self.db, self.players[0], 100, "temporada_venda", "z")
        self.db.commit()


if __name__ == "__main__":
    unittest.main()
