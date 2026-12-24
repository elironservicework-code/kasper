"""Личный секретарь Каспера: профиль, задачи, разбор дня, сводка, даты,
побудка, режимы (дом/работа, один/не один), сценарии, интервью-знакомство.

Состояние лежит в data/secretary.json. Проактивные выходы на связь (вечерний
разбор, утренняя сводка, напоминания о датах, контроль хвостов, побудка)
делает планировщик run(srv): он говорит через cluster.broadcast (на все
устройства) или адресно в srv.inbox конкретного устройства.
"""
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta

import cluster

log = logging.getLogger("kasper")

DATA = os.path.join(os.path.dirname(__file__), "data")
PATH = os.path.join(DATA, "secretary.json")

YES = {"да", "ага", "конечно", "давай", "так", "точно", "верно", "угу", "можно", "хорошо", "ок", "окей"}
NO = {"нет", "не", "не надо", "отмена", "потом", "неа", "ни"}

MONTHS = {"январ": 1, "феврал": 2, "март": 3, "апрел": 4, "мая": 5, "май": 5, "июн": 6, "июл": 7,
          "август": 8, "сентябр": 9, "октябр": 10, "ноябр": 11, "декабр": 12}

DEFAULT = {
    "profile": {"name": "", "dates": [], "pets": [], "jobs": [], "prefs": [], "people": []},
    "tasks": [],
    "recurring": [],
    "wake": {"armed": False, "hh": 7, "mm": 0, "device": "", "loud": True, "alone": True,
             "stage": 0, "fired_date": "", "confirmed": True, "last_push": 0},
    "scenarios": {},
    "mode": {"place": "home", "alone": True, "ssid_map": {}, "greet_device": "", "dev_ssid": {}},
    "flags": {"interviewed": False, "last_evening": "", "last_morning": "", "last_dates": "",
              "await_evening": 0, "greeted_home": ""},
    "evening_at": "21:30",
    "morning_at": "08:00",
}

CURRICULUM = [
    ("Как обращаться",
     "Начинай с моего имени: «Каспер, …». Чтобы я замолчал — скажи «стоп» или «хватит». "
     "Чтобы сменить тему — «смени тему». Я веду разговор живьём, помню, о чём только что речь."),
    ("Вопросы и знания",
     "Спрашивай что угодно — починка, электроника, дом, авто, готовка, здоровье и другое. "
     "Хочешь глубже — скажи «подробнее», проще — «попроще». У меня есть базы по твоим темам, "
     "отвечаю по делу, а не зачитываю справку."),
    ("Задачи",
     "«Каспер, добавь задачу забрать плату у клиента». Спросить список — «мои задачи». "
     "Закрыть — «сделал плату». Я сам напомню про зависшее."),
    ("Напоминания",
     "Разовое — «напомни завтра в девять позвонить маме». Постоянное каждый день — "
     "«напоминай каждый день покормить кота в восемь». Список постоянных — «какие постоянные напоминания». "
     "Убрать — «перестань напоминать про кота»."),
    ("Разбор дня и сводка",
     "Вечером я сам спрошу про итоги дня. Можешь и сам: «итоги дня» и перечислить, что сделал, "
     "что осталось, что на завтра. Утром дам сводку — «что сегодня»."),
    ("Даты и подарки",
     "«Запомни, у девушки день рождения пятого марта». Я напомню заранее, чтобы ты успел с подарком. "
     "Спросить — «ближайшие даты»."),
    ("Животные",
     "«У меня есть кот Барсик» — запомню. Про корм и ветеринара ставь постоянные напоминания."),
    ("Побудка",
     "«Разбуди меня в семь». Я спрошу, один ли ты: один — подниму настырно, не один — тихо и деликатно. "
     "Поднимаю по нарастающей и не отстану, пока не скажешь «я встал»."),
    ("Режим дом и работа",
     "Скажи «я дома» или «я на работе», «я один» или «я не один» — и я подстрою тон: дома свободнее, "
     "на работе сдержанно."),
    ("Сценарии",
     "«Создай сценарий» — назовёшь фразу и шаги, потом одной фразой запущу всю цепочку. "
     "Есть готовый: «пора на работу» — гляну обстановку и помогу собраться."),
    ("Знакомство",
     "Скажи «давай знакомиться» — задам вопросы про тебя: работы, даты, животных, режим. "
     "Так я буду полезнее именно тебе."),
    ("Устройства и прочее",
     "Я умею искать в интернете и открывать сайты по запросу, читать сообщения из мессенджеров, "
     "управлять громкостью и яркостью, будить компьютер. Просто попроси словами."),
]

INTERVIEW = [
    ("name", "Как тебя зовут, как обращаться?"),
    ("jobs", "Где и кем ты работаешь? Если мест несколько — перечисли."),
    ("wake", "Во сколько обычно подъём и во сколько ложишься?"),
    ("dates", "Чьи дни рождения держать в голове? Назови имя и дату — например, «девушка, пятое марта»."),
    ("pets", "Есть домашние животные? Кто и как зовут?"),
    ("prefs", "Что любишь — музыку по утрам, кофе, что-то ещё, что мне стоит знать?"),
]


