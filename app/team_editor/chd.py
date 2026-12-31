"""Grava a ISO da temporada em .chd (CHD v5, o formato do chdman), só com Python puro.

A produção tem pouca memória e nenhum chdman. Por isso a ISO nova sai do .chd da ISO base, feito uma vez com o
chdman: os blocos que não mudaram são copiados já comprimidos, e só os que têm setor alterado (uns 0,5%) são
comprimidos aqui, com zlib. O resultado passa no "chdman verify" e volta igual ao .bin com o "chdman extractcd".
"""
import binascii
import hashlib
import struct
import zlib

SECTOR, SUBCODE = 2352, 96
UNIT = SECTOR + SUBCODE
FRAMES = 8                       # setores por bloco
HUNK = FRAMES * UNIT
HEADER = 124
ZLIB, STORED, SAME = b"cdzl", 4, 5
RLE_SMALL, RLE_LARGE, SAME_AGAIN, SAME_NEXT = 7, 8, 9, 10


class ChdError(ValueError):
    pass


def _crc(data):
    return binascii.crc_hqx(data, 0xFFFF)


class _Bits:
    """Leitura de bits, do mais alto para o mais baixo."""

    def __init__(self, data):
        self.data, self.at, self.value, self.count = data, 0, 0, 0

    def read(self, count):
        while self.count < count:
            self.value = self.value << 8 | (self.data[self.at] if self.at < len(self.data) else 0)
            self.at += 1
            self.count += 8
        self.count -= count
        out = self.value >> self.count
        self.value &= (1 << self.count) - 1
        return out


def _codes(bits):
    """Os códigos de Huffman dos 16 tipos de bloco: {(tamanho, código): tipo}."""
    lengths = []
    while len(lengths) < 16:
        length = bits.read(4)
        if length != 1:
            lengths.append(length)
            continue
        length = bits.read(4)
        lengths += [1] if length == 1 else [length] * (bits.read(4) + 3)
    start, first = 0, {}
    for size in range(32, 0, -1):
        first[size] = start
        start = (start + lengths.count(size)) >> 1
    codes = {}
    for kind, size in enumerate(lengths):
        if size:
            codes[size, first[size]] = kind
            first[size] += 1
    return codes


class Base:
    """O .chd da ISO base: onde está cada bloco comprimido."""

    def __init__(self, path):
        self.file = open(path, "rb")
        try:
            self._read_header()
        except (struct.error, IndexError) as error:
            self.file.close()
            raise ChdError(f"O .chd da ISO base está com defeito: {path}") from error
        except ChdError:
            self.file.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.file.close()

    def at(self, position, size):
        self.file.seek(position)
        return self.file.read(size)

    def _read_header(self):
        head = self.at(0, HEADER)
        tag, _size, version = struct.unpack_from(">8sII", head)
        self.codecs = head[16:32]
        self.logical, map_at, meta_at, hunk, unit = struct.unpack_from(">QQQII", head, 32)
        if (tag, version, hunk, unit) != (b"MComprHD", 5, HUNK, UNIT) or any(head[104:124]) or self.logical % HUNK:
            raise ChdError("O .chd da ISO base precisa ser de CD, feito com o chdman createcd.")
        if ZLIB not in (self.codecs[i:i + 4] for i in range(0, 16, 4)):
            raise ChdError("O .chd da ISO base precisa ser feito com a compressão padrão do chdman.")
        self.zlib = self.codecs.index(ZLIB) // 4
        # Um metadado só: a trilha de dados.
        self.tag, flags, length, following = struct.unpack(">4sB3sQ", self.at(meta_at, 16))
        if self.tag != b"CHT2" or following:
            raise ChdError("O .chd da ISO base precisa ter só a trilha de dados.")
        self.meta_flags, self.meta = flags, self.at(meta_at + 16, int.from_bytes(length, "big"))
        self._read_map(map_at)

    def _read_map(self, position):
        """self.hunks: (tipo, posição, tamanho, crc) de cada bloco, com os repetidos já resolvidos."""
        size, offset, crc, length_bits, same_bits, _parent = struct.unpack(">I6sHBBB", self.at(position, 15))
        offset, count = int.from_bytes(offset, "big"), self.logical // HUNK
        bits = _Bits(self.at(position + 16, size))
        codes = _codes(bits)

        def kind():
            value = 0
            for length in range(1, 9):
                value = value << 1 | bits.read(1)
                if (length, value) in codes:
                    return codes[length, value]
            raise ChdError("O mapa do .chd da ISO base está com defeito.")
        kinds, last = [], 0
        while len(kinds) < count:
            value = kind()
            if value == RLE_SMALL:
                kinds += [last] * (3 + kind())
            elif value == RLE_LARGE:
                kinds += [last] * (3 + 16 + (kind() << 4) + kind())
            else:
                last = value
                kinds.append(value)
        self.hunks, raw, same = [], bytearray(), 0
        for value in kinds[:count]:
            if value <= STORED:
                length = HUNK if value == STORED else bits.read(length_bits)
                entry = value, offset, length, bits.read(16)
                self.hunks.append(entry)
                raw += struct.pack(">B3s6sH", value, length.to_bytes(3, "big"), offset.to_bytes(6, "big"), entry[3])
                offset += length
                continue
            if value == SAME:
                same = bits.read(same_bits)
            elif value == SAME_NEXT:
                same += 1
            elif value != SAME_AGAIN:
                raise ChdError("O .chd da ISO base depende de outro arquivo.")
            if same >= len(self.hunks):
                raise ChdError("O mapa do .chd da ISO base está com defeito.")
            self.hunks.append(self.hunks[same])
            raw += struct.pack(">B3s6sH", SAME, b"\0" * 3, same.to_bytes(6, "big"), 0)
        if _crc(raw) != crc:
            raise ChdError("O mapa do .chd da ISO base está com defeito.")


