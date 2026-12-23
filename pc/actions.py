"""Действия Каспера на компьютере: Chrome и папки «Рабочий стол» и «Загрузки».

Уровни доступа:
  open   — посмотреть/открыть: выполняется сразу;
  change — изменить (переименовать, переместить, создать папку): после голосового «да»;
  danger — удалить: после голосового «да» и кнопки на экране; удаляется только в Корзину.
Каспер трогает только эти две папки и ничего за их пределами.
"""
import difflib
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import webbrowser

SITES = {
    "ютуб": "https://www.youtube.com", "youtube": "https://www.youtube.com",
    "гугл": "https://www.google.com", "google": "https://www.google.com",
    "почту": "https://mail.google.com", "почта": "https://mail.google.com",
    "почту гугл": "https://mail.google.com", "джимейл": "https://mail.google.com",
    "википедию": "https://ru.wikipedia.org", "википедия": "https://ru.wikipedia.org",
    "переводчик": "https://translate.google.com", "гугл переводчик": "https://translate.google.com",
    "карты": "https://maps.google.com", "гугл карты": "https://maps.google.com",
    "телеграм": "https://web.telegram.org", "телеграмм": "https://web.telegram.org",
    "фейсбук": "https://www.facebook.com", "инстаграм": "https://www.instagram.com",
    "розетку": "https://rozetka.com.ua", "розетка": "https://rozetka.com.ua",
    "олх": "https://www.olx.ua", "пром": "https://prom.ua",
    "новую почту": "https://novaposhta.ua", "новая почта": "https://novaposhta.ua",
    "погоду": "https://www.google.com/search?q=погода", "календарь": "https://calendar.google.com",
    "диск": "https://drive.google.com", "гугл диск": "https://drive.google.com",
}

FOLDER_WORDS = {
    "загрузки": "downloads", "загрузках": "downloads", "загрузок": "downloads",
    "рабочий стол": "desktop", "рабочем столе": "desktop", "рабочего стола": "desktop",
}


def norm(s):
    s = (s or "").lower().replace("ё", "е")
    s = re.sub(r"[^\w\s.:/-]", " ", s)
    return " ".join(s.split())