class Secretary:
    def __init__(self):
        self.lock = threading.Lock()
        self.srv = None
        self.brain = None
        self.s = self._load()

    # ---------- хранилище ----------
    def _load(self):
        try:
            with open(PATH, encoding="utf-8") as f:
                data = json.load(f)
            return self._merge(DEFAULT, data)
        except Exception:
            return json.loads(json.dumps(DEFAULT))

    @staticmethod
    def _merge(base, over):
        out = json.loads(json.dumps(base))
        for k, v in (over or {}).items():
            if isinstance(v, dict) and isinstance(out.get(k), dict):
                out[k] = Secretary._merge(out[k], v)
            else:
                out[k] = v
        return out

    def save(self):
        try:
            os.makedirs(DATA, exist_ok=True)
            tmp = PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.s, f, ensure_ascii=False, indent=1)
            os.replace(tmp, PATH)
        except Exception as e:
            log.warning("secretary save: %s", e)

    def bind(self, brain):
        self.brain = brain

    def _llm(self, cfg):
        try:
            return self.brain._llm_fn(cfg) if self.brain else None
        except Exception:
            return None

    # ---------- задачи ----------
    def _new_id(self):
        return int(time.time() * 1000) % 1000000000

    def add_task(self, text, job=""):
        text = text.strip(" .,!?»«\"'")
        if not text:
            return None
        t = {"id": self._new_id(), "text": text, "status": "open",
             "created": time.time(), "job": job, "nudged": ""}
        self.s["tasks"].append(t)
        self.save()
        return t

    def open_tasks(self):
        return [t for t in self.s["tasks"] if t.get("status") == "open"]

    def close_task(self, text):
        text_n = _norm(text)
        words = {w for w in text_n.split() if len(w) > 2}
        best, score = None, 0
        for t in self.open_tasks():
            tw = set(_norm(t["text"]).split())
            sc = sum(1 for w in words if any(x.startswith(w[:4]) for x in tw))
            if sc > score:
                best, score = t, sc
        if best and score >= 1:
            best["status"] = "done"
            best["done_ts"] = time.time()
            self.save()
            return best
        return None

    # ---------- постоянные (ежедневные) напоминания ----------
    def add_recurring(self, text, hh, mm):
        text = text.strip(" .,!?»«\"'")
        if not text:
            return None
        r = {"id": self._new_id(), "text": text, "hh": int(hh), "mm": int(mm), "last": ""}
        self.s["recurring"].append(r)
        self.save()
        return r

    def remove_recurring(self, text):
        words = {w for w in _norm(text).split() if len(w) > 2}
        for r in list(self.s["recurring"]):
            tw = set(_norm(r["text"]).split())
            if words and sum(1 for w in words if any(x.startswith(w[:4]) for x in tw)) >= 1:
                self.s["recurring"].remove(r)
                self.save()
                return r
        return None

    # ---------- даты ----------
    def add_date(self, who, month, day, kind="день рождения"):
        self.s["profile"]["dates"].append({"who": who.strip(), "month": int(month),
                                            "day": int(day), "kind": kind})
        self.save()

    def upcoming_dates(self, days=30):
        today = datetime.now().date()
        out = []
        for d in self.s["profile"]["dates"]:
            try:
                nxt = _next_date(d["month"], d["day"], today)
                delta = (nxt - today).days
                if 0 <= delta <= days:
                    out.append((delta, d))
            except Exception:
                pass
        out.sort(key=lambda x: x[0])
        return out

    # ---------- режим (дом/работа, один/не один) ----------
    def profile_hint(self):
        p = self.s["profile"]
        bits = []
        if p.get("name"):
            bits.append(f"Пользователя зовут {p['name']}")
        if p.get("jobs"):
            bits.append("работает: " + ", ".join(p["jobs"]))
        pets = [f"{x.get('species','')} {x.get('name','')}".strip() for x in p.get("pets", [])]
        if any(pets):
            bits.append("дома животные: " + ", ".join(x for x in pets if x))
        up = self.upcoming_dates(14)
        if up:
            d = up[0][1]
            when = "сегодня" if up[0][0] == 0 else ("завтра" if up[0][0] == 1 else f"через {up[0][0]} дн.")
            bits.append(f"скоро ({when}) {d['kind']} — {d['who']}")
        opens = self.open_tasks()
        if opens:
            bits.append("открытые задачи: " + "; ".join(x["text"] for x in opens[:5]))
        if not bits:
            return ""
        return ("Что ты знаешь о пользователе (учитывай в разговоре, не зачитывай вслух списком): "
                + "; ".join(bits) + ".")

    def mode_hint(self):
        m = self.s["mode"]
        place = m.get("place", "home")
        alone = m.get("alone", True)
        if place == "work":
            return ("Пользователь сейчас на работе: держись сдержанно и вежливо, без грубости и крепких слов, "
                    "по делу. Рядом могут быть посторонние.")
        base = "Пользователь сейчас дома"
        if alone:
            return (base + " и один: можно свободно, по-дружески, с юмором, при случае и крепкое словцо уместно, "
                    "если по ситуации.")
        return (base + ", но не один: будь дружелюбным, но без грубостей и крепких слов — рядом близкие.")

    def set_mode_by_ssid(self, ssid):
        if not ssid:
            return
        place = self.s["mode"]["ssid_map"].get(ssid)
        if place and place != self.s["mode"]["place"]:
            self.s["mode"]["place"] = place
            self.save()

    def on_network(self, device, ssid):
        """Приложение сообщает текущую Wi-Fi сеть устройства: авто-режим дом/работа + приход домой."""
        if not ssid:
            return
        try:
            m = self.s["mode"]
            dev_ssid = m.setdefault("dev_ssid", {})
            prev = dev_ssid.get(device)
            dev_ssid[device] = ssid
            place = m["ssid_map"].get(ssid)
            changed = False
            if place and place != m.get("place"):
                m["place"] = place
                changed = True
            home = [s for s, p in m["ssid_map"].items() if p == "home"]
            # пришёл домой: сеть сменилась на домашнюю (а раньше была другой)
            if ssid in home and prev is not None and prev not in home:
                today = datetime.now().strftime("%Y-%m-%d")
                if self.s["flags"].get("greeted_home") != today:
                    self.s["flags"]["greeted_home"] = today
                    changed = True
                    gd = m.get("greet_device") or device
                    self._say_to(gd, self._greeting())
            if changed or prev != ssid:
                self.save()
        except Exception as e:
            log.warning("on_network: %s", e)

    def _greeting(self):
        hh = datetime.now().hour
        name = self.s["profile"].get("name")
        hi = ("Доброе утро" if hh < 11 else "Добрый день" if hh < 17 else "Добрый вечер")
        who = f", {name}" if name else ""
        tail = " Включить музыку? Скажи, какую." if self.s["mode"].get("alone", True) else ""
        opens = self.open_tasks()
        plan = f" На сегодня висит: {opens[0]['text']}." if opens else ""
        return f"{hi}{who}, с возвращением.{plan}{tail}"

    # ---------- проактивность ----------
    def _say_to(self, device, text, level="info"):
        if not self.srv:
            return False
        try:
            if device and time.time() - self.srv.known.get(device, 0) < 150:
                self.srv.inbox.setdefault(device, []).append(
                    {"type": "say", "text": text, "ts": time.time()})
                return True
            cluster.broadcast(self.srv, text, level)
            return True
        except Exception as e:
            log.warning("secretary say: %s", e)
            return False

    def _online(self, device):
        return bool(self.srv and device and time.time() - self.srv.known.get(device, 0) < 150)

    # =====================================================================
    #  Планировщик: сам выходит на связь в нужное время
    # =====================================================================
    def run(self, srv):
        self.srv = srv
        while True:
            try:
                self._tick()
            except Exception as e:
                log.warning("secretary tick: %s", e)
            time.sleep(30)

    def _tick(self):
        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        hm = now.strftime("%H:%M")
        f = self.s["flags"]

        # --- побудка (каждые ~30 c, с нарастанием) ---
        self._wake_tick(now, today)

        # --- вечерний разбор ---
        if hm >= self.s.get("evening_at", "21:30") and f.get("last_evening") != today and hm < "23:30":
            f["last_evening"] = today
            f["await_evening"] = time.time() + 45 * 60
            self.save()
            self._say_to("", "Давай разберём день. Скажи: Каспер, итоги дня — и перечисли, "
                             "что сделал, что осталось и что на завтра.")

        # --- утренняя сводка (если не привязана к побудке) ---
        if not self.s["wake"].get("armed") and hm >= self.s.get("morning_at", "08:00") \
                and f.get("last_morning") != today and hm < "12:00":
            f["last_morning"] = today
            self.save()
            txt = self.morning_text()
            if txt:
                self._say_to(self.s["wake"].get("device") or "", "Доброе утро. " + txt)

        # --- напоминания о датах (раз в день) ---
        if f.get("last_dates") != today and hm >= "09:00":
            f["last_dates"] = today
            self.save()
            for delta, d in self.upcoming_dates(7):
                when = "сегодня" if delta == 0 else ("завтра" if delta == 1 else f"через {delta} дн.")
                self._say_to("", f"Напоминаю: {when} {d['kind']} — {d['who']}. Подумай про подарок и внимание.")

        # --- постоянные ежедневные напоминания ---
        for r in self.s.get("recurring", []):
            if f"{int(r['hh']):02d}:{int(r['mm']):02d}" == hm and r.get("last") != today:
                r["last"] = today
                self.save()
                self._say_to(self.s["wake"].get("device") or "", f"Напоминаю: {r['text']}.")

        # --- контроль хвостов: раз в день по застоявшимся задачам ---
        if hm >= "12:00" and hm < "12:05":
            self._nudge_tasks(today)

    def _nudge_tasks(self, today):
        changed = False
        for t in self.open_tasks():
            age = time.time() - t.get("created", time.time())
            if age > 20 * 3600 and t.get("nudged") != today:
                t["nudged"] = today
                changed = True
                self._say_to("", f"Слушай, у тебя висит: {t['text']}. Как оно — сделал или ещё в работе?")
                break
        if changed:
            self.save()

    # ---------- побудка ----------
    def _wake_tick(self, now, today):
        w = self.s["wake"]
        if not w.get("armed"):
            return
        target_hm = f"{int(w['hh']):02d}:{int(w['mm']):02d}"
        hm = now.strftime("%H:%M")
        # начало побудки
        if hm == target_hm and w.get("fired_date") != today:
            w["fired_date"] = today
            w["stage"] = 1
            w["confirmed"] = False
            w["last_push"] = time.time()
            self.save()
            self._wake_push()
            return
        # нарастание, пока не подтвердил «я встал»
        if not w.get("confirmed") and w.get("stage", 0) >= 1 and w.get("fired_date") == today:
            if time.time() - w.get("last_push", 0) >= 90:
                w["stage"] = min(w.get("stage", 1) + 1, 6)
                w["last_push"] = time.time()
                self.save()
                self._wake_push()

    WAKE_PHRASES = [
        "", "Доброе утро. Пора вставать.",
        "Подъём. Вставай, умывайся, ставь кофе.",
        "Ну же, поднимайся — тебе на работу собираться.",
        "Хватит лежать, вставай. День не ждёт.",
        "Серьёзно, вставай. Дойди до кухни и скажи мне, что встал.",
        "Подъём-подъём. Я не отстану, пока не поднимешься.",
    ]

    def _wake_push(self):
        w = self.s["wake"]
        stage = w.get("stage", 1)
        phrase = self.WAKE_PHRASES[min(stage, len(self.WAKE_PHRASES) - 1)]
        if stage == 1:
            txt = self.morning_text()
            if txt:
                phrase = phrase + " " + txt
            self.s["flags"]["last_morning"] = datetime.now().strftime("%Y-%m-%d")
            self.save()
        device = w.get("device") or ""
        loud = w.get("loud", True) and w.get("alone", True)
        # громкость/музыку умеет приложение; пока поднимаем голосом по нарастающей
        action = {"type": "wake", "stage": stage, "loud": loud}
        if self.srv:
            try:
                if self._online(device):
                    self.srv.inbox.setdefault(device, []).append({"type": "say", "text": phrase})
                    self.srv.inbox.setdefault(device, []).append(action)
                else:
                    cluster.broadcast(self.srv, phrase, "warn")
            except Exception as e:
                log.warning("wake push: %s", e)

    def confirm_wake(self):
        w = self.s["wake"]
        was = w.get("armed") and not w.get("confirmed")
        w["confirmed"] = True
        w["stage"] = 0
        self.save()
        return was

    # ---------- утренняя сводка (текст) ----------
    def morning_text(self):
        parts = []
        opens = self.open_tasks()
        if opens:
            items = "; ".join(t["text"] for t in opens[:6])
            parts.append(f"на сегодня по задачам: {items}")
        dates = self.upcoming_dates(7)
        if dates:
            d0 = dates[0][1]
            when = "сегодня" if dates[0][0] == 0 else ("завтра" if dates[0][0] == 1 else f"через {dates[0][0]} дн.")
            parts.append(f"{when} {d0['kind']} — {d0['who']}")
        jobs = self.s["profile"].get("jobs") or []
        if len(jobs) > 1:
            parts.append("у тебя несколько работ — скажи, куда сегодня, и расставим приоритеты")
        if not parts:
            return "Планов пока не записано. Скажи, что на сегодня — я запишу."
        return "Коротко: " + ". ".join(parts) + "."

    # =====================================================================
    #  Голосовые команды (вызывается из brain._secretary)
    # =====================================================================
    def handle(self, brain, t, raw, device, cfg):
        self.brain = brain
        R = brain.R

        # --- подтверждение подъёма ---
        if re.fullmatch(r"(я )?(встал|вста[лаои]|проснулся|проснулась|поднялся|уже встал|всё встал|не сплю)",
                        t):
            if self.confirm_wake():
                return R("О, поднялся. Молодец. Доброе утро, хорошего дня.", "wake_confirmed", raw=True)
            return R("Принял.", "ok")

        # --- режим: дом/работа, один/не один ---
        m = self._mode_cmd(t, R)
        if m:
            return m

        # --- привязать текущую сеть к дому/работе ---
        sn = re.search(r"эта сеть\s*(?:это|—|-|:)?\s*(дом|домашн\w+|работа|рабоч\w+)", t)
        if sn:
            ssid = self.s["mode"].get("dev_ssid", {}).get(device)
            if not ssid:
                return R("Пока не вижу, к какой сети ты подключён. Обнови приложение — оно начнёт "
                         "передавать сеть, и тогда я сам буду переключать режим.", "ssid_none", raw=True)
            place = "home" if sn.group(1).startswith("дом") else "work"
            self.s["mode"]["ssid_map"][ssid] = place
            self.s["mode"]["place"] = place
            self.save()
            return R(f"Запомнил: эта сеть — {'дом' if place == 'home' else 'работа'}. "
                     f"Буду сам переключаться, когда ты в ней.", "ssid_set", raw=True)

        # --- побудка: «разбуди в 7», «разбуди меня в восемь утра» ---
        if re.search(r"\b(разбуди(?:\s+меня)?|подними меня|будильник на)\b", t):
            hm = _parse_hour(t)
            if hm:
                hh, mm = hm
                w = self.s["wake"]
                w.update({"armed": True, "hh": hh, "mm": mm, "device": device, "confirmed": True,
                          "stage": 0, "fired_date": "", "alone": self.s["mode"].get("alone", True),
                          "loud": self.s["mode"].get("alone", True)})
                self.save()
                how = "по полной — музыкой и по всем комнатам" if w["loud"] else "деликатно, тихо и мягко"
                brain._ask_more(device, "sec_wake_alone", None, ttl=40)
                return R(f"Поставил подъём на {hh:02d}:{mm:02d}. Будить буду {how}, и не отстану, "
                         f"пока не скажешь «я встал». Ты сегодня дома один?", "wake_set",
                         expect_reply=True, raw=True)

        # --- постоянные ежедневные напоминания ---
        rc = self._recurring_cmd(t, raw, R)
        if rc:
            return rc

        # --- задачи ---
        tk = self._task_cmd(t, raw, R)
        if tk:
            return tk

        # --- вечерний разбор / итоги дня ---
        ev = self._evening_cmd(t, raw, device, cfg, brain, R)
        if ev:
            return ev

        # --- утренняя сводка ---
        if re.search(r"(сводк|что (у меня )?(сегодня|на сегодня|по плану)|план на день|"
                     r"что по работе на сегодня|с чего начать)", t):
            return R(self.morning_text(), "morning", raw=True)

        # --- даты / дни рождения ---
        dt = self._dates_cmd(t, raw, R)
        if dt:
            return dt

        # --- животные (запомнить питомца) ---
        pt = re.search(r"(?:у меня (?:есть )?|запомни(?:,? что)? (?:у меня )?|это (?:мой|моя) )"
                       r"(кот|кошка|пёс|пес|собака|щенок|котён\w*|котен\w*|хомяк|попугай|рыбк\w*|питомец)"
                       r"(?:[ ,]+(?:зовут|по имени|это)?\s*([A-ЯЁа-яёІЇЄҐіїєґ]+))?", t)
        if pt:
            species = pt.group(1)
            name = (pt.group(2) or "").strip().capitalize()
            self.s["profile"]["pets"].append({"species": species, "name": name})
            self.save()
            who = f"{species} {name}".strip()
            return R(f"Запомнил: {who}. Буду приглядывать — напомню про корм, прививки и ветеринара.",
                     "pet_add", raw=True)

        # --- работы ---
        jb = self._jobs_cmd(t, raw, R)
        if jb:
            return jb

        # --- обучение: как мной пользоваться ---
        if re.search(r"(обучени|научи меня|как (мне )?(тобой |тобою )?пользоват|проведи обучени|"
                     r"чему ты (можешь )?науч|покажи как ты работаешь|инструктаж)", t):
            return self._teach_start(brain, device, R)
        if re.search(r"(что ты умеешь|что ты можешь|твои возможност|список (твоих )?функц|на что ты способен)", t):
            topics = ", ".join(x[0].lower() for x in CURRICULUM[:8])
            return R("Я много чего умею: " + topics + " и другое. Скажи «обучение» — проведу по порядку "
                     "и научу пользоваться, с примерами.", "abilities", raw=True)

        # --- интервью-знакомство ---
        if re.search(r"(давай(те)? знаком|познаком|проинтервью|расскажи что.* обо мне|узнать (меня|обо мне)|"
                     r"задай.* вопрос.* обо мне)", t):
            return self._interview_start(brain, device, R)

        # --- сценарии ---
        sc = self._scenario_cmd(t, raw, device, cfg, brain, R)
        if sc:
            return sc

        # --- встреча дома: назначить устройство ---
        gd = re.search(r"(встречай меня|приветствуй меня|здоровайся со мной).*(на|с)\s+(.+)", t)
        if gd:
            self.s["mode"]["greet_device"] = device  # привяжем к тому, что сейчас под рукой, если не угадали
            self.save()
            return R("Хорошо, буду встречать тебя дома. Устройство на кухне должно быть включено и не спать.",
                     "greet_set", raw=True)

        return None

    # ---------- продолжения диалога (pending sec_*) ----------
    def cont(self, brain, p, t, raw, device, cfg):
        R = brain.R
        kind, data, _ = p
        if kind == "sec_wake_alone":
            not_alone = re.search(r"не один|с девушк|не сам|вдвоём|вдвоем|не\b", t) is not None
            yes_alone = t in YES or re.search(r"\bодин\b|сам\b|одна\b", t) is not None
            if not not_alone and not yes_alone:
                return None   # это не ответ про «один/не один» — пусть обработается как обычная фраза
            alone = yes_alone and not not_alone
            self.s["wake"]["alone"] = alone
            self.s["wake"]["loud"] = alone
            self.s["mode"]["alone"] = alone
            self.save()
            if alone:
                return R("Понял, ты один — подниму по полной, не обижайся.", "wake_mode", raw=True)
            return R("Понял, не один — буду будить тихо и деликатно, только тебя.", "wake_mode", raw=True)
        if kind == "sec_evening":
            if t in NO:
                return R("Хорошо, тогда в другой раз.", "evening_skip")
            return self._evening_apply(raw, cfg, R)
        if kind == "sec_teach":
            return self._teach_step(brain, data, t, device, R)
        if kind == "sec_interview":
            return self._interview_step(brain, data, raw, device, R)
        if kind == "sec_scenario_name":
            name = raw.strip(" .,?!").lower()
            if not name or t in NO:
                return R("Хорошо, не создаю сценарий.", "scenario_cancel")
            brain._ask_more(device, "sec_scenario_steps", name, ttl=120)
            return R(f"Назвал «{name}». Теперь продиктуй шаги по порядку, через «потом» или «затем».",
                     "scenario_steps", expect_reply=True, raw=True)
        if kind == "sec_scenario_steps":
            import learn
            steps = [s.strip(" .,") for s in re.split(r"\s+потом\s+|\s+затем\s+|\s*;\s*", raw) if s.strip(" .,")]
            if not steps:
                return R("Не расслышал шаги. Повтори через «потом».", "scenario_need")
            self.s["scenarios"][data] = steps
            self.save()
            try:
                learn.add(data, "; ".join(steps))
            except Exception:
                pass
            return R(f"Готово. Сценарий «{data}» из {len(steps)} шагов. Скажи «{data}» — выполню по порядку.",
                     "scenario_saved", raw=True)
        return None

    # ---------- подкоманды ----------
    def _mode_cmd(self, t, R):
        if re.fullmatch(r"я (сейчас )?дома|я пришёл домой|я дома один|я дома не один", t) or t == "дома":
            self.s["mode"]["place"] = "home"
            if "не один" in t:
                self.s["mode"]["alone"] = False
            elif "один" in t:
                self.s["mode"]["alone"] = True
            self.save()
            return R("Принял, ты дома.", "mode_home")
        if re.fullmatch(r"я (сейчас )?на работе|я на работу пришёл|это рабоч\w+ (сеть|место)", t):
            self.s["mode"]["place"] = "work"
            self.save()
            return R("Понял, ты на работе — буду сдержаннее.", "mode_work")
        if re.fullmatch(r"я (сейчас )?один|я сам дома", t):
            self.s["mode"]["alone"] = True
            self.save()
            return R("Ясно, ты один.", "mode_alone")
        if re.fullmatch(r"я не один|я сегодня не один|со мной (девушка|люди|гости)", t):
            self.s["mode"]["alone"] = False
            self.save()
            return R("Понял, ты не один — буду вести себя потише и поделикатнее.", "mode_notalone")
        return None

    def _recurring_cmd(self, t, raw, R):
        if re.search(r"(какие|мои|список) постоянн\w* напоминани|что ты напоминаешь каждый день", t):
            rows = self.s.get("recurring", [])
            if not rows:
                return R("Постоянных напоминаний нет. Скажи: «напоминай каждый день покормить кота в восемь».",
                         "recur_empty")
            parts = [f"{x['text']} в {int(x['hh']):02d}:{int(x['mm']):02d}" for x in rows]
            return R("Каждый день напоминаю: " + "; ".join(parts) + ".", "recur_list", raw=True)
        if (re.search(r"(убери|удали|отмени|перестань|больше не|не нужно) .*напомина", t) and
                re.search(r"постоянн|каждый день|ежедневн|больше не|перестань", t)):
            body = re.sub(r"^.*?напомина\w*\s*", "", t)
            r = self.remove_recurring(body or t)
            if r:
                return R(f"Убрал постоянное напоминание: {r['text']}.", "recur_del", raw=True)
            return R("Не нашёл такого постоянного напоминания.", "recur_del_none")
        # «напоминай каждый день покормить кота в 8», «каждое утро в 7 напоминай пить таблетку»
        if re.search(r"напомина\w+", t) and re.search(r"кажд|ежедневн|всегда|постоянн|каждое утро|по утрам|каждый вечер", t):
            hm = _parse_hour(t)
            if not hm:
                return R("Во сколько напоминать каждый день? Скажи, например, «в восемь».", "recur_need_time",
                         expect_reply=True)
            body = _recur_body(t)
            if not body:
                return R("Что напоминать каждый день?", "recur_ask", expect_reply=True)
            hh, mm = hm
            self.add_recurring(body, hh, mm)
            return R(f"Готово. Каждый день в {hh:02d}:{mm:02d} буду напоминать: {body}.", "recur_add", raw=True)
        return None

    def _task_cmd(self, t, raw, R):
        if re.search(r"(что (у меня )?(осталось|по задачам|не сделано|в планах|надо сделать)|"
                     r"мои задачи|список задач|какие (у меня )?задачи)", t):
            opens = self.open_tasks()
            if not opens:
                return R("Открытых задач нет. Чисто.", "tasks_empty")
            return R("Висит: " + "; ".join(x["text"] for x in opens[:8]) + ".", "tasks_list", raw=True)
        if re.match(r"^(я )?(сделал|закрыл|выполнил|готово с|доделал|закончил)\b", t):
            body = re.sub(r"^(я )?(сделал|закрыл|выполнил|готово с|доделал|закончил)\s*", "", t)
            done = self.close_task(body or t)
            if done:
                left = len(self.open_tasks())
                tail = f" Осталось задач: {left}." if left else " Всё закрыто, красота."
                return R(f"Отметил «{done['text']}» сделанным.{tail}", "task_done", raw=True)
            return R("Не нашёл такой задачи в списке. Скажи «мои задачи», гляну вместе.", "task_done_none")
        m = re.match(r"^(?:запомни|добавь|поставь|новая|запиши)\s+задач\w*\s*(?:что\s+)?(.*)$", t)
        if not m:
            m = re.match(r"^задача\s+(.+)$", t)
        if m:
            body = brain_strip(raw, m.group(1)) if False else (m.group(1) or "").strip()
            body = _tail(raw, body) or body
            if not body:
                return R("Какую задачу записать?", "task_ask", expect_reply=True)
            self.add_task(body)
            return R(f"Записал задачу: {body}. Напомню и прослежу.", "task_add", raw=True)
        return None

    def _evening_cmd(self, t, raw, device, cfg, brain, R):
        if re.search(r"(итоги дня|разбор дня|разберём день|разберем день|планы на завтра|подведём итоги|подведем итоги)", t):
            body = re.sub(r"^.*?(итоги дня|разбор дня|разберём день|разберем день|планы на завтра|"
                          r"подведём итоги|подведем итоги)\s*[:,-]?\s*", "", raw, flags=re.I).strip()
            if len(body) < 3:
                brain._ask_more(device, "sec_evening", None, ttl=5 * 60)
                return R("Давай. Что сегодня сделал, что осталось и что на завтра? Говори одним куском.",
                         "evening_ask", expect_reply=True, raw=True)
            return self._evening_apply(body, cfg, R)
        return None

    def _evening_apply(self, text, cfg, R):
        self.s["flags"]["await_evening"] = 0
        llm = self._llm(cfg)
        done, pend = [], []
        if llm:
            try:
                ans = llm("Разбери сводку дня. Верни строго JSON с тремя списками коротких строк: "
                          '{"done":[...],"pending":[...],"tomorrow":[...]}. '
                          "done — что сделано, pending — что осталось/зависло, tomorrow — планы на завтра. "
                          "Текст: " + text)
                data = json.loads(re.search(r"\{.*\}", ans, re.S).group(0))
                done = [str(x) for x in data.get("done", [])]
                pend = [str(x) for x in data.get("pending", [])] + [str(x) for x in data.get("tomorrow", [])]
            except Exception:
                pend = []
        if not llm or (not done and not pend):
            pend = [s.strip() for s in re.split(r"[;.,]|\bпотом\b|\bа также\b|\bещё\b", text) if len(s.strip()) > 2]
        for t_ in done:
            self.close_task(t_)
        added = 0
        exist = {_norm(x["text"]) for x in self.open_tasks()}
        for t_ in pend:
            if _norm(t_) not in exist:
                self.add_task(t_)
                added += 1
        left = len(self.open_tasks())
        return R(f"Принял, разложил. Записал в план {added} пункт(ов), всего открыто {left}. "
                 f"Утром напомню. Спокойной ночи.", "evening_done", raw=True)

    def _dates_cmd(self, t, raw, R):
        if re.search(r"(какие (у меня )?даты|ближайшие (даты|праздник|дни рождени)|чьи дни рождени|"
                     r"когда (у )?.* день рождени)", t):
            up = self.upcoming_dates(366)
            if not up:
                return R("Дат пока не записано. Скажи: «запомни, у …, такого-то числа день рождения».",
                         "dates_empty")
            parts = []
            for delta, d in up[:5]:
                when = "сегодня" if delta == 0 else ("завтра" if delta == 1 else f"через {delta} дн.")
                parts.append(f"{d['who']} — {when}")
            return R("Ближайшее: " + "; ".join(parts) + ".", "dates_list", raw=True)
        m = re.search(r"(?:запомни|добавь|у)\s+(?:что\s+)?(?:у\s+)?(.+?)\s+(?:день рождени\w*|днюха|годовщина|праздник)"
                      r"\s*(?:[-:]?\s*)?(\d{1,2})\s*([а-яё]+)?", t)
        if m:
            who = m.group(1).strip(" ,").replace("у ", "", 1)
            day = int(m.group(2))
            mon = _month(m.group(3)) or datetime.now().month
            self.add_date(who, mon, day)
            return R(f"Запомнил: {who}, {day:02d}.{mon:02d}. Напомню заранее, чтобы ты успел с подарком.",
                     "date_add", raw=True)
        return None

    def _jobs_cmd(self, t, raw, R):
        if re.search(r"(мои работы|где я работаю|сколько у меня работ)", t):
            jobs = self.s["profile"].get("jobs") or []
            if not jobs:
                return R("Работы не записаны. Скажи: «я работаю в …».", "jobs_empty")
            return R("Твои места: " + ", ".join(jobs) + ".", "jobs_list", raw=True)
        m = re.search(r"(?:я работаю (?:в|на)|у меня работа|добавь работу|ещё работа|еще работа)\s+(.+)", t)
        if m:
            job = m.group(1).strip(" .,")
            job = _tail(raw, job) or job
            if job and job not in self.s["profile"]["jobs"]:
                self.s["profile"]["jobs"].append(job)
                self.save()
            return R(f"Запомнил работу: {job}. Буду учитывать при планах и приоритетах.", "job_add", raw=True)
        return None

    def _scenario_cmd(self, t, raw, device, cfg, brain, R):
        if re.search(r"(создай|запомни|новый|сделай) сценари", t):
            brain._ask_more(device, "sec_scenario_name", None, ttl=60)
            return R("Давай сценарий. Как назовём — какой фразой запускать?", "scenario_name",
                     expect_reply=True)
        m = re.match(r"^(?:запусти|выполни|давай) сценари\w*\s+(.+)$", t)
        name = None
        if m:
            name = m.group(1).strip()
        elif t in self.s["scenarios"]:
            name = t
        if name and name in self.s["scenarios"]:
            steps = self.s["scenarios"][name]
            return brain._run_steps(steps, device, brain.lang, f"Погнали, «{name}».")
        # встроенный сценарий «пора на работу»
        if re.search(r"(пора (идти )?на работу|собираюсь на работу|выхожу на работу)", t):
            return self._leave_for_work(device, cfg, brain, R)
        return None

    def _leave_for_work(self, device, cfg, brain, R):
        lines = []
        try:
            import msgs
            sit = msgs.situation(brain, cfg) if hasattr(msgs, "situation") else None
            if sit and isinstance(sit, dict) and sit.get("say"):
                lines.append(sit["say"])
            elif isinstance(sit, str) and sit:
                lines.append(sit)
        except Exception:
            pass
        head = "Так, собираемся. " + (lines[0] + " " if lines else "")
        return R(head + "Ты уже собрался, зубы почистил? Скажи, сколько тебе нужно на сборы — "
                 "и поставь напоминание на выход, например «напомни выйти через двадцать минут».",
                 "work_leave", raw=True)

    # ---------- обучение ----------
    def _teach_lesson(self, idx):
        title, body = CURRICULUM[idx]
        return f"Урок {idx + 1} из {len(CURRICULUM)}. {title}. {body}"

    def _teach_start(self, brain, device, R):
        brain._ask_more(device, "sec_teach", 0, ttl=15 * 60)
        intro = "Давай научу пользоваться мной по порядку. Говори «дальше», чтобы перейти к следующему, " \
                "«повтори» — повторю, «стоп» — закончим. "
        return R(intro + self._teach_lesson(0), "teach", expect_reply=True, raw=True)

    def _teach_step(self, brain, idx, t, device, R):
        idx = int(idx or 0)
        if re.search(r"^(стоп|хватит|всё|все|достаточно|спасибо|понятно|закончим|выход)$", t):
            return R("Всё, обучение закончили. Если что забудешь — скажи «обучение» снова "
                     "или загляни в раздел «Обучение» в приложении.", "teach_done", raw=True)
        if re.search(r"(повтори|ещё раз|еще раз|не понял)", t):
            brain._ask_more(device, "sec_teach", idx, ttl=15 * 60)
            return R(self._teach_lesson(idx), "teach", expect_reply=True, raw=True)
        if re.search(r"(назад|предыдущ|вернись)", t):
            idx = max(0, idx - 1)
            brain._ask_more(device, "sec_teach", idx, ttl=15 * 60)
            return R(self._teach_lesson(idx), "teach", expect_reply=True, raw=True)
        mj = re.search(r"урок\s*(\d{1,2})", t)
        if mj:
            idx = max(0, min(len(CURRICULUM) - 1, int(mj.group(1)) - 1))
            brain._ask_more(device, "sec_teach", idx, ttl=15 * 60)
            return R(self._teach_lesson(idx), "teach", expect_reply=True, raw=True)
        if re.search(r"(дальше|дал|след|продолж|ещё|еще|да|давай|угу|ага|next)", t):
            nxt = idx + 1
            if nxt >= len(CURRICULUM):
                return R("Это был последний урок. Готово — теперь ты знаешь, как мной пользоваться. "
                         "Забудешь — скажи «обучение» или зайди в раздел «Обучение» в приложении.",
                         "teach_done", raw=True)
            brain._ask_more(device, "sec_teach", nxt, ttl=15 * 60)
            return R(self._teach_lesson(nxt), "teach", expect_reply=True, raw=True)
        return None   # не навигация по обучению — отпускаем фразу в обычную обработку

    def teach_text(self):
        """Вся справка одним текстом — для кнопки «Обучение» в приложении (эндпойнт /api/help)."""
        parts = ["Как пользоваться Каспером", ""]
        for i, (title, body) in enumerate(CURRICULUM, 1):
            parts.append(f"{i}. {title}")
            parts.append(body)
            parts.append("")
        parts.append("Подсказка: скажи «Каспер, обучение» — и я проведу по этим пунктам голосом, "
                     "с примерами. «Дальше», «повтори», «стоп» — управляют обучением.")
        return "\n".join(parts)

    # ---------- интервью ----------
    def _interview_start(self, brain, device, R):
        brain._ask_more(device, "sec_interview", 0, ttl=10 * 60)
        self.s["flags"]["interviewed"] = True
        self.save()
        return R("Давай познакомимся поближе, чтобы я был тебе полезнее. " + INTERVIEW[0][1],
                 "interview", expect_reply=True, raw=True)

    def _interview_step(self, brain, idx, raw, device, R):
        idx = int(idx or 0)
        if re.search(r"^(стоп|хватит|отмена|потом|не хочу|давай потом|закончим|всё)$", raw.strip().lower()):
            return R("Хорошо, на этом пока остановимся. Что вспомнишь — скажи «запомни…».", "interview_stop")
        key, _q = INTERVIEW[idx]
        ans = raw.strip()
        if ans and ans.lower() not in NO:
            self._interview_save(key, ans)
        nxt = idx + 1
        if nxt < len(INTERVIEW):
            brain._ask_more(device, "sec_interview", nxt, ttl=10 * 60)
            return R(INTERVIEW[nxt][1], "interview", expect_reply=True, raw=True)
        return R("Отлично, спасибо — теперь я тебя знаю получше. Буду вести дела и напоминать "
                 "про важное. Если что забыл сказать — просто скажи «запомни…».", "interview_done", raw=True)

    def _interview_save(self, key, ans):
        p = self.s["profile"]
        if key == "name":
            p["name"] = ans.split()[0].strip(" .,").capitalize()
        elif key == "jobs":
            for j in re.split(r"[,;]| и ", ans):
                j = j.strip()
                if j and j not in p["jobs"]:
                    p["jobs"].append(j)
        elif key == "wake":
            mm = re.search(r"(\d{1,2})", ans)
            if mm:
                self.s["wake"]["hh"] = int(mm.group(1))
        elif key == "dates":
            md = re.search(r"(.+?)[,—-]\s*(\d{1,2})\s*([а-яё]+)", ans)
            if md:
                self.add_date(md.group(1).strip(), _month(md.group(3)) or 1, int(md.group(2)))
        elif key == "pets":
            if ans.lower() not in ("нет", "не", "нету"):
                p["pets"].append({"species": "", "name": ans})
        elif key == "prefs":
            p["prefs"].append(ans)
        self.save()


