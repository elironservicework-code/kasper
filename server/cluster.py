"""Наблюдение за сервером и резервный сервер.

* Заряд и питание: телефон-сервер сообщает всем устройствам, когда заряд низкий,
  когда пропало электричество (зарядка отключилась) и когда оно вернулось.
  Нужен Termux:API (приложение + `pkg install termux-api`).
* Интернет: если у сервера пропадал интернет, после возвращения он сообщит, сколько его не было.
* Резервный сервер: второй телефон с Каспером каждые 2 минуты копирует себе данные основного
  (настройки, ключ, заметки, напоминания). Если основной недоступен, устройства переключаются
  на резервный. Когда основной возвращается, резервный отдаёт ему то, что записали без него.
"""
import base64
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.request

import config as kcfg

log = logging.getLogger("kasper")
SYNC_EVERY = 120
KEEP_LOCAL = ("role", "primary_url", "port", "sync_last", "sync_ok", "server_name")


def _hm(ts):
    return time.strftime("%H:%M", time.localtime(ts))


# ================================================================== рассылка
def broadcast(srv, text, level="warn"):
    """Сообщение всем устройствам, которые были на связи за последнюю неделю."""
    now = time.time()
    devs = [d for d, t in srv.known.items() if now - t < 7 * 86400 and not d.startswith("tv")]
    for d in devs:
        srv.inbox.setdefault(d, []).append({"type": "alert", "text": text, "level": level, "ts": now})
    log.info("оповещение (%d устр.): %s", len(devs), text)


# ================================================================== заряд, питание, интернет
def battery():
    """{'percentage': 87, 'plugged': True} или None, если Termux:API не установлен."""
    if not shutil.which("termux-battery-status"):
        return None
    try:
        out = subprocess.run(["termux-battery-status"], capture_output=True, text=True, timeout=15).stdout
        j = json.loads(out)
        return {"percentage": int(j.get("percentage", 0)),
                "plugged": str(j.get("plugged", "")).upper() not in ("", "UNPLUGGED"),
                "temperature": j.get("temperature")}
    except Exception:
        return None


def internet_ok():
    for url in ("https://www.google.com/generate_204", "https://1.1.1.1/"):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Kasper"}), timeout=8):
                return True
        except Exception:
            continue
    return False


