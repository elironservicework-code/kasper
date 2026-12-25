"""Мозг Каспера: понимает фразу и решает, что ответить."""
import logging
import re
import time
import uuid
from collections import deque
from datetime import datetime

import services
import skills
import crm
import devices
import learn
import kb
import zim
import obd
import shop
import msgs
import alerts
import hours
import secretary
import urllib.parse
import config as kcfg
import lang_uk
from rutext import normalize, parse_reminder, say_time, say_when, short_speech

log = logging.getLogger("kasper")

WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
          "сентября", "октября", "ноября", "декабря"]

HELP = ("Я умею: время и дата, заметки, напоминания, будильник и таймер, погода, курс валют, "
        "новости, перевод, калькулятор, поиск в интернете, звонки, музыка и громкость, фонарик, "
        "открыть приложение, заказы в Friends Service, а на компьютере ещё браузер, папки, блокировку и выключение. "
        "Например: «поставь таймер на пять минут».")
NO_LLM = ("Свободный разговор включим чуть позже, когда подключим бесплатный ИИ. "
          "А пока я умею: время, заметки, напоминания, погода и поиск.")
BUSY = "Умный режим сейчас занят. Команды выполняю: время, заметки, напоминания, погода и поиск."
BUSY_QUOTA = ("Бесплатный лимит умного режима сейчас исчерпан, попробуй через минуту. "
              "Команды выполняю как обычно.")
BUSY_NET = "Умный режим не отвечает: проблема со связью у сервера. Команды выполняю как обычно."

YES = {"да", "ага", "конечно", "давай", "подтверждаю", "выполняй", "угу", "да да"}
NO = {"нет", "не надо", "отмена", "не", "стоп", "отбой"}


def R(say, intent, expect_reply=False, action=None, **extra):
    """Ответ мозга. extra: lang — язык ответа, raw — текст уже на нужном языке (не переводить)."""
    return {"say": say, "intent": intent, "expect_reply": expect_reply, "action": action, **extra}


