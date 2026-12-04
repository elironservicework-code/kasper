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
import actions  # noqa: E402

WAKE_RE = re.compile(r"касп[еэи]р\S*")
YES = {"да", "ага", "конечно", "давай", "подтверждаю", "выполняй", "угу", "да да", "делай"}


# ------------------------------------------------------------------ настройки
def load_cfg():
    try:
        with open(CFG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"base": "", "key": "", "autostart": True}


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

    def _req(self, method, path, body=None, key=True, timeout=30):
        url = self.cfg["base"].rstrip("/") + path
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if key:
            req.add_header("X-Kasper-Key", self.cfg.get("key", ""))
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def ask(self, text):
        return self._req("POST", "/api/ask", {"text": text, "device": DEVICE})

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


# ------------------------------------------------------------------ голос (Ирина)
class Voice:
    def __init__(self):
        self.tts = None
        self.lock = threading.Lock()
        try:
            import glob
            import sherpa_onnx
            d = os.path.join(BASE_DIR, "models", "voice")
            onnx = (glob.glob(os.path.join(d, "*.onnx")) or [None])[0]
            if onnx:
                cfg = sherpa_onnx.OfflineTtsConfig(
                    model=sherpa_onnx.OfflineTtsModelConfig(
                        vits=sherpa_onnx.OfflineTtsVitsModelConfig(
                            model=onnx, lexicon="", tokens=os.path.join(d, "tokens.txt"),
                            data_dir=os.path.join(d, "espeak-ng-data")),
                        provider="cpu", num_threads=2, debug=False),
                    max_num_sentences=2)
                self.tts = sherpa_onnx.OfflineTts(cfg)
        except Exception:
            log.exception("голос Ирина не загрузился")

    def synth(self, text):
        a = self.tts.generate(text, sid=0, speed=1.0)
        return a.samples, a.sample_rate

    def say(self, text):
        if not text:
            return
        with self.lock:
            try:
                if self.tts:
                    import numpy as np
                    import sounddevice as sd
                    samples, sr = self.synth(text)
                    sd.play(np.asarray(samples, dtype=np.float32), sr)
                    sd.wait()
                    return
            except Exception:
                log.exception("ошибка озвучки")
            self._sapi(text)

    @staticmethod
    def _sapi(text):
        if sys.platform != "win32":
            return
        import subprocess
        safe = text.replace("'", "''")
        ps = ("Add-Type -AssemblyName System.Speech; $s=New-Object System.Speech.Synthesis.SpeechSynthesizer; "
              f"$s.Speak('{safe}')")
        subprocess.run(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                       creationflags=0x08000000)


