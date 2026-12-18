"""Работа с CRM голосом: RO App (официальный Public API v2) и Friends Service (своя система, API v1).

Что умеет: найти заказ по номеру, телефону, модели или неисправности; создать заказ; изменить
неисправность/заметку/цену; сменить статус; добавить комментарий; сводка (сколько новых, в работе, готово).
Любое изменение — только после голосового «да».
"""
import json
import logging
import re
import socket
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from rutext import tokens_of

log = logging.getLogger("kasper")


# ================================================================ общие помощники
def digits(text):
    """«ноль шестьдесят семь 123 45 67» → «0671234567»."""
    return "".join(t for t in tokens_of(text) if t.isdigit())


def norm_phone(d):
    d = re.sub(r"\D", "", d or "")
    if len(d) == 10 and d.startswith("0"):
        d = "38" + d
    return d


BRANDS = {
    "айфон": "iphone", "айфона": "iphone", "айфоне": "iphone", "айпад": "ipad", "макбук": "macbook",
    "самсунг": "samsung", "самсунга": "samsung", "галакси": "galaxy", "сяоми": "xiaomi", "ксиоми": "xiaomi",
    "шаоми": "xiaomi", "редми": "redmi", "поко": "poco", "хуавей": "huawei", "хонор": "honor",
    "леново": "lenovo", "асус": "asus", "эйсер": "acer", "асер": "acer", "делл": "dell", "хп": "hp",
    "моторола": "motorola", "нокиа": "nokia", "нокия": "nokia", "реалми": "realme", "оппо": "oppo",
    "виво": "vivo", "ван плюс": "oneplus", "пиксель": "pixel", "мейзу": "meizu", "зте": "zte",
    "текно": "tecno", "инфиникс": "infinix", "про": "pro", "макс": "max", "плюс": "plus", "мини": "mini",
    "ультра": "ultra", "лайт": "lite", "ноут": "note", "ноте": "note",
}


def model_variants(spoken):
    """«айфон 11 про» → ["айфон 11 про", "iphone 11 pro"]."""
    s = " ".join(tokens_of(spoken))
    lat = " ".join(BRANDS.get(w, w) for w in s.split())
    return list(dict.fromkeys([s, lat]))


def _flat(obj):
    """Все строки заказа одной строкой в нижнем регистре — для поиска по модели/неисправности."""
    out = []

    def walk(o):
        if isinstance(o, dict):
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
        elif isinstance(o, str):
            out.append(o)
    walk(obj)
    return " ".join(out).lower().replace("ё", "е")


def _pick(o, *paths):
    """Первое непустое значение по одному из путей «a.b.c» (структура ответа может отличаться)."""
    for p in paths:
        cur = o
        for part in p.split("."):
            if isinstance(cur, dict):
                cur = cur.get(part)
            elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
                cur = cur[int(part)]
            else:
                cur = None
            if cur is None:
                break
        if cur not in (None, "", [], {}):
            return cur
    return None


class CrmError(Exception):
    def __init__(self, msg, code=None, http=None):
        super().__init__(str(msg).rstrip(". "))
        self.code = code
        self.http = http


def best_name(spoken, items, need=0.5):
    """items: [(значение, «название»)]. Возвращает значение с лучшим совпадением слов или None."""
    words = set(tokens_of(spoken))
    best, score = None, 0
    for val, name in items:
        sw = set(tokens_of(name))
        if not sw:
            continue
        common = len(words & sw)
        # частичное совпадение по началу слова: «готов» ~ «готово»
        common += 0.5 * sum(1 for a in words for b in sw if a != b and len(a) >= 4 and (a.startswith(b[:4]) or b.startswith(a[:4])))
        sc = common / len(sw)
        if sc > score:
            best, score = val, sc
    return best if score >= need else None


