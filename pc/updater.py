"""Обновление Каспера для ПК прямо из программы.

Берёт последнюю сборку с GitHub (релиз pc-latest), скачивает архив, распаковывает
во временную папку и после выхода программы копирует новые файлы поверх старых.
Настройки (папка %APPDATA%\\Kasper) не трогаются.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
import zipfile

REPO = "elironservicework-code/kasper"
ASSET = "Kasper-PC.zip"

try:
    from build_info import BUILD  # создаётся при сборке на GitHub
except Exception:
    BUILD = 0


PAGE = f"https://github.com/{REPO}/releases/tag/pc-latest"
GH_FILE = f"https://github.com/{REPO}/releases/download/pc-latest/{ASSET}"


def _get(url, timeout=20, key=None):
    h = {"User-Agent": "Kasper"}
    if key:
        h["X-Kasper-Key"] = key
    return urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout)


def latest(base=None, key=None):
    """Последняя сборка: сначала спрашиваем сервер Каспера (он сам берёт её с GitHub), потом GitHub.
    Возвращает словарь: build, url, size, ready (файл готов), progress, server."""
    if base:
        try:
            with _get(base.rstrip("/") + "/api/app/info?kind=pc", 40, key) as r:
                j = json.loads(r.read().decode("utf-8"))
            if j.get("build"):
                return {"build": int(j["build"]), "url": base.rstrip("/") + "/app/" + ASSET,
                        "size": int(j.get("size") or 0), "ready": int(j.get("ready_build") or 0) >= int(j["build"]),
                        "progress": int(j.get("progress") or 0), "server": True}
        except Exception:
            pass
    with _get(PAGE) as r:
        html = r.read().decode("utf-8", "replace")
    m = re.search(r"Сборка №(\d+)", html)
    return {"build": int(m.group(1)) if m else 0, "url": GH_FILE, "size": 0, "ready": True,
            "progress": 0, "server": False}


def download(url, size, folder, progress=None, key=None):
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, ASSET)
    part = path + ".part"
    done = 0
    last = -1
    with _get(url, 60, key) as r, open(part, "wb") as f:
        total = size or int(r.headers.get("Content-Length") or 0)
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if progress and total:
                pct = done * 100 // total
                if pct != last:
                    last = pct
                    progress(pct)
    os.replace(part, path)
    return path


def unpack(zip_path, folder):
    """Распаковывает архив и возвращает папку с Kasper.exe."""
    dst = os.path.join(folder, "new")
    shutil.rmtree(dst, ignore_errors=True)
    with zipfile.ZipFile(zip_path) as z:
        z.extractall(dst)
    os.remove(zip_path)
    for root, _dirs, files in os.walk(dst):
        if "Kasper.exe" in files:
            return root
    raise RuntimeError("в архиве нет Kasper.exe")


BAT = r"""@echo off
:wait
tasklist /FI "PID eq %KPID%" 2>nul | find "%KPID%" >nul
if not errorlevel 1 (
  ping -n 2 127.0.0.1 >nul
  goto wait
)
ping -n 2 127.0.0.1 >nul
robocopy "%KSRC%" "%KDST%" /E /R:5 /W:1 /NFL /NDL /NJH /NJS /NP >nul
start "" "%KDST%\Kasper.exe"
rmdir /s /q "%KTMP%"
del "%~f0"
"""


def install_and_restart(src, app_dir, tmp):
    """Запускает копирование новых файлов, которое начнётся сразу после выхода программы."""
    bat = os.path.join(os.path.dirname(tmp.rstrip("\\/")), "kasper_update.bat")
    with open(bat, "w", encoding="ascii") as f:
        f.write(BAT)
    env = dict(os.environ, KPID=str(os.getpid()), KSRC=src, KDST=app_dir, KTMP=tmp)
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(["cmd", "/c", bat], env=env, creationflags=flags, close_fds=True)
