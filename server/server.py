#!/usr/bin/env python3
"""Каспер — сервер-мозг. Работает на телефоне-сервере в Termux.

Доступ: только из закрытой сети Tailscale (адреса 100.x) и только с ключом.
Голос не хранится: сюда приходит уже распознанный текст.
"""
import hmac
import ipaddress
import json
import logging
import os
import subprocess
import secrets
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from urllib.parse import parse_qs, urlparse

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

from brain import Brain          # noqa: E402
from storage import Storage      # noqa: E402
import config as kcfg            # noqa: E402
from rutext import normalize     # noqa: E402
import lang_uk                   # noqa: E402
import devices                   # noqa: E402

VERSION = "0.7.0"
ALLOWED_NETS = [ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "::1/128", "100.64.0.0/10", "fd7a:115c:a1e0::/48")]
MAX_BODY = 16 * 1024
NO_KEY_GET = ("/", "/index.html", "/api/pair/poll")
NO_KEY_POST = ("/api/pair/start",)
PAIR_TTL = 300


class Handler(BaseHTTPRequestHandler):
    server_version = "Kasper/" + VERSION

    def log_message(self, *a):   # не пишем запросы в журнал (приватность)
        pass

    # --- проверки ---
    def _allowed_ip(self):
        try:
            addr = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            return False
        if addr.version == 6 and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        if any(addr in n for n in ALLOWED_NETS):
            return True
        return bool(kcfg.get().get("allow_lan")) and addr.is_private

    def _key_ok(self, qs):
        given = self.headers.get("X-Kasper-Key") or qs.get("k", [""])[0]
        return hmac.compare_digest(given.encode(), kcfg.key().encode())

    def _send(self, code, obj=None, body=None, ctype="application/json; charset=utf-8"):
        data = body if body is not None else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > MAX_BODY:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def _guard(self, need_key=True):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        if not self._allowed_ip():
            self._send(403, {"error": "Доступ только через Tailscale"})
            return None
        if need_key and not self._key_ok(qs):
            self._send(401, {"error": "Неверный ключ"})
            return None
        return u, qs

    # --- маршруты ---
    def do_GET(self):
        g = self._guard(need_key=urlparse(self.path).path not in NO_KEY_GET)
        if not g:
            return
        u, qs = g
        if u.path in ("/", "/index.html"):
            with open(os.path.join(BASE, "page.html"), "rb") as f:
                return self._send(200, body=f.read(), ctype="text/html; charset=utf-8")
        if u.path == "/api/health":
            cfg = kcfg.get()
            return self._send(200, {"ok": True, "name": "Каспер", "version": VERSION,
                                    "llm": bool(cfg.get("gemini_api_key")), "city": cfg.get("city"),
                                    "roapp": bool(cfg.get("roapp_api_key")),
                                    "friends": self.server.brain.crm_fs.configured(),
                                    "llm_error": self.server.brain.llm.last_error})
        if u.path == "/api/reminders/due":
            device = (qs.get("device", ["unknown"])[0])[:40]
            self.server.known[device] = time.time()
            items = self.server.brain.due_reminders(device)
            for it in items:
                it["lang"] = "uk" if lang_uk.looks_ukrainian(it.get("text")) else "ru"
                if it["lang"] == "uk":
                    it["say"] = lang_uk.to_uk(it["say"])
            return self._send(200, {"items": items})
        if u.path == "/api/inbox":
            # компьютер забирает команды, которые ему передали с телефона
            device = (qs.get("device", ["unknown"])[0])[:40]
            seen = self.server.seen.setdefault(device, [0, 0])
            seen[0] = time.time()
            self.server.known[device] = time.time()
            items = self.server.inbox.pop(device, [])
            return self._send(200, {"items": items})
        if u.path == "/api/pair/poll":
            code = qs.get("code", [""])[0]
            p = self.server.pairs.get(code)
            if not p or time.time() - p["ts"] > PAIR_TTL:
                self.server.pairs.pop(code, None)
                return self._send(200, {"status": "expired"})
            if p["approved"]:
                self.server.pairs.pop(code, None)
                return self._send(200, {"status": "approved", "key": kcfg.key()})
            return self._send(200, {"status": "pending"})
        if u.path == "/api/notes":
            rows = self.server.store.last_notes(20)
            return self._send(200, {"items": [{"id": i, "ts": ts, "text": t} for i, ts, t in rows]})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        g = self._guard(need_key=urlparse(self.path).path not in NO_KEY_POST)
        if not g:
            return
        u, _ = g
        body = self._json_body()
        device = str(body.get("device") or "unknown")[:40]
        if u.path == "/api/ask":
            text = str(body.get("text") or "")[:1000]
            lang = "uk" if body.get("lang") == "uk" else "ru"
            # Если «Каспер» одновременно услышали несколько устройств — отвечает только одно.
            # Если в фразе названо устройство («…на домашнем ноутбуке») — отвечает и выполняет оно.
            cfg = kcfg.get()
            known = self.server.known
            target, ttext = devices.find_target(text, cfg)
            if target == device or target not in known:
                target = target if target == device else None
            norm = normalize(text).replace("каспер", "").strip()
            now = time.time()
            known[device] = now
            recent = self.server.recent
            for k in [k for k, v in recent.items() if now - v[1] > 10]:
                recent.pop(k, None)
            prev = recent.get(norm)
            silent = {"say": "", "intent": "duplicate", "silent": True, "expect_reply": False, "action": None}
            if target and target != device:
                if prev and prev[0] == target and now - prev[1] < 6:
                    return self._send(200, silent)
                recent[norm] = (device, now)
                if now - known.get(target, 0) < 40:
                    # названное устройство на связи — даём ему шанс ответить самому
                    for _ in range(8):
                        time.sleep(0.2)
                        p = recent.get(norm)
                        if p and p[0] == target:
                            return self._send(200, silent)
            elif target == device:
                recent[norm] = (device, now)
            else:
                if norm and prev and prev[0] != device and now - prev[1] < 4:
                    return self._send(200, silent)
                recent[norm] = (device, now)
            if device.startswith("pc"):
                self.server.seen.setdefault(device, [0, 0])[1] = now
            brain = self.server.brain
            try:
                if target and target != device and target.startswith("pc"):
                    # компьютер сам разберёт команду (окна, вкладки, папки) и ответит своим голосом
                    self.server.inbox.setdefault(target, []).append({"type": "steps", "steps": [ttext]})
                    res = {"say": f"Передал на «{devices.name_of(target, cfg)}».", "intent": "routed",
                           "expect_reply": False, "action": None}
                elif target and target != device:
                    # выполняем от имени названного устройства, ответ говорит то, что услышало
                    before = brain.pending.get(target)
                    res = brain.handle(ttext, target, lang)
                    after = brain.pending.get(target)
                    if after is not None and after is not before:
                        brain.pending[device] = brain.pending.pop(target)
                    a = res.get("action")
                    if a and a.get("type") != "lang":
                        self.server.inbox.setdefault(target, []).append(a)
                        res["action"] = None
                    res["say"] = f"{devices.name_of(target, cfg)}: {res.get('say', '')}"
                else:
                    res = brain.handle(ttext if target else text, device, lang)
            except Exception:
                logging.getLogger("kasper").exception("ошибка обработки")
                res = {"say": "Что-то пошло не так. Попробуй ещё раз.", "intent": "error",
                       "expect_reply": False, "action": None}
            out_lang = res.get("lang") or lang
            if out_lang == "uk" and not res.get("raw"):
                res["say"] = lang_uk.to_uk(res["say"])
            res["lang"] = out_lang
            res.pop("raw", None)
            return self._send(200, res)
        if u.path == "/api/pair/start":
            pairs = self.server.pairs
            for c in [c for c, p in pairs.items() if time.time() - p["ts"] > PAIR_TTL]:
                pairs.pop(c, None)
            if len(pairs) >= 5:
                return self._send(429, {"error": "Слишком много запросов"})
            code = f"{secrets.randbelow(10 ** 6):06d}"
            pairs[code] = {"ts": time.time(), "approved": False,
                           "name": str(body.get("name") or "компьютер")[:40]}
            return self._send(200, {"code": code})
        if u.path == "/api/pair/approve":
            code = str(body.get("code") or "").strip()
            p = self.server.pairs.get(code)
            if not p or time.time() - p["ts"] > PAIR_TTL:
                return self._send(200, {"ok": False, "error": "Код не найден или устарел"})
            p["approved"] = True
            logging.getLogger("kasper").info("подключено устройство %s", p["name"])
            return self._send(200, {"ok": True, "name": p["name"]})
        if u.path == "/api/config":
            cfg = dict(kcfg.get())
            changed = []
            for name in ("gemini_api_key", "city", "roapp_api_key", "fs_url", "fs_email", "fs_password"):
                if name in body:
                    cfg[name] = str(body[name]).strip()[:200]
                    changed.append(name)
            if changed:
                kcfg.save(cfg)
            return self._send(200, {"ok": True, "changed": changed})
        if u.path == "/api/crm_test":
            ro = self.server.brain.crm_ro
            if not ro.configured():
                return self._send(200, {"ok": False, "error": "ключ RO App не введён"})
            try:
                sts = ro.statuses()
                orders = ro.orders(sort="-modified_at")
                sample = orders[0] if orders else {}
                return self._send(200, {"ok": True, "statuses": [s["name"] for s in sts][:15],
                                        "sample": ro.describe(sample) if sample else "заказов нет",
                                        "fields": sorted(sample.keys())[:40] if isinstance(sample, dict) else []})
            except Exception as e:
                return self._send(200, {"ok": False, "error": str(e)[:200]})
        if u.path == "/api/fs_test":
            fs = self.server.brain.crm_fs
            if not fs.configured():
                return self._send(200, {"ok": False, "error": "не введены адрес, email или пароль Friends Service"})
            try:
                fs.login()
                me = fs._req("GET", "/auth/me")
                r = fs._req("GET", "/orders", {"pageSize": 1, "sort": "updatedAt", "dir": "desc"})
                items = r.get("items") or []
                return self._send(200, {"ok": True, "user": me.get("fullName") or (me.get("user") or {}).get("fullName"),
                                        "role": me.get("role") or (me.get("user") or {}).get("role"),
                                        "total": r.get("total"),
                                        "sample": fs.describe(items[0]) if items else "заказов нет"})
            except Exception as e:
                return self._send(200, {"ok": False, "error": str(e)[:200]})
        if u.path == "/api/update":
            # обновление сервера с GitHub: ответ уходит сразу, через несколько секунд сервер перезапустится
            sh = os.path.join(BASE, "update.sh")
            if not os.path.exists(sh):
                return self._send(200, {"ok": False, "error": "нет файла update.sh"})
            try:
                out = open(os.path.join(kcfg.DATA, "update.out"), "w", encoding="utf-8")
                subprocess.Popen(["bash", sh], stdout=out, stderr=out, stdin=subprocess.DEVNULL,
                                 start_new_session=True, cwd=BASE)
            except Exception as e:
                return self._send(200, {"ok": False, "error": str(e)[:200]})
            logging.getLogger("kasper").info("обновление сервера запущено")
            return self._send(200, {"ok": True, "version": VERSION})
        if u.path == "/api/llm_test":
            from services import LLMBusy
            brain = self.server.brain
            brain.llm.cool_until = 0
            brain.llm.model_cool = {}
            try:
                answer = brain.llm.ask(kcfg.get(), [], "Скажи одной короткой фразой, что ты на связи.")
                return self._send(200, {"ok": True, "say": answer})
            except LLMBusy:
                return self._send(200, {"ok": False, "error": brain.llm.last_error or "нет ключа"})
        if u.path == "/api/reminders/ack":
            ids = [i for i in body.get("ids", []) if isinstance(i, int)][:50]
            self.server.store.ack(device, ids)
            return self._send(200, {"ok": True})
        self._send(404, {"error": "not found"})


