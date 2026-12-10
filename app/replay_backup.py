"""Backup automático dos replays antigos no archive.org.

Todo mês, a partir do dia BACKUP_DAY às BACKUP_HOUR h (São Paulo), o site
confere se há replays com mais de REPLAY_RETENTION_DAYS dias. Havendo:
  1. eles vão para um .zip em REPLAY_BACKUPS_DIR, com um manifesto .json ao
     lado (nada é apagado ainda). O nome é o intervalo de datas que o zip
     cobre (<mais antigo>_a_<mais novo>.zip). Dentro dele, além dos .krec,
     vai um replays.json com jogo, jogadores, data e duração de cada um: as
     linhas do banco somem junto com os arquivos;
  2. o .zip é enviado ao item ARCHIVE_ITEM do archive.org (o item é criado no
     primeiro envio);
  3. só quando o archive.org lista o arquivo com o mesmo MD5 os replays e o
     próprio .zip são removidos deste servidor.
Uma falha (rede, archive.org fora do ar ou demorando a processar, reinício do
gunicorn no meio) deixa o manifesto: nada se perde, e a próxima tentativa
(RETRY depois) continua de onde parou - um .zip já enviado é só conferido,
não enviado de novo.

Não há cron no servidor (e o deploy pela Jenkins só leva app/ e deploy/): a
conferência parte das próprias requisições (maybe_start, num before_request,
no máximo a cada CHECK_INTERVAL por processo) e roda numa thread. Um lock de
arquivo garante uma execução por vez, também entre os dois workers que
convivem durante um HUP.
"""
import hashlib
import json
import os
import re
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import current_app

from .archive_org import ArchiveOrgError, download_url, list_item_files, upload_file
from .db import get_db, get_setting, now, set_setting
from .storage import human_size
from .timeutil import LOCAL_TZ, format_local

try:
    import fcntl
except ImportError:  # Windows (desenvolvimento e testes)
    fcntl = None
    import msvcrt

# Só replays mais velhos que isto entram no backup (janela de retenção, não
# uma limpeza total): os recentes continuam no site.
REPLAY_RETENTION_DAYS = 60
BACKUP_DAY = 10
BACKUP_HOUR = 4
RETRY = timedelta(hours=6)
CHECK_INTERVAL = 600  # segundos entre conferências de "está na hora?" por processo
# Enviado e ainda fora da lista do archive.org (a fila dele às vezes demora
# horas): por esse tempo só confere, sem enviar de novo.
RESEND_AFTER = timedelta(hours=24)
HISTORY_SIZE = 36

# Um item fixo guarda todos os backups, um .zip por mês - archive.org/details/<este>.
ARCHIVE_ITEM = "wecamp-replays"
ITEM_TITLE = "WE Camp - Backups de Replays"
ITEM_DESCRIPTION = ("Backups mensais dos replays gravados na comunidade WE Camp (Winning Eleven 2002): "
                    "um .zip por mês, com o intervalo de datas que ele cobre no nome. Cada .zip tem os "
                    ".krec e um replays.json com jogo, jogadores, data e duração de cada partida.")

SETTING_STATUS = "replay_backup_status"
SETTING_DONE = "replay_backup_done_month"
SETTING_HISTORY = "replay_backup_history"

STORED_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\.krec$")
LABEL_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}_a_[0-9]{4}-[0-9]{2}-[0-9]{2}(-[0-9]{1,3})?$")
# Campos de live_sessions que vão no replays.json (o item do archive.org é
# público: só o que o site já mostra).
INDEX_FIELDS = ("session_id", "stored_name", "game_name", "app_name", "owner_name", "player_names",
                "started_at", "ended_at", "duration_seconds", "bytes_received", "lost_batches", "resume_of")

_last_check = [None]


# ---------------------------------------------------------------------------
# Arquivos
# ---------------------------------------------------------------------------

def live_dir():
    path = Path(current_app.config["LIVE_DIR"])
    path.mkdir(parents=True, exist_ok=True)
    return path


