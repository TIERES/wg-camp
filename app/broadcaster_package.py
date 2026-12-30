"""Pacote do broadcaster no archive.org (Administração > Transmissões).

O pacote é o zip com tudo que o PC do broadcaster precisa (RetroArch em modo
broadcaster, kailleraclient.dll, core, FFmpeg, agente, vídeos). Ele é gerado
pelo tools/broadcaster/atualizar-pacote.ps1 do kaillera-client (branch
feature/wecamp-broadcaster): o script baixa o broadcaster.zip daqui do
archive.org, troca os arquivos compilados e compacta como
WE-Camp-Broadcaster-<versão>.zip.

O administrador envia esse zip na página; ele vai para o item "one-two-iso"
(o mesmo das ISOs) duas vezes:
- broadcaster/WE-Camp-Broadcaster-<versão>.zip - uma cópia por versão;
- broadcaster/broadcaster.zip - sempre a última (é ela que o script baixa).

O envio roda numa thread (um PUT de ~130 MB seguraria uma das threads do
gunicorn por minutos). Depois dos dois PUTs, espera o archive.org listar os
dois com o MD5 do zip - só então a versão passa a ser a "última" da página
(site_settings broadcast_package). A situação do envio fica em
broadcast_package_upload (barra de progresso: static/js/archive-progress.js).

A versão feita pela Jenkins não passa por aqui: ela vai para /updates/broadcaster/
neste servidor (Caddy) e o wecamp-broadcaster-pacote (kaillera-client,
jenkins/servidor) a leva ao archive.org. Enquanto isso o broadcast_package
aponta para a cópia daqui e o broadcaster-envio.json existe (ver _pending).
"""
import hashlib
import json
import re
import threading
import time
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import current_app

from .archive_org import ArchiveOrgError, download_url, list_item_files, upload_file
from .db import get_setting, now, set_setting

ITEM = "one-two-iso"
LATEST_NAME = "broadcaster/broadcaster.zip"
FOLDER_URL = f"https://archive.org/download/{ITEM}/broadcaster/"
STALE = timedelta(hours=2)  # 'sending'/'verifying' mais velho que isso: o servidor reiniciou no meio
VERSION_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]{0,39}")
FILENAME_RE = re.compile(r"WE-Camp-Broadcaster-(.+)\.zip", re.IGNORECASE)
# O zip precisa ter estes (em qualquer pasta): evita mandar um zip errado.
REQUIRED = ("retroarch.exe", "kailleraclient.dll")


def versioned_name(version):
    return f"broadcaster/WE-Camp-Broadcaster-{version}.zip"


def version_from_filename(filename):
    match = FILENAME_RE.fullmatch((filename or "").replace("\\", "/").rsplit("/", 1)[-1])
    return match.group(1) if match and VERSION_RE.fullmatch(match.group(1)) else ""


def _load(key):
    try:
        return json.loads(get_setting(key, "") or "{}")
    except ValueError:
        return {}


def _save_upload(**state):
    set_setting("broadcast_package_upload", json.dumps(dict(state, updated_at=now())))


def _busy(state):
    if state.get("state") not in ("sending", "verifying") or not state.get("updated_at"):
        return False
    return datetime.now(timezone.utc) - datetime.fromisoformat(state["updated_at"]) < STALE


