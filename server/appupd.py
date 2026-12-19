"""Раздача обновлений Каспера через сервер.

Сервер сам берёт новые сборки с GitHub и хранит у себя последнюю версию приложения
для телефона и программы для ПК. Устройства скачивают обновление с сервера по Tailscale,
поэтому им самим GitHub не нужен.
"""
import logging
import os
import re
import shutil
import threading
import time
import urllib.request

import config as kcfg

log = logging.getLogger("kasper")
REPO = "https://github.com/elironservicework-code/kasper/releases"
KINDS = {
    "android": ("android-latest", "kasper.apk", "application/vnd.android.package-archive"),
    "pc": ("pc-latest", "Kasper-PC.zip", "application/zip"),
}
FILE_KIND = {v[1]: k for k, v in KINDS.items()}
DIR = os.path.join(kcfg.DATA, "apps")
_state = {}
_lock = threading.Lock()


def _get(url, timeout=30):
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Kasper"}), timeout=timeout)


def latest_build(kind):
    """Номер последней сборки — со страницы релиза (без API GitHub и его лимитов)."""
    with _get(f"{REPO}/tag/{KINDS[kind][0]}") as r:
        html = r.read().decode("utf-8", "replace")
    m = re.search(r"Сборка №(\d+)", html)
    return int(m.group(1)) if m else 0


def have(kind):
    """(номер, путь) готового файла на сервере."""
    best = (0, None)
    if os.path.isdir(DIR):
        for f in os.listdir(DIR):
            m = re.match(rf"{kind}-(\d+)-", f)
            if m and not f.endswith(".part") and int(m.group(1)) > best[0]:
                best = (int(m.group(1)), os.path.join(DIR, f))
    return best


def _download(kind, build):
    st = _state[kind]
    tag, name, _ = KINDS[kind]
    path = os.path.join(DIR, f"{kind}-{build}-{name}")
    part = path + ".part"
    try:
        os.makedirs(DIR, exist_ok=True)
        with _get(f"{REPO}/download/{tag}/{name}", timeout=60) as r, open(part, "wb") as f:
            st["total"] = int(r.headers.get("Content-Length") or 0)
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                st["done"] += len(chunk)
        if st["total"] and os.path.getsize(part) != st["total"]:
            raise IOError("файл скачался не полностью")
        os.replace(part, path)
        for f in os.listdir(DIR):
            p = os.path.join(DIR, f)
            if f.startswith(kind + "-") and p != path:
                try:
                    os.remove(p)
                except OSError:
                    pass
        st["error"] = ""
        log.info("обновление %s №%s скачано на сервер", kind, build)
    except Exception as e:
        st["error"] = str(e)[:200]
        log.warning("не удалось скачать обновление %s: %s", kind, e)
        try:
            os.remove(part)
        except OSError:
            pass
    finally:
        st["downloading"] = False


def info(kind):
    with _lock:
        st = _state.setdefault(kind, {"build": 0, "checked": 0, "downloading": False,
                                      "done": 0, "total": 0, "error": ""})
        if time.time() - st["checked"] > 600:
            try:
                st["build"] = latest_build(kind)
                st["checked"] = time.time()
            except Exception as e:
                st["error"] = f"нет связи с GitHub: {e}"[:200]
                st["checked"] = time.time() - 540  # попробуем снова через минуту
        hb, path = have(kind)
        if st["build"] > hb and not st["downloading"]:
            st.update(downloading=True, done=0, total=0)
            threading.Thread(target=_download, args=(kind, st["build"]), daemon=True).start()
        return {"ok": True, "build": max(st["build"], hb), "ready_build": hb,
                "size": os.path.getsize(path) if path else 0,
                "downloading": st["downloading"],
                "progress": st["done"] * 100 // st["total"] if st["total"] else 0,
                "error": st["error"]}


def send_file(handler, name):
    """Отдаёт файл обновления. Пока сервер его скачивает — страничку с процентами."""
    kind = FILE_KIND.get(name)
    if not kind:
        return handler._send(404, {"error": "not found"})
    i = info(kind)
    hb, path = have(kind)
    if path and hb >= i["build"]:
        size = os.path.getsize(path)
        handler.send_response(200)
        handler.send_header("Content-Type", KINDS[kind][2])
        handler.send_header("Content-Length", str(size))
        handler.send_header("Content-Disposition", f'attachment; filename="{name}"')
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        with open(path, "rb") as f:
            shutil.copyfileobj(f, handler.wfile, 1 << 20)
        return None
    if i["downloading"]:
        msg = f"Сервер скачивает сборку №{i['build']}: {i['progress']}%. Страница обновится сама."
    else:
        msg = "Сервер пока не смог скачать обновление. " + (i["error"] or "Попробуй через минуту.")
    page = ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            "<meta http-equiv=refresh content=10><body style='font:18px sans-serif;padding:20px'>"
            f"<h2>Каспер</h2><p>{msg}</p>")
    return handler._send(200, body=page.encode("utf-8"), ctype="text/html; charset=utf-8")


def page():
    rows = []
    for kind, (_, name, _) in KINDS.items():
        i = info(kind)
        title = "Телефон (Android)" if kind == "android" else "Компьютер (Windows)"
        if i["ready_build"] and i["ready_build"] >= i["build"]:
            st = f"сборка №{i['ready_build']}, {i['size'] // 1048576} МБ — <a href='/app/{name}'>скачать</a>"
        elif i["downloading"]:
            st = f"сервер скачивает сборку №{i['build']}: {i['progress']}%"
        else:
            st = "нет файла. " + (i["error"] or "")
        rows.append(f"<p><b>{title}</b><br>{st}</p>")
    return ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            "<meta http-equiv=refresh content=15><body style='font:18px sans-serif;padding:20px'>"
            "<h2>Каспер — скачать</h2>" + "".join(rows)).encode("utf-8")