def main():
    os.makedirs(kcfg.DATA, exist_ok=True)
    h = RotatingFileHandler(os.path.join(kcfg.DATA, "kasper.log"), maxBytes=500_000, backupCount=1,
                            encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[h],
                        format="%(asctime)s %(levelname)s %(message)s")
    cfg = kcfg.get()
    kcfg.key()
    store = Storage(os.path.join(kcfg.DATA, "kasper.db"))
    srv = ThreadingHTTPServer(("0.0.0.0", int(cfg.get("port", 8765))), Handler)
    srv.daemon_threads = True
    srv.store = store
    srv.brain = Brain(store, kcfg.get)
    srv.pairs = {}
    srv.recent = {}
    srv.known = {}    # устройство -> когда последний раз выходило на связь
    srv.brain.known = srv.known
    srv.brain.push = lambda d, a: srv.inbox.setdefault(d, []).append(a)
    srv.inbox = {}    # устройство -> команды для него
    srv.seen = {}     # компьютер -> [когда последний раз спрашивал входящие, когда говорили с ним]

    def send_to_pc(action):
        now = time.time()
        online = [d for d, (poll, _) in srv.seen.items() if d.startswith("pc") and now - poll < 30]
        if not online:
            return 0
        if action.get("cmd") != "lock" and len(online) > 1:
            online = [max(online, key=lambda d: srv.seen[d][1])]   # тот, с которым говорили последним
        for d in online:
            srv.inbox.setdefault(d, []).append(action)
        return len(online)

    srv.brain.send_to_pc = send_to_pc
    logging.getLogger("kasper").info("Каспер %s запущен на порту %s", VERSION, cfg.get("port"))
    srv.serve_forever()