def backups_dir():
    path = Path(current_app.config["REPLAY_BACKUPS_DIR"])
    path.mkdir(parents=True, exist_ok=True)
    return path


def delete_replay_file(stored_name):
    if not STORED_NAME_RE.fullmatch(stored_name):
        raise ValueError("Nome interno de replay inválido.")
    (live_dir() / stored_name).unlink(missing_ok=True)


def retention_cutoff():
    return (datetime.now(timezone.utc) - timedelta(days=REPLAY_RETENTION_DAYS)).replace(microsecond=0).isoformat()


def stale_replays(db):
    return db.execute(
        "SELECT * FROM live_sessions WHERE status='finished' AND started_at < ? ORDER BY started_at",
        (retention_cutoff(),),
    ).fetchall()


def backup_paths(label):
    """(zip, manifesto) do backup; ValueError para um nome fora do padrão."""
    if not LABEL_RE.fullmatch(label or ""):
        raise ValueError("Nome de backup inválido.")
    folder = backups_dir()
    return folder / f"{label}.zip", folder / f"{label}.json"


def pending_labels():
    """Backups gerados e ainda não confirmados no archive.org."""
    return sorted(path.stem for path in backups_dir().glob("*.json") if LABEL_RE.fullmatch(path.stem))


def _read_manifest(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _write_manifest(path, manifest):
    part = path.with_name(path.name + ".part")
    part.write_text(json.dumps(manifest), encoding="utf-8")
    os.replace(part, path)


def _file_md5(path):
    digest = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Lock (uma execução por vez, entre threads e processos)
# ---------------------------------------------------------------------------

def _try_lock():
    handle = open(backups_dir() / ".backup.lock", "a+b")
    try:
        if fcntl:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        handle.close()
        return None
    return handle


def _unlock(handle):
    try:
        if not fcntl:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        handle.close()


def is_running():
    handle = _try_lock()
    if handle is None:
        return True
    _unlock(handle)
    return False


# ---------------------------------------------------------------------------
# Situação (site_settings) e agenda
# ---------------------------------------------------------------------------

def configured(app=None):
    config = (app or current_app).config
    return bool(config.get("IA_ACCESS_KEY") and config.get("IA_SECRET_KEY"))


def _load_json_setting(key, default):
    try:
        return json.loads(get_setting(key) or "null") or default
    except ValueError:
        return default


def read_status():
    return _load_json_setting(SETTING_STATUS, {})


def read_history():
    return _load_json_setting(SETTING_HISTORY, [])


def _local(moment=None):
    return (moment or datetime.now(timezone.utc)).astimezone(LOCAL_TZ)


def _past_backup_time(local):
    return local.day > BACKUP_DAY or (local.day == BACKUP_DAY and local.hour >= BACKUP_HOUR)


def _retry_at(status):
    """Quando uma execução que falhou (ou ficou esperando o archive.org) pode
    tentar de novo; None se a última não falhou."""
    if status.get("state") not in ("error", "waiting") or not status.get("finished_at"):
        return None
    try:
        return datetime.fromisoformat(status["finished_at"]) + RETRY
    except ValueError:
        return None


def due(moment=None):
    """Está na hora da conferência deste mês?"""
    moment = moment or datetime.now(timezone.utc)
    local = _local(moment)
    if not _past_backup_time(local) or get_setting(SETTING_DONE) == local.strftime("%Y-%m"):
        return False
    retry_at = _retry_at(read_status())
    return retry_at is None or moment >= retry_at


def next_check_text(moment=None):
    moment = moment or datetime.now(timezone.utc)
    local = _local(moment)
    if get_setting(SETTING_DONE) != local.strftime("%Y-%m"):
        if not _past_backup_time(local):
            return f"{BACKUP_DAY:02d}/{local:%m/%Y} a partir das {BACKUP_HOUR}h"
        retry_at = _retry_at(read_status())
        if retry_at and retry_at > moment:
            return f"nova tentativa a partir de {format_local(retry_at.isoformat(), '%d/%m/%Y %H:%M')}"
        return "agora (na próxima visita ao site)"
    following = (local.replace(day=1) + timedelta(days=32)).replace(day=BACKUP_DAY)
    return f"{following:%d/%m/%Y} a partir das {BACKUP_HOUR}h"


class _Run:
    """Situação da execução em andamento, gravada em site_settings para a
    página de replays mostrar."""

    def __init__(self, trigger):
        self.month = _local().strftime("%Y-%m")
        self.status = {"state": "running", "trigger": trigger, "started_at": now(), "finished_at": None,
                       "month": self.month, "step": "Procurando replays antigos", "message": ""}
        self._saved = 0.0
        self.save()

    def save(self):
        self.status["updated_at"] = now()
        set_setting(SETTING_STATUS, json.dumps(self.status, ensure_ascii=False))
        self._saved = time.monotonic()

    def step(self, text, throttle=False):
        if throttle and time.monotonic() - self._saved < 5:
            return
        self.status["step"] = text
        self.save()

    def finish(self, state, message):
        self.status.update(state=state, message=message, step="", finished_at=now())
        self.save()


# ---------------------------------------------------------------------------
# A execução
# ---------------------------------------------------------------------------

def _free_label(label):
    candidate, number = label, 1
    while any(path.exists() for path in backup_paths(candidate)):
        number += 1
        candidate = f"{label}-{number}"
    return candidate


def _create_backup(db, rows):
    """Compacta os replays num .zip novo (com o replays.json) e grava o
    manifesto por último: um .zip interrompido no meio fica como .part e é
    descartado na próxima execução."""
    oldest = format_local(rows[0]["started_at"], "%Y-%m-%d")
    newest = format_local(rows[-1]["started_at"], "%Y-%m-%d")
    label = _free_label(f"{oldest}_a_{newest}")
    zip_path, manifest_path = backup_paths(label)
    part = zip_path.with_name(zip_path.name + ".part")
    index = []
    with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as zf:
        for row in rows:
            source = live_dir() / row["stored_name"]
            present = STORED_NAME_RE.fullmatch(row["stored_name"]) is not None and source.is_file()
            if present:
                zf.write(source, arcname=row["stored_name"])
            entry = {field: row[field] for field in INDEX_FIELDS if field in row.keys()}
            entry["no_zip"] = present
            index.append(entry)
        zf.writestr("replays.json", json.dumps(index, ensure_ascii=False, indent=1))
    os.replace(part, zip_path)
    _write_manifest(manifest_path, {
        "version": 2,
        "label": label,
        "created_at": now(),
        "session_ids": [row["session_id"] for row in rows],
        "stored_names": [row["stored_name"] for row in rows],
        "deleted_from_server": False,
    })
    return label


def _cleanup_leftovers():
    for part in backups_dir().glob("*.part"):
        part.unlink(missing_ok=True)
    for label in pending_labels():
        zip_path, manifest_path = backup_paths(label)
        manifest = _read_manifest(manifest_path)
        if manifest.get("version") is None and not manifest.get("deleted_from_server"):
            # Backup da rotina manual antiga, nunca enviado (o item nem
            # existia): os replays continuam aqui e vão num .zip novo, já
            # com o replays.json.
            zip_path.unlink(missing_ok=True)
            manifest_path.unlink(missing_ok=True)


def _wait_listed(app, name, md5):
    """O archive.org responde ao PUT antes de o arquivo entrar na lista do
    item (o processamento é uma tarefa na fila dele): confere de tempos em
    tempos até aparecer com o mesmo MD5."""
    deadline = time.monotonic() + app.config.get("ARCHIVE_VERIFY_TIMEOUT", 45 * 60)
    interval = app.config.get("ARCHIVE_VERIFY_INTERVAL", 30)
    while True:
        try:
            remote = list_item_files(ARCHIVE_ITEM).get(name)
        except ArchiveOrgError:
            remote = None
        if remote and remote["md5"] == md5:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)


