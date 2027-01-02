"""Modo IA dos uniformes: a IA lê a foto de uma camisa e diz onde está cada peça.

Ela não desenha nada: devolve pontos (axilas, barra, gola), caixas (escudo, números e
patrocínios), as cores e a fonte do número. Quem recorta a foto e monta a camisa aberta é o
navegador (static/js/team-kit-ai.js), e a pessoa ainda pode arrastar os pontos.

Cada pessoa usa a sua chave do Google (plano grátis), que fica só no navegador dela: vem junto com a foto, e as
duas vivem na memória até a resposta. A chave nunca vai para o banco nem para o registro; a foto, só quando a pessoa
salva o uniforme no Modo IA (keep). Se a IA falhar, a foto continua no navegador, para marcar os pontos à mão.
A chamada roda fora da requisição (o gunicorn só tem 2 threads) e a página consulta o andamento.
"""
import base64
import json
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

from ..db import get_db, now
from .store import EditorError, editable, exclusive

SIDES = ("home", "away", "home_gk", "away_gk")      # Uniforme 1, Uniforme 2 e os goleiros deles
KEY_RE = re.compile(r"^[\w.\-]{20,200}$", re.ASCII)
# Cada modelo tem a sua cota no plano grátis do Gemini (20 fotos por dia no 3.8, medido em 01/01/2027): quando um
# está cheio ou fora do ar, vai o seguinte. Os cinco acertaram os pontos nas fotos de teste; os "flash-lite" erraram.
MODELS = ("gemini-3.8-flash", "gemini-3-flash-preview", "gemini-3.6-flash", "gemini-3.7-flash", "gemini-3.5-flash")
URL = "https://generativelanguage.googleapis.com/v1beta/models/{}:generateContent"
TIMEOUT, DEADLINE = 40, 150         # segundos: de cada modelo, e para desistir de tentar o próximo
STALLED = timedelta(minutes=4)      # a resposta que não chegou nesse prazo se perdeu (servidor reiniciado)
HOURLY = 20                         # pedidos de um jogador por hora, contando os que falharam
PHOTO_MAX = 700_000
COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
POINTS = ("left_top", "right_top", "left_bottom", "right_bottom", "middle")
COLORS = ("shirt", "collar", "sleeve", "cuff", "shorts", "socks", "number")
# As fontes de team-kit.js (FONTS) e como a IA as reconhece.
FONTS = {"padrao": "reta e grossa, cantos levemente arredondados (a mais comum)", "quadrada": "blocos retos, cantos vivos em ângulo de 90 graus",
         "redonda": "curvas bem redondas, traço que varia de espessura", "recortada": "inclinada, com cortes diagonais",
         "moderna": "traço grosso e uniforme, 4 e 7 com diagonais longas", "universitaria": "estilo universitário americano, 1 com base e serifas",
         "fina": "traço fino"}
_slots = threading.Semaphore(2)

_POINT = {"type": "ARRAY", "items": {"type": "INTEGER"}, "description": "[y, x] de 0 a 1000"}
_BOX = {"type": "ARRAY", "nullable": True, "items": {"type": "INTEGER"}, "description": "[ymin, xmin, ymax, xmax] de 0 a 1000"}
_PIECE = {"type": "OBJECT", "nullable": True, "properties": {k: _POINT for k in POINTS}, "required": list(POINTS)}
_FIELDS = {"front": _PIECE, "back": _PIECE, "shorts": _PIECE, "crest": _BOX,
           "cover": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {"what": {"type": "STRING"}, "box": _BOX}, "required": ["what", "box"]}},
           **{f"color_{k}": {"type": "STRING", "description": "#RRGGBB"} for k in COLORS}, "font": {"type": "STRING", "enum": list(FONTS)}}
SCHEMA = {"type": "OBJECT", "properties": _FIELDS, "required": list(_FIELDS)}
PROMPT = """A imagem mostra um uniforme de futebol. Localize as peças. Esquerda e direita são sempre as DA IMAGEM.
- front: a camisa vista de frente. left_top e right_top: as axilas, onde a parte de baixo da manga encontra o tronco. left_bottom e right_bottom: as duas pontas da barra da camisa. middle: o meio da borda de cima da gola, o ponto mais alto da camisa. null se não há uma camisa de frente inteira.
- back: os mesmos pontos na camisa vista de costas. null se as costas não aparecem.
- shorts: o calção visto de frente. left_top e right_top: as pontas da cintura. left_bottom e right_bottom: as pontas de fora da barra das pernas. middle: o encontro das pernas (entrepernas). null se não aparece inteiro.
- crest: o escudo do time no peito. null se não aparece.
- cover: tudo que está por cima do tecido e não é desenho da camisa: cada número, nome de jogador, patrocínio, marca do fabricante, etiqueta e texto, com uma caixa justa para cada um. Não inclua o escudo nem a estampa.
- color_*: a cor principal do tecido de cada peça, sem sombra (shirt = camisa, collar = gola, sleeve = mangas, cuff = punho das mangas, shorts = calção, socks = meião, number = número). Se a peça não aparece, escolha uma cor que combine com a camisa. O número precisa contrastar com a camisa.
- font: a fonte mais parecida com a dos números da camisa. Sem número na imagem, use padrao. Opções: """ + "; ".join(f"{k} = {v}" for k, v in FONTS.items()) + "."
KEEPER_PROMPT = PROMPT + "\nÉ o uniforme do goleiro. Se a imagem mostra mais de um uniforme, use só o do goleiro."


