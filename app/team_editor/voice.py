"""O narrador falando o nome dos jogadores.

Cada vaga do jogo tem dois clipes (um VAG em setores comuns): o nome falado e o nome gritado. W2002J00.RA diz
em que setor cada clipe começa e quantos ocupa; SELECT.BIN, o número do clipe de cada vaga.

A ISO de mercado feita com a voz dos próprios jogadores tem os clipes guardados num arquivo (extract) assim que
é lida, porque depois ela sai do site. A da temporada recebe só os de quem está nos times (write). Quem não tem
clipe próprio (o elenco inicial, as ISOs que só trocaram os nomes) usa o do jogador de mesmo nome da ISO base, que
é o jogo original com os nomes de verdade; sem nenhum dos dois, o narrador não fala o nome dele."""
import json
import struct
from contextlib import contextmanager
from pathlib import Path

from . import catalog
from .disc import DATA, SECTOR, SLOTS, Disc

INDEX, TABLES, CLIPS, ORIGIN = "SD/W2002J00.RA", (132, 140), 4096, 50000     # as tabelas: 4 bytes por clipe, setor - ORIGIN
AREAS = ((60000, 87000), (87000, 112000))      # onde ficam os nomes falados e os gritados
ROWS, ROW, ROW_COUNT = 0x46558, 26, 61         # clipe da vaga = começo da linha do time + byte da vaga
STARS, STARS_AT = (54, 55), 0x46B8C            # seleções de craques: sem linha, 46 pares (vaga, time)
EXCLUSIVES, MASTER, MASTER_COUNT = 0x2B04, 0x46538, 15
HEAD, BODY = 16, SECTOR - 16                   # o setor sem o endereço: o resto, com o ECC, serve em qualquer lugar do disco
MAGIC = b"WECVOZ1\0"
OWN = 0.8                                      # parte das vagas com clipe só dela: menos que isto, a ISO não tem voz própria
SILENT, FIRST = 1, 2                           # número do clipe mudo e do primeiro jogador
SILENCE = (b"VAGp" + struct.pack(">4I", 32, 0, 1600, 22050) + bytes(12) + b"mudo".ljust(16, b"\0")
           + bytes(1584) + b"\0\1" + bytes(14)).ljust(DATA, b"\0")


def _numbers(data):
    """{vaga, como em catalog.spots: número do clipe}."""
    out = {}
    for row in range(ROW_COUNT):
        start = struct.unpack_from("<H", data, ROWS + row * ROW)[0]
        team = row if row < STARS[0] else row + len(STARS)
        out.update({(team, slot): start + data[ROWS + row * ROW + 2 + slot] for slot in range(SLOTS)})
    # Quem refez a voz da ISO inteira numerou os craques entre os times vizinhos, mas o jogo não chega neles.
    first = max(out[STARS[0] - 1, slot] for slot in range(SLOTS)) + 1
    if min(out[STARS[1] + 1, slot] for slot in range(SLOTS)) - first == len(STARS) * SLOTS:
        out.update({(team, slot): first + k * SLOTS + slot for k, team in enumerate(STARS) for slot in range(SLOTS)})
    out.update(enumerate(struct.unpack_from(f"<{catalog.EXCLUSIVE}H", data, EXCLUSIVES)))
    return out


def voices(disc):
    """{vaga: (clipes, cabeçalhos)} de quem tem os dois. clipes: (setor e tamanho do falado, e do gritado)."""
    if INDEX + ";1" not in disc.files:
        return {}
    at, out = disc.lba(INDEX), {}
    tables = [disc.read(at + table, CLIPS * 4) for table in TABLES]
    for spot, number in _numbers(disc.file("SELECT.BIN")).items():
        if number >= CLIPS:
            continue
        entries = [struct.unpack_from("<HB", table, number * 4) for table in tables]
        clips = tuple((ORIGIN + start, count) for start, count in entries)
        heads = tuple(disc.sector(start)[:48] for start, _count in clips)
        if all(count and head[:4] == b"VAGp" and (start + count) * SECTOR <= len(disc.m) for (start, count), head in zip(clips, heads)):
            out[spot] = clips, heads
    return out


def path_of(folder, key):
    return Path(folder) / f"{key}.voz"


def extract(path, base_iso, target):
    """Guarda em target os clipes dos jogadores da ISO de mercado. Devolve quantos têm voz; 0 (e nenhum arquivo)
    se a ISO não tem voz própria: aí o narrador dela fala o nome de quem estava na vaga no jogo original."""
    target = Path(target)
    with Disc(path) as disc, Disc(base_iso) as base:
        mine, original = voices(disc), voices(base)
        players, total, changed = {}, 0, 0
        for name, attr, spot in catalog.spots(disc):
            total += 1
            if spot in mine:
                changed += spot not in original or mine[spot][1] != original[spot][1]
                players.setdefault(name + "\n" + attr.hex(), mine[spot][0])
        clips = {clip for pair in players.values() for clip in pair}
        size = sum(count for _start, count in clips)
        if min(changed, len({pair[0] for pair in players.values()})) < OWN * total or size > sum(end - start for start, end in AREAS):
            target.unlink(missing_ok=True)
            return 0
        places, done = {}, 0
        for start, count in sorted(clips):
            places[start, count] = done
            done += count
        index = json.dumps({key: [[places[clip], clip[1]] for clip in pair] for key, pair in players.items()}).encode()
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_suffix(".part")
        with partial.open("wb") as out:
            out.write(MAGIC + struct.pack("<2I", len(players), len(index)) + index)
            for start, count in sorted(clips):
                for sector in range(start, start + count):
                    out.write(disc.m[sector * SECTOR + HEAD:(sector + 1) * SECTOR])
        partial.replace(target)
    return len(players)


