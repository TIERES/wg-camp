"""Importar campeonato do Arena17 (Criar campeonato > "Importar do Arena17").

O Arena17 não tem API: o WE Camp lê a página pública do campeonato (a aba
Info). Com as inscrições abertas os dados estão em /campeonato/<id>; depois do
início essa página só carrega /campeonato/detalhe/<id> (abas Grupos, Finais,
Info...), que é lida no lugar dela.

read(url) -> o campeonato lido (dict, ver _championship). to_form() monta o
formulário de Criar campeonato com ele (o organizador confere e cria) e a lista
do que foi preenchido e do que conferir.

Os times: primeiro os da base do WE Camp (pelo nome); os que faltam são
procurados no football-logos.cc (de onde veio a base - teams_seed.json), pelo
índice da busca do site (nomes, apelidos e o escudo de cada time). Achado lá e
já na base (teams.source_key), vale o da base; senão o time é criado com o nome
e o escudo de lá no grupo "Outros", que reúne os times importados. Sem achar
lá, entra com o nome e o escudo do próprio Arena17 (source_key "arena17/<id>").
"""
import json
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from html.parser import HTMLParser
from unicodedata import normalize
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen

from ..arena17_import import championship_id_from_url
from ..db import now

SITE = "https://www.arena17.com"
IMAGE_URL = "https://api.arena17.com/uploads/campeonatos/{id}.jpg"
FL_INDEX = "https://football-logos.cc/ac-v3.json"
FL_SITE = "https://football-logos.cc"
FL_ASSETS = "https://assets.football-logos.cc/logos"
# Só estes servidores (também depois de um redirecionamento).
HOSTS = {"www.arena17.com", "arena17.com", "api.arena17.com", "football-logos.cc", "assets.football-logos.cc"}
USER_AGENT = "Mozilla/5.0 (compatible; WE-Camp/1.0)"
TIMEOUT = 10
MAX_PAGE = 4 * 1024 ** 2
MAX_IMAGE = 2 * 1024 ** 2
# O índice do football-logos.cc fica na memória por um dia.
INDEX_TTL = 24 * 3600
# Categorias do índice que não são países (logos de torneios, marcas, jogos de videogame).
NOT_TEAMS = {"tournaments", "brands", "video-games"}
OTHERS_GROUP_SLUG, OTHERS_GROUP_NAME, OTHERS_GROUP_SEQ = "outros", "Outros", 800
# "Time Aleatório" do Arena17: ninguém tem time fixo (no WE Camp, um time diferente a cada rodada).
RANDOM_TEAM = "time aleatorio"


class Arena17Error(ValueError):
    """Erro da importação, com a mensagem para o organizador."""


# --- HTTP ------------------------------------------------------------------------

def get(url, max_bytes=MAX_PAGE):
    """(bytes, content-type) da URL; Arena17Error se não deu. Os testes trocam esta função."""
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "pt-BR,pt;q=0.9"})
    try:
        with urlopen(request, timeout=TIMEOUT) as response:
            if urlsplit(response.geturl()).hostname not in HOSTS:
                raise Arena17Error("Endereço fora do Arena17.")
            data = response.read(max_bytes + 1)
            content_type = response.headers.get_content_type()
    except (HTTPError, URLError, TimeoutError, OSError) as error:
        raise Arena17Error("Não foi possível abrir %s." % url) from error
    if len(data) > max_bytes:
        raise Arena17Error("A resposta de %s é grande demais." % url)
    return data, content_type


def _page(url):
    data, _ = get(url)
    return data.decode("utf-8", "replace")


# --- HTML: uma árvore simples (html.parser) -----------------------------------------

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
BLOCK = {"div", "p", "li", "tr", "table", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "section", "td", "th"}


class Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag, attrs=(), parent=None):
        self.tag, self.attrs, self.children, self.parent = tag, dict(attrs), [], parent

    @property
    def classes(self):
        return (self.attrs.get("class") or "").split()

    def elements(self):
        """Os elementos de dentro, em ordem (profundidade primeiro)."""
        for child in self.children:
            if isinstance(child, Node):
                yield child
                yield from child.elements()

    def find_all(self, tag=None, cls=None, id=None):
        return [n for n in self.elements() if (tag is None or n.tag == tag) and (cls is None or cls in n.classes)
                and (id is None or n.attrs.get("id") == id)]

    def find(self, tag=None, cls=None, id=None):
        return next(iter(self.find_all(tag, cls, id)), None)

    def child_elements(self):
        return [c for c in self.children if isinstance(c, Node)]

    def next_element(self):
        if self.parent is None:
            return None
        siblings = self.parent.child_elements()
        index = siblings.index(self)
        return siblings[index + 1] if index + 1 < len(siblings) else None

    def text(self, skip=lambda node: False):
        """O texto, com os espaços do HTML juntados; <br> e blocos viram quebra de linha."""
        parts = []

        def walk(node):
            for child in node.children:
                if isinstance(child, str):
                    parts.append(re.sub(r"\s+", " ", child))
                elif child.tag in ("script", "style") or skip(child):
                    continue
                elif child.tag == "br":
                    parts.append("\n")
                else:
                    block = child.tag in BLOCK
                    if block:
                        parts.append("\n")
                    walk(child)
                    if block:
                        parts.append("\n")
        walk(self)
        lines = [line.strip() for line in "".join(parts).split("\n")]
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()

    def own_text(self):
        """Só o texto direto do elemento (sem o dos filhos)."""
        return " ".join(" ".join(c for c in self.children if isinstance(c, str)).split())


