"""Управление телевизором (Android TV, например Xiaomi Mi TV) через ADB по сети.

На телевизоре один раз включается «Отладка по USB» (в «Для разработчиков»),
на сервере ставится adb (pkg install android-tools). Сервер подключается к телевизору
по его адресу в Tailscale и «нажимает кнопки пульта», запускает приложения и открывает сайты.
"""
import logging
import re
import shutil
import subprocess
import threading
import urllib.parse

from rutext import normalize

log = logging.getLogger("kasper")
DEV = "tv"
ALIASES = ("телевизор", "телевизоре", "телевизору", "телевизора", "телик", "телике", "телек", "тв",
           "телевізор", "телевізорі")
_lock = threading.Lock()

KEY = {
    "sleep": 223, "wake": 224, "power": 26, "home": 3, "back": 4, "menu": 82,
    "up": 19, "down": 20, "left": 21, "right": 22, "ok": 23,
    "vol_up": 24, "vol_down": 25, "mute": 164,
    "play_pause": 85, "play": 126, "pause": 127, "stop": 86, "next": 87, "prev": 88,
    "ff": 90, "rew": 89, "settings": 176, "input": 178,
}

# название в речи → пакеты (первый установленный)
APPS = {
    "youtube": ["com.google.android.youtube.tv", "com.google.android.youtube.googletv",
                "com.teamsmart.videomanager.tv", "com.liskovsoft.smarttubetv.beta"],
    "ютуб": "youtube", "ютюб": "youtube",
    "браузер": ["com.phlox.tvwebbrowser", "com.cloudmosa.puffinTV", "com.android.chrome",
                "org.mozilla.firefox", "com.opera.browser", "com.opera.sdk.example", "com.tvweb.browser",
                "mark.via.gp", "com.mi.globalbrowser", "com.uc.browser.en"],
    "хром": ["com.android.chrome"], "chrome": "хром",
    "фаерфокс": ["org.mozilla.firefox"], "firefox": "фаерфокс",
    "пуфин": ["com.cloudmosa.puffinTV"], "puffin": "пуфин",
    "тв бро": ["com.phlox.tvwebbrowser"],
    "нетфликс": ["com.netflix.ninja"], "netflix": "нетфликс",
    "мегого": ["com.megogo.application", "com.megogo.tv"], "megogo": "мегого",
    "свит": ["ua.sweet.tv", "tv.sweet.tvplayer"], "sweet": "свит",
    "киевстар": ["ua.kyivstar.tv", "ua.kyivstar.tvapp"],
    "плей маркет": ["com.android.vending"], "маркет": "плей маркет", "google play": "плей маркет",
    "настройки": ["com.android.tv.settings"],
    "патчвол": ["com.mitv.tvhome", "com.mitv.tvhome.atv"], "patchwall": "патчвол",
    "спотифай": ["com.spotify.tv.android"], "spotify": "спотифай",
    "кинопоиск": ["ru.kinopoisk"],
    "твич": ["tv.twitch.android.app"], "twitch": "твич",
    "телеграм": ["org.telegram.messenger"],
    "плеер": ["org.videolan.vlc", "com.mxtech.videoplayer.ad"], "vlc": "плеер",
}

NUM_WORDS = {"один": 1, "одну": 1, "два": 2, "две": 2, "три": 3, "четыре": 4, "пять": 5, "шесть": 6,
             "семь": 7, "восемь": 8, "девять": 9, "десять": 10, "дважды": 2, "трижды": 3}


class TVError(Exception):
    pass


def adb_ok():
    return shutil.which("adb") is not None


def _serial(cfg):
    a = (cfg.get("tv_addr") or "").strip()
    if not a:
        return ""
    return a if ":" in a else a + ":5555"


