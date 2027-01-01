"""Junta as peças do rosto do jogador (WE2002 Team Editor, de Obocaman) em app/team_editor/faces.bin.

    python app/tools/juntar-rostos.py "K:/Ferramentas/WE2002TeamEditor/image"

As peças são BMPs de 8 bits que só diferem no desenho: a cor sai do índice (ver app/team_editor/cards.py), e a
paleta do arquivo é ignorada. faces.bin = zlib da base, dos 32 cabelos e das 7 barbas, um byte por ponto, nessa ordem.
Só se roda de novo para trocar os desenhos."""
import struct
import sys
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
from app.team_editor import cards      # noqa: E402


def pixels(path, size):
    data = path.read_bytes()
    start, width, height, bits = *struct.unpack_from("<I", data, 10), *struct.unpack_from("<ii", data, 18), struct.unpack_from("<H", data, 28)[0]
    if data[:2] != b"BM" or bits != 8 or (width, height) != size:
        raise SystemExit(f"{path}: esperava um BMP de 8 bits com {size[0]} x {size[1]} pontos")
    stride = (width + 3) // 4 * 4
    return b"".join(data[start + y * stride:start + y * stride + width] for y in range(height - 1, -1, -1))


folder = Path(sys.argv[1])
planes = [pixels(folder / "careto_base.bmp", cards.BASE)]
planes += [pixels(folder / "pelo" / f"pelo_{i}.bmp", cards.HAIR) for i in range(cards.HAIRS)]
planes += [pixels(folder / "barba" / f"barba_{i}.bmp", cards.BEARD) for i in range(cards.BEARDS)]
cards.PIECES.write_bytes(zlib.compress(b"".join(planes), 9))
print(cards.PIECES, cards.PIECES.stat().st_size, "bytes")