class Monitor:
    def __init__(self, srv):
        self.srv = srv
        self.state = {"battery": None, "plugged": None, "internet": True, "net_down_since": None,
                      "power_down_since": None, "warned": set()}

    def name(self):
        cfg = kcfg.get()
        n = cfg.get("server_name") or ("Резервный сервер" if cfg.get("role") == "backup" else "Сервер")
        return n

    def tick(self):
        st = self.state
        b = battery()
        if b:
            p, plugged = b["percentage"], b["plugged"]
            if st["plugged"] is True and not plugged:
                st["power_down_since"] = time.time()
                broadcast(self.srv, f"⚡ {self.name()} Каспера отключился от зарядки в {_hm(time.time())} — "
                                    f"возможно, дома пропало электричество. Заряд {p}%.")
            elif st["plugged"] is False and plugged:
                since = st["power_down_since"]
                broadcast(self.srv, f"🔌 {self.name()} Каспера снова заряжается" +
                          (f" (не было питания с {_hm(since)} до {_hm(time.time())})." if since else ".") +
                          f" Заряд {p}%.", "info")
                st["power_down_since"] = None
                st["warned"].clear()
            if not plugged:
                for lvl in (30, 15, 5):
                    if p <= lvl and lvl not in st["warned"]:
                        st["warned"].add(lvl)
                        broadcast(self.srv, f"🔋 Низкий заряд: {self.name().lower()} Каспера — {p}%. "
                                            "Поставь телефон-сервер на зарядку.")
                        break
            st["battery"], st["plugged"] = p, plugged
        # резервный сервер перестал выходить на связь
        bu = kcfg.get().get("backup_url")
        seen = getattr(self.srv, "backup_seen", None)
        if bu and seen:
            gone = time.time() - seen > 10 * 60
            if gone and not st.get("backup_gone"):
                st["backup_gone"] = True
                broadcast(self.srv, f"⚠️ Резервный сервер Каспера не выходит на связь с {_hm(seen)} — "
                                    "возможно, он разрядился или пропал интернет.")
            elif not gone and st.get("backup_gone"):
                st["backup_gone"] = False
                broadcast(self.srv, "✅ Резервный сервер Каспера снова на связи.", "info")
        ok = internet_ok()
        if not ok and st["internet"]:
            st["net_down_since"] = time.time()
            log.warning("у сервера пропал интернет")
        if ok and not st["internet"]:
            since = st["net_down_since"] or time.time()
            mins = int((time.time() - since) / 60)
            if mins >= 2:
                broadcast(self.srv, f"🌐 У {self.name().lower()}а Каспера не было интернета с {_hm(since)} "
                                    f"до {_hm(time.time())} (около {mins} мин). Возможно, дома пропадал свет или "
                                    "интернет.", "info")
            st["net_down_since"] = None
        st["internet"] = ok

    def status(self):
        st = self.state
        cfg = kcfg.get()
        return {"battery": st["battery"], "plugged": st["plugged"], "internet": st["internet"],
                "role": cfg.get("role") or "primary", "backup_url": cfg.get("backup_url") or "",
                "primary_url": cfg.get("primary_url") or "", "sync_last": cfg.get("sync_last") or 0,
                "sync_ok": cfg.get("sync_ok", True), "termux_api": shutil.which("termux-battery-status") is not None}

    def run(self):
        time.sleep(20)
        while True:
            try:
                self.tick()
            except Exception:
                log.exception("монитор")
            time.sleep(60)


# ================================================================== копия данных
def export_state(store):
    """Всё нужное резервному серверу: настройки, ключ и база (в base64)."""
    fd, tmp = tempfile.mkstemp(suffix=".db", dir=kcfg.DATA)
    os.close(fd)
    try:
        dst = sqlite3.connect(tmp)
        with store.lock:
            store.db.backup(dst)
        dst.close()
        with open(tmp, "rb") as f:
            db = base64.b64encode(f.read()).decode()
    finally:
        os.remove(tmp)
    cfg = {k: v for k, v in kcfg.get().items() if k not in KEEP_LOCAL and k not in ("backup_url",)}
    return {"ok": True, "config": cfg, "key": kcfg.key(), "db": db, "ts": time.time()}


def import_state(store, data):
    """На резервном: заменить свои данные данными основного (свои адреса и роль сохраняем)."""
    raw = base64.b64decode(data["db"])
    fd, tmp = tempfile.mkstemp(suffix=".db", dir=kcfg.DATA)
    with os.fdopen(fd, "wb") as f:
        f.write(raw)
    try:
        src = sqlite3.connect(tmp)
        with store.lock:
            src.backup(store.db)
        src.close()
    finally:
        os.remove(tmp)
    mine = kcfg.get()
    cfg = dict(data["config"])
    for k in KEEP_LOCAL:
        if k in mine:
            cfg[k] = mine[k]
    cfg["sync_last"] = time.time()
    cfg["sync_ok"] = True
    kcfg.save(cfg)
    if data.get("key") and data["key"] != kcfg.key():
        with open(kcfg.KEY_PATH, "w") as f:
            f.write(data["key"])
        os.chmod(kcfg.KEY_PATH, 0o600)


def local_changes(store, since):
    """Что записали на резервном, пока основной был недоступен."""
    notes = store._q("SELECT ts, text, device FROM notes WHERE ts>?", (since,))[0]
    rem = store._q("SELECT created, due, text, device, cancelled FROM reminders WHERE created>?", (since,))[0]
    return {"notes": [list(r) for r in notes], "reminders": [list(r) for r in rem]}


