"""Os 6 formatos e a validação da configuração de cada um.

A configuração fica em tournaments.settings_json. Chaves usadas:
  league:       legs
  league_knockout: legs, playoff_qualifiers, ko_legs, final_legs, third_place, ko_arrange
  world_cup:    groups, group_legs, group_matchups, group_points, qualifiers, ko_legs, final_legs, third_place,
                ko_arrange, ko_pairs
  dynamic_groups: groups, group_names, group_legs, group_matchups, group_points, qualifiers, ko_legs, final_legs,
                third_place, ko_arrange, ko_pairs
  ucl:          pots, per_pot, direct, ko_legs, final_legs, third_place, ko_arrange
  knockout:     ko_legs, final_legs, third_place, ko_arrange
  (todos os que têm mata-mata têm também ko_tiebreak)

Fase em duplas (aba Formato): marcada na 1ª fase (Fase de grupos, Pontos corridos,
Fase de liga - ou no Mata-mata das Eliminatórias), a inscrição é em dupla
(tournaments.doubles - store.is_doubles) e o mata-mata segue com as mesmas duplas.
Marcada só no Mata-mata de um formato com grupos (ko_pairs), a fase de grupos é
individual e o 1º e o 2º de cada grupo viram a dupla do grupo no mata-mata
(store.advance). Com grupos e o mata-mata em duplas, são sempre 2 classificados
por grupo (DOUBLES_QUALIFIERS) - nos dois casos.

group_points (Somar pontos do grupo, só com o confronto entre outros grupos): a
aba Tabela soma os pontos dos jogadores de cada grupo numa classificação dos
grupos (store.group_ranking) - o grupo campeão da fase de grupos.

ko_tiebreak (Empate no confronto do mata-mata - TIEBREAKS): o confronto
empatado (no agregado da ida e volta, ou o jogo único) não usa os pênaltis do
último jogo: nasce um jogo de desempate no confronto (store._sync_deciders),
pênaltis direto (o modo Pênaltis do jogo) ou uma nova partida, até alguém vencer.

ko_arrange (Ordem dinâmica do mata-mata): o mata-mata sorteado/montado fica em
rascunho, sem jogos, e o organizador arrasta os jogadores nas chaves iniciais
até confirmar (store.arrange_bracket); só com 3 ou mais jogadores no mata-mata.

A Copa (world_cup) é a antiga Copa do Mundo e também a antiga Libertadores,
que era a mesma coisa com ida e volta - opção dos grupos e do mata-mata. O
mata-mata segue os grupos: em jogo único, o cruzamento da Copa do Mundo (1º A
x 2º B); em ida e volta, pela campanha, como na Libertadores (store.advance).

Grupos dinâmicos (dynamic_groups) é a Copa com os grupos que o organizador
nomeia e que cada jogador escolhe na inscrição (tournament_entries.group_slot,
o índice em group_names); cada grupo aceita até vagas / grupos (arredondado
para cima) e o organizador reorganiza os grupos até o início (store).

Nos dois, group_matchups diz quem joga com quem na fase de grupos (MATCHUPS):
dentro do grupo (padrão), contra os jogadores dos outros grupos ou contra
todos; a classificação é sempre por grupo (store._group_stage, group_tables).
"""
FORMATS = {
    "league": "Pontos corridos",
    "league_knockout": "Pontos corridos + mata-mata",
    "ucl": "Liga dos Campeões (formato novo)",
    "world_cup": "Copa (grupos + mata-mata)",
    "dynamic_groups": "Grupos dinâmicos (o jogador escolhe o grupo + mata-mata)",
    "knockout": "Eliminatórias (mata-mata)",
}

DEFAULTS = {
    "league": {"legs": 2},
    "league_knockout": {"legs": 1, "playoff_qualifiers": 4, "ko_legs": 1, "final_legs": 1, "third_place": False,
                        "ko_arrange": False, "ko_tiebreak": 2},
    "world_cup": {"groups": 2, "group_legs": 1, "group_matchups": "within", "group_points": False, "qualifiers": 2,
                  "ko_legs": 1, "final_legs": 1, "third_place": True, "ko_arrange": False, "ko_tiebreak": 2,
                  "ko_pairs": False},
    "dynamic_groups": {"groups": 2, "group_names": [], "group_legs": 1, "group_matchups": "within",
                       "group_points": False, "qualifiers": 2, "ko_legs": 1, "final_legs": 1, "third_place": True,
                       "ko_arrange": False, "ko_tiebreak": 2, "ko_pairs": False},
    "ucl": {"pots": 4, "per_pot": 1, "direct": 2, "ko_legs": 2, "final_legs": 1, "third_place": False,
            "ko_arrange": False, "ko_tiebreak": 2},
    "knockout": {"ko_legs": 1, "final_legs": 1, "third_place": False, "ko_arrange": False, "ko_tiebreak": 2},
}

