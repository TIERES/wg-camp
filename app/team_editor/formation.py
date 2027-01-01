"""Formação do time: esquema, posições no campo, titulares, estratégias, cobradores e cores do radar.

O que fica guardado (editor_teams.tactics) é o que a pessoa escolheu; resolve()
completa o resto e conserta o que uma venda deixou aberto, então a ISO sempre
sai com uma formação válida, mesmo de quem nunca abriu a página.

São duas páginas que gravam no mesmo lugar: Formação (clean) e Cobranças e
estratégias (clean_plan). Cada uma só mexe no que é dela; os cobradores são
guardados pelo jogador (takers), então seguem com ele quando a escalação muda.
"""
import json
import struct

from .catalog import FIT
from .disc import MIN_KEEPERS, SKILLS_BASE, SLOTS

# Tabelas do jogo, em SELECT.BIN (por time) e no executável (números das camisas).
PLACES, BUTTONS, KICKERS, RADAR_HOME, RADAR_AWAY = 0x40C2C, 0x408A8, 0x46228, 0x3F534, 0x3F634
NUMBERS_LBA, NUMBERS = 24, 0x4A094
# Cada time tem 5 bytes em BUTTONS. O jogo traz no último como a CPU joga (recuo e ousadia) e começa sempre
# com as duas formações dos botões em 4-5-1 A. install() troca isso: o byte passa a dizer as duas formações, e
# o jeito da CPU fica igual para todos.
LOADER, LOADER_BASE = 0x80089B28, 0x8007EB38
LOADER_BEFORE = (0x3C01800C, 0x00230821, 0x9022F3E4, 0, 0x00021102, 0x3C018006, 0x00310821, 0xA0227130,
                 0x3C01800C, 0x00230821, 0x9022F3E4, 0, 0x3042000F)
LOADER_AFTER = (0x3C01800C, 0x00230821, 0x9022F3E4, 0,      # v0 = o byte do time
                0x00021902, 0xA203042B,                     # formação 1 = v0 >> 4
                0x3042000F, 0xA202042D,                     # formação 2 = v0 & 15
                0x3C018006, 0x00310821, 0x24020005, 0xA0227130,      # recuo da CPU = 5
                0x24020001)                                 # ousadia = 1, que a instrução seguinte grava

_BACK4, _BACK3, _BACK5 = (((9, 41), (9, 63), (11, 19), (11, 85)), ((9, 32), (9, 52), (9, 72)),
                          ((9, 32), (9, 52), (9, 72), (12, 17), (12, 87)))
