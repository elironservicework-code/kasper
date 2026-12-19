"""Новые умения Каспера: курс валют, новости, перевод, калькулятор, сводка дня
и команды устройствам (будильник, таймер, звонок, музыка, громкость, фонарик, компьютер)."""
import ast
import json
import math
import operator
import re
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime

import lang_uk
import services
from rutext import parse_when, say_time, say_when, tokens_of, words_to_numbers


def plural(n, forms):
    """plural(5, ("минута", "минуты", "минут")) → «минут»."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return forms[0]
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return forms[1]
    return forms[2]


def say_duration(seconds):
    seconds = int(round(seconds))
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    parts = []
    if h:
        parts.append(f"{h} {plural(h, ('час', 'часа', 'часов'))}")
    if m:
        parts.append(f"{m} {plural(m, ('минуту', 'минуты', 'минут'))}")
    if s and not h:
        parts.append(f"{s} {plural(s, ('секунду', 'секунды', 'секунд'))}")
    return " ".join(parts) or "0 секунд"


# ================================================================ курс валют (НБУ)
CURRENCIES = [
    ("доллар", "USD", ("доллар", "доллара", "долларов")), ("бакс", "USD", ("доллар", "доллара", "долларов")),
    ("usd", "USD", ("доллар", "доллара", "долларов")),
    ("евро", "EUR", ("евро", "евро", "евро")), ("eur", "EUR", ("евро", "евро", "евро")),
    ("злот", "PLN", ("злотый", "злотых", "злотых")), ("фунт", "GBP", ("фунт", "фунта", "фунтов")),
    ("франк", "CHF", ("франк", "франка", "франков")), ("юан", "CNY", ("юань", "юаня", "юаней")),
    ("лир", "TRY", ("лира", "лиры", "лир")), ("крон", "CZK", ("крона", "кроны", "крон")),
]


def money(x):
    x = round(float(x), 2)
    g = int(x)
    k = int(round((x - g) * 100))
    s = f"{g} {plural(g, ('гривна', 'гривны', 'гривен'))}"
    if k:
        s += f" {k} {plural(k, ('копейка', 'копейки', 'копеек'))}"
    return s


def currency(t):
    data = json.loads(services._get("https://bank.gov.ua/NBUStatService/v1/statdirectory/exchange?json"))
    rates = {d["cc"]: d["rate"] for d in data}
    picked = []
    for stem, code, forms in CURRENCIES:
        if stem in t and code not in [p[0] for p in picked]:
            picked.append((code, forms))
    if not picked:
        picked = [("USD", CURRENCIES[0][2]), ("EUR", CURRENCIES[3][2])]
    parts = [f"{forms[0]} — {money(rates[code])}" for code, forms in picked if code in rates]
    if not parts:
        return "Не нашёл такую валюту у НБУ."
    return "Курс НБУ: " + ", ".join(parts) + "."


def is_currency(t):
    return bool(re.search(r"\bкурс\w*\b|почем (доллар|евро|злот)|сколько стоит (доллар|евро|злот)", t))


# ================================================================ новости
NEWS_RSS = {"ru": "https://feeds.bbci.co.uk/russian/rss.xml",
            "uk": "https://feeds.bbci.co.uk/ukrainian/rss.xml"}


def news(lang, cfg, k=3):
    url = cfg.get(f"news_rss_{lang}") or NEWS_RSS.get(lang, NEWS_RSS["ru"])
    root = ET.fromstring(services._get(url).encode("utf-8"))
    titles = []
    for item in root.iter("item"):
        t = " ".join((item.findtext("title") or "").split())
        if t and t not in titles:
            titles.append(t.rstrip("."))
        if len(titles) >= k:
            break
    if not titles:
        return "Новостей сейчас не нашёл." if lang != "uk" else "Новин зараз не знайшов."
    head = "Головні новини. " if lang == "uk" else "Главные новости. "
    return head + ". ".join(titles) + "."


def is_news(t):
    return bool(re.search(r"\bновост\w*|что нового в мире|что в мире|последние новости|\bновини\b", t))


# ================================================================ перевод
LANGS = [
    ("английск", "en", "English"), ("англійськ", "en", "English"), ("англ", "en", "English"),
    ("немецк", "de", "German"), ("німецьк", "de", "German"),
    ("польск", "pl", "Polish"), ("польськ", "pl", "Polish"),
    ("французск", "fr", "French"), ("французьк", "fr", "French"),
    ("испанск", "es", "Spanish"), ("іспанськ", "es", "Spanish"),
    ("итальянск", "it", "Italian"), ("італійськ", "it", "Italian"),
    ("украинск", "uk", "Ukrainian"), ("українськ", "uk", "Ukrainian"), ("украин", "uk", "Ukrainian"),
    ("русск", "ru", "Russian"), ("російськ", "ru", "Russian"),
    ("турецк", "tr", "Turkish"), ("турецьк", "tr", "Turkish"),
    ("чешск", "cs", "Czech"), ("чеськ", "cs", "Czech"),
    ("китайск", "zh", "Chinese"), ("китайськ", "zh", "Chinese"),
    ("японск", "ja", "Japanese"), ("японськ", "ja", "Japanese"),
]


def _lang_of(word):
    for stem, code, name in LANGS:
        if word.startswith(stem):
            return code, name
    return None


def parse_translate(raw_norm):
    """«переведи на английский как дела» → ("en", "English", "как дела")."""
    s = raw_norm
    lead = r"(?:переведи|переклади|перевести|перекласти|перевод|переклад)"
    m = re.match(lead + r"\s+(?:мне\s+|мені\s+)?(?:на|по|в)?\s*(\w+)(?:\s+(?:язык|мову|мова))?\s+(.+)$", s)
    if m and _lang_of(m.group(1)):
        return (*_lang_of(m.group(1)), m.group(2))
    m = re.match(lead + r"\s+(.+?)\s+(?:на|по|в)\s+(\w+)(?:\s+(?:язык|мову|мова))?$", s)
    if m and _lang_of(m.group(2)):
        return (*_lang_of(m.group(2)), m.group(1))
    m = re.match(r"^(?:как|як)\s+(?:будет\s+|буде\s+)?(?:по\s+|на\s+)?(\w+)\s+(?:будет\s+|буде\s+|сказать\s+|сказати\s+)?(.+)$", s)
    if m and _lang_of(m.group(1)):
        return (*_lang_of(m.group(1)), m.group(2))
    return None


def translate(text, code, name, cfg, llm, src_lang):
    if llm.available(cfg):
        try:
            out = llm.ask(cfg, [], text, system=(
                f"Translate the user's text into {name}. Reply with the translation only, "
                "no quotes, no explanations, no transliteration."))
            return out.strip().strip('"«»')
        except services.LLMBusy:
            pass
    src = "uk" if src_lang == "uk" else "ru"
    url = ("https://api.mymemory.translated.net/get?q=" + urllib.parse.quote(text)
           + f"&langpair={src}|{code}")
    data = json.loads(services._get(url))
    out = (data.get("responseData") or {}).get("translatedText") or ""
    if not out:
        raise RuntimeError("пустой перевод")
    return out


# ================================================================ калькулятор
CALC_LEAD = re.compile(r"^(?:а\s+)?(?:сколько\s+будет|скільки\s+буде|посчитай|порахуй|вычисли|обчисли|"
                       r"подсчитай|сколько|скільки)\s+")
OPS = {
    "плюс": "+", "прибавить": "+", "добавить": "+", "додати": "+",
    "минус": "-", "мінус": "-", "отнять": "-", "вычесть": "-", "відняти": "-",
    "умножить": "*", "умножь": "*", "умноженное": "*", "помножить": "*", "помножити": "*",
    "помножене": "*", "множить": "*", "x": "*", "х": "*", "×": "*", "*": "*",
    "разделить": "/", "поделить": "/", "деленное": "/", "делить": "/", "поділити": "/",
    "поділене": "/", "ділити": "/", "÷": "/", "/": "/",
    "+": "+", "-": "-", "(": "(", ")": ")",
}
THOUSANDS = {"тысяча", "тысячи", "тысяч", "тисяча", "тисячі", "тисяч"}
MILLIONS = {"миллион", "миллиона", "миллионов", "мільйон", "мільйона", "мільйонів"}
_ALLOWED = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Constant, ast.Add, ast.Sub, ast.Mult,
            ast.Div, ast.Pow, ast.USub, ast.UAdd, ast.Call, ast.Name, ast.Load)
_BIN = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
        ast.Div: operator.truediv, ast.Pow: operator.pow}


def _eval(node):
    if isinstance(node, ast.Expression):
        return _eval(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.UnaryOp):
        v = _eval(node.operand)
        return -v if isinstance(node.op, ast.USub) else v
    if isinstance(node, ast.BinOp):
        a, b = _eval(node.left), _eval(node.right)
        if isinstance(node.op, ast.Pow) and abs(b) > 12:
            raise ValueError("слишком большая степень")
        return _BIN[type(node.op)](a, b)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "sqrt":
        return math.sqrt(_eval(node.args[0]))
    raise ValueError("нельзя")


def _merge_big(tokens):
    """['2', 'тысячи', '500'] → ['2500']"""
    out = []
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t in THOUSANDS or t in MILLIONS:
            mul = 1000 if t in THOUSANDS else 1_000_000
            base = float(out.pop()) if out and re.fullmatch(r"\d+(\.\d+)?", out[-1]) else 1
            val = base * mul
            if i + 1 < len(tokens) and re.fullmatch(r"\d+", tokens[i + 1]) and int(tokens[i + 1]) < mul:
                val += int(tokens[i + 1])
                i += 1
            out.append(str(int(val)) if val == int(val) else str(val))
        else:
            out.append(t)
        i += 1
    return out


def calc(raw, uk=False):
    """Возвращает число или None, если это не пример."""
    s = (raw or "").lower().replace("ё", "е")
    s = re.sub(r"^(?:каспер\w*)[\s,]*", "", s)
    s = re.sub(r"(\d)[,](\d)", r"\1.\2", s)
    s = re.sub(r"(\d)\s*[xх×]\s*(\d)", r"\1 * \2", s)
    s = re.sub(r"([+*/÷()×=?])", r" \1 ", s)
    s = re.sub(r"(?<=\s)-(?=\s|\d)", " - ", " " + s)
    s = re.sub(r"[,!:;«»\"]", " ", s)
    s = lang_uk.prep(s)
    m = CALC_LEAD.match(s.strip())
    if not m:
        return None
    s = s.strip()[m.end():]
    if uk:
        s = lang_uk.to_ru(s)
    toks = _merge_big(words_to_numbers(s.split()))
    expr, ops = [], 0
    i = 0
    while i < len(toks):
        t = toks[i]
        nxt = toks[i + 1] if i + 1 < len(toks) else ""
        if re.fullmatch(r"\d+(\.\d+)?", t):
            if nxt in ("процентов", "процента", "процент", "відсотків", "відсотка", "відсоток", "%"):
                j = i + 2
                if j < len(toks) and toks[j] in ("от", "від", "из"):
                    j += 1
                expr += [f"({t}/100)", "*"]
                ops += 1
                i = j
                continue
            expr.append(t)
        elif t in ("в", "у") and nxt in ("квадрате", "квадраті"):
            expr += ["**", "2"]
            ops += 1
            i += 1
        elif t in ("в", "у") and nxt in ("кубе", "кубі"):
            expr += ["**", "3"]
            ops += 1
            i += 1
        elif t in ("корень", "корінь", "квадратный", "квадратний"):
            if nxt in ("из", "з", "корень", "корінь"):
                i += 1
                if i + 1 < len(toks) and toks[i + 1] in ("из", "з"):
                    i += 1
            expr += ["sqrt", "("]
            # корень берём только из следующего числа
            if i + 1 < len(toks) and re.fullmatch(r"\d+(\.\d+)?", toks[i + 1]):
                expr += [toks[i + 1], ")"]
                i += 1
            else:
                return None
            ops += 1
        elif t in ("степени", "степені") or t == "^":
            expr.append("**")
            ops += 1
        elif t in OPS:
            expr.append(OPS[t])
            if OPS[t] not in "()":
                ops += 1
        elif t in ("на", "и", "будет", "буде", "равно", "дорівнює", "=", "?", "в", "у", "сколько", "скільки"):
            pass
        else:
            return None   # незнакомое слово — пусть разбирается кто-то другой
        i += 1
    if not expr or ops == 0:
        return None
    if expr[-1] == "*":
        expr.pop()
    try:
        tree = ast.parse(" ".join(expr), mode="eval")
        for node in ast.walk(tree):
            if not isinstance(node, _ALLOWED):
                return None
        return _eval(tree)
    except ZeroDivisionError:
        return "zero"
    except Exception:
        return None


def say_number(x):
    if x == "zero":
        return "На ноль делить нельзя."
    if isinstance(x, float) and abs(x - round(x)) < 1e-9 and abs(x) < 1e15:
        x = int(round(x))
    if isinstance(x, int):
        return f"Получается {x}."
    s = f"{x:.4f}".rstrip("0").rstrip(".").replace(".", ",")
    return f"Получается примерно {s}." if len(f"{x}") > len(s) + 1 else f"Получается {s}."


# ================================================================ сводка дня
def briefing(store, cfg, lang):
    now = datetime.now()
    h = now.hour
    hello = "Доброе утро!" if 5 <= h < 12 else ("Добрый день!" if h < 18 else "Добрый вечер!")
    parts = [hello, f"Сейчас {say_time(now)}."]
    try:
        w = services.weather(cfg.get("city", "Киев"), lang=lang)
        if not w.startswith("Не нашёл"):
            parts.append(w)
    except Exception:
        pass
    end = datetime.combine(now.date(), datetime.max.time()).timestamp()
    rows = [r for r in store.upcoming(now.timestamp(), 10) if r[1] <= end]
    if rows:
        at = "о" if lang == "uk" else "в"
        items = "; ".join(f"{at} {say_time(datetime.fromtimestamp(d))} — {txt}" for _, d, txt in rows[:4])
        parts.append(f"Сегодня напоминания: {items}.")
    else:
        parts.append("Напоминаний на сегодня нет.")
    try:
        parts.append(currency("доллар евро"))
    except Exception:
        pass
    return " ".join(parts)


def is_briefing(t):
    return bool(re.fullmatch(r"(доброе утро|добрый день|добрый вечер|сводка|сводка дня|что на сегодня|"
                             r"план на сегодня|какие планы на сегодня|что у меня сегодня)( каспер)?", t))


# ================================================================ команды устройствам
PC_WORDS = r"(?:компьютер\w*|комп\w*|пк|ноутбук\w*|ноут)"


def _tokens_for_time(t):
    toks = tokens_of(t)
    return ["в" if x == "на" else x for x in toks]


def parse_alarm(t, now):
    """«поставь будильник на 7 утра» → datetime или None."""
    toks = _tokens_for_time(t)
    due, _ = parse_when(toks, now)
    return due


def parse_timer(t, now):
    toks = [x for x in tokens_of(t) if x != "на"]
    start = ("полчаса", "полтора", "полторы", "пару", "минуту", "минутку", "час", "секунду", "часик")
    for j, x in enumerate(toks):
        if x.isdigit() or x in start:
            if j == 0 or toks[j - 1] != "через":
                toks.insert(j, "через")
            break
    due, _ = parse_when(toks, now)
    if due and (due - now).total_seconds() <= 24 * 3600:
        return due
    return None


PHONE_NAV = [
    (r"(назад|вернись назад|нажми назад|шаг назад)", "back", "Назад."),
    (r"(домой|на главный экран|главный экран|на рабочий стол|сверни приложение|сверни все|сверни это|"
     r"закрой приложение|закрой это|выйди из приложения)", "home", "Готово."),
    (r"(недавние|недавние приложения|последние приложения|переключи приложение|открой недавние|"
     r"список открытых приложений)", "recents", "Открываю недавние."),
    (r"(открой шторку|покажи уведомления|открой уведомления|уведомления)", "notifications", "Открываю уведомления."),
    (r"(быстрые настройки|открой быстрые настройки)", "quick_settings", "Открываю."),
    (r"(прокрути|листай|пролистай|скролль|мотай|опусти)( страницу| экран)?( вниз)?", "scroll_down", "Листаю."),
    (r"(прокрути|листай|пролистай|скролль|мотай|подними)( страницу| экран)? (вверх|наверх)", "scroll_up", "Листаю."),
    (r"(заблокируй|выключи) (экран|телефон)|блокировка экрана", "lock", "Блокирую."),
    (r"(сделай )?(скриншот|снимок экрана)", "screenshot", "Делаю снимок."),
    (r"(раздели экран|разделить экран|два окна|разделенный экран)", "split", "Готово."),
]


def device_command(t, device, now, ask_more):
    """Команды, которые выполняет само устройство. Возвращает dict ответа или None.
    ask_more(kind) — запомнить, что ждём уточнение."""
    is_pc = device.startswith("pc")
    is_phone = device.startswith("phone")

    # ---------- управление телефоном (нужна «Спец. возможности → Каспер: управление») ----------
    if is_phone:
        for rx, cmd, say in PHONE_NAV:
            if re.fullmatch(rx, t):
                return dict(say=say, intent="nav_" + cmd, action={"type": "a11y", "cmd": cmd})

    # ---------- будильник ----------
    if re.search(r"(отмени|выключи|убери|удали|останови|сними)\s+(все\s+)?(будильник\w*|таймер\w*)", t):
        kind = "timer" if "таймер" in t else "alarm"
        return dict(say="Готово, отменил." if kind == "alarm" else "Готово, таймер отменён.",
                    intent=f"{kind}_cancel", action={"type": "alarm_cancel", "kind": kind})
    if re.search(r"будильник|разбуди меня|подними меня|разбуди в|разбуди через|разбуди завтра", t):
        due = parse_alarm(t, now)
        if not due:
            ask_more("alarm_when")
            return dict(say="На какое время поставить будильник?", intent="alarm_ask", expect_reply=True)
        return alarm_reply(due, now)

    # ---------- таймер ----------
    if re.search(r"\bтаймер\w*|\bзасеки\b|\bзасечь\b", t) and not re.search(r"сколько осталось", t):
        due = parse_timer(t, now)
        if not due:
            ask_more("timer_when")
            return dict(say="На сколько поставить таймер?", intent="timer_ask", expect_reply=True)
        return timer_reply(due, now)

    # ---------- звонок ----------
    m = re.match(r"^(?:позвони|набери|звони|вызови|позвонить|набрать|зателефонуй)\s*(?:мне\s+)?(?:пожалуйста\s+)?(.*)$", t)
    if m:
        name = re.sub(r"\b(пожалуйста|номер|на мобильный|на телефон)\b", " ", m.group(1)).strip()
        if not is_phone:
            return dict(say="Звонить я умею только с телефона.", intent="call_not_here")
        if not name:
            ask_more("call_who")
            return dict(say="Кому позвонить?", intent="call_ask", expect_reply=True)
        return call_reply(name)

    # ---------- компьютер: блокировка, выключение ----------
    pc_cmd = None
    if re.search(r"заблокируй\s+(?:" + PC_WORDS + r"|экран)", t):
        pc_cmd = "lock"
    elif re.search(r"отмени\s+выключение", t):
        pc_cmd = "cancel_shutdown"
    elif re.search(r"(выключи|выруби|отключи)\s+" + PC_WORDS, t):
        pc_cmd = "shutdown"
    elif re.search(r"перезагрузи\s+" + PC_WORDS, t):
        pc_cmd = "restart"
    elif re.search(r"(усыпи\s+" + PC_WORDS + r"|" + PC_WORDS + r"\s+в\s+сон|спящий режим)", t):
        pc_cmd = "sleep"
    if pc_cmd:
        return dict(say="", intent=f"pc_{pc_cmd}", action={"type": "pc", "cmd": pc_cmd})

    # ---------- музыка ----------
    media = None
    if re.search(r"(поставь на паузу|^пауза$|останови (музыку|видео|песню)|выключи музыку|стоп музыка|"
                 r"^поставь паузу$|на паузу$)", t):
        media = "pause"
    elif re.search(r"(следующ\w+ (трек|песн\w+|композици\w+|видео)|^дальше$|^следующий$|^следующая$|"
                   r"переключи (трек|песню)|^next$)", t):
        media = "next"
    elif re.search(r"(предыдущ\w+ (трек|песн\w+|композици\w+|видео)|^предыдущий$|^предыдущая$|"
                   r"верни (трек|песню))", t):
        media = "prev"
    elif re.search(r"(включи музыку|продолжи (музыку|воспроизведение)|^продолжи$|^играй$|возобнови|"
                   r"сними с паузы|^плей$|включи песню|^играй музыку$)", t):
        media = "play"
    if media:
        say = {"pause": "Пауза.", "next": "Следующий трек.", "prev": "Предыдущий трек.", "play": "Включаю."}[media]
        return dict(say=say, intent=f"media_{media}", action={"type": "media", "cmd": media})

    # ---------- яркость и громкость в процентах ----------
    tt = " ".join(tokens_of(t))
    UP = r"(прибавь|увеличь|повысь|добавь|подними|подкрути|сделай больше)"
    DOWN = r"(убавь|уменьши|понизь|снизь|опусти|сделай меньше)"
    if re.search(r"яркост|ярче|темнее|потемнее|посветлее|светлее", tt):
        m = re.search(r"(\d{1,3})", tt)
        num = max(1, min(100, int(m.group(1)))) if m else None
        if re.search(r"максимум|на полную|максимальн|на всю", tt):
            cmd, v, say = "set", 100, "Яркость на максимум."
        elif re.search(r"минимум|минимальн", tt):
            cmd, v, say = "set", 5, "Яркость на минимум."
        elif re.search(r"ярче|светлее|посветлее|" + UP, tt):
            cmd, v = "up", num or 20
            say = f"Ярче на {v} процентов." if num else "Ярче."
        elif re.search(r"темнее|потемнее|" + DOWN, tt):
            cmd, v = "down", num or 20
            say = f"Темнее на {v} процентов." if num else "Темнее."
        elif num is not None:
            cmd, v, say = "set", num, f"Яркость {num} процентов."
        else:
            return None
        return dict(say=say, intent="brightness_" + cmd, action={"type": "brightness", "cmd": cmd, "value": v})
    if re.search(r"(громкость|звук)\s+(на\s+)?(максимум|полную|всю)", tt):
        return dict(say="Громкость на максимум.", intent="volume_set", action={"type": "volume", "cmd": "set", "value": 100})
    if re.search(r"(громкость|звук)\s+(на\s+)?минимум", tt):
        return dict(say="Громкость на минимум.", intent="volume_set", action={"type": "volume", "cmd": "set", "value": 5})
    m = re.search(r"(громче|тише|" + UP[1:-1] + "|" + DOWN[1:-1] + r")\D{0,25}?(?:на\s+)?(\d{1,3})\s*(?:процент\w*|%)?", tt)
    if m and (re.search(r"громче|тише|громкост|звук", tt)):
        v = max(1, min(100, int(m.group(2))))
        up = bool(re.match(r"громче|" + UP[1:-1], m.group(1)))
        return dict(say=f"{'Громче' if up else 'Тише'} на {v} процентов.", intent="volume_up" if up else "volume_down",
                    action={"type": "volume", "cmd": "up" if up else "down", "value": v})

    # ---------- громкость ----------
    m = re.search(r"(?:громкость|звук)\s+(?:на\s+)?(\d{1,3})", tt)
    if m:
        v = max(0, min(100, int(m.group(1))))
        return dict(say=f"Громкость {v} процентов.", intent="volume_set",
                    action={"type": "volume", "cmd": "set", "value": v})
    if re.search(r"(громче|прибавь (звук|громкость)|увеличь (звук|громкость))", t):
        return dict(say="Громче.", intent="volume_up", action={"type": "volume", "cmd": "up"})
    if re.search(r"(тише|убавь (звук|громкость)|уменьши (звук|громкость))", t):
        return dict(say="Тише.", intent="volume_down", action={"type": "volume", "cmd": "down"})
    if re.search(r"(выключи звук|без звука|беззвучн\w+ режим|отключи звук)", t):
        return dict(say="Выключаю звук.", intent="volume_mute", action={"type": "volume", "cmd": "mute"})
    if re.search(r"включи звук", t):
        return dict(say="Звук включён.", intent="volume_unmute", action={"type": "volume", "cmd": "unmute"})

    # ---------- фонарик ----------
    if re.search(r"фонар\w*", t):
        on = not re.search(r"(выключи|погаси|отключи|убери)", t)
        if not is_phone:
            return dict(say="Фонарик есть только на телефоне.", intent="torch_not_here")
        return dict(say="Включаю фонарик." if on else "Выключаю фонарик.", intent="torch",
                    action={"type": "torch", "on": on})

    # ---------- язык ответа ----------
    if re.search(r"(говори|отвечай|розмовляй|відповідай|давай)\s+(по\s+)?(украински|українською|на украинском|на українській|украинском)", t):
        return dict(say="Добре, говоритиму українською.", intent="lang", lang="uk", raw=True,
                    action={"type": "lang", "value": "uk"})
    if re.search(r"(говори|отвечай|розмовляй|відповідай|давай)\s+(по\s+)?(русски|російською|на русском|на російській|русском)", t):
        return dict(say="Хорошо, говорю по-русски.", intent="lang", lang="ru", raw=True,
                    action={"type": "lang", "value": "ru"})
    return None


def alarm_reply(due, now):
    return dict(say=f"Будильник {say_when(due, now)}.", intent="alarm",
                action={"type": "alarm", "at": int(due.timestamp()), "label": "Будильник"})


def timer_reply(due, now):
    secs = max(1, int(round((due - now).total_seconds())))
    return dict(say=f"Таймер на {say_duration(secs)}.", intent="timer",
                action={"type": "timer", "at": int(due.timestamp()), "seconds": secs, "label": "Таймер"})


def call_reply(name):
    return dict(say="", intent="call", action={"type": "call", "name": name})


def open_command(t, device):
    m = re.match(r"^(?:открой|запусти|включи|відкрий)\s+(?:приложение\s+|программу\s+|прогу\s+|застосунок\s+)?(.+)$", t)
    if not m:
        return None
    name = m.group(1).strip()
    if not name or re.fullmatch(r"(музыку|звук|фонарик|свет|радио)", name):
        return None
    return dict(say="", intent="open", action={"type": "open", "name": name})
