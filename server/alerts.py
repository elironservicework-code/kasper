# -*- coding: utf-8 -*-
"""Воздушные тревоги (по умолчанию — Житомирская область; config: alert_region).

Источник: открытый сервис https://ubilling.net.ua/aerialalerts/ (JSON по всем областям, без ключей):
  {"states": {"Житомирська область": {"alertnow": true, "changed": "2026-12-23 13:22:12"}, ...}, "cachedat": ...}
Данные — по области целиком (без районов).

Каспер раз в 30 секунд проверяет состояние, сообщает о начале тревоги и отбое на все устройства
(«не сообщай о тревогах» — выключить) и отвечает на вопросы «есть ли тревога?».
Это помощь, а не замена сиренам и официальному приложению «Повітряна тривога».
"""
import json
import logging
import os
import re
import threading
import time
import urllib.request
from datetime import datetime

import config as kcfg

log = logging.getLogger("kasper.alerts")

URL = "https://ubilling.net.ua/aerialalerts/"
UA = {"User-Agent": "KasperServer/1.0 (personal voice assistant)"}
STATE_FILE = os.path.join(kcfg.DATA, "alerts.json")
DEFAULT_REGION = "Житомирська область"
NEIGHBOURS = ["Київська область", "Рівненська область", "Вінницька область", "Хмельницька область"]


def _ts(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").timestamp()
    except Exception:
        return None


def fetch():
    req = urllib.request.Request(URL, headers=UA)
    with urllib.request.urlopen(req, timeout=15) as r:
        d = json.loads(r.read().decode("utf-8", "replace"))
    return d.get("states") or {}


class Alerts:
    def __init__(self):
        self.lock = threading.Lock()
        self.states = {}         # область -> {"on": bool, "since": ts}
        self.last_ok = 0
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                self.states = json.load(f).get("states", {})
        except Exception:
            pass

    def region(self, cfg):
        return cfg.get("alert_region") or DEFAULT_REGION

    def poll(self):
        """Возвращает изменения [(область, on, since)]."""
        raw = fetch()
        changes = []
        with self.lock:
            for name, v in raw.items():
                on = bool(v.get("alertnow"))
                since = _ts(v.get("changed") or "") or time.time()
                old = self.states.get(name)
                if old is None or old.get("on") != on:
                    if old is not None:
                        changes.append((name, on, since))
                    self.states[name] = {"on": on, "since": since}
            self.last_ok = time.time()
            try:
                with open(STATE_FILE, "w", encoding="utf-8") as f:
                    json.dump({"states": self.states}, f, ensure_ascii=False)
            except Exception:
                pass
        return changes

    def fresh(self):
        return time.time() - self.last_ok < 300

    def is_on(self, cfg):
        st = self.states.get(self.region(cfg))
        return bool(st and st.get("on"))

    def status_text(self, cfg, with_neighbours=False):
        reg = self.region(cfg)
        if not self.fresh():
            try:
                self.poll()
            except Exception as e:
                log.warning("alerts poll: %s", e)
        st = self.states.get(reg)
        if not st:
            return ("Сейчас не могу получить данные о тревогах. Ориентируйтесь на сирены и приложение "
                    "«Повітряна тривога».")
        mins = int((time.time() - st["since"]) // 60)
        dur = f"{mins} мин" if mins < 120 else f"{mins // 60} ч {mins % 60} мин"
        when = datetime.fromtimestamp(st["since"]).strftime("%H:%M")
        if st["on"]:
            s = f"🔴 Сейчас тревога: {reg}, с {when} (уже {dur})."
        else:
            s = f"🟢 Тревоги нет: {reg}. Отбой был в {when} ({dur} назад)."
        if with_neighbours:
            on = [n for n in NEIGHBOURS if self.states.get(n, {}).get("on")]
            s += (" У соседей тревога: " + ", ".join(on) + ".") if on else " У соседних областей тревоги нет."
        if not self.fresh():
            s += " Внимание: данные могут быть устаревшими — нет связи с сервисом тревог."
        return s

    def run(self, srv):
        import cluster
        fails = 0
        first = True
        while True:
            cfg = kcfg.get()
            try:
                ch = self.poll()
                fails = 0
            except Exception as e:
                fails += 1
                if fails in (1, 20):
                    log.warning("alerts poll: %s", e)
                time.sleep(30)
                continue
            reg = self.region(cfg)
            if not first and cfg.get("alert_notify", True) is not False:
                for name, on, since in ch:
                    if name != reg:
                        continue
                    when = datetime.fromtimestamp(since).strftime("%H:%M")
                    msg = (f"🔴 Повітряна тривога: {name} ({when}). Пройдіть в укриття." if on
                           else f"🟢 Відбій тривоги: {name} ({when}).")
                    try:
                        cluster.broadcast(srv, msg)
                    except Exception as e:
                        log.warning("alerts broadcast: %s", e)
            first = False
            time.sleep(30)


ALERTS = Alerts()


def handle(brain, t, raw, device, cfg):
    R = brain.R
    if not re.search(r"\b(?:тревог\w*|тривог\w*|сирен\w*|отбой|отбоя|відбій|воздушн\w+ опасн\w*)\b", t):
        return None
    if re.search(r"\b(?:не сообщай|не присылай|выключи|отключи|не говори|не предупреждай)\b.*\b(?:тревог|отбо)", t):
        c = dict(kcfg.get()); c["alert_notify"] = False; kcfg.save(c)
        return R("Хорошо, не буду сообщать о тревогах. Спросить можно в любой момент: «есть ли тревога?».",
                 "alert_notify_off")
    if re.search(r"\b(?:сообщай|присылай|включи|говори|предупреждай)\b.*\b(?:тревог|отбо)", t):
        c = dict(kcfg.get()); c["alert_notify"] = True; kcfg.save(c)
        return R("Хорошо, буду сообщать о начале тревоги и об отбое.", "alert_notify_on")
    neigh = bool(re.search(r"\b(?:сосед\w*|вокруг|рядом|по стране|в украине|киев\w*)\b", t))
    return R(ALERTS.status_text(cfg, with_neighbours=neigh), "alert_status", raw=True)