def _remote_name(label, existing, md5, chosen=None):
    """Nome do .zip no item: o do manifesto ou <label>.zip; se esse nome já
    existe lá com outro conteúdo, <label>-2.zip, -3..."""
    name = chosen or f"{label}.zip"
    number = 1
    while name in existing and existing[name]["md5"] != md5:
        number += 1
        name = f"{label}-{number}.zip"
    return name


def _remove_replays(db, manifest):
    for stored_name in manifest["stored_names"]:
        delete_replay_file(stored_name)
    db.executemany("DELETE FROM live_sessions WHERE session_id=?", [(sid,) for sid in manifest["session_ids"]])
    db.commit()


def _finish(app, db, label, run):
    """Envia um backup pendente, espera a confirmação e limpa o servidor.
    Devolve (resultado, texto), resultado em ok / waiting / error / dropped."""
    zip_path, manifest_path = backup_paths(label)
    manifest = _read_manifest(manifest_path)
    if not zip_path.exists():
        manifest_path.unlink(missing_ok=True)
        lost = manifest.get("deleted_from_server")
        return "dropped", (f"{label}.zip não existia mais neste servidor; o manifesto foi descartado"
                           + ("." if lost else " (os replays continuam aqui e entram no próximo backup)."))
    size = zip_path.stat().st_size
    if not manifest.get("md5"):
        manifest["md5"] = _file_md5(zip_path)
        _write_manifest(manifest_path, manifest)
    md5 = manifest["md5"]

    run.step(f"Conferindo {label}.zip no archive.org")
    try:
        existing = list_item_files(ARCHIVE_ITEM)
    except ArchiveOrgError as error:
        return "error", f"{label}.zip: {error}"
    name = _remote_name(label, existing, md5, manifest.get("remote_name"))
    if manifest.get("remote_name") != name:
        manifest["remote_name"] = name
        _write_manifest(manifest_path, manifest)

    listed = name in existing and existing[name]["md5"] == md5
    if not listed:
        sent_at = manifest.get("uploaded_at")
        recent = sent_at and datetime.now(timezone.utc) - datetime.fromisoformat(sent_at) < RESEND_AFTER
        if not recent:
            run.step(f"Enviando {name} ao archive.org")
            try:
                upload_file(
                    ARCHIVE_ITEM, zip_path, app.config["IA_ACCESS_KEY"], app.config["IA_SECRET_KEY"],
                    remote_name=name, content_type="application/zip",
                    # Item novo: o primeiro envio o cria, com estes dados; depois, não mexe neles.
                    item_metadata=None if existing else {
                        "collection": app.config.get("IA_COLLECTION") or "opensource_media",
                        "title": ITEM_TITLE,
                        "description": ITEM_DESCRIPTION,
                    },
                    progress=lambda sent, total: run.step(
                        f"Enviando {name} ao archive.org ({100 * sent // max(total, 1)}%)", throttle=True),
                )
            except ArchiveOrgError as error:
                return "error", f"{name}: {error}"
            manifest["uploaded_at"] = now()
            _write_manifest(manifest_path, manifest)
        run.step(f"Esperando o archive.org confirmar {name} (mesmo MD5)")
        if not _wait_listed(app, name, md5):
            return "waiting", (f"{name} foi enviado, mas o archive.org ainda não o lista com o mesmo MD5 "
                               "(a fila dele às vezes demora). Nada foi apagado deste servidor.")

    run.step(f"{name} confirmado; removendo os replays deste servidor")
    count = len(manifest["session_ids"])
    if not manifest.get("deleted_from_server"):
        _remove_replays(db, manifest)
        manifest["deleted_from_server"] = True
        _write_manifest(manifest_path, manifest)
    zip_path.unlink(missing_ok=True)
    manifest_path.unlink(missing_ok=True)

    url = download_url(ARCHIVE_ITEM, name)
    history = [{"label": label, "name": name, "url": url, "replays": count, "bytes": size, "at": now()}]
    set_setting(SETTING_HISTORY, json.dumps((history + read_history())[:HISTORY_SIZE], ensure_ascii=False))
    return "ok", (f"{name} ({count} replay(s), {human_size(size)}) confirmado no archive.org; "
                  "os replays e o .zip foram removidos deste servidor.")


