"""De que time e ano é cada jogador das ISOs de origem (o que aparece no card)."""
import re
import struct

from .disc import SKILLS_BASE, SLOTS

BLOCKS, TEAMS = 63, 95       # 0-62 têm jogadores próprios; 63-94 são clubes, feitos de links
_RAM, _WIDE, _NORMAL = 0x8007EB38, 0x800BEF64, 0x800BF0E8      # SELECT.BIN: tabelas dos nomes dos times
_LINKS = 0x237E
# Link (t, i >= 23) = exclusivo número início[t] + i - 23. Quantos cada time t tem:
_EXCLUSIVES = {0: 5, 1: 4, 2: 1, 3: 41, 4: 7, 5: 42, 6: 68, 7: 5, 8: 37, 9: 1, 10: 64, 11: 1, 12: 25, 13: 3, 14: 2, 15: 5,
               16: 1, 17: 1, 19: 1, 22: 4, 23: 3, 24: 4, 26: 8, 27: 10, 28: 4, 29: 2, 30: 2, 33: 1, 37: 1, 40: 1, 41: 36,
               44: 1, 45: 3, 46: 34, 48: 4, 53: 2, 95: 1, 96: 1, 97: 2, 98: 2, 99: 2, 101: 1, 105: 1, 106: 7, 108: 5,
               109: 1, 110: 1, 111: 1, 114: 1, 116: 2}
COUNTRIES = {"ALE": "Alemanha", "ARG": "Argentina", "BRA": "Brasil", "BRASIL": "Brasil", "CAM": "Camarões", "COL": "Colômbia",
             "COS": "Costa Rica", "CRO": "Croácia", "ESP": "Espanha", "FRA": "França", "HOL": "Holanda", "HUN": "Hungria",
             "ING": "Inglaterra", "ITA": "Itália", "POL": "Polônia", "POR": "Portugal", "RFA": "Alemanha", "SUE": "Suécia",
             "TCH": "Tchecoslováquia", "URU": "Uruguai"}
# Onde o nome da ISO vem abreviado, cortado ou não é o do elenco que está lá.
FIXED = {
    "lendas": {42: "Peru (clássicos)", 44: "Holanda 1986", 45: "Real Madrid 2001", 46: "Liverpool 2004", 47: "Manchester United 2007",
               48: "Inter de Milão 2009", 49: "Barcelona 2010", 50: "China 2002", 51: "Chelsea 2011", 52: "Bayern de Munique 2012",
               53: "Real Madrid 2013", 54: "Barcelona (todos os tempos)", 55: "Real Madrid (todos os tempos)",
               56: "Craques 1930-1950", 57: "Craques 1960-1970", 58: "Craques 1980-1990", 59: "Itália (clássicos)",
               60: "Alemanha (clássicos)", 61: "Brasil (clássicos)", 62: "Argentina (clássicos)", 63: "Santos 1962", 64: "Milan 2002",
               65: "Corinthians 2012", 66: "Barcelona 2005", 67: "Bayern de Munique 2000", 71: "Craques 2000-2015",
               74: "Alemanha (clássicos)", 75: "França (clássicos)", 76: "Holanda (clássicos)", 78: "Brasil (clássicos)",
               79: "Porto 2003", 85: "Boca Juniors 2000"},
    "europa": {5: "Bayern de Munique 26/27", 21: "Marseille 26/27", 28: "Rayo Vallecano 26/27", 33: "PSG 26/27", 36: "Sporting 26/27",
               42: "Athletic Bilbao 26/27", 46: "Racing Santander 26/27", 49: "PSV 26/27", 64: "Manchester United 26/27",
               72: "Crystal Palace 26/27", 79: "Manchester City 26/27", 82: "Coventry 26/27", 93: "Legia Varsóvia 26/27"},
    "brasil": {27: "Brasil de Pelotas 2026", 48: "Novorizontino 2026", 49: "Porto 2026", 50: "Real Madrid 2026", 51: "Manchester United 2024",
               54: "Estrelas (anos 2000)", 55: "Estrelas (europeus)", 56: "Inter Miami 2025", 58: "Al-Nassr 2024",
               59: "River Plate 2025", 60: "Boca Juniors 2025", 61: "Estrelas (todos os tempos)", 62: "Lendas (anos 2000)"},
}
# As mesmas ISOs enviadas por um organizador: MD5 -> chave de FIXED.
KNOWN = {"834c90952dba3530270e567c2ef1f1eb": "lendas", "10f55a2e1acd3bf9a4cefab0e97a62bc": "europa", "3b818820fcc76e976b2842276da97345": "brasil"}
WORDS = {"America": "América", "Atl.Madrid": "Atlético de Madrid", "Atletico": "Atlético", "Alaves": "Alavés", "Avai": "Avaí",
         "Ceara": "Ceará", "Confianca": "Confiança", "Correa": "Corrêa", "Coruna": "Coruña", "Criciuma": "Criciúma", "Cuiaba": "Cuiabá",
         "Ferroviaria": "Ferroviária", "Goias": "Goiás", "Gremio": "Grêmio", "Malaga": "Málaga", "Nautico": "Náutico",
         "Operario": "Operário", "R.Sociedad": "Real Sociedad", "Sao": "São", "Villareal": "Villarreal", "Vitoria": "Vitória"}