class _Tree(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = self.current = Node("#root")

    def handle_starttag(self, tag, attrs):
        node = Node(tag, attrs, self.current)
        self.current.children.append(node)
        if tag not in VOID:
            self.current = node

    def handle_startendtag(self, tag, attrs):
        self.current.children.append(Node(tag, attrs, self.current))

    def handle_endtag(self, tag):
        node = self.current
        while node is not self.root and node.tag != tag:
            node = node.parent
        if node is not self.root:
            self.current = node.parent

    def handle_data(self, data):
        self.current.children.append(data)


def parse_html(html):
    tree = _Tree()
    tree.feed(html)
    tree.close()
    return tree.root


# --- A página do campeonato ----------------------------------------------------------

def plain(value):
    """Sem acentos, minúsculas e espaços simples (para comparar)."""
    value = normalize("NFKD", value or "").encode("ascii", "ignore").decode().casefold()
    return " ".join(value.split())


def _fields(root):
    """Os pares <label> + <div class="card-text"> da aba Info: (info, configurações),
    cada um {rótulo: nó do valor}. Configurações = os que ficam sob o <h4>Configurações."""
    info, config, section = {}, {}, ""
    for node in root.elements():
        if node.tag == "h4":
            section = plain(node.text())
        elif node.tag == "label":
            value = node.next_element()
            if value is None or "card-text" not in value.classes:
                continue
            label = node.text()
            target = config if section == "configuracoes" else info
            target.setdefault(label, value)
    return info, config


def _tables(root):
    """As tabelas de inscritos (class tabela-inscritos): [(título do <h4> de antes, linhas)],
    cada linha {"team", "crest", "group", "player"} conforme as colunas da tabela."""
    tables, heading = [], ""
    for node in root.elements():
        if node.tag == "h4":
            heading = plain(node.text())
        elif node.tag == "table" and "tabela-inscritos" in node.classes:
            columns = [plain(th.text()) for th in node.find_all("th")]
            rows = []
            body = node.find("tbody") or node
            for tr in body.find_all("tr"):
                cells = [c for c in tr.child_elements() if c.tag == "td"]
                row = {}
                for column, cell in zip(columns, cells):
                    if column.startswith("equipe"):
                        row["team"] = cell.own_text() or cell.text().split("\n")[0]
                        img = next((c for c in cell.child_elements() if c.tag == "img"), None)
                        row["crest"] = img.attrs.get("src") if img is not None else None
                        player = _player_of(cell)
                        if player and "player" not in row:
                            row["player"] = player
                    elif column.startswith("grupo"):
                        group = cell.text().strip()
                        row["group"] = group if group and group != "-" else None
                    elif column.startswith("jogador"):
                        row["player"] = _player_of(cell)
                if row:
                    rows.append(row)
            tables.append((heading, rows))
    return tables


def _player_of(cell):
    """O nick do jogador do Arena17 (o link /perfil/<nick>); sem link é vaga sem dono ("Livre", "x")."""
    for a in cell.find_all("a"):
        path = urlsplit(a.attrs.get("href") or "").path
        if path.startswith("/perfil/"):
            return unquote(path[len("/perfil/"):]).strip("/") or None
    return None


def _value(nodes, *labels):
    for label in labels:
        node = nodes.get(label)
        if node is not None:
            return node.text()
    return ""


def _rules(root):
    """O texto de "Outras informações" (sem o aviso de que não há)."""
    for h4 in root.find_all("h4"):
        if plain(h4.text()) != "outras informacoes":
            continue
        card = h4.next_element()
        if card is None:
            return ""
        full = card.find(id="informacoes-completo")
        return (full or card).text(skip=lambda n: "text-muted" in n.classes or n.attrs.get("id") ==
                                    "informacoes-reduzido")
    return ""


def _title(root):
    title = root.find("title")
    text = " ".join(title.text().split()) if title is not None else ""
    text = re.sub(r"^Arena17\s*-\s*", "", text).strip()
    return "" if plain(text) == "gerenciador de campeonatos" else text


def read(url):
    """Lê o campeonato do Arena17 pelo link (Arena17Error com a mensagem se não deu)."""
    try:
        championship_id = championship_id_from_url(url.strip())
    except ValueError as error:
        raise Arena17Error(str(error)) from error
    link = "%s/campeonato/%s" % (SITE, championship_id)
    main = parse_html(_page(link))
    info, config = _fields(main)
    root = main
    if "Formato" not in info and not any(k.startswith("Formato") for k in config):
        # Já começou: a página só carrega a aba de detalhes.
        root = parse_html(_page("%s/campeonato/detalhe/%s" % (SITE, championship_id)))
        info, config = _fields(root)
    name = _title(main)
    if not name or not (info or config):
        raise Arena17Error("Não deu para ler este campeonato no Arena17: confira o link (a página dele abre no "
                           "navegador?).")
    return _championship(championship_id, link, name, root, info, config)


def _championship(championship_id, link, name, root, info, config):
    tables = _tables(root)
    entries, to_draw = [], []
    # Só "Jogadores inscritos", "Equipes inscritas" e "Equipes a sortear" (as estatísticas,
    # como "Melhor ataque", usam a mesma tabela).
    for heading, rows in tables:
        if "sortear" in heading:
            to_draw.extend(r for r in rows if r.get("team"))
        elif "inscrit" in heading:
            entries.extend(rows)
    format_label = next((k for k in config if k.startswith("Formato")), "")
    image = root.find("img", cls="card-img")
    image_url = image.attrs.get("src") if image is not None else ""
    return {
        "id": championship_id, "url": link, "name": name,
        "status": _value(info, "Status"),
        "format": _value(info, "Formato") or format_label[len("Formato"):].strip(),
        "slots": _int(_value(config, "Equipes")) or _int(_value(info, "Equipes").split("/")[-1]),
        "group_phase": plain(_value(config, "Fase de grupos")) == "sim",
        "groups": plain(_value(config, "Grupos")),
        "bracket": " ".join(_value(config, "Chaves Mata-Mata").split()),
        "finals": plain(_value(config, "Finais")),
        "game": _value(info, "Jogo"), "platform": _value(info, "Plataforma"),
        "fee": _value(info, "Taxa de Inscrição"),
        "rules": _rules(root),
        "image": "/uploads/campeonatos/" in image_url,
        "entries": entries, "to_draw": to_draw,
    }


def _int(text):
    match = re.search(r"\d+", text or "")
    return int(match.group()) if match else 0


# --- Arena17 -> o formulário de Criar campeonato ------------------------------------

def _legs(text):
    return "2" if "volta" in (text or "") else "1"


def _format_settings(data):
    """(formato do WE Camp ou None, configuração em texto como o formulário manda, avisos)."""
    label = plain(data["format"])
    notes = []
    if "grupo" in label and "mata" in label:
        fmt = "world_cup"
    elif "pontos corridos" in label and "mata" in label:
        fmt = "league_knockout"
    elif "pontos corridos" in label:
        fmt = "league"
    elif "mata" in label:
        fmt = "knockout"
    else:
        return None, {}, ["Formato do Arena17 sem equivalente no WE Camp (%s): escolha o formato." % data["format"]]
    groups, finals, values = data["groups"], data["finals"], {}
    knockout = re.search(r"mata-mata:\s*(.*?)\s*(?:jogo final|disputa|desempate|$)", finals)
    final = re.search(r"jogo final:\s*(.*?)\s*(?:disputa|desempate|$)", finals)
    third = re.search(r"terceiro lugar:\s*(sim|nao)", finals)
    away = re.search(r"gols fora de casa:\s*(sim|nao)", finals)
    qualifiers = re.search(r"classificam-se\s*(\d+)", groups)
    if fmt == "league":
        values["legs"] = _legs(groups)
    elif fmt == "league_knockout":
        values["legs"] = _legs(groups)
        if qualifiers:
            values["playoff_qualifiers"] = qualifiers.group(1)
    elif fmt == "world_cup":
        count = re.search(r"divididas em\s*(\d+)\s*grupo", groups)
        values["groups"] = count.group(1) if count else ("1" if "unico" in groups else "2")
        values["group_legs"] = _legs(groups)
        if qualifiers:
            values["qualifiers"] = qualifiers.group(1)
        values["group_matchups"] = "within"
    if fmt != "league":
        if knockout:
            values["ko_legs"] = _legs(knockout.group(1))
        if final:
            values["final_legs"] = _legs(final.group(1))
        if third:
            values["third_place"] = "on" if third.group(1) == "sim" else ""
        if data["bracket"]:
            notes.append("Chaves do mata-mata no Arena17: \"%s\". No WE Camp a chave segue a regra do formato "
                         "(veja o (i) da fase); com a \"Ordem dinâmica do Mata-mata\" você monta as chaves."
                         % re.sub(r"\s*\(.*$", "", data["bracket"]))
        if away and away.group(1) == "sim":
            notes.append("O Arena17 desempata pelos gols fora de casa; o WE Camp não usa esse critério (veja "
                         "\"Empate no confronto do mata-mata\").")
    return fmt, values, notes


def to_form(db, data, organizer_id, candidate_ids, defaults, save_logo):
    """O formulário de Criar campeonato preenchido com o campeonato do Arena17.
    Devolve (valores em texto como o formulário manda, ids dos times marcados,
    ids dos jogadores a convidar, relatório {"filled", "check", "teams", "players"}).
    candidate_ids: quem o organizador pode convidar (friends.candidates);
    defaults: formats.DEFAULTS; save_logo(bytes) -> teams.logo ou None."""
    filled, check = [], []
    fmt, settings, notes = _format_settings(data)
    values = {"name": data["name"][:80], "entry_fee": "0,00", "team_mode": "free"}
    if fmt:
        values["format"] = fmt
        for key, value in defaults[fmt].items():
            if key != "group_names":
                values[key] = ("on" if value else "") if isinstance(value, bool) else str(value)
        values.update(settings)
        filled.append("Formato e fases (%s)." % data["format"])
    check.extend(notes)
    slots = data["slots"] or len(data["entries"]) or len(data["to_draw"])
    if slots:
        values["max_players"] = str(max(2, min(64, slots)))
        filled.append("Vagas: %s." % values["max_players"])
    rules = data["rules"].strip()
    values["rules"] = ((rules + "\n\n") if rules else "") + "Importado do Arena17: " + data["url"]
    filled.append("Regulamento: " + ("o texto de \"Outras informações\" e o link do Arena17." if rules
                                     else "o link do Arena17 (lá não tinha \"Outras informações\")."))
    if plain(data["fee"]) not in ("", "gratis"):
        check.append("A inscrição no Arena17 é paga (%s); aqui ela começa em W$ 0,00." % data["fee"])
    check.append("Escolha o jogo base (no Arena17: %s / %s) e o início provável." % (
        data["game"] or "?", data["platform"] or "?"))

    # Times: os a sortear (inscrições abertas) ou os dos inscritos.
    team_rows = data["to_draw"] or [r for r in data["entries"] if r.get("team")]
    real = [r for r in team_rows if plain(r["team"]) != RANDOM_TEAM]
    team_ids, team_report = [], None
    if team_rows and not real:
        values["team_mode"] = "round"
        filled.append("Times: \"Time Aleatório\" no Arena17 = um time diferente a cada rodada.")
    elif real:
        values["team_mode"] = "draw" if data["to_draw"] else "choose"
        team_ids, team_report = resolve_teams(db, real, save_logo)
        filled.append("Times: %s, com %d time(s) marcado(s) na lista." % (
            "sorteados entre os jogadores (como no Arena17)" if data["to_draw"]
            else "cada jogador escolhe um da lista", len(team_ids)))
        renamed = [n for n in team_report["base"] if n.endswith(")")]
        if renamed:
            filled.append("Times da base com outro nome no Arena17: %s." % ", ".join(renamed))
        created = ["%s (escudo do football-logos.cc)" % n for n in team_report["football-logos"]] + [
            "%s (escudo do Arena17)" % n for n in team_report["arena17"]]
        if created:
            filled.append("Times novos, no grupo \"Outros\": %s." % ", ".join(created))
        if team_report["repeated"]:
            check.append("O Arena17 repete time(s): %s. Aqui cada time vale para um jogador só."
                         % ", ".join(team_report["repeated"]))
        if team_report["missing"]:
            check.append("Time(s) não importado(s): %s." % ", ".join(team_report["missing"]))
        if slots and len(team_ids) < slots:
            check.append("A lista ficou com %d time(s) para %d vagas: marque mais %d em Participantes > Times."
                         % (len(team_ids), slots, slots - len(team_ids)))
    players = match_players(db, data["entries"], organizer_id, candidate_ids)
    if players["invite"]:
        filled.append("Convites marcados: %s." % ", ".join(p["username"] for p in players["invite"]))
    if players["not_candidates"]:
        check.append("Com conta no WE Camp, mas fora da lista de convites (só amigos e quem já jogou campeonato seu "
                     "são convidados): %s." % ", ".join(p["username"] for p in players["not_candidates"]))
    if players["unknown"]:
        check.append("Sem conta no WE Camp com o mesmo nick: %s." % ", ".join(players["unknown"]))
    if players["me"]:
        check.append("Você também está entre os inscritos do Arena17: inscreva-se na página do campeonato depois "
                     "de criar.")
    if data["status"] and plain(data["status"]) not in ("inscricao publica", "em fase de inscricao"):
        check.append("No Arena17 o campeonato está \"%s\": só a configuração e os inscritos foram importados (os "
                     "jogos e resultados, não)." % data["status"])
    return values, team_ids, [p["id"] for p in players["invite"]], {
        "filled": filled, "check": check, "teams": team_report, "players": players}


def match_players(db, entries, organizer_id, candidate_ids):
    """Os nicks do Arena17 com conta no WE Camp (mesmo nick, sem diferenciar maiúsculas; ou só
    letras e números iguais, se for um só): invite (dá para convidar), not_candidates, unknown."""
    nicks = list(dict.fromkeys(r["player"] for r in entries if r.get("player")))
    result = {"invite": [], "not_candidates": [], "unknown": [], "me": False}
    if not nicks:
        return result
    rows = db.execute("SELECT id, username FROM players").fetchall()
    exact = {r["username"].casefold(): r for r in rows}
    loose = {}
    for r in rows:
        loose.setdefault(_alnum(r["username"]), []).append(r)
    seen = set()
    for nick in nicks:
        row = exact.get(nick.casefold())
        if row is None:
            same = loose.get(_alnum(nick), [])
            row = same[0] if len(same) == 1 else None
        if row is None:
            result["unknown"].append(nick)
        elif row["id"] == organizer_id:
            result["me"] = True
        elif row["id"] not in seen:
            seen.add(row["id"])
            player = {"id": row["id"], "username": row["username"], "nick": nick}
            result["invite" if row["id"] in candidate_ids else "not_candidates"].append(player)
    return result


def _alnum(value):
    return re.sub(r"[^a-z0-9]", "", plain(value))


# --- Times: base do WE Camp, football-logos.cc e Arena17 --------------------------------

_index = {"at": 0.0, "items": []}
# Palavras que não diferenciam um clube ("FC Porto" = "Porto", "AS Roma" = "Roma").
STOP = {"fc", "cf", "sc", "ac", "afc", "as", "cd", "ca", "club", "clube", "de", "del", "da", "do", "dos", "la", "el",
        "the", "y", "e", "fk", "sk", "sv", "ssc", "if", "bk"}


def football_logos_index():
    """O índice da busca do football-logos.cc (id, name, alt, categoryId, h), só os times."""
    if _index["items"] and time.time() - _index["at"] < INDEX_TTL:
        return _index["items"]
    try:
        data, _ = get(FL_INDEX, max_bytes=16 * 1024 ** 2)
        items = [x for x in json.loads(data.decode("utf-8")) if isinstance(x, dict) and x.get("id")
                 and x.get("categoryId") and x["categoryId"] not in NOT_TEAMS and x.get("h")]
    except (Arena17Error, ValueError):
        return _index["items"]
    for item in items:
        names = [item.get("name") or "", *(item.get("alt") or []), item["id"].replace("-", " ")]
        item["_keys"] = {_alnum(n) for n in names if _alnum(n)}
        item["_tokens"] = [_tokens(n) for n in names if _tokens(n)]
        item["_cores"] = {_core(n) for n in names if _core(n)} | item["_keys"]
    _index.update(at=time.time(), items=items)
    return items


def _words(value):
    return [w for w in re.findall(r"[a-z0-9]+", plain(value)) if w not in STOP]


def _tokens(value):
    return frozenset(_words(value))


def _core(value):
    """O nome sem "FC", "de"...: "Inter de Milão" -> "intermilao" (perto de "inter Milan")."""
    return "".join(_words(value))


FUZZY = 0.86
# O país da maioria dos times vale mais que o resto (menos que o nome/apelido idêntico).
COUNTRY_BONUS = 15


def find_logo(name, items, country=None):
    """O time do índice do football-logos.cc para o nome (ou None): nome/apelido igual,
    as mesmas palavras (sem "FC", "Club"...), o nome contido no do time ("San Lorenzo" ->
    "San Lorenzo de Almagro") ou bem parecido ("Villareal" -> "Villarreal"). Pesa a favor o
    país da maioria dos outros times (country) e, no empate, o mais conhecido (a ordem do índice)."""
    key, tokens, core = _alnum(name), _tokens(name), _core(name)
    if not key:
        return None
    matcher = SequenceMatcher(None)
    matcher.set_seq2(core or key)
    best, best_score = None, 0.0
    for order, item in enumerate(items):
        if key in item["_keys"]:
            score = 100.0
        elif tokens and any(t == tokens for t in item["_tokens"]):
            score = 90.0
        elif tokens and any(len(w) >= 4 for w in tokens) and any(tokens < t for t in item["_tokens"]):
            score = 80.0 - min(len(t - tokens) for t in item["_tokens"] if tokens < t)
        else:
            ratio = 0.0
            for other in item["_cores"]:
                matcher.set_seq1(other)
                if matcher.real_quick_ratio() >= FUZZY and matcher.quick_ratio() >= FUZZY:
                    ratio = max(ratio, matcher.ratio())
            if ratio < FUZZY:
                continue
            score = 60.0 + 10 * ratio
        score += (COUNTRY_BONUS if country and item["categoryId"] == country else 0) - order / 1e6
        if score > best_score:
            best, best_score = item, score
    return best


def _logo_bytes(item):
    """O escudo do time do football-logos.cc: o PNG 128 x 128 da página do time (o tamanho
    mais perto dos 96 px da base) ou, sem ele, o 64 x 64 do índice."""
    category, team_id = item["categoryId"], item["id"]
    try:
        html = _page("%s/%s/%s/" % (FL_SITE, category, team_id))
        found = re.search(r"https://assets\.football-logos\.cc/logos/%s/128x128/%s\.([0-9a-f]+)\.png"
                          % (re.escape(category), re.escape(team_id)), html)
        url = found.group(0) if found else "%s/%s/64x64/%s.%s.png" % (FL_ASSETS, category, team_id, item["h"])
        data, content_type = get(url, max_bytes=MAX_IMAGE)
    except Arena17Error:
        return None
    return data if content_type.startswith("image/") else None


def _arena17_crest(url):
    if not url or urlsplit(url).hostname != "api.arena17.com":
        return None
    try:
        data, content_type = get(url, max_bytes=MAX_IMAGE)
    except Arena17Error:
        return None
    return data if content_type.startswith("image/") else None


def others_group(db):
    """O grupo "Outros" do catálogo de times: os importados do Arena17."""
    db.execute("INSERT OR IGNORE INTO team_groups (slug, name, seq, created_at) VALUES (?, ?, ?, ?)",
               (OTHERS_GROUP_SLUG, OTHERS_GROUP_NAME, OTHERS_GROUP_SEQ, now()))
    return db.execute("SELECT id FROM team_groups WHERE slug = ?", (OTHERS_GROUP_SLUG,)).fetchone()[0]


def _countries(db):
    """A categoria do football-logos.cc (o país, no source_key da base) -> o código do país."""
    out = {}
    for row in db.execute("SELECT source_key, country FROM teams WHERE source_key LIKE '%/%' AND country != ''"):
        out.setdefault(row["source_key"].split("/")[0], row["country"])
    return out


def resolve_teams(db, rows, save_logo):
    """Os times do Arena17 (linhas {"team", "crest"}) -> (ids dos times, relatório). Cria os que
    faltam no grupo "Outros" (e grava; o formulário de criar só mostra times que existem)."""
    names, repeated = [], []
    crest_of = {}
    for row in rows:
        name = " ".join(row["team"].split())[:60]
        if plain(name) in {plain(n) for n in names}:
            repeated.append(name)
            continue
        names.append(name)
        crest_of[name] = row.get("crest")
    active = db.execute("SELECT * FROM teams WHERE is_active = 1").fetchall()
    by_name = {}
    for team in active:
        by_name.setdefault(plain(team["name"]), team)
    by_key = {t["source_key"]: t for t in db.execute("SELECT * FROM teams WHERE source_key IS NOT NULL")}
    found, pending = {}, []
    for name in names:
        team = by_name.get(plain(name))
        if team is not None:
            found[name] = (team, "base")
        else:
            pending.append(name)
    items = football_logos_index() if pending else []
    # O país da maioria dos times achados (desempate no football-logos.cc: "Colon" na Argentina).
    # Só quando a maioria é clara (3 ou mais e pelo menos a metade dos achados).
    countries = Counter(t["source_key"].split("/")[0] for t, _ in found.values()
                        if t["source_key"] and "/" in t["source_key"])
    top = countries.most_common(1)
    country = top[0][0] if top and top[0][1] >= 3 and top[0][1] * 2 >= len(found) else None
    to_create = []  # (nome, item do índice ou None)
    for name in pending:
        item = find_logo(name, items, country) if items else None
        if item is not None:
            source_key = "%s/%s" % (item["categoryId"], item["id"])
            team = by_key.get(source_key) or by_name.get(plain(item["name"]))
            if team is not None and team["is_active"]:
                found[name] = (team, "base")
                continue
            if team is not None:
                # Desativado pela administração: não volta pela importação.
                found[name] = (None, "inactive")
                continue
        to_create.append((name, item))
    # Os escudos dos que faltam, em paralelo (a página e o escudo de cada time).
    with ThreadPoolExecutor(max_workers=6) as pool:
        logos = list(pool.map(lambda pair: _logo_bytes(pair[1]) if pair[1] is not None
                              else _arena17_crest(crest_of.get(pair[0])), to_create))
    group_id = others_group(db) if to_create else None
    country_codes = _countries(db) if to_create else {}
    for (name, item), logo_data in zip(to_create, logos):
        if item is not None:
            team_name, source_key, how = item["name"][:60], "%s/%s" % (item["categoryId"], item["id"]), "football-logos"
            country_code = country_codes.get(item["categoryId"], "")
        else:
            crest = re.search(r"/uploads/equipes/(\d+)\.", crest_of.get(name) or "")
            team_name, source_key, how = name, ("arena17/%s" % crest.group(1)) if crest else None, "arena17"
            country_code = ""
        existing = (by_key.get(source_key) if source_key else None) or by_name.get(plain(team_name))
        if existing is not None:
            found[name] = (existing, "base") if existing["is_active"] else (None, "inactive")
            continue
        logo = save_logo(logo_data) if logo_data else None
        team_id = db.execute(
            "INSERT INTO teams (name, kind, country, logo, source_key, created_at, updated_at) "
            "VALUES (?, 'club', ?, ?, ?, ?, ?)", (team_name, country_code, logo, source_key, now(), now())).lastrowid
        team = db.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
        by_name.setdefault(plain(team_name), team)
        if source_key:
            by_key[source_key] = team
        found[name] = (team, how)
    # Todo time usado precisa estar em algum grupo para aparecer na lista; os criados e os
    # avulsos sem grupo vão para "Outros".
    ids, report = [], {"base": [], "football-logos": [], "arena17": [], "missing": [], "repeated": repeated}
    for name in names:
        team, how = found.get(name, (None, "missing"))
        if team is None:
            report["missing"].append(name + (" (desativado na base)" if how == "inactive" else ""))
            continue
        if team["id"] in ids:
            report["repeated"].append(name)
            continue
        ids.append(team["id"])
        if not db.execute("SELECT 1 FROM team_group_members WHERE team_id = ?", (team["id"],)).fetchone():
            db.execute("INSERT OR IGNORE INTO team_group_members (group_id, team_id) VALUES (?, ?)",
                       (group_id or others_group(db), team["id"]))
        report[how].append(team["name"] if how != "base" or plain(team["name"]) == plain(name)
                           else "%s (%s)" % (team["name"], name))
    db.commit()
    return ids, report


def image(championship_id):
    """(bytes, content-type) da imagem do campeonato no Arena17, ou None (sem imagem, o
    servidor responde um JSON)."""
    try:
        data, content_type = get(IMAGE_URL.format(id=int(championship_id)), max_bytes=MAX_IMAGE)
    except Arena17Error:
        return None
    if content_type not in ("image/jpeg", "image/png", "image/webp"):
        return None
    return data, content_type
