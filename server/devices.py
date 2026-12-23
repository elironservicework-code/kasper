"""Названия устройств: «Домашний ноутбук», «Рабочий телефон»…

Название задаётся голосом на самом устройстве: «Каспер, назови это устройство домашний ноутбук».
Потом можно сказать «Каспер, сделай тише на домашнем ноутбуке» — команда уйдёт на это устройство,
а «Каспер, домашний ноутбук, какая погода?» — ответит именно он, остальные промолчат.
"""
import difflib
import re

import config as kcfg
from rutext import normalize


def names(cfg):
    n = cfg.get("device_names")
    n = dict(n) if isinstance(n, dict) else {}
    if (cfg.get("tv_addr") or "").strip():
        n["tv"] = (cfg.get("tv_name") or "").strip() or "Телевизор"
    return n


def kind_name(dev):
    if dev.startswith("tv"):
        return "телевизор"
    if dev.startswith("watch"):
        return "часы"
    return "компьютер" if dev.startswith("pc") else "телефон"


def name_of(dev, cfg):
    return names(cfg).get(dev) or kind_name(dev).capitalize()


def set_name(dev, name):
    cfg = dict(kcfg.get())
    n = dict(cfg.get("device_names") or {})
    key = normalize(name)
    for d in [d for d, v in n.items() if normalize(v) == key and d != dev]:
        n.pop(d)                      # одно название — одно устройство
    n[dev] = name
    cfg["device_names"] = n
    kcfg.save(cfg)


PREP = ("на", "в", "во", "у", "для", "до", "к")


def _word_match(w, tok):
    """Слово названия похоже на слово фразы: «рабочий» ~ «рабочем» ~ «робочому», «ноут» ~ «ноуті»."""
    if w == tok:
        return True
    if len(w) <= 3:
        return tok.startswith(w)
    if tok[:1] != w[:1] or len(tok) < 3:
        return False
    return difflib.SequenceMatcher(None, w[:6], tok[:6]).ratio() >= 0.6


def find_target(text, cfg):
    """Ищет в фразе название устройства. → (устройство, фраза без названия) или (None, фраза).
    Название засчитывается в начале фразы или после «на/в/у/для»: «открой хром на рабочем ноуте»."""
    t = normalize(text)
    t = re.sub(r"^(каспер|эй каспер)\s*", "", t)
    toks = t.split()
    best = None
    cands = [(d, normalize(nm or "").split()) for d, nm in names(cfg).items()]
    if any(d == "tv" for d, _ in cands):
        cands += [("tv", [w]) for w in ("телевизор", "телик", "телек", "тв")]
    for dev, nw in cands:
        n = len(nw)
        if not n:
            continue
        for i in range(len(toks) - n + 1):
            if not all(_word_match(nw[j], toks[i + j]) for j in range(n)):
                continue
            if dev == "tv" and n == 1 and len(nw[0]) <= 3 and toks[i] != nw[0]:
                continue          # «тв» — только отдельным словом, не «твой»
            start = i - 1 if i > 0 and toks[i - 1] in PREP else i
            if start != 0 and start == i and dev != "tv":
                continue          # в середине фразы без «на/в» — это, скорее всего, не название
            if best is None or n > best[3]:
                best = (dev, start, i + n, n)
    if not best:
        return None, text
    dev, a, b, _ = best
    rest = " ".join(toks[:a] + toks[b:])
    return dev, rest
