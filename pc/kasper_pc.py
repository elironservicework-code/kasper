"""Каспер для Windows: слово «Каспер» без рук, голосовой ответ, Chrome и папки с подтверждением.

Голос не записывается и никуда не отправляется: распознавание идёт на этом компьютере,
на сервер уходит только текст фразы.
"""
import json
import logging
import os
import queue
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

# В оконном режиме у программы нет консоли: даём «пустую», чтобы библиотеки не падали при выводе.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

APP = "Каспер"
DEVICE = "pc-" + socket.gethostname().lower()[:30]
BASE_DIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
DATA_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "Kasper")
CFG_PATH = os.path.join(DATA_DIR, "config.json")
os.makedirs(DATA_DIR, exist_ok=True)

logging.basicConfig(filename=os.path.join(DATA_DIR, "kasper.log"), level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s", encoding="utf-8")
log = logging.getLogger("kasper")

sys.path.insert(0, BASE_DIR)


def _preload_vosk_runtime():
    """Загружаем «свои» библиотеки распознавателя Vosk заранее, чтобы ему не подсунули
    одноимённые библиотеки других компонентов (иначе модель не загружается)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        import importlib.util
        spec = importlib.util.find_spec("vosk")
        d = os.path.dirname(spec.origin)
        for name in ("libwinpthread-1.dll", "libgcc_s_seh-1.dll", "libstdc++-6.dll"):
            p = os.path.join(d, name)
            if os.path.exists(p):
                ctypes.WinDLL(p)
    except Exception:
        log.exception("preload vosk")


_preload_vosk_runtime()
import actions  # noqa: E402
import updater  # noqa: E402

WAKE_RE = re.compile(r"касп[еэи]р\S*")
TV_RE = re.compile(r"\b(телевиз\w*|телевіз\w*|телик\w*|телек\w*|тв)\b")
NAME_HINT_RE = re.compile(r"(назов|назв|переимену|перейменуй|назнач|(дай|задай|поставь|установи|смени|измени|поменяй|сделай) "
                          r"(имя|название|назву)|присвой|называется|називається)"
                          r".{0,25}(устройств|пристр|компь?ютер|комп.?ютер|ноутбук|ноут\b|пк\b)")
WAKE_ANY_RE = re.compile(r"(касп[еэиі]р\w*|kasper\w*|casper\w*|гаспер\w*)", re.I)

# ---------- своё слово пробуждения, разговор без «Каспер», режим «не слушай»
NUM_WORDS = {"0": "ноль", "1": "один", "2": "два", "3": "три", "4": "четыре", "5": "пять", "6": "шесть",
             "7": "семь", "8": "восемь", "9": "девять", "10": "десять"}
STOP_DIALOG_RE = re.compile(r"^(замолчи|помолчи|хватит|конец разговора|отбой|все спасибо|всё спасибо|спасибо все|"
                            r"спасибо всё|можешь идти|свободен|замовкни|досить|дякую все|дякую всё)\b")
DEFAULT_SLEEP = ["не слушай", "не слушай меня", "спи", "режим сна", "отдохни", "не слухай", "не слухай мене"]
DEFAULT_WAKEUP = ["проснись", "просыпайся", "прокинься", "слушай меня", "я вернулся"]


def phrase_norm(s):
    s = re.sub(r"[^\w\s]", " ", (s or "").lower().replace("ё", "е"))
    return [NUM_WORDS.get(w, w) for w in s.split()]


def _wmatch(w, tok):
    if w == tok:
        return True
    if re.match(r"касп[еэиі]р|kasper|casper", w):
        return bool(re.match(r"(касп[еэиі]р|kasper|casper|гаспер)", tok))
    if len(w) <= 3 or len(tok) < 3 or tok[0] != w[0]:
        return tok == w
    import difflib
    return difflib.SequenceMatcher(None, w[:6], tok[:6]).ratio() >= 0.7


def find_phrase(phrase, text):
    """Ищет фразу в тексте (с поправкой на окончания). → (начало, конец) в словах или None."""
    pw, tw = phrase_norm(phrase), phrase_norm(text)
    n = len(pw)
    if not n:
        return None
    for i in range(len(tw) - n + 1):
        if all(_wmatch(pw[k], tw[i + k]) for k in range(n)):
            return i, i + n
    return None


def sleep_minutes(text):
    t = " ".join(phrase_norm(text))
    if re.search(r"полчаса|пів години", t):
        return 30
    m = re.search(r"(\d+|один|два|три|четыре|пять|десять)\s*(минут|мин|хвилин|час|годин)", t)
    if m:
        n = {"один": 1, "два": 2, "три": 3, "четыре": 4, "пять": 5, "десять": 10}.get(m.group(1))
        n = n or int(m.group(1))
        return n * 60 if m.group(2).startswith(("час", "годин")) else n
    if re.search(r"\bчас\b|годину", t):
        return 60
    return 0
YES = {"да", "ага", "конечно", "давай", "подтверждаю", "выполняй", "угу", "да да", "делай",
       "так", "звісно", "авжеж", "підтверджую", "виконуй", "так так"}


def is_yes(text):
    t = text.strip().lower()
    return t in YES or t.startswith("да") or t.startswith("так")


# ------------------------------------------------------------------ настройки
def load_cfg():
    try:
        with open(CFG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"base": "", "key": "", "autostart": True}


def internet_ok():
    """Есть ли у компьютера интернет (а не только связь с сервером)."""
    try:
        with urllib.request.urlopen("https://www.google.com/generate_204", timeout=6):
            return True
    except Exception:
        return False


def save_cfg(cfg):
    tmp = CFG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CFG_PATH)


def set_autostart(enabled):
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run",
                        0, winreg.KEY_SET_VALUE) as k:
        if enabled:
            winreg.SetValueEx(k, "Kasper", 0, winreg.REG_SZ, f'"{sys.executable}" --tray')
        else:
            try:
                winreg.DeleteValue(k, "Kasper")
            except OSError:
                pass


# ------------------------------------------------------------------ сервер
class Server:
    def __init__(self, cfg):
        self.cfg = cfg

    use_backup = False
    next_primary_try = 0.0
    switched = ""

    def _req(self, method, path, body=None, key=True, timeout=30):
        """Запрос к основному серверу; если он не отвечает — к резервному (раз в минуту пробуем основной)."""
        primary = self.cfg["base"].rstrip("/")
        backup = (self.cfg.get("backup") or "").rstrip("/")
        now = time.time()
        order = [backup] if (Server.use_backup and backup and now < Server.next_primary_try) else [primary, backup]
        err = None
        for b in order:
            if not b:
                continue
            try:
                r = self._req_to(b, method, path, body, key, timeout)
            except urllib.error.HTTPError:
                raise
            except Exception as e:
                err = e
                continue
            if b == primary and Server.use_backup:
                Server.use_backup, Server.switched = False, "primary"
            if b == backup:
                if not Server.use_backup:
                    Server.use_backup, Server.switched = True, "backup"
                if len(order) > 1:
                    Server.next_primary_try = now + 60
            return r
        raise err or OSError("нет адреса сервера")

    def _req_to(self, base, method, path, body, key, timeout):
        url = base + path
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if key:
            req.add_header("X-Kasper-Key", self.cfg.get("key", ""))
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def ask(self, text, lang="ru"):
        return self._req("POST", "/api/ask", {"text": text, "device": DEVICE, "lang": lang})

    def inbox(self):
        return self._req("GET", "/api/inbox?device=" + DEVICE, timeout=8).get("items", [])

    def due(self):
        return self._req("GET", "/api/reminders/due?device=" + DEVICE, timeout=10).get("items", [])

    def ack(self, ids):
        self._req("POST", "/api/reminders/ack", {"device": DEVICE, "ids": ids}, timeout=10)

    def pair_start(self, name):
        return self._req("POST", "/api/pair/start", {"name": name}, key=False, timeout=8)["code"]

    def pair_poll(self, code):
        return self._req("GET", "/api/pair/poll?code=" + code, key=False, timeout=8)


def normalize_base(addr):
    a = addr.strip().rstrip("/")
    if not a:
        return ""
    if "://" not in a:
        a = "http://" + a
    if not re.search(r":\d+$", a.split("://", 1)[1]):
        a += ":8765"
    return a


# ------------------------------------------------------------------ голоса
class Voice:
    """Голоса: русский — Руслан, украинский — Микита."""
    VOICES = (("ru", "voice-ru", None), ("uk", "voice-uk", "mykyta"))

    def __init__(self):
        self.tts, self.sid = {}, {}
        self.lock = threading.Lock()
        try:
            import glob
            import sherpa_onnx
        except Exception:
            log.exception("sherpa_onnx не загрузился")
            return
        for lang, folder, speaker in self.VOICES:
            try:
                d = os.path.join(BASE_DIR, "models", folder)
                onnx = (glob.glob(os.path.join(d, "*.onnx")) or [None])[0]
                if not onnx:
                    continue
                sid = 0
                if speaker:
                    try:
                        with open(onnx + ".json", encoding="utf-8") as f:
                            sid = json.load(f).get("speaker_id_map", {}).get(speaker, 0)
                    except Exception:
                        pass
                cfg = sherpa_onnx.OfflineTtsConfig(
                    model=sherpa_onnx.OfflineTtsModelConfig(
                        vits=sherpa_onnx.OfflineTtsVitsModelConfig(
                            model=onnx, lexicon="", tokens=os.path.join(d, "tokens.txt"),
                            data_dir=os.path.join(d, "espeak-ng-data")),
                        provider="cpu", num_threads=2, debug=False),
                    max_num_sentences=2)
                self.tts[lang] = sherpa_onnx.OfflineTts(cfg)
                self.sid[lang] = sid
            except Exception:
                log.exception("голос %s не загрузился", lang)

    def synth(self, text, lang="ru"):
        if lang not in self.tts:
            lang = "ru"
        if lang == "uk":   # украинский голос понимает только строчные буквы и обычный апостроф
            text = text.lower().replace("ʼ", "'").replace("’", "'")
        a = self.tts[lang].generate(text, sid=self.sid.get(lang, 0), speed=1.0)
        return a.samples, a.sample_rate

    @staticmethod
    def sentences(text):
        """Режем ответ на фразы, чтобы начать говорить, не дожидаясь всего текста."""
        parts = re.split(r"(?<=[.!?…;])\s+", text.strip())
        out = []
        for p in parts:
            if out and len(out[-1]) < 25:
                out[-1] += " " + p      # совсем короткие фразы склеиваем
            else:
                out.append(p)
        return [p for p in out if p.strip()]

    def say(self, text, lang="ru"):
        if not text:
            return
        with self.lock:
            if lang not in ("ru", "uk"):
                self._sapi(text, lang)      # перевод на другой язык — системный голос Windows
                return
            try:
                if self.tts:
                    import concurrent.futures
                    import numpy as np
                    import sounddevice as sd
                    with concurrent.futures.ThreadPoolExecutor(1) as pool:
                        jobs = [pool.submit(self.synth, p, lang) for p in self.sentences(text)]
                        for job in jobs:          # пока звучит одна фраза, следующая уже готовится
                            samples, sr = job.result()
                            sd.play(np.asarray(samples, dtype=np.float32), sr)
                            sd.wait()
                    return
            except Exception:
                log.exception("ошибка озвучки")
            self._sapi(text, lang)

    @staticmethod
    def _sapi(text, lang="ru"):
        if sys.platform != "win32":
            return
        import subprocess
        safe = text.replace("'", "''")
        culture = {"ru": "ru-RU", "uk": "uk-UA", "en": "en-US", "de": "de-DE", "pl": "pl-PL", "fr": "fr-FR",
                   "es": "es-ES", "it": "it-IT"}.get(lang, "en-US")
        ps = ("Add-Type -AssemblyName System.Speech; $s=New-Object System.Speech.Synthesis.SpeechSynthesizer; "
              f"try {{ $s.SelectVoiceByHints('NotSet','NotSet',0,[System.Globalization.CultureInfo]'{culture}') }} catch {{}}; "
              f"$s.Speak('{safe}')")
        subprocess.run(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                       creationflags=0x08000000)


# ------------------------------------------------------------------ точное распознавание (Whisper)
class Whisper:
    """Офлайн-распознаватель Whisper: понимает русский и украинский точнее, сам определяет язык.
    Модель (~500 МБ) скачивается один раз при первом запуске."""
    REPOS = {"small": "Systran/faster-whisper-small", "base": "Systran/faster-whisper-base"}

    def __init__(self, ui=None, size="small"):
        self.model = None
        self.ui = ui
        self.size = size if size in self.REPOS else "small"
        self.REPO = self.REPOS[self.size]
        self.dir = os.path.join(DATA_DIR, "whisper-" + self.size)
        self.error = ""

    def load(self):
        try:
            from faster_whisper import WhisperModel
            if not os.path.exists(os.path.join(self.dir, "model.bin")):
                if self.ui:
                    self.ui.status("Скачиваю распознаватель речи (один раз, несколько минут)…")
                from huggingface_hub import snapshot_download
                snapshot_download(self.REPO, local_dir=self.dir)
            self.model = WhisperModel(self.dir, device="cpu", compute_type="int8",
                                      cpu_threads=max(2, min(8, (os.cpu_count() or 4))))
            log.info("Whisper загружен")
            return True
        except Exception as e:
            self.error = str(e)[:200]
            log.exception("Whisper не загрузился, остаётся Vosk")
            return False

    def transcribe(self, pcm16, prefer="ru"):
        """pcm16: bytes 16 кГц моно. Возвращает (текст, язык)."""
        import numpy as np
        audio = np.frombuffer(pcm16, dtype=np.int16).astype(np.float32) / 32768.0
        opts = dict(beam_size=1, best_of=1, temperature=0.0, vad_filter=False, without_timestamps=True,
                    condition_on_previous_text=False, initial_prompt="Каспер.")
        # Язык уже выбрал быстрый распознаватель (Vosk сравнивает русский и украинский),
        # поэтому отдельное определение языка (половина времени) не делаем.
        lang = prefer if prefer in ("ru", "uk") else "ru"
        segs, _ = self.model.transcribe(audio, language=lang, **opts)
        text = " ".join(x.text.strip() for x in segs).strip()
        return text, lang


# ------------------------------------------------------------------ мозг ПК
class Kasper:
    def __init__(self, ui):
        self.ui = ui
        self.cfg = load_cfg()
        self.server = Server(self.cfg)
        self.voice = Voice()
        self.mode = "wake"          # wake / command / confirm / busy
        self.cmd_deadline = 0
        self.in_dialog = False
        self.dialog_quiet = False
        self.sleep_until = 0
        self.pending = None         # план, ждущий «да»
        self.last_undo = None
        self.muted = False
        self.speaking = threading.Event()
        self.audio_q = queue.Queue()
        self.running = True
        self.lang = "ru"            # язык последней фразы
        self.whisper = Whisper(ui, self.cfg.get("whisper", "small"))
        self.whisper_times = []
        self.whisper_switching = False
        self.alarms = []            # (kind, timer, when)
        self.ringing = threading.Event()

    def tr(self, text):
        return actions.say_uk(text) if self.lang == "uk" else text

    # ---------- речь
    def say(self, text, lang=None, translate=True):
        lang = lang or self.lang
        if translate and lang == "uk":
            text = actions.say_uk(text)
        self.ui.show(f"Каспер: {text}")
        self.speaking.set()
        try:
            self.voice.say(text, lang)
        finally:
            time.sleep(0.2)
            with self.audio_q.mutex:
                self.audio_q.queue.clear()
            self.speaking.clear()

    def beep(self):
        try:
            import winsound
            winsound.Beep(880, 120)
        except Exception:
            pass

    # ---------- распознавание
    def listen_loop(self):
        try:
            import sounddevice as sd
            import vosk
            vosk.SetLogLevel(-1)
            models = {}
            for lang in ("ru", "uk"):
                p = os.path.join(BASE_DIR, "models", "vosk-" + lang)
                if os.path.isdir(p):
                    models[lang] = vosk.Model(p)
        except Exception as e:
            log.exception("распознавание не загрузилось")
            self.ui.status(f"Не загрузилось распознавание речи: {e}")
            return
        recs = {}
        for lang, m in models.items():
            r = vosk.KaldiRecognizer(m, 16000)
            r.SetWords(True)
            recs[lang] = r

        def cb(indata, frames, t, status):
            if not self.speaking.is_set() and not self.muted:
                self.audio_q.put(bytes(indata))

        def score(res):
            words = res.get("result") or []
            if not words:
                return 0.0
            return sum(w.get("conf", 0) for w in words) / len(words)

        threading.Thread(target=self.whisper.load, daemon=True).start()
        utter = bytearray()          # звук текущей фразы — для точного распознавания
        MAX_UTTER = 16000 * 2 * 15
        while self.running:
            try:
                with sd.RawInputStream(samplerate=16000, blocksize=4000, dtype="int16",
                                       channels=1, callback=cb):
                    self.ui.status(self.wait_text())
                    self.say("Каспер на связи.", "ru")
                    while self.running:
                        try:
                            data = self.audio_q.get(timeout=0.5)
                        except queue.Empty:
                            data = None
                        if self.mode in ("command", "confirm") and time.time() > self.cmd_deadline:
                            for r in recs.values():
                                r.Reset()
                            utter.clear()
                            self.on_timeout()
                            continue
                        if data is None:
                            continue
                        utter.extend(data)
                        if len(utter) > MAX_UTTER:
                            del utter[:len(utter) - MAX_UTTER]
                        done = [lang for lang, r in recs.items() if r.AcceptWaveform(data)]
                        if not done:
                            continue
                        self.last_audio = bytes(utter)
                        utter.clear()
                        # Одна фраза закончилась — сравниваем, на каком языке она понятнее
                        results = {}
                        for lang, r in recs.items():
                            raw = r.Result() if lang in done else r.FinalResult()
                            results[lang] = json.loads(raw)
                            r.Reset()
                        best, best_score = None, -1.0
                        for lang, res in results.items():
                            sc = score(res) + (0.03 if lang == self.lang else 0)
                            if res.get("text", "").strip() and sc > best_score:
                                best, best_score = lang, sc
                        if best:
                            texts = {k: v.get("text", "").strip() for k, v in results.items()}
                            self.on_text(texts[best], best, texts)
            except Exception:
                log.exception("микрофон")
                self.ui.status("Нет доступа к микрофону. Проверь: Параметры → Конфиденциальность → Микрофон.")
                time.sleep(10)

    def on_timeout(self):
        if self.mode == "confirm":
            self.pending = None
            self.mode = "wake"
            self.say("Не дождался ответа, ничего не делаю.")
        elif self.in_dialog and self.dialog_quiet:
            self.mode = "wake"                 # разговор закончился тишиной — просто ждём слово пробуждения
            self.in_dialog = False
        else:
            self.mode = "wake"
            self.in_dialog = False
            self.say("Не расслышал.")
        self.ui.status(self.wait_text())

    def wait_text(self):
        return f"Жду слово «{self.cfg.get('wake_phrase') or 'Каспер'}»"

    def wakeup_phrases(self):
        own = [x.strip() for x in (self.cfg.get("wakeup_phrase") or "").split(",") if x.strip()]
        return own + DEFAULT_WAKEUP

    def sleep_phrases(self):
        own = [x.strip() for x in (self.cfg.get("sleep_phrase") or "").split(",") if x.strip()]
        return own + DEFAULT_SLEEP

    def go_sleep(self, text, voice):
        mins = sleep_minutes(text)
        self.sleep_until = time.time() + mins * 60 if mins else 0
        self.in_dialog = False
        wake = (self.wakeup_phrases() or ["Проснись"])[0]
        msg = (f"Хорошо, не слушаю {mins} мин." if mins else "Хорошо, не слушаю.") + f" Скажи «{wake}», чтобы вернуть меня."
        if voice:
            self.say(msg)
        else:
            self.ui.show(f"Каспер: {msg}")
        self.mode = "sleep"
        self.ui.status("Не слушаю (сплю)")

    def wake_up(self):
        self.sleep_until = 0
        self.mode = "wake"
        self.say("Я снова слушаю.")
        self.ui.status(self.wait_text())

    def start_command(self, prompt="Слушаю", mode="command"):
        self.mode = mode
        self.dialog_quiet = prompt is None and mode == "command"
        if prompt:
            self.say(prompt)
        else:
            self.beep()
        self.cmd_deadline = time.time() + 10
        self.ui.status("Слушаю команду…")

    def accurate(self, fallback_text, fallback_lang):
        """Переслушивает последнюю фразу точным распознавателем (если он готов)."""
        audio = getattr(self, "last_audio", b"")
        if self.whisper.model is None or len(audio) < 16000 * 2 * 0.3:
            return fallback_text, fallback_lang
        try:
            t0 = time.time()
            text, lang = self.whisper.transcribe(audio, fallback_lang or self.lang)
            dt = time.time() - t0
            log.info("whisper %s %.1f c", self.whisper.size, dt)
            self.maybe_faster(dt)
            text = re.sub(r"[.!?…]+$", "", text).strip()
            return (text, lang) if text else (fallback_text, fallback_lang)
        except Exception:
            log.exception("whisper")
            return fallback_text, fallback_lang

    def maybe_faster(self, dt):
        """Если компьютер медленный (больше 2 секунд на фразу), сам переходит на лёгкую модель."""
        self.whisper_times = (self.whisper_times + [dt])[-3:]
        if (self.whisper.size != "small" or self.whisper_switching or len(self.whisper_times) < 3
                or sum(self.whisper_times) / 3 < 2.0):
            return
        self.whisper_switching = True

        def go():
            w = Whisper(None, "base")
            if w.load():
                self.whisper = w
                self.cfg["whisper"] = "base"
                save_cfg(self.cfg)
                log.info("распознавание: перешёл на лёгкую модель base")
            self.whisper_switching = False
        threading.Thread(target=go, daemon=True).start()

    def on_text(self, text, lang="ru", all_texts=None):
        if self.ringing.is_set() and re.search(r"стоп|хватит|выключи|досить|вимкни|тихо", text):
            self.ringing.clear()
            return
        if self.mode == "sleep":
            if self.sleep_until and time.time() > self.sleep_until:
                self.wake_up()
                return
            for ph in self.wakeup_phrases():
                if any(find_phrase(ph, t or "") for t in [text, *(all_texts or {}).values()]):
                    self.wake_up()
                    return
            return
        if self.mode == "wake":
            wake = self.cfg.get("wake_phrase") or "Каспер"
            hit = None
            for t in [text, *(all_texts or {}).values()]:
                hit = find_phrase(wake, t or "")
                if hit:
                    break
            if not hit:
                return
            # Сказали только слово пробуждения — сразу пищим и слушаем команду, без лишнего распознавания.
            h0 = find_phrase(wake, text)
            if not (h0 and len(phrase_norm(text)) - h0[1] < 1):
                text, lang = self.accurate(text, lang)
            h = find_phrase(wake, text)
            words = re.sub(r"[^\w\s-]", " ", text).split()
            rest = " ".join(words[h[1]:]) if h else (text.split(" ", 1)[1] if " " in text else "")
            self.lang = lang
            self.in_dialog = True
            if len(rest) >= 2:
                self.handle(rest, True, lang)
            else:
                self.start_command(None)
        elif self.mode == "command":
            text, lang = self.accurate(text, lang)
            self.lang = lang
            self.handle(text, True, lang)
        elif self.mode == "confirm":
            self.handle_confirm(text)

    # ---------- обработка
    def handle(self, text, voice=True, lang=None, step=False):
        if lang is None:
            lang = "uk" if re.search(r"[іїєґ]", text.lower()) else "ru"
        self.lang = lang
        low = " ".join(phrase_norm(text))
        if not step and any(find_phrase(ph, text) for ph in self.sleep_phrases()) and len(phrase_norm(text)) <= 7:
            self.ui.show(f"Ты: {text}")
            self.go_sleep(text, voice)
            return
        if not step and STOP_DIALOG_RE.match(low):
            self.ui.show(f"Ты: {text}")
            self.in_dialog = False
            self.reply("Хорошо.", voice)
            return
        self.mode = "busy"
        self.ui.show(f"Ты: {text}")
        self.ui.status("Думаю…")
        try:
            # «назови этот компьютер …» — это имя для Каспера, а не переименование файла
            # команда для телевизора — её выполняет сервер, а не этот компьютер
            p = None if (NAME_HINT_RE.search(text.lower()) or TV_RE.search(text.lower())) \
                else actions.plan(text, self.last_undo, lang)
        except Exception:
            log.exception("разбор команды")
            p = None
        if p:
            self.run_plan(p, voice)
            return
        if not self.cfg.get("base"):
            self.reply("Я ещё не подключён к серверу. Открой окно Каспера и подключи его.", voice)
            return
        try:
            # step=True — шаг выученной команды: сервер не должен снова превращать его в команду
            r = self.server.ask(("#step " if step else "") + text, lang)
        except urllib.error.HTTPError as e:
            self.reply("Сервер не принял ключ. Подключи компьютер заново." if e.code == 401
                       else "Сервер ответил ошибкой.", voice)
            return
        except Exception:
            t = text.lower()
            if re.search(r"который час|сколько (сейчас )?времени", t):
                self.reply(time.strftime("Сейчас %H:%M. Сервер сейчас недоступен."), voice)
            else:
                self.reply("Нет связи с сервером Каспера. Проверь интернет и Tailscale.", voice)
            return
        if r.get("silent"):
            self.mode = "wake"
            self.ui.status(self.wait_text())
            return
        a = r.get("action")
        if a and self.do_action(a, r, voice):
            return
        say_lang = r.get("lang") or lang
        if say_lang not in ("ru", "uk"):       # перевод: говорим системным голосом нужного языка
            self.ui.show(f"Каспер: {r.get('say', '')}")
            if voice:
                self.speaking.set()
                try:
                    self.voice.say(r.get("say", ""), say_lang)
                finally:
                    self.speaking.clear()
            self.mode = "wake"
            self.ui.status(self.wait_text())
            return
        self.reply(r.get("say", "Готово."), voice, expect=r.get("expect_reply"), translate=False)

    # ---------- команды от сервера
    def do_action(self, a, r, voice, remote=False):
        """Выполняет команду сервера. True — ответ уже дан."""
        t = a.get("type")
        say = r.get("say", "") if r else ""
        if t in ("alarm", "timer"):
            self.add_alarm(t, a)
            return False
        if t == "alarm_cancel":
            kind = a.get("kind", "alarm")
            for k, tm, _ in list(self.alarms):
                if k == kind:
                    tm.cancel()
            self.alarms = [x for x in self.alarms if x[0] != kind]
            self.ringing.clear()
            return False
        if t == "lang":
            self.lang = a.get("value", "ru")
            return False
        if t == "steps":
            # выученная команда или команда с другого устройства: выполняем по шагам здесь
            steps = [x for x in (a.get("steps") or []) if str(x).strip()][:8]

            def go():
                time.sleep(0.2)
                for st in steps:
                    while self.speaking.is_set():
                        time.sleep(0.2)
                    try:
                        self.handle(str(st), voice=True, step=True)
                    except Exception:
                        log.exception("шаг команды")
                    time.sleep(0.4)
            threading.Thread(target=go, daemon=True).start()
            if say and voice and not remote:
                self.say(say)
            return True
        p = actions.server_action_plan(a, remote=remote)
        if p is None:
            return False
        if not p.say and say:
            p.say = say
        if remote:
            try:
                if p.run:
                    p.run()
            except Exception:
                log.exception("удалённая команда")
            return True
        self.run_plan(p, voice)
        return True

    def add_alarm(self, kind, a):
        delay = max(0, a.get("at", time.time()) - time.time())
        tm = threading.Timer(delay, self.fire_alarm, args=(kind,))
        tm.daemon = True
        tm.start()
        self.alarms.append((kind, tm, a.get("at")))

    def fire_alarm(self, kind):
        self.alarms = [x for x in self.alarms if x[1].is_alive() and x[1] is not threading.current_thread()]
        text = "Будильник!" if kind == "alarm" else "Время вышло!"
        self.ui.notify(self.tr(text))
        self.ringing.set()
        end = time.time() + (60 if kind == "alarm" else 20)
        while self.ringing.is_set() and time.time() < end and self.running:
            try:
                import winsound
                for _ in range(3):
                    winsound.Beep(988, 180)
                    time.sleep(0.08)
            except Exception:
                pass
            if self.mode == "wake" and not self.speaking.is_set():
                self.say(text)
            time.sleep(2.5)
        self.ringing.clear()

    def inbox_loop(self):
        """Команды для компьютера, отданные с телефона (например «заблокируй компьютер»)."""
        while self.running:
            time.sleep(4)
            if not self.cfg.get("base") or not self.cfg.get("key"):
                continue
            try:
                items = self.server.inbox()
            except Exception:
                self.server_fail()
                continue
            self.server_ok()
            for a in items:
                log.info("команда с телефона: %s", a)
                if a.get("type") == "alert":
                    self.ui.notify(a.get("text", ""), "Каспер")
                    self.ui.show("Каспер: " + a.get("text", ""))
                    continue
                self.do_action(a, None, voice=False, remote=True)

    # --- связь с сервером
    fail_since = 0.0
    fail_warned = False
    last_health = 0.0

    def server_ok(self):
        if self.fail_warned:
            self.ui.notify("✅ Связь с сервером восстановилась.", "Каспер")
            self.fail_warned = False
        self.fail_since = 0.0
        if Server.switched == "backup":
            self.ui.notify("Основной сервер не отвечает — работаю через резервный.", "Каспер")
        elif Server.switched == "primary":
            self.ui.notify("Основной сервер снова на связи.", "Каспер")
        Server.switched = ""
        if time.time() - self.last_health > 600:
            self.last_health = time.time()
            try:
                h = self.server._req("GET", "/api/health", timeout=8)
                b = h.get("backup_url") or ""
                if h.get("role") != "backup" and b != self.cfg.get("backup", ""):
                    self.cfg["backup"] = b
                    save_cfg(self.cfg)
            except Exception:
                pass

    def server_fail(self):
        now = time.time()
        if not self.fail_since:
            self.fail_since = now
        if not self.fail_warned and now - self.fail_since > 180 and internet_ok():
            self.fail_warned = True
            t = time.strftime("%H:%M", time.localtime(self.fail_since))
            self.ui.notify(f"Нет связи с сервером с {t}. Возможно, телефон-сервер разрядился, дома пропал свет "
                           "или интернет, или выключен Tailscale.", "Каспер: сервер не отвечает")

    def reply(self, text, voice=True, expect=False, translate=True):
        if translate:
            text = self.tr(text)
        if voice:
            self.say(text, translate=False)
        else:
            self.ui.show(f"Каспер: {text}")
        if expect and voice:
            self.start_command(None)
        elif voice and self.in_dialog and self.cfg.get("conversation", True):
            self.start_command(None)              # разговор продолжается без слова «Каспер»
            self.cmd_deadline = time.time() + 8
        else:
            self.mode = "wake"
            self.in_dialog = False
            self.ui.status(self.wait_text())

    def run_plan(self, p, voice):
        if p.level == "open" or not p.run:
            try:
                if p.run:
                    p.run()
                self.reply(p.say, voice)
            except Exception as e:
                log.exception("действие")
                self.reply(f"Не получилось: {e}", voice)
            return
        self.pending = p
        if voice:
            self.say(p.confirm + " Скажи «да» или «нет».")
            self.start_command(None, mode="confirm")
        else:
            self.ui.ask_yes_no(self.tr(p.confirm), lambda ok: self.after_confirm(ok, voice=False))

    def handle_confirm(self, text):
        self.after_confirm(is_yes(text), voice=True)

    def after_confirm(self, ok, voice):
        p, self.pending = self.pending, None
        self.mode = "busy"
        if not ok or not p:
            self.reply("Хорошо, ничего не делаю.", voice)
            return
        if p.level == "danger":
            self.ui.status("Подтверди кнопкой на экране")
            if voice:
                self.say("Подтверди кнопкой на экране.")
            if not self.ui.confirm_button(self.tr(p.confirm)):
                self.reply("Отменено.", voice)
                return
        try:
            p.run()
            self.last_undo = p.undo
            log.info("выполнено: %s", p.confirm)
            self.reply(p.say, voice)
        except Exception as e:
            log.exception("действие")
            self.reply(f"Не получилось: {e}", voice)

    # ---------- напоминания
    def reminder_loop(self):
        while self.running:
            time.sleep(30)
            if not self.cfg.get("base") or not self.cfg.get("key"):
                continue
            try:
                items = self.server.due()
                if items:
                    self.server.ack([i["id"] for i in items])
                    for i in items:
                        self.ui.notify(i["say"])
                        if self.mode == "wake":
                            self.say(i["say"], i.get("lang", "ru"), translate=False)
            except Exception:
                pass


# ------------------------------------------------------------------ окно и значок
class UI:
    def __init__(self, start_hidden):
        import tkinter as tk
        self.tk = tk
        self.root = tk.Tk()
        self.root.title(f"Каспер · сборка №{updater.BUILD}")
        self.root.geometry("460x640")
        # ошибки в кнопках не должны пропадать молча — пишем их в журнал
        self.root.report_callback_exception = lambda *a: log.error("ошибка в окне", exc_info=a)
        self.updating = False
        self.root.protocol("WM_DELETE_WINDOW", self.hide)
        self.calls = queue.Queue()
        self.icon = None
        self.k = None
        self._build()
        if start_hidden:
            self.root.withdraw()
        self.root.after(100, self._pump)

    def _build(self):
        tk = self.tk
        f = tk.Frame(self.root, padx=14, pady=12)
        f.pack(fill="both", expand=True)
        tk.Label(f, text="Каспер", font=("Segoe UI", 18, "bold")).pack(anchor="w")
        self.status_var = tk.StringVar(value="Запускаюсь…")
        tk.Label(f, textvariable=self.status_var, font=("Segoe UI", 11), wraplength=420,
                 justify="left").pack(anchor="w", pady=(2, 8))
        tk.Button(f, text="Говорить (без слова «Каспер»)", command=self.talk_now).pack(fill="x")

        tk.Label(f, text="Последний разговор:", font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(10, 0))
        self.dialog = tk.Text(f, height=8, wrap="word", font=("Segoe UI", 10))
        self.dialog.pack(fill="both", expand=True)

        tk.Label(f, text="Написать текстом (ответ без звука):", font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(10, 0))
        row = tk.Frame(f)
        row.pack(fill="x")
        self.text_in = tk.Entry(row, font=("Segoe UI", 11))
        self.text_in.pack(side="left", fill="x", expand=True)
        self.text_in.bind("<Return>", lambda e: self.send_text())
        tk.Button(row, text="Отправить", command=self.send_text).pack(side="left", padx=(6, 0))

        tk.Label(f, text="Имя этого компьютера для Каспера (например: Домашний ноутбук):",
                 font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(12, 0))
        row3 = tk.Frame(f)
        row3.pack(fill="x")
        self.name_in = tk.Entry(row3, font=("Segoe UI", 11))
        self.name_in.pack(side="left", fill="x", expand=True)
        self.name_in.bind("<Return>", lambda e: self.set_name())
        tk.Button(row3, text="Сохранить имя", command=self.set_name).pack(side="left", padx=(6, 0))
        self.name_var = tk.StringVar(value="")
        tk.Label(f, textvariable=self.name_var, font=("Segoe UI", 10), wraplength=420,
                 justify="left", fg="#1a5fd1").pack(anchor="w")

        tk.Label(f, text="Подключение к серверу:", font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(12, 0))
        row2 = tk.Frame(f)
        row2.pack(fill="x")
        self.addr = tk.Entry(row2, font=("Segoe UI", 11))
        self.addr.pack(side="left", fill="x", expand=True)
        tk.Button(row2, text="Подключить", command=self.pair).pack(side="left", padx=(6, 0))
        self.pair_var = tk.StringVar(value="")
        tk.Label(f, textvariable=self.pair_var, font=("Segoe UI", 11), wraplength=420,
                 justify="left", fg="#1a5fd1").pack(anchor="w")
        tk.Button(f, text="Голос и разговор: слово пробуждения, «не слушай», «проснись»…",
                  command=self.open_voice).pack(anchor="w", pady=(12, 0))
        self.voice_var = tk.StringVar(value="")
        tk.Label(f, textvariable=self.voice_var, font=("Segoe UI", 10), fg="#1a5fd1",
                 wraplength=420, justify="left").pack(anchor="w")

        self.auto_var = tk.BooleanVar(value=True)
        tk.Checkbutton(f, text="Запускать вместе с Windows", variable=self.auto_var,
                       command=self.toggle_autostart).pack(anchor="w", pady=(8, 0))

        row3 = tk.Frame(f)
        row3.pack(fill="x", pady=(10, 0))
        self.upd_btn = tk.Button(row3, text="Проверить обновления", command=self.update_click)
        self.upd_btn.pack(side="left")
        self.upd_var = tk.StringVar(value=f"Версия: сборка №{updater.BUILD}")
        tk.Label(row3, textvariable=self.upd_var, font=("Segoe UI", 9), fg="#555", wraplength=260,
                 justify="left").pack(side="left", padx=(8, 0))

    # --- вызовы из других потоков
    def _pump(self):
        try:
            while True:
                fn = self.calls.get_nowait()
                fn()
        except queue.Empty:
            pass
        self.root.after(100, self._pump)

    def later(self, fn):
        self.calls.put(fn)

    def status(self, s):
        self.later(lambda: self.status_var.set(s))

    def show(self, s):
        def f():
            self.dialog.insert("end", s + "\n")
            self.dialog.see("end")
        self.later(f)

    def notify(self, s, title="Каспер напоминает"):
        try:
            if self.icon:
                self.icon.notify(s, title)
        except Exception:
            pass

    def confirm_button(self, question):
        """Показывает окно с кнопками и ждёт ответа (до 60 секунд)."""
        result = {"ok": False}
        done = threading.Event()

        def f():
            from tkinter import messagebox
            self.root.deiconify()
            self.root.lift()
            self.root.attributes("-topmost", True)
            result["ok"] = messagebox.askyesno("Каспер: подтверждение", question + "\n\nВыполнить?",
                                               parent=self.root)
            self.root.attributes("-topmost", False)
            done.set()
        self.later(f)
        done.wait(60)
        return result["ok"]

    def ask_yes_no(self, question, cb):
        def f():
            from tkinter import messagebox
            ok = messagebox.askyesno("Каспер", question, parent=self.root)
            threading.Thread(target=cb, args=(ok,), daemon=True).start()
        self.later(f)

    # --- кнопки
    def show_window(self):
        self.later(lambda: (self.root.deiconify(), self.root.lift()))

    def hide(self):
        self.root.withdraw()

    def talk_now(self):
        k = self.k
        if k:
            threading.Thread(target=k.start_command, daemon=True).start()

    def send_text(self):
        t = self.text_in.get().strip()
        if not t or not self.k:
            return
        self.text_in.delete(0, "end")
        threading.Thread(target=self.k.handle, args=(t, False), daemon=True).start()

    def load_voice(self):
        if self.k:
            self.voice_var.set(f"Слово пробуждения: «{self.k.cfg.get('wake_phrase') or 'Каспер'}».")

    def open_voice(self):
        if not self.k:
            return
        tk = self.tk
        w = tk.Toplevel(self.root)
        w.title("Каспер · голос и разговор")
        w.geometry("460x420")
        g = tk.Frame(w, padx=14, pady=12)
        g.pack(fill="both", expand=True)
        self.vars = {}
        for key, label, default in (
                ("wake_phrase", "Слово пробуждения этого компьютера (например: Каспер 1 или Ноут):", "Каспер"),
                ("sleep_phrase", "Фраза «не слушай» (можно несколько через запятую):", "не слушай"),
                ("wakeup_phrase", "Фраза «проснись» (можно несколько через запятую):", "проснись")):
            tk.Label(g, text=label, font=("Segoe UI", 9), wraplength=420, justify="left").pack(anchor="w", pady=(6, 0))
            v = tk.StringVar(value=self.k.cfg.get(key) or default)
            tk.Entry(g, textvariable=v, font=("Segoe UI", 11)).pack(fill="x")
            self.vars[key] = (v, default)
        self.conv_var = tk.BooleanVar(value=bool(self.k.cfg.get("conversation", True)))
        tk.Checkbutton(g, text="Продолжать разговор без слова пробуждения\n(закончить: «хватит» или «замолчи»)",
                       variable=self.conv_var, justify="left").pack(anchor="w", pady=(8, 0))
        tk.Label(g, text="«Не слушай 10 минут» — замолчит на 10 минут. «Не слушай» — до слова «проснись».",
                 font=("Segoe UI", 9), wraplength=420, justify="left", fg="#555").pack(anchor="w", pady=(6, 0))
        tk.Button(g, text="Сохранить", command=lambda: (self.save_voice(), w.destroy())).pack(anchor="w", pady=(10, 0))
        w.transient(self.root)
        w.lift()
        w.focus_force()

    # --- обновление программы
    def _latest(self):
        cfg = self.k.cfg if self.k else {}
        return updater.latest(cfg.get("base"), cfg.get("key"))

    def check_update(self, silent=False):
        def go():
            try:
                i = self._latest()
            except Exception as e:
                log.warning("проверка обновления: %s", e)
                if not silent:
                    self.later(lambda: self.upd_var.set("Не удалось проверить: нет связи ни с сервером, ни с GitHub."))
                return
            b = i["build"]
            if b > updater.BUILD:
                def f():
                    self.upd_var.set(f"Есть новая версия №{b}. У тебя №{updater.BUILD}.")
                    self.upd_btn.config(text=f"Обновить до №{b}")
                self.later(f)
            elif not silent:
                self.later(lambda: self.upd_var.set(f"У тебя последняя версия ✅ (сборка №{updater.BUILD})"))
        threading.Thread(target=go, daemon=True).start()

    def update_click(self):
        if self.updating:
            return
        if not getattr(sys, "frozen", False):
            self.upd_var.set("Обновление работает только в собранной программе (Kasper.exe).")
            return
        self.updating = True
        self.upd_btn.config(state="disabled")
        self.upd_var.set("Проверяю…")
        tmp = os.path.join(DATA_DIR, "update")

        def done(msg):
            def f():
                self.upd_var.set(msg)
                self.upd_btn.config(state="normal")
                self.updating = False
            self.later(f)

        def go():
            try:
                i = self._latest()
                b = i["build"]
                if b <= updater.BUILD:
                    return done(f"У тебя последняя версия ✅ (сборка №{updater.BUILD})")
                if not i["ready"]:
                    return done(f"Есть версия №{b}. Сервер скачивает её себе: {i['progress']}%. "
                                "Нажми ещё раз через пару минут.")
                key = self.k.cfg.get("key") if (self.k and i["server"]) else None
                z = updater.download(i["url"], i["size"], tmp,
                                     lambda p: self.later(lambda: self.upd_var.set(f"Скачиваю №{b}… {p}%")),
                                     key=key)
                self.later(lambda: self.upd_var.set("Распаковываю…"))
                src = updater.unpack(z, tmp)
                self.later(lambda: self.upd_var.set("Перезапускаюсь с новой версией…"))
                log.info("обновление до сборки %s", b)
                updater.install_and_restart(src, BASE_DIR, tmp)
                time.sleep(0.5)
                self.quit()
            except Exception as e:
                log.exception("обновление")
                done(f"Не получилось обновить: {e}")
        threading.Thread(target=go, daemon=True).start()

    def save_voice(self):
        if not self.k:
            return
        for key, (v, default) in self.vars.items():
            self.k.cfg[key] = v.get().strip() or default
        self.k.cfg["conversation"] = bool(self.conv_var.get())
        save_cfg(self.k.cfg)
        if self.k.mode == "wake":
            self.status(self.k.wait_text())
        self.voice_var.set(f"Сохранено ✅ Теперь этот компьютер отзывается на «{self.k.cfg['wake_phrase']}».")

    def set_name(self):
        """Имя для обращения: «Каспер, сделай тише на домашнем ноутбуке». Имя Windows не меняется."""
        name = self.name_in.get().strip()
        if not name or not self.k:
            return
        if not self.k.cfg.get("base"):
            self.name_var.set("Сначала подключи компьютер к серверу.")
            return
        self.name_var.set("Сохраняю…")

        def go():
            try:
                r = self.k.server.ask("назови это устройство " + name, "ru")
                say = r.get("say", "")
                self.later(lambda: self.name_var.set(say or "Готово."))
                if r.get("intent") == "name_set":
                    self.later(lambda: self.name_in.delete(0, "end"))
            except Exception as e:
                msg = f"Не получилось: {e}"
                self.later(lambda: self.name_var.set(msg))
        threading.Thread(target=go, daemon=True).start()

    def show_name(self):
        """Показывает текущее имя компьютера для Каспера."""
        def go():
            try:
                r = self.k.server.ask("как называется это устройство", "ru")
                if r.get("intent") == "name_get":
                    say = r.get("say", "")
                    self.later(lambda: self.name_var.set(say))
            except Exception:
                pass
        if self.k and self.k.cfg.get("base"):
            threading.Thread(target=go, daemon=True).start()

    def toggle_autostart(self):
        cfg = self.k.cfg
        cfg["autostart"] = bool(self.auto_var.get())
        save_cfg(cfg)
        try:
            set_autostart(cfg["autostart"])
        except Exception:
            log.exception("автозапуск")

    def pair(self):
        base = normalize_base(self.addr.get())
        if not base:
            self.pair_var.set("Впиши адрес сервера, например 100.111.174.53")
            return
        k = self.k

        def work():
            srv = Server({"base": base})
            try:
                code = srv.pair_start(socket.gethostname())
            except Exception:
                self.later(lambda: self.pair_var.set(
                    "Сервер не отвечает. Проверь адрес и что Tailscale на этом компьютере включён."))
                return
            self.later(lambda: self.pair_var.set(
                f"Код: {code}\nОткрой страницу Каспера на телефоне → «Подключить компьютер» → введи этот код."))
            for _ in range(150):
                time.sleep(2)
                try:
                    r = srv.pair_poll(code)
                except Exception:
                    continue
                if r.get("status") == "approved":
                    k.cfg["base"], k.cfg["key"] = base, r["key"]
                    save_cfg(k.cfg)
                    self.later(lambda: self.pair_var.set("Подключено ✅"))
                    k.say("Компьютер подключён.")
                    return
                if r.get("status") == "expired":
                    break
            self.later(lambda: self.pair_var.set("Код устарел. Нажми «Подключить» ещё раз."))
        threading.Thread(target=work, daemon=True).start()

    # --- значок в трее
    def start_tray(self):
        try:
            import pystray
            from PIL import Image, ImageDraw
            img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
            d = ImageDraw.Draw(img)
            d.ellipse((4, 4, 60, 60), fill=(59, 110, 245, 255))
            d.text((24, 18), "K", fill=(255, 255, 255, 255))

            def toggle_mute(icon, item):
                self.k.muted = not self.k.muted
                self.status("Микрофон выключен" if self.k.muted else self.k.wait_text())

            menu = pystray.Menu(
                pystray.MenuItem("Открыть Каспера", lambda i, it: self.show_window(), default=True),
                pystray.MenuItem("Говорить", lambda i, it: self.talk_now()),
                pystray.MenuItem("Микрофон выключен", toggle_mute, checked=lambda it: self.k.muted),
                pystray.MenuItem("Проверить обновления",
                                 lambda i, it: (self.show_window(), self.later(self.update_click))),
                pystray.MenuItem("Выход", lambda i, it: self.quit()),
            )
            self.icon = pystray.Icon("kasper", img, "Каспер", menu)
            self.icon.run_detached()
        except Exception:
            log.exception("значок в трее")

    def quit(self):
        if self.k:
            self.k.running = False
        try:
            if self.icon:
                self.icon.stop()
        except Exception:
            pass
        self.later(self.root.destroy)


def single_instance():
    if sys.platform != "win32":
        return True
    import ctypes
    ctypes.windll.kernel32.CreateMutexW(None, False, "Global\\KasperAssistantPC")
    return ctypes.windll.kernel32.GetLastError() != 183


def selftest():
    """Проверка сборки: модели грузятся, голос синтезируется. Без микрофона."""
    out = os.path.join(DATA_DIR, "selftest.txt")
    try:
        import vosk
        vosk.Model(os.path.join(BASE_DIR, "models", "vosk-ru"))
        vosk.Model(os.path.join(BASE_DIR, "models", "vosk-uk"))
        v = Voice()
        assert "ru" in v.tts and "uk" in v.tts, f"голоса не загружены: {list(v.tts)}"
        samples, sr = v.synth("Проверка связи.", "ru")
        assert len(samples) > 1000, "пустой звук ru"
        s2, _ = v.synth("Перевірка звʼязку.", "uk")
        assert len(s2) > 1000, "пустой звук uk"
        import sounddevice  # noqa
        import pystray  # noqa
        import send2trash  # noqa
        assert actions.plan("открой ютуб") is not None
        assert actions.plan("відкрий ютуб", lang="uk") is not None
        assert actions.find_program("калькулятор") is not None
        assert actions.server_action_plan({"type": "pc", "cmd": "shutdown"}).level == "danger"
        assert len(Voice.sentences("Привет. Сегодня плюс пять, ясно. Ветер слабый!")) >= 2
        # точный распознаватель: озвучиваем фразу Русланом и Микитой и распознаём обратно
        import numpy as np
        w = Whisper()
        res = []
        if not w.load():
            # сайт с моделью иногда не отвечает сборщику — это не ошибка программы,
            # на компьютере модель скачается при первом запуске
            err = str(w.error)
            assert re.search(r"(?i)timed? ?out|timeout|connect|network|resolve|SSL|HTTP", err), f"whisper: {err}"
            res.append("whisper: модель не скачалась (сеть) — пропускаю")
        for text, lang, data in ((("Каспер, который сейчас час?", "ru", None), ("Каспер, котра зараз година?", "uk", None))
                                 if w.model is not None else ()):
            smp, rate = v.synth(text, lang)
            smp = np.asarray(smp, dtype=np.float32)
            n = int(len(smp) * 16000 / rate)
            pcm = np.interp(np.linspace(0, len(smp) - 1, n), np.arange(len(smp)), smp)
            pcm16 = (np.clip(pcm, -1, 1) * 32767).astype(np.int16).tobytes()
            t0 = time.time()
            heard, hl = w.transcribe(pcm16, "ru")
            res.append(f"{lang}->{hl} '{heard}' {time.time() - t0:.1f}s")
        with open(out, "w", encoding="utf-8") as f:
            f.write(f"OK ru={len(samples)} uk={len(s2)} sr={sr} uk_sid={v.sid.get('uk')} | " + " | ".join(res))
        return 0
    except Exception as e:
        with open(out, "w", encoding="utf-8") as f:
            f.write(f"FAIL {e!r}")
        log.exception("selftest")
        return 1


def main():
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    if not single_instance():
        return
    ui = UI(start_hidden="--tray" in sys.argv)
    k = Kasper(ui)
    ui.k = k
    ui.root.after(3000, ui.show_name)
    ui.root.after(500, ui.load_voice)
    ui.root.after(15000, lambda: ui.check_update(silent=True))
    ui.auto_var.set(k.cfg.get("autostart", True))
    if k.cfg.get("base"):
        ui.addr.insert(0, k.cfg["base"].replace("http://", "").replace(":8765", ""))
        ui.pair_var.set("Подключено ✅" if k.cfg.get("key") else "")
    else:
        ui.root.deiconify()
        ui.pair_var.set("Впиши адрес сервера (как на телефоне, например 100.111.174.53) и нажми «Подключить».")
    try:
        set_autostart(k.cfg.get("autostart", True))
    except Exception:
        log.exception("автозапуск")
    ui.start_tray()
    threading.Thread(target=k.listen_loop, daemon=True).start()
    threading.Thread(target=k.reminder_loop, daemon=True).start()
    threading.Thread(target=k.inbox_loop, daemon=True).start()
    ui.root.mainloop()
    k.running = False
    os._exit(0)


if __name__ == "__main__":
    main()
