# -*- coding: utf-8 -*-
"""Поиск товаров на сайтах: Пром, Розетка, OLX, Эпицентр, Google Покупки.

Разбирает фразу вроде
  «найди на проме детские машинки на радиоуправлении до 1500 гривен, сначала дешёвые, с бесплатной доставкой»
и собирает ссылку с уже выставленными фильтрами. Страницу открывает телефон/ПК,
а выбирает товар сам пользователь. Последний поиск запоминается, чтобы можно было
уточнить голосом: «а теперь до 1000», «сначала дорогие», «покажи то же на розетке».
"""
import re
import urllib.parse

SITES = {
    "prom": "Пром",
    "rozetka": "Розетка",
    "olx": "OLX",
    "epicentr": "Эпицентр",
    "google": "Google Покупки",
}

SITE_WORDS = [
    (r"пром\w*|prom\w*", "prom"),
    (r"розетк\w*|rozetk\w*", "rozetka"),
    (r"олх|olx|олкс\w*|олике|оликс\w*", "olx"),
    (r"эпицентр\w*|епіцентр\w*|epicentr\w*", "epicentr"),
    (r"гугл\w* покупк\w*|google покупк\w*", "google"),
]

SORT_NAMES = {"cheap": "сначала дешёвые", "expensive": "сначала дорогие", "rating": "по рейтингу",
              "new": "сначала новые"}

# фильтры, которые отправляются в поисковую фразу (их понимают все сайты)
WORD_FILTERS = [
    (r"\bнов(?:ые|ый|ая|ое|ую)\b(?! сначала)", "новий"),
    (r"\bб/у\b|\bб у\b|\bбу\b|\bбывш\w+ в употреблении\b|\bподержанн\w+\b", "вживаний"),
]

last = {}   # device -> dict(query, site, pmin, pmax, sort, free_delivery)


def _num(s):
    s = s.replace(" ", "").replace(",", ".")
    m = re.match(r"(\d+(?:\.\d+)?)\s*(к|тыс\w*|тысяч\w*)?", s)
    if not m:
        return None
    v = float(m.group(1))
    if m.group(2):
        v *= 1000
    return int(v)


_CUR = r"(?:\s*(?:грн|гривен\w*|гривн\w*|гривны|₴|uah))?"
_NUM = r"(\d[\d\s]*(?:[.,]\d+)?\s*(?:к|тыс\w*|тысяч\w*)?)"


def parse_filters(t):
    """Вынимает из текста фильтры. Возвращает (остаток_текста, фильтры)."""
    f = {}
    t = t.replace("ё", "е")
    m = re.search(r"\bот\s+" + _NUM + _CUR + r"\s+до\s+" + _NUM + _CUR, t)
    if m:
        f["pmin"], f["pmax"] = _num(m.group(1)), _num(m.group(2))
        t = t[:m.start()] + " " + t[m.end():]
    else:
        m = re.search(r"\b(?:до|не дороже|дешевле|меньше|максимум|не больше)\s+" + _NUM + _CUR, t)
        if m:
            f["pmax"] = _num(m.group(1))
            t = t[:m.start()] + " " + t[m.end():]
        m = re.search(r"\b(?:от|дороже|больше|минимум|не дешевле)\s+" + _NUM + _CUR, t)
        if m:
            f["pmin"] = _num(m.group(1))
            t = t[:m.start()] + " " + t[m.end():]
    m = re.search(r"\b(?:в пределах|около|примерно|за)\s+" + _NUM + _CUR, t)
    if m and "pmax" not in f:
        v = _num(m.group(1))
        f["pmin"], f["pmax"] = int(v * 0.7), int(v * 1.3)
        t = t[:m.start()] + " " + t[m.end():]

    sorts = [
        (r"(?:сначала|сперва|отсортируй\w*(?: по)?|сортир\w*(?: по)?)\s+(?:самы\w+\s+)?дешёв\w*|дешёвые сначала|"
         r"от дешёв\w+|по возрастанию цены|по цене|подешевле|самые дешёвые", "cheap"),
        (r"(?:сначала|сперва|отсортируй\w*(?: по)?|сортир\w*(?: по)?)\s+(?:самы\w+\s+)?дорог\w*|дорогие сначала|"
         r"от дорог\w+|по убыванию цены|подороже|самые дорогие", "expensive"),
        (r"(?:по|с (?:хорошим|высоким|лучшим))\s+рейтинг\w*|(?:с )?хорошими отзывами|популярн\w+|лучшие", "rating"),
        (r"(?:сначала|сперва)\s+новые|новинки|новинк\w*", "new"),
    ]
    for rx, key in sorts:
        m = re.search(rx.replace("ё", "е"), t)
        if m:
            f["sort"] = key
            t = t[:m.start()] + " " + t[m.end():]
            break

    m = re.search(r"\b(?:с\s+)?бесплатн\w+\s+доставк\w+|\bбез оплаты доставки\b", t)
    if m:
        f["free_delivery"] = True
        t = t[:m.start()] + " " + t[m.end():]

    extra = []
    for rx, word in WORD_FILTERS:
        m = re.search(rx, t)
        if m:
            extra.append(word)
            t = t[:m.start()] + " " + t[m.end():]
    if extra:
        f["extra"] = extra
    t = re.sub(r"\s*,\s*", " ", t)
    t = re.sub(r"\s+(?:и|с|со)\s*$", "", t.strip())
    return re.sub(r"\s+", " ", t).strip(" ,.!?"), f


