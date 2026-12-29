"""Regras puras dos torneios. Os participantes são ids quaisquer (no banco,
tournament_entries.id); nada aqui sabe de jogador, conta ou W$."""
import random
from collections import namedtuple

# Um jogo com placar confirmado (gols sem os pênaltis). walkover: o participante
# que perdeu por WO (desistiu do torneio - o placar é 3 x 0 para o outro), ou None.
Result = namedtuple("Result", "home away home_goals away_goals walkover", defaults=(None,))

# Os quadradinhos dos últimos jogos: V/E/D e, no jogo decidido por WO, WV
# (vitória por WO, na cor do V) e WD (derrota por WO, na cor do D) - as telas
# escrevem "WO" (o filtro ved_label).
WO_WIN, WO_LOSS = "WV", "WD"


def form_letter(scored, conceded, walkover=None, me=None):
    """V/E/D de um jogo do ponto de vista de `me` (WV/WD quando foi WO)."""
    if walkover is not None:
        return WO_LOSS if walkover == me else WO_WIN
    return "V" if scored > conceded else "E" if scored == conceded else "D"

POINTS_WIN, POINTS_DRAW, POINTS_LOSS = 3, 1, 0


# --- Pontos corridos / grupos -------------------------------------------------

def round_robin(entries, legs=1):
    """Tabela de jogos de todos contra todos (método do círculo).

    Retorna [(rodada, mandante, visitante)], rodadas a partir de 1. Com número
    ímpar de participantes, um folga em cada rodada. Com legs=2 o returno
    repete o turno com o mando invertido."""
    players = list(entries)
    if len(players) < 2:
        return []
    if len(players) % 2:
        players.append(None)
    n = len(players)
    fixed, rotating = players[0], players[1:]
    first_leg = []
    for r in range(n - 1):
        current = [fixed] + rotating
        for i in range(n // 2):
            a, b = current[i], current[n - 1 - i]
            if a is None or b is None:
                continue
            # O fixo alterna o mando a cada rodada; nos outros pares o da
            # esquerda joga em casa - com o giro, ninguém fica com mais de um
            # jogo em casa a mais que os outros no turno.
            if i == 0 and r % 2:
                a, b = b, a
            first_leg.append((r + 1, a, b))
        rotating = rotating[-1:] + rotating[:-1]
    fixtures = list(first_leg)
    if legs == 2:
        fixtures += [(rnd + n - 1, away, home) for rnd, home, away in first_leg]
    return fixtures


def _blank_row(entry_id):
    return {"entry_id": entry_id, "played": 0, "won": 0, "drawn": 0, "lost": 0,
            "goals_for": 0, "goals_against": 0, "goal_diff": 0, "points": 0, "form": []}


def _table(entry_ids, results, partial=False):
    """Linhas da classificação. partial: o jogo contra quem não está na tabela
    (fase de grupos com confronto entre outros grupos ou entre todos) conta para
    o lado que está; sem ele, só valem os jogos entre os da tabela."""
    rows = {entry_id: _blank_row(entry_id) for entry_id in entry_ids}
    for result in results:
        home, away = rows.get(result.home), rows.get(result.away)
        if (home is None and away is None) or (not partial and (home is None or away is None)):
            continue
        for row, scored, conceded in ((home, result.home_goals, result.away_goals),
                                      (away, result.away_goals, result.home_goals)):
            if row is None:
                continue
            row["played"] += 1
            row["goals_for"] += scored
            row["goals_against"] += conceded
            if scored > conceded:
                row["won"] += 1
                row["points"] += POINTS_WIN
            elif scored == conceded:
                row["drawn"] += 1
                row["points"] += POINTS_DRAW
            else:
                row["lost"] += 1
                row["points"] += POINTS_LOSS
            row["form"].append(form_letter(scored, conceded, result.walkover, row["entry_id"]))
    for row in rows.values():
        row["goal_diff"] = row["goals_for"] - row["goals_against"]
        row["form"] = row["form"][-5:]
    return rows


def _base_key(row):
    return (-row["points"], -row["won"], -row["goal_diff"], -row["goals_for"])


# Amarelo 1, 2º amarelo mais 2 (expulsão por 2 amarelos = 3), vermelho direto 4.
CARD_POINTS = {"y": 1, "y2": 2, "r": 4}


def card_points(kinds):
    """Pontos de cartão (o fair play da Copa do Mundo) dos cartões de um time
    como o RetroArch TIERES manda ("y" amarelo, "y2" o 2º amarelo, "r"
    vermelho direto). O 2º amarelo vem depois do 1º, então expulso por dois
    amarelos = 1 + 2 = 3 e amarelo seguido de vermelho direto = 1 + 4 = 5."""
    return sum(CARD_POINTS.get(kind, 0) for kind in kinds)


def standings(entry_ids, results, discipline=None, partial=False):
    """Classificação. Desempate: pontos, vitórias, saldo, gols pró, confronto
    direto (pontos, saldo e gols só entre os empatados), cartões (menos pontos
    de cartão fica à frente - `discipline` = {inscrição: pontos}, card_points)
    e, por fim, a ordem do sorteio (a ordem de entry_ids). `results` em ordem
    cronológica (a coluna "últimos jogos" usa essa ordem). partial: os jogos
    contra quem não está na tabela também contam (_table)."""
    entry_ids = list(entry_ids)
    discipline = discipline or {}
    draw_order = {entry_id: index for index, entry_id in enumerate(entry_ids)}
    results = list(results)
    rows = _table(entry_ids, results, partial)
    ordered = sorted(rows.values(), key=lambda row: (_base_key(row), draw_order[row["entry_id"]]))
    table = []
    i = 0
    while i < len(ordered):
        j = i
        while j < len(ordered) and _base_key(ordered[j]) == _base_key(ordered[i]):
            j += 1
        tied = ordered[i:j]
        if len(tied) > 1:
            ids = {row["entry_id"] for row in tied}
            mini = _table(ids, [r for r in results if r.home in ids and r.away in ids])
            tied.sort(key=lambda row: (-mini[row["entry_id"]]["points"], -mini[row["entry_id"]]["goal_diff"],
                                       -mini[row["entry_id"]]["goals_for"], discipline.get(row["entry_id"], 0),
                                       draw_order[row["entry_id"]]))
        table.extend(tied)
        i = j
    for position, row in enumerate(table, 1):
        row["position"] = position
        row["discipline"] = discipline.get(row["entry_id"], 0)
    return table


def cross_group_pairs(groups):
    """Os confrontos de cada um contra os jogadores dos outros grupos (nunca do
    próprio): [(a, b)], um por par."""
    return [(a, b) for index, group in enumerate(groups) for other in groups[index + 1:]
            for a in group for b in other]


def _greedy_rounds(pairs):
    """Uma tentativa de dividir os confrontos em rodadas: a cada rodada entram
    primeiro os de quem tem mais jogos por fazer (assim ninguém sobra para o fim)."""
    remaining, rounds = list(pairs), []
    while remaining:
        load = {}
        for pair in remaining:
            for entry in pair:
                load[entry] = load.get(entry, 0) + 1
        busy, chosen, rest = set(), [], []
        for a, b in sorted(remaining, key=lambda pair: -(load[pair[0]] + load[pair[1]])):
            if a in busy or b in busy:
                rest.append((a, b))
            else:
                busy.update((a, b))
                chosen.append((a, b))
        rounds.append(chosen)
        remaining = rest
    return rounds


def schedule(pairs, legs=1):
    """Rodadas para uma lista de confrontos, sem ninguém jogar duas vezes na
    mesma rodada: [(rodada, mandante, visitante)], rodadas a partir de 1.
    Tenta algumas ordens (sorteio com semente fixa: sempre o mesmo resultado)
    e fica com a de menos rodadas, parando no mínimo possível (o maior número
    de jogos de alguém, ou os jogos divididos pelos que cabem numa rodada). O
    mando fica com quem jogou menos em casa. Com legs=2 o returno repete o
    turno com o mando invertido."""
    pairs = [tuple(pair) for pair in pairs]
    if not pairs:
        return []
    degree = {}
    for pair in pairs:
        for entry in pair:
            degree[entry] = degree.get(entry, 0) + 1
    least = max(max(degree.values()), -(-len(pairs) // (len(degree) // 2)))
    best, order, rng = _greedy_rounds(pairs), list(pairs), random.Random(len(pairs))
    for _ in range(min(300, max(10, 40000 // len(pairs)))):
        if len(best) <= least:
            break
        rng.shuffle(order)
        candidate = _greedy_rounds(order)
        if len(candidate) < len(best):
            best = candidate
    homes, first_leg = {}, []
    for rnd, matches in enumerate(best, 1):
        for a, b in matches:
            home, away = (a, b) if homes.get(a, 0) <= homes.get(b, 0) else (b, a)
            homes[home] = homes.get(home, 0) + 1
            first_leg.append((rnd, home, away))
    fixtures = list(first_leg)
    if legs == 2:
        fixtures += [(rnd + len(best), away, home) for rnd, home, away in first_leg]
    return fixtures


# --- Sorteio de grupos e potes -----------------------------------------------

def draw_groups(entries, group_count, rng=random):
    """Distribui os participantes em `group_count` grupos, em sorteio (os
    tamanhos diferem no máximo em 1)."""
    shuffled = list(entries)
    rng.shuffle(shuffled)
    groups = [[] for _ in range(group_count)]
    for index, entry_id in enumerate(shuffled):
        groups[index % group_count].append(entry_id)
    return groups


def group_name(index):
    return chr(ord("A") + index) if index < 26 else str(index + 1)


# --- Fase de liga da Liga dos Campeões (formato a partir de 2024) ------------

def swiss_fixtures(pots, per_pot, rng=random):
    """Sorteio da fase de liga: `pots` é a lista de potes (todos do mesmo
    tamanho). Cada participante enfrenta `per_pot` adversários de cada pote,
    inclusive do seu. Com per_pot=2, um desses jogos é em casa e o outro fora.

    Retorna [(rodada, mandante, visitante)]. As rodadas são montadas para que
    ninguém jogue duas vezes na mesma rodada."""
    size = len(pots[0])
    pairs = []  # (mandante, visitante)
    for a in range(len(pots)):
        for b in range(a, len(pots)):
            if a == b:
                pot = list(pots[a])
                rng.shuffle(pot)
                if per_pot == 1:
                    for i in range(0, size, 2):
                        pairs.append((pot[i], pot[i + 1]) if rng.random() < 0.5 else (pot[i + 1], pot[i]))
                else:
                    # Um ciclo: cada um recebe o anterior e visita o seguinte.
                    for i in range(size):
                        pairs.append((pot[i], pot[(i + 1) % size]))
            else:
                first, second = list(pots[a]), list(pots[b])
                rng.shuffle(first)
                rng.shuffle(second)
                for i in range(size):
                    if per_pot == 1:
                        # Alterna o mando entre os dois potes.
                        pair = (first[i], second[i])
                        pairs.append(pair if i % 2 == 0 else pair[::-1])
                    else:
                        # Dois emparelhamentos diferentes: no primeiro o pote a
                        # joga em casa, no segundo (deslocado de 1) fora.
                        pairs.append((first[i], second[i]))
                        pairs.append((second[(i + 1) % size], first[i]))
    return _assign_rounds(pairs, rng)


def _assign_rounds(pairs, rng):
    """Põe cada jogo na primeira rodada em que nenhum dos dois já joga."""
    pairs = list(pairs)
    rng.shuffle(pairs)
    busy = []  # busy[r] = participantes que já jogam na rodada r
    fixtures = []
    for home, away in pairs:
        for r, players in enumerate(busy):
            if home not in players and away not in players:
                break
        else:
            busy.append(set())
            r = len(busy) - 1
        busy[r].update((home, away))
        fixtures.append((r + 1, home, away))
    fixtures.sort(key=lambda fixture: fixture[0])
    return fixtures


# --- Mata-mata ----------------------------------------------------------------

def bracket_size(count):
    size = 1
    while size < count:
        size *= 2
    return size


def seed_positions(size):
    """Ordem padrão de chave com cabeças de chave: [1, 16, 8, 9, ...] - o 1º e
    o 2º só se encontram na final."""
    order = [1]
    while len(order) < size:
        n = len(order) * 2
        order = [seed for s in order for seed in (s, n + 1 - s)]
    return order


def seeded_pairs(seeded, group_of=None):
    """Confrontos da primeira rodada, na ordem da chave, a partir da lista do
    melhor para o pior. Quem sobra quando não é potência de 2 enfrenta None
    (passa direto) - sempre os melhores colocados.

    Cada cabeça de chave (a metade de cima da chave, do melhor para o pior)
    pega o pior da metade de baixo ainda livre: 1º x último, 2º x penúltimo...
    Com group_of ({inscrição: grupo} - o mata-mata depois dos grupos), ninguém
    enfrenta alguém do mesmo grupo na primeira rodada quando dá: o cabeça pula
    para o pior adversário de outro grupo (com 2 grupos e 2 classificados, 1º A
    x 2º B e 1º B x 2º A)."""
    size = bracket_size(max(len(seeded), 2))
    by_seed = [seeded[s - 1] if s <= len(seeded) else None for s in range(1, size + 1)]
    heads, rest = by_seed[:size // 2], by_seed[size // 2:][::-1]  # rest: do pior para o melhor
    groups = group_of or {}

    def clash(head, other):
        return other is not None and groups.get(head) is not None and groups.get(head) == groups.get(other)
    # Pelos índices de rest: as vagas vazias (None) são várias e cada uma só serve a um cabeça.
    chosen = _match_in_order(heads, range(len(rest)), lambda i, c: not clash(heads[i], rest[c])) if groups else None
    rivals = [rest[c] for c in chosen] if chosen else rest
    return [(heads[s - 1], rivals[s - 1]) for s in seed_positions(size // 2)]


def _match_in_order(heads, candidates, allowed, limit=100000):
    """Para cada um de heads, na ordem, o primeiro de candidates (na ordem de
    preferência) ainda livre e com allowed(índice do head, candidato); volta
    atrás quando alguém fica sem opção. None se não houver como (ou se a busca
    passar de limit passos)."""
    chosen, used, steps = [None] * len(heads), set(), [0]

    def place(i):
        if i == len(heads):
            return True
        for candidate in candidates:
            steps[0] += 1
            if steps[0] > limit:
                return False
            if candidate in used or not allowed(i, candidate):
                continue
            used.add(candidate)
            chosen[i] = candidate
            if place(i + 1):
                return True
            used.discard(candidate)
        return False
    return chosen if place(0) else None


def repechage_pairs(seeded, group_of=None):
    """Repescagem 1º x 3º: quando os classificados ocupam 3/4 da chave (3 numa
    chave de 4, 6 numa de 8, 12 numa de 16, 24 numa de 32), cada quarto da chave
    tem um jogo e uma espera. O terço de cima da campanha (com 3 classificados
    por grupo, os 1ºs) enfrenta o terço de baixo (os 3ºs), e o terço do meio (os
    2ºs) espera na repescagem o perdedor desse jogo: quem fez a melhor campanha
    pega o adversário mais fraco e, se perder, ainda tem a repescagem.

    seeded: do melhor para o pior. O melhor 1º pega o pior 3º e o pior 2º, e
    assim por diante; com group_of ({inscrição: grupo}), ninguém do mesmo grupo
    fica no mesmo quarto da chave quando dá. Cada quarto fica na posição do seu
    1º na chave padrão (os dois melhores 1ºs só se encontram na final).

    Os confrontos da primeira rodada na ordem da chave - (1º, 3º) e logo depois
    (2º, None), que store._build_bracket transforma na espera pelo perdedor - ou
    None quando os classificados não ocupam 3/4 da chave."""
    size = bracket_size(max(len(seeded), 2))
    third = size // 4
    if not third or len(seeded) != 3 * third:
        return None
    tops, middles, bottoms = seeded[:third], seeded[third:2 * third], seeded[2 * third:]
    groups = group_of or {}

    def clash(entry, *others):
        group = groups.get(entry)
        return group is not None and any(groups.get(other) == group for other in others)
    rivals = (_match_in_order(tops, bottoms[::-1], lambda i, c: not clash(tops[i], c))
              or bottoms[::-1])
    waiters = (_match_in_order(tops, middles[::-1], lambda i, c: not clash(c, tops[i], rivals[i]))
               or middles[::-1])
    pairs = []
    for seed in seed_positions(third):
        pairs += [(tops[seed - 1], rivals[seed - 1]), (waiters[seed - 1], None)]
    return pairs


def cross_pairs(group_tables):
    """Cruzamento estilo Copa do Mundo (2 classificados por grupo, número de
    grupos potência de 2): 1ºA x 2ºB e 1ºC x 2ºD numa metade da chave, 1ºB x
    2ºA e 1ºD x 2ºC na outra - quem é do mesmo grupo só se reencontra na final."""
    top, bottom = [], []
    for g in range(0, len(group_tables), 2):
        a, b = group_tables[g], group_tables[g + 1]
        top.append((a[0], b[1]))
        bottom.append((b[0], a[1]))
    return top + bottom


def round_name(ties_in_round, first_round_name=None, is_first_round=False):
    if is_first_round and first_round_name:
        return first_round_name
    return {1: "Final", 2: "Semifinal", 4: "Quartas de final", 8: "Oitavas de final"}.get(
        ties_in_round, f"{ties_in_round * 2}-avos de final")


def tie_outcome(entry_a, entry_b, legs, results, decisive_pens=None, away_goals=False):
    """Vencedor de um confronto de mata-mata, ou None se ainda não decidido.

    `results`: os jogos confirmados do confronto (Result). `legs`: 1 ou 2 -
    só decide com todos os jogos confirmados. Empate no agregado: gol fora
    (se `away_goals`) e depois os pênaltis do último jogo, `decisive_pens` =
    (pênaltis de entry_a, pênaltis de entry_b). Jogo decidido por WO
    (Result.walkover): passa o adversário de quem desistiu, seja qual for o agregado."""
    results = list(results)
    if len(results) < legs:
        return None
    gave_up = next((r.walkover for r in results if r.walkover in (entry_a, entry_b)), None)
    if gave_up is not None:
        return entry_b if gave_up == entry_a else entry_a
    goals = {entry_a: 0, entry_b: 0}
    away = {entry_a: 0, entry_b: 0}
    for result in results:
        goals[result.home] += result.home_goals
        goals[result.away] += result.away_goals
        away[result.away] += result.away_goals
    if goals[entry_a] != goals[entry_b]:
        return entry_a if goals[entry_a] > goals[entry_b] else entry_b
    if away_goals and legs == 2 and away[entry_a] != away[entry_b]:
        return entry_a if away[entry_a] > away[entry_b] else entry_b
    if decisive_pens and None not in decisive_pens and decisive_pens[0] != decisive_pens[1]:
        return entry_a if decisive_pens[0] > decisive_pens[1] else entry_b
    return None


# --- Prêmio -------------------------------------------------------------------

def parse_split(text):
    """"60,30,10" -> [60, 30, 10]; ValueError se não forem 3 inteiros >= 0 e
    decrescentes somando 100."""
    try:
        parts = [int(part) for part in str(text).replace(" ", "").split(",")]
    except ValueError:
        raise ValueError("Divisão do prêmio inválida: use três números, ex. 60,30,10.")
    if len(parts) != 3 or any(p < 0 for p in parts) or sum(parts) != 100 or parts != sorted(parts, reverse=True):
        raise ValueError("A divisão do prêmio precisa de 3 percentuais em ordem decrescente que somem 100.")
    return parts


def split_prize(pool_cents, percents, places):
    """Valor de cada colocação (1º, 2º, 3º...). Sobra de centavos e a parte de
    colocações que não existem (torneio com 2 jogadores, sem 3º) vão para o 1º."""
    if places <= 0 or pool_cents <= 0:
        return []
    shares = [pool_cents * p // 100 for p in percents[:places]]
    shares[0] += pool_cents - sum(shares)
    return shares
