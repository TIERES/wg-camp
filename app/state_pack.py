"""Savestates compactados (kaillera-client 2026-12-03, common/n02_pack.h).

Depois do cabeçalho do corpo (o quadro; no Ao vivo também o offset no stream)
vem "N02Z" + o formato .lzma padrão ("alone"): ~1,5 MB em vez de ~5. Quem pede
compactado (ACCEPT_HEADER: lzma) recebe como veio; um DLL antigo não conhece o
formato e recebe a cópia descompactada que fica ao lado.
"""
import lzma

from flask import request

MAGIC = b"N02Z"
ACCEPT_HEADER = "X-N02-State-Accept"
PACKED_SUFFIX = ".n02z"


def is_packed(body, header_len):
    return body[header_len:header_len + len(MAGIC)] == MAGIC


def unpack(body, header_len, max_bytes):
    """[cabeçalho][N02Z + .lzma] -> [cabeçalho][state], ou None se estiver
    danificado ou passar de max_bytes descompactado."""
    decompressor = lzma.LZMADecompressor(format=lzma.FORMAT_ALONE)
    try:
        raw = decompressor.decompress(body[header_len + len(MAGIC):], max_length=max_bytes)
    except lzma.LZMAError:
        return None
    if not decompressor.eof:
        return None  # cortado, ou maior que o limite
    return body[:header_len] + raw


def write_state(folder, name, body, header_len, max_bytes):
    """Grava o state `name` em `folder`. Compactado: os dois - name +
    PACKED_SUFFIX como veio, e name descompactado (este por último: quem só
    olha se name existe já acha o compactado também). Cru (DLL antigo): só
    name, e um compactado de antes, que ficou velho, sai. Cada arquivo troca
    por um .part, para quem baixa no meio nunca ler pela metade. False se o
    compactado estiver danificado (nada muda)."""
    packed_path = folder / (name + PACKED_SUFFIX)
    if is_packed(body, header_len):
        raw = unpack(body, header_len, max_bytes)
        if raw is None:
            return False
        _replace(packed_path, body)
        _replace(folder / name, raw)
    else:
        packed_path.unlink(missing_ok=True)
        _replace(folder / name, body)
    return True


def served_name(folder, name):
    """O arquivo a servir para o state `name`: o compactado para quem pede, se houver."""
    if request.headers.get(ACCEPT_HEADER, "").strip().lower() == "lzma":
        if (folder / (name + PACKED_SUFFIX)).is_file():
            return name + PACKED_SUFFIX
    return name


def _replace(path, data):
    temp = path.with_name(path.name + ".part")
    temp.write_bytes(data)
    temp.replace(path)
