"""Leitura e gravação da ISO de Winning Eleven 2002 (PS1, setores de 2352 bytes).

Só Python puro: a produção não tem biblioteca de imagem nem compilador. As ISOs
de origem nunca são alteradas; o Patch grava sempre numa cópia.
"""
import mmap
import shutil
import struct

SECTOR = 2352
HEAD = 24                    # sincronismo + cabeçalho; os dados vão de 24 a 2071
DATA = 2048
NAMES_BASE = 0xDC98          # executável (LBA 24): nomes dos jogadores
SKILLS_BASE = 0x1E8178       # SELECT.BIN (LBA 850): habilidades
SLOTS = 23
SQUAD_MAX = 25               # no site cabem 2 a mais: sem folga, com todos os elencos cheios ninguém compra de ninguém
MIN_KEEPERS = 2


class DiscError(ValueError):
    pass


class Disc:
    def __init__(self, path):
        self.path = str(path)
        self._file = open(path, "rb")
        try:
            self.m = mmap.mmap(self._file.fileno(), 0, access=mmap.ACCESS_READ)
        except ValueError as error:
            self._file.close()
            raise DiscError(f"ISO vazia: {path}") from error
        if self.m[:12] != b"\x00" + b"\xff" * 10 + b"\x00" or self.sector(16)[1:6] != b"CD001":
            self.close()
            raise DiscError(f"Não é uma ISO de PlayStation (.bin de 2352 bytes por setor): {path}")
        self.files = {name: (lba, size) for name, lba, size in self._walk()}

    def close(self):
        self.m.close()
        self._file.close()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def sector(self, lba):
        start = lba * SECTOR + HEAD
        return self.m[start:start + DATA]

    def read(self, lba, size):
        return b"".join(self.sector(lba + i) for i in range((size + DATA - 1) // DATA))[:size]

    def file(self, name):
        return self.read(*self.files[name + ";1"])

    def lba(self, name):
        return self.files[name + ";1"][0]

    def linear(self, base, offset, size):
        """Bytes a partir de um deslocamento contado só nos dados (sem os cabeçalhos dos setores)."""
        out = bytearray()
        while size:
            part = min(size, DATA - offset % DATA)
            raw = base + offset + (offset >> 11) * 304
            out += self.m[raw:raw + part]
            offset += part
            size -= part
        return bytes(out)

    def _walk(self, entry=None, prefix=""):
        if entry is None:
            root = self.sector(16)[156:190]
            entry = struct.unpack_from("<I", root, 2)[0], struct.unpack_from("<I", root, 10)[0]
        data, i = self.read(*entry), 0
        while i < len(data):
            length = data[i]
            if not length:
                i = (i // DATA + 1) * DATA
                continue
            lba, size = struct.unpack_from("<I", data, i + 2)[0], struct.unpack_from("<I", data, i + 10)[0]
            name = data[i + 33:i + 33 + data[i + 32]]
            if name not in (b"\0", b"\1"):
                full = prefix + name.decode("latin1")
                if data[i + 25] & 2:
                    yield from self._walk((lba, size), full + "/")
                else:
                    yield full, lba, size
            i += length


def name_offset(team, slot):
    return 0x467F8 + team * 230 + slot * 10


def skills_offset(team, slot):
    return 0x265EC + team * 276 + slot * 12


def price_raw(team, slot):
    return 0x2ECE0C + team * SLOTS + slot + 2 * (team // 56)


def _tables():
    edc = []
    for i in range(256):
        for _ in range(8):
            i = (i >> 1) ^ (0xD8018001 if i & 1 else 0)
        edc.append(i)
    forward, back = [0] * 256, [0] * 256
    for i in range(256):
        j = ((i << 1) ^ (0x11D if i & 0x80 else 0)) & 255
        forward[i] = j
        back[i ^ j] = i
    return edc, forward, back


_EDC, _FORWARD, _BACK = _tables()


def _ecc(sector, major, minor, step, inc, target):
    size = major * minor
    for column in range(major):
        index, a, b = (column >> 1) * step + (column & 1), 0, 0
        for _ in range(minor):
            value = sector[12 + index]
            index += inc
            if index >= size:
                index -= size
            a = _FORWARD[a ^ value]
            b ^= value
        a = _BACK[_FORWARD[a] ^ b]
        sector[target + column] = a
        sector[target + major + column] = a ^ b


def fix_sector(sector):
    """Refaz o EDC e o ECC de um setor modo 2 forma 1 depois de mudar os dados."""
    edc = 0
    for value in sector[16:2072]:
        edc = (edc >> 8) ^ _EDC[(edc ^ value) & 255]
    sector[2072:2076] = struct.pack("<I", edc)
    header = bytes(sector[12:16])
    sector[12:16] = b"\0" * 4
    _ecc(sector, 86, 24, 2, 86, 2076)
    _ecc(sector, 52, 43, 86, 88, 2248)
    sector[12:16] = header
    return sector


class Patch:
    """Mudanças guardadas por setor e gravadas de uma vez numa cópia da ISO."""

    def __init__(self, disc):
        self.disc = disc
        self.sectors = {}

    def _sector(self, number):
        if number not in self.sectors:
            start = number * SECTOR
            self.sectors[number] = bytearray(self.disc.m[start:start + SECTOR])
        return self.sectors[number]

    def raw(self, position, data):
        for i, value in enumerate(data):
            number, offset = divmod(position + i, SECTOR)
            if not HEAD <= offset < HEAD + DATA:
                raise DiscError(f"Endereço fora da área de dados: {position + i}")
            self._sector(number)[offset] = value

    def file(self, lba, offset, data):
        done = 0
        while done < len(data):
            number, inside = divmod(offset + done, DATA)
            part = data[done:done + DATA - inside]
            self._sector(lba + number)[HEAD + inside:HEAD + inside + len(part)] = part
            done += len(part)

    def linear(self, base, offset, data):
        lba, inside = divmod(base, SECTOR)
        self.file(lba, inside - HEAD + offset, data)

    def save(self, target, progress=None):
        shutil.copyfile(self.disc.path, target)
        changed = 0
        with open(target, "r+b") as out:
            for number, sector in sorted(self.sectors.items()):
                if bytes(sector) == self.disc.m[number * SECTOR:(number + 1) * SECTOR]:
                    continue
                out.seek(number * SECTOR)
                out.write(fix_sector(sector))
                changed += 1
                if progress and changed % 50 == 0:
                    progress(changed, len(self.sectors))
        return changed