def build_url(site, query, f):
    q = query
    if f.get("extra") and site != "olx":
        q = q + " " + " ".join(f["extra"])
    pmin, pmax, sort = f.get("pmin"), f.get("pmax"), f.get("sort")
    if site == "prom":
        p = {"search_term": q}
        if pmax:
            p["price_local__lte"] = pmax
            p["price_local__gte"] = pmin or 0
        elif pmin:
            p["price_local__gte"] = pmin
        if sort == "cheap":
            p["sort"] = "price"
        elif sort == "expensive":
            p["sort"] = "-price"
        elif sort == "new":
            p["sort"] = "-date_created"
        if f.get("free_delivery"):
            p["binary_filters"] = "delivery_subscription"
        return "https://prom.ua/ua/search?" + urllib.parse.urlencode(p, quote_via=urllib.parse.quote)
    if site == "rozetka":
        p = {"text": q}
        if pmin or pmax:
            p["price"] = f"{pmin or 0}-{pmax or 9999999}"
        if sort in ("cheap", "expensive", "new"):
            p["sort"] = {"cheap": "cheap", "expensive": "expensive", "new": "novelty"}[sort]
        elif sort == "rating":
            p["sort"] = "popularity"
        return "https://rozetka.com.ua/ua/search/?" + urllib.parse.urlencode(p, quote_via=urllib.parse.quote)
    if site == "olx":
        slug = re.sub(r"[^\w]+", "-", q.lower()).strip("-")
        p = {}
        if pmin:
            p["search[filter_float_price:from]"] = pmin
        if pmax:
            p["search[filter_float_price:to]"] = pmax
        for w in f.get("extra") or []:
            p["search[filter_enum_state][0]"] = "new" if w == "новий" else "used"
        if sort == "cheap":
            p["search[order]"] = "filter_float_price:asc"
        elif sort == "expensive":
            p["search[order]"] = "filter_float_price:desc"
        elif sort == "new":
            p["search[order]"] = "created_at:desc"
        u = "https://www.olx.ua/uk/list/q-" + urllib.parse.quote(slug) + "/"
        return u + ("?" + urllib.parse.urlencode(p) if p else "")
    if site == "epicentr":
        p = {"q": q}
        if sort == "cheap":
            p["sort"] = "price-asc"
        elif sort == "expensive":
            p["sort"] = "price-desc"
        return "https://epicentrk.ua/ua/search/?" + urllib.parse.urlencode(p, quote_via=urllib.parse.quote)
    # google shopping
    gq = q
    if pmax:
        gq += f" до {pmax} грн"
    p = {"q": gq, "tbm": "shop", "hl": "uk", "gl": "ua"}
    if sort == "cheap":
        p["tbs"] = "p_ord:p"
    elif sort == "expensive":
        p["tbs"] = "p_ord:pd"
    return "https://www.google.com/search?" + urllib.parse.urlencode(p, quote_via=urllib.parse.quote)


