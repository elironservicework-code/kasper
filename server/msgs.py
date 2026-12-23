# -*- coding: utf-8 -*-
"""Сообщения из мессенджеров: Telegram, Viber, WhatsApp, Work.ua и др.

Откуда берутся:
  1) телефон с Каспером пересылает уведомления о новых сообщениях (только если пользователь
     сам включил это в приложении). Так работают Viber, Work.ua, WhatsApp и любые другие приложения;
  2) по желанию — прямое подключение к своему Telegram (Telethon, модуль tg.py): так видны и группы
     без звука, в которых уведомлений нет (например «Житомир повестки»).

Хранятся только последние N часов (по умолчанию 72), потом удаляются сами.
Ответить можно только через подтверждение «да».
"""
import re
import sqlite3
import threading
import time
from datetime import datetime

import config as kcfg

APPS = {
    "telegram": "Телеграм", "viber": "Вайбер", "whatsapp": "Ватсап", "workua": "Work.ua",
    "signal": "Сигнал", "messenger": "Мессенджер", "instagram": "Инстаграм", "sms": "СМС", "olx": "OLX",
}
APP_WORDS = [
    (r"телеграм\w*|телеге|телега|телегу|тг", "telegram"),
    (r"вайбер\w*|вибер\w*", "viber"),
    (r"ватсап\w*|вотсап\w*|whatsapp", "whatsapp"),
    (r"ворк\s*юа|ворк\s*уа|work\s*ua|ворку\w*|ворк\w*", "workua"),
    (r"сигнал\w*", "signal"),
    (r"смс|эсэмэс\w*|sms", "sms"),
    (r"инстаграм\w*|инсте|инсту", "instagram"),
    (r"мессенджер\w*", "messenger"),
    (r"олх|olx", "olx"),
]

# что ищем в группах «обстановки»
CATS = {
    "tcc": ("ТЦК и военные",
            r"тцк|тцк|ттк|военкомат\w*|воєнком\w*|военн\w*|військов\w*|зелен\w*|зелён\w*|олив\w*|пиксел\w*|піксел\w*|"
            r"повестк\w*|повістк\w*|бус\w*|бусик\w*|мобил\w*|мобіл\w*|вручают|вручають|пакуют|пакують|ловят|ловлять|"
            r"блокпост\w*|облав\w*|рейд\w*|патруль тцк"),
    "police": ("полиция",
               r"полиц\w*|поліц\w*|копы|копи|мент\w*|мусора|мусоров|мусорам|синие|сині|синих|синим|синими|патрул\w*|экипаж\w*|екіпаж\w*|"
               r"мигалк\w*|проверк\w* документ\w*|перевірк\w* документ\w*|пп\b|гаи|даі"),
}
# Смайлы, которыми в группах обозначают полицию и ТЦК
EMO = {
    "police": "🍆🔵💙🟦🚓🚔👮🫐",
    "tcc": "🟢💚🟩🫒🐸🪖🥒🌲",
}
# Слова, которыми называют и тех, и других (в вопросе и в сообщениях) — значит «обе категории»
BOTH = r"пид[ао]р\w*|підор\w*|пидарас\w*|пидорас\w*|оборотн\w*"
# «Погода» = обстановка. Значения по умолчанию, можно поменять в config: weather_codes
WEATHER = [
    ("calm",   "☀🌞🌝😎", r"\b(?:солнц\w*|сонц\w*|солнечн\w*|сонячн\w*|ясно|ясн\w+ погод\w*)\b"),
    ("cloudy", "🌤⛅🌥☁🌫", r"\b(?:облачн\w*|хмарн\w*|пасмурн\w*|туман\w*)\b"),
    ("rain",   "🌧🌦☔💧🌂", r"\b(?:дожд\w*|дощ\w*|ливен\w*|злива\w*|мокро)\b"),
    ("storm",  "⛈🌩⚡🌪🌀", r"\b(?:гроз\w*|бур\w*|шторм\w*|ураган\w*|молни\w*|блискавк\w*)\b"),
]
WEATHER_SAY = {"calm": "солнце — обычно чисто", "cloudy": "облачно — обычно неспокойно",
               "rain": "дождь — обычно стоят, проверяют", "storm": "гроза — обычно облава"}