class AiDown(Exception):
    """A IA não respondeu. reason: "full" (acabou a cota de hoje de todos os modelos), "key" (chave recusada) ou ""."""

    def __init__(self, why, reason=""):
        super().__init__(why)
        self.reason = reason


def _expire(db, player_id):
    """O pedido que se perdeu falhou; o de mais de uma hora não serve para mais nada."""
    db.execute("UPDATE editor_kit_ai SET status = 'failed' WHERE player_id = ? AND status = 'running' AND at < ?",
               (player_id, (datetime.now(timezone.utc) - STALLED).isoformat()))
    db.execute("DELETE FROM editor_kit_ai WHERE player_id = ? AND photo IS NULL AND at < ?", (player_id, _hour_ago()))
    db.commit()


def _hour_ago():
    return (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()


def _new_id():
    """Sorteado: o SQLite reaproveita os números apagados, e o navegador guarda cada foto pelo número."""
    return secrets.randbits(48)


def _jpeg(upload):
    data = upload.read(PHOTO_MAX + 1) if upload else b""
    if not data.startswith(b"\xff\xd8\xff") or len(data) > PHOTO_MAX:
        raise EditorError("Foto não recebida. Escolha a imagem de novo.")
    return data


def start(app, db, team, side, upload, key):
    """Chama a IA. Devolve o número do pedido. A foto não vai para o banco: só keep() guarda."""
    if not KEY_RE.match(key or ""):
        raise EditorError("Informe a sua chave do Google para usar o Modo IA.")
    if side not in SIDES:
        raise EditorError("Escolha o Uniforme 1 ou o Uniforme 2.")
    data = _jpeg(upload)
    _expire(db, team["player_id"])
    with exclusive(db):
        editable(db, team["season_id"])
        if db.execute("SELECT 1 FROM editor_kit_ai WHERE player_id = ? AND status = 'running'", (team["player_id"],)).fetchone():
            raise EditorError("A IA ainda está lendo a foto anterior. Espere terminar.")
        if db.execute("SELECT COUNT(*) FROM editor_kit_ai WHERE player_id = ? AND photo IS NULL AND at > ?", (team["player_id"], _hour_ago())).fetchone()[0] >= HOURLY:
            raise EditorError("Muitos pedidos seguidos. Espere uma hora e tente de novo.")
        new_id = _new_id()
        db.execute("INSERT INTO editor_kit_ai (id, season_id, player_id, side, status, at) VALUES (?, ?, ?, ?, 'running', ?)",
                   (new_id, team["season_id"], team["player_id"], side, now()))
    work = (app, new_id, key, data, side.endswith("_gk"))
    if app.config.get("TESTING"):
        _run(*work)
    else:
        threading.Thread(target=_run, args=work, daemon=True, name="uniforme-ia").start()
    return new_id


def _run(app, row_id, key, data, keeper):
    with _slots, app.app_context():
        db = get_db()
        try:
            waiting = db.execute("UPDATE editor_kit_ai SET at = ? WHERE id = ? AND status = 'running'", (now(), row_id)).rowcount
            db.commit()
            if not waiting:
                return
            result = clean(ask(key, data, keeper))
            db.execute("UPDATE editor_kit_ai SET status = 'done', result = ? WHERE id = ? AND status = 'running'", (json.dumps(result), row_id))
            db.commit()
        except Exception as error:  # noqa: BLE001 - serviço de fora: a pessoa ainda pode marcar à mão
            db.rollback()
            app.logger.warning("Uniforme por IA %s: %s", row_id, error if isinstance(error, AiDown) else repr(error))
            db.execute("UPDATE editor_kit_ai SET status = 'failed', result = ? WHERE id = ?", (json.dumps({"why": getattr(error, "reason", "")}), row_id))
            db.commit()


def keep(db, team, design, uploads):
    """Dentro de store.save_kits: guarda as fotos do uniforme salvo no Modo IA e põe o número delas no desenho.
    uploads: {lado: arquivo}, só das fotos novas. Em outro modo, o rascunho da IA não é guardado."""
    for side in SIDES:
        kit = design[side[:4]].get("gk") if side.endswith("_gk") else design[side[:4]]
        if not kit or not kit.get("ai"):
            continue
        if kit.get("mode") != "ai" or not isinstance(kit["ai"], dict):
            kit["ai"] = None
        elif uploads.get(side):
            kit["ai"]["id"] = _new_id()
            db.execute("INSERT INTO editor_kit_ai (id, season_id, player_id, side, status, photo, at) VALUES (?, ?, ?, ?, 'done', ?, ?)",
                       (kit["ai"]["id"], team["season_id"], team["player_id"], side, _jpeg(uploads[side]), now()))


def sweep(db, player_id=None):
    """Apaga as fotos que não estão em nenhum uniforme salvo (de um jogador, ou de todos)."""
    for row in db.execute("SELECT DISTINCT player_id FROM editor_kit_ai WHERE photo IS NOT NULL AND (? IS NULL OR player_id = ?)", (player_id, player_id)).fetchall():
        used = [int(i) for team in db.execute("SELECT kit_design FROM editor_teams WHERE player_id = ?", (row["player_id"],))
                for i in re.findall(r'"id": (\d{1,15})\b', team["kit_design"])]
        for photo_row in db.execute("SELECT id FROM editor_kit_ai WHERE player_id = ? AND photo IS NOT NULL", (row["player_id"],)).fetchall():
            if photo_row["id"] not in used:
                db.execute("DELETE FROM editor_kit_ai WHERE id = ?", (photo_row["id"],))


def ask(key, photo, keeper=False):
    """A resposta da IA, como veio. A chave vai só no cabeçalho."""
    body = json.dumps({"contents": [{"parts": [{"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(photo).decode()}},
                                               {"text": KEEPER_PROMPT if keeper else PROMPT}]}],
                       "generationConfig": {"responseMimeType": "application/json", "responseSchema": SCHEMA, "temperature": 0,
                                            "thinkingConfig": {"thinkingLevel": "low"}}}).encode()
    why, full, begin = "", True, time.monotonic()
    for model in MODELS:
        if time.monotonic() - begin > DEADLINE:
            break
        try:
            request = urllib.request.Request(URL.format(model), body, {"Content-Type": "application/json", "x-goog-api-key": key})
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                answer = json.load(response)
            return json.loads(answer["candidates"][0]["content"]["parts"][-1]["text"])
        except urllib.error.HTTPError as error:
            said = " ".join(error.read(2000).decode("utf-8", "replace").split()).replace(key, "***")
            if error.code in (401, 403) or "API_KEY_INVALID" in said:      # vale para todos os modelos
                raise AiDown(f"HTTP {error.code} {said[:200]}", "key") from None
            full = full and error.code == 429
            why += f"{model}: HTTP {error.code} {said[:200]}. "
        except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
            full = False
            why += f"{model}: {error!r}. "
    raise AiDown(why, "full" if full else "")


def clean(answer):
    """Só o que a página usa, com tudo dentro dos limites. Sem camisa de frente nem de costas: found = False."""
    def numbers(value, count):
        if not isinstance(value, list) or len(value) != count or not all(isinstance(v, (int, float)) for v in value):
            return None
        return [min(1000, max(0, round(v))) for v in value]

    def piece(value):
        points = {k: numbers(value.get(k), 2) for k in POINTS} if isinstance(value, dict) else {}
        wide = points and all(points.values()) and points["right_bottom"][1] - points["left_bottom"][1] > 15
        return {k: [p[1], p[0]] for k, p in points.items()} if wide else None      # [x, y] daqui em diante

    def box(value):
        found = numbers(value, 4)
        return [found[1], found[0], found[3], found[2]] if found and found[2] > found[0] and found[3] > found[1] else None
    if not isinstance(answer, dict):
        raise AiDown("resposta fora do formato")
    shirt, cover = {k: piece(answer.get(k)) for k in ("front", "back", "shorts")}, answer.get("cover")
    colors = {k: str(answer.get(f"color_{k}") or "") for k in COLORS}
    return {**shirt, "found": bool(shirt["front"] or shirt["back"]), "crest": box(answer.get("crest")),
            "cover": [b for b in (box(c.get("box")) for c in (cover if isinstance(cover, list) else [])[:30] if isinstance(c, dict)) if b],
            "colors": {k: v.lower() for k, v in colors.items() if COLOR_RE.match(v)}, "font": answer.get("font") if answer.get("font") in FONTS else "padrao"}


def status(db, player_id, row_id):
    """(andamento, resultado) de um pedido do próprio jogador, ou None."""
    _expire(db, player_id)
    row = db.execute("SELECT status, result FROM editor_kit_ai WHERE id = ? AND player_id = ?", (row_id, player_id)).fetchone()
    return row and (row["status"], json.loads(row["result"] or "null"))


def photo(db, player_id, row_id):
    row = db.execute("SELECT photo FROM editor_kit_ai WHERE id = ? AND player_id = ?", (row_id, player_id)).fetchone()
    return row and row["photo"]