# Empate no confronto do mata-mata (ko_tiebreak): (rótulo, o que os jogadores
# fazem, as opções do jogo na partida de desempate). settings = os bits do jogo
# (Prorrogação 1, Gol de ouro 2, Pênaltis 4 - o byte de opções que o RetroArch
# TIERES lê); None no modo Pênaltis, que não tem essas opções. pens: os
# pênaltis decidem o desempate empatado; sem eles, nasce outro desempate.
TIEBREAKS = {
    1: {"label": "Decisão por pênaltis direto",
        "detail": "uma nova partida só de pênaltis entre as duas equipes (modo Pênaltis do jogo)",
        "short": "pênaltis direto", "pk": True, "pens": True, "settings": None},
    2: {"label": "Decisão por nova partida, com prorrogação e pênaltis",
        "detail": "uma nova partida de 2 tempos, com prorrogação e, se empatar de novo, pênaltis",
        "short": "nova partida com prorrogação e pênaltis", "pk": False, "pens": True, "settings": 5},
    3: {"label": "Decisão por nova partida com gol de ouro e pênaltis",
        "detail": "uma nova partida com prorrogação com gol de ouro e pênaltis",
        "short": "nova partida com gol de ouro e pênaltis", "pk": False, "pens": True, "settings": 7},
    4: {"label": "Decisão por nova partida com gol de ouro",
        "detail": "uma nova partida com prorrogação com gol de ouro; se empatar de novo, outra partida",
        "short": "nova partida com gol de ouro", "pk": False, "pens": False, "settings": 3},
    5: {"label": "Decisão por nova partida",
        "detail": "uma nova partida, e outra sempre que terminar empatada, até desempatar",
        "short": "nova partida", "pk": False, "pens": False, "settings": 0},
}
DEFAULT_TIEBREAK = 2
# As opções do jogo (o byte do RetroArch TIERES) em palavras.
GAME_SETTINGS = ((1, "Prorrogação"), (2, "Gol de ouro"), (4, "Pênaltis"))


def tiebreak(config):
    """A opção de desempate do mata-mata (TIEBREAKS) da configuração; campeonato
    de antes da opção = DEFAULT_TIEBREAK."""
    choice = _int((config or {}).get("ko_tiebreak"), DEFAULT_TIEBREAK)
    return dict(TIEBREAKS.get(choice) or TIEBREAKS[DEFAULT_TIEBREAK], choice=choice if choice in TIEBREAKS
                else DEFAULT_TIEBREAK)


def settings_text(bits):
    """As opções do jogo em palavras: "Prorrogação OFF, Gol de ouro OFF, Pênaltis ON"."""
    return ", ".join("%s %s" % (name, "ON" if bits & bit else "OFF") for bit, name in GAME_SETTINGS)


MIN_PLAYERS, MAX_PLAYERS = 2, 64
# Grupos dinâmicos: quantos grupos e o tamanho do nome de cada um.
MAX_GROUPS, GROUP_NAME_MAX = 16, 30
GROUPED = ("world_cup", "dynamic_groups")  # fase de grupos + mata-mata
# Quem joga com quem na fase de grupos (o primeiro é o padrão).
MATCHUPS = {
    "within": "Confronto entre o grupo",
    "others": "Confronto entre outros grupos",
    "all": "Confronto entre todos os grupos",
}
# Fase em duplas no mata-mata depois dos grupos: 2 classificados por grupo (a dupla do grupo, ou
# 2 duplas de cada grupo quando a inscrição já é em dupla).
DOUBLES_QUALIFIERS = 2


def doubles_choice(fmt, first_phase, knockout):
    """As caixas "Fase em duplas" do formulário -> (doubles, ko_pairs).
    first_phase: a da 1ª fase (Fase de grupos, Pontos corridos ou Fase de liga);
    knockout: a do Mata-mata. Nas Eliminatórias o mata-mata é a 1ª fase; com
    grupos, a 1ª fase em dupla leva o mata-mata junto e o mata-mata sozinho é a
    dupla do grupo (ko_pairs); nos outros formatos vale a da 1ª fase."""
    if fmt == "knockout":
        return bool(knockout), False
    if fmt in GROUPED:
        return bool(first_phase), bool(knockout) and not first_phase
    return bool(first_phase), False


