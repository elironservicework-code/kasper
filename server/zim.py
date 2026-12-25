"""Читатель больших офлайн-баз (офлайн-Википедия и прочее из Kiwix).

Два способа, Каспер выбирает сам:

1. kiwix-serve по сети (основной, кроссплатформенный). Пользователь запускает
   программу kiwix-serve с ZIM-файлами на ноуте/ПК (или где угодно), а в настройках
   Каспера указывает её адрес (kiwix_url, напр. http://100.111.174.53:8080).
   Телефону-серверу так читать проще всего: обычные HTTP-запросы, без сборок.
   libzim на Android не ставится (Platform Android/aarch64 not supported) — поэтому так.

2. Локально через libzim (если он есть в системе и в data/zim лежат .zim) —
   например, когда сервер Каспера крутится на ноуте, а не на телефоне.

Если ни одного способа нет — модуль молча отключается (available() -> False),
Каспер работает как раньше. Поиск внутри ZIM идёт по встроенному индексу Kiwix —
это и есть умный поиск по гигантам: прыжок в нужную статью, а не перебор.
"""
import html
import json
import os
import re
import urllib.parse
import urllib.request

import config

# локальный способ (libzim) — опционален, на Android его нет
try:
    from libzim.reader import Archive
    try:
        from libzim.search import Query, Searcher
    except Exception:
        Query = Searcher = None
    _HAVE_LZ = True
except Exception:
    Archive = Query = Searcher = None
    _HAVE_LZ = False

_UA = {"User-Agent": "Kasper/1.0"}
_cache = {"dir": None, "arch": []}


# ---------------------------------------------------------------- общее
def _base_url():
    u = (config.get().get("kiwix_url") or "").strip()
    return u.rstrip("/") if u else ""


def zim_dir():
    d = (config.get().get("zim_dir") or "").strip()
    return d or os.path.join(config.DATA, "zim")


def available():
    if _base_url():
        return True
    return _HAVE_LZ and bool(_local_archives())


def _strip_html(raw):
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "ignore")
    raw = re.sub(r"(?is)<(script|style|table|sup|figure|nav|header|footer)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?is)<[^>]+>", " ", raw)
    raw = html.unescape(raw)
    raw = re.sub(r"\[\d+\]", "", raw)
    raw = re.sub(r"[ \t]+", " ", raw)
    raw = re.sub(r"\n\s*\n+", "\n", raw)
    return raw.strip()


# ---------------------------------------------------------------- kiwix-serve (HTTP)
def _http(url, timeout=8):
    try:
        req = urllib.request.Request(url, headers=_UA)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode("utf-8", "ignore")
    except Exception:
        return ""


def _http_search(base, query, k):
    """Поиск через kiwix-serve: найти пути статей, вернуть (заголовок, текст)."""
    q = urllib.parse.quote(query)
    page = _http(f"{base}/search?pattern={q}&pageLength={max(k, 5)}")
    out = []
    if not page:
        return out
    # ссылки на статьи в выдаче: /viewer#<book>/<path> или /content/<book>/<path>
    links = re.findall(r'href=["\'](/(?:viewer#|content/)[^"\']+)["\'][^>]*>(.*?)</a>', page, re.I | re.S)
    seen = set()
    for href, label in links:
        path = href.replace("/viewer#", "/content/")
        if not path.startswith("/content/"):
            continue
        if path in seen:
            continue
        seen.add(path)
        art = _http(f"{base}{path}")
        if not art:
            continue
        txt = _strip_html(art)
        if len(txt) < 80:
            continue
        title = _strip_html(label) or path.rsplit("/", 1)[-1].replace("_", " ")
        out.append((title, txt))
        if len(out) >= k:
            break
    return out


# ---------------------------------------------------------------- libzim (локально)
def _local_files():
    try:
        d = zim_dir()
        return sorted(os.path.join(d, f) for f in os.listdir(d) if f.lower().endswith(".zim"))
    except OSError:
        return []


def _local_archives():
    if not _HAVE_LZ:
        return []
    files = _local_files()
    sig = tuple((f, os.path.getmtime(f)) for f in files if os.path.exists(f))
    if _cache["dir"] != sig:
        arch = []
        for f in files:
            try:
                arch.append(Archive(f))
            except Exception:
                continue
        _cache["arch"] = arch
        _cache["dir"] = sig
    return _cache["arch"]


def _local_search(query, k):
    out = []
    for a in _local_archives():
        paths = []
        try:
            if Searcher and Query:
                s = Searcher(a).search(Query().set_query(query))
                try:
                    n = s.getEstimatedMatches()
                except Exception:
                    n = k
                if n:
                    paths = list(s.getResults(0, min(k, max(1, n))))
        except Exception:
            paths = []
        if not paths:
            try:
                paths = [a.get_entry_by_title(query).path]
            except Exception:
                paths = []
        for p in paths:
            try:
                data = bytes(a.get_entry_by_path(p).get_item().content)
            except Exception:
                continue
            txt = _strip_html(data)
            if len(txt) < 80:
                continue
            out.append((p.rsplit("/", 1)[-1].replace("_", " "), txt))
            if len(out) >= k:
                return out
    return out


# ---------------------------------------------------------------- наружу
def search(query, k=5):
    q = (query or "").strip()
    if not q:
        return []
    base = _base_url()
    if base:
        return _http_search(base, q, k)
    if _HAVE_LZ:
        return _local_search(q, k)
    return []


def answer(query, llm, max_chars=1600):
    hits = search(query, k=3)
    if not hits:
        return None
    title, text = hits[0]
    if llm:
        src = "".join(f"\n[{t}]\n{x[:1800]}\n" for t, x in hits)
        prompt = (
            "Ниже выдержки из офлайн-энциклопедии. Ответь на вопрос живо, по делу и коротко, "
            "как знающий человек вслух, без markdown. Если ответа в выдержках нет — так и скажи.\n\n"
            f"Вопрос: {query}\n\nВыдержки:{src[:5000]}"
        )
        try:
            a = llm(prompt)
            if a and a.strip():
                return a.strip()
        except Exception:
            pass
    lead = text[:max_chars].rsplit(".", 1)[0].strip()
    return (lead + ".") if lead else text[:max_chars]
