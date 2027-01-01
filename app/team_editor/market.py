"""ISOs de mercado: quem pode criar temporadas (editor_organizers) e as ISOs de onde saem os jogadores dele.

A administração libera o jogador em "Jogadores cadastrados", com o máximo de ISOs e o broadcaster que as
guarda. O organizador envia o arquivo em partes (o site tem poucas threads, e um envio inteiro prenderia
uma por minutos); recebida a última, uma thread lê os jogadores. Depois disso a ISO só serve de cópia -
a da temporada sai da ISO base -, e o broadcaster a busca, também em partes, quando estiver ligado
(broadcaster.api_poll, "market"). Com o MD5 conferido, a cópia do site é apagada."""
import hashlib
import re
import secrets
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import current_app

from ..db import get_db, now
from . import catalog, kit, origins, voice
from .disc import SECTOR, DiscError
from .store import EditorError, exclusive

PART = 8 * 1024 * 1024
MAX_ISOS = 3
MIN_SIZE, MAX_SIZE = 50 * 1024 * 1024, 900 * 1024 * 1024      # um CD tem até 870 MB
READING = timedelta(minutes=10)      # leitura há mais que isto parou (servidor reiniciado)
_part_lock = threading.Lock()
_lock = threading.Lock()             # uma ISO lida de cada vez: a memória do servidor é pouca


def organizer(db, player_id):
    """A liberação do jogador, ou None."""
    return db.execute("SELECT * FROM editor_organizers WHERE player_id = ? AND active = 1", (player_id,)).fetchone()


def allow(db, player_id, active, max_isos, agent_id):
    """Libera (ou deixa de liberar) o jogador. As temporadas que ele já criou continuam com ele."""
    agents = {row[0] for row in db.execute("SELECT id FROM broadcast_agents")}
    if active:
        if max_isos not in range(1, MAX_ISOS + 1):
            raise EditorError(f"ISOs de mercado: de 1 a {MAX_ISOS}.")
        if agents and agent_id not in agents:
            raise EditorError("Escolha o broadcaster que guarda as ISOs de mercado.")
        if not db.execute("SELECT 1 FROM players WHERE id = ? AND email_verified_at IS NOT NULL", (player_id,)).fetchone():
            raise EditorError("Esse jogador ainda não confirmou o cadastro.")
        db.execute("INSERT INTO editor_organizers (player_id, active, max_isos, agent_id, created_at, updated_at) VALUES (?, 1, ?, ?, ?, ?) "
                   "ON CONFLICT (player_id) DO UPDATE SET active = 1, max_isos = excluded.max_isos, agent_id = excluded.agent_id, "
                   "updated_at = excluded.updated_at", (player_id, max_isos, agent_id if agents else None, now(), now()))
        # As ISOs que ainda não saíram do site vão para o broadcaster escolhido agora.
        db.execute("UPDATE editor_sources SET agent_id = ?, agent_state = CASE WHEN status = 'ready' AND ? IS NOT NULL THEN 'waiting' ELSE '' END, "
                   "agent_error = '' WHERE organizer_id = ? AND status IN ('uploading', 'reading', 'ready') AND agent_state != 'stored'",
                   (agent_id if agents else None, agent_id if agents else None, player_id))
    else:
        db.execute("UPDATE editor_organizers SET active = 0, updated_at = ? WHERE player_id = ?", (now(), player_id))
    db.commit()


def sources(db, organizer_id):
    """As ISOs do mercado, na ordem de envio."""
    return db.execute("SELECT * FROM editor_sources WHERE organizer_id = ? AND status != 'removed' ORDER BY created_at, key",
                      (organizer_id,)).fetchall()


def names(db, organizer_id):
    """{chave: nome da origem}, com as excluídas: um time ainda pode ter jogador delas."""
    return {row["key"]: row["name"] for row in db.execute("SELECT key, name FROM editor_sources WHERE organizer_id = ?", (organizer_id,))}


def path_of(app, key):
    return Path(app.config["EDITOR_DIR"]) / "mercado" / f"{key}.bin"


def voice_of(app, key):
    """O arquivo com a voz do narrador para os jogadores da ISO, se ela tem uma própria (voice.extract)."""
    return voice.path_of(Path(app.config["EDITOR_DIR"]) / "mercado", key)


def received(app, source):
    path = path_of(app, source["key"])
    return path.stat().st_size if path.exists() else 0


def mine(db, organizer_id, key):
    row = db.execute("SELECT * FROM editor_sources WHERE key = ? AND organizer_id = ? AND status != 'removed'", (key, organizer_id)).fetchone()
    if not row:
        raise EditorError("ISO não encontrada. Recarregue a página.")
    return row