SEASON = {"europa": " 26/27", "brasil": " 2026"}     # a época da ISO inteira


def _names(data, table):
    out = []
    for team in range(TEAMS):
        start = struct.unpack_from("<I", data, table - _RAM + 4 * team)[0] - _RAM
        out.append(data[start:data.index(b"\0", start)] if 0 <= start < len(data) else b"")
    return out


def _wide(raw):
    """O nome largo do jogo (Shift-JIS de 2 bytes por letra) em texto comum; 0x8280 é o espaço dele."""
    text = "".join(" " if raw[i:i + 2] == b"\x82\x80" else raw[i:i + 2].decode("shift_jis", "ignore") for i in range(0, len(raw), 2))
    return " ".join("".join(chr(ord(c) - 0xFEE0) if 0xFF01 <= ord(c) <= 0xFF5E else c for c in text).split())


def labels(disc, source, legends=False):
    """O time e o ano de cada uma das 95 posições ('' = posição de apoio, sem time próprio). source: a chave
    de FIXED, quando a ISO é uma das conhecidas (KNOWN). legends: seleções com o ano no nome ("BRA1994")."""
    data, out = disc.file("SELECT.BIN"), []
    for team, (wide, normal) in enumerate(zip(_names(data, _WIDE), _names(data, _NORMAL))):
        name = _wide(wide)
        year = re.match(r"([A-Z]+)(\d{4})$", normal.decode("latin-1").strip())
        if team in FIXED.get(source, {}):
            name = FIXED[source][team]
        elif legends:
            name = f"{COUNTRIES.get(year[1], year[1])} {year[2]}" if year else name
        elif name.upper().startswith("LINK"):
            name = ""
        elif name:
            name = " ".join(WORDS.get(word, word) for word in name.split()) + SEASON.get(source, "")
        out.append(name)
    return out


def places(disc, source, legends=False):
    """{(bloco, vaga) ou número do exclusivo: [times]}. O do bloco é do time do bloco; quando o bloco é
    de apoio, e nos exclusivos, vale o clube que usa o jogador."""
    names, start, number, out = labels(disc, source, legends), {}, 0, {}
    for team, count in _EXCLUSIVES.items():
        start[team] = number
        number += count
    for team in range(BLOCKS):
        for slot in range(SLOTS):
            out[team, slot] = [names[team]] if names[team] else []
    for club in range(BLOCKS, TEAMS):
        links = disc.linear(SKILLS_BASE, _LINKS + club * SLOTS * 2, SLOTS * 2)
        for team, slot in zip(links[::2], links[1::2]):
            if not names[club] or (slot < SLOTS and (team >= BLOCKS or names[team])) or (slot >= SLOTS and slot - SLOTS >= _EXCLUSIVES.get(team, 0)):
                continue
            spot = out.setdefault((team, slot) if slot < SLOTS else start[team] + slot - SLOTS, [])
            if names[club] not in spot:
                spot.append(names[club])
    return out