def describe(site, query, f):
    acc = {"rozetka": "Розетку", "google": "Google Покупки"}.get(site, SITES[site])
    parts = [f"Открываю {acc}: {query}"]
    if f.get("pmin") and f.get("pmax"):
        parts.append(f"от {f['pmin']} до {f['pmax']} гривен")
    elif f.get("pmax"):
        parts.append(f"до {f['pmax']} гривен")
    elif f.get("pmin"):
        parts.append(f"от {f['pmin']} гривен")
    if f.get("sort"):
        parts.append(SORT_NAMES[f["sort"]])
    if f.get("free_delivery"):
        parts.append("с бесплатной доставкой" if site == "prom" else "(бесплатную доставку отметьте на сайте)")
    if f.get("extra"):
        parts.append("фильтр: " + ", ".join("новые" if w == "новий" else "б/у" for w in f["extra"]))
    s = ", ".join(parts) + "."
    if site == "epicentr" and (f.get("pmin") or f.get("pmax")):
        s += " Цену на Эпицентре выставьте на странице, там её нельзя передать ссылкой."
    return s + " Выбирайте."


def _site_in(t):
    for rx, key in SITE_WORDS:
        m = re.search(r"\b(?:на|в|во|через)\s+(?:сайте\s+)?(?:" + rx + r")\b", t) or re.search(r"\b(?:" + rx + r")\b", t)
        if m:
            return key, t[:m.start()] + " " + t[m.end():]
    return None, t


SHOP_VERB = (r"^(?:найди|найти|поищи|подбери|подыщи|покажи|ищи|открой|хочу купить|надо купить|нужно купить|"
             r"нужен|нужна|нужно|нужны|купить|выбери|глянь|посмотри)\b")


def handle(t, device):
    """Возвращает (текст, url, тип) или None."""
    t = t.strip(" .!?")
    prev = last.get(device)

    # уточнение предыдущего поиска
    if prev and re.match(r"^(?:а\s+)?(?:теперь|ещё|еще|давай|сделай|покажи|только|отсортируй|а)\b", t):
        site, rest = _site_in(t)
        rest2, f2 = parse_filters(rest)
        changed = bool(site) or bool(f2)
        if re.search(r"\bбез фильтр\w*|сбрось фильтр\w*", t):
            f2 = {"reset": True}
            changed = True
        if changed:
            f = {} if f2.get("reset") else dict(prev["f"])
            for k, v in f2.items():
                if k != "reset":
                    f[k] = v
            if "pmax" in f2 and "pmin" not in f2 and f.get("pmin") and f["pmin"] >= f2["pmax"]:
                f.pop("pmin")
            site = site or prev["site"]
            last[device] = {"site": site, "q": prev["q"], "f": f}
            return describe(site, prev["q"], f), build_url(site, prev["q"], f), "shop_refine"

    if not re.match(SHOP_VERB, t):
        return None
    site, rest = _site_in(t)
    shopping = re.search(r"\b(?:купить|куплю|товар\w*|варианты|магазин\w*|интернет-магазин\w*|подешевле|"
                         r"гривен\w*|грн)\b", t)
    if not site and not shopping:
        return None
    site = site or "prom"
    rest = re.sub(SHOP_VERB, "", rest.strip()).strip()
    rest = re.sub(r"^(?:мне|нам|пожалуйста)\s+", "", rest)
    rest = re.sub(r"^(?:варианты|варианты товара|товары|товар|где купить|что-нибудь|что нибудь|какой-нибудь|"
                  r"какую-нибудь|какое-нибудь|какие-нибудь|какой нибудь)\s+", "", rest)
    rest = re.sub(r"^(?:на сайте|сайт|на|в)\s+", "", rest)
    rest = re.sub(r"\b(?:с фильтрами|с фильтром|по фильтрам)\b", " ", rest)
    query, f = parse_filters(rest)
    query = re.sub(r"^(?:купить|чтобы купить)\s+", "", query).strip()
    if len(query) < 2:
        return "Что поискать? Скажите товар, например: найди на проме чайник до 800 гривен.", None, "shop_ask"
    last[device] = {"site": site, "q": query, "f": f}
    return describe(site, query, f), build_url(site, query, f), "shop"