_R4, _R3, _R5 = (2, 6, 7, 8), (2, 3, 6), (2, 3, 6, 7, 8)
_ONE, _TWO = ((18, 52),), ((18, 43), (18, 61))
_WIDE4, _WIDE3 = ((26, 29), (26, 75)), ((26, 27), (26, 77))
_HALF, _PAIR = ((34, 52),), ((34, 40), (34, 64))
_TOP, _TOP2, _TOP3 = ((43, 52),), ((43, 38), (43, 66)), ((43, 52), (43, 32), (43, 72))
# Os 16 esquemas do jogo, na ordem dele: (nome, função de cada um dos 10 da linha, posições).
SCHEMES = (
    ("4-5-1 A", (*_R4, 10, 12, 13, 14, 16, 18), (*_BACK4, *_ONE, *_WIDE4, *_PAIR, *_TOP)),
    ("4-5-1 B", (*_R4, 9, 11, 12, 13, 15, 18), (*_BACK4, *_TWO, *_WIDE4, *_HALF, *_TOP)),
    ("4-4-2 A", (*_R4, 10, 12, 13, 15, 17, 19), (*_BACK4, *_ONE, *_WIDE4, *_HALF, *_TOP2)),
    ("4-4-2 B", (*_R4, 9, 11, 14, 16, 17, 19), (*_BACK4, *_TWO, (30, 34), (30, 70), *_TOP2)),
    ("4-3-3 A", (*_R4, 10, 14, 16, 18, 20, 21), (*_BACK4, *_ONE, (30, 40), (30, 64), *_TOP3)),
    ("4-3-3 B", (*_R4, 9, 11, 15, 18, 20, 21), (*_BACK4, *_TWO, (30, 52), *_TOP3)),
    ("3-6-1 A", (*_R3, 10, 12, 13, 15, 14, 16, 18), (*_BACK3, *_ONE, *_WIDE3, (26, 52), *_PAIR, *_TOP)),
    ("3-6-1 B", (*_R3, 9, 11, 12, 13, 14, 16, 18), (*_BACK3, *_TWO, *_WIDE3, *_PAIR, *_TOP)),
    ("3-5-2 A", (*_R3, 10, 12, 13, 14, 16, 17, 19), (*_BACK3, *_ONE, *_WIDE3, *_PAIR, *_TOP2)),
    ("3-5-2 B", (*_R3, 9, 11, 12, 13, 15, 17, 19), (*_BACK3, *_TWO, *_WIDE3, *_HALF, *_TOP2)),
    ("3-4-3 A", (*_R3, 10, 12, 13, 15, 18, 20, 21), (*_BACK3, *_ONE, *_WIDE3, *_HALF, *_TOP3)),
    ("3-4-3 B", (*_R3, 9, 11, 14, 16, 18, 20, 21), (*_BACK3, *_TWO, (30, 34), (30, 70), *_TOP3)),
    ("5-4-1 A", (*_R5, 10, 12, 13, 15, 18), (*_BACK5, *_ONE, *_WIDE4, *_HALF, *_TOP)),
    ("5-4-1 B", (*_R5, 9, 11, 14, 16, 18), (*_BACK5, *_TWO, (30, 34), (30, 70), *_TOP)),
    ("5-3-2 A", (*_R5, 10, 14, 16, 17, 19), (*_BACK5, *_ONE, *_PAIR, *_TOP2)),
    ("5-3-2 B", (*_R5, 9, 11, 15, 17, 19), (*_BACK5, *_TWO, *_HALF, *_TOP2)),
)
DEFAULT_SCHEME = 2
# função no jogo -> (sigla, posição do catálogo, limites x e y). y pequeno é o lado esquerdo.
_ROLES = (((1,), "GOL", 0, (0, 0, 52, 52)), ((2, 3, 6), "ZAG", 1, (5, 15, 25, 79)),
          ((7,), "LE", 2, (5, 24, 11, 37)), ((8,), "LD", 2, (5, 24, 67, 93)), ((9, 10, 11), "VOL", 3, (15, 27, 25, 79)),
          ((12,), "ME", 4, (21, 36, 11, 37)), ((13,), "MD", 4, (21, 36, 67, 93)), ((14, 15, 16), "MAT", 5, (21, 38, 19, 85)),
          ((17, 18, 19), "ATA", 6, (34, 47, 23, 81)), ((20,), "PE", 7, (34, 45, 11, 37)), ((21,), "PD", 7, (34, 45, 67, 93)))
ROLES = {role: (label, position, box) for roles, label, position, box in _ROLES for role in roles}
STRATEGIES = ("Nenhuma", "Normal", "Ataque pelo centro", "Ataque pela direita", "Ataque pela esquerda",
              "Ataque pelo lado oposto", "Mudar de lado", "Zagueiro no ataque", "Pressão", "Contra-ataque",
              "Impedimento", "Formação 1", "Formação 2")
FIRST_FORMATION = 11         # a partir daqui a estratégia é trocar de esquema; qual deles, em "formations"
BUTTON_NAMES = ("Quadrado", "Triângulo", "Bola", "Xis")      # a ordem do disco
DEFAULT_BUTTONS = [5, 2, 8, 9]
DEFAULT_FORMATIONS = [4, 12]  # 4-3-3 A para atacar e 5-4-1 A para segurar
KICKERS_INFO = (("Falta de perto", "Chute direto para o gol"), ("Falta de longe", "Bola parada longe da área"),
                ("Escanteio pela direita", "Cobrado do canto direito"), ("Escanteio pela esquerda", "Cobrado do canto esquerdo"),
                ("Pênalti", "Pênalti marcado na partida"), ("Capitão", "Leva a braçadeira"))