def start(db, app, permit, name, legends, filename, size):
    """Começa (ou continua) o envio de uma ISO. Devolve a linha."""
    if not (Path(app.config["EDITOR_DIR"]) / kit.MAP_FILE).exists() and not (Path(app.config["EDITOR_ISOS_DIR"]) / catalog.BASE_ISO).exists():
        raise EditorError("A administração ainda não colocou a ISO base no servidor.")
    name, filename = " ".join((name or "").split()), (filename or "").replace("\\", "/").rsplit("/", 1)[-1][:120]
    if not 2 <= len(name) <= 24:
        raise EditorError("Nome da ISO: de 2 a 24 letras.")
    if not size or not MIN_SIZE <= size <= MAX_SIZE or size % SECTOR:
        raise EditorError("Escolha a ISO em .bin, como sai do CD (setores de 2352 bytes).")
    with exclusive(db):
        rows = sources(db, permit["player_id"])
        same = next((r for r in rows if r["status"] == "uploading" and r["original_filename"] == filename and r["file_size"] == size), None)
        if any(r["name"].casefold() == name.casefold() for r in rows if r is not same):
            raise EditorError("Você já tem uma ISO com esse nome.")
        if same:
            db.execute("UPDATE editor_sources SET name = ?, legends = ?, updated_at = ? WHERE key = ?", (name, legends, now(), same["key"]))
            key = same["key"]
        else:
            if len(rows) >= permit["max_isos"]:
                raise EditorError(f"Você pode ter até {permit['max_isos']} ISO{'s' if permit['max_isos'] != 1 else ''} de mercado. Exclua uma antes.")
            key = "m" + secrets.token_hex(6)
            db.execute("INSERT INTO editor_sources (key, organizer_id, name, legends, original_filename, file_size, status, agent_id, "
                       "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'uploading', ?, ?, ?)",
                       (key, permit["player_id"], name, legends, filename, size, permit["agent_id"], now(), now()))
    return mine(db, permit["player_id"], key)


def add_part(db, app, source, position, data):
    """Grava uma parte. Devolve quantos bytes já chegaram; na última, começa a leitura."""
    if source["status"] != "uploading":
        raise EditorError("O envio desta ISO já terminou. Recarregue a página.")
    path = path_of(app, source["key"])
    path.parent.mkdir(parents=True, exist_ok=True)
    with _part_lock:
        done = received(app, source)
        if position != done:      # parte repetida ou perdida: o navegador continua de onde o site parou
            return done
        if not data or len(data) > PART or done + len(data) > source["file_size"]:
            raise EditorError("Parte inválida. Recarregue a página e envie de novo.")
        with path.open("ab") as target:
            target.write(data)
    done += len(data)
    if done == source["file_size"]:
        _start_reading(db, app, source["key"], "uploading")
    return done


def _start_reading(db, app, key, status):
    """Só uma requisição começa: as páginas abertas consultam ao mesmo tempo."""
    before = (datetime.now(timezone.utc) - READING).isoformat() if status == "reading" else "9"
    claimed = db.execute("UPDATE editor_sources SET status = 'reading', updated_at = ? WHERE key = ? AND status = ? AND updated_at < ?",
                         (now(), key, status, before)).rowcount
    db.commit()
    if claimed:
        if app.config.get("TESTING"):
            _read(app, key)
        else:
            threading.Thread(target=_read, args=(app, key), daemon=True, name="iso-de-mercado").start()


def heal(db, app, organizer_id):
    """Volta a ler a ISO cuja leitura parou no meio."""
    for row in sources(db, organizer_id):
        if row["status"] == "reading":
            _start_reading(db, app, row["key"], "reading")


def _read(app, key):
    from .. import broadcaster
    with _lock, app.app_context():
        db, path = get_db(), path_of(app, key)
        try:
            source = db.execute("SELECT * FROM editor_sources WHERE key = ?", (key,)).fetchone()
            assets = Path(app.config["EDITOR_DIR"])
            if not (assets / kit.MAP_FILE).exists():
                catalog.prepare(app.config["EDITOR_ISOS_DIR"], assets)
            digest = hashlib.md5()
            with path.open("rb") as file:
                while chunk := file.read(1024 * 1024):
                    digest.update(chunk)
            known = origins.KNOWN.get(digest.hexdigest(), "")
            legends = int(source["legends"] or known == "lendas")
            count = catalog.import_source(db, dict(source, legends=legends), path, known)
            base = Path(app.config["EDITOR_ISOS_DIR"]) / catalog.BASE_ISO
            spoken = voice.extract(path, base, voice_of(app, key)) if base.exists() else 0
            db.execute("UPDATE editor_sources SET md5 = ?, legends = ?, agent_state = CASE WHEN agent_id IS NULL THEN '' ELSE 'waiting' END WHERE key = ?",
                       (digest.hexdigest(), legends, key))
            db.commit()
            app.logger.info("ISO de mercado %s: %d jogadores, %d com a voz do narrador", key, count, spoken)
            broadcaster.wake_for_market(db)
        except Exception as error:  # noqa: BLE001 - arquivo de fora: qualquer erro de leitura é ISO que não serve
            db.rollback()
            why = ("Não é uma ISO de PlayStation (.bin de 2352 bytes por setor)." if isinstance(error, DiscError) else
                   "O servidor não conseguiu guardar ou ler o arquivo. Avise a administração." if isinstance(error, OSError) else
                   "Não consegui ler os jogadores: a ISO precisa ser de Winning Eleven 2002.")
            app.logger.warning("ISO de mercado %s: %r", key, error)
            db.execute("UPDATE editor_sources SET status = 'error', error = ?, updated_at = ? WHERE key = ?",
                       (why, now(), key))
            db.commit()
            path.unlink(missing_ok=True)


