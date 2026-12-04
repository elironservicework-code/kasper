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
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from urllib.parse import parse_qs, urlparse

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

from brain import Brain          # noqa: E402
from storage import Storage      # noqa: E402
import config as kcfg            # noqa: E402

VERSION = "0.2.0"
ALLOWED_NETS = [ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "::1/128", "100.64.0.0/10", "fd7a:115c:a1e0::/48")]
MAX_BODY = 16 * 1024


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
        g = self._guard(need_key=not urlparse(self.path).path in ("/", "/index.html"))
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
                                    "llm_error": self.server.brain.llm.last_error})
        if u.path == "/api/reminders/due":
            device = (qs.get("device", ["unknown"])[0])[:40]
            return self._send(200, {"items": self.server.brain.due_reminders(device)})
        if u.path == "/api/notes":
            rows = self.server.store.last_notes(20)
            return self._send(200, {"items": [{"id": i, "ts": ts, "text": t} for i, ts, t in rows]})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        g = self._guard()
        if not g:
            return
        u, _ = g
        body = self._json_body()
        device = str(body.get("device") or "unknown")[:40]
        if u.path == "/api/ask":
            text = str(body.get("text") or "")[:1000]
            try:
                res = self.server.brain.handle(text, device)
            except Exception:
                logging.getLogger("kasper").exception("ошибка обработки")
                res = {"say": "Что-то пошло не так. Попробуй ещё раз.", "intent": "error",
                       "expect_reply": False, "action": None}
            return self._send(200, res)
        if u.path == "/api/config":
            cfg = dict(kcfg.get())
            changed = []
            for name in ("gemini_api_key", "city"):
                if name in body:
                    cfg[name] = str(body[name]).strip()[:200]
                    changed.append(name)
            if changed:
                kcfg.save(cfg)
            return self._send(200, {"ok": True, "changed": changed})
        if u.path == "/api/llm_test":
            from services import LLMBusy
            brain = self.server.brain
            brain.llm.cool_until = 0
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
    logging.getLogger("kasper").info("Каспер %s запущен на порту %s", VERSION, cfg.get("port"))
    srv.serve_forever()


if __name__ == "__main__":
    main()