# ---------- утилиты ----------
HOURWORDS = {"ноль": 0, "один": 1, "час": 1, "два": 2, "двух": 2, "три": 3, "трёх": 3, "трех": 3,
             "четыре": 4, "четырёх": 4, "пять": 5, "пяти": 5, "шесть": 6, "шести": 6, "семь": 7,
             "семи": 7, "восемь": 8, "восьми": 8, "девять": 9, "девяти": 9, "десять": 10, "десяти": 10,
             "одиннадцать": 11, "двенадцать": 12}


def _parse_hour(t):
    """Возвращает (hh, mm) из «в 7 30», «в восемь утра», «на пол восьмого»→нет, иначе None."""
    m = re.search(r"(?:в|на)?\s*(\d{1,2})(?:[:\s](\d{2}))?\s*(утра|дня|вечера|ночи)?", t)
    hh = mm = None
    if m and m.group(1):
        hh = int(m.group(1))
        mm = int(m.group(2) or 0)
        part = m.group(3)
    else:
        part = None
        for w, n in HOURWORDS.items():
            if re.search(r"\b" + w + r"\b", t):
                hh = n
                mm = 0
                pm = re.search(r"\b" + w + r"\b\s*(утра|дня|вечера|ночи)?", t)
                part = pm.group(1) if pm else None
                break
    if hh is None or not (0 <= hh <= 23):
        return None
    if part in ("вечера", "дня") and hh < 12:
        hh += 12
    if part == "ночи" and hh == 12:
        hh = 0
    return (hh, mm % 60)