if __name__ == "__main__":
    main()
#!/usr/bin/env python3
"""Каспер — сервер-мозг. Работает на телефоне-сервере в Termux.

Доступ: только из закрытой сети Tailscale (адреса 100.x) и только с ключом.
Голос не хранится: сюда приходит уже распознанный текст.
"""
import hmac
import ipaddress
import json
import logging
import os
import secrets
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from urllib.parse import parse_qs, urlparse

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

from brain import Brain          # noqa: E402
from storage import Storage      # noqa: E402
import config as kcfg            # noqa: E402
from rutext import normalize     # noqa: E402
import lang_uk                   # noqa: E402
import devices                   # noqa: E402

VERSION = "0.6.0"
ALLOWED_NETS = [ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "::1/128", "100.64.0.0/10", "fd7a:115c:a1e0::/48")]
MAX_BODY = 16 * 1024
NO_KEY_GET = ("/", "/index.html", "/api/pair/poll")
NO_KEY_POST = ("/api/pair/start",)
PAIR_TTL = 300


class Handler(BaseHTTPRequestHandler):
    server_version = "Kasper/" + VERSION

    def log_message(self, *a):   # не пишем запросы в журнал (приватность)
        pass

    # --- проверки ---
    def _allowed_ip(self):
        try:
            addr = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            return False
        if addr.version == 6 and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        if any(addr in n for n in ALLOWED_NETS):
            return True
        return bool(kcfg.get().get("allow_lan")) and addr.is_private

    def _key_ok(self, qs):
        given = self.headers.get("X-Kasper-Key") or qs.get("k", [""])[0]
        return hmac.compare_digest(given.encode(), kcfg.key().encode())

    def _send(self, code, obj=None, body=None, ctype="application/json; charset=utf-8"):
        data = body if body is not None else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > MAX_BODY:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def _guard(self, need_key=True):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        if not self._allowed_ip():
            self._send(403, {"error": "Доступ только через Tailscale"})
            return None
        if need_key and not self._key_ok(qs):
            self._send(401, {"error": "Неверный ключ"})
            return None
        return u, qs

    # --- маршруты ---
    def do_GET(self):
        g = self._guard(need_key=urlparse(self.path).path not in NO_KEY_GET)
        if not g:
            return
        u, qs = g
        if u.path in ("/", "/index.html"):
            with open(os.path.join(BASE, "page.html"), "rb") as f:
                return self._send(200, body=f.read(), ctype="text/html; charset=utf-8")
        if u.path == "/api/health":
            cfg = kcfg.get()
            return self._send(200, {"ok": True, "name": "Каспер", "version": VERSION,
                                    "llm": bool(cfg.get("gemini_api_key")), "city": cfg.get("city"),
                                    "roapp": bool(cfg.get("roapp_api_key")),
                                    "friends": self.server.brain.crm_fs.configured(),
                                    "llm_error": self.server.brain.llm.last_error})
        if u.path == "/api/reminders/due":
            device = (qs.get("device", ["unknown"])[0])[:40]
            self.server.known[device] = time.time()
            items = self.server.brain.due_reminders(device)
            for it in items:
                it["lang"] = "uk" if lang_uk.looks_ukrainian(it.get("text")) else "ru"
                if it["lang"] == "uk":
                    it["say"] = lang_uk.to_uk(it["say"])
            return self._send(200, {"items": items})
        if u.path == "/api/inbox":
            # компьютер забирает команды, которые ему передали с телефона
            device = (qs.get("device", ["unknown"])[0])[:40]
            seen = self.server.seen.setdefault(device, [0, 0])
            seen[0] = time.time()
            self.server.known[device] = time.time()
            items = self.server.inbox.pop(device, [])
            return self._send(200, {"items": items})
        if u.path == "/api/pair/poll":
            code = qs.get("code", [""])[0]
            p = self.server.pairs.get(code)
            if not p or time.time() - p["ts"] > PAIR_TTL:
                self.server.pairs.pop(code, None)
                return self._send(200, {"status": "expired"})
            if p["approved"]:
                self.server.pairs.pop(code, None)
                return self._send(200, {"status": "approved", "key": kcfg.key()})
            return self._send(200, {"status": "pending"})
        if u.path == "/api/notes":
            rows = self.server.store.last_notes(20)
            return self._send(200, {"items": [{"id": i, "ts": ts, "text": t} for i, ts, t in rows]})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        g = self._guard(need_key=urlparse(self.path).path not in NO_KEY_POST)
        if not g:
            return
        u, _ = g
        body = self._json_body()
        device = str(body.get("device") or "unknown")[:40]
        if u.path == "/api/ask":
            text = str(body.get("text") or "")[:1000]
            lang = "uk" if body.get("lang") == "uk" else "ru"
            # Если «Каспер» одновременно услышали несколько устройств — отвечает только одно.
            # Если в фразе названо устройство («…на домашнем ноутбуке») — отвечает и выполняет оно.
            cfg = kcfg.get()
            known = self.server.known
            target, ttext = devices.find_target(text, cfg)
            if target == device or target not in known:
                target = target if target == device else None
            norm = normalize(text).replace("каспер", "").strip()
            now = time.time()
            known[device] = now
            recent = self.server.recent
            for k in [k for k, v in recent.items() if now - v[1] > 10]:
                recent.pop(k, None)
            prev = recent.get(norm)
            silent = {"say": "", "intent": "duplicate", "silent": True, "expect_reply": False, "action": None}
            if target and target != device:
                if prev and prev[0] == target and now - prev[1] < 6:
                    return self._send(200, silent)
                recent[norm] = (device, now)
                if now - known.get(target, 0) < 40:
                    # названное устройство на связи — даём ему шанс ответить самому
                    for _ in range(8):
                        time.sleep(0.2)
                        p = recent.get(norm)
                        if p and p[0] == target:
                            return self._send(200, silent)
            elif target == device:
                recent[norm] = (device, now)
            else:
                if norm and prev and prev[0] != device and now - prev[1] < 4:
                    return self._send(200, silent)
                recent[norm] = (device, now)
            if device.startswith("pc"):
                self.server.seen.setdefault(device, [0, 0])[1] = now
            brain = self.server.brain
            try:
                if target and target != device and target.startswith("pc"):
                    # компьютер сам разберёт команду (окна, вкладки, папки) и ответит своим голосом
                    self.server.inbox.setdefault(target, []).append({"type": "steps", "steps": [ttext]})
                    res = {"say": f"Передал на «{devices.name_of(target, cfg)}».", "intent": "routed",
                           "expect_reply": False, "action": None}
                elif target and target != device:
                    # выполняем от имени названного устройства, ответ говорит то, что услышало
                    before = brain.pending.get(target)
                    res = brain.handle(ttext, target, lang)
                    after = brain.pending.get(target)
                    if after is not None and after is not before:
                        brain.pending[device] = brain.pending.pop(target)
                    a = res.get("action")
                    if a and a.get("type") != "lang":
                        self.server.inbox.setdefault(target, []).append(a)
                        res["action"] = None
                    res["say"] = f"{devices.name_of(target, cfg)}: {res.get('say', '')}"
                else:
                    res = brain.handle(ttext if target else text, device, lang)
            except Exception:
                logging.getLogger("kasper").exception("ошибка обработки")
                res = {"say": "Что-то пошло не так. Попробуй ещё раз.", "intent": "error",
                       "expect_reply": False, "action": None}
            out_lang = res.get("lang") or lang
            if out_lang == "uk" and not res.get("raw"):
                res["say"] = lang_uk.to_uk(res["say"])
            res["lang"] = out_lang
            res.pop("raw", None)
            return self._send(200, res)
        if u.path == "/api/pair/start":
            pairs = self.server.pairs
            for c in [c for c, p in pairs.items() if time.time() - p["ts"] > PAIR_TTL]:
                pairs.pop(c, None)
            if len(pairs) >= 5:
                return self._send(429, {"error": "Слишком много запросов"})
            code = f"{secrets.randbelow(10 ** 6):06d}"
            pairs[code] = {"ts": time.time(), "approved": False,
                           "name": str(body.get("name") or "компьютер")[:40]}
            return self._send(200, {"code": code})
        if u.path == "/api/pair/approve":
            code = str(body.get("code") or "").strip()
            p = self.server.pairs.get(code)
            if not p or time.time() - p["ts"] > PAIR_TTL:
                return self._send(200, {"ok": False, "error": "Код не найден или устарел"})
            p["approved"] = True
            logging.getLogger("kasper").info("подключено устройство %s", p["name"])
            return self._send(200, {"ok": True, "name": p["name"]})
        if u.path == "/api/config":
            cfg = dict(kcfg.get())
            changed = []
            for name in ("gemini_api_key", "city", "roapp_api_key", "fs_url", "fs_email", "fs_password"):
                if name in body:
                    cfg[name] = str(body[name]).strip()[:200]
                    changed.append(name)
            if changed:
                kcfg.save(cfg)
            return self._send(200, {"ok": True, "changed": changed})
        if u.path == "/api/crm_test":
            ro = self.server.brain.crm_ro
            if not ro.configured():
                return self._send(200, {"ok": False, "error": "ключ RO App не введён"})
            try:
                sts = ro.statuses()
                orders = ro.orders(sort="-modified_at")
                sample = orders[0] if orders else {}
                return self._send(200, {"ok": True, "statuses": [s["name"] for s in sts][:15],
                                        "sample": ro.describe(sample) if sample else "заказов нет",
                                        "fields": sorted(sample.keys())[:40] if isinstance(sample, dict) else []})
            except Exception as e:
                return self._send(200, {"ok": False, "error": str(e)[:200]})
        if u.path == "/api/fs_test":
            fs = self.server.brain.crm_fs
            if not fs.configured():
                return self._send(200, {"ok": False, "error": "не введены адрес, email или пароль Friends Service"})
            try:
                fs.login()
                me = fs._req("GET", "/auth/me")
                r = fs._req("GET", "/orders", {"pageSize": 1, "sort": "updatedAt", "dir": "desc"})
                items = r.get("items") or []
                return self._send(200, {"ok": True, "user": me.get("fullName") or (me.get("user") or {}).get("fullName"),
                                        "role": me.get("role") or (me.get("user") or {}).get("role"),
                                        "total": r.get("total"),
                                        "sample": fs.describe(items[0]) if items else "заказов нет"})
            except Exception as e:
                return self._send(200, {"ok": False, "error": str(e)[:200]})
        if u.path == "/api/llm_test":
            from services import LLMBusy
            brain = self.server.brain
            brain.llm.cool_until = 0
            brain.llm.model_cool = {}
            try:
                answer = brain.llm.ask(kcfg.get(), [], "Скажи одной короткой фразой, что ты на связи.")
                return self._send(200, {"ok": True, "say": answer})
            except LLMBusy:
                return self._send(200, {"ok": False, "error": brain.llm.last_error or "нет ключа"})
        if u.path == "/api/reminders/ack":
            ids = [i for i in body.get("ids", []) if isinstance(i, int)][:50]
            self.server.store.ack(device, ids)
            return self._send(200, {"ok": True})
        self._send(404, {"error": "not found"})