def doubles_text(fmt, config, doubles):
    """A Fase em duplas do campeonato em palavras (o resumo do Formato depois do início)."""
    if doubles:
        return "Em todas as fases: a inscrição é em dupla e cada jogo é 2 x 2."
    if fmt in GROUPED and (config or {}).get("ko_pairs"):
        return ("Só no mata-mata: a fase de grupos é individual, e o 1º e o 2º de cada grupo formam a dupla do "
                "grupo, que joga o mata-mata junta (2 x 2).")
    return "Não."


def apply_doubles(fmt, config, doubles):
    """Com grupos e o mata-mata em duplas (inscrição em dupla ou ko_pairs): 2
    classificados por grupo. Fora dos grupos, ko_pairs não existe."""
    if fmt in GROUPED:
        if doubles or config.get("ko_pairs"):
            config["qualifiers"] = DOUBLES_QUALIFIERS
        if doubles:
            config["ko_pairs"] = False
    return config


def _int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def normalize(fmt, raw):
    """Configuração do formulário (strings, checkbox) -> dict tipado com os
    padrões do formato preenchendo o que faltar."""
    config = dict(DEFAULTS[fmt])
    for key, default in DEFAULTS[fmt].items():
        if key not in raw:
            if isinstance(default, bool):
                config[key] = False if raw.get("_form") else default
            continue
        if isinstance(default, bool):
            config[key] = raw[key] in (True, "1", "on", "true", 1)
        elif isinstance(default, list):
            config[key] = list(raw[key]) if isinstance(raw[key], (list, tuple)) else []
        elif isinstance(default, str):
            config[key] = raw[key] if raw[key] in MATCHUPS else default
        else:
            config[key] = _int(raw[key], default)
    if fmt == "dynamic_groups":
        config["group_names"] = group_names(config["group_names"], config["groups"])
    if fmt in GROUPED:
        # Somar pontos do grupo: só com o confronto entre outros grupos.
        config["group_points"] = bool(config["group_points"]) and config["group_matchups"] == "others"
        if config["ko_pairs"]:
            config["qualifiers"] = DOUBLES_QUALIFIERS
    return config


def default_group_name(index):
    return f"Grupo {chr(ord('A') + index) if index < 26 else index + 1}"


def group_names(names, count):
    """Os nomes dos grupos dinâmicos: um por grupo, sem espaços sobrando, no
    máximo GROUP_NAME_MAX caracteres; em branco vira "Grupo A", "Grupo B"..."""
    names = [" ".join(str(name or "").split())[:GROUP_NAME_MAX] for name in (names or [])]
    return [names[index] if index < len(names) and names[index] else default_group_name(index)
            for index in range(max(0, min(count, MAX_GROUPS)))]


def _is_power_of_two(n):
    return n >= 1 and n & (n - 1) == 0


