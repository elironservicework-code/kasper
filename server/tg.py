# -*- coding: utf-8 -*-
"""Прямое подключение к своему Telegram (по желанию).

Нужно для групп с выключенным звуком: из них не приходят уведомления, а Каспер
всё равно сможет прочитать последние сообщения (например, группа «Житомир повестки»).

Вход делается ТОЛЬКО на странице сервера, самим пользователем:
  api_id и api_hash (берутся на my.telegram.org) → номер телефона → код из Телеграма
  → облачный пароль, если он включён. В чат с Каспером и в голос ничего этого не говорится.
Сессия хранится в data/telegram.session на телефоне-сервере. «Выйти» на странице удаляет её.

Нужна библиотека Telethon (update.sh ставит её сам: pip install telethon).
"""
import asyncio
import logging
import os
import threading
import time

import config as kcfg
import msgs

log = logging.getLogger("kasper.tg")

try:
    from telethon import TelegramClient
    from telethon.errors import SessionPasswordNeededError
    HAVE = True
except Exception:          # библиотека ещё не установлена
    TelegramClient = None
    SessionPasswordNeededError = Exception
    HAVE = False

SESSION = os.path.join(kcfg.DATA, "telegram")


class TG:
    def __init__(self):
        self.loop = None
        self.client = None
        self.phone = ""
        self.hash = ""
        self.need_password = False
        self.authorized = False
        self.me = ""
        self.dialogs = {}       # название в нижнем регистре -> entity
        self.dialogs_ts = 0
        self.fetched = {}       # название -> когда последний раз читали
        self.lock = threading.Lock()

    # --------------------------------------------------------- служебное
    def _run(self, coro, timeout=60):
        if self.loop is None:
            self.loop = asyncio.new_event_loop()
            threading.Thread(target=self.loop.run_forever, daemon=True).start()
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def _client(self, cfg):
        if not HAVE:
            raise RuntimeError("не установлена библиотека Telethon — нажмите «Обновить сервер»")
        api_id, api_hash = str(cfg.get("tg_api_id") or "").strip(), str(cfg.get("tg_api_hash") or "").strip()
        if not api_id.isdigit() or len(api_hash) < 20:
            raise RuntimeError("не указаны api_id и api_hash")
        if self.client is None:
            async def mk():
                c = TelegramClient(SESSION, int(api_id), api_hash, device_model="Kasper", app_version="1.0",
                                   system_version="Termux")
                await c.connect()
                return c
            self.client = self._run(mk())
        return self.client

    def start(self, cfg):
        """При запуске сервера: если сессия уже есть — подключаемся."""
        if not HAVE or not os.path.exists(SESSION + ".session"):
            return
        try:
            c = self._client(cfg)
            self.authorized = self._run(c.is_user_authorized())
            if self.authorized:
                me = self._run(c.get_me())
                self.me = (me.first_name or "") + (" @" + me.username if me.username else "")
        except Exception as e:
            log.warning("tg start: %s", e)

    def ready(self):
        return HAVE and self.authorized and self.client is not None

    def status(self, cfg):
        return {"lib": HAVE, "authorized": bool(self.ready()), "me": self.me,
                "need_password": self.need_password, "code_sent": bool(self.hash),
                "has_keys": bool(cfg.get("tg_api_id") and cfg.get("tg_api_hash"))}

    # --------------------------------------------------------- вход
    def send_code(self, cfg, phone):
        c = self._client(cfg)
        self.phone = phone.strip().replace(" ", "")
        r = self._run(c.send_code_request(self.phone))
        self.hash = r.phone_code_hash
        self.need_password = False
        return {"ok": True}

    def sign_in(self, cfg, code="", password=""):
        c = self._client(cfg)
        try:
            if password:
                self._run(c.sign_in(password=password))
            else:
                self._run(c.sign_in(phone=self.phone, code=code.strip(), phone_code_hash=self.hash))
        except SessionPasswordNeededError:
            self.need_password = True
            return {"ok": False, "need_password": True}
        self.authorized = self._run(c.is_user_authorized())
        if self.authorized:
            self.hash, self.need_password = "", False
            me = self._run(c.get_me())
            self.me = (me.first_name or "") + (" @" + me.username if me.username else "")
        return {"ok": self.authorized}

    def logout(self):
        try:
            if self.client is not None:
                self._run(self.client.log_out(), 30)
        except Exception:
            pass
        self.client, self.authorized, self.me, self.hash = None, False, "", ""
        for ext in (".session", ".session-journal"):
            try:
                os.remove(SESSION + ext)
            except OSError:
                pass

    # --------------------------------------------------------- чтение и отправка
    def _dialogs(self):
        if time.time() - self.dialogs_ts < 600 and self.dialogs:
            return self.dialogs

        async def load():
            d = {}
            async for x in self.client.iter_dialogs(limit=300):
                if x.name:
                    # 4-е поле: канал (посты + комментарии под ними), а не обычная группа
                    d[x.name.lower()] = (x.name, x.entity, bool(x.is_group or x.is_channel),
                                         bool(x.is_channel and not x.is_group))
            return d
        self.dialogs = self._run(load())
        self.dialogs_ts = time.time()
        return self.dialogs

    def find(self, name):
        name = name.lower().strip()
        d = self._dialogs()
        if name in d:
            return d[name]
        words = [msgs._stem(w) for w in name.split() if len(w) > 1]
        best, score = None, 0
        for k, v in d.items():
            s = sum(1 for w in words if w in k)
            if s > score:
                best, score = v, s
        return best if best and score >= max(1, (len(words) + 1) // 2) else None

    def fetch_group(self, name, hours=3):
        """Дочитать последние сообщения группы в общую базу сообщений (не чаще раза в минуту)."""
        if not self.ready():
            return 0
        key = name.lower()
        if time.time() - self.fetched.get(key, 0) < 60:
            return 0
        with self.lock:
            found = self.find(name)
            if not found:
                return 0
            title, ent, grp, bcast = found
            since = time.time() - hours * 3600

            def who_of(m):
                s = m.sender
                who = ""
                if s is not None:
                    who = " ".join(x for x in (getattr(s, "first_name", "") or getattr(s, "title", ""),
                                               getattr(s, "last_name", "") or "") if x)
                return who or (getattr(m, "post_author", None) or "")

            async def read():
                out = []
                async for m in self.client.iter_messages(ent, limit=500):
                    ts = m.date.timestamp()
                    if ts < since:
                        break
                    if not m.message:
                        continue
                    out.append({"pkg": "telegram", "chat": title, "sender": who_of(m),
                                "text": m.message, "ts": ts, "group": grp, "src": "tg"})
                # Комментарии к постам канала. Часто вся информация именно там — под последним постом,
                # а сам пост может быть старым. Берём несколько последних постов с комментариями
                # и читаем свежие комментарии (за то же время).
                if bcast:
                    posts = 0
                    async for post in self.client.iter_messages(ent, limit=10):
                        r = getattr(post, "replies", None)
                        if not r or not getattr(r, "comments", False) or not getattr(r, "replies", 0):
                            continue
                        try:
                            async for c in self.client.iter_messages(ent, reply_to=post.id, limit=1000):
                                ts = c.date.timestamp()
                                if ts < since:
                                    break
                                if not c.message:
                                    continue
                                out.append({"pkg": "telegram", "chat": title, "sender": who_of(c),
                                            "text": c.message, "ts": ts, "group": True, "src": "tg"})
                        except Exception as e:      # нет доступа к обсуждению и т.п.
                            log.warning("tg comments: %s", e)
                        posts += 1
                        if posts >= 3:
                            break
                return out
            items = self._run(read(), 90)
            self.fetched[key] = time.time()
        cfg = dict(kcfg.get())
        cfg["msg_on"] = True       # группы из Телеграма сохраняем, даже если уведомления с телефона выключены
        return msgs.add("tg", items, cfg)

    def send(self, chat, text):
        found = self.find(chat)
        if not found:
            raise RuntimeError("чат не найден")
        self._run(self.client.send_message(found[1], text))

    def loop_watch(self, get_cfg):
        """Фоном раз в 2 минуты дочитываем группы «обстановки»."""
        while True:
            time.sleep(120)
            try:
                cfg = get_cfg()
                if self.ready():
                    for g in cfg.get("watch_groups") or []:
                        self.fetch_group(g, float(cfg.get("watch_hours") or 3))
                msgs.purge(cfg)
            except Exception as e:
                log.warning("tg watch: %s", e)