def main():
    os.makedirs(kcfg.DATA, exist_ok=True)
    h = RotatingFileHandler(os.path.join(kcfg.DATA, "kasper.log"), maxBytes=500_000, backupCount=1,
                            encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[h],
                        format="%(asctime)s %(levelname)s %(message)s")
    cfg = kcfg.get()
    kcfg.key()
    store = Storage(os.path.join(kcfg.DATA, "kasper.db"))
    srv = ThreadingHTTPServer(("0.0.0.0", int(cfg.get("port", 8765))), Handler)
    srv.daemon_threads = True
    srv.store = store
    srv.brain = Brain(store, kcfg.get)
    srv.pairs = {}
    srv.recent = {}
    srv.known = {}    # устройство -> когда последний раз выходило на связь
    srv.brain.known = srv.known
    srv.brain.push = lambda d, a: srv.inbox.setdefault(d, []).append(a)
    srv.inbox = {}    # устройство -> команды для него
    srv.seen = {}     # компьютер -> [когда последний раз спрашивал входящие, когда говорили с ним]

    def send_to_pc(action):
        now = time.time()
        online = [d for d, (poll, _) in srv.seen.items() if d.startswith("pc") and now - poll < 30]
        if not online:
            return 0
        if action.get("cmd") != "lock" and len(online) > 1:
            online = [max(online, key=lambda d: srv.seen[d][1])]   # тот, с которым говорили последним
        for d in online:
            srv.inbox.setdefault(d, []).append(action)
        return len(online)

    srv.brain.send_to_pc = send_to_pc
    logging.getLogger("kasper").info("Каспер %s запущен на порту %s", VERSION, cfg.get("port"))
    srv.serve_forever()


if __name__ == "__main__":
    main()