def config_error(fmt, config, players):
    """Mensagem de erro se `players` inscritos não cabem nessa configuração,
    ou None. Chamado ao criar (com o máximo de vagas) e ao iniciar (com os
    inscritos de verdade)."""
    if fmt not in FORMATS:
        return "Formato inválido."
    if players < MIN_PLAYERS:
        return f"São necessários pelo menos {MIN_PLAYERS} jogadores."
    if players > MAX_PLAYERS:
        return f"O máximo é {MAX_PLAYERS} jogadores."
    for key in ("legs", "group_legs", "ko_legs", "final_legs"):
        if key in config and config[key] not in (1, 2):
            return "Os jogos devem ser de ida (1) ou ida e volta (2)."
    if "ko_tiebreak" in config and config["ko_tiebreak"] not in TIEBREAKS:
        return "Escolha como fica o empate no confronto do mata-mata."
    if fmt == "league_knockout":
        qualifiers = config["playoff_qualifiers"]
        if not 2 <= qualifiers < players:
            return f"Classificados para o mata-mata: entre 2 e {players - 1} (menos que o número de jogadores)."
    if fmt == "dynamic_groups":
        if not 2 <= config["groups"] <= MAX_GROUPS:
            return f"Grupos dinâmicos: de 2 a {MAX_GROUPS} grupos."
        names = config["group_names"]
        if len({name.casefold() for name in names}) < len(names):
            return "Os nomes dos grupos precisam ser diferentes."
    if fmt in GROUPED:
        groups, qualifiers = config["groups"], config["qualifiers"]
        if groups < 1:
            return "Informe o número de grupos."
        if players // groups < 2:
            return f"Com {players} jogadores dá para ter no máximo {players // 2} grupos."
        if qualifiers < 1 or qualifiers > players // groups:
            return f"Classificados por grupo: entre 1 e {players // groups}."
        if groups * qualifiers < 2:
            return "A fase de grupos precisa classificar pelo menos 2 jogadores."
        if config.get("group_matchups") == "others" and groups < 2:
            return "Confronto entre outros grupos precisa de pelo menos 2 grupos."
        if config.get("ko_pairs"):
            if qualifiers != DOUBLES_QUALIFIERS:
                return "Fase em duplas no mata-mata: são 2 classificados por grupo (a dupla do grupo)."
            if groups < 2:
                return "Fase em duplas no mata-mata: são precisos pelo menos 2 grupos (uma dupla por grupo)."
    if fmt == "ucl":
        pots, per_pot, direct = config["pots"], config["per_pot"], config["direct"]
        if pots < 1 or players % pots:
            return f"O número de jogadores ({players}) precisa ser múltiplo do número de potes ({pots})."
        size = players // pots
        if per_pot not in (1, 2):
            return "Adversários por pote: 1 ou 2."
        if per_pot == 1 and size % 2:
            return f"Com 1 adversário por pote, cada pote precisa de um número par de jogadores (hoje {size})."
        if per_pot == 2 and size < 3:
            return "Com 2 adversários por pote, cada pote precisa de pelo menos 3 jogadores."
        if not _is_power_of_two(direct):
            return "Classificados direto às oitavas: 1, 2, 4, 8 ou 16."
        if direct * 3 > players:
            return (f"Com {direct} classificados direto, o playoff precisa de mais {direct * 2} jogadores "
                    f"({direct * 3} no total) - há só {players}.")
    return None


def describe(fmt, config):
    """Resumo da configuração para a página do torneio."""
    legs = lambda n: "ida e volta" if n == 2 else "jogo único"
    final = f"; final em {legs(config.get('final_legs', 1))}" if fmt != "league" else ""
    turns = lambda n: "turno e returno" if n == 2 else "turno único"
    third = "; com disputa de 3º lugar" if config.get("third_place") else ""
    if config.get("ko_arrange"):
        third += "; chaves iniciais do mata-mata definidas pelo organizador"
    if fmt != "league":
        third += "; empate no confronto: " + tiebreak(config)["label"][0].lower() + tiebreak(config)["label"][1:]
    if fmt == "league":
        return f"Pontos corridos em {turns(config['legs'])}."
    if fmt == "league_knockout":
        return (f"Pontos corridos em {turns(config['legs'])}; os {config['playoff_qualifiers']} primeiros vão ao "
                f"mata-mata em {legs(config['ko_legs'])}{final}{third}.")
    # Quem joga com quem (o padrão, dentro do grupo, não precisa dizer).
    against = {"others": ", cada um contra os jogadores dos outros grupos",
               "all": ", cada um contra todos os inscritos"}.get(config.get("group_matchups"), "")
    if config.get("group_points"):
        against += " (os pontos dos jogadores de cada grupo somam na classificação dos grupos)"
    qualified = "" if fmt not in GROUPED else (
        f"o 1º e o 2º de cada grupo formam a dupla do grupo e jogam juntos (2 x 2) o mata-mata em "
        f"{legs(config['ko_legs'])}" if config.get("ko_pairs")
        else f"{config['qualifiers']} classificado(s) por grupo; mata-mata em {legs(config['ko_legs'])}")
    if fmt == "world_cup":
        return f"{config['groups']} grupo(s) em {legs(config['group_legs'])}{against}; {qualified}{final}{third}."
    if fmt == "dynamic_groups":
        return (f"{config['groups']} grupos escolhidos pelos jogadores na inscrição "
                f"({', '.join(config['group_names'])}), em {legs(config['group_legs'])}{against}; "
                f"{qualified}{final}{third}.")
    if fmt == "ucl":
        return (f"Fase de liga com {config['pots']} potes e {config['per_pot']} adversário(s) de cada pote; "
                f"os {config['direct']} primeiros vão direto ao mata-mata e os {config['direct'] * 2} seguintes "
                f"disputam o playoff; mata-mata em {legs(config['ko_legs'])}{final}{third}.")
    return f"Mata-mata em {legs(config['ko_legs'])}{final}{third}."