def _adb(args, timeout=12):
    try:
        r = subprocess.run(["adb"] + args, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise TVError("на сервере нет adb. В Termux выполни: pkg install android-tools")
    except subprocess.TimeoutExpired:
        raise TVError("телевизор не ответил вовремя")
    return (r.stdout or "") + (r.stderr or "")


def connect(cfg):
    s = _serial(cfg)
    if not s:
        raise TVError("не указан адрес телевизора (настройки на странице Каспера)")
    st = _adb(["-s", s, "get-state"], 6).strip()
    if st == "device":
        return s
    out = _adb(["connect", s], 10)
    st = _adb(["-s", s, "get-state"], 6).strip()
    if st == "device":
        return s
    if "unauthorized" in st or "unauthorized" in out:
        raise TVError("подтверди на телевизоре «Разрешить отладку» (отметь «Всегда») и повтори")
    raise TVError("телевизор не на связи — он выключен, не в сети или Tailscale на нём не включён")


def shell(cfg, cmd, timeout=12):
    with _lock:
        s = connect(cfg)
        return _adb(["-s", s, "shell", cmd], timeout)


def key(cfg, name, times=1):
    code = KEY[name]
    cmd = " && ".join([f"input keyevent {code}"] * max(1, min(times, 30)))
    shell(cfg, cmd, 20)


def screen_on(cfg):
    out = shell(cfg, "dumpsys power | grep -E 'mWakefulness=|Display Power: state='")
    return "Awake" in out or "state=ON" in out


def _packages(cfg):
    out = shell(cfg, "pm list packages", 15)
    return {ln.split(":", 1)[1].strip() for ln in out.splitlines() if ln.startswith("package:")}


def _resolve_app(name, pk):
    n = normalize(name).strip()
    n = re.sub(r"^(приложение|программу|программа|прогу|апку)\s+", "", n)
    cand = APPS.get(n)
    if isinstance(cand, str):
        cand = APPS.get(cand)
    if not cand:
        for k, v in APPS.items():
            if k in n or (len(n) > 3 and n in k):
                cand = APPS[v] if isinstance(v, str) else v
                break
    for p in cand or []:
        if p in pk:
            return p
    # по слову в имени пакета: «вк» → …vk…, «ivi» → ru.ivi.client
    w = re.sub(r"[^a-zа-я0-9]", "", n)
    lat = _translit(w)
    for p in sorted(pk):
        parts = re.split(r"[.\-_]", p.lower())
        if lat and any(x == lat or (len(lat) > 3 and lat in x) for x in parts):
            return p
    return None


_TR = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюяіїєґ",
               ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s",
                "t", "u", "f", "h", "c", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya", "i", "yi", "ye", "g"]))


def _translit(s):
    return "".join(_TR.get(c, c) for c in s)


def launch(cfg, pkg):
    out = shell(cfg, f"monkey -p {pkg} -c android.intent.category.LEANBACK_LAUNCHER 1", 15)
    if "No activities found" in out or "aborted" in out.lower():
        shell(cfg, f"monkey -p {pkg} -c android.intent.category.LAUNCHER 1", 15)


def browser_pkg(cfg, pk=None):
    pk = pk or _packages(cfg)
    want = (cfg.get("tv_browser") or "").strip()
    if want and want in pk:
        return want
    for p in APPS["браузер"]:
        if p in pk:
            return p
    return None


def open_url(cfg, url):
    b = browser_pkg(cfg)
    q = url.replace("'", "%27")
    if b:
        shell(cfg, f"am start -a android.intent.action.VIEW -d '{q}' -p {b}")
    else:
        shell(cfg, f"am start -a android.intent.action.VIEW -d '{q}'")


def volume(cfg, value=None, delta=None):
    out = shell(cfg, "media volume --stream 3 --get")
    m = re.search(r"volume is (\d+) in range \[(\d+)\.\.(\d+)\]", out)
    if not m:
        # запасной путь — кнопками
        if delta:
            key(cfg, "vol_up" if delta > 0 else "vol_down", max(1, abs(delta) // 5))
            return None
        raise TVError("не удалось узнать громкость")
    cur, lo, hi = int(m.group(1)), int(m.group(2)), int(m.group(3))
    pct = round((cur - lo) * 100 / max(1, hi - lo))
    if value is None:
        value = pct + delta
    value = max(0, min(100, value))
    new = lo + round(value * (hi - lo) / 100)
    shell(cfg, f"media volume --stream 3 --set {new}")
    return value


def _count(t):
    m = re.search(r"(\d+)\s*(раз|рази|разів)?\b", t)
    if m:
        return int(m.group(1))
    for w, n in NUM_WORDS.items():
        if re.search(rf"\b{w}\b", t):
            return n
    return 1


NAV = [
    (r"\b(вверх|наверх|выше|вгору|догори)\b", "up", "Вверх."),
    (r"\b(вниз|ниже|донизу|униз)\b", "down", "Вниз."),
    (r"\b(влево|налево|ліворуч|вліво)\b", "left", "Влево."),
    (r"\b(вправо|направо|праворуч)\b", "right", "Вправо."),
    (r"\b(ок|окей|ok|выбери|выбрать|нажми ок|подтверди|ввод|enter|обери|вибери)\b", "ok", "Нажал ОК."),
]


def handle(text, cfg):
    """Команда для телевизора → ответ Каспера."""
    try:
        return _handle(text, cfg)
    except TVError as e:
        return f"Телевизор: {e}."
    except Exception as e:
        log.exception("телевизор")
        return f"С телевизором что-то не так: {e}"[:200]


def _handle(text, cfg):
    t = normalize(text)
    t = re.sub(r"\b(каспер|пожалуйста|будь ласка|на|в|у)\b", " ", t)
    for a in ALIASES:
        t = re.sub(rf"\b{a}\b", " ", t)
    t = re.sub(r"\s+", " ", t).strip()

    # --- питание
    if re.search(r"\b(выключи|выключить|выключай|усни|спать|сон|засыпай|вимкни|вимкнути|відключи|"
                 r"отключи|заснуть|в режим сна)\b", t) and not re.search(r"\b(звук|громкост|субтитр)", t):
        key(cfg, "sleep")
        return "Выключил телевизор."
    if re.search(r"\b(включи|включить|проснись|разбуди|прокинься|увімкни|увімкнути|включай)\b", t) and \
            (not t or re.fullmatch(r"(включи|включить|проснись|разбуди|прокинься|увімкни|увімкнути|включай)( его| экран)?", t)):
        key(cfg, "wake")
        return "Включаю телевизор."

    # --- громкость
    if re.search(r"\b(без звука|выключи звук|отключи звук|убери звук|заглуши|вимкни звук|верни звук|включи звук|увімкни звук|поверни звук|"
                 r"мьют|mute)\b", t):
        key(cfg, "mute")
        return "Готово."
    m = re.search(r"(громкост\w*|гучн\w*|звук)\D*(\d{1,3})", t)
    if m:
        v = volume(cfg, value=int(m.group(2)))
        return f"Громкость {v}%." if v is not None else "Готово."
    m = re.search(r"\b(громче|погромче|гучніше|тише|потише|тихіше|прибавь|убавь|сделай громче|сделай тише)\b(?:\D*(\d{1,3}))?", t)
    if m:
        up = m.group(1) in ("громче", "погромче", "гучніше", "прибавь", "сделай громче")
        d = int(m.group(2)) if m.group(2) else 10
        v = volume(cfg, delta=d if up else -d)
        return f"Громкость {v}%." if v is not None else ("Громче." if up else "Тише.")
    if re.search(r"\b(максимальн\w* громкост|на максимум|на всю)\b", t):
        volume(cfg, value=100)
        return "Громкость на максимум."

    # --- воспроизведение
    if re.search(r"\b(пауза|паузу|останови|стоп|зупини|постав на паузу)\b", t):
        key(cfg, "pause")
        return "Пауза."
    if re.search(r"\b(продолжи|продолжай|играй|воспроизведи|продовж|грай|сними с паузы|запусти видео)\b", t):
        key(cfg, "play")
        return "Продолжаю."
    if re.search(r"\b(перемотай|перемотка|промотай|отмотай|перемотати)\b", t):
        back = re.search(r"\b(назад|отмотай|взад)\b", t)
        key(cfg, "rew" if back else "ff", _count(t))
        return "Перематываю назад." if back else "Перематываю вперёд."
    if re.search(r"\b(следующ\w*|дальше|наступн\w*)\b", t) and not re.search(r"\b(вкладк|страниц)", t):
        key(cfg, "next")
        return "Дальше."
    if re.search(r"\b(предыдущ\w*|попередн\w*)\b", t):
        key(cfg, "prev")
        return "Назад."

    # --- кнопки пульта
    if re.search(r"\b(домой|на главн\w*|главный экран|додому|на головн\w*)\b", t):
        key(cfg, "home")
        return "На главный экран."
    if re.fullmatch(r"(назад|вернись|вернись назад|повернись|вийди|выйди|закрой|закрой это|закрий)( \d+ раз\w*)?", t):
        key(cfg, "back", _count(t))
        return "Назад."
    if re.search(r"\b(меню)\b", t):
        key(cfg, "menu")
        return "Меню."
    if re.search(r"\b(источник|вход|hdmi|джерело)\b", t):
        key(cfg, "input")
        return "Выбор источника."
    for rx, k, say in NAV:
        if re.search(rx, t):
            key(cfg, k, _count(t) if k != "ok" else 1)
            return say

    # --- фильмы и сайты
    m = re.search(r"\b(?:найди|включи|поставь|покажи|знайди|увімкни|увімкни|постав)\s+(?:мне\s+)?"
                  r"(?:фильм|кино|сериал|мультфильм|мультик|фільм|серіал)\s+(.+)", t)
    if m:
        q = m.group(1).strip()
        url = "https://www.google.com/search?q=" + urllib.parse.quote(q + " смотреть онлайн")
        open_url(cfg, url)
        return f"Ищу «{q}» в браузере на телевизоре."
    m = re.search(r"\b(?:найди|поищи)\s+(?:на|в)?\s*(?:ютубе|ютуб|youtube)\s+(.+)", t)
    if m:
        q = m.group(1).strip()
        shell(cfg, "am start -a android.intent.action.VIEW -d '" +
              "https://www.youtube.com/results?search_query=" + urllib.parse.quote(q) + "'")
        return f"Ищу «{q}» на YouTube."
    m = re.search(r"\b(?:найди|поищи|загугли|знайди)\s+(?:интернете\s+|гугле\s+)?(.+)", t)
    if m:
        q = m.group(1).strip()
        open_url(cfg, "https://www.google.com/search?q=" + urllib.parse.quote(q))
        return f"Ищу «{q}» на телевизоре."
    m = re.search(r"(?:открой|зайди на|перейди на|відкрий)\s+(?:сайт\s+)?([a-z0-9\-]+(?:\.[a-z0-9\-]+)+\S*)",
                  text.lower())
    if m:
        u = m.group(1)
        open_url(cfg, u if u.startswith("http") else "https://" + u)
        return f"Открываю {u} на телевизоре."

    # --- приложения
    m = re.search(r"\b(?:открой|запусти|включи|відкрий|запусти|увімкни|зайди в|перейди в)\s+(.+)", t)
    if m:
        name = m.group(1).strip()
        pk = _packages(cfg)
        if re.search(r"\b(браузер|интернет|інтернет)\b", name):
            p = browser_pkg(cfg, pk)
        else:
            p = _resolve_app(name, pk)
        if not p:
            return f"Не нашёл на телевизоре приложение «{name}»."
        launch(cfg, p)
        return f"Открываю {name} на телевизоре."
    if re.search(r"\b(что (открыто|включено|запущено)|що (відкрито|увімкнено))\b", t):
        out = shell(cfg, "dumpsys window | grep -E 'mCurrentFocus|mFocusedApp' | head -2")
        m = re.search(r"([a-z][\w.]+)/", out)
        return f"Сейчас открыто: {m.group(1)}." if m else "Не понял, что открыто."

    return ("Для телевизора я умею: включи, выключи, громкость 30, громче, тише, без звука, пауза, продолжи, "
            "перемотай, вверх, вниз, ок, назад, домой, открой YouTube или браузер, найди фильм …")


def test(cfg):
    if not adb_ok():
        return {"ok": False, "error": "на сервере нет adb. В Termux выполни: pkg install android-tools"}
    try:
        s = connect(cfg)
        model = shell(cfg, "getprop ro.product.model").strip()
        on = screen_on(cfg)
        b = browser_pkg(cfg)
        return {"ok": True, "addr": s, "model": model, "screen": "включён" if on else "спит",
                "browser": b or "браузер не найден — поставь, например, TV Bro из Google Play"}
    except TVError as e:
        return {"ok": False, "error": str(e)}