RADAR = (("Branco", 0x7FFF), ("Preto", 0x0421), ("Verde", 0x03E0), ("Amarelo", 0x03FF), ("Vermelho", 0x001F),
         ("Azul", 0x7C00), ("Ciano", 0x7FE0), ("Rosa", 0x7C1F))
MAX_NUMBER = 32              # a camisa é guardada em 5 bits
AUTO = -1                    # radar: a cor mais parecida com a camisa
# Habilidades que contam em cada cobrança (índices de catalog.SKILLS); o capitão é o mais caro.
KICKER_SKILLS = ((8, 13, 11), (7, 8, 13), (13, 6), (13, 6), (8, 7))
_SHIRTS = {"GOL": (1,), "ZAG": (3, 4, 5), "LE": (6,), "LD": (2,), "VOL": (5, 8), "ME": (11, 10), "MD": (7, 8), "MAT": (10, 8, 7),
           "ATA": (9, 11, 7), "PE": (11,), "PD": (7,)}


class FormationError(ValueError):
    pass


def roles(scheme):
    return (1, *SCHEMES[scheme][1])


def arrange(positions, players):
    """Um jogador para cada posição, o mais perto possível dela (na dúvida, o mais caro)."""
    left, out = list(players), []
    for position in positions:
        best = min(left, key=lambda p: (FIT[position][p["position"]], -p["price"], p["name"]))
        left.remove(best)
        out.append(best)
    return out


def _reserves(starters, rest):
    """A ordem do banco. Com mais de SLOTS no elenco, os últimos ficam fora da ISO: os mais baratos,
    sem deixar menos de MIN_KEEPERS goleiros."""
    rest = sorted(rest, key=lambda p: (-p["price"], p["name"]))
    need = max(0, MIN_KEEPERS - sum(p["position"] == 0 for p in starters))
    keepers = [p for p in rest if p["position"] == 0][:need]
    rest = keepers + [p for p in rest if p not in keepers]
    room = SLOTS - 11
    return sorted(rest[:room], key=lambda p: (p["position"], -p["price"], p["name"])) + rest[room:]


def _keep_keepers(lineup):
    """Depois de uma venda ou troca, o goleiro que ficou fora da ISO entra no lugar do último reserva da linha."""
    inside, outside = lineup[:SLOTS], lineup[SLOTS:]
    while outside and sum(p["position"] == 0 for p in inside) < MIN_KEEPERS:
        keeper = next((p for p in outside if p["position"] == 0), None)
        if keeper is None:
            break
        slot = max(i for i, p in enumerate(inside) if p["position"] != 0)
        outside[outside.index(keeper)], inside[slot] = inside[slot], keeper
    return inside + outside


def _kickers(starters):
    def best(skills):
        return max(range(1, 11), key=lambda i: (sum(starters[i]["skills"][s] for s in skills), -i))
    return [best(s) for s in KICKER_SKILLS] + [max(range(1, 11), key=lambda i: (starters[i]["price"], -i))]


def ready(players):
    """Dá para montar a escalação: 11 jogadores, um deles goleiro."""
    return len(players) >= 11 and any(p["position"] == 0 for p in players)