# ------------------------------------------------------------------ мозг ПК
class Kasper:
    def __init__(self, ui):
        self.ui = ui
        self.cfg = load_cfg()
        self.server = Server(self.cfg)
        self.voice = Voice()
        self.mode = "wake"          # wake / command / confirm / busy
        self.cmd_deadline = 0
        self.pending = None         # план, ждущий «да»
        self.last_undo = None
        self.muted = False
        self.speaking = threading.Event()
        self.audio_q = queue.Queue()
        self.running = True

    # ---------- речь
    def say(self, text):
        self.ui.show(f"Каспер: {text}")
        self.speaking.set()
        try:
            self.voice.say(text)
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
            model = vosk.Model(os.path.join(BASE_DIR, "models", "vosk-ru"))
        except Exception as e:
            log.exception("распознавание не загрузилось")
            self.ui.status(f"Не загрузилось распознавание речи: {e}")
            return
        rec = vosk.KaldiRecognizer(model, 16000)

        def cb(indata, frames, t, status):
            if not self.speaking.is_set() and not self.muted:
                self.audio_q.put(bytes(indata))

        while self.running:
            try:
                with sd.RawInputStream(samplerate=16000, blocksize=4000, dtype="int16",
                                       channels=1, callback=cb):
                    self.ui.status("Жду слово «Каспер»")
                    self.say("Каспер на связи.")
                    while self.running:
                        try:
                            data = self.audio_q.get(timeout=0.5)
                        except queue.Empty:
                            data = None
                        if self.mode in ("command", "confirm") and time.time() > self.cmd_deadline:
                            rec.Reset()
                            self.on_timeout()
                            continue
                        if data is None:
                            continue
                        if rec.AcceptWaveform(data):
                            text = json.loads(rec.Result()).get("text", "").strip()
                            if text:
                                self.on_text(text)
                                rec.Reset()
            except Exception as e:
                log.exception("микрофон")
                self.ui.status("Нет доступа к микрофону. Проверь: Параметры → Конфиденциальность → Микрофон.")
                time.sleep(10)

    def on_timeout(self):
        if self.mode == "confirm":
            self.pending = None
            self.mode = "wake"
            self.say("Не дождался ответа, ничего не делаю.")
        else:
            self.mode = "wake"
            self.say("Не расслышал.")
        self.ui.status("Жду слово «Каспер»")

    def start_command(self, prompt="Слушаю", mode="command"):
        self.mode = mode
        if prompt:
            self.say(prompt)
        else:
            self.beep()
        self.cmd_deadline = time.time() + 10
        self.ui.status("Слушаю команду…")

    def on_text(self, text):
        if self.mode == "wake":
            m = WAKE_RE.search(text)
            if not m:
                return
            rest = text[m.end():].strip()
            if len(rest) >= 2:
                self.handle(rest)
            else:
                self.start_command("Слушаю")
        elif self.mode == "command":
            self.handle(text)
        elif self.mode == "confirm":
            self.handle_confirm(text)

    # ---------- обработка
    def handle(self, text, voice=True):
        self.mode = "busy"
        self.ui.show(f"Ты: {text}")
        self.ui.status("Думаю…")
        try:
            p = actions.plan(text, self.last_undo)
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
            r = self.server.ask(text)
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
            self.ui.status("Жду слово «Каспер»")
            return
        self.reply(r.get("say", "Готово."), voice, expect=r.get("expect_reply"))

    def reply(self, text, voice=True, expect=False):
        if voice:
            self.say(text)
        else:
            self.ui.show(f"Каспер: {text}")
        if expect and voice:
            self.start_command(None)
        else:
            self.mode = "wake"
            self.ui.status("Жду слово «Каспер»")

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
            self.ui.ask_yes_no(p.confirm, lambda ok: self.after_confirm(ok, voice=False))

    def handle_confirm(self, text):
        ok = text.strip().lower() in YES or text.strip().lower().startswith("да")
        self.after_confirm(ok, voice=True)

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
            if not self.ui.confirm_button(p.confirm):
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
                            self.say(i["say"])
            except Exception:
                pass


# ------------------------------------------------------------------ окно и значок
class UI:
    def __init__(self, start_hidden):
        import tkinter as tk
        self.tk = tk
        self.root = tk.Tk()
        self.root.title("Каспер")
        self.root.geometry("460x560")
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

        tk.Label(f, text="Подключение к серверу:", font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(12, 0))
        row2 = tk.Frame(f)
        row2.pack(fill="x")
        self.addr = tk.Entry(row2, font=("Segoe UI", 11))
        self.addr.pack(side="left", fill="x", expand=True)
        tk.Button(row2, text="Подключить", command=self.pair).pack(side="left", padx=(6, 0))
        self.pair_var = tk.StringVar(value="")
        tk.Label(f, textvariable=self.pair_var, font=("Segoe UI", 11), wraplength=420,
                 justify="left", fg="#1a5fd1").pack(anchor="w")
        self.auto_var = tk.BooleanVar(value=True)
        tk.Checkbutton(f, text="Запускать вместе с Windows", variable=self.auto_var,
                       command=self.toggle_autostart).pack(anchor="w", pady=(8, 0))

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

    def notify(self, s):
        try:
            if self.icon:
                self.icon.notify(s, "Каспер напоминает")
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
                self.status("Микрофон выключен" if self.k.muted else "Жду слово «Каспер»")

            menu = pystray.Menu(
                pystray.MenuItem("Открыть Каспера", lambda i, it: self.show_window(), default=True),
                pystray.MenuItem("Говорить", lambda i, it: self.talk_now()),
                pystray.MenuItem("Микрофон выключен", toggle_mute, checked=lambda it: self.k.muted),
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
        v = Voice()
        assert v.tts is not None, "голос не загружен"
        samples, sr = v.synth("Проверка связи.")
        assert len(samples) > 1000, "пустой звук"
        import sounddevice  # noqa
        import pystray  # noqa
        import send2trash  # noqa
        assert actions.plan("открой ютуб") is not None
        with open(out, "w", encoding="utf-8") as f:
            f.write(f"OK samples={len(samples)} sr={sr}")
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
    ui.root.mainloop()
    k.running = False


if __name__ == "__main__":
    main()