def _norm(s):
    return re.sub(r"[^a-zа-яёіїєґ0-9 ]", " ", (s or "").lower()).strip()


def _recur_body(t):
    """Вытаскивает суть ежедневного напоминания, убирая служебные слова и время (в любом порядке)."""
    b = " " + t + " "
    b = re.sub(r"\b(каспер|напомина\w+|каждый день|ежедневно|каждое утро|по утрам|каждый вечер|"
               r"всегда|постоянно|мне|пожалуйста)\b", " ", b)
    b = re.sub(r"\b(в|на)\s+\d{1,2}(?:[:\s]\d{2})?\s*(?:утра|вечера|дня|ночи)?", " ", b)
    for w in HOURWORDS:
        b = re.sub(r"\b(?:в|на)?\s*" + w + r"\b\s*(?:утра|вечера|дня|ночи)?", " ", b)
    b = re.sub(r"\b(утра|вечера|дня|ночи|часов|час)\b", " ", b)
    return re.sub(r"\s+", " ", b).strip(" .,")


def _month(word):
    if not word:
        return None
    w = word.lower()
    for stem, n in MONTHS.items():
        if w.startswith(stem):
            return n
    return None


def _next_date(month, day, today):
    year = today.year
    try:
        d = datetime(year, month, day).date()
    except ValueError:
        d = datetime(year, month, min(day, 28)).date()
    if d < today:
        d = datetime(year + 1, month, min(day, 28)).date()
    return d


def _tail(raw, norm_body):
    """Берёт хвост исходной фразы по числу слов norm_body — чтобы сохранить регистр и цифры."""
    if not norm_body:
        return ""
    words = (raw or "").strip().split()
    n = len(norm_body.split())
    tail = " ".join(words[-n:]) if 0 < n <= len(words) else (raw or "").strip()
    return tail.strip(" .,!?:;—-")


def brain_strip(raw, body):
    return _tail(raw, body)


SEC = Secretary()