def _run_locked(app, trigger):
    run = _Run(trigger)
    db = get_db()
    _cleanup_leftovers()
    results = []
    for label in pending_labels():
        results.append(_finish(app, db, label, run))
        if results[-1][0] in ("error", "waiting"):
            break
    blocked = any(result in ("error", "waiting") for result, _text in results)
    if not blocked:
        covered = set()
        for label in pending_labels():
            covered.update(_read_manifest(backup_paths(label)[1])["session_ids"])
        stale = [row for row in stale_replays(db) if row["session_id"] not in covered]
        if stale:
            run.step(f"Compactando {len(stale)} replay(s)")
            label = _create_backup(db, stale)
            results.append(_finish(app, db, label, run))

    problem = next((result for result, _text in results if result in ("error", "waiting")), None)
    message = " ".join(text for _result, text in results)
    if problem:
        state = problem
    elif any(result == "ok" for result, _text in results):
        state = "ok"
    else:
        state = "nothing"
        message = (message + " " if message else "") + f"Nenhum replay com mais de {REPLAY_RETENTION_DAYS} dias: nada a enviar."
    run.finish(state, message)
    if state in ("ok", "nothing") and _past_backup_time(_local()):
        set_setting(SETTING_DONE, run.month)
    app.logger.info("Backup de replays (%s): %s - %s", trigger, state, message)
    return state