def count(path):
    """Quantos jogadores têm voz no arquivo; 0 se ele não existe."""
    try:
        with open(path, "rb") as file:
            head = file.read(12)
    except FileNotFoundError:
        return 0
    return struct.unpack_from("<I", head, 8)[0] if head[:8] == MAGIC else 0


class _Bank:
    """Os clipes guardados por extract()."""

    def __init__(self, path):
        self.file = open(path, "rb")
        magic, _players, size = struct.unpack("<8s2I", self.file.read(16))
        known = json.loads(self.file.read(size)) if magic == MAGIC else {}
        # O arquivo pode ser de antes de catalog.clean_name: o nome nele ainda é o que está escrito na ISO.
        self.players = {"\n".join((catalog.clean_name(name), attr)): clips for (name, attr), clips in
                        ((key.split("\n"), clips) for key, clips in known.items())}
        self.start = 16 + size

    def find(self, player):
        return self.players.get(player["name"] + "\n" + player["attr"])

    def body(self, place):
        self.file.seek(self.start + place * BODY)
        return self.file.read(BODY)


class _Original:
    """Os clipes da ISO base, pelo nome do jogador."""

    def __init__(self, disc):
        self.disc, self.players, known = disc, {}, voices(disc)
        for name, _attr, spot in catalog.spots(disc):
            if spot in known:
                self.players.setdefault(catalog.normal(name), known[spot][0])

    def find(self, player):
        return self.players.get(catalog.normal(player["name"]))

    def body(self, place):
        return self.disc.m[place * SECTOR + HEAD:(place + 1) * SECTOR]


class Sectors:
    """Os setores novos, para chd.write: os do Patch e os dos clipes, lidos só na hora de gravar (são dezenas de MB)."""

    def __init__(self, disc, changes, audio):
        self.disc, self.changes, self.audio = disc, changes, audio

    def __iter__(self):
        yield from self.changes
        yield from self.audio

    def get(self, number):
        if number in self.changes or number not in self.audio:
            return self.changes.get(number)
        bank, place = self.audio[number]
        return self.disc.m[number * SECTOR:number * SECTOR + HEAD] + bank.body(place)


@contextmanager
def write(patch, teams, folder):
    """A narração da ISO da temporada: cada vaga dos times com o seu clipe, e as outras mudas. folder: onde estão os
    arquivos de extract(), um por ISO de mercado (player["source"]). Entrega {setor: (de onde, lugar)} dos clipes."""
    disc, audio, placed = patch.disc, {}, {}
    original, banks = _Original(disc), {}
    free = [start + 1 for start, _end in AREAS]
    tables = [bytearray(disc.read(disc.lba(INDEX) + table, CLIPS * 4)) for table in TABLES]

    def point(side, number, start, count):
        struct.pack_into("<H2B", tables[side], number * 4, start - ORIGIN, count, 1)
    try:
        for side, (start, _end) in enumerate(AREAS):
            patch.file(start, 0, SILENCE)
            for number in range(SILENT, CLIPS):
                point(side, number, start, 1)
        for t, team in enumerate(teams):
            for slot, player in enumerate(team["tactics"]["lineup"]):
                key = player.get("source", "")
                if key not in banks:
                    path = path_of(folder, key)
                    banks[key] = _Bank(path) if key and path.exists() else None
                bank = banks[key]
                found = bank and bank.find(player)
                if not found:
                    bank, found = original, original.find(player)
                for side, (place, size) in enumerate(found or ()):
                    if (bank, place) not in placed:      # o elenco inicial se repete nos times
                        if free[side] + size > AREAS[side][1]:
                            continue
                        placed[bank, place] = free[side]
                        audio.update({free[side] + i: (bank, place + i) for i in range(size)})
                        free[side] += size
                    point(side, FIRST + t * SLOTS + slot, placed[bank, place], size)
        for table, data in zip(TABLES, tables):
            patch.file(disc.lba(INDEX) + table, 0, data)
        lba = disc.lba("SELECT.BIN")
        for row in range(ROW_COUNT):
            used = row < len(teams)
            patch.file(lba, ROWS + row * ROW, struct.pack("<H", FIRST + row * SLOTS if used else SILENT) + bytes(range(SLOTS) if used else SLOTS))
        patch.file(lba, EXCLUSIVES, struct.pack("<H", SILENT) * catalog.EXCLUSIVE)
        patch.file(lba, MASTER, struct.pack("<H", SILENT) * MASTER_COUNT)
        patch.file(lba, STARS_AT, bytes((0, ROW_COUNT - 10)) * (len(STARS) * SLOTS))      # um time sem ninguém
        yield audio
    finally:
        for bank in banks.values():
            if bank:
                bank.file.close()
