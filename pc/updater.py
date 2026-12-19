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
API = f"https://api.github.com/repos/{REPO}/releases/tags/pc-latest"
ASSET = "Kasper-PC.zip"

try:
    from build_info import BUILD  # создаётся при сборке на GitHub
except Exception:
    BUILD = 0


def latest():
    """(номер сборки, ссылка на архив, размер в байтах)."""
    req = urllib.request.Request(API, headers={"Accept": "application/vnd.github+json", "User-Agent": "Kasper"})
    with urllib.request.urlopen(req, timeout=20) as r:
        j = json.loads(r.read().decode("utf-8"))
    m = re.search(r"Сборка №(\d+)", j.get("body") or "")
    build = int(m.group(1)) if m else 0
    for a in j.get("assets", []):
        if a.get("name") == ASSET:
            return build, a["browser_download_url"], int(a.get("size") or 0)
    raise RuntimeError("в релизе нет файла " + ASSET)


def download(url, size, folder, progress=None):
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, ASSET)
    part = path + ".part"
    req = urllib.request.Request(url, headers={"User-Agent": "Kasper"})
    done = 0
    last = -1
    with urllib.request.urlopen(req, timeout=60) as r, open(part, "wb") as f:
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