def run(app, trigger="auto"):
    """Uma execução completa. Devolve o estado final, ou None se outra
    execução já estava em andamento."""
    with app.app_context():
        lock = _try_lock()
        if lock is None:
            return None
        try:
            return _run_locked(app, trigger)
        except Exception as error:  # noqa: BLE001 - registra e segue; a próxima tentativa recomeça
            app.logger.exception("Backup de replays falhou")
            status = read_status()
            status.update(state="error", step="", message=f"Erro inesperado: {error}", finished_at=now(), updated_at=now())
            set_setting(SETTING_STATUS, json.dumps(status, ensure_ascii=False))
            return "error"
        finally:
            _unlock(lock)


def start(app, trigger):
    if app.config.get("TESTING"):
        return run(app, trigger)
    threading.Thread(target=run, args=(app, trigger), daemon=True, name="replay-backup").start()
    return "started"


def maybe_start(app):
    """before_request: no máximo a cada CHECK_INTERVAL, confere se está na
    hora do backup do mês e, se estiver, começa numa thread."""
    if app.config.get("TESTING") or not configured(app):
        return
    moment = time.monotonic()
    if _last_check[0] is not None and moment - _last_check[0] < CHECK_INTERVAL:
        return
    _last_check[0] = moment
    try:
        if due() and not is_running():
            start(app, "auto")
    except Exception as error:  # noqa: BLE001 - o backup nunca derruba uma página
        app.logger.warning("Backup de replays não agendado: %s", error)


def panel(db):
    """Dados do quadro "Backup automático" da página de replays."""
    status = read_status()
    running = is_running()
    if status.get("state") == "running" and not running:
        status = dict(status, state="interrupted")
    stale = stale_replays(db)
    pending = []
    for label in pending_labels():
        zip_path, manifest_path = backup_paths(label)
        if zip_path.exists():
            pending.append({"label": label, "bytes": zip_path.stat().st_size,
                            "replays": len(_read_manifest(manifest_path).get("session_ids", []))})
    return {
        "status": status,
        "running": running,
        "configured": configured(),
        "history": read_history(),
        "pending": pending,
        "stale_count": len(stale),
        "stale_size": sum(row["bytes_received"] or 0 for row in stale),
        "next_check": next_check_text(),
        "item_url": f"https://archive.org/details/{ARCHIVE_ITEM}",
        "retention_days": REPLAY_RETENTION_DAYS,
        "day": BACKUP_DAY,
        "hour": BACKUP_HOUR,
    }