# ------------------------------------------------------------------ папки
def _known_folder(guid_str):
    """Путь к системной папке Windows (учитывает перенос в OneDrive)."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

    import uuid
    u = uuid.UUID(guid_str)
    g = GUID(u.fields[0], u.fields[1], u.fields[2], (ctypes.c_ubyte * 8)(*u.bytes[8:]))
    path = ctypes.c_wchar_p()
    if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(path)) != 0:
        return None
    result = path.value
    ctypes.windll.ole32.CoTaskMemFree(path)
    return result


def folders():
    home = os.path.expanduser("~")
    desk = _known_folder("B4BFCC3A-DB2C-424C-B029-7FE99A87C641") or os.path.join(home, "Desktop")
    down = _known_folder("374DE290-123F-4565-9164-39C4925E467B") or os.path.join(home, "Downloads")
    return {"desktop": desk, "downloads": down}


FOLDER_NAMES = {"desktop": "рабочем столе", "downloads": "загрузках"}
FOLDER_TO = {"desktop": "на рабочий стол", "downloads": "в загрузки"}


def inside_allowed(path):
    real = os.path.realpath(path)
    for root in folders().values():
        r = os.path.realpath(root)
        try:
            if os.path.commonpath([real, r]) == r:
                return True
        except ValueError:
            continue
    return False


def list_entries(where=None):
    out = []
    for key, root in folders().items():
        if where and key != where:
            continue
        try:
            for name in os.listdir(root):
                if name.lower() in ("desktop.ini", "thumbs.db") or name.startswith("~$"):
                    continue
                full = os.path.join(root, name)
                try:
                    mtime = os.path.getmtime(full)
                except OSError:
                    mtime = 0
                out.append({"name": name, "path": full, "folder": key, "mtime": mtime,
                            "is_dir": os.path.isdir(full)})
        except OSError:
            pass
    return out


def _clean_name(name):
    base = os.path.splitext(name)[0] if not name.startswith(".") else name
    return norm(re.sub(r"[_\-.()\[\]]+", " ", base))


def find(spoken, where=None):
    """Ищет файл/папку по сказанному названию. Возвращает (лучший, оценка)."""
    q = norm(spoken)
    q = re.sub(r"^(файл|папку|папка|документ)\s+", "", q)
    if not q:
        return None, 0
    qtok = set(q.split())
    best, best_score = None, 0.0
    for e in list_entries(where):
        n = _clean_name(e["name"])
        ntok = set(n.split())
        overlap = len(qtok & ntok) / max(len(qtok), 1)
        ratio = difflib.SequenceMatcher(None, q, n).ratio()
        score = max(overlap * 0.9 + ratio * 0.1, ratio)
        if q in n:
            score = max(score, 0.85)
        if score > best_score:
            best, best_score = e, score
    return best, best_score


def describe(e):
    kind = "папку" if e["is_dir"] else "файл"
    return f"{kind} «{e['name']}» на {FOLDER_NAMES[e['folder']]}" if e["folder"] == "desktop" \
        else f"{kind} «{e['name']}» в {FOLDER_NAMES[e['folder']]}"


# ------------------------------------------------------------------ Chrome
def chrome_path():
    if sys.platform != "win32":
        return None
    cands = []
    try:
        import winreg
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe") as k:
                    cands.append(winreg.QueryValue(k, None))
            except OSError:
                pass
    except ImportError:
        pass
    for env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if base:
            cands.append(os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"))
    for c in cands:
        if c and os.path.exists(c):
            return c
    return None


def open_url(url):
    exe = chrome_path()
    if exe:
        subprocess.Popen([exe, url], close_fds=True)
    else:
        webbrowser.open(url)


def open_path(path):
    if sys.platform == "win32":
        os.startfile(path)  # noqa
    else:
        subprocess.Popen(["xdg-open", path])


def to_trash(path):
    from send2trash import send2trash
    send2trash(path)


# ------------------------------------------------------------------ разбор команд
class Plan:
    """Что сделать: level = open/change/danger, run = функция, say = что сказать."""

    def __init__(self, level, say, run=None, confirm=None, undo=None):
        self.level, self.say, self.run, self.confirm, self.undo = level, say, run, confirm, undo


def _folder_of(text):
    for w, key in FOLDER_WORDS.items():
        if w in text:
            return key
    return None


def _strip_where(s):
    return re.sub(r"\s*(в|из|на|с)\s+(загрузк\w*|рабоч\w+\s+стол\w*)\s*$", "", s).strip()


def _site_url(name):
    n = norm(name)
    n = re.sub(r"^(сайт|страницу)\s+", "", n)
    if n in SITES:
        return SITES[n]
    dom = n.replace(" точка ", ".").replace(" ", "")
    if re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+(/\S*)?", dom):
        return "https://" + dom
    return None


UK = [
    ("відкрий", "открой"), ("покажи", "покажи"), ("запусти", "запусти"), ("увімкни", "включи"),
    ("знайди в гуглі", "найди в гугле"), ("пошукай в гуглі", "поищи в гугле"),
    ("знайди в браузері", "найди в браузере"), ("пошукай в браузері", "поищи в браузере"),
    ("що нового", "что нового"), ("що є", "что есть"), ("що лежить", "что лежит"), ("що", "что"),
    ("які файли", "какие файлы"), ("завантаженнях", "загрузках"), ("завантаження", "загрузки"),
    ("робочому столі", "рабочем столе"), ("робочий стіл", "рабочий стол"), ("робочого столу", "рабочего стола"),
    ("видали", "удали"), ("перейменуй", "переименуй"), ("перемісти", "перемести"), ("перенеси", "перенеси"),
    ("створи", "создай"), ("зроби", "сделай"), ("нову", "новую"), ("папку", "папку"), ("теку", "папку"),
    ("скасуй останню дію", "отмени последнее действие"), ("відміни останню дію", "отмени последнее действие"),
    ("поверни як було", "верни как было"), ("сайт", "сайт"), ("хром", "хром"), ("ютуб", "ютуб"),
    ("на", "на"), ("у", "в"), ("з", "из"), ("файл", "файл"),
    ("нотатку", "заметку"), ("нагадування", "напоминание"),
    ("закрий", "закрой"), ("згорни", "сверни"), ("згорнути", "свернуть"), ("розгорни", "разверни"),
    ("всі вікна", "все окна"), ("все", "все"), ("вікно", "окно"), ("вкладку", "вкладку"),
    ("наступна вкладка", "следующая вкладка"), ("попередня вкладка", "предыдущая вкладка"),
    ("нова вкладка", "новая вкладка"), ("оновити сторінку", "обнови страницу"), ("онови сторінку", "обнови страницу"),
    ("онови", "обнови"), ("сторінку", "страницу"), ("гортай", "листай"), ("прогорни", "пролистай"),
    ("вниз", "вниз"), ("вгору", "вверх"), ("догори", "вверх"), ("нижче", "ниже"), ("вище", "выше"),
    ("перемкнись на", "переключись на"), ("перейди до", "перейди в"), ("ліворуч", "влево"), ("праворуч", "вправо"),
    ("вліво", "влево"), ("вправо", "вправо"), ("скопіюй", "скопируй"), ("встав", "вставь"), ("виріж", "вырежи"),
    ("виділи все", "выдели все"), ("скасуй", "отмени"), ("збережи", "сохрани"), ("натисни", "нажми"),
    ("надрукуй", "напечатай"), ("збільш масштаб", "увеличь масштаб"), ("зменш масштаб", "уменьши масштаб"),
    ("назад", "назад"), ("вперед", "вперед"), ("повернись назад", "вернись назад"),
]

UK_SAY = [
    ("Не дождался ответа, ничего не делаю.", "Не дочекався відповіді, нічого не роблю."),
    ("Там уже есть файл с таким названием.", "Там уже є файл з такою назвою."),
    ("» на рабочем столе и в загрузках.", "» на робочому столі та в завантаженнях."),
    ("Хорошо, ничего не делаю.", "Добре, нічого не роблю."),
    ("Подтверди кнопкой на экране.", "Підтверди кнопкою на екрані."),
    ("Отменить последнее изменение?", "Скасувати останню зміну?"),
    ("Готово, удалил в Корзину.", "Готово, видалив у Кошик."),
    ("? Это уйдёт в Корзину.", "? Це піде в Кошик."),
    ("Скажи «да» или «нет».", "Скажи «так» або «ні»."),
    ("Готово, переименовал.", "Готово, перейменував."), ("Готово, переместил.", "Готово, перемістив."),
    ("Готово, создал папку.", "Готово, створив папку."), ("Такая папка уже есть.", "Така папка вже є."),
    ("Нечего отменять.", "Нічого скасовувати."), ("Открываю браузер.", "Відкриваю браузер."),
    ("Открываю поиск: ", "Відкриваю пошук: "), ("Открываю ", "Відкриваю "), ("Открываю.", "Відкриваю."),
    ("Там пусто.", "Там порожньо."), ("Последние: ", "Останні: "), ("Он уже там.", "Він уже там."),
    ("Ищу сайт ", "Шукаю сайт "), ("Не нашёл «", "Не знайшов «"), ("Отменено.", "Скасовано."),
    ("Не получилось: ", "Не вдалося: "), ("Не расслышал.", "Не розчув."), ("Слушаю", "Слухаю"),
    ("Удалить ", "Видалити "), ("Переименовать ", "Перейменувати "), ("Переместить ", "Перемістити "),
    ("Создать папку «", "Створити папку «"), (" на рабочем столе", " на робочому столі"),
    (" в загрузках", " у завантаженнях"), ("на рабочий стол", "на робочий стіл"),
    ("в загрузки", "у завантаження"), ("файл «", "файл «"), ("папку «", "папку «"), ("» в «", "» на «"),
    ("Файл «", "Файл «"), ("» уже есть.", "» вже є."), ("Компьютер подключён.", "Компʼютер підключено."),
    ("Каспер на связи.", "Каспер на звʼязку."),
    ("Несохранённые файлы пропадут.", "Незбережені файли зникнуть."),
    ("Выключить компьютер", "Вимкнути компʼютер"), ("Перезагрузить компьютер", "Перезавантажити компʼютер"),
    ("Выключаю через 30 секунд. Чтобы отменить, скажи: отмени выключение.",
     "Вимикаю за 30 секунд. Щоб скасувати, скажи: скасуй вимкнення."),
    ("Перезагружаю через 30 секунд. Чтобы отменить, скажи: отмени выключение.",
     "Перезавантажую за 30 секунд. Щоб скасувати, скажи: скасуй вимкнення."),
    ("Перевести компьютер в сон?", "Приспати компʼютер?"), ("Усыпляю.", "Присипляю."),
    ("Отменил выключение.", "Скасував вимкнення."), ("Блокирую.", "Блокую."),
    ("Не нашёл программу «", "Не знайшов програму «"),
    ("Будильник!", "Будильник!"), ("Время вышло!", "Час вийшов!"),
    ("Звонить я умею только с телефона.", "Дзвонити я вмію тільки з телефона."),
]


def uk_to_ru(text):
    t = " " + norm(re.sub(r"['’ʼ`]", "", text)) + " "
    for uk, ru in UK:
        t = t.replace(" " + uk + " ", " " + ru + " ")
    return t.strip()


def say_uk(s):
    for ru, uk in UK_SAY:
        s = s.replace(ru, uk)
    return s


def plan(text, last_undo=None, lang="ru"):
    """Разбирает фразу. Возвращает Plan или None (тогда команду обработает сервер)."""
    t = uk_to_ru(text) if lang == "uk" else norm(text)
    t = re.sub(r"^(каспер|пожалуйста)\s+", "", t)

    # --- браузер ---
    m = re.match(r"^(?:загугли|погугли|найди в гугле|поищи в гугле|найди в браузере|поищи в браузере|"
                 r"открой в браузере поиск)\s+(.+)$", t)
    if m:
        q = m.group(1)
        return Plan("open", f"Открываю поиск: {q}.",
                    lambda: open_url("https://www.google.com/search?q=" + urllib.parse.quote(q)))
    if re.fullmatch(r"(открой|запусти|включи)\s+(браузер|хром|chrome|гугл хром)", t):
        return Plan("open", "Открываю браузер.", lambda: open_url("https://www.google.com"))

    # --- папки ---
    m = re.fullmatch(r"(?:открой|покажи)\s+(?:папку\s+)?(загрузки|рабочий стол)", t)
    if m:
        key = FOLDER_WORDS[m.group(1)]
        return Plan("open", "Открываю.", lambda: open_path(folders()[key]))
    m = re.match(r"^(?:что|какие файлы|какие новые файлы|что нового)\s+(?:лежит\s+|есть\s+|у меня\s+)?"
                 r"(в загрузках|на рабочем столе)", t)
    if m:
        key = _folder_of(m.group(1))
        items = sorted(list_entries(key), key=lambda e: -e["mtime"])[:5]
        if not items:
            return Plan("open", "Там пусто.")
        names = ", ".join(os.path.splitext(e["name"])[0] for e in items)
        return Plan("open", f"Последние: {names}.")

    # --- отменить последнее изменение ---
    if re.fullmatch(r"(отмени|верни)\s+(последнее действие|как было|обратно|изменение)", t):
        if not last_undo:
            return Plan("open", "Нечего отменять.")
        return Plan("change", "Вернуть как было?", last_undo, confirm="Отменить последнее изменение?")

    # --- удалить (только в Корзину) ---
    m = re.match(r"^(?:удали|сотри|выкинь)\s+(.+)$", t)
    if m and not re.search(r"заметк|напоминани", t):
        where = _folder_of(m.group(1))
        name = _strip_where(m.group(1))
        e, score = find(name, where)
        if not e or score < 0.5:
            return Plan("open", f"Не нашёл «{name}» на рабочем столе и в загрузках.")
        path = e["path"]

        def run():
            if not inside_allowed(path):
                raise PermissionError("вне разрешённых папок")
            to_trash(path)
        return Plan("danger", "Готово, удалил в Корзину.", run,
                    confirm=f"Удалить {describe(e)}? Это уйдёт в Корзину.")

    # --- переименовать ---
    m = re.match(r"^переименуй\s+(.+?)\s+в\s+(.+)$", t)
    if m:
        e, score = find(_strip_where(m.group(1)))
        if not e or score < 0.5:
            return Plan("open", f"Не нашёл «{m.group(1)}».")
        new_base = m.group(2).strip()
        ext = "" if e["is_dir"] else os.path.splitext(e["name"])[1]
        new_name = re.sub(r'[\\/:*?"<>|]', "", new_base) + ext
        src = e["path"]
        dst = os.path.join(os.path.dirname(src), new_name)
        if os.path.exists(dst):
            return Plan("open", f"Файл «{new_name}» уже есть.")

        def run():
            if not inside_allowed(src) or not inside_allowed(os.path.dirname(dst)):
                raise PermissionError
            os.rename(src, dst)
        return Plan("change", "Готово, переименовал.", run,
                    confirm=f"Переименовать {describe(e)} в «{new_name}»?",
                    undo=lambda: os.rename(dst, src))

    # --- переместить ---
    m = re.match(r"^(?:перемести|перенеси|переложи)\s+(.+?)\s+(в загрузки|на рабочий стол)$", t)
    if m:
        target = FOLDER_WORDS[m.group(2).split(" ", 1)[1]]
        e, score = find(m.group(1))
        if not e or score < 0.5:
            return Plan("open", f"Не нашёл «{m.group(1)}».")
        if e["folder"] == target:
            return Plan("open", "Он уже там.")
        src = e["path"]
        dst = os.path.join(folders()[target], e["name"])
        if os.path.exists(dst):
            return Plan("open", "Там уже есть файл с таким названием.")

        def run():
            shutil.move(src, dst)
        return Plan("change", "Готово, переместил.", run,
                    confirm=f"Переместить {describe(e)} {FOLDER_TO[target]}?",
                    undo=lambda: shutil.move(dst, src))

    # --- создать папку ---
    m = re.match(r"^(?:создай|сделай)\s+(?:новую\s+)?папку\s+(.+?)(?:\s+(в загрузках|на рабочем столе))?$", t)
    if m:
        key = FOLDER_WORDS.get(m.group(2) or "", "desktop")
        name = re.sub(r'[\\/:*?"<>|]', "", m.group(1)).strip()
        path = os.path.join(folders()[key], name)
        if os.path.exists(path):
            return Plan("open", "Такая папка уже есть.")
        return Plan("change", "Готово, создал папку.", lambda: os.makedirs(path),
                    confirm=f"Создать папку «{name}» на {FOLDER_NAMES[key]}?"
                    if key == "desktop" else f"Создать папку «{name}» в {FOLDER_NAMES[key]}?",
                    undo=lambda: os.rmdir(path))

    # --- окна, вкладки, клавиши ---
    p = control_plan(t)
    if p:
        return p

    # --- закрыть окно / программу / папку ---
    m = re.match(r"^(?:закрой|закрыть|заверши|завершить|выключи|выйди из|вийди з|закрий)\s+"
                 r"(?:программу\s+|приложение\s+|програму\s+|застосунок\s+|папку\s+|окно\s+)?(.+)$", t)
    if m and not re.search(r"компьютер|комп.ютер|звук|свет|музык|фонар|будильник|таймер|напоминан|заказ", t):
        what = m.group(1).strip()
        if not re.search(r"\bпапк|\bокно", t):
            proc = find_process(what)
            if proc:
                return Plan("open", f"Закрываю {what}.", lambda: close_process(proc))
        w = find_window(what)
        if w:
            return Plan("open", f"Закрываю {what}.", lambda: close_window(w[0]))
        return Plan("open", f"Не вижу открытого окна или программы «{what}».")

    # --- диски и любые папки ---
    m = re.fullmatch(r"(?:открой|покажи|зайди в|зайди на|перейди в)\s+(?:локальный\s+)?диск\s+([a-zа-я])", t)
    if m:
        letter = DRIVE_LETTERS.get(m.group(1), m.group(1)).upper()
        path = letter + ":\\"
        if not os.path.exists(path):
            return Plan("open", f"Диска {letter} на этом компьютере нет.")
        return Plan("open", f"Открываю диск {letter}.", lambda: open_path(path))
    m = re.fullmatch(r"(?:открой|покажи|зайди в|перейди в)\s+(?:папку\s+|папка\s+)?(документы|мои документы|"
                     r"изображения|картинки|фото|фотографии|музыку|музыка|видео)", t)
    if m:
        path = special_folder(m.group(1))
        if path:
            return Plan("open", "Открываю.", lambda: open_path(path))
    m = re.match(r"^(?:открой|покажи|зайди в|перейди в)\s+папку\s+(.+)$", t)
    if m:
        path = find_folder(m.group(1))
        if path:
            return Plan("open", f"Открываю папку {os.path.basename(path.rstrip(os.sep)) or path}.",
                        lambda: open_path(path))
        return Plan("open", f"Не нашёл папку «{m.group(1)}».")

    # --- открыть сайт или файл ---
    m = re.match(r"^(?:открой|запусти|покажи|зайди в)\s+(.+)$", t)
    if m:
        what = m.group(1)
        url = _site_url(what)
        if url:
            return Plan("open", "Открываю.", lambda: open_url(url))
        e, score = find(_strip_where(what), _folder_of(what))
        if e and score >= 0.5:
            path = e["path"]
            return Plan("open", f"Открываю {os.path.splitext(e['name'])[0]}.", lambda: open_path(path))
        if re.match(r"^(сайт|страницу)\s", what):
            q = re.sub(r"^(сайт|страницу)\s+", "", what)
            return Plan("open", f"Ищу сайт {q}.",
                        lambda: open_url("https://www.google.com/search?q=" + urllib.parse.quote(q)))
        try:
            found = find_program(what)
        except Exception:
            found = None
        if found:
            ppath, pname = found
            return Plan("open", f"Открываю {pname}.", lambda: open_path(ppath))
        path = find_folder(what, strict=True)
        if path:
            return Plan("open", f"Открываю папку {os.path.basename(path.rstrip(os.sep))}.", lambda: open_path(path))
        return None  # пусть сервер попробует понять
    return None


# ------------------------------------------------------------------ программы, звук, питание
PROGRAM_ALIASES = {
    "ворд": "word", "word": "word", "эксель": "excel", "ексель": "excel", "excel": "excel",
    "поверпоинт": "powerpoint", "пауэрпоинт": "powerpoint", "аутлук": "outlook",
    "телеграм": "telegram", "телеграмм": "telegram", "вайбер": "viber", "скайп": "skype",
    "зум": "zoom", "тимс": "teams", "дискорд": "discord", "стим": "steam", "спотифай": "spotify",
    "фотошоп": "photoshop", "эни деск": "anydesk", "энидеск": "anydesk", "тим вьювер": "teamviewer",
    "тимвьювер": "teamviewer", "файрфокс": "firefox", "мозилу": "firefox", "опера": "opera",
    "едж": "edge", "эдж": "edge", "вэ эс код": "visual studio code", "акробат": "acrobat",
    "один с": "1c", "1с": "1c", "один эс": "1c", "вордпад": "wordpad",
}
SYSTEM_PROGRAMS = {
    "калькулятор": "calc.exe", "блокнот": "notepad.exe", "проводник": "explorer.exe",
    "провідник": "explorer.exe", "диспетчер задач": "taskmgr.exe", "диспетчер завдань": "taskmgr.exe",
    "панель управления": "control.exe", "панель керування": "control.exe",
    "параметры": "ms-settings:", "настройки": "ms-settings:", "налаштування": "ms-settings:",
    "пейнт": "mspaint.exe", "paint": "mspaint.exe", "командную строку": "cmd.exe",
    "командний рядок": "cmd.exe", "ножницы": "snippingtool.exe", "ножиці": "snippingtool.exe",
}
TRANSLIT = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюяіїєґ",
                    ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p",
                     "r", "s", "t", "u", "f", "h", "ts", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya",
                     "i", "yi", "ye", "g"]))


def translit(s):
    return "".join(TRANSLIT.get(ch, ch) for ch in s.lower())


def _start_menu_links():
    roots = [os.path.join(os.environ.get("PROGRAMDATA", r"C:\ProgramData"), r"Microsoft\Windows\Start Menu\Programs"),
             os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs"),
             folders()["desktop"]]
    out = []
    for r in roots:
        for dp, _, files in os.walk(r):
            for f in files:
                if f.lower().endswith((".lnk", ".url")) and not re.search(r"uninstall|удал|readme|help", f, re.I):
                    out.append((os.path.splitext(f)[0], os.path.join(dp, f)))
    return out


def find_program(spoken):
    """«ворд» → путь к ярлыку Word (или команда Windows). None — не нашёл."""
    q = norm(spoken)
    q = re.sub(r"^(программу|приложение|програму|застосунок)\s+", "", q)
    if q in SYSTEM_PROGRAMS:
        return SYSTEM_PROGRAMS[q], q
    target = PROGRAM_ALIASES.get(q) or translit(q)
    best, best_score = None, 0.0
    for name, path in _start_menu_links():
        n = name.lower()
        score = difflib.SequenceMatcher(None, target, n).ratio()
        if target in n.split() or n.startswith(target):
            score = max(score, 0.9)
        elif target in n:
            score = max(score, 0.75)
        if score > best_score:
            best, best_score = (path, name), score
    if best_score >= 0.6:
        return best
    # приложения из Microsoft Store (Калькулятор, Фото, Параметры и т. п.)
    for name, appid in _store_apps():
        n = name.lower()
        score = difflib.SequenceMatcher(None, target, n).ratio()
        if target in n.split() or n.startswith(target) or q in n:
            score = max(score, 0.9)
        if score > best_score:
            best, best_score = ("shell:AppsFolder\\" + appid, name), score
    return best if best_score >= 0.6 else None


_store_cache = {"t": 0, "items": []}


def _store_apps():
    """Список всех приложений меню Пуск (включая Store) через PowerShell, кэш на 10 минут."""
    import time
    if sys.platform != "win32":
        return []
    if time.time() - _store_cache["t"] < 600:
        return _store_cache["items"]
    items = []
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                              "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                              "Get-StartApps | ForEach-Object { $_.Name + \"`t\" + $_.AppID }"],
                             capture_output=True, timeout=15, creationflags=0x08000000)
        for line in out.stdout.decode("utf-8", "replace").splitlines():
            if "\t" in line:
                name, appid = line.split("\t", 1)
                items.append((name.strip(), appid.strip()))
    except Exception:
        pass
    _store_cache.update(t=time.time(), items=items)
    return items


# ------------------------------------------------------------------ закрытие программ
PROC_ALIASES = {
    "хром": "chrome", "гугл хром": "chrome", "браузер": "chrome", "chrome": "chrome", "гугл": "chrome",
    "ворд": "winword", "word": "winword", "эксель": "excel", "ексель": "excel", "excel": "excel",
    "поверпоинт": "powerpnt", "пауэрпоинт": "powerpnt", "аутлук": "outlook", "телеграм": "telegram",
    "телеграмм": "telegram", "вайбер": "viber", "скайп": "skype", "зум": "zoom", "тимс": "teams",
    "дискорд": "discord", "стим": "steam", "спотифай": "spotify", "фотошоп": "photoshop",
    "энидеск": "anydesk", "эни деск": "anydesk", "тимвьювер": "teamviewer", "файрфокс": "firefox",
    "опера": "opera", "едж": "msedge", "эдж": "msedge", "блокнот": "notepad", "калькулятор": "calculatorapp",
    "пейнт": "mspaint", "диспетчер задач": "taskmgr", "вэ эс код": "code", "акробат": "acrobat",
    "проигрыватель": "wmplayer", "медиаплеер": "wmplayer", "вэлси": "vlc", "влц": "vlc",
}
PROTECTED = {"explorer", "svchost", "winlogon", "csrss", "lsass", "system", "dwm", "services", "smss",
             "wininit", "kasper", "fontdrvhost", "spoolsv", "registry", "audiodg", "sihost", "ctfmon"}


def _running():
    out = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True, timeout=10,
                         creationflags=0x08000000)
    names = set()
    for line in out.stdout.decode("cp866", "replace").splitlines():
        if line.startswith('"'):
            names.add(line.split('","')[0].strip('"'))
    return names


def find_process(spoken):
    """«хром» → «chrome.exe», если такая программа запущена."""
    if sys.platform != "win32":
        return None
    q = norm(spoken)
    target = PROC_ALIASES.get(q) or translit(q).replace(" ", "")
    best, best_score = None, 0.0
    for name in _running():
        base = name.lower()[:-4] if name.lower().endswith(".exe") else name.lower()
        if base in PROTECTED:
            continue
        score = difflib.SequenceMatcher(None, target, base).ratio()
        if base == target or base.startswith(target) or (len(target) >= 4 and target in base):
            score = max(score, 0.95)
        if score > best_score:
            best, best_score = name, score
    return best if best_score >= 0.7 else None


def close_process(name):
    """Закрывает программу так же, как крестик: она сама спросит, сохранить ли файлы."""
    subprocess.run(["taskkill", "/IM", name], capture_output=True, timeout=10, creationflags=0x08000000)


def _hotkey(*vks):
    import ctypes
    for vk in vks:
        ctypes.windll.user32.keybd_event(vk, 0, 0, 0)
    for vk in reversed(vks):
        ctypes.windll.user32.keybd_event(vk, 0, 2, 0)


# ------------------------------------------------------------------ любые папки
DRIVE_LETTERS = {"с": "c", "д": "d", "е": "e", "ф": "f", "г": "g", "ц": "c", "де": "d", "це": "c", "ди": "d"}
SPECIAL = {"документы": "FDD39AD0-238F-46AF-ADB4-6C85480369C7", "мои документы": "FDD39AD0-238F-46AF-ADB4-6C85480369C7",
           "изображения": "33E28130-4E1E-4676-835A-98395C3BC3BB", "картинки": "33E28130-4E1E-4676-835A-98395C3BC3BB",
           "фото": "33E28130-4E1E-4676-835A-98395C3BC3BB", "фотографии": "33E28130-4E1E-4676-835A-98395C3BC3BB",
           "музыку": "4BD8D571-6D19-48D3-BE97-422220080E43", "музыка": "4BD8D571-6D19-48D3-BE97-422220080E43",
           "видео": "18989B1D-99B5-455B-841C-AB7C74E4DDFC"}


def special_folder(word):
    g = SPECIAL.get(word)
    return _known_folder(g) if g else None


_folder_cache = {"t": 0, "items": []}
SKIP_DIRS = {"windows", "program files", "program files (x86)", "programdata", "appdata", "$recycle.bin",
             "system volume information", "node_modules", ".git", "__pycache__", "winsxs", "recovery"}


def _folder_index():
    """Все папки (до 4 уровней) в профиле пользователя и на всех дисках. Кэш на 5 минут."""
    import string
    import time
    if time.time() - _folder_cache["t"] < 300 and _folder_cache["items"]:
        return _folder_cache["items"]
    roots = [os.path.expanduser("~")]
    if sys.platform == "win32":
        roots += [f"{d}:\\" for d in string.ascii_uppercase if os.path.exists(f"{d}:\\")]
    items, seen, t0 = [], set(), time.time()
    for root in roots:
        base_depth = root.rstrip("\\/").count(os.sep)
        for dp, dirs, _ in os.walk(root):
            if time.time() - t0 > 6 or len(items) > 60000:
                break
            depth = dp.rstrip("\\/").count(os.sep) - base_depth
            dirs[:] = [d for d in dirs if d.lower() not in SKIP_DIRS and not d.startswith((".", "$"))]
            if depth >= 4:
                dirs[:] = []
            for d in dirs:
                full = os.path.join(dp, d)
                key = full.lower()
                if key not in seen:
                    seen.add(key)
                    items.append((d, full))
    _folder_cache.update(t=time.time(), items=items)
    return items


def find_folder(spoken, strict=False):
    """«папку отчёты 2024» → путь к самой похожей папке на компьютере."""
    q = norm(spoken)
    q = re.sub(r"^(папку|папка|теку)\s+", "", q)
    q = re.sub(r"\s+(на|в)\s+(диске|диск)\s+\w$", "", q)
    if not q:
        return None
    alts = {q, translit(q)}
    best, best_score = None, 0.0
    for name, path in _folder_index():
        n = _clean_name(name)
        for a in alts:
            score = difflib.SequenceMatcher(None, a, n).ratio()
            if n == a:
                score = 1.0
            elif a in n.split() or n.startswith(a):
                score = max(score, 0.85)
            # ближе к корню — чуть выше
            score -= 0.01 * path.count(os.sep)
            if score > best_score:
                best, best_score = path, score
    return best if best_score >= (0.8 if strict else 0.6) else None


def _key(vk, times=1):
    import ctypes
    for _ in range(times):
        ctypes.windll.user32.keybd_event(vk, 0, 0, 0)
        ctypes.windll.user32.keybd_event(vk, 0, 2, 0)


def media(cmd):
    vk = {"play": 0xB3, "pause": 0xB3, "next": 0xB0, "prev": 0xB1}[cmd]
    _key(vk)


def volume(cmd, value=None):
    if cmd == "up":
        _key(0xAF, int(round(value / 2)) if value else 5)          # одно нажатие = 2%
    elif cmd == "down":
        _key(0xAE, int(round(value / 2)) if value else 5)
    elif cmd in ("mute", "unmute"):
        _key(0xAD)
    elif cmd == "set":
        _key(0xAE, 50)
        _key(0xAF, int(round((value or 0) / 2)))


def brightness(cmd, value=None):
    """Яркость экрана ноутбука (через WMI). На обычных мониторах ПК Windows менять её не умеет."""
    ps = ("$m = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness -ErrorAction Stop | Select -First 1; "
          "$cur = [int]$m.CurrentBrightness; ")
    v = int(value or 20)
    if cmd == "set":
        ps += f"$new = {max(0, min(100, v))}; "
    elif cmd == "up":
        ps += f"$new = [Math]::Min(100, $cur + {v}); "
    else:
        ps += f"$new = [Math]::Max(0, $cur - {v}); "
    ps += ("Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods | Select -First 1 | "
           "Invoke-CimMethod -MethodName WmiSetBrightness -Arguments @{Timeout=1; Brightness=[byte]$new} | Out-Null; "
           "Write-Output $new")
    out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                         capture_output=True, timeout=20, creationflags=0x08000000)
    if out.returncode != 0 or not out.stdout.strip():
        raise RuntimeError("яркость этого экрана Windows менять не даёт (обычно так у внешних мониторов)")


def power(cmd, delay=30):
    import ctypes
    if cmd == "lock":
        ctypes.windll.user32.LockWorkStation()
    elif cmd == "shutdown":
        subprocess.run(["shutdown", "/s", "/t", str(delay)], creationflags=0x08000000)
    elif cmd == "restart":
        subprocess.run(["shutdown", "/r", "/t", str(delay)], creationflags=0x08000000)
    elif cmd == "cancel_shutdown":
        subprocess.run(["shutdown", "/a"], creationflags=0x08000000)
    elif cmd == "sleep":
        subprocess.run(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"], creationflags=0x08000000)


def server_action_plan(a, remote=False):
    """Команда от сервера → Plan (что сказать и что сделать)."""
    t = a.get("type")
    if t == "media":
        return Plan("open", "", lambda: media(a["cmd"]))
    if t == "volume":
        return Plan("open", "", lambda: volume(a["cmd"], a.get("value")))
    if t == "brightness":
        return Plan("open", "", lambda: brightness(a.get("cmd", "set"), a.get("value")))
    if t == "url" and a.get("url"):
        return Plan("open", "", lambda: open_url(a["url"]))
    if t == "open":
        found = find_program(a.get("name", ""))
        if not found:
            return Plan("open", f"Не нашёл программу «{a.get('name', '')}».")
        path, name = found
        return Plan("open", f"Открываю {name}.", lambda: open_path(path))
    if t == "pc":
        cmd = a["cmd"]
        if cmd == "lock":
            return Plan("open", "Блокирую.", lambda: power("lock"))
        if cmd == "cancel_shutdown":
            return Plan("open", "Отменил выключение.", lambda: power("cancel_shutdown"))
        if cmd == "sleep":
            if remote:
                return Plan("open", "", lambda: power("sleep"))
            return Plan("change", "Усыпляю.", lambda: power("sleep"), confirm="Перевести компьютер в сон?")
        if cmd in ("shutdown", "restart"):
            what = "Выключить компьютер" if cmd == "shutdown" else "Перезагрузить компьютер"
            done = ("Выключаю через 30 секунд. Чтобы отменить, скажи: отмени выключение."
                    if cmd == "shutdown" else "Перезагружаю через 30 секунд. Чтобы отменить, скажи: отмени выключение.")
            if remote:   # уже подтвердили голосом на телефоне
                return Plan("open", "", lambda: power(cmd, 60))
            return Plan("danger", done, lambda: power(cmd, 30), confirm=f"{what}? Несохранённые файлы пропадут.")
    return None


# ------------------------------------------------------------------ окна, вкладки, клавиши
VK = {"enter": 0x0D, "энтер": 0x0D, "ввод": 0x0D, "пробел": 0x20, "escape": 0x1B, "эскейп": 0x1B, "эскейв": 0x1B,
      "таб": 0x09, "tab": 0x09, "удалить": 0x2E, "делит": 0x2E, "бэкспейс": 0x08, "стереть": 0x08,
      "вверх": 0x26, "вниз": 0x28, "влево": 0x25, "вправо": 0x27, "home": 0x24, "end": 0x23,
      "пейдж даун": 0x22, "пейдж ап": 0x21, "f5": 0x74, "f11": 0x7A, "виндовс": 0x5B, "пуск": 0x5B}
CTRL, SHIFT, ALT, WIN = 0x11, 0x10, 0x12, 0x5B


def _wheel(clicks):
    import ctypes
    ctypes.windll.user32.mouse_event(0x0800, 0, 0, int(clicks * 120), 0)


def _fg():
    import ctypes
    return ctypes.windll.user32.GetForegroundWindow()


def _show(h, cmd):
    import ctypes
    ctypes.windll.user32.ShowWindow(h, cmd)


def _focus(h):
    import ctypes
    u = ctypes.windll.user32
    if u.IsIconic(h):
        u.ShowWindow(h, 9)
    u.keybd_event(ALT, 0, 0, 0)          # иначе Windows не даёт фоновой программе переключать окна
    u.SetForegroundWindow(h)
    u.keybd_event(ALT, 0, 2, 0)


def close_window(h):
    import ctypes
    ctypes.windll.user32.PostMessageW(h, 0x0010, 0, 0)    # WM_CLOSE — как крестик


def _procs():
    out = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True, timeout=10,
                         creationflags=0x08000000)
    res = {}
    for line in out.stdout.decode("cp866", "replace").splitlines():
        parts = line.strip().strip('"').split('","')
        if len(parts) >= 2 and parts[1].isdigit():
            res[int(parts[1])] = parts[0].lower()
    return res


def list_windows():
    """[(hwnd, заголовок, программа)] — все видимые окна."""
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    procs = _procs()
    out = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def cb(h, _):
        if u.IsWindowVisible(h):
            n = u.GetWindowTextLengthW(h)
            if n:
                buf = ctypes.create_unicode_buffer(n + 1)
                u.GetWindowTextW(h, buf, n + 1)
                pid = wintypes.DWORD()
                u.GetWindowThreadProcessId(h, ctypes.byref(pid))
                title = buf.value
                if title not in ("Program Manager", "Каспер") and not title.startswith("Каспер ·"):
                    out.append((h, title, procs.get(pid.value, "")))
        return True
    u.EnumWindows(cb, 0)
    return out


def find_window(spoken):
    """«документы» → окно папки «Документы»; «хром» → окно Chrome."""
    if sys.platform != "win32":
        return None
    q = norm(spoken)
    q = re.sub(r"^(папку|папка|окно|программу|сайт|вкладку)\s+", "", q)
    if not q:
        return None
    alts = {q, translit(q)}
    proc_target = PROC_ALIASES.get(q)
    best, best_score = None, 0.0
    for h, title, proc in list_windows():
        tl = norm(title)
        pbase = proc[:-4] if proc.endswith(".exe") else proc
        score = 0.0
        for a in alts:
            if a == tl or tl.startswith(a + " ") or (" " + a) in (" " + tl):
                score = max(score, 0.9)
            score = max(score, difflib.SequenceMatcher(None, a, tl[:len(a) + 10]).ratio())
        if proc_target and pbase == proc_target:
            score = max(score, 0.95)
        elif pbase and translit(q).replace(" ", "") == pbase:
            score = max(score, 0.9)
        if score > best_score:
            best, best_score = (h, title), score
    return best if best_score >= 0.7 else None


def _type_text(s):
    import ctypes
    from ctypes import wintypes

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_void_p)]

    class _U(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]

    class INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", wintypes.DWORD), ("u", _U)]

    for ch in s:
        for flags in (0x0004, 0x0004 | 0x0002):
            inp = INPUT(type=1)
            inp.ki = KEYBDINPUT(0, ord(ch), flags, 0, None)
            ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def _on_window(what, fn, say):
    w = find_window(what)
    if not w:
        return Plan("open", f"Не вижу открытого окна «{what}».")
    h = w[0]
    return Plan("open", say, lambda: fn(h))


def control_plan(t):
    """Управление окнами, вкладками браузера, прокруткой и клавишами. Plan или None."""
    hk = lambda *k: (lambda: _hotkey(*k))  # noqa: E731
    simple = [
        # окна
        (r"(сверни|свернуть) (все|всё|все окна|всё окна)|покажи рабочий стол", "Сворачиваю всё.", hk(WIN, 0x44)),
        (r"(сверни|свернуть)( это| это окно| окно| текущее окно)?", "Сворачиваю.", lambda: _show(_fg(), 6)),
        (r"(разверни|развернуть|расширь|увеличь)( это| это окно| окно| текущее окно)?|"
         r"(разверни |сделай )?на весь экран", "Разворачиваю.", lambda: _show(_fg(), 3)),
        (r"(восстанови|уменьши|сделай меньше)( это| это)? окно", "Готово.", lambda: _show(_fg(), 9)),
        (r"(закрой|закрыть)( это| это окно| окно| текущее окно| активное окно)", "Закрываю окно.", hk(ALT, 0x73)),
        (r"(окно|перемести окно|прикрепи окно|сдвинь окно) (влево|налево)", "Готово.", hk(WIN, 0x25)),
        (r"(окно|перемести окно|прикрепи окно|сдвинь окно) (вправо|направо)", "Готово.", hk(WIN, 0x27)),
        (r"(перемести|перенеси) окно на (другой|второй|соседний) (монитор|экран)", "Переношу.", hk(WIN, SHIFT, 0x27)),
        (r"(переключи окно|следующее окно|другое окно)", "Переключаю.", hk(ALT, 0x09)),
        (r"полноэкранный режим|полный экран", "Готово.", hk(0x7A)),
        # вкладки и страницы
        (r"(следующая вкладка|вкладка вперед|переключи вкладку|следующую вкладку)", "Готово.", hk(CTRL, 0x09)),
        (r"(предыдущая вкладка|вкладка назад|предыдущую вкладку)", "Готово.", hk(CTRL, SHIFT, 0x09)),
        (r"(новая вкладка|открой новую вкладку|новую вкладку)", "Открываю вкладку.", hk(CTRL, 0x54)),
        (r"(закрой|закрыть) (вкладку|эту вкладку|сайт|этот сайт|страницу)", "Закрываю вкладку.", hk(CTRL, 0x57)),
        (r"(верни|открой) (закрытую )?вкладку( обратно)?|верни закрытую вкладку", "Возвращаю.", hk(CTRL, SHIFT, 0x54)),
        (r"(обнови|перезагрузи)( страницу| сайт)?", "Обновляю.", hk(0x74)),
        (r"(назад|вернись назад|страница назад|на страницу назад)", "Назад.", hk(ALT, 0x25)),
        (r"(вперед|страница вперед|на страницу вперед)", "Вперёд.", hk(ALT, 0x27)),
        (r"(прокрути|листай|пролистай|скролль|скролни|мотай|опусти)( страницу)?( вниз)?|ниже", "Готово.", lambda: _wheel(-5)),
        (r"(прокрути|листай|пролистай|скролль|скролни|мотай|подними)( страницу)? (вверх|наверх)|выше", "Готово.", lambda: _wheel(5)),
        (r"(в начало|в самый верх|наверх)( страницы)?", "Готово.", hk(CTRL, 0x24)),
        (r"(в конец|в самый низ|вниз)( страницы)", "Готово.", hk(CTRL, 0x23)),
        (r"(увеличь|увеличить) (масштаб|шрифт|страницу)|крупнее", "Готово.", hk(CTRL, 0xBB)),
        (r"(уменьши|уменьшить) (масштаб|шрифт|страницу)|мельче", "Готово.", hk(CTRL, 0xBD)),
        (r"(обычный|нормальный|сбрось) масштаб", "Готово.", hk(CTRL, 0x30)),
        # правка
        (r"скопируй( это)?", "Скопировал.", hk(CTRL, 0x43)),
        (r"вставь( это)?", "Вставил.", hk(CTRL, 0x56)),
        (r"вырежи( это)?", "Готово.", hk(CTRL, 0x58)),
        (r"выдели все|выдели всё", "Выделил.", hk(CTRL, 0x41)),
        (r"отмени|отмени ввод|отмени набор", "Отменил.", hk(CTRL, 0x5A)),
        (r"сохрани( файл| это| документ)?", "Сохраняю.", hk(CTRL, 0x53)),
        (r"(сделай )?(скриншот|снимок экрана)", "Выбери область для снимка.", hk(WIN, SHIFT, 0x53)),
        (r"найди на странице", "Ищу на странице.", hk(CTRL, 0x46)),
    ]
    for rx, say, fn in simple:
        if re.fullmatch(rx, t):
            return Plan("open", say, fn)
    m = re.fullmatch(r"(?:открой|перейди на|переключись на|переключи на)\s+(\d)\s*(?:ю|ую)?\s*вкладку|вкладка\s+(\d)", t)
    if m:
        n = int(m.group(1) or m.group(2))
        if 1 <= n <= 9:
            return Plan("open", "Готово.", hk(CTRL, 0x30 + n))
    m = re.fullmatch(r"нажми\s+(?:клавишу\s+|кнопку\s+)?(.+)", t)
    if m and m.group(1) in VK:
        return Plan("open", "Готово.", hk(VK[m.group(1)]))
    m = re.match(r"^(?:напечатай|введи текст|набери текст|набери|введи)\s+(.+)$", t)
    if m:
        txt = m.group(1)
        return Plan("open", "Печатаю.", lambda: _type_text(txt))
    m = re.match(r"^(?:прокрути|листай|пролистай)\s+(?:вниз|вверх)\s+(?:на\s+)?(\d+)", t)
    if m:
        n = int(m.group(1))
        return Plan("open", "Готово.", lambda: _wheel(-n if "вниз" in t else n))
    # окно по названию
    m = re.match(r"^(?:сверни|свернуть)\s+(?:окно\s+|папку\s+|программу\s+)?(.+)$", t)
    if m:
        return _on_window(m.group(1), lambda h: _show(h, 6), "Сворачиваю.")
    m = re.match(r"^(?:разверни|развернуть|расширь|открой на весь экран)\s+(?:окно\s+|папку\s+|программу\s+)?(.+)$", t)
    if m:
        return _on_window(m.group(1), lambda h: (_focus(h), _show(h, 3)), "Разворачиваю.")
    m = re.match(r"^(?:переключись на|переключи на|перейди в|перейди на|покажи окно|покажи|вернись в|вернись к)\s+"
                 r"(?:окно\s+|папку\s+|программу\s+)?(.+)$", t)
    if m and not re.search(r"рабочий стол|загрузки|заметки|погод", m.group(1)):
        w = find_window(m.group(1))
        if w:
            h = w[0]
            return Plan("open", "Переключаю.", lambda: _focus(h))
    m = re.match(r"^(?:перемести|сдвинь|прикрепи)\s+(?:окно\s+)?(.+?)\s+(влево|налево|вправо|направо|на другой (?:монитор|экран))$", t)
    if m:
        key = {"влево": 0x25, "налево": 0x25, "вправо": 0x27, "направо": 0x27}.get(m.group(2))
        keys = (WIN, key) if key else (WIN, SHIFT, 0x27)
        return _on_window(m.group(1), lambda h: (_focus(h), _hotkey(*keys)), "Готово.")
    m = re.match(r"^(?:закрой|закрыть)\s+(?:сайт|вкладку)\s+(.+)$", t)
    if m:
        return _on_window(m.group(1), lambda h: (_focus(h), __import__("time").sleep(0.3), _hotkey(CTRL, 0x57)),
                          "Закрываю вкладку.")
    return None