def money(kop):
    """150050 копеек → «1500,50», 150000 → «1500»."""
    try:
        kop = int(kop)
    except (TypeError, ValueError):
        return None
    return str(kop // 100) if kop % 100 == 0 else f"{kop / 100:.2f}".replace(".", ",")


# ================================================================ RO App
class RoApp:
    NAME = "RO App"
    KEY = "roapp"
    BASE = "https://api.roapp.io/v2"

    def __init__(self, get_cfg):
        self.get_cfg = get_cfg
        self._last = 0.0
        self._cache = {}

    def configured(self):
        return bool(self.get_cfg().get("roapp_api_key"))

    # ---------- HTTP
    def _req(self, method, path, params=None, body=None, timeout=20):
        key = self.get_cfg().get("roapp_api_key", "")
        if not key:
            raise CrmError("нет ключа RO App")
        wait = 0.35 - (time.time() - self._last)      # не чаще 3 запросов в секунду
        if wait > 0:
            time.sleep(wait)
        q = ""
        if params:
            q = "?" + urllib.parse.urlencode(params, doseq=True)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.BASE + path + q, data=data, method=method, headers={
            "Authorization": "Bearer " + key, "Accept": "application/json",
            "Content-Type": "application/json", "User-Agent": "KasperAssistant/0.6"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                self._last = time.time()
                raw = r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            self._last = time.time()
            detail = e.read().decode("utf-8", "replace")[:300]
            log.warning("RO App %s %s: %s %s", method, path, e.code, detail)
            if e.code in (401, 403):
                raise CrmError("RO App не принял ключ")
            raise CrmError(f"RO App ответил ошибкой {e.code}")
        except Exception as e:
            raise CrmError(f"нет связи с RO App: {e}")
        return json.loads(raw) if raw.strip() else {}

    def _cached(self, key, fn, ttl=600):
        c = self._cache.get(key)
        if c and time.time() - c[0] < ttl:
            return c[1]
        v = fn()
        self._cache[key] = (time.time(), v)
        return v

    @staticmethod
    def _list(resp):
        d = resp.get("data", resp) if isinstance(resp, dict) else resp
        if isinstance(d, dict):
            for k in ("items", "data", "orders", "statuses", "list"):
                if isinstance(d.get(k), list):
                    return d[k]
            return [d]
        return d or []

    # ---------- справочники
    def statuses(self):
        def load():
            out = []
            for s in self._list(self._req("GET", "/orders/statuses")):
                if isinstance(s, dict) and s.get("id") is not None:
                    out.append({"id": s["id"], "name": str(s.get("name") or s.get("title") or "")})
            return out
        return self._cached("statuses", load)

    def status_by_name(self, spoken):
        return best_name(spoken, [(s, s["name"]) for s in self.statuses()])

    def _first_id(self, path, key):
        def load():
            items = self._list(self._req("GET", path))
            return items[0]["id"] if items else None
        return self._cached(key, load, ttl=3600)

    # ---------- заказы
    def orders(self, **params):
        p = {"page": params.pop("page", 1)}
        p.update({k: v for k, v in params.items() if v})
        return self._list(self._req("GET", "/orders", p))

    def get(self, order_id):
        r = self._req("GET", f"/orders/{order_id}")
        return r.get("data", r)

    def find_number(self, number):
        n = str(number).strip()
        res = self.orders(numbers=[n])
        if not res and n.isdigit():
            res = self.orders(ids=[int(n)])
        return res

    def find_phone(self, phone):
        p = norm_phone(phone)
        cands = [p, "+" + p, p[2:] if p.startswith("38") else p]
        for c in dict.fromkeys(cands):
            res = self.orders(client_phones=[c], sort="-modified_at")
            if res:
                return res
        return []

    def find_text(self, spoken, pages=6):
        """Поиск по модели или неисправности среди последних заказов (API так искать не умеет)."""
        variants = [v for v in model_variants(spoken) if v]
        found = []
        for page in range(1, pages + 1):
            items = self.orders(page=page, sort="-modified_at")
            for o in items:
                f = _flat(o)
                if any(all(w in f for w in v.split()) for v in variants):
                    found.append(o)
            if len(items) < 50 or len(found) >= 5:
                break
        return found

    def count(self, **params):
        p = {"page": 1}
        p.update({k: v for k, v in params.items() if v})
        r = self._req("GET", "/orders", p)
        return int(r.get("count") or len(self._list(r)))

    def summary(self):
        today = datetime.now(timezone.utc).astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
        new_today = self.count(created_at=[today.isoformat()])
        parts = [f"Сегодня новых заказов: {new_today}."]
        by_status = []
        for s in self.statuses()[:8]:
            n = self.count(statuses=[s["id"]])
            if n:
                by_status.append(f"«{s['name']}» — {n}")
        if by_status:
            parts.append("По статусам: " + ", ".join(by_status) + ".")
        return " ".join(parts)

    # ---------- изменения
    def set_status(self, order_id, status_id):
        return self._req("POST", f"/orders/{order_id}/status", body={"status_id": status_id})

    def update(self, order_id, fields):
        return self._req("PATCH", f"/orders/{order_id}", body=fields)

    def comment(self, order_id, text):
        return self._req("POST", f"/orders/{order_id}/comments", body={"comment": text})

    def find_or_create_client(self, phone, name):
        p = norm_phone(phone)
        for c in dict.fromkeys([p, "+" + p]):
            people = self._list(self._req("GET", "/contacts/people", {"phones": [c]}))
            if people and isinstance(people[0], dict) and people[0].get("id"):
                return people[0]["id"]
        parts = (name or "Клиент").split()
        r = self._req("POST", "/contacts/people", body={
            "first_name": parts[0], "last_name": " ".join(parts[1:]),
            "phones": [{"title": "Мобильный", "phone": "+" + p, "notify": False}]})
        return _pick(r, "data.id", "id")

    def create(self, phone, name, model, malfunction):
        cfg = self.get_cfg()
        branch = cfg.get("roapp_branch_id") or self._first_id("/company/locations", "branch")
        otype = cfg.get("roapp_order_type_id") or self._first_id("/orders/types", "otype")
        client = self.find_or_create_client(phone, name)
        text = f"{model}: {malfunction}" if model else malfunction
        r = self._req("POST", "/orders", body={
            "branch_id": int(branch), "order_type_id": int(otype), "client_id": int(client),
            "malfunction": text, "manager_notes": "Создано голосом через Каспер"})
        return _pick(r, "data.id", "id")

    # ---------- как сказать заказ вслух
    @staticmethod
    def describe(o):
        num = _pick(o, "number", "id_label", "label", "id")
        model = _pick(o, "asset.title", "asset.name", "asset.model", "model", "device.model", "asset_title")
        brand = _pick(o, "asset.brand", "brand")
        mal = _pick(o, "malfunction", "issue", "problem")
        status = _pick(o, "status.name", "status.title", "status_name")
        client = _pick(o, "client.name", "client.full_name", "client.first_name", "client_name")
        price = _pick(o, "estimated_price", "price", "total", "amount")
        dev = str(model or "")
        if brand and str(brand).lower() not in dev.lower():
            dev = f"{brand} {dev}".strip()
        parts = [f"Заказ {num}"]
        if dev.strip():
            parts.append(dev.strip())
        if mal:
            parts.append(str(mal))
        s = ", ".join(parts) + "."
        if status:
            s += f" Статус: {status}."
        if client:
            s += f" Клиент: {client}."
        if price not in (None, "", 0, "0"):
            s += f" Сумма: {price} грн."
        return s

    @staticmethod
    def oid(o):
        return _pick(o, "id")

    @staticmethod
    def num(o):
        return _pick(o, "number", "id_label", "id")

    @staticmethod
    def device_label(spoken):
        return spoken

    # ---------- подготовка изменений (что спросить перед «да»)
    def plan_status(self, o, spoken):
        st = self.status_by_name(spoken)
        num = self.num(o)
        if not st:
            names = ", ".join(s["name"] for s in self.statuses()[:8])
            return {"say": f"Не нашёл статус «{spoken}». Есть такие: {names}."}
        d = {"what": "status", "id": self.oid(o), "num": num, "status_id": st["id"], "status": st["name"]}
        return {"confirm": d, "q": f"Сменить статус заказа {num} на «{st['name']}»? Скажи «да» или «нет»."}

    def plan_update(self, o, field, value):
        num = self.num(o)
        if field == "estimated_price":
            value = digits(value)
            if not value:
                return {"say": "Не понял сумму."}
        if field == "diagnosis":
            field, value = "manager_notes", f"Диагноз: {value}"
        names = {"malfunction": "неисправность", "manager_notes": "заметку", "estimated_price": "сумму"}
        d = {"what": "update", "id": self.oid(o), "num": num, "fields": {field: value}}
        return {"confirm": d, "q": f"Изменить в заказе {num} {names[field]} на «{value}»? Скажи «да» или «нет»."}

    def apply(self, d):
        w = d["what"]
        if w == "status":
            self.set_status(d["id"], d["status_id"])
            return f"Готово, статус заказа {d['num']}: «{d['status']}»."
        if w == "update":
            self.update(d["id"], d["fields"])
            return f"Готово, заказ {d['num']} изменён."
        if w == "comment":
            self.comment(d["id"], d["text"])
            return f"Готово, комментарий к заказу {d['num']} добавлен."
        if w == "create":
            oid = self.create(d["phone"], d["name"], d["model"], d["malfunction"])
            try:
                num = self.num(self.get(oid)) or oid
            except CrmError:
                num = oid
            return f"Готово, заказ создан. Номер {num}."
        return "Готово."


# ================================================================ запасной поиск адреса (DNS)
# Если телефон-сервер не может найти адрес сайта (ошибка Errno 7), спрашиваем адрес у публичного
# DNS через HTTPS (Cloudflare 1.1.1.1, Google 8.8.8.8). Работает для всех сайтов: Friends Service, ИИ, погода.
FALLBACK_HOSTS = set()
_dns_cache = {}
_orig_getaddrinfo = socket.getaddrinfo


def _doh(host):
    for url, hdr in (("https://1.1.1.1/dns-query?type=A&name=", {"Accept": "application/dns-json"}),
                     ("https://8.8.8.8/resolve?type=A&name=", {})):
        try:
            req = urllib.request.Request(url + urllib.parse.quote(host), headers=hdr)
            with urllib.request.urlopen(req, timeout=8) as r:
                j = json.loads(r.read().decode("utf-8", "replace"))
            ips = [a["data"] for a in j.get("Answer") or [] if a.get("type") == 1 and a.get("data")]
            if ips:
                return ips
        except Exception as e:
            log.warning("DNS через HTTPS (%s): %s", url[:20], e)
    return []


def _getaddrinfo(host, *args, **kwargs):
    try:
        return _orig_getaddrinfo(host, *args, **kwargs)
    except socket.gaierror:
        if not isinstance(host, str) or host == "localhost" or re.match(r"^[\d.:]+$", host):
            raise
        c = _dns_cache.get(host)
        if not c or time.time() - c[0] > 600:
            ips = _doh(host)
            if not ips:
                raise
            c = _dns_cache[host] = (time.time(), ips)
            log.info("адрес %s найден через DNS по HTTPS: %s", host, ips[0])
        return _orig_getaddrinfo(c[1][0], *args, **kwargs)


socket.getaddrinfo = _getaddrinfo


# ================================================================ Friends Service (своя система)
CYR_LAT = str.maketrans("авекмнорстхі", "abekmhopctxi")
LAT_CYR = str.maketrans("ABCEHKMOPTX", "АВСЕНКМОРТХ")
APPLE = {"iphone": ("iPhone", "PHONE"), "ipad": ("iPad", "TABLET"), "macbook": ("MacBook", "LAPTOP"),
         "imac": ("iMac", "ALL_IN_ONE"), "airpods": ("AirPods", "OTHER"), "watch": ("Watch", "OTHER")}
PHONE_BRANDS = {"samsung", "xiaomi", "redmi", "poco", "huawei", "honor", "motorola", "nokia", "realme", "oppo",
                "vivo", "oneplus", "pixel", "meizu", "zte", "tecno", "infinix", "galaxy"}
OTHER_BRANDS = {"lenovo", "asus", "acer", "dell", "hp", "sony", "lg", "msi", "philips", "canon", "epson"}
BRAND_FIX = {"redmi": ("Xiaomi", "Redmi"), "poco": ("Xiaomi", "Poco"), "pixel": ("Google", "Pixel"),
             "galaxy": ("Samsung", "Galaxy"), "hp": ("HP", None), "lg": ("LG", None), "msi": ("MSI", None),
             "zte": ("ZTE", None), "oneplus": ("OnePlus", None)}
WORD_FIX = {"pro": "Pro", "max": "Max", "plus": "Plus", "mini": "mini", "ultra": "Ultra", "lite": "Lite",
            "note": "Note", "galaxy": "Galaxy"}
CATEGORY_WORDS = {
    "телефон": "PHONE", "телефона": "PHONE", "смартфон": "PHONE", "смартфона": "PHONE", "мобильный": "PHONE",
    "планшет": "TABLET", "планшета": "TABLET", "ноутбук": "LAPTOP", "ноутбука": "LAPTOP", "лэптоп": "LAPTOP",
    "компьютер": "DESKTOP_PC", "компютер": "DESKTOP_PC", "системник": "DESKTOP_PC", "пк": "DESKTOP_PC",
    "моноблок": "ALL_IN_ONE", "монитор": "MONITOR", "монітор": "MONITOR", "телевизор": "TV", "телевізор": "TV",
    "тв": "TV", "принтер": "PRINTER", "мфу": "PRINTER", "приставка": "GAME_CONSOLE", "плейстейшн": "GAME_CONSOLE",
    "playstation": "GAME_CONSOLE", "xbox": "GAME_CONSOLE", "иксбокс": "GAME_CONSOLE", "джойстик": "GAME_CONSOLE",
}


def device_guess(spoken):
    """«айфон 11 про» → ("Apple", "iPhone 11 Pro", "PHONE"); «телевизор самсунг» → ("Samsung", "Samsung", "TV")."""
    cat = None
    words = []
    for w in model_variants(spoken)[-1].split():
        if w in CATEGORY_WORDS and not cat:
            cat = CATEGORY_WORDS[w]
            continue
        words.append(w.translate(CYR_LAT) if any(c.isdigit() for c in w) else w)
    if not words:
        return "Другое", "не указана", cat or "OTHER"

    def fmt(ws):
        return " ".join(WORD_FIX.get(w, w if any(c.isdigit() for c in w) else w[:1].upper() + w[1:]) for w in ws)
    first, rest = words[0], words[1:]
    if first in APPLE:
        name, c = APPLE[first]
        return "Apple", " ".join([name] + [fmt([w]) for w in rest]), cat or c
    if first == "apple":
        return "Apple", fmt(rest) or "не указана", cat or "OTHER"
    if first in BRAND_FIX:
        brand, prefix = BRAND_FIX[first]
        model = " ".join(x for x in [prefix, fmt(rest)] if x) or "не указана"
        return brand, model, cat or ("PHONE" if first in PHONE_BRANDS else "OTHER")
    model = fmt(rest) or "не указана"
    if first in PHONE_BRANDS:
        return fmt([first]), model, cat or "PHONE"
    return fmt([first]), model, cat or "OTHER"


FS_STATUSES = [
    ("ACCEPTED", "Принят", ["принят", "принято", "приём", "прием", "новый"]),
    ("DIAGNOSTICS", "Диагностика", ["диагностика", "на диагностику", "диагностику"]),
    ("APPROVAL", "Согласование", ["согласование", "на согласование", "согласовать"]),
    ("IN_PROGRESS", "В работе", ["в работе", "в работу", "работа", "ремонт", "в ремонт"]),
    ("WAITING_PARTS", "Ждём запчасти", ["ждём запчасти", "ждем запчасти", "ожидание запчастей", "запчасти",
                                         "ждём запчасть", "ждем запчасть", "ожидание"]),
    ("READY", "Готов", ["готов", "готово", "готовый", "ремонт готов", "сделан", "сделано"]),
    ("REFUSED", "Отказ", ["отказ", "отказался", "отказ от ремонта", "отказано"]),
    ("ISSUED", "Выдан", ["выдан", "выдать", "выдали", "выдача", "выдай", "закрыт", "закрыть"]),
]
FS_LABEL = {c: lab for c, lab, _ in FS_STATUSES}


class FriendsService:
    NAME = "Friends Service"
    KEY = "friends"

    def __init__(self, get_cfg):
        self.get_cfg = get_cfg
        self._access = None
        self._refresh = None
        self._exp = 0.0
        self._who = None
        self._bad = None          # логин/пароль, которые сервер отверг: не повторяем, чтобы не заблокировали

    def _creds(self):
        c = self.get_cfg()
        return (c.get("fs_url") or "").strip(), (c.get("fs_email") or "").strip(), c.get("fs_password") or ""

    def configured(self):
        return all(self._creds())

    def base(self):
        url = self._creds()[0].rstrip("/")
        if not re.match(r"^https?://", url):
            url = "https://" + url
        if not url.endswith("/api/v1"):
            url += "/api/v1"
        host = urllib.parse.urlparse(url).hostname
        if host:
            FALLBACK_HOSTS.add(host)
        return url

    # ---------- HTTP
    def _http(self, method, path, params=None, body=None, auth=True, idem=None, timeout=20):
        q = "?" + urllib.parse.urlencode(params, doseq=True) if params else ""
        data = json.dumps(body).encode() if body is not None else None
        h = {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": "KasperAssistant/0.6"}
        if auth:
            h["Authorization"] = "Bearer " + (self._access or "")
        if idem:
            h["Idempotency-Key"] = idem
        req = urllib.request.Request(self.base() + path + q, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            code, msg = None, None
            try:
                j = json.loads(e.read().decode("utf-8", "replace"))
                code, msg = j.get("code"), j.get("message")
            except Exception:
                pass
            log.warning("Friends Service %s %s: %s %s", method, path, e.code, code)
            raise CrmError(msg or f"Friends Service ответил ошибкой {e.code}", code, e.code)
        except urllib.error.URLError as e:
            host = urllib.parse.urlparse(self.base()).hostname
            if isinstance(e.reason, socket.gaierror):
                raise CrmError(f"сервер Каспера не нашёл адрес {host}. Проверь адрес Friends Service "
                               f"на странице настроек и интернет на сервере")
            raise CrmError(f"нет связи с Friends Service: {e.reason}")
        except Exception as e:
            raise CrmError(f"нет связи с Friends Service: {e}")
        return json.loads(raw) if raw.strip() else {}

    def _take(self, r):
        self._access, self._refresh = r.get("accessToken"), r.get("refreshToken")
        self._exp = time.time() + int(r.get("expiresIn") or 900) - 30
        self._who = r.get("user") or self._who

    def login(self):
        url, email, pw = self._creds()
        if not (url and email and pw):
            raise CrmError("Friends Service ещё не подключён")
        if self._bad == (url, email, pw):
            raise CrmError("Friends Service не принял email или пароль. Проверь их на странице настроек Каспера")
        try:
            r = self._http("POST", "/auth/login", body={"email": email, "password": pw,
                                                         "deviceName": "Голосовой ассистент Каспер",
                                                         "platform": "web"}, auth=False)
        except CrmError as e:
            if e.http in (400, 401, 403):
                self._bad = (url, email, pw)
                raise CrmError("Friends Service не принял email или пароль. Проверь их на странице настроек Каспера")
            raise
        self._take(r)

    def _renew(self):
        if self._refresh:
            try:
                self._take(self._http("POST", "/auth/refresh", body={"refreshToken": self._refresh}, auth=False))
                return
            except CrmError as e:
                if e.http is None:
                    raise
        self.login()

    def _req(self, method, path, params=None, body=None, idem=None):
        if not self._access:
            self.login()
        elif time.time() > self._exp:
            self._renew()
        try:
            return self._http(method, path, params, body, idem=idem)
        except CrmError as e:
            if e.http != 401:
                raise
        self._renew()
        return self._http(method, path, params, body, idem=idem)

    # ---------- поиск
    def search(self, q, **params):
        p = {"q": q, "pageSize": 5}
        p.update(params)
        return self._req("GET", "/orders", p).get("items") or []

    def get(self, order_id):
        return self._req("GET", f"/orders/{order_id}")

    def find_number(self, number):
        n = str(number).strip().lstrip("0") or "0"
        res = self.search(n)
        exact = [o for o in res if str(o.get("number")) == n or
                 re.sub(r"\D", "", str(o.get("displayNumber") or "")).lstrip("0") == n]
        return exact

    def find_phone(self, phone):
        d = norm_phone(phone)
        return self.search(d[-10:] if len(d) >= 10 else d, sort="updatedAt", dir="desc")

    def find_text(self, spoken):
        s, lat = model_variants(spoken)[0], model_variants(spoken)[-1]
        fix = lambda t: " ".join(w.translate(CYR_LAT) if any(c.isdigit() for c in w) else w for w in t.split())
        cands = [fix(lat), lat, s]
        words = fix(lat).split()
        if len(words) > 1 and (words[0] in PHONE_BRANDS | OTHER_BRANDS | {"apple"}):
            cands.append(" ".join(words[1:]))
        for q in dict.fromkeys(c for c in cands if c):
            res = self.search(q, sort="updatedAt", dir="desc")
            if res:
                return res
        return []

    def summary(self):
        r = self._req("GET", "/orders", {"pageSize": 1})
        today = datetime.now().strftime("%Y-%m-%d")
        new_today = self._req("GET", "/orders", {"pageSize": 1, "from": today, "includeClosed": "true"}).get("total", 0)
        parts = [f"Сегодня новых заказов: {new_today}."]
        counts = r.get("counts") or {}
        by = [f"«{FS_LABEL.get(c, c)}» — {n}" for c, _, _ in FS_STATUSES for k, n in counts.items() if k == c and n]
        if by:
            parts.append("По статусам: " + ", ".join(by) + ".")
        sm = r.get("summary") or {}
        extra = []
        if sm.get("urgent"):
            extra.append(f"Срочных: {sm['urgent']}")
        if sm.get("overdue"):
            extra.append(f"просрочено: {sm['overdue']}")
        if extra:
            parts.append(", ".join(extra) + ".")
        if sm.get("unpaidCount"):
            parts.append(f"Не оплачено заказов: {sm['unpaidCount']}, на сумму {money(sm.get('unpaidSum'))} грн.")
        return " ".join(parts)

    # ---------- как сказать вслух
    @staticmethod
    def oid(o):
        return o.get("id")

    @staticmethod
    def num(o):
        """«A-000044» → «А44» (буква филиала и номер без нулей и дефиса)."""
        m = re.match(r"^\s*([A-Za-zА-Яа-яІіЇїЄє]+)[-\s]*0*(\d+)\s*$", str(o.get("displayNumber") or ""))
        if m:
            return m.group(1).upper().translate(LAT_CYR) + m.group(2)
        return o.get("number") or o.get("displayNumber") or o.get("id")

    @staticmethod
    def device_label(spoken):
        b, m, _ = device_guess(spoken)
        if m == "не указана" or b == "Другое":
            return spoken
        return m if m.lower().startswith(b.lower()) else f"{b} {m}"

    @staticmethod
    def describe(o):
        dev = o.get("device") or {}
        name = " ".join(x for x in (dev.get("brand"), dev.get("model")) if x)
        parts = [f"Заказ {FriendsService.num(o)}"]
        if name:
            parts.append(name)
        if o.get("reportedProblem"):
            parts.append(str(o["reportedProblem"]))
        s = ", ".join(parts) + "."
        if o.get("status"):
            s += f" Статус: {FS_LABEL.get(o['status'], o['status'])}."
        cl = (o.get("client") or {}).get("fullName")
        if cl:
            s += f" Клиент: {cl}."
        due = o.get("due")
        if due is None and o.get("total") is not None:
            due = int(o.get("total") or 0) - int(o.get("paidTotal") or 0)
        if due and int(due) > 0:
            s += f" К оплате: {money(due)} грн."
        return s

    # ---------- подготовка изменений
    def plan_status(self, o, spoken):
        code = best_name(spoken, [(c, n) for c, lab, names in FS_STATUSES for n in [lab] + names])
        num = self.num(o)
        if not code:
            return {"say": f"Не нашёл статус «{spoken}». Есть такие: " + ", ".join(l for _, l, _ in FS_STATUSES) + "."}
        card = self.get(self.oid(o))
        cur = card.get("status")
        label = FS_LABEL[code]
        if cur == code:
            return {"say": f"Заказ {num} уже в статусе «{label}»."}
        perms = card.get("permissions") or {}
        trs = perms.get("transitions")
        need_comment = code in ("APPROVAL", "WAITING_PARTS", "REFUSED")
        if isinstance(trs, list):
            t = next((x for x in trs if x.get("to") == code), None)
            if not t:
                can = ", ".join(f"«{x.get('label') or FS_LABEL.get(x.get('to'), x.get('to'))}»" for x in trs)
                return {"say": f"Из статуса «{FS_LABEL.get(cur, cur)}» заказ {num} нельзя перевести в «{label}»."
                               + (f" Можно: {can}." if can else "")}
            if t.get("blockers"):
                return {"say": "Не получится: " + "; ".join(str(b).rstrip(".") for b in t["blockers"]) + "."}
            need_comment = bool(t.get("commentRequired", need_comment))
        d = {"what": "status", "id": self.oid(o), "num": num, "to": code, "status": label, "from": cur,
             "idem": str(uuid.uuid4())}
        if need_comment:
            return {"need_comment": d, "q": f"Для статуса «{label}» нужен комментарий. Скажи, какой."}
        return {"confirm": d, "q": self.status_question(d)}

    @staticmethod
    def status_question(d):
        c = f" Комментарий: «{d['comment']}»." if d.get("comment") else ""
        if d["to"] == "ISSUED":
            return f"Выдать заказ {d['num']} клиенту? Это нельзя отменить.{c} Скажи «да» или «нет»."
        return f"Сменить статус заказа {d['num']} на «{d['status']}»?{c} Скажи «да» или «нет»."

    def plan_update(self, o, field, value):
        num = self.num(o)
        if field == "manager_notes":
            d = {"what": "comment", "id": self.oid(o), "num": num, "text": value}
            return {"confirm": d, "q": f"Добавить к заказу {num} комментарий «{value}»? Скажи «да» или «нет»."}
        names = {"malfunction": "неисправность", "estimated_price": "сумму", "diagnosis": "диагноз"}
        api = {"malfunction": "reportedProblem", "estimated_price": "estimatedPrice", "diagnosis": "diagnosis"}[field]
        send = value
        if field == "estimated_price":
            value = digits(value)
            if not value:
                return {"say": "Не понял сумму."}
            send = int(value) * 100
        d = {"what": "update", "id": self.oid(o), "num": num, "fields": {api: send}}
        return {"confirm": d, "q": f"Изменить в заказе {num} {names[field]} на «{value}»? Скажи «да» или «нет»."}

    def apply(self, d):
        w = d["what"]
        if w == "status":
            body = {"to": d["to"], "expectedFrom": d.get("from")}
            if d.get("comment"):
                body["comment"] = d["comment"][:2000]
            self._req("POST", f"/orders/{d['id']}/status", body=body, idem=d.get("idem"))
            return f"Готово, статус заказа {d['num']}: «{d['status']}»."
        if w == "update":
            for attempt in (1, 2):
                card = self.get(d["id"])
                try:
                    self._req("PATCH", f"/orders/{d['id']}", body={"version": card.get("version"), **d["fields"]})
                    break
                except CrmError as e:
                    if e.code != "VERSION_CONFLICT" or attempt == 2:
                        raise
            return f"Готово, заказ {d['num']} изменён."
        if w == "comment":
            self._req("POST", f"/orders/{d['id']}/comments", body={"text": d["text"]})
            return f"Готово, комментарий к заказу {d['num']} добавлен."
        if w == "create":
            brand, model, cat = device_guess(d["model"])
            body = {"client": {"fullName": d["name"], "phone": d["phone"][-10:] if len(d["phone"]) >= 10 else d["phone"]},
                    "device": {"category": cat, "brand": brand, "model": model},
                    "reportedProblem": d["malfunction"], "comment": "Принят голосовым ассистентом Каспер"}
            r = self._req("POST", "/orders", body=body, idem=d.get("idem") or str(uuid.uuid4()))
            return f"Готово, заказ создан. Номер {self.num(r)}."
        return "Готово."


# ================================================================ разбор фраз
SYS_RO = re.compile(r"\b(ро ?апп?\w*|рио ?апп?\w*|ро апп|ro ?app|ремонлайн\w*|роап\w*)\b")
SYS_FS = re.compile(r"\b((?:френдс|фрэндс|френдз|френд|friends?)\w*(?:\s+(?:сервис\w*|service))?"
                    r"|своей системе|своя система|моей системе)\b")
ORDER = r"(?:заказ\w*|заявк\w*|ремонт\w*|замовлен\w*)"


def parse(t, raw):
    """Возвращает (что сделать, данные) или None. t — нормализованный (русские слова) текст."""
    system = "roapp" if SYS_RO.search(t) else ("friends" if SYS_FS.search(t) else None)
    t2 = SYS_RO.sub(" ", SYS_FS.sub(" ", t))
    t2 = re.sub(r"\b(в|во|у)\s+(?=$|\s)", " ", t2)
    t2 = " ".join(t2.split())
    toks = tokens_of(t2)
    t3 = " ".join(toks)

    # сводка
    if re.search(r"(сколько|какие|сводк\w*|статистик\w*|что по)\s.*" + ORDER, t3) or re.fullmatch(
            r"(сводка|статистика) (по )?" + ORDER, t3):
        return "summary", {"system": system}

    # смена статуса: «смени статус заказа 123 на готов», «заказ 123 готов»
    m = re.search(r"(?:смени|поменяй|измени|поставь|переведи|установи)\s+статус\s+" + ORDER +
                  r"\s+(?:номер\s+|№\s*)?(?:[a-zа-я]\s*)?(\d+)\s+(?:на|в)\s+(.+)$", t3)
    if not m:
        m = re.search(r"(?:переведи|поставь)\s+" + ORDER + r"\s+(?:номер\s+|№\s*)?(?:[a-zа-я]\s*)?(\d+)\s+(?:в статус|на статус|в)\s+(.+)$", t3)
    if m:
        return "status", {"system": system, "number": m.group(1), "status": m.group(2)}
    m = re.search(r"(?:смени|поменяй|измени|поставь|установи)\s+статус\s+(?:на|в)\s+(.+)$", t3)
    if m:
        return "status", {"system": system, "number": None, "status": m.group(1)}
    m = re.search(r"(?:выдай|выдать|выдаём|выдаем)\s+(?:клиенту\s+)?" + ORDER + r"\s+(?:номер\s+|№\s*)?(?:[a-zа-я]\s*)?(\d+)", t3)
    if m:
        return "status", {"system": system, "number": m.group(1), "status": "выдан"}

    # комментарий
    m = re.search(r"(?:добавь|напиши|оставь)\s+комментари\w*\s+(?:к|в|до)?\s*" + ORDER +
                  r"\s+(?:номер\s+|№\s*)?(?:[a-zа-я]\s*)?(\d+)\s*(.*)$", t3)
    if m:
        return "comment", {"system": system, "number": m.group(1), "text": m.group(2)}

    # изменение полей
    m = re.search(r"(?:измени|поменяй|исправь|обнови)\s+(?:в\s+)?" + ORDER + r"\s+(?:номер\s+|№\s*)?(?:[a-zа-я]\s*)?(\d+)\s+"
                  r"(неисправност\w*|поломк\w*|проблем\w*|диагноз\w*|заметк\w*|примечани\w*|цен\w*|стоимост\w*|сумм\w*)\s+(?:на\s+)?(.+)$", t3)
    if m:
        field = m.group(2)
        key = "malfunction" if re.match(r"(неиспр|полом|пробл)", field) else (
            "estimated_price" if re.match(r"(цен|стоим|сумм)", field) else (
                "diagnosis" if field.startswith("диагноз") else "manager_notes"))
        return "update", {"system": system, "number": m.group(1), "field": key, "value": m.group(3)}

    # создание
    if re.search(r"(создай|новый|новая|оформи|прими|добавь|заведи)\s+(новый\s+)?" + ORDER, t3):
        return "create", {"system": system}

    # поиск
    if not re.search(r"(найди|найти|поищи|покажи|где|какой|проверь|что с|статус|информаци\w*)", t3) and \
            not re.match(ORDER + r"\s", t3):
        return None
    if not re.search(ORDER + r"|клиент\w*", t3):
        return None
    m = re.search(r"(?:по\s+)?(?:номер\w*\s+)?телефон\w*\s+(.+)$", t3)
    if m and len(digits(m.group(1))) >= 7:
        return "find_phone", {"system": system, "phone": digits(m.group(1))}
    m = re.search(r"(?:по\s+)?(?:модел\w*|устройств\w*|аппарат\w*|телефон\w* модели)\s+(.+)$", t3)
    if m:
        return "find_text", {"system": system, "text": m.group(1), "kind": "model"}
    m = re.search(r"(?:по\s+)?(?:неисправност\w*|поломк\w*|проблем\w*)\s+(.+)$", t3)
    if m:
        return "find_text", {"system": system, "text": m.group(1), "kind": "malfunction"}
    m = re.search(ORDER + r"\s+(?:номер\s+|№\s*)?(?:[a-zа-я]\s*)?(\d+)\b", t3)
    if m:
        d = digits(t3[m.start(1):])
        if len(d) >= 9:
            return "find_phone", {"system": system, "phone": d}
        return "find_number", {"system": system, "number": m.group(1)}
    d = digits(t3)
    if len(d) >= 9:
        return "find_phone", {"system": system, "phone": d}
    m = re.search(ORDER + r"\s+(?:на\s+|с\s+|для\s+)?(.+)$", t3)
    if m and m.group(1).strip() and not re.fullmatch(r"(сегодня|все|мои)", m.group(1).strip()):
        return "find_text", {"system": system, "text": m.group(1), "kind": "any"}
    return None