def remove(db, app, organizer_id, key):
    """Exclui a ISO e tira os jogadores dela do mercado. Quem está num time continua nele."""
    row = mine(db, organizer_id, key)
    with exclusive(db):
        if row["status"] == "reading":
            raise EditorError("A ISO está sendo lida. Espere terminar.")
        if row["status"] == "ready" and db.execute(
                "SELECT 1 FROM editor_seasons s JOIN editor_teams t ON t.season_id = s.id WHERE s.organizer_id = ? AND s.status = 'open'",
                (organizer_id,)).fetchone():
            raise EditorError("Há times inscritos na temporada aberta: a ISO não pode ser excluída até o mercado fechar.")
        used = " AND ".join(f"id NOT IN (SELECT catalog_id FROM {table})" for table in
                            ("editor_squad", "editor_deals", "editor_listings", "editor_releases"))
        db.execute(f"DELETE FROM editor_players WHERE source = ? AND {used}", (key,))
        db.execute("UPDATE editor_players SET gone = 1 WHERE source = ?", (key,))
        db.execute("UPDATE editor_sources SET status = 'removed', updated_at = ? WHERE key = ?", (now(), key))
        left = db.execute("SELECT 1 FROM editor_players WHERE source = ?", (key,)).fetchone()
        if row["agent_state"] != "stored" and not left:
            db.execute("DELETE FROM editor_sources WHERE key = ?", (key,))
    path_of(app, key).unlink(missing_ok=True)
    if not left:      # quem ficou num time continua com a voz
        voice_of(app, key).unlink(missing_ok=True)


# --- O broadcaster que guarda as ISOs ------------------------------------------------

def for_agent(db, agent_id):
    """O que este broadcaster tem a fazer: guardar uma ISO nova ou apagar uma excluída."""
    out = []
    for row in db.execute("SELECT s.*, p.username FROM editor_sources s JOIN players p ON p.id = s.organizer_id WHERE s.agent_id = ? AND "
                          "((s.status = 'ready' AND s.agent_state = 'waiting') OR (s.status = 'removed' AND s.agent_state = 'stored')) "
                          "ORDER BY s.created_at", (agent_id,)):
        store = row["status"] == "ready"
        # Só ASCII no nome do arquivo: o agente é PowerShell 5.1.
        label = re.sub(r"[^A-Za-z0-9._-]+", "-", f"{row['username']}-{catalog.normal(row['name'])}").strip("-")
        out.append({"key": row["key"], "action": "store" if store else "drop", "file": f"{label}-{row['key']}.bin",
                    "size": row["file_size"], "md5": row["md5"], "part": PART})
    return out


def agent_report(db, app, agent_id, key, state, md5="", error=""):
    """O broadcaster guardou (com o MD5 do que ficou no disco dele), apagou ou não conseguiu. False: não é dele."""
    row = db.execute("SELECT * FROM editor_sources WHERE key = ? AND agent_id = ?", (key, agent_id)).fetchone()
    if not row:
        return False
    if state == "stored" and row["status"] == "ready" and md5 == row["md5"]:
        db.execute("UPDATE editor_sources SET agent_state = 'stored', agent_error = '', updated_at = ? WHERE key = ?", (now(), key))
        db.commit()
        path_of(app, key).unlink(missing_ok=True)
    elif state == "dropped" and row["status"] == "removed":
        db.execute("UPDATE editor_sources SET agent_state = '', updated_at = ? WHERE key = ?", (now(), key))
        db.commit()
    elif state == "error":      # continua na fila: ele tenta de novo sozinho
        db.execute("UPDATE editor_sources SET agent_error = ? WHERE key = ?", (str(error)[:300], key))
        db.commit()
    return True