def _deflate(data):
    packer = zlib.compressobj(9, zlib.DEFLATED, -15)
    return packer.compress(data) + packer.flush()


def _pack(sectors):
    """Um bloco no "cdzl" do chdman, sem a parte (opcional) de tirar o ECC. Cabe sempre: o subcódigo é zero."""
    data = _deflate(sectors)
    return b"\0" + len(data).to_bytes(2, "big") + data + _deflate(bytes(FRAMES * SUBCODE))


def _raw(sectors):
    """O bloco como o CHD o vê: cada setor seguido do subcódigo, que é todo zero."""
    empty = bytes(SUBCODE)
    return b"".join(sectors[i:i + SECTOR] + empty for i in range(0, len(sectors), SECTOR))


def _map(hunks, first):
    """O mapa: os tipos com um código fixo de 4 bits e, em seguida, o tamanho e o crc de cada bloco."""
    length_bits = max(size for kind, size, _crc16 in hunks if kind < STORED).bit_length()
    same_bits = max((size for kind, size, _crc16 in hunks if kind == SAME), default=0).bit_length()
    text, raw, offset = ["0100" * 16], bytearray(), first
    text += [f"{kind:04b}" for kind, _size, _crc16 in hunks]
    for kind, size, crc in hunks:
        if kind == SAME:
            text.append(f"{size:0{same_bits}b}" if same_bits else "")
            raw += struct.pack(">B3s6sH", kind, b"\0" * 3, size.to_bytes(6, "big"), 0)
            continue
        text.append((f"{size:0{length_bits}b}" if kind < STORED else "") + f"{crc:016b}")
        raw += struct.pack(">B3s6sH", kind, size.to_bytes(3, "big"), offset.to_bytes(6, "big"), crc)
        offset += size
    text = "".join(text)
    text += "0" * (-len(text) % 8)
    data = int(text, 2).to_bytes(len(text) // 8, "big")
    return struct.pack(">I6sHBBBB", len(data), first.to_bytes(6, "big"), _crc(raw), length_bits, same_bits, 0, 0) + data


def write(source, base_path, target, changed, progress=None):
    """source: os bytes da ISO base (.bin). changed: {setor: os 2352 bytes novos}. Grava target (.chd)."""
    with Base(base_path) as base, open(target, "wb") as out:
        if base.logical // UNIT * SECTOR != len(source):
            raise ChdError("O .chd da ISO base não é da mesma ISO que o .bin.")
        touched = {number // FRAMES for number in changed}
        meta_at, first = HEADER, HEADER + 16 + len(base.meta)
        out.write(bytes(HEADER) + struct.pack(">4sB3sQ", base.tag, base.meta_flags, len(base.meta).to_bytes(3, "big"), 0) + base.meta)
        digest, hunks, copied = hashlib.sha1(), [], {}
        for number, entry in enumerate(base.hunks):
            sectors = source[number * FRAMES * SECTOR:(number + 1) * FRAMES * SECTOR]
            if number in touched:
                sectors = b"".join(bytes(changed.get(number * FRAMES + i) or sectors[i * SECTOR:(i + 1) * SECTOR]) for i in range(FRAMES))
            raw = _raw(sectors)
            digest.update(raw)
            if number in touched:
                blob = _pack(sectors)
                hunks.append((base.zlib, len(blob), _crc(raw)))
                out.write(blob)
            elif entry[3] != _crc(raw):
                raise ChdError("O .chd da ISO base não é da mesma ISO que o .bin.")
            elif entry[1] in copied:                # igual a um bloco que já foi: só aponta para ele
                hunks.append((SAME, copied[entry[1]], 0))
            else:
                copied[entry[1]] = number
                hunks.append((entry[0], entry[2], entry[3]))
                out.write(base.at(entry[1], entry[2]))
            if progress and number % 500 == 0:
                progress(number, len(base.hunks))
        map_at = out.tell()
        out.write(_map(hunks, first))
        raw_sha1 = digest.digest()
        whole = hashlib.sha1(raw_sha1 + (base.tag + hashlib.sha1(base.meta).digest() if base.meta_flags & 1 else b"")).digest()
        out.seek(0)
        out.write(struct.pack(">8sII", b"MComprHD", HEADER, 5) + base.codecs
                  + struct.pack(">QQQII", base.logical, map_at, meta_at, HUNK, UNIT) + raw_sha1 + whole + bytes(20))