def _pending():
    """A versão da Jenkins que ainda espera o archive.org ({} se não há)."""
    try:
        state = json.loads((Path(current_app.instance_path) / "broadcaster-envio.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {"version": state.get("versao"), "since": state.get("desde"), "error": state.get("erro")}


def configured():
    return bool(current_app.config.get("IA_ACCESS_KEY") and current_app.config.get("IA_SECRET_KEY"))


def info():
    """O que a página mostra: a última versão (se já foi enviada pelo site) e o envio em andamento."""
    current = _load("broadcast_package")
    upload = _load("broadcast_package_upload")
    return {"version": current.get("version"), "url": current.get("url"), "at": current.get("at"),
            "size_mb": round(current["size"] / 1048576) if current.get("size") else None,
            "latest_url": download_url(ITEM, LATEST_NAME), "folder_url": FOLDER_URL,
            "busy": _busy(upload), "upload": upload, "pending": _pending(), "configured": configured()}


def status():
    """JSON da barra de progresso (static/js/archive-progress.js)."""
    upload = _load("broadcast_package_upload")
    state = upload.get("state")
    if state in ("sending", "verifying") and _busy(upload):
        return {"state": state, "progress": upload.get("progress", 0), "version": upload.get("version")}
    if state == "error":
        return {"state": "error", "error": upload.get("error") or "Falha ao enviar para o archive.org."}
    if state == "done":
        return {"state": "done", "progress": 100, "url": upload.get("url"), "version": upload.get("version")}
    return {"state": "none"}


def _store(upload):
    """Grava o zip enviado em UPLOAD_TMP_DIR. Devolve (caminho, tamanho, md5)."""
    path = Path(current_app.config["UPLOAD_TMP_DIR"]) / f"broadcaster-{uuid.uuid4().hex}.zip"
    md5 = hashlib.md5()
    size = 0
    try:
        with path.open("xb") as target:
            while chunk := upload.stream.read(1024 * 1024):
                target.write(chunk)
                md5.update(chunk)
                size += len(chunk)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return path, size, md5.hexdigest()


def _check_zip(path):
    if not zipfile.is_zipfile(path):
        return "O arquivo não é um zip."
    with zipfile.ZipFile(path) as archive:
        names = {name.rstrip("/").rsplit("/", 1)[-1].lower() for name in archive.namelist()}
    missing = [name for name in REQUIRED if name not in names]
    if missing:
        return "Este zip não parece o pacote do broadcaster (falta %s)." % ", ".join(missing)
    return None


def start_upload(upload):
    """Recebe o zip do formulário e começa o envio. A versão vem do nome do zip
    (WE-Camp-Broadcaster-<versão>.zip, como o atualizar-pacote.ps1 gera).
    Devolve (ok, mensagem)."""
    if not configured():
        return False, "As chaves do archive.org não estão configuradas neste servidor."
    if _busy(_load("broadcast_package_upload")):
        return False, "Já há um pacote sendo enviado para o archive.org. Espere ele terminar."
    pending = _pending()
    if pending:
        return False, f"A versão {pending['version']} da Jenkins ainda está indo para o archive.org. Espere ela terminar."
    if not upload or not upload.filename:
        return False, "Selecione o zip do pacote."
    version = version_from_filename(upload.filename)
    if not version:
        return False, ("O nome do zip precisa ser WE-Camp-Broadcaster-<versão>.zip, como o atualizar-pacote.ps1 "
                       "gera (a versão sai do nome: letras, números, ponto, hífen e sublinhado).")
    remote = versioned_name(version)
    try:
        existing = list_item_files(ITEM)
    except ArchiveOrgError as error:
        return False, f"Não foi possível consultar o archive.org: {error}"
    if remote in existing:
        return False, f"A versão {version} já existe no archive.org. Use outra versão."
    path = None
    try:
        path, size, md5 = _store(upload)
        problem = _check_zip(path)
        if problem:
            path.unlink(missing_ok=True)
            return False, problem
    except OSError as error:
        if path:
            path.unlink(missing_ok=True)
        return False, f"Não foi possível receber o arquivo: {error}"
    _save_upload(state="sending", progress=0, version=version)
    app = current_app._get_current_object()
    args = (app, str(path), version, size, md5)
    if app.config.get("TESTING"):
        _run(*args)
    else:
        threading.Thread(target=_run, args=args, daemon=True).start()
    return True, (f"Enviando a versão {version} para o archive.org. Depois de conferida lá (mesmo MD5), "
                  "ela vira a última versão da página e o broadcaster.zip.")


def _wait_md5(app, names, md5):
    """O archive.org responde ao PUT antes de o arquivo entrar na lista do item
    (uma tarefa na fila dele): espera os dois aparecerem com o MD5 do zip."""
    deadline = time.monotonic() + app.config.get("ARCHIVE_VERIFY_TIMEOUT", 45 * 60)
    interval = app.config.get("ARCHIVE_VERIFY_INTERVAL", 30)
    while True:
        try:
            files = list_item_files(ITEM)
        except ArchiveOrgError:
            files = {}
        if all(files.get(name, {}).get("md5") == md5 for name in names):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)


def _run(app, path, version, size, md5):
    with app.app_context():
        keys = {"access_key": app.config["IA_ACCESS_KEY"], "secret_key": app.config["IA_SECRET_KEY"]}
        remote = versioned_name(version)
        try:
            # Duas cópias do mesmo zip: a barra vai de 0 a 50% na primeira e de 50 a 100% na segunda.
            urls = []
            for step, name in enumerate((remote, LATEST_NAME)):
                def progress(sent, total, step=step):
                    _save_upload(state="sending", version=version,
                                 progress=min(100, (step * 100 + 100 * sent // max(total, 1)) // 2))
                urls.append(upload_file(ITEM, path, remote_name=name, content_type="application/zip",
                                        progress=progress, **keys))
        except (ArchiveOrgError, OSError) as error:
            _save_upload(state="error", version=version, error=str(error))
            Path(path).unlink(missing_ok=True)
            return
        Path(path).unlink(missing_ok=True)
        _save_upload(state="verifying", progress=100, version=version)
        if not _wait_md5(app, (remote, LATEST_NAME), md5):
            _save_upload(state="error", version=version,
                         error="Enviado, mas o archive.org ainda não lista o arquivo com o mesmo MD5. "
                               "Confira em alguns minutos em " + FOLDER_URL)
            return
        set_setting("broadcast_package", json.dumps({"version": version, "url": urls[0], "at": now(),
                                                      "size": size, "md5": md5}))
        _save_upload(state="done", progress=100, version=version, url=urls[0])
