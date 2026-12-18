"""Работа с CRM голосом: RO App (официальный Public API v2) и Friends Service (подключается отдельно).

Что умеет: найти заказ по номеру, телефону, модели или неисправности; создать заказ; изменить
неисправность/заметку/цену; сменить статус; добавить комментарий; сводка (сколько новых, в работе, готово).
Любое изменение — только после голосового «да».
"""
import json
import logging
import re
import time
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
    pass


# ================================================================ RO App
class RoApp:
    NAME = "RO App"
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
        words = set(tokens_of(spoken))
        best, score = None, 0
        for s in self.statuses():
            sw = set(tokens_of(s["name"]))
            if not sw:
                continue
            common = len(words & sw)
            # частичное совпадение по началу слова: «готов» ~ «готово»
            common += 0.5 * sum(1 for a in words for b in sw if a != b and len(a) >= 4 and (a.startswith(b[:4]) or b.startswith(a[:4])))
            sc = common / len(sw)
            if sc > score:
                best, score = s, sc
        return best if score >= 0.5 else None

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


# ================================================================ разбор фраз
SYS_RO = re.compile(r"\b(ро ?апп?\w*|рио ?апп?\w*|ро апп|ro ?app|ремонлайн\w*|роап\w*)\b")
SYS_FS = re.compile(r"\b(френдс\w*|френд\w* сервис\w*|friends|своей системе|своя система|моей системе)\b")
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
                  r"\s+(?:номер\s+)?(\d+)\s+(?:на|в)\s+(.+)$", t3)
    if not m:
        m = re.search(r"(?:переведи|поставь)\s+" + ORDER + r"\s+(?:номер\s+)?(\d+)\s+(?:в статус|на статус|в)\s+(.+)$", t3)
    if m:
        return "status", {"system": system, "number": m.group(1), "status": m.group(2)}
    m = re.search(r"(?:смени|поменяй|измени|поставь|установи)\s+статус\s+(?:на|в)\s+(.+)$", t3)
    if m:
        return "status", {"system": system, "number": None, "status": m.group(1)}

    # комментарий
    m = re.search(r"(?:добавь|напиши|оставь)\s+комментари\w*\s+(?:к|в|до)?\s*" + ORDER +
                  r"\s+(?:номер\s+)?(\d+)\s*(.*)$", t3)
    if m:
        return "comment", {"system": system, "number": m.group(1), "text": m.group(2)}

    # изменение полей
    m = re.search(r"(?:измени|поменяй|исправь|обнови)\s+(?:в\s+)?" + ORDER + r"\s+(?:номер\s+)?(\d+)\s+"
                  r"(неисправност\w*|поломк\w*|проблем\w*|заметк\w*|примечани\w*|цен\w*|стоимост\w*|сумм\w*)\s+(?:на\s+)?(.+)$", t3)
    if m:
        field = m.group(2)
        key = "malfunction" if re.match(r"(неиспр|полом|пробл)", field) else (
            "estimated_price" if re.match(r"(цен|стоим|сумм)", field) else "manager_notes")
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
    m = re.search(ORDER + r"\s+(?:номер\s+|№\s*)?(\d+)\b", t3)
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