class Brain:
    R = staticmethod(R)
    def __init__(self, store, get_cfg):
        self.store = store
        self.get_cfg = get_cfg
        self.llm = services.Gemini()
        self.pending = {}   # device -> (kind, data, expires)
        self.lang = "ru"
        self.history = {}   # device -> (deque, last_ts)
        self.send_to_pc = None   # функция(action, device=None) -> сколько компьютеров получили
        self.raw_text = ""
        self.crm_ro = crm.RoApp(get_cfg)
        self.crm_fs = crm.FriendsService(get_cfg)
        self.last_order = {}     # device -> (система, последний найденный заказ)
        self.tg = None           # подключение к Телеграму (tg.TG), если пользователь вошёл
        self.push = lambda d, a: None
        self.sec = secretary.SEC   # личный секретарь: задачи, разбор дня, побудка, даты
        self.sec.bind(self)

    # ------------------------------------------------------------
    def handle(self, text, device="unknown", lang="ru"):
        cfg = self.get_cfg()
        self.lang = "uk" if lang == "uk" else "ru"
        # «#step …» — шаг выученной команды: снова в команду его не превращаем (защита от зацикливания)
        self.no_cmd = text.startswith("#step ")
        if self.no_cmd:
            text = text[6:]
        self.raw_text = text
        if self.lang == "uk":
            t = lang_uk.to_ru(normalize(lang_uk.prep(text)))
        else:
            t = normalize(text)
        t = re.sub(r"^(каспер|эй каспер|слушай каспер)\s*", "", t).strip()
        if not t:
            return R("Слушаю.", "empty", expect_reply=True)

        # продолжение диалога («Что записать?» → ответ)
        p = self.pending.pop(device, None)
        if p and p[2] > time.time():
            res = self._continue(p, t, text, device, cfg)
            if res:
                return res

        # выученные команды: «рабочий режим» → несколько шагов
        if not self.no_cmd:
            cmd = learn.lookup(cfg, t)
            if cmd:
                log.info("learned %r -> %r", t, cmd)
                return self._run_steps(learn.split(cmd), device, lang, "")

        for fn in (self._talk, self._secretary, self._names, self._learn, self._nav, self._alerts, self._hours, self._msgs, self._shop, self._memory, self._small, self._time, self._devcfg, self._wake_pc, self._crm,
                   self._device, self._reminders, self._notes, self._weather, self._skills, self._triage, self._kb, self._open,
                   self._search, self._kb_auto):
            res = fn(t, text, device, cfg)
            if res:
                log.info("intent=%s device=%s", res["intent"], device)
                self._remember(text, res)
                return res
        res = self._chat(t, text, device, cfg)
        log.info("intent=%s device=%s", res["intent"], device)
        return res

    # команды управления разговором: «стоп», «подробнее», «попроще», «смени тему»
    _TALK_CONTENT = {"kb_docs", "kb_list", "component_code", "obd", "kb_recipe"}

    def _remember(self, raw, res):
        """Запоминаем содержательные ответы в общий разговор, чтобы «а подробнее?» продолжало тему."""
        try:
            if not res:
                return
            intent = res.get("intent", "")
            if intent == "chat":   # _chat ведёт свою историю сам
                return
            if not (res.get("raw") or intent in self._TALK_CONTENT):
                return
            say = res.get("say")
            if not say:
                return
            hist, _ = self.history.get("all", (deque(maxlen=12), 0))
            hist.append(("user", raw))
            hist.append(("model", say))
            self.history["all"] = (hist, time.time())
        except Exception:
            pass

    def _secretary(self, t, raw, device, cfg):
        try:
            return self.sec.handle(self, t, raw, device, cfg)
        except Exception:
            log.exception("secretary handle")
            return None

    def _talk(self, t, raw, device, cfg):
        if re.fullmatch(r"(стоп|стоп каспер|хватит|хорош(е|и)?|достаточно|замолчи|молчи|помолчи|тихо|всё хватит|"
                        r"спасибо хватит|не надо|отмена|отмени)", t):
            self.pending.pop(device, None)
            return R("Молчу. Обращайся, если что.", "stop")
        if re.search(r"(смен(и|им) тему|друг(ая|ую) тема|тему|о другом|давай о другом|забудь (эту )?тему|"
                     r"переключись|поговорим о другом)", t) and len(t) < 40:
            self.history["all"] = (deque(maxlen=12), 0)
            self.pending.pop(device, None)
            return R("Хорошо, сменим тему. О чём?", "switch", expect_reply=True)
        return None

    def _p(self, raw):
        """Текст для разбора времени: украинский переводим в русские слова."""
        if getattr(self, "lang", "ru") == "uk":
            return lang_uk.to_ru(normalize(lang_uk.prep(raw)))
        return raw

    def _ask_more(self, device, kind, data=None, ttl=60):
        self.pending[device] = (kind, data, time.time() + ttl)

    def _continue(self, p, t, raw, device, cfg):
        kind, data, _ = p
        if kind == "note_text":
            if t in NO:
                return R("Хорошо, не записываю.", "note_cancel")
            return self._save_note(raw.strip(), device)
        if kind == "search_query":
            if t in NO:
                return R("Хорошо.", "search_cancel")
            return self._do_search(t, device, cfg)
        if kind == "triage":
            if t in NO:
                return R("Хорошо.", "triage_cancel")
            base = (data or {}).get("base")
            llm = self._llm_fn(cfg)
            try:
                ans = kb.docs_answer(t, llm, base=base, strict=True)
            except services.LLMBusy:
                ans = None
            if ans:
                return R(ans, "kb_docs", raw=True)
            return None   # в базе не нашлось — отдаём обычной обработке/мозгу
        if kind == "reminder_text":
            if t in NO:
                return R("Хорошо, не ставлю.", "reminder_cancel")
            due, rest = parse_reminder(self._p(raw), datetime.now())
            if due:
                return self._make_reminder(due, rest or "напоминание", device)
            return R("Не понял время. Скажи, например: через десять минут или завтра в девять.",
                     "reminder_need_time")
        if kind == "reminder_when":
            due, _ = parse_reminder(self._p(raw), datetime.now())
            if not due:
                return R("Не понял время. Попробуй ещё раз: например, в шесть вечера.",
                         "reminder_need_time")
            return self._make_reminder(due, data, device)
        if kind == "alarm_when":
            due = skills.parse_alarm(self._p(raw), datetime.now())
            if not due and len(t.split()) > 2:
                return None   # похоже на новую команду
            if not due:
                return R("Не понял время. Скажи, например: на семь утра.", "alarm_need_time")
            return R(**skills.alarm_reply(due, datetime.now()))
        if kind == "timer_when":
            due = skills.parse_timer(self._p(raw), datetime.now())
            if not due and len(t.split()) > 2:
                return None
            if not due:
                return R("Не понял. Скажи, например: на пять минут.", "timer_need_time")
            return R(**skills.timer_reply(due, datetime.now()))
        if kind == "call_who":
            if t in NO:
                return R("Хорошо.", "call_cancel")
            return R(**skills.call_reply(t))
        if kind == "confirm_pc":
            if t in YES:
                return self._pc_remote(data)
            return R("Хорошо, не трогаю компьютер.", "pc_cancel")
        if kind == "crm_confirm":
            if t in YES:
                try:
                    return R(self._crm_apply(data), "crm_done")
                except crm.CrmError as e:
                    return R(f"Не получилось: {e}.", "crm_error")
            return R("Хорошо, ничего не меняю.", "crm_cancel")
        if kind == "crm_new":
            return self._crm_wizard(data, t, raw, device)
        if kind == "crm_comment":
            if t in NO or not raw.strip(" .,!?"):
                return R("Хорошо, ничего не меняю.", "crm_cancel")
            data["comment"] = raw.strip(" .,!?")
            self._ask_more(device, "crm_confirm", data)
            return R(self._crm_sys(data["sys"]).status_question(data), "crm_confirm", expect_reply=True)
        if kind.startswith("sec_"):
            return self.sec.cont(self, p, t, raw, device, cfg)
        if kind == "msg_reply_confirm":
            return msgs.confirm_reply(self, data, t in YES, device)
        if kind == "confirm_delete_note":
            if t in YES:
                self.store.delete_note(data[0])
                return R("Готово, удалил.", "note_deleted")
            return R("Хорошо, оставляю.", "note_kept")
        if kind == "confirm_cancel_reminder":
            if t in YES:
                self.store.cancel_reminder(data[0])
                return R("Готово, напоминание отменено.", "reminder_cancelled")
            return R("Хорошо, оставляю.", "reminder_kept")
        return None

    # ------------------------------------------------------------
    def _small(self, t, raw, device, cfg):
        if t in ("стоп", "отмена", "ничего", "не надо", "хватит", "все"):
            return R("Хорошо.", "stop")
        if t in ("спасибо", "спасибо каспер", "благодарю"):
            return R("Пожалуйста!", "thanks")
        if re.search(r"что ты (умеешь|можешь)|^помощь$|^помоги$|какие (есть )?команды", t):
            return R(HELP, "help")
        if re.fullmatch(r"(ты тут|ты здесь|ты слышишь|проверка( связи)?|тест)", t):
            return R("Да, я на связи.", "ping")
        return None

    def _time(self, t, raw, device, cfg):
        now = datetime.now()
        if re.search(r"который час|сколько (сейчас )?времени|^время$|^сколько время$|^какое время$", t):
            return R(f"Сейчас {say_time(now)}.", "time")
        if re.search(r"какое (сегодня )?число|какая (сегодня )?дата|какой (сегодня )?день( недели)?$|"
                     r"^какой сегодня день", t):
            return R(f"Сегодня {WEEKDAYS[now.weekday()]}, {now.day} {MONTHS[now.month - 1]}.",
                     "date")
        return None

    # ---------------- напоминания ----------------
    def _reminders(self, t, raw, device, cfg):
        now = datetime.now()
        if re.search(r"(мои|какие|список|покажи|прочитай) (у меня )?напоминани", t):
            rows = self.store.upcoming(now.timestamp(), 5)
            if not rows:
                return R("Активных напоминаний нет.", "reminders_list")
            parts = [f"{say_when(datetime.fromtimestamp(d), now)} — {txt}" for _, d, txt in rows]
            return R("Напоминания: " + "; ".join(parts) + ".", "reminders_list")
        if re.search(r"(отмени|удали|убери) (последнее )?напоминани", t):
            row = self.store.last_created_upcoming(now.timestamp())
            if not row:
                return R("Нет напоминаний, которые можно отменить.", "reminder_cancel_none")
            when = say_when(datetime.fromtimestamp(row[1]), now)
            self._ask_more(device, "confirm_cancel_reminder", row)
            return R(f"Отменить напоминание {when}: {row[2]}? Скажи «да» или «нет».",
                     "reminder_cancel_ask", expect_reply=True)
        if re.match(r"^(напомни|напомнить|поставь напоминание|создай напоминание|"
                    r"сделай напоминание|добавь напоминание)\b", t):
            due, rest = parse_reminder(self._p(raw), now)
            if not rest and not due:
                self._ask_more(device, "reminder_text")
                return R("О чём и когда напомнить?", "reminder_ask", expect_reply=True)
            if not due:
                self._ask_more(device, "reminder_when", rest)
                return R("Когда напомнить?", "reminder_ask_when", expect_reply=True)
            return self._make_reminder(due, rest or "напоминание", device)
        return None

    def _make_reminder(self, due, text, device):
        now = datetime.now()
        self.store.add_reminder(due.timestamp(), text, device)
        return R(f"Сделаю. Напомню {say_when(due, now)}: {text}.", "reminder_add")

    # ---------------- заметки ----------------
    def _notes(self, t, raw, device, cfg):
        if re.search(r"(прочитай|покажи|зачитай|какие|мои|что в|список) (у меня |мои )?замет", t):
            rows = self.store.last_notes(5)
            if not rows:
                return R("Заметок пока нет.", "notes_read")
            total = self.store.count_notes()
            items = [txt for _, _, txt in rows]
            head = "Последние заметки: " if total > 5 else "Заметки: "
            return R(short_speech(head + "; ".join(items) + ".", 600), "notes_read")
        if re.search(r"(удали|сотри|убери) (последнюю )?заметк", t):
            rows = self.store.last_notes(1)
            if not rows:
                return R("Заметок нет.", "note_delete_none")
            self._ask_more(device, "confirm_delete_note", rows[0])
            return R(f"Удалить заметку: {rows[0][2]}? Скажи «да» или «нет».",
                     "note_delete_ask", expect_reply=True)
        m = re.match(r"^(?:запиши|запомни|добавь|сделай|создай|новая)\s*"
                     r"(?:мне\s+)?(?:заметку|в заметки|запись|заметка)?\s*(?:что\s+)?(.*)$", t)
        if m and re.match(r"^(запиши|запомни|новая заметка|добавь заметку|добавь в заметки|"
                          r"сделай заметку|создай заметку)", t):
            body = self._strip_prefix(raw, m.group(1))
            if not body:
                self._ask_more(device, "note_text")
                return R("Что записать?", "note_ask", expect_reply=True)
            return self._save_note(body, device)
        if re.match(r"^заметка\s+\S", t):
            return self._save_note(self._strip_prefix(raw, t[len("заметка"):].strip()), device)
        return None

    @staticmethod
    def _strip_prefix(raw, norm_body):
        """Берёт хвост исходной фразы (с регистром и цифрами), соответствующий norm_body."""
        if not norm_body:
            return ""
        words = raw.strip().split()
        n = len(norm_body.split())
        tail = " ".join(words[-n:]) if n <= len(words) else raw.strip()
        return tail.strip(" .,!?:;—-")

    def _save_note(self, body, device):
        self.store.add_note(body, device)
        if re.match(r"^(запомни|запам.ятай)", (self.raw_text or "").strip().lower()):
            return R("Запомнил.", "note_add")
        return R("Готово, записал.", "note_add")

    # ---------------- память: то, что просили запомнить ----------------
    def _memory_text(self, k=60):
        """Заметки и «запомни…» — для умного режима, чтобы он отвечал с их учётом на любом устройстве."""
        rows = self.store.last_notes(k)
        if not rows:
            return ""
        lines = [f"- {datetime.fromtimestamp(ts).strftime('%d.%m.%Y')}: {txt}" for _, ts, txt in reversed(rows)]
        return ("Что пользователь просил тебя запомнить (используй это, когда отвечаешь; "
                "если вопрос об этом — ответь по этим записям):\n" + "\n".join(lines))

    def _recall(self, t):
        """Без умного режима: ищем ответ в том, что просили запомнить."""
        stop = {"что", "как", "где", "кто", "когда", "какой", "какая", "какие", "сколько", "мой", "моя", "мои",
                "у", "меня", "я", "ты", "помнишь", "знаешь", "скажи", "напомни", "а", "и", "в", "на", "про", "о"}
        words = {w for w in t.split() if w not in stop and len(w) > 2}
        if not words:
            return None
        best, score = None, 0
        for _, _, txt in self.store.last_notes(200):
            tw = set(normalize(txt).split())
            sc = sum(1 for w in words for x in tw if x.startswith(w[:5]) or w.startswith(x[:5]))
            if sc > score:
                best, score = txt, sc
        return best if score >= max(1, len(words) // 2) else None

    def _memory(self, t, raw, device, cfg):
        if re.search(r"^(что|чего) (ты )?(помнишь|запомнил|знаешь) (обо мне|про меня|о мне)|"
                     r"^что ты (помнишь|запомнил)$|^(що|шо) ти (памʼятаєш|пам.ятаєш)", t):
            rows = self.store.last_notes(8)
            if not rows:
                return R("Пока ты ничего не просил запомнить. Скажи: «Каспер, запомни, что…».", "memory_list")
            return R(short_speech("Я помню: " + "; ".join(txt for _, _, txt in rows) + ".", 600), "memory_list")
        return None

    # ---------------- погода ----------------
    def _weather(self, t, raw, device, cfg):
        if not re.search(r"погод|температур|на улице холодно|на улице тепло", t):
            return None
        m = re.search(r"(?:погод\w*|температур\w*)\s+(?:завтра\s+|сейчас\s+|сегодня\s+)?"
                      r"(?:в|во)\s+([а-яa-z]+)", t)
        city = m.group(1) if m else cfg.get("city", "Киев")
        if self.lang == "uk":
            city = lang_uk.CITY_FIX.get(city, city)
        try:
            return R(services.weather(city, tomorrow="завтра" in t, lang=self.lang), "weather")
        except Exception:
            return R("Не получилось узнать погоду. Похоже, нет связи с сервисом погоды.",
                     "weather_error")

    # ---------------- пробуждение ПК ----------------
    def _devcfg(self, t, raw, device, cfg):
        """Голосовая настройка устройств: MAC компьютера/ноутбука, адрес телевизора, офлайн-Википедия."""
        # офлайн-Википедия (kiwix-serve). По умолчанию сервер kiwix на том же телефоне → 127.0.0.1:8080
        if re.search(r"(википеди|вики|энциклопеди)", t):
            if re.search(r"(выключи|отключи|убери|останови)\s+.*?(википед|вики|энциклопед)", t):
                c = dict(kcfg.get()); c["kiwix_url"] = ""; kcfg.save(c)
                return R("Выключил офлайн-Википедию. Отвечаю из своих баз и из интернета.",
                         "kiwix_off", raw=True)
            u = re.search(r"\b(https?://[^\s]+|\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?)\b", raw)
            if re.search(r"(включи|подключи|запусти|адрес|задай|пропиши)\s*.*?(википед|вики|энциклопед)", t) or u:
                if u:
                    url = u.group(1)
                    if not url.startswith("http"):
                        url = "http://" + url
                    if url.count(":") < 2:          # нет порта — ставим стандартный kiwix
                        url = url.rstrip("/") + ":8080"
                else:
                    url = "http://127.0.0.1:8080"    # kiwix-serve на самом телефоне-сервере
                c = dict(kcfg.get()); c["kiwix_url"] = url.rstrip("/"); kcfg.save(c)
                return R(f"Включил офлайн-Википедию по адресу {c['kiwix_url']}. "
                         f"Отвечать буду, пока запущен kiwix-serve с этим адресом. "
                         f"Сначала ищу в своих базах, потом в Википедии, потом в интернете.",
                         "kiwix_on", raw=True)
        m = re.search(r"\b([0-9a-fA-F]{2}(?:[:\-][0-9a-fA-F]{2}){5})\b", raw)
        if m and re.search(r"(mac|мак|физическ\w+ адрес)", t) and re.search(r"(компьютер|комп|пк|ноут)", t):
            mac = m.group(1).replace("-", ":").lower()
            c = dict(kcfg.get())
            laptop = "ноут" in t
            c["laptop_mac" if laptop else "pc_mac"] = mac
            kcfg.save(c)
            return R(f"Записал MAC {'ноутбука' if laptop else 'компьютера'}: {mac}. "
                     f"Включи в BIOS пробуждение по сети — и я смогу его будить.", "devcfg_mac", raw=True)
        ip = re.search(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b", raw)
        if ip and re.search(r"(адрес|ip|айпи|по адресу)", t) and re.search(r"(телевизор|телик|тв)", t):
            c = dict(kcfg.get())
            c["tv_addr"] = ip.group(1)
            kcfg.save(c)
            return R(f"Записал адрес телевизора: {ip.group(1)}. Включи на ТВ отладку по сети — "
                     f"и я смогу им управлять: включать, громкость, приложения.", "devcfg_tv", raw=True)
        return None

    def _wake_pc(self, t, raw, device, cfg):
        if not re.search(r"(разбуди|включи|пробуди|запусти|выведи из сна)\s+(мой\s+|домашний\s+|рабочий\s+)?"
                         r"(компьютер|комп|пк|ноутбук|ноут)", t):
            return None
        laptop = "ноут" in t
        mac = (cfg.get("laptop_mac") if laptop else cfg.get("pc_mac")) or cfg.get("pc_mac")
        if not mac:
            what = "ноутбука" if laptop else "компьютера"
            return R(f"Пробуждение {what} ещё не настроено. Скажи мне его MAC-адрес "
                     f"(«Каспер, mac {'ноутбука' if laptop else 'компьютера'} …») и включи в BIOS "
                     f"пробуждение по сети.", "wake_not_configured", raw=True)
        return R(f"Бужу {'ноутбук' if laptop else 'компьютер'}. Сработает, если он в домашней сети "
                 f"и в BIOS включено пробуждение по сети.", "wake_pc", action={"type": "wol", "mac": mac}, raw=True)

    # ---------------- поиск ----------------
    def _search(self, t, raw, device, cfg):
        m = re.match(r"^(?:найди|найти|поищи|поиск|погугли|загугли|узнай)\b\s*"
                     r"(?:мне\s+)?(?:в интернете|в сети|в гугле|информацию)?\s*(?:о|об|про)?\s*(.*)$", t)
        if m:
            q = m.group(1).strip()
            if not q:
                self._ask_more(device, "search_query")
                return R("Что найти?", "search_ask", expect_reply=True)
            return self._do_search(q, device, cfg)
        m = re.match(r"^(что такое|кто такой|кто такая|кто такие|что значит|что означает)\s+(.+)$", t)
        if m:
            return self._do_search(m.group(2), device, cfg, prefer_wiki=True, question=t)
        return None

    def _do_search(self, q, device, cfg, prefer_wiki=False, question=None):
        results = services.search(q, prefer_wiki=prefer_wiki, lang=self.lang)
        if not results:
            return R("Ничего не нашёл. Возможно, нет связи с интернетом.", "search_empty")
        if self.llm.available(cfg):
            ctx = "\n".join(f"- {r['title']}: {r['snippet']}" for r in results[:5])
            prompt = (f"Вопрос пользователя: {question or q}\nРезультаты поиска:\n{ctx}\n"
                      "Ответь на вопрос по этим результатам в 2–3 коротких предложениях для озвучки.")
            try:
                return R(self.llm.ask(cfg, [], prompt, lang=self.lang), "search_llm", raw=True)
            except services.LLMBusy:
                pass
        return R("Вот что нашёл: " + short_speech(results[0]["snippet"]), "search")

    # ---------------- свободный разговор ----------------
    def _chat(self, t, raw, device, cfg):
        # один общий разговор для всех устройств: начал на телефоне — продолжил на компьютере
        hist, last = self.history.get("all", (deque(maxlen=12), 0))
        if time.time() - last > 1800:
            hist = deque(maxlen=12)   # через 30 минут тишины разговор забывается (записи «запомни» — нет)
        if not cfg.get("gemini_api_key"):
            if re.match(r"^(привет|здравствуй|добрый (день|вечер)|доброе утро)", t):
                return R("Привет! Слушаю.", "greeting")
            found = self._recall(t)
            if found:
                return R(f"Ты просил запомнить: {found}", "memory_recall")
            return R(NO_LLM, "no_llm")
        extra = self._memory_text()
        # секретарь: кто такой пользователь + режим (дом/работа, один/не один) — для тона и персонализации
        try:
            for hint in (self.sec.profile_hint(), self.sec.mode_hint()):
                if hint:
                    extra = (extra + "\n\n" + hint) if extra else hint
        except Exception:
            pass
        if not self.no_cmd:
            extra = (extra + "\n\n" if extra else "") + learn.catalog_prompt(device)
        try:
            answer = self.llm.ask(cfg, list(hist), raw, lang=self.lang, extra=extra)
        except services.LLMBusy as e:
            found = self._recall(t)
            if found:
                return R(f"Ты просил запомнить: {found}", "memory_recall")
            if str(e) == "quota":
                return R(BUSY_QUOTA, "llm_busy")
            if str(e) == "net":
                return R(BUSY_NET, "llm_busy")
            return R(BUSY, "llm_busy")
        steps = None if self.no_cmd else learn.parse_answer(answer)
        if steps:
            # умный режим понял, какую команду ты имел в виду — выполняем и запоминаем на будущее
            learn.add(t, " ; ".join(steps))
            log.info("ИИ понял команду %r -> %r (запомнил)", t, steps)
            return self._run_steps(steps, device, self.lang, "Понял, запомнил.")
        hist.append(("user", raw))
        hist.append(("model", answer))
        self.history["all"] = (hist, time.time())
        return R(answer, "chat", raw=True)

    # ---------------- обучение командам ----------------
    def _learn(self, t, raw, device, cfg):
        p = learn.parse_teach(raw)
        if p:
            phrase, cmd = p
            learn.add(phrase, cmd)
            steps = learn.split(cmd)
            return R(f"Выучил. Когда скажешь «{phrase}», сделаю: {', '.join(steps)}.", "learn_add")
        m = re.match(r"^(?:забудь|удали|сотри|забуть|видали)\s+(?:выученную\s+|вивчену\s+)?команду\s+(.+)$", t)
        if m:
            k = learn.forget(m.group(1))
            return R(f"Забыл команду «{k}»." if k else "Такой выученной команды нет.", "learn_forget")
        if re.search(r"(какие|список|які)\s+(новые\s+|нові\s+)?команд\w*\s+(ты\s+|ти\s+)?(выучил|знаешь|вивчив|знаєш)|"
                     r"^(выученные|вивчені)\s+команды?", t):
            d = learn.learned(cfg)
            if not d:
                return R("Пока я не выучил новых команд. Скажи: «Каспер, научись: когда я говорю …, открой …».",
                         "learn_list")
            items = [f"«{k}» — {v}" for k, v in list(d.items())[-10:]]
            return R(short_speech("Выученные команды: " + "; ".join(items) + ".", 700), "learn_list")
        return None

    def _run_steps(self, steps, device, lang, say):
        """Выполняет шаги команды. На компьютере — сам компьютер (он умеет окна и вкладки)."""
        if not steps:
            return R("Не понял, что сделать.", "steps_empty")
        if device.startswith("pc"):
            return R(say, "steps", action={"type": "steps", "steps": steps})
        says, first = [], None
        for st in steps:
            r = self.handle("#step " + st, device, lang)
            if r.get("say"):
                says.append(r["say"])
            a = r.get("action")
            if a:
                if first is None:
                    first = a
                elif getattr(self, "push", None):
                    self.push(device, a)
        out = " ".join(x for x in [say] + says if x)
        return R(out or "Готово.", "steps", action=first)

    # ---------------- названия устройств ----------------
    _OBJ = (r"(?:это|этот|эту|этому|этого|цей|цю|цьому|мой|мій|мою)?\s*"
            r"(?:устройств\w*|пристр\w*|телефон\w*|смартфон\w*|компьютер\w*|комп['’ʼ]?ютер\w*|ноутбук\w*|ноут|пк|девайс\w*)")
    NAME_RX = re.compile(
        r"^(?:каспер[\s,]*)?(?:запомни[\s,:]*)?(?:пожалуйста[\s,]*)?"
        r"(?:назови|назвать|назви|переименуй|перейменуй|дай\s+(?:имя|название|назву|ім['’ʼ]?я)|"
        r"(?:присвой|задай|назначь|назнач|поставь|установи|смени|измени|поменяй|сделай)\s+(?:имя|название|назву|ім['’ʼ]?я)"
        r"(?:\s+для)?|присвой|дай)\s+" + _OBJ +
        r"(?:\s+(?:имя|название|назву))?(?:\s+(?:как|як|в|на|именем|ім['’ʼ]?ям|названием|назвою))?\s+(.+)$"
        r"|^(?:каспер[\s,]*)?(?:запомни[\s,:]*)?(?:что\s+|що\s+)?" + _OBJ +
        r"\s+(?:теперь\s+|тепер\s+)?(?:называется|називається|зовут|звати|будет называться|буде називатися)\s+(.+)$",
        re.I)

    def _names(self, t, raw, device, cfg):
        m = self.NAME_RX.match(raw.strip())
        if m:
            name = (m.group(1) or m.group(2) or "").strip(" .,!?«»\"'")
            if len(name) < 2 or len(name) > 40 or not re.search(r"[^\W\d_]", name):
                return R("Не расслышал название. Скажи, например: назови это устройство домашний ноутбук.",
                         "name_bad")
            name = name[:1].upper() + name[1:]
            devices.set_name(device, name)
            return R(f"Готово, это устройство теперь называется «{name}».", "name_set")
        if re.search(r"^(как|як) (называется|називається|зовут|звати) (это|этот|цей|ця) "
                     r"(устройство|пристрій|телефон|компьютер|ноутбук)", t):
            return R(f"Это устройство называется «{devices.name_of(device, cfg)}».", "name_get")
        if re.search(r"^(какие|які|список|покажи|перечисли|перелічи)\s+(у меня\s+|у мене\s+)?(мои\s+|мої\s+)?"
                     r"(устройств|пристро)", t):
            known = getattr(self, "known", {}) or {}
            now = time.time()
            items = sorted(known.items(), key=lambda x: -x[1])
            if not items:
                return R("Пока не вижу подключённых устройств.", "devices_list")
            parts = []
            for d, seen in items[:8]:
                st = "на связи" if now - seen < 60 else "не на связи"
                parts.append(f"«{devices.name_of(d, cfg)}» ({devices.kind_name(d)}, {st})")
            return R("Устройства: " + ", ".join(parts) + ". Назвать устройство: скажи на нём "
                     "«назови это устройство…».", "devices_list")
        return None

    # ---------------- CRM (заказы) ----------------
    def _crm_sys(self, key):
        return self.crm_fs if key == "friends" else self.crm_ro

    def _crm_systems(self, system):
        """Системы, в которых работать: названная или все подключённые (своя — первой)."""
        if system:
            return [self._crm_sys(system)]
        return [a for a in (self.crm_fs, self.crm_ro) if a.configured()]

    def _crm(self, t, raw, device, cfg):
        p = crm.parse(t, raw)
        if not p:
            return None
        kind, d = p
        systems = self._crm_systems(d.get("system"))
        if not systems:
            return R("Заказы ещё не подключены: впиши ключ RO App или данные Friends Service "
                     "на странице настроек Каспера.", "crm_no_key")
        if not systems[0].configured():
            if systems[0] is self.crm_fs:
                return R("Friends Service ещё не подключён: впиши адрес, email и пароль на странице настроек Каспера.",
                         "crm_no_key")
            return R("RO App ещё не подключён: впиши ключ RO App на странице настроек Каспера.", "crm_no_key")
        try:
            return self._crm_do(kind, d, device, systems)
        except crm.CrmError as e:
            return R(f"Не получилось: {e}.", "crm_error")

    def _crm_order(self, number, device, systems):
        if number:
            for a in systems:
                res = a.find_number(number)
                if res:
                    self.last_order[device] = (a, res[0])
                    return a, res[0]
            raise crm.CrmError(f"заказ номер {number} не найден")
        last = self.last_order.get(device)
        if not last or last[0] not in systems:
            raise crm.CrmError("не понял, какой заказ. Назови номер заказа")
        return last

    def _crm_ask(self, device, a, plan, code):
        if "say" in plan:
            return R(plan["say"], code)
        if "need_comment" in plan:
            self._ask_more(device, "crm_comment", {**plan["need_comment"], "sys": a.KEY}, ttl=90)
            return R(plan["q"], "crm_need_comment", expect_reply=True)
        self._ask_more(device, "crm_confirm", {**plan["confirm"], "sys": a.KEY})
        return R(plan["q"], "crm_confirm", expect_reply=True)

    def _crm_do(self, kind, d, device, systems):
        if kind == "summary":
            if len(systems) == 1:
                return R(systems[0].summary(), "crm_summary")
            return R(" ".join(f"{a.NAME}: {a.summary()}" for a in systems), "crm_summary")
        if kind in ("find_number", "find_phone", "find_text"):
            found = []
            for a in systems:
                if kind == "find_number":
                    res = a.find_number(d["number"])
                elif kind == "find_phone":
                    res = a.find_phone(d["phone"])
                else:
                    res = a.find_text(d["text"])
                found += [(a, o) for o in res]
                if res and kind == "find_number":
                    break
            if not found:
                what = {"find_number": f"заказ номер {d.get('number')}", "find_phone": "заказов по этому телефону",
                        "find_text": f"заказов: {d.get('text')}"}[kind]
                return R(f"Не нашёл {what}.", "crm_not_found")
            self.last_order[device] = found[0]
            mixed = len({a.KEY for a, _ in found}) > 1

            def say(a, o):
                return (f"{a.NAME}: " if mixed else "") + a.describe(o)
            if len(found) == 1:
                return R(say(*found[0]), "crm_found")
            head = f"Нашёл {len(found)} {skills.plural(len(found), ('заказ', 'заказа', 'заказов'))}. "
            tail = f" И ещё {len(found) - 3}." if len(found) > 3 else ""
            return R(head + " ".join(say(a, o) for a, o in found[:3]) + tail, "crm_found_many")
        if kind == "status":
            a, o = self._crm_order(d.get("number"), device, systems)
            return self._crm_ask(device, a, a.plan_status(o, d["status"]), "crm_no_status")
        if kind == "update":
            a, o = self._crm_order(d.get("number"), device, systems)
            return self._crm_ask(device, a, a.plan_update(o, d["field"], d["value"]), "crm_bad_value")
        if kind == "comment":
            a, o = self._crm_order(d.get("number"), device, systems)
            if not d["text"].strip():
                return R("Какой комментарий добавить? Скажи всё одной фразой: добавь комментарий к заказу, номер и текст.",
                         "crm_bad_value")
            num = a.num(o)
            plan = {"confirm": {"what": "comment", "id": a.oid(o), "num": num, "text": d["text"]},
                    "q": f"Добавить к заказу {num} комментарий «{d['text']}»? Скажи «да» или «нет»."}
            return self._crm_ask(device, a, plan, "crm_bad_value")
        if kind == "create":
            a = systems[0]
            self._ask_more(device, "crm_new", {"step": "phone", "sys": a.KEY}, ttl=90)
            return R(f"Создаём заказ в {a.NAME}. Назови номер телефона клиента.", "crm_new", expect_reply=True)
        return None

    def _crm_wizard(self, data, t, raw, device):
        if t in NO or re.match(r"^(отмена|отмени|стоп|хватит)", t):
            return R("Хорошо, заказ не создаю.", "crm_cancel")
        step = data["step"]
        answer = raw.strip(" .,!?")
        if step == "phone":
            ph = crm.digits(t)
            if len(ph) < 9:
                self._ask_more(device, "crm_new", data, ttl=90)
                return R("Не расслышал номер. Повтори номер телефона цифрами.", "crm_new", expect_reply=True)
            data.update(step="name", phone=ph)
            self._ask_more(device, "crm_new", data, ttl=90)
            return R("Как зовут клиента?", "crm_new", expect_reply=True)
        if step == "name":
            data.update(step="model", name=answer)
            self._ask_more(device, "crm_new", data, ttl=90)
            return R("Какое устройство? Например: айфон 11.", "crm_new", expect_reply=True)
        if step == "model":
            data.update(step="malfunction", model=answer)
            self._ask_more(device, "crm_new", data, ttl=90)
            return R("Какая неисправность?", "crm_new", expect_reply=True)
        if step == "malfunction":
            a = self._crm_sys(data.get("sys"))
            data.update(malfunction=answer, idem=str(uuid.uuid4()))
            self._ask_more(device, "crm_confirm", {**data, "what": "create", "sys": a.KEY})
            p = data['phone'][-10:]
            p = f"{p[:3]} {p[3:6]} {p[6:8]} {p[8:]}" if len(p) == 10 else data['phone']
            return R(f"Создать заказ: {data['name']}, телефон {p}, "
                     f"{a.device_label(data['model'])}, {data['malfunction']}? Скажи «да» или «нет».",
                     "crm_confirm", expect_reply=True)
        return None

    def _crm_apply(self, d):
        return self._crm_sys(d.get("sys")).apply(d)

    # ---------------- команды устройствам ----------------
    def _device(self, t, raw, device, cfg):
        res = skills.device_command(t, device, datetime.now(),
                                    lambda kind: self._ask_more(device, kind))
        if not res:
            return None
        a = res.get("action") or {}
        if a.get("type") == "pc" and not device.startswith("pc"):
            cmd = a["cmd"]
            if cmd in ("shutdown", "restart"):
                self._ask_more(device, "confirm_pc", cmd)
                q = "Выключить компьютер?" if cmd == "shutdown" else "Перезагрузить компьютер?"
                return R(q + " Скажи «да» или «нет».", "pc_confirm", expect_reply=True)
            return self._pc_remote(cmd)
        return R(**res)

    def _pc_remote(self, cmd):
        n = self.send_to_pc({"type": "pc", "cmd": cmd, "remote": True}) if self.send_to_pc else 0
        if not n:
            return R("Компьютер сейчас не на связи. Проверь, что Каспер на нём запущен.", "pc_offline")
        say = {"lock": "Блокирую компьютер.", "shutdown": "Выключаю компьютер через минуту.",
               "restart": "Перезагружаю компьютер через минуту.", "sleep": "Усыпляю компьютер.",
               "cancel_shutdown": "Отменяю выключение компьютера."}.get(cmd, "Готово.")
        return R(say, f"pc_remote_{cmd}")

    # ---------------- базы знаний: рецепты, лекарства, свои документы ----------------
    def _llm_fn(self, cfg):
        if not self.llm.available(cfg):
            return None
        return lambda p: self.llm.ask(cfg, [], p, lang=self.lang)

    # ситуативная помощь: короткий запрос без деталей → спросить обстановку, потом решить по базе
    _TRIAGE = [
        ("Первая помощь в беде",
         r"^(окажи\s+|нужна\s+|надо\s+|дай\s+)?(перв(ая|ую|ой)\s+)?(медицинск\w*\s+)?помощь(\s+человеку)?$|"
         r"^первая медицинск\w*$|^(нужна\s+)?скорая помощь$|^человеку плохо$|^помоги человеку$",
         "Что случилось? Расскажи, что с человеком — и что есть под рукой."),
        ("Помощь животным",
         r"^(помощь|помоги|помочь)\s+(животн\w*|собак\w*|кошк\w*|коту|псу|скотин\w*|корове|козе|птице)$|"
         r"^ветеринарн\w*\s+помощь$|^животному плохо$",
         "Что с животным и какое оно? Опиши, что случилось и что есть под рукой."),
        ("Добыча еды и охота",
         r"(надо|нужно|хочу|как)\s+(добыть|убить|поймать|завалить|подстрелить)\s+"
         r"(зверя|олен\w*|кабан\w*|дич\w*|птиц\w*|рыб\w*|ед\w*|мяс\w*|кролик\w*|зайц\w*)|"
         r"^нужно (добыть|поймать) ед\w*$|^надо поохотиться$",
         "Кого добываем и что под рукой? Назови, какие материалы и инструменты есть."),
        ("Выживание",
         r"^(выживани\w*|надо выжить|как выжить|я заблудил\w*|потерял\w*\s+в лесу|застрял\w*\s+в лесу)$",
         "Расскажи обстановку: где ты, что случилось и что есть под рукой — помогу по шагам."),
    ]

    def _triage(self, t, raw, device, cfg):
        if len(t.split()) > 5:
            return None   # уже есть детали — пусть отвечает сразу, без переспроса
        for base, rx, q in self._TRIAGE:
            if re.search(rx, t):
                self._ask_more(device, "triage", {"base": base}, ttl=5 * 60)
                return R(q, "triage_ask", expect_reply=True, raw=True)
        return None

    def _kb(self, t, raw, device, cfg):
        llm = self._llm_fn(cfg)
        code = obd.find_code(raw)
        if code and (re.search(r"ошибк|код|чек|check|obd|машин|авто|расшифр|помилк|значит", t) or
                     re.fullmatch(r"[pbcu]\d{4}", t.replace(" ", ""))):
            return R(obd.explain(code), "obd")
        if re.search(r"резист|конденс|кондер", t):
            ans = kb.resistor_colors(t) or kb.smd_code(t)
            if ans:
                return R(ans, "component_code")
        b = kb.base_named(t)
        if b or re.search(r"\b(в базе|по базе|в базах|в моих документах|в документах|в моих файлах|у базі)\b", t):
            try:
                ans = kb.docs_answer(t, llm, base=b, strict=True)
            except services.LLMBusy:
                ans = None
            return R(ans or "В базах ничего не нашёл. Загрузить файлы можно на странице Каспера, раздел «Базы».",
                     "kb_docs", raw=bool(ans))
        lb = kb.list_by(t) if not kb.find_recipe(t) and re.search(r"рецепт|блюд|салат|суп|десерт|выпечк|завтрак|напит|заготов|гарнир|каш|соус|закуск|кухн", t) else None
        if lb:
            tag, names = lb
            if len(names) > 25:
                return R(f"В моей базе {len(names)} рецептов. Например: " + ", ".join(names[:20]) +
                         ". Спроси «какие супы ты знаешь» или «какие салаты».", "kb_list")
            return R(f"Знаю {len(names)}: " + ", ".join(names) + ".", "kb_list")
        m = kb.RX_FROM.search(t)
        if m:
            names = kb.recipes_from(m.group(3) or m.group(4) or "")
            if names:
                return R("Из этого можно приготовить: " + ", ".join(names) + ". Спроси, например: «рецепт " +
                         names[0].lower() + "».", "kb_recipe_from")
        if kb.RX_RECIPE_Q.search(t) or kb.RX_ING.search(t):
            r = kb.find_recipe(t)
            if r:
                try:
                    return R(kb.recipe_answer(r, t, llm), "kb_recipe")
                except services.LLMBusy:
                    return R(kb.recipe_answer(r, t, None), "kb_recipe")
            if llm and re.search(r"рецепт|ингредиент|как приготовить|пропорци|інгредієнт|як приготувати", t):
                try:
                    ans = llm(f"Вопрос: {raw}\nОтветь коротко для озвучки: ингредиенты с количеством и кратко шаги. "
                              "Без markdown.")
                    return R("В моей базе такого рецепта нет, по общим знаниям: " + ans.strip(), "kb_recipe_llm",
                             raw=True)
                except services.LLMBusy:
                    pass
        if kb.RX_MED.search(t) and (kb.find_drug(t) or re.search(r"препарат|лекарств|таблетк|ліки|ліків", t)):
            if not llm:
                return R("Чтобы рассказать про лекарство, нужен умный режим: инструкции на английском, "
                         "я их пересказываю. Добавь ключ ИИ в настройках Каспера.", "kb_med_nollm")
            try:
                ans = kb.med_answer(t, llm)
            except services.LLMBusy:
                return R(BUSY_QUOTA, "kb_med_busy")
            if ans:
                return R(ans, "kb_med", raw=True)
        return None

    def _kb_auto(self, t, raw, device, cfg):
        """Вопрос без явной команды: если он хорошо совпал со своими базами — отвечаем по ним."""
        llm = self._llm_fn(cfg)
        try:
            ans = kb.docs_answer(t, llm, strict=False)
        except services.LLMBusy:
            return None
        if ans:
            return R(ans, "kb_auto", raw=True)
        # своих баз не хватило — ищем в больших офлайн-базах (офлайн-Википедия и пр.)
        try:
            if zim.available():
                zans = zim.answer(t, llm)
                if zans:
                    return R(zans, "zim", raw=True)
        except Exception:
            pass
        return None

    # ---------------- карты и маршруты (Google Maps) ----------------
    def _nav(self, t, raw, device, cfg):
        m = re.match(r"^(?:запомни|сохрани|запиши)?\s*(?:мой\s+)?адрес\s+(дома|работы|офиса|дачи|мамы|родителей)"
                     r"\s+(?:это\s+)?(.+)$", t)
        if m:
            key = {"дома": "дом", "работы": "работа", "офиса": "работа", "дачи": "дача"}.get(m.group(1), m.group(1))
            addr = m.group(2).strip()
            c = dict(kcfg.get())
            places = dict(c.get("places") or {})
            places[key] = addr
            c["places"] = places
            kcfg.save(c)
            return R(f"Запомнил адрес «{key}»: {addr}.", "nav_place")
        m = re.match(r"^(?:проложи|построй|сделай)?\s*(?:маршрут|дорогу|путь)\s+(?:до|к|ко|в|на)\s+(.+)$", t) or \
            re.match(r"^(?:как (?:доехать|добраться|дойти|проехать)|навигатор|веди|поехали|отвези меня|едем)"
                     r"\s+(?:до|к|ко|в|на)?\s*(.+)$", t)
        if m:
            mode = "driving"
            if re.search(r"\b(пешком|дойти)\b", t):
                mode = "walking"
            elif re.search(r"\b(на транспорте|на автобусе|на метро|общественн\w*)", t):
                mode = "transit"
            dest = re.sub(r"\b(пешком|на машине|на транспорте|на автобусе|на метро|общественным транспортом)\b", "",
                          m.group(1)).strip()
            dest = self._place(dest, cfg)
            if not dest:
                return None
            q = urllib.parse.quote(dest)
            mm = {"driving": "d", "walking": "w", "transit": "r"}[mode]
            a = {"type": "url", "url": f"https://www.google.com/maps/dir/?api=1&destination={q}&travelmode={mode}",
                 "app_url": f"google.navigation:q={q}&mode={mm}" if mode != "transit" else "",
                 "pkg": "com.google.android.apps.maps"}
            return self._url_reply(f"Прокладываю маршрут: {dest}.", a, device, "nav_route")
        m = re.match(r"^(?:покажи на карте|найди на карте|покажи где|где находится|где находятся)\s+(.+)$", t) or \
            re.match(r"^(?:где )?(ближайш\w* .+)$", t)
        if m:
            dest = self._place(m.group(1).strip(), cfg)
            q = urllib.parse.quote(dest)
            a = {"type": "url", "url": f"https://www.google.com/maps/search/?api=1&query={q}",
                 "app_url": f"geo:0,0?q={q}", "pkg": "com.google.android.apps.maps"}
            return self._url_reply(f"Показываю на карте: {dest}.", a, device, "nav_map")
        return None

    def _alerts(self, t, raw, device, cfg):
        try:
            return alerts.handle(self, t, raw, device, cfg)
        except Exception as e:
            log.warning("alerts: %s", e)
            return None

    def _hours(self, t, raw, device, cfg):
        return hours.handle(self, t, raw, device, cfg)

    def _msgs(self, t, raw, device, cfg):
        try:
            return msgs.handle(self, t, raw, device, cfg)
        except Exception as e:
            log.warning("msgs: %s", e)
            return None

    def _shop(self, t, raw, device, cfg):
        res = shop.handle(t, device)
        if not res:
            return None
        say, url, intent = res
        if not url:
            return R(say, intent, expect_reply=True)
        if device.startswith("phone") or device.startswith("pc"):
            return R(say, intent, action={"type": "url", "url": url})
        return R(say.replace(" Выбирайте.", "") + " Открыть сайт могу на телефоне или компьютере — скажите это там.",
                 intent)

    def _place(self, dest, cfg):
        places = cfg.get("places") or {}
        d = dest.strip(" .,!?")
        alias = {"дом": "дом", "домой": "дом", "дома": "дом", "работа": "работа", "работу": "работа",
                 "работе": "работа", "офис": "работа", "дача": "дача", "дачу": "дача"}
        return places.get(alias.get(d, d), d)

    def _url_reply(self, say, a, device, intent):
        if device.startswith("phone") or device.startswith("pc"):
            return R(say, intent, action=a)
        return R(say + " Открыть карту могу на телефоне или компьютере.", intent)

    def _open(self, t, raw, device, cfg):
        res = skills.open_command(t, device)
        if not res:
            return None
        if not device.startswith("phone") and not device.startswith("pc"):
            return R("Открывать приложения я умею на телефоне и компьютере.", "open_not_here")
        return R(**res)

    # ---------------- полезное ----------------
    def _skills(self, t, raw, device, cfg):
        uk = self.lang == "uk"
        if skills.is_briefing(t):
            return R(skills.briefing(self.store, cfg, self.lang), "briefing")
        if skills.is_currency(t):
            try:
                return R(skills.currency(t), "currency")
            except Exception:
                return R("Не получилось узнать курс. Похоже, нет связи с НБУ.", "currency_error")
        if skills.is_news(t):
            try:
                return R(skills.news(self.lang, cfg), "news", raw=True)
            except Exception:
                return R("Не получилось загрузить новости.", "news_error")
        raw_norm = normalize(lang_uk.prep(raw))
        tr = skills.parse_translate(raw_norm)
        if tr:
            code, name, text = tr
            try:
                out = skills.translate(text, code, name, cfg, self.llm, self.lang)
            except Exception:
                return R("Не получилось перевести. Похоже, нет связи с интернетом.", "translate_error")
            return R(out, "translate", lang=code, raw=True)
        val = skills.calc(raw, uk)
        if val is not None:
            return R(skills.say_number(val), "calc")
        return None

    # ------------------------------------------------------------
    def due_reminders(self, device):
        now = datetime.now()
        out = []
        for rid, due, text in self.store.due_for(device, now.timestamp()):
            d = datetime.fromtimestamp(due)
            late = (now - d).total_seconds() > 120
            say = (f"Напоминание на {say_time(d)}: {text}." if late else f"Напоминаю: {text}.")
            out.append({"id": rid, "say": say, "text": text, "due": due})
        return out