def resolve(saved, players):
    """A formação completa. players: [{id, name, position, price, skills}] (o elenco de hoje)."""
    saved = saved or {}
    scheme = saved.get("scheme", DEFAULT_SCHEME)
    wanted = [ROLES[role][1] for role in roles(scheme)]
    by_id = {p["id"]: p for p in players}
    listed = saved.get("lineup")
    if listed:
        starters = [by_id.get(i) for i in listed[:11]]
        bench = [by_id[i] for i in listed[11:] if i in by_id]
        bench += [p for p in players if p["id"] not in listed]
        for slot, player in enumerate(starters):     # quem foi vendido dá lugar ao reserva mais parecido
            if player is None:
                starters[slot] = arrange([wanted[slot]], bench)[0]
                bench.remove(starters[slot])
        if starters[0]["position"] != 0:             # vendeu todos os goleiros e comprou outro depois
            keeper = next((p for p in bench if p["position"] == 0), None)
            if keeper:
                bench[bench.index(keeper)], starters[0] = starters[0], keeper
    else:
        starters = arrange(wanted, players)
        chosen = {p["id"] for p in starters}
        bench = _reserves(starters, [p for p in players if p["id"] not in chosen])
    eleven, takers = [p["id"] for p in starters], saved.get("takers") or [None] * 6
    # Quem foi vendido ou está no banco dá lugar ao melhor titular para aquela cobrança.
    kickers = [eleven.index(who) if who in eleven else best for who, best in zip(takers, _kickers(starters))]
    lineup, usual = _keep_keepers(starters + bench), shirt_numbers(scheme, len(players))
    kept = dict(zip(listed or (), saved.get("numbers") or ()))    # o número é do jogador, não da vaga
    kept = {i: n for i, n in kept.items() if i in by_id}
    free = set(range(1, MAX_NUMBER + 1)) - set(kept.values())
    for player, number in zip(lineup, usual):
        if player["id"] not in kept:
            kept[player["id"]] = number if number in free else min(free)
            free.discard(kept[player["id"]])
    return {"scheme": scheme, "numbers": [kept[p["id"]] for p in lineup], "spots": saved.get("spots") or [list(s) for s in SCHEMES[scheme][2]],
            "lineup": lineup, "buttons": saved.get("buttons") or list(DEFAULT_BUTTONS),
            "formations": saved.get("formations") or list(DEFAULT_FORMATIONS), "kickers": kickers,
            "radar": saved.get("radar") or [AUTO, AUTO]}


def _numbers(value, count, low, high):
    return (isinstance(value, list) and len(value) == count
            and all(type(v) is int and low <= v <= high for v in value))


def clean(value, players):
    """Confere o que veio da página; devolve só o que é guardado."""
    broken = FormationError("Formação inválida. Recarregue a página.")
    if not isinstance(value, dict) or not _numbers([value.get("scheme")], 1, 0, len(SCHEMES) - 1):
        raise broken
    scheme, spots, lineup, ids = value["scheme"], value.get("spots"), value.get("lineup"), {p["id"]: p for p in players}
    if not isinstance(spots, list) or len(spots) != 10 or not all(_numbers(s, 2, 0, 127) for s in spots):
        raise broken
    for role, (x, y) in zip(SCHEMES[scheme][1], spots):
        x0, x1, y0, y1 = ROLES[role][2]
        if not (x0 <= x <= x1 and y0 <= y <= y1):
            raise broken
    if not isinstance(lineup, list) or not all(type(i) is int for i in lineup):
        raise broken
    if len(lineup) != len(ids) or set(lineup) != set(ids):
        raise FormationError("O elenco mudou enquanto você editava. Recarregue a página.")
    if ids[lineup[0]]["position"] != 0:
        raise FormationError("O primeiro titular precisa ser um goleiro.")
    keepers = sum(p["position"] == 0 for p in players)
    if sum(ids[i]["position"] == 0 for i in lineup[:SLOTS]) < min(MIN_KEEPERS, keepers):
        raise FormationError(f"Deixe {MIN_KEEPERS} goleiros entre os {SLOTS} que vão para a ISO.")
    numbers = value.get("numbers")
    if not _numbers(numbers, len(lineup), 1, MAX_NUMBER):
        raise FormationError(f"Os números das camisas vão de 1 a {MAX_NUMBER}.")
    if len(set(numbers)) != len(numbers):
        raise FormationError("Há dois jogadores com o mesmo número.")
    if not _numbers(value.get("radar"), 2, AUTO, len(RADAR) - 1):
        raise broken
    return {key: value[key] for key in ("scheme", "spots", "lineup", "numbers", "radar")}