def merge_changes(store, ch):
    """На основном: принять записи, сделанные на резервном (без повторов)."""
    n = 0
    for ts, text, device in ch.get("notes", []):
        if not store._q("SELECT 1 FROM notes WHERE ts=? AND text=?", (ts, text))[0]:
            store._q("INSERT INTO notes(ts,text,device) VALUES(?,?,?)", (ts, text, device), True)
            n += 1
    for created, due, text, device, cancelled in ch.get("reminders", []):
        if not store._q("SELECT 1 FROM reminders WHERE created=? AND text=?", (created, text))[0]:
            store._q("INSERT INTO reminders(created,due,text,device,cancelled) VALUES(?,?,?,?,?)",
                     (created, due, text, device, cancelled), True)
            n += 1
    return n


class Sync:
    """Работает только на резервном сервере."""

    def __init__(self, srv):
        self.srv = srv
        self.primary_down_since = None
        self.served_alone = False

    def _req(self, path, body=None, timeout=30):
        cfg = kcfg.get()
        url = cfg["primary_url"].rstrip("/") + path
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
        req.add_header("X-Kasper-Key", kcfg.key())
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def once(self):
        cfg = kcfg.get()
        if cfg.get("role") != "backup" or not cfg.get("primary_url"):
            return
        store = self.srv.store
        try:
            self._req("/api/sync/register", {"port": int(cfg.get("port", 8765))}, timeout=10)
        except Exception as e:
            if self.primary_down_since is None:
                self.primary_down_since = time.time()
                log.warning("основной сервер недоступен: %s", e)
            c = dict(kcfg.get())
            c["sync_ok"] = False
            kcfg.save(c)
            return
        if self.primary_down_since:
            since = cfg.get("sync_last") or self.primary_down_since
            ch = local_changes(store, since)
            if ch["notes"] or ch["reminders"]:
                try:
                    r = self._req("/api/sync/merge", ch)
                    log.info("передал основному %s записей, сделанных без него", r.get("added"))
                except Exception:
                    log.exception("передача записей основному")
                    return
            mins = int((time.time() - self.primary_down_since) / 60)
            if mins >= 2:
                broadcast(self.srv, f"✅ Основной сервер Каспера снова на связи (не отвечал около {mins} мин). "
                                    "Устройства вернутся к нему сами.", "info")
            self.primary_down_since = None
        data = self._req("/api/sync/export", timeout=60)
        import_state(store, data)

    def run(self):
        time.sleep(15)
        while True:
            try:
                self.once()
            except Exception:
                log.exception("синхронизация с основным")
            time.sleep(SYNC_EVERY)


def make_backup_of(primary, srv):
    """Начать подключение к основному: возвращает код, который надо подтвердить на основном."""
    primary = primary.strip().rstrip("/")
    if "://" not in primary:
        primary = "http://" + primary
    if primary.count(":") < 2:
        primary += ":8765"
    req = urllib.request.Request(primary + "/api/pair/start", data=json.dumps({"name": "Резервный сервер"}).encode(),
                                 method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        code = json.loads(r.read().decode())["code"]

    def wait():
        for _ in range(150):
            time.sleep(2)
            try:
                with urllib.request.urlopen(primary + "/api/pair/poll?code=" + code, timeout=10) as r:
                    j = json.loads(r.read().decode())
            except Exception:
                continue
            if j.get("status") == "approved" and j.get("key"):
                with open(kcfg.KEY_PATH, "w") as f:
                    f.write(j["key"])
                os.chmod(kcfg.KEY_PATH, 0o600)
                c = dict(kcfg.get())
                c.update(role="backup", primary_url=primary)
                kcfg.save(c)
                log.info("этот сервер теперь резервный для %s", primary)
                try:
                    Sync(srv).once()
                except Exception:
                    log.exception("первая синхронизация")
                return
            if j.get("status") == "expired":
                return
    threading.Thread(target=wait, daemon=True).start()
    return code