WEATHER_NAMES = {"calm": "солнце", "cloudy": "облачно", "rain": "дождь", "storm": "гроза"}


def weather_say(cfg, key):
    """Расшифровка «погоды»: своя (пользователь сказал голосом) или обычная."""
    own = (cfg.get("weather_codes") or {}).get(key)
    return f"{WEATHER_NAMES[key]} — {own}" if own else WEATHER_SAY[key]
DEFAULT_GROUPS = ["Житомир повістки"]


def weather_of(text):
    for key, emo, rx in WEATHER:
        if any(e in text for e in emo) or re.search(rx, text.lower()):
            return key
    return None


def kinds_of(text):
    tl = text.lower()
    k = [c for c in ("tcc", "police") if re.search(CATS[c][1], tl) or any(e in text for e in EMO[c])]
    if not k and re.search(BOTH, tl):
        k = ["tcc", "police"]
    return k


CLEAR = r"\b(?:чисто|чист|уехал\w*|поехал\w*|поїхал\w*|уехали|поехали|поїхали|нет\s+никого|нема\w*|немає|пусто|ушли|пішли|снялись)\b"

_db = None
_lock = threading.Lock()


def db():
    global _db
    if _db is None:
        _db = sqlite3.connect(kcfg.DATA + "/messages.db", check_same_thread=False)
        _db.executescript("""
            CREATE TABLE IF NOT EXISTS msgs(
                id INTEGER PRIMARY KEY, ts REAL, device TEXT, app TEXT, chat TEXT, sender TEXT,
                text TEXT, grp INTEGER DEFAULT 0, src TEXT DEFAULT 'notif', read INTEGER DEFAULT 0,
                UNIQUE(app, chat, sender, text, ts));
            CREATE INDEX IF NOT EXISTS msgs_ts ON msgs(ts);
        """)
        _db.commit()
    return _db


def _q(sql, args=(), commit=False):
    with _lock:
        cur = db().execute(sql, args)
        if commit:
            db().commit()
        return cur.fetchall()


def enabled(cfg):
    return bool(cfg.get("msg_on"))


def keep_hours(cfg):
    try:
        return max(1, min(24 * 14, int(cfg.get("msg_keep_hours") or 72)))
    except Exception:
        return 72


def app_key(pkg, label=""):
    p = (pkg or "").lower() + " " + (label or "").lower()
    for k, rx in (("telegram", r"telegram|challegram|nekogram"), ("viber", "viber"), ("whatsapp", "whatsapp"),
                  ("workua", r"work\.?ua|workua"), ("signal", r"signal"), ("messenger", r"facebook\.orca|messenger"),
                  ("instagram", "instagram"), ("sms", r"\bmms\b|messaging|\.sms|mms"), ("olx", "olx")):
        if re.search(rx, p):
            return k
    return (pkg or "app").split(".")[-1][:20]


def add(device, items, cfg):
    """items: [{pkg, label, chat, sender, text, ts, group}] — с телефона."""
    if not enabled(cfg):
        return 0
    n = 0
    for it in items[:200]:
        text = str(it.get("text") or "").strip()[:2000]
        if not text:
            continue
        app = app_key(it.get("pkg"), it.get("label"))
        chat = str(it.get("chat") or it.get("sender") or "")[:120]
        sender = str(it.get("sender") or "")[:120]
        ts = float(it.get("ts") or time.time())
        if ts > 1e12:
            ts /= 1000
        try:
            _q("INSERT OR IGNORE INTO msgs(ts,device,app,chat,sender,text,grp,src) VALUES(?,?,?,?,?,?,?,?)",
               (round(ts), device, app, chat, sender, text, 1 if it.get("group") else 0, it.get("src") or "notif"),
               commit=True)
            n += 1
        except Exception:
            pass
    purge(cfg)
    return n