def clean_plan(value, starters):
    """O mesmo para os cobradores (ids dos titulares, goleiro incluído), os botões e as duas formações deles."""
    if (not isinstance(value, dict) or not _numbers(value.get("buttons"), 4, 0, len(STRATEGIES) - 1)
            or not _numbers(value.get("formations"), 2, 0, len(SCHEMES) - 1)):
        raise FormationError("Estratégias inválidas. Recarregue a página.")
    takers = value.get("takers")
    if not isinstance(takers, list) or len(takers) != 6 or not all(type(i) is int for i in takers):
        raise FormationError("Cobradores inválidos. Recarregue a página.")
    if not set(takers) <= {p["id"] for p in starters}:
        raise FormationError("A escalação mudou enquanto você editava. Recarregue a página.")
    return {"takers": takers, "buttons": value["buttons"], "formations": value["formations"]}


def load(text):
    return json.loads(text) if text else None


def shirt_numbers(scheme, count=SLOTS):
    """1 a 11 pelo costume de cada função, e os reservas em seguida."""
    labels, free, out = [ROLES[r][0] for r in roles(scheme)], set(range(1, 12)), [0] * 11
    usual = _SHIRTS if "LE" in labels else {**_SHIRTS, "ZAG": (3, 4, 2), "ME": (6,)}
    for slot, label in enumerate(labels):
        out[slot] = next((n for n in usual[label] if n in free), 0)
        free.discard(out[slot])
    for slot in range(11):
        if not out[slot]:
            out[slot] = min(free)
            free.discard(out[slot])
    return out + list(range(12, count + 1))


def _radar(choice, shirt):
    """O valor do radar; no automático, a cor mais perto da camisa (cor de 15 bits)."""
    if choice != AUTO:
        return RADAR[choice][1]

    def distance(color):
        return sum(((color >> s & 31) - (shirt >> s & 31)) ** 2 for s in (0, 5, 10))
    return min((color for _name, color in RADAR), key=distance)


def install(patch):
    """O remendo que faz o jogo ler do disco as duas formações dos botões (uma vez por ISO)."""
    lba, at = patch.disc.lba("SELECT.BIN"), LOADER - LOADER_BASE
    before = struct.pack(f"<{len(LOADER_BEFORE)}I", *LOADER_BEFORE)
    if patch.disc.file("SELECT.BIN")[at:at + len(before)] != before:
        raise ValueError("A ISO base não tem o trecho esperado das estratégias.")
    patch.file(lba, at, struct.pack(f"<{len(LOADER_AFTER)}I", *LOADER_AFTER))


def write(patch, team, tactics, shirts):
    """shirts: a cor principal da camisa 1 e da 2."""
    places = bytes(SCHEMES[tactics["scheme"]][1]) + bytes(x for x, _y in tactics["spots"]) + bytes(y for _x, y in tactics["spots"])
    patch.linear(SKILLS_BASE, PLACES + team * 30, places)
    patch.linear(SKILLS_BASE, KICKERS + team * 6, bytes(tactics["kickers"]))
    (square, triangle, circle, cross), (first, second) = tactics["buttons"], tactics["formations"]
    patch.linear(SKILLS_BASE, BUTTONS + team * 5, bytes([tactics["kickers"][5], tactics["scheme"], square << 4 | triangle,
                                                         circle << 4 | cross, first << 4 | second]))
    for base, choice, shirt in zip((RADAR_HOME, RADAR_AWAY), tactics["radar"], shirts):
        patch.linear(SKILLS_BASE, base + team * 2, struct.pack("<H", _radar(choice, shirt)))
    numbers = [n - 1 for n in tactics["numbers"]] + [0]
    words = [sum(n << 5 * i for i, n in enumerate(numbers[at:at + 6])) for at in range(0, 24, 6)]
    patch.file(NUMBERS_LBA, NUMBERS + team * 16, struct.pack("<4I", *words))
