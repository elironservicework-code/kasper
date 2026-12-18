"""Названия устройств: «Домашний ноутбук», «Рабочий телефон»…

Название задаётся голосом на самом устройстве: «Каспер, назови это устройство домашний ноутбук».
Потом можно сказать «Каспер, сделай тише на домашнем ноутбуке» — команда уйдёт на это устройство,
а «Каспер, домашний ноутбук, какая погода?» — ответит именно он, остальные промолчат.
"""
import re

import config as kcfg
from rutext import normalize


def names(cfg):
    n = cfg.get("device_names")
    return dict(n) if isinstance(n, dict) else {}


def kind_name(dev):
    return "компьютер" if dev.startswith("pc") else "телефон"


def name_of(dev, cfg):
    return names(cfg).get(dev) or kind_name(dev).capitalize()


def set_name(dev, name):
    cfg = dict(kcfg.get())
    n = names(cfg)
    key = normalize(name)
    for d in [d for d, v in n.items() if normalize(v) == key and d != dev]:
        n.pop(d)                      # одно название — одно устройство
    n[dev] = name
    cfg["device_names"] = n
    kcfg.save(cfg)


def _stem(w):
    return w if len(w) <= 4 else w[:max(4, len(w) - 2)]


def _body(name):
    words = normalize(name).split()
    return r"\s+".join(re.escape(_stem(w)) + r"\w*" for w in words) if words else None


def find_target(text, cfg):
    """Ищет в фразе название устройства. → (устройство, фраза без названия) или (None, фраза)."""
    t = normalize(text)
    t = re.sub(r"^(каспер|эй каспер)\s*", "", t)
    best = None
    for dev, nm in names(cfg).items():
        body = _body(nm or "")
        if not body:
            continue
        for pat in (r"(?:^|\s)(?:на|в|во|у|для)\s+" + body + r"(?=\s|$)", r"^" + body + r"(?=\s|$)"):
            m = re.search(pat, t)
            if m and (best is None or len(m.group(0)) > len(best[1].group(0))):
                best = (dev, m)
    if not best:
        return None, text
    dev, m = best
    rest = " ".join((t[:m.start()] + " " + t[m.end():]).split())
    return dev, rest
