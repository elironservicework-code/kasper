"""Внешние сервисы: поиск, погода, бесплатный ИИ (Gemini). Только стандартная библиотека."""
import html
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from rutext import short_speech

log = logging.getLogger("kasper")
UA = "Mozilla/5.0 (Linux; Android 11) KasperAssistant/0.1"
TIMEOUT = 25


def _get(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.read().decode("utf-8", "replace")


def _post(url, data, headers=None, as_json=False):
    body = json.dumps(data).encode() if as_json else urllib.parse.urlencode(data).encode()
    h = {"User-Agent": UA,
         "Content-Type": "application/json" if as_json else "application/x-www-form-urlencoded",
         **(headers or {})}
    req = urllib.request.Request(url, data=body, headers=h, method="POST")
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.read().decode("utf-8", "replace")


def _clean(s):
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", s or "")).split())


# ---------------- поиск ----------------
def ddg_search(query, k=5, lang="ru"):
    page = _post("https://html.duckduckgo.com/html/", {"q": query, "kl": "ua-uk" if lang == "uk" else "ru-ru"})
    titles = re.findall(r'class="result__a"[^>]*>(.*?)</a>', page, re.S)
    snippets = re.findall(r'class="result__snippet"[^>]*>(.*?)</(?:a|div|td)>', page, re.S)
    out = []
    for t, s in zip(titles, snippets):
        t, s = _clean(t), _clean(s)
        if s:
            out.append({"title": t, "snippet": s})
        if len(out) >= k:
            break
    return out


def wiki_summary(query, lang="ru"):
    q = urllib.parse.quote(query)
    host = "uk" if lang == "uk" else "ru"
    data = json.loads(_get(
        f"https://{host}.wikipedia.org/w/api.php?action=query&list=search&format=json"
        f"&utf8=1&srlimit=1&srsearch={q}"))
    hits = data.get("query", {}).get("search", [])
    if not hits:
        return None
    title = hits[0]["title"]
    summ = json.loads(_get(
        f"https://{host}.wikipedia.org/api/rest_v1/page/summary/" + urllib.parse.quote(title)))
    text = summ.get("extract") or ""
    return {"title": title, "snippet": text} if text else None


def search(query, prefer_wiki=False, lang="ru"):
    """Возвращает список результатов (может быть пустым). Не бросает ошибок."""
    results = []
    order = (wiki_summary, ddg_search) if prefer_wiki else (ddg_search, wiki_summary)
    for fn in order:
        try:
            r = fn(query, lang=lang)
        except Exception:
            r = None
        if r:
            results.extend(r if isinstance(r, list) else [r])
            break
    return results


# ---------------- погода ----------------
WMO = {
    0: "ясно", 1: "в основном ясно", 2: "переменная облачность", 3: "пасмурно",
    45: "туман", 48: "туман с изморозью", 51: "слабая морось", 53: "морось",
    55: "сильная морось", 56: "ледяная морось", 57: "ледяная морось",
    61: "небольшой дождь", 63: "дождь", 65: "сильный дождь", 66: "ледяной дождь",
    67: "сильный ледяной дождь", 71: "небольшой снег", 73: "снег", 75: "сильный снег",
    77: "снежная крупа", 80: "небольшой ливень", 81: "ливень", 82: "сильный ливень",
    85: "снегопад", 86: "сильный снегопад", 95: "гроза", 96: "гроза с градом",
    99: "сильная гроза с градом",
}


def _deg(x):
    x = round(x)
    return "0" if x == 0 else (f"плюс {x}" if x > 0 else f"минус {-x}")


def _geocode(city, lang="ru"):
    w = city.strip()
    cands = [w]
    if len(w) > 3 and w[-1] in "еиу":
        b = w[:-1]
        cands += [b, b + "а", b + "ь", b + "я"]
    for c in cands:
        q = urllib.parse.quote(c)
        try:
            data = json.loads(_get(
                f"https://geocoding-api.open-meteo.com/v1/search?count=1&language={lang}&name=" + q))
        except Exception:
            continue
        res = data.get("results") or []
        if res:
            return res[0]
    return None


def weather(city, tomorrow=False, lang="ru"):
    place = _geocode(city, lang)
    if not place:
        return f"Не нашёл город {city}."
    url = ("https://api.open-meteo.com/v1/forecast?"
           f"latitude={place['latitude']}&longitude={place['longitude']}"
           "&current=temperature_2m,apparent_temperature,weather_code,wind_speed_10m"
           "&daily=temperature_2m_max,temperature_2m_min,weather_code,precipitation_probability_max"
           "&timezone=auto&forecast_days=2&wind_speed_unit=ms")
    d = json.loads(_get(url))
    name = place.get("name", city)
    daily = d["daily"]
    if tomorrow:
        i = 1
        rain = daily.get("precipitation_probability_max", [None, None])[i]
        s = (f"{name}, завтра: от {_deg(daily['temperature_2m_min'][i])} до "
             f"{_deg(daily['temperature_2m_max'][i])}, {WMO.get(daily['weather_code'][i], '')}.")
        if rain:
            s += f" Вероятность осадков {rain} процентов."
        return s
    c = d["current"]
    s = (f"{name}: сейчас {_deg(c['temperature_2m'])}, {WMO.get(c['weather_code'], '')}, "
         f"ощущается как {_deg(c['apparent_temperature'])}. "
         f"Ветер {round(c['wind_speed_10m'])} метров в секунду. "
         f"Сегодня до {_deg(daily['temperature_2m_max'][0])}.")
    return s


# ---------------- бесплатный ИИ ----------------
SYSTEM_PROMPT = (
    "Ты — Каспер, личный голосовой ассистент и собеседник. Характер: спокойный, умный, дружелюбный, с лёгким живым юмором. "
    "Говори как живой знающий человек, который объясняет другу, а не зачитывает справку. Это РАЗГОВОР, а не ответ с листка: "
    "держи нить беседы, помни, о чём только что шла речь, и продолжай её. Отвечай на том языке, на котором к тебе обратились (русский или украинский). "
    "\n\nДлина и глубина — подстраивайся. По умолчанию коротко, 1–3 предложения, потому что ответ озвучивается. "
    "Но если просят «подробнее», «глубже», «расскажи больше», «объясни по шагам» — разворачивай тему всерьёз, как специалист: "
    "причины, нюансы, что за чем, на что смотреть. Если просят «попроще», «короче», «в двух словах» или говорят, что уже в теме разбираются — "
    "упрощай и не разжёвывай азы. Чувствуй уровень собеседника: он сам может быть мастером, тогда говори с ним на равных, без лишних «как известно». "
    "\n\nЕсли вопрос широкий или непонятно, что именно нужно, — не вываливай всё подряд, а дай короткий ответ и спроси одним вопросом, куда копать. "
    "Задавай встречный вопрос, только когда он правда помогает. Не начинай ответ с извинений и предупреждений. "
    "\n\nНе используй списки, звёздочки, решётки и другую разметку — только живая речь. Не выдумывай факты: если не уверен — так и скажи, "
    "и предложи, где посмотреть. Не притворяйся персонажем фильмов. "
    "Для серьёзных тем здоровья, животных, высокого напряжения и опасных работ — помоги разобраться, но честно скажи, когда пора к врачу, "
    "ветеринару или специалисту, и предупреди об опасности. "
    "\n\nТы работаешь на телефонах и компьютерах пользователя и умеешь ими управлять через команды. "
    "Если до тебя дошла просьба что-то сделать на устройстве, значит, такую команду Каспер пока не знает: "
    "так и скажи коротко («Такую команду я пока не умею») и не говори, что у тебя нет доступа к устройствам."
)


class LLMBusy(Exception):
    pass


class Gemini:
    # Как отключить долгое «обдумывание» у разных поколений моделей (пробуем по очереди).
    THINK_MODES = ({"thinkingLevel": "minimal"}, {"thinkingBudget": 0}, None)

    def __init__(self):
        self.cool_until = 0.0
        self.last_error = ""
        self.think_mode = 0
        self.last_ms = 0

    FALLBACK_MODEL = "gemini-flash-lite-latest"

    def available(self, cfg):
        return bool(cfg.get("gemini_api_key")) and time.time() >= self.cool_until

    def _models(self, cfg):
        main = cfg.get("gemini_model") or "gemini-flash-latest"
        now = time.time()
        cool = getattr(self, "model_cool", {})
        out = [m for m in dict.fromkeys([main, self.FALLBACK_MODEL]) if cool.get(m, 0) <= now]
        return out

    def ask(self, cfg, history, prompt, lang="ru", system=None, extra=None):
        if lang == "uk" and system is None:
            prompt = prompt + "\n(Відповідай українською.)"
        if not cfg.get("gemini_api_key"):
            raise LLMBusy("no key")
        if time.time() < self.cool_until:
            raise LLMBusy("cooldown")
        if not hasattr(self, "model_cool"):
            self.model_cool = {}
        models = self._models(cfg)
        if not models:
            self.cool_until = min(self.model_cool.values())
            raise LLMBusy("quota")
        contents = [{"role": r, "parts": [{"text": t}]} for r, t in history]
        contents.append({"role": "user", "parts": [{"text": prompt}]})
        t0 = time.time()
        mi, net_retry = 0, True
        while True:
            model = models[mi]
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            # Новые модели не принимают temperature/top_p — оставляем только самое необходимое.
            body = {
                "system_instruction": {"parts": [{"text": (system or SYSTEM_PROMPT) + ("\n\n" + extra if extra else "")}]},
                "contents": contents,
            }
            if not isinstance(self.think_mode, dict):
                self.think_mode = {}
            tm = self.think_mode.get(model, 0)
            mode = self.THINK_MODES[tm]
            if mode:
                body["generationConfig"] = {"thinkingConfig": mode}
            try:
                raw = _post(url, body, headers={"x-goog-api-key": cfg["gemini_api_key"]}, as_json=True)
                break
            except urllib.error.HTTPError as e:
                try:
                    detail = e.read().decode("utf-8", "replace")[:300]
                except Exception:
                    detail = ""
                if e.code == 400 and mode and tm < len(self.THINK_MODES) - 1:
                    # модель не знает такую настройку «обдумывания» — пробуем следующую (у каждой модели своя)
                    log.info("Gemini %s: настройка %s не подошла, пробую другую", model, mode)
                    self.think_mode[model] = tm + 1
                    continue
                self.last_error = f"{model} HTTP {e.code}: {detail}"
                log.warning("Gemini: %s", self.last_error)
                if e.code in (429, 404, 500, 502, 503, 504):
                    # лимит или сбой у этой модели — на время переходим на запасную
                    long = e.code == 404 or re.search(r"per ?day|daily|PerDay", detail, re.I)
                    self.model_cool[model] = time.time() + (3600 if long else (60 if e.code == 429 else 20))
                    if mi + 1 < len(models):
                        mi += 1
                        continue
                    self.cool_until = time.time() + (60 if e.code == 429 else 15)
                    raise LLMBusy("quota" if e.code == 429 else f"http {e.code}")
                raise LLMBusy(f"http {e.code}")
            except Exception as e:
                self.last_error = str(e)[:300]
                log.warning("Gemini: %s", self.last_error)
                if net_retry:            # сбой связи — одна быстрая повторная попытка
                    net_retry = False
                    time.sleep(0.5)
                    continue
                self.cool_until = time.time() + 10
                raise LLMBusy("net")
        self.last_ms = int((time.time() - t0) * 1000)
        data = json.loads(raw)
        parts = (data.get("candidates") or [{}])[0].get("content", {}).get("parts", [])
        text = " ".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
        if not text:
            self.last_error = "пустой ответ"
            raise LLMBusy("empty")
        self.last_error = ""
        text = re.sub(r"[*#_`>]+", "", text)
        return short_speech(text, 600)
