# -*- coding: utf-8 -*-
"""Работает ли сейчас: отделения Новой почты, магазины, аптеки, банки и т.п. (город — config: city).

Источники (без ключей):
  • Новая почта — открытый справочник api.novaposhta.ua (getWarehouses): график, статус отделения;
  • остальное — карта OpenStreetMap (Overpass API): часы работы opening_hours и адрес.
Во время воздушной тревоги Каспер добавляет предупреждение: заведения могут временно закрываться.
"""
import json
import logging
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

import config as kcfg

log = logging.getLogger("kasper.hours")

NP_URL = "https://api.novaposhta.ua/v2.0/json/"
OVERPASS = ["https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter"]
UA = {"User-Agent": "KasperServer/1.0 (personal voice assistant)"}
DAYS = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]
DAY_RU = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
EN_DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

_cache = {}


def _cached(key, ttl, fn):
    v = _cache.get(key)
    if v and time.time() - v[0] < ttl:
        return v[1]
    r = fn()
    _cache[key] = (time.time(), r)
    return r


# ------------------------------------------------------------------ opening_hours (OSM)
def _mins(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def parse_oh(s):
    """Упрощённый разбор OSM opening_hours → {день(0-6): [(с, до) в минутах]}. None — не разобрали."""
    if not s:
        return None
    s = s.strip()
    if s in ("24/7", "Mo-Su 00:00-24:00"):
        return {d: [(0, 1440)] for d in range(7)}
    week = {}
    for part in s.split(";"):
        part = part.strip()
        if not part or part.startswith("PH") or part.startswith("SH"):
            continue
        m = re.match(r"^((?:(?:Mo|Tu|We|Th|Fr|Sa|Su)(?:\s*-\s*(?:Mo|Tu|We|Th|Fr|Sa|Su))?\s*,?\s*)+)?(.*)$", part)
        dpart, tpart = (m.group(1) or "").strip(), (m.group(2) or "").strip()
        days = set()
        if dpart:
            for chunk in re.split(r"\s*,\s*", dpart.strip(", ")):
                if "-" in chunk:
                    a, b = [DAYS.index(x.strip()) for x in chunk.split("-")]
                    i = a
                    while True:
                        days.add(i)
                        if i == b:
                            break
                        i = (i + 1) % 7
                elif chunk.strip() in DAYS:
                    days.add(DAYS.index(chunk.strip()))
        else:
            days = set(range(7))
        if re.match(r"^(?:off|closed)$", tpart, re.I):
            for d in days:
                week[d] = []
            continue
        ranges = []
        for a, b in re.findall(r"(\d{1,2}:\d\d)\s*-\s*(\d{1,2}:\d\d)", tpart):
            ranges.append((_mins(a), _mins(b)))
        if not ranges:
            if tpart:
                return None
            continue
        for d in days:
            week[d] = ranges
    return week or None


def status(week, now=None):
    """('open', до_минут) | ('closed', (через_дней, с_минут)) | None"""
    if week is None:
        return None
    now = now or datetime.now()
    d, cur = now.weekday(), now.hour * 60 + now.minute
    if week.get(d) == [(0, 1440)]:
        return ("open24",)
    for a, b in week.get(d, []):
        if (a <= cur < b) or (b <= a and cur >= a):
            return ("open", b if b > a else b + 1440)
    for a, b in week.get((d - 1) % 7, []):        # работа через полночь со вчера
        if b <= a and cur < b:
            return ("open", b)
    for k in range(0, 8):
        for a, b in sorted(week.get((d + k) % 7, [])):
            if k > 0 or a > cur:
                return ("closed", (k, a))
    return ("closed", None)


def fmt_m(m):
    m %= 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def say_status(st):
    if st is None:
        return "график неизвестен"
    if st[0] == "open24":
        return "открыто круглосуточно"
    if st[0] == "open":
        return f"открыто до {fmt_m(st[1])}"
    nxt = st[1]
    if not nxt:
        return "закрыто"
    k, a = nxt
    day = "" if k == 0 else (" завтра" if k == 1 else f" в {DAY_RU[(datetime.now().weekday() + k) % 7]}")
    return f"закрыто, откроется{day} в {fmt_m(a)}"


def today_str(week):
    r = week.get(datetime.now().weekday(), [])
    if r == [(0, 1440)]:
        return "круглосуточно"
    return ", ".join(f"{fmt_m(a)}–{fmt_m(b)}" for a, b in r) if r else "выходной"


# ------------------------------------------------------------------ Новая почта
def np_warehouses(city):
    def load():
        cfg = kcfg.get()
        body = {"apiKey": cfg.get("np_api_key", ""), "modelName": "Address", "calledMethod": "getWarehouses",
                "methodProperties": {"CityName": city, "Limit": "1000", "Page": "1"}}
        req = urllib.request.Request(NP_URL, data=json.dumps(body).encode(), headers={
            "Content-Type": "application/json", **UA})
        with urllib.request.urlopen(req, timeout=20) as r:
            j = json.loads(r.read().decode("utf-8", "replace"))
        if not j.get("success"):
            raise RuntimeError("; ".join(j.get("errors") or ["ошибка справочника"]))
        return j.get("data") or []
    return _cached(("np", city), 6 * 3600, load)


def np_week(w):
    sch = w.get("Schedule") or {}
    week = {}
    for i, d in enumerate(EN_DAYS):
        v = sch.get(d, "-")
        m = re.match(r"(\d{1,2}:\d\d)-(\d{1,2}:\d\d)", v or "")
        week[i] = [(_mins(m.group(1)), _mins(m.group(2)))] if m else []
    return week


def np_answer(city, number=None):
    ws = [w for w in np_warehouses(city) if w.get("CategoryOfWarehouse") in ("Branch", "Store", "DropOff")]
    if number:
        w = next((w for w in ws if str(w.get("Number")) == str(number)), None)
        if not w:
            allw = np_warehouses(city)
            w = next((x for x in allw if str(x.get("Number")) == str(number)), None)
            if w and w.get("CategoryOfWarehouse") == "Postomat":
                return f"№{number} ({city}) — это почтомат ({w.get('ShortAddressRu') or w.get('ShortAddress')})."
        if not w:
            return f"Не нашёл отделение Новой почты №{number} ({city})."
        addr = (w.get("ShortAddressRu") or w.get("ShortAddress") or "").replace(city + ", ", "")
        if (w.get("WarehouseStatus") or "Working") != "Working":
            return f"Отделение №{number} ({addr}) сейчас не работает по данным Новой почты."
        week = np_week(w)
        return f"Новая почта №{number} ({addr}): {say_status(status(week))}. Сегодня {today_str(week)}."
    total = len(ws)
    open_now = [w for w in ws if (w.get("WarehouseStatus") or "Working") == "Working"
                and (status(np_week(w)) or ("closed",))[0] in ("open", "open24")]
    return (f"Новая почта, {city}: сейчас по графику открыто отделений — {len(open_now)} из {total}. "
            "Назовите номер отделения — скажу точно.")


# ------------------------------------------------------------------ OpenStreetMap
CATEGORIES = [
    (r"аптек\w*", '["amenity"="pharmacy"]', "аптеки"),
    (r"банкомат\w*", '["amenity"="atm"]', "банкоматы"),
    (r"банк\w*|отделени\w+ банк\w*", '["amenity"="bank"]', "банки"),
    (r"заправк\w*|азс", '["amenity"="fuel"]', "заправки"),
    (r"супермаркет\w*|продуктов\w*|магазин\w*|гастроном\w*", '["shop"~"supermarket|convenience"]', "магазины"),
    (r"кафе|кофейн\w*", '["amenity"="cafe"]', "кафе"),
    (r"ресторан\w*", '["amenity"="restaurant"]', "рестораны"),
    (r"больниц\w*|поликлиник\w*|клиник\w*", '["amenity"~"hospital|clinic"]', "клиники"),
    (r"почт\w*(?! нов)|укрпочт\w*|укрпошт\w*", '["amenity"="post_office"]', "почта"),
    (r"рын\w*|базар\w*", '["amenity"="marketplace"]', "рынки"),
    (r"парикмахерск\w*|барбершоп\w*", '["shop"="hairdresser"]', "парикмахерские"),
    (r"шиномонтаж\w*|сто\b|автосервис\w*", '["shop"~"car_repair|tyres"]', "автосервисы"),
]
LETTERS = {"и": "[иіїы]", "і": "[иіїы]", "ы": "[иыі]", "е": "[еєэії]", "э": "[еєэ]", "є": "[еєэ]", "ё": "[её]",
           "г": "[гґ]", "ї": "[иіїы]", "'": ".?", "’": ".?",
           # в украинских названиях часто мягкий знак там, где в русских его нет: Киевская → Київська
           "с": "сь?", "н": "нь?", "т": "ть?", "л": "ль?", "д": "дь?", "з": "зь?", "ц": "ць?"}


def name_rx(s):
    s = re.sub(r"[^\w\s'’-]", "", s.lower()).strip()
    return "".join(LETTERS.get(ch, re.escape(ch)) for ch in s)


def overpass(q):
    last = None
    for url in OVERPASS:
        try:
            req = urllib.request.Request(url, data=("data=" + urllib.parse.quote(q)).encode(), headers=UA)
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8", "replace")).get("elements") or []
        except Exception as e:
            last = e
    raise RuntimeError(f"карта не отвечает: {last}")


def osm_find(city, filt=None, name=None, street=None):
    parts = [f'area["name"="{city}"]["place"~"city|town"]->.a;']
    sel = "nwr(area.a)"
    if filt:
        sel += filt
    if name:
        rx = name_rx(name)
        sel += f'["name"~"(^|[ «\\"-]){rx}",i]'
    if street:
        # у многих заведений на карте нет адреса — ищем рядом с самой улицей (до 150 м)
        srx = name_rx(street[:max(4, len(street) - 2)])
        parts.append(f'way(area.a)["highway"]["name"~"(^|[ -]){srx}",i]->.s;')
        sel = sel.replace("nwr(area.a)", "nwr(area.a)(around.s:150)")
    q = "[out:json][timeout:25];" + "".join(parts) + sel + ";out tags center 60;"
    return _cached(("osm", q), 6 * 3600, lambda: overpass(q))


def osm_answer(city, what, cat, name, street):
    els = osm_find(city, cat[1] if cat else None, name, street)
    title = name or (cat[2] if cat else what)
    if not els:
        return f"Не нашёл на карте «{title}» ({city})" + (f" на улице {street}" if street else "") + "."
    items = []
    for e in els:
        tg = e.get("tags") or {}
        addr = " ".join(x for x in (tg.get("addr:street", ""), tg.get("addr:housenumber", "")) if x)
        addr = re.sub(r"^(?:вулиця|вул\.|проспект|просп\.)\s+", "", addr)
        if not addr and street:
            addr = f"возле ул. {street}"
        week = parse_oh(tg.get("opening_hours"))
        items.append((tg.get("name") or title, addr, week, status(week)))
    known = [i for i in items if i[3] is not None]
    opened = [i for i in known if i[3][0] in ("open", "open24")]
    if len(items) <= 3:
        lines = [f"{n}{', ' + a if a else ''}: {say_status(st)}" + (f" (сегодня {today_str(w)})" if w else "")
                 for n, a, w, st in items]
        return ". ".join(lines) + "."
    s = f"{title.capitalize()}, {city}: нашёл {len(items)}, график известен у {len(known)}, сейчас открыто {len(opened)}."
    pick = (opened or known)[:3]
    if pick:
        s += " Например: " + "; ".join(f"{n}{', ' + a if a else ''} — {say_status(st)}" for n, a, w, st in pick) + "."
    s += " Назовите улицу — скажу точнее."
    return s


# ------------------------------------------------------------------ голос
Q_PATTERNS = [
    r"^(?:а\s+)?(?:сейчас\s+)?(?:работает ли|работают ли|открыт[аоы]? ли|до скольки (?:работает|работают|открыт\w*)|"
    r"во сколько (?:открывается|закрывается|открываются|закрываются)|когда (?:открывается|закрывается|откроется|закроется)|"
    r"график работы|режим работы|часы работы|время работы)\s+(?:сейчас\s+)?(.+)$",
    r"^(?:а\s+)?(.+?)\s+(?:сейчас\s+)?(?:работает|работают|открыт[аоы]?)(?:\s+сейчас)?(?:\s+или нет)?$",
    r"^(?:какие|где|что)\s+(.+?)\s+(?:сейчас\s+)?(?:открыт\w*|работают)(?:\s+сейчас)?$",
]
NOT_PLACES = r"\b(?:телевизор\w*|компьютер\w*|ноутбук\w*|интернет\w*|свет|электричеств\w*|сервер\w*|каспер\w*|" \
             r"телефон\w*|микрофон\w*|приложени\w*|программ\w*|часы|будильник\w*|колонк\w*|вайфай|wi-fi|он|она|оно|они)\b"


def handle(brain, t, raw, device, cfg):
    R = brain.R
    target = None
    for rx in Q_PATTERNS:
        m = re.match(rx, t)
        if m:
            target = m.group(1).strip(" ?.!")
            break
    if not target or re.search(NOT_PLACES, target):
        return None
    city = cfg.get("city_hours") or "Житомир"
    alert = ""
    try:
        import alerts
        if alerts.ALERTS.is_on(cfg):
            alert = (" ⚠️ Сейчас воздушная тривога: во время тревоги заведения и отделения могут временно "
                     "закрываться — это решает каждое само.")
    except Exception:
        pass
    try:
        if re.search(r"\bнов\w* почт\w*|\bнп\b|\bnova ?poshta\b", target):
            num = re.search(r"(?:отделени\w*|номер|№|n)?\s*(\d{1,5})\b", target)
            return R(np_answer(city, num.group(1) if num else None) + alert, "hours_np", raw=True)
        street = None
        ms = re.search(r"\s+(?:на|возле|около|у|по)\s+(?:улиц\w+\s+|проспект\w*\s+|площад\w*\s+)?(.+)$", target)
        what = target
        if ms:
            street, what = ms.group(1).strip(), target[:ms.start()].strip()
        what = re.sub(r"^(?:ближайш\w+|сейчас)\s+", "", what).strip()
        mg = re.match(r"^(?:магазин\w*|супермаркет\w*|аптек\w*|банк\w*|отделени\w*|кафе|ресторан\w*)\s+(.+)$", what)
        if mg and not any(re.fullmatch(c[0], mg.group(1)) for c in CATEGORIES):
            what = mg.group(1).strip(" «»\"")          # «магазин АТБ» → ищем по названию «АТБ»
        cat = next((c for c in CATEGORIES if re.fullmatch(c[0], what)), None)
        name = None if cat else what
        if not cat and len(what) < 2:
            return None
        return R(osm_answer(city, what, cat, name, street) + alert, "hours_osm", raw=True)
    except Exception as e:
        log.warning("hours: %s", e)
        return R(f"Не получилось узнать график: {str(e)[:80]}. Попробуйте ещё раз через минуту.", "hours_err")