def purge(cfg):
    _q("DELETE FROM msgs WHERE ts < ?", (time.time() - keep_hours(cfg) * 3600,), commit=True)


def wipe():
    _q("DELETE FROM msgs", commit=True)


def count():
    return _q("SELECT COUNT(*) FROM msgs")[0][0]


# ---------------------------------------------------------------- поиск
def _like(s):
    return "%" + s.replace("%", "") + "%"


def _stem(w):
    w = w.lower()
    return w[:max(3, len(w) - 2)] if len(w) > 4 else w


def find_chat(name, app=None, since=None):
    """Самый подходящий чат по названию (по словам, без окончаний)."""
    words = [_stem(w) for w in re.findall(r"\w+", name.lower()) if len(w) > 1]
    if not words:
        return None
    rows = _q("SELECT DISTINCT app, chat FROM msgs" + (" WHERE app=?" if app else ""), (app,) if app else ())
    best, score = None, 0
    for a, c in rows:
        cl = (c or "").lower()
        s = sum(1 for w in words if w in cl)
        if s > score:
            best, score = (a, c), s
    if best and score >= max(1, (len(words) + 1) // 2):
        return best
    return None


def recent(app=None, chat=None, sender=None, hours=24, limit=50, unread=False):
    sql, args = "SELECT id,ts,app,chat,sender,text,grp,device FROM msgs WHERE ts>=?", [time.time() - hours * 3600]
    if app:
        sql += " AND app=?"; args.append(app)
    if chat:
        sql += " AND chat=?"; args.append(chat)
    if unread:
        sql += " AND read=0"
    sql += " ORDER BY ts DESC LIMIT ?"; args.append(limit if not sender else 2000)
    rows = _q(sql, args)
    if sender:
        # SQLite не умеет сравнивать кириллицу без учёта регистра — сравниваем сами, по основе слов
        words = [_stem(w) for w in re.findall(r"\w+", sender.lower()) if len(w) > 1]
        rows = [r for r in rows if words and all(w in ((r[4] or "") + " " + (r[3] or "")).lower().replace("ё", "е")
                                                 for w in words)][:limit]
    return rows


def mark_read(ids):
    if ids:
        _q("UPDATE msgs SET read=1 WHERE id IN (%s)" % ",".join("?" * len(ids)), ids, commit=True)


def ago(ts):
    m = int((time.time() - ts) // 60)
    if m < 1:
        return "только что"
    if m < 60:
        return f"{m} мин назад"
    h = m // 60
    return f"{h} ч {m % 60} мин назад" if m % 60 else f"{h} ч назад"


def hhmm(ts):
    return datetime.fromtimestamp(ts).strftime("%H:%M")


# ---------------------------------------------------------------- голосовые команды
def _app_in(t):
    for rx, key in APP_WORDS:
        m = re.search(r"\b(?:в|во|на|из|с)?\s*(?:" + rx + r")\b", t)
        if m:
            return key, (t[:m.start()] + " " + t[m.end():]).strip()
    return None, t


def _hours(t, default):
    m = re.search(r"за (?:последн\w+ )?(\d+)?\s*(час\w*|минут\w*|сутк\w*|день|дня)", t)
    if not m:
        return default
    n = int(m.group(1) or 1)
    u = m.group(2)
    if u.startswith("мин"):
        return max(0.25, n / 60)
    if u.startswith("сут") or u.startswith("д"):
        return 24 * n
    return n


def _clean(s):
    return re.sub(r"\s+", " ", s).strip(" .,!?:")


def _say_rows(rows, with_chat=True):
    out = []
    for _, ts, app, chat, sender, text, grp, _d in rows:
        who = sender or chat
        if grp and with_chat and chat and sender and sender != chat:
            who = f"{sender} в группе «{chat}»"
        elif with_chat and chat and not sender:
            who = chat
        out.append(f"{who} ({APPS.get(app, app)}, {ago(ts)}): {text[:300]}")
    return "\n".join(out)


def situation(cfg, t, llm=None, tg=None):
    """«Где видели ТЦК / полицию?» — по группам обстановки за последние часы."""
    hours = _hours(t, float(cfg.get("watch_hours") or 3))
    cats = []
    if not re.search(BOTH, t):
        if re.search(CATS["tcc"][1], t) or re.search(r"\bвоен|\bвійськ|\bповест", t):
            cats.append("tcc")
        if re.search(CATS["police"][1], t):
            cats.append("police")
    if not cats:
        cats = ["tcc", "police"]
    groups = [g for g in (cfg.get("watch_groups") or []) if g] or DEFAULT_GROUPS
    rows = []
    for g in groups:
        if tg is not None:
            try:
                tg.fetch_group(g, hours)
            except Exception:
                pass
        ch = find_chat(g)
        if ch:
            rows += recent(app=ch[0], chat=ch[1], hours=hours, limit=400)
    if not rows:
        missing = ", ".join(groups)
        hint = "" if (tg is not None and tg.ready()) else (
            " Если у группы выключен звук, уведомлений с неё нет — подключите Телеграм на странице сервера, "
            "раздел «Сообщения».")
        return f"За последние {fmt_h(hours)} в группах «{missing}» нет сообщений.{hint}"
    hits = []
    for r in sorted(rows, key=lambda r: r[1]):
        text = r[5]
        tl = text.lower()
        all_kinds = kinds_of(text)
        kinds = [c for c in all_kinds if c in cats]
        w = weather_of(text)
        # берём: про нужную категорию; «погоду» и «чисто» без категории (это общая обстановка)
        if kinds or ((w or re.search(CLEAR, tl)) and not all_kinds):
            tag = f" [{weather_say(cfg, w)}]" if w else ""
            hits.append((r[1], kinds, text.strip() + tag))
    if not hits:
        names = " и ".join(CATS[c][0] for c in cats)
        return f"За последние {fmt_h(hours)} в группах не писали про {names.lower()}. Последнее сообщение — {ago(rows[0][1])}."
    hits = hits[-25:]
    lines = [f"{hhmm(ts)} ({ago(ts)}): {txt[:220]}" for ts, _, txt in hits]
    if llm is not None and llm.available(cfg):
        names = ", ".join(CATS[c][0] for c in cats)
        prompt = ("Ниже сообщения из городского чата за последние часы, по времени. "
                  "Обозначения в чате: синие смайлы и 🍆 — полиция; зелёные смайлы — ТЦК и военные; "
                  "погода — уровень опасности (в квадратных скобках — обычное значение). Обозначения в чате бывают "
                  "разные: если в самих сообщениях объясняют, что значит смайл, верь сообщениям, а не скобкам; "
                  "если значение неясно, так и скажи. Грубые прозвища тоже означают "
                  "полицию или ТЦК; в ответе называй их только «полиция» и «ТЦК», без грубых слов. "
                  f"Составь короткую сводку для озвучки: где и когда видели ({names}). "
                  "Сгруппируй по районам и улицам, у каждого места укажи, сколько минут назад было последнее сообщение. "
                  "Если позже написали, что там уже чисто или уехали, так и скажи. Не выдумывай ничего, чего нет "
                  "в сообщениях. Самые свежие — первыми. До 6 предложений.\n\n" + "\n".join(lines))
        try:
            return llm.ask(cfg, [], prompt)
        except Exception:
            pass
    last = hits[-6:][::-1]
    return "Свежие сообщения:\n" + "\n".join(f"{ago(ts)}: {txt[:200]}" for ts, _, txt in last)


def fmt_h(h):
    if h < 1:
        return f"{int(h * 60)} минут"
    h = int(h)
    return "час" if h == 1 else (f"{h} часа" if h in (2, 3, 4) else f"{h} часов")


def handle(brain, t, raw, device, cfg):
    """Голосовые команды про сообщения. Возвращает dict-ответ (через brain.R) или None."""
    R = brain.R
    tg = getattr(brain, "tg", None)

    # список групп «обстановки»
    m = re.match(r"^(?:следи|смотри|отслеживай|мониторь|добавь)\s+(?:за\s+)?(?:группой|группу|чат\w*|канал\w*)\s+(.+)$", t)
    if m:
        g = _clean(m.group(1))
        c = dict(kcfg.get())
        lst = [x for x in (c.get("watch_groups") or []) if x.lower() != g.lower()] + [g]
        c["watch_groups"] = lst[-5:]
        kcfg.save(c)
        extra = "" if enabled(c) or (tg and tg.ready()) else (
            " Чтобы я видел эту группу, включите чтение сообщений в приложении Каспер или подключите Телеграм на "
            "странице сервера.")
        return R(f"Хорошо, слежу за группой «{g}». Спросите: «где видели ТЦК» или «какая обстановка».{extra}",
                 "msg_watch_add")
    m = re.match(r"^(?:не следи|перестань следить|убери)\s+(?:за\s+)?(?:группой|группу)\s+(.+)$", t)
    if m:
        g = _clean(m.group(1)).lower()
        c = dict(kcfg.get())
        c["watch_groups"] = [x for x in (c.get("watch_groups") or []) if g not in x.lower()]
        kcfg.save(c)
        return R("Хорошо, больше не слежу за этой группой.", "msg_watch_del")

    # пользователь объясняет, что значит «погода» в группе: «гроза значит облава»
    m = re.match(r"^(?:в группе\s+|у них\s+|там\s+)?(солнц\w*|сонц\w*|ясно|облачн\w*|хмарн\w*|туман\w*|дожд\w*|дощ\w*|"
                 r"гроз\w*|шторм\w*)\s+(?:значит|означает|это|—|-)\s+(.+)$", t)
    if m:
        w = weather_of(m.group(1))
        if w:
            c = dict(kcfg.get())
            codes = dict(c.get("weather_codes") or {})
            codes[w] = _clean(m.group(2))[:60]
            c["weather_codes"] = codes
            kcfg.save(c)
            return R(f"Запомнил: {WEATHER_NAMES[w]} — {codes[w]}.", "msg_weather_code")

    # обстановка
    # в вопросе — только явные слова (чтобы «где купить зелень» или «вынести мусор» не путались)
    who_rx = (r"тцк|ттк|военкомат\w*|военн\w+|військов\w+|полиц\w*|поліц\w*|мент\w*|мусора|мусоров|мусорам|копы|"
              r"син(?:ие|их|им|ими)|сині|зел[её]н(?:ые|ых|ым|ыми)|зелені|" + BOTH)
    if re.search(r"\b(?:обстановк\w*|ситуаци\w*|положени\w*|погод\w* по (?:тцк|ментам|полиции))\b", t) and re.search(
            r"\b(?:какая|как|что|скажи|расскажи|по|сориентируй|какое|в городе|по городу)\b", t) or \
            re.search(r"\b(?:где|в каких районах|в каком районе|на каких улицах|куда|есть ли|были ли|видели ли|"
                      r"стоят ли|много ли|что по|как там с|как с)\b.*\b(?:видели|стоят|стоит|были|ездят|"
                      r"катаются|ходят|ловят|пакуют|замечены|заметили|встали|работают|раздают|вручают|"
                      r"" + who_rx + r")", t) or \
            re.search(r"^(?:что|как)\s+(?:там\s+)?(?:по|с)\s+(?:" + who_rx + r")", t) or \
            re.search(r"\b(?:спокойно|чисто)\b.*\b(?:в городе|на улиц\w*|в районе)\b", t):
        return R(situation(cfg, t, brain.llm, tg), "msg_situation", raw=True)

    if not (enabled(cfg) or (tg and tg.ready())):
        if re.search(r"\b(?:сообщени\w*|написал\w*|пишут|ответь|прочитай|чат\w*|групп\w*)\b", t) and \
                re.search(r"\b(?:телеграм|вайбер|ватсап|ворк|сообщени|ответь|групп)", t):
            return R("Чтение сообщений выключено. Откройте приложение Каспер на телефоне и нажмите «Читать сообщения». "
                     "Для групп без звука подключите Телеграм на странице сервера.", "msg_off")
        return None

    app, rest = _app_in(t)

    # что пишут в группе / чате
    m = re.match(r"^(?:что|о чем|про что)\s+(?:нового\s+)?(?:пишут|пишет|написали|говорят|обсуждают)\s+(?:в|во)\s+"
                 r"(?:группе|чате|канале)?\s*(.+)$", rest) or \
        re.match(r"^(?:прочитай|покажи|перескажи|расскажи)\s+(?:что\s+в\s+|последние\s+сообщения\s+(?:в|из)\s+)?"
                 r"(?:группе|группы|чате|чата|канале|канала)\s+(.+)$", rest) or \
        re.match(r"^(?:прочитай|покажи|перескажи|расскажи|что\s+(?:пишут|написали)\s+в)\s+(?:последние\s+|свежие\s+)?"
                 r"комментари\w*\s+(?:в|к|из|под)?\s*(?:группе|группы|чате|чата|канале|канала|посту|посте)?\s*(.+)$", rest)
    if m:
        name = _clean(re.sub(r"^(?:комментари\w*|комменты)\s+(?:в|к|из|под)?\s*(?:группе|группы|чате|чата|канале|канала|посту)?\s*",
                             "", _clean(m.group(1))))
        hours = _hours(name, 3)
        name = _clean(re.sub(r"за (?:последн\w+ )?\d*\s*(?:час\w*|минут\w*|сутк\w*|день|дня)", "", name))
        if tg is not None:
            try:
                tg.fetch_group(name, hours)
            except Exception:
                pass
        ch = find_chat(name, app)
        if not ch:
            return R(f"Не нашёл чат «{name}» среди сообщений за последние дни.", "msg_nochat")
        rows = recent(app=ch[0], chat=ch[1], hours=hours, limit=60)
        if not rows:
            return R(f"В «{ch[1]}» за последние {fmt_h(hours)} ничего нового.", "msg_chat_empty")
        if brain.llm.available(cfg) and len(rows) > 5:
            lines = "\n".join(f"{hhmm(r[1])} {r[4] or ''}: {r[5][:300]}" for r in rows[::-1])
            try:
                s = brain.llm.ask(cfg, [], "Перескажи коротко (до 6 предложений, для озвучки), о чём писали в чате "
                                           f"«{ch[1]}». Не выдумывай.\n\n" + lines)
                return R(s, "msg_chat_sum", raw=True)
            except Exception:
                pass
        return R(f"«{ch[1]}», последние сообщения:\n" + _say_rows(rows[:6][::-1], with_chat=False), "msg_chat", raw=True)

    # новые сообщения
    if re.match(r"^(?:какие|есть|что)?\s*(?:новые|непрочитанные|свежие)?\s*(?:сообщения|сообщение|смс)\b", rest) and \
            re.search(r"\b(?:нов|непрочит|свеж|есть|какие|прочитай|что пришло)", t) or \
            re.match(r"^(?:что|кто)\s+(?:пришло|написал|писал|пишет)\b\s*(?:мне)?\s*$", rest) or \
            re.match(r"^(?:прочитай|зачитай|читай)\s+(?:мне\s+)?(?:новые\s+|последние\s+)?(?:сообщения|сообщение)\s*$", rest):
        rows = recent(app=app, hours=24, limit=30, unread=True)
        if not rows:
            return R("Новых сообщений нет." if not app else f"В {APPS[app]}е новых сообщений нет.", "msg_none")
        mark_read([r[0] for r in rows])
        chats = {}
        for r in rows:
            chats.setdefault((r[2], r[3]), []).append(r)
        head = f"Новых сообщений: {len(rows)}, чатов: {len(chats)}."
        parts = []
        for (a, c), rs in list(chats.items())[:5]:
            last = rs[0]
            who = c or last[4]
            more = f" и ещё {len(rs) - 1}" if len(rs) > 1 else ""
            parts.append(f"{who} в {APPS.get(a, a)}: {last[5][:250]}{more}")
        return R(head + "\n" + "\n".join(parts), "msg_new", raw=True)

    # от кого-то
    m = re.match(r"^(?:что|чего)\s+(?:мне\s+)?(?:написал|написала|написали|пишет|прислал\w*)\s+(.+)$", rest) or \
        re.match(r"^(?:прочитай|зачитай|покажи)\s+(?:последнее\s+|последние\s+)?(?:сообщени\w+\s+)?от\s+(.+)$", rest) or \
        re.match(r"^(?:есть\s+)?(?:сообщени\w+|что-нибудь)\s+от\s+(.+)$", rest)
    if m:
        who = _clean(m.group(1))
        rows = recent(app=app, sender=who, hours=72, limit=5)
        if not rows:
            return R(f"От «{who}» сообщений не нашёл.", "msg_from_none")
        mark_read([r[0] for r in rows])
        return R(_say_rows(rows[:3][::-1]), "msg_from", raw=True)

    # найти в сообщениях
    m = re.match(r"^(?:найди|поищи)\s+(?:в\s+)?(?:сообщениях|переписке|чатах)\s+(?:про\s+|о\s+)?(.+)$", rest)
    if m:
        q = _clean(m.group(1))
        words = [_stem(w) for w in q.split() if len(w) > 2]
        sql = "SELECT id,ts,app,chat,sender,text,grp,device FROM msgs WHERE 1=1" + "".join(
            " AND lower(text) LIKE ?" for _ in words) + " ORDER BY ts DESC LIMIT 5"
        rows = _q(sql, [_like(w) for w in words])
        if not rows:
            return R(f"В сообщениях про «{q}» ничего нет.", "msg_find_none")
        return R(_say_rows(rows[::-1]), "msg_find", raw=True)

    # ответить
    m = re.match(r"^(?:ответь|напиши|отправь)\s+(?:сообщение\s+)?(.+?)(?:\s+что|\s*:|\s+текст)\s+(.+)$", rest) or \
        re.match(r"^(?:ответь|напиши)\s+(ему|ей|им)\s+(.+)$", rest)
    if m:
        who, text = _clean(m.group(1)), raw_tail(raw, m.group(2))
        if who in ("ему", "ей", "им"):
            rows = recent(app=app, hours=24, limit=1)
        else:
            rows = recent(app=app, sender=who, hours=72, limit=1)
        if not rows:
            return R(f"Не нашёл недавнюю переписку с «{who}». Отвечать я могу только в чаты, откуда недавно пришло "
                     "сообщение.", "msg_reply_none")
        r = rows[0]
        data = {"app": r[2], "chat": r[3], "text": text, "device": r[7], "src": "notif"}
        brain._ask_more(device, "msg_reply_confirm", data)
        return R(f"Отправить в {APPS.get(r[2], r[2])}, чат «{r[3]}»: «{text}»? Скажите «да» или «нет».",
                 "msg_reply_ask", expect_reply=True)
    return None


def raw_tail(raw, norm_tail):
    """Текст ответа берём из исходной фразы (с заглавными и знаками), если получается."""
    words = norm_tail.split()
    if not words:
        return norm_tail
    i = raw.lower().replace("ё", "е").find(words[0])
    return raw[i:].strip() if i >= 0 else norm_tail


def confirm_reply(brain, data, yes, device):
    R = brain.R
    if not yes:
        return R("Хорошо, не отправляю.", "msg_reply_cancel")
    tg = getattr(brain, "tg", None)
    if data.get("app") == "telegram" and tg is not None and tg.ready():
        try:
            tg.send(data["chat"], data["text"])
            return R("Отправил.", "msg_reply_sent")
        except Exception:
            pass
    target = data.get("device") or device
    act = {"type": "msg_reply", "app": data["app"], "chat": data["chat"], "text": data["text"]}
    if target == device:
        return R("Отправляю.", "msg_reply_sent", action=act)
    brain.push(target, act)
    return R("Отправил через телефон, на который пришло сообщение.", "msg_reply_sent")
