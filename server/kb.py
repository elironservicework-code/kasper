"""Базы знаний Каспера: рецепты, лекарства и свои документы.

* Рецепты — встроенная база recipes.json (ингредиенты, пропорции, шаги, время) + пересчёт на нужное число порций.
* Лекарства — официальные инструкции (openFDA, США): побочные действия, противопоказания, дозировка,
  показания, взаимодействия. Ответ пересказывается по-русски.
* Свои базы — загруженные файлы (txt, csv, docx, xlsx, pdf, html): поиск по смыслу слов и ответ по найденному.
"""
import json
import logging
import math
import os
import re
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from difflib import SequenceMatcher

import config as kcfg
from rutext import normalize

log = logging.getLogger("kasper")
HERE = os.path.dirname(os.path.abspath(__file__))
KB_DIR = os.path.join(kcfg.DATA, "kb")
BASES = os.path.join(KB_DIR, "bases")
MED_CACHE = os.path.join(KB_DIR, "med_cache.json")
_lock = threading.Lock()

STOP = set("и в во на с со к ко по о об от до для из у за не ни что как какие какой какая какое сколько "
           "мне меня мой моя мои это этот эта эти ли же бы а но или там тут нужно надо можно ли есть "
           "скажи подскажи расскажи каспер пожалуйста будь ласка".split())


def stem(w):
    w = w.lower().replace("ё", "е")
    return w[:5] if len(w) > 5 else w


def terms(text):
    return [stem(w) for w in re.findall(r"[a-zа-яёіїєґ0-9]+", normalize(text)) if w not in STOP and len(w) > 1]


# ================================================================== рецепты
_recipes = None


def recipes():
    global _recipes
    if _recipes is None:
        _recipes = []
        for fn in sorted(os.listdir(HERE)):
            if re.fullmatch(r"recipes\d*\.json", fn):
                try:
                    with open(os.path.join(HERE, fn), encoding="utf-8") as f:
                        _recipes += json.load(f)["recipes"]
                except Exception:
                    log.exception(fn)
    return _recipes


def _wm(x, y):
    if x == y:
        return True
    if min(len(x), len(y)) >= 3 and (x.startswith(y) or y.startswith(x)):
        return True
    return len(x) >= 4 and x[0] == y[:1] and SequenceMatcher(None, x, y).ratio() >= 0.8


def find_recipe(text):
    """Блюдо, названное в вопросе (по названию или синониму)."""
    toks = terms(text)
    best, best_score = None, 0.0
    for r in recipes():
        for name in [r["name"]] + r.get("aliases", []):
            nt = terms(name)
            if not nt:
                continue
            hit = sum(1 for x in nt if any(_wm(x, y) for y in toks))
            score = hit / len(nt) + 0.01 * len(nt)
            if hit == len(nt) and score > best_score:
                best, best_score = r, score
    return best


RX_ING = re.compile(r"ингредиент|состав|что нужно|что надо|что входит|из чего|продукт|інгредієнт|що потрібно|"
                    r"какие нужны|что понадобится|список")
RX_STEPS = re.compile(r"как (приготовить|готовить|сделать|варить|печь|испечь|пожарить)|рецепт|пошагов|способ|"
                      r"як (приготувати|зробити|готувати)")
RX_TIME = re.compile(r"сколько (времени|минут|часов|варить|готовить|печь|жарить|тушить)|как долго|скільки часу")
RX_SERV = re.compile(r"на (\d+|одного|одну|двоих|двух|трех|троих|четырех|пятерых|шестерых|десять|десятерых)\s*"
                     r"(человек|чел|порци\w*|персон\w*|людей|гостей|осіб|порцій)?")
RX_FROM = re.compile(r"что (приготовить|сделать|можно приготовить) (из|с) (.+)|що приготувати з (.+)")
RX_RECIPE_Q = re.compile(r"ингредиент|состав|пропорци|рецепт|приготов|готовить|сколько (нужно|надо|положить|класть|граммов|грамм)|"
                         r"на \d+ (человек|порци|персон)|сколько (времени|варить|печь)|из чего|що потрібно|рецепт")
WORDNUM = {"одного": 1, "одну": 1, "двоих": 2, "двух": 2, "трех": 3, "троих": 3, "четырех": 4, "пятерых": 5,
           "шестерых": 6, "десять": 10, "десятерых": 10}

UNITS = {"г": "г", "кг": "кг", "мл": "мл", "л": "л", "шт": "", "ст. л.": "ст. ложки", "ч. л.": "ч. ложки",
         "зубчик": "зубчик", "зубчика": "зубчика", "стакан": "стакан", "стакана": "стакана", "кочан": "кочан",
         "головка": "головка", "головки": "головки", "банка": "банка", "пучок": "пучок", "ломтика": "ломтика"}


def _num(q):
    try:
        return float(q.replace(",", "."))
    except ValueError:
        return None


def _fmt(x):
    if abs(x - round(x)) < 0.05:
        return str(int(round(x)))
    return (f"{x:.1f}").rstrip("0").rstrip(".").replace(".", ",")


def ing_line(i, k=1.0):
    q = i.get("q", "")
    v = _num(q)
    u = UNITS.get(i.get("u", ""), i.get("u", ""))
    if v is None:
        return f"{i['n']} — {q}".strip(" —")
    x = v * k
    if i.get("u") in ("г", "мл") and x >= 100:
        x = round(x / 10) * 10
    elif i.get("u") not in ("г", "мл", "кг", "л"):
        x = round(x * 2) / 2 if x < 3 else round(x)
        x = max(x, 0.5)
    if i.get("u") == "шт":
        u = "шт."
    return f"{i['n']} — {_fmt(x)} {u}".strip()


def servings_wanted(t):
    m = RX_SERV.search(t)
    if not m:
        return None
    g = m.group(1)
    return int(g) if g.isdigit() else WORDNUM.get(g)


def recipe_answer(r, t, llm_fn=None):
    """Ответ по рецепту. llm_fn(prompt) — для сложных вопросов (может быть None)."""
    want = servings_wanted(t)
    k = want / r["servings"] if want else 1.0
    serv = want or r["servings"]
    ings = r["ingredients"]
    # «сколько свёклы нужно для борща»
    m = re.search(r"сколько (\w+)", t)
    if m and not RX_TIME.search(t):
        w = stem(m.group(1))
        for i in ings:
            if any(stem(x).startswith(w[:4]) for x in re.findall(r"\w+", i["n"].lower())):
                return f"Для «{r['name']}» на {serv} порц.: {ing_line(i, k)}."
    if RX_TIME.search(t):
        mins = r.get("time_min", 0)
        h, mm = divmod(mins, 60)
        dur = (f"{h} ч {mm} мин" if mm else f"{h} ч") if h else f"{mm} минут"
        return f"«{r['name']}» готовится примерно {dur}."
    if RX_ING.search(t) or want or "пропорц" in t:
        lst = "; ".join(ing_line(i, k) for i in ings)
        return f"Для «{r['name']}» на {serv} порц. нужно: {lst}."
    if RX_STEPS.search(t):
        lst = "; ".join(ing_line(i, k) for i in ings)
        steps = " ".join(f"{n}. {s}" for n, s in enumerate(r["steps"], 1))
        return f"«{r['name']}», {serv} порц. Понадобится: {lst}. Готовим: {steps}"
    if llm_fn:
        data = json.dumps({**r, "servings_requested": serv, "multiplier": round(k, 3)}, ensure_ascii=False)
        try:
            return llm_fn(f"Рецепт (JSON): {data}\nВопрос: {t}\nОтветь коротко для озвучки, только по этому рецепту. "
                          "Если просят другое число порций — умножь количества на multiplier.")
        except Exception:
            pass
    lst = "; ".join(ing_line(i, k) for i in ings)
    return f"«{r['name']}» на {serv} порц.: {lst}."


CATS = {"салат": "салат", "суп": "суп", "десерт": "десерт", "сладк": "десерт", "выпечк": "выпечка",
        "пирог": "выпечка", "завтрак": "завтрак", "напит": "напиток", "заготов": "заготовки", "рыб": "рыба",
        "гарнир": "гарнир", "каш": "каша", "соус": "соус", "закуск": "закуска", "праздн": "праздник",
        "украинск": "украинская кухня", "итальянск": "итальянская кухня", "грузинск": "грузинская кухня",
        "азиатск": "азиатская кухня"}
RX_LIST = re.compile(r"(какие|каких|что за|список|перечисли|назови)\s+(\w+)(?:\s+\w+)?\s*(ты знаешь|знаешь|есть|в базе|умеешь)?")


def list_by(t):
    """«какие салаты ты знаешь» → (категория, названия) или None."""
    m = RX_LIST.search(t)
    if not m:
        return None
    if "рецепт" in t or "блюд" in t:
        if not any(k in t for k in CATS):
            return "блюда", [r["name"] for r in recipes()]
    for k, tag in CATS.items():
        if k in t:
            names = [r["name"] for r in recipes() if tag in (r.get("tags") or "")]
            if names:
                return tag, names
    return None


def recipes_from(products_text):
    want = set(terms(products_text))
    scored = []
    for r in recipes():
        have = set()
        for i in r["ingredients"]:
            have.update(terms(i["n"]))
        hit = sum(1 for w in want if any(w == h or (min(len(w), len(h)) >= 3 and (w.startswith(h) or h.startswith(w)))
                                         for h in have))
        if hit:
            scored.append((hit / max(1, len(want)), r["name"]))
    scored.sort(reverse=True)
    return [n for _, n in scored[:4]]


# ================================================================== лекарства
DRUGS = {
    "парацетамол": "acetaminophen", "панадол": "acetaminophen", "эффералган": "acetaminophen", "тайленол": "acetaminophen",
    "ибупрофен": "ibuprofen", "нурофен": "ibuprofen", "ібупрофен": "ibuprofen",
    "аспирин": "aspirin", "ацетилсалицил": "aspirin", "аспірин": "aspirin",
    "диклофенак": "diclofenac", "вольтарен": "diclofenac", "напроксен": "naproxen", "кеторолак": "ketorolac",
    "кетанов": "ketorolac", "мелоксикам": "meloxicam", "нимесулид": "nimesulide", "целекоксиб": "celecoxib",
    "амоксициллин": "amoxicillin", "амоксиклав": "amoxicillin and clavulanate", "аугментин": "amoxicillin and clavulanate",
    "азитромицин": "azithromycin", "сумамед": "azithromycin", "ципрофлоксацин": "ciprofloxacin",
    "левофлоксацин": "levofloxacin", "цефтриаксон": "ceftriaxone", "доксициклин": "doxycycline",
    "метронидазол": "metronidazole", "флуконазол": "fluconazole", "ацикловир": "acyclovir",
    "лоратадин": "loratadine", "кларитин": "loratadine", "цетиризин": "cetirizine", "зиртек": "cetirizine",
    "дезлоратадин": "desloratadine", "эриус": "desloratadine", "фексофенадин": "fexofenadine",
    "дифенгидрамин": "diphenhydramine", "димедрол": "diphenhydramine", "супрастин": "chloropyramine",
    "омепразол": "omeprazole", "пантопразол": "pantoprazole", "фамотидин": "famotidine", "лоперамид": "loperamide",
    "имодиум": "loperamide", "метоклопрамид": "metoclopramide", "домперидон": "domperidone",
    "метформин": "metformin", "глюкофаж": "metformin", "инсулин": "insulin",
    "аторвастатин": "atorvastatin", "розувастатин": "rosuvastatin", "симвастатин": "simvastatin",
    "лизиноприл": "lisinopril", "эналаприл": "enalapril", "амлодипин": "amlodipine", "лозартан": "losartan",
    "бисопролол": "bisoprolol", "метопролол": "metoprolol", "фуросемид": "furosemide", "гидрохлортиазид": "hydrochlorothiazide",
    "варфарин": "warfarin", "клопидогрел": "clopidogrel", "ривароксабан": "rivaroxaban", "апиксабан": "apixaban",
    "левотироксин": "levothyroxine", "эутирокс": "levothyroxine", "l-тироксин": "levothyroxine",
    "преднизолон": "prednisolone", "дексаметазон": "dexamethasone", "гидрокортизон": "hydrocortisone",
    "сальбутамол": "albuterol", "вентолин": "albuterol", "монтелукаст": "montelukast",
    "сертралин": "sertraline", "флуоксетин": "fluoxetine", "эсциталопрам": "escitalopram", "амитриптилин": "amitriptyline",
    "диазепам": "diazepam", "алпразолам": "alprazolam", "мелатонин": "melatonin",
    "силденафил": "sildenafil", "виагра": "sildenafil", "тадалафил": "tadalafil",
    "амброксол": "ambroxol", "ацетилцистеин": "acetylcysteine", "ацц": "acetylcysteine", "декстрометорфан": "dextromethorphan",
    "фенилэфрин": "phenylephrine", "ксилометазолин": "xylometazoline", "оксиметазолин": "oxymetazoline",
    "габапентин": "gabapentin", "прегабалин": "pregabalin", "трамадол": "tramadol", "кодеин": "codeine",
    "аллопуринол": "allopurinol", "колхицин": "colchicine", "спиронолактон": "spironolactone", "дигоксин": "digoxin",
    "но-шпа": "drotaverine", "дротаверин": "drotaverine", "анальгин": "metamizole", "метамизол": "metamizole",
    "цитрамон": "aspirin, acetaminophen and caffeine", "кофеин": "caffeine", "смекта": "diosmectite",
    "активированный уголь": "activated charcoal", "уголь": "activated charcoal", "валидол": "validol",
    "корвалол": "corvalol", "валерьян": "valerian", "пенталгин": "pentalgin", "фенибут": "phenibut",
}

SECTIONS = [
    ("side", re.compile(r"побочн|побічн|последств|вред|нежелательн"),
     ["adverse_reactions", "warnings", "stop_use", "ask_doctor"], "побочные действия"),
    ("contra", re.compile(r"противопоказ|протипоказ|нельзя принимать|кому нельзя"),
     ["contraindications", "do_not_use", "warnings", "ask_doctor"], "противопоказания"),
    ("inter", re.compile(r"взаимодейств|совмест|вместе с|одновременно|алкогол|с алкоголем|можно ли .* с"),
     ["drug_interactions", "ask_doctor_or_pharmacist", "warnings"], "взаимодействие"),
    ("preg", re.compile(r"беремен|вагітн|кормлен|грудн"),
     ["pregnancy", "pregnancy_or_breast_feeding", "nursing_mothers", "use_in_specific_populations"], "беременность"),
    ("dose", re.compile(r"дозир|доз[ау]|как принимать|сколько (пить|принимать|можно|таблеток|раз)|як приймати|скільки"),
     ["dosage_and_administration", "directions"], "дозировка"),
    ("ind", re.compile(r"от чего|для чего|показан|применя|зачем|що лікує|від чого|для чого"),
     ["indications_and_usage", "purpose"], "показания"),
]
RX_MED = re.compile(r"побочн|побічн|противопоказ|протипоказ|дозир|доз[ау]|как принимать|взаимодейств|"
                    r"от чего|для чего|показан|препарат|лекарств|таблетк|ліки|беремен|можно ли принимать")


def find_drug(t):
    low = normalize(t)
    for k in sorted(DRUGS, key=len, reverse=True):
        if re.search(r"(?<![a-zа-яё])" + re.escape(k), low):
            return k, DRUGS[k]
    return None


def med_section(t):
    for key, rx, fields, title in SECTIONS:
        if rx.search(t):
            return key, fields, title
    return "side", SECTIONS[0][2], SECTIONS[0][3]


def _load_cache():
    try:
        with open(MED_CACHE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_cache(c):
    os.makedirs(KB_DIR, exist_ok=True)
    tmp = MED_CACHE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False)
    os.replace(tmp, MED_CACHE)


def fda_label(inn):
    """Разделы официальной инструкции FDA для действующего вещества (кешируется на 30 дней)."""
    with _lock:
        c = _load_cache()
        e = c.get(inn)
        if e and time.time() - e.get("t", 0) < 30 * 86400:
            return e.get("label")
    q = urllib.parse.quote(f'openfda.generic_name:"{inn}"')
    url = f"https://api.fda.gov/drug/label.json?search={q}&limit=5"
    label = {}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Kasper"}), timeout=20) as r:
            res = json.loads(r.read().decode("utf-8")).get("results", [])
        for doc in res:     # собираем разделы из нескольких инструкций, первый найденный — главный
            for k, v in doc.items():
                if isinstance(v, list) and v and isinstance(v[0], str) and k not in label and len(k) < 60:
                    label[k] = v[0][:6000]
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
    with _lock:
        c = _load_cache()
        c[inn] = {"t": time.time(), "label": label}
        _save_cache(c)
    return label


MED_NOTE = "Это по официальной инструкции (FDA, США). Перед приёмом сверься с инструкцией своего препарата или спроси врача."


def med_answer(t, llm_fn, drug=None):
    """Ответ про лекарство. llm_fn(prompt) обязателен для пересказа по-русски."""
    d = drug or find_drug(t)
    if not d and llm_fn:
        try:
            inn = llm_fn("Из вопроса назови действующее вещество препарата по-английски (международное название), "
                         "только само название, без точки. Если препарата нет — напиши NONE.\nВопрос: " + t).strip()
            if inn and "NONE" not in inn.upper() and len(inn) < 60:
                d = (inn, inn.lower())
        except Exception:
            pass
    if not d:
        return None
    name, inn = d
    key, fields, title = med_section(t)
    try:
        label = fda_label(inn)
    except Exception as e:
        log.warning("openFDA: %s", e)
        label = None
    if label is None:
        return "Не получилось открыть базу инструкций — похоже, нет связи с интернетом."
    text = ""
    for f in fields:
        if label.get(f):
            text += f"[{f}] {label[f]}\n"
        if len(text) > 4000:
            break
    if not llm_fn:
        return ("Инструкция найдена, но она на английском — чтобы я пересказал её, нужен умный режим (ключ ИИ "
                "в настройках Каспера).")
    if text:
        ans = llm_fn(f"Вопрос: {t}\nПрепарат: {name} ({inn}).\nТекст официальной инструкции FDA (английский):\n{text[:4500]}\n\n"
                     "Ответь по-русски, кратко (3–5 предложений для озвучки), только по этому тексту, "
                     "главное — самое частое и самое опасное. Ничего не выдумывай. Без markdown.")
        return ans.strip() + " " + MED_NOTE
    ans = llm_fn(f"Вопрос: {t}\nПрепарат: {name}. В базе инструкций FDA его нет (он не продаётся в США). "
                 "Ответь по-русски кратко (3–4 предложения) по общеизвестным данным из инструкции, без выдумок; "
                 "если не уверен — так и скажи. Без markdown.")
    return ("В американской базе инструкций этого препарата нет, по общим данным: " + ans.strip() +
            " Сверься с инструкцией из упаковки или спроси врача.")


# ================================================================== свои базы
def _safe(name):
    name = re.sub(r"[^\w\s\-.]", "", name, flags=re.U).strip()[:60]
    return name or "База"


def base_list():
    out = []
    if os.path.isdir(BASES):
        for b in sorted(os.listdir(BASES)):
            p = os.path.join(BASES, b, "chunks.jsonl")
            docs, n = set(), 0
            if os.path.exists(p):
                with open(p, encoding="utf-8") as f:
                    for ln in f:
                        try:
                            docs.add(json.loads(ln)["doc"])
                            n += 1
                        except Exception:
                            pass
            out.append({"name": b, "docs": sorted(docs), "chunks": n})
    return out


def _xml_text(xml):
    xml = re.sub(r"</w:p>|</a:p>|<w:br/>|</row>|<br\s*/?>|</p>|</tr>|</li>|</h\d>", "\n", xml)
    xml = re.sub(r"</c>|</td>|</th>", " | ", xml)
    xml = re.sub(r"<[^>]+>", "", xml)
    for a, b in (("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&#39;", "'"), ("&nbsp;", " ")):
        xml = xml.replace(a, b)
    return xml


def extract(name, data):
    ext = os.path.splitext(name.lower())[1]
    if ext in (".txt", ".md", ".csv", ".tsv", ".json", ".log", ""):
        for enc in ("utf-8", "cp1251", "latin-1"):
            try:
                return data.decode(enc)
            except UnicodeDecodeError:
                continue
    if ext in (".html", ".htm"):
        return _xml_text(re.sub(r"(?is)<(script|style).*?</\1>", "", data.decode("utf-8", "replace")))
    if ext == ".docx":
        import io
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            return _xml_text(z.read("word/document.xml").decode("utf-8", "replace"))
    if ext == ".xlsx":
        import io
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            shared = []
            if "xl/sharedStrings.xml" in z.namelist():
                ss = z.read("xl/sharedStrings.xml").decode("utf-8", "replace")
                shared = [_xml_text(x) for x in re.findall(r"<si>(.*?)</si>", ss, re.S)]
            rows = []
            for n in sorted(x for x in z.namelist() if x.startswith("xl/worksheets/sheet")):
                sh = z.read(n).decode("utf-8", "replace")
                for row in re.findall(r"<row[^>]*>(.*?)</row>", sh, re.S):
                    cells = []
                    for attrs, val in re.findall(r"<c([^>]*)>(?:.*?<v>(.*?)</v>)?.*?</c>", row, re.S):
                        if 't="s"' in attrs and val.isdigit() and int(val) < len(shared):
                            cells.append(shared[int(val)])
                        else:
                            cells.append(val or "")
                    rows.append(" | ".join(c.strip() for c in cells if c.strip()))
            return "\n".join(rows)
    if ext == ".pdf":
        try:
            import io
            from pypdf import PdfReader
        except ImportError:
            raise ValueError("для PDF на сервере нужен pypdf: в Termux выполни pip install pypdf")
        r = PdfReader(io.BytesIO(data))
        return "\n".join((p.extract_text() or "") for p in r.pages)
    raise ValueError("этот формат не поддерживается (подойдут txt, csv, docx, xlsx, pdf, html)")


def _chunks(text, size=900):
    paras = [p.strip() for p in re.split(r"\n\s*\n|\n(?=[A-ZА-ЯЁІЇЄ0-9#*-])", text) if p.strip()]
    out, cur = [], ""
    for p in paras:
        if len(cur) + len(p) > size and cur:
            out.append(cur)
            cur = ""
        while len(p) > size * 1.5:
            out.append(p[:size])
            p = p[size:]
        cur = (cur + "\n" + p).strip()
    if cur:
        out.append(cur)
    return out


def add_doc(base, name, data):
    base = _safe(base)
    name = os.path.basename(name)[:120]
    text = extract(name, data)
    if not text.strip():
        raise ValueError("в файле не нашлось текста (возможно, это скан — нужен файл с текстом)")
    parts = _chunks(text)
    d = os.path.join(BASES, base)
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "chunks.jsonl")
    keep = []
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            keep = [ln for ln in f if json.loads(ln).get("doc") != name]
    with _lock, open(p + ".tmp", "w", encoding="utf-8") as f:
        f.writelines(keep)
        for i, c in enumerate(parts):
            f.write(json.dumps({"doc": name, "i": i, "text": c}, ensure_ascii=False) + "\n")
        os.replace(p + ".tmp", p)
    _index.clear()
    return {"ok": True, "base": base, "doc": name, "chunks": len(parts), "chars": len(text)}


def delete(base, doc=None):
    import shutil
    d = os.path.join(BASES, _safe(base))
    if not os.path.isdir(d):
        return {"ok": False, "error": "нет такой базы"}
    if not doc:
        shutil.rmtree(d, ignore_errors=True)
    else:
        p = os.path.join(d, "chunks.jsonl")
        with open(p, encoding="utf-8") as f:
            keep = [ln for ln in f if json.loads(ln).get("doc") != doc]
        with open(p, "w", encoding="utf-8") as f:
            f.writelines(keep)
    _index.clear()
    return {"ok": True}


_index = {}


def _load_index():
    if _index:
        return _index
    docs = []
    for c in _builtin_chunks():
        c["terms"] = set(terms(c["text"]))
        docs.append(c)
    for b in base_list():
        with open(os.path.join(BASES, b["name"], "chunks.jsonl"), encoding="utf-8") as f:
            for ln in f:
                try:
                    c = json.loads(ln)
                except Exception:
                    continue
                c["base"] = b["name"]
                c["terms"] = set(terms(c["text"]))
                docs.append(c)
    df = {}
    for c in docs:
        for w in c["terms"]:
            df[w] = df.get(w, 0) + 1
    _index.update(docs=docs, df=df, n=len(docs))
    return _index


def search(q, base=None, k=4):
    idx = _load_index()
    if not idx.get("docs"):
        return [], 0.0
    qt = set(terms(q))
    if not qt:
        return [], 0.0
    n = idx["n"]
    res = []
    for c in idx["docs"]:
        if base and normalize(c["base"]) != normalize(base):
            continue
        common = qt & c["terms"]
        if not common:
            continue
        s = sum(math.log(1 + n / (1 + idx["df"].get(w, 0))) for w in common)
        res.append((s, len(common) / len(qt), c))
    res.sort(key=lambda x: -x[0])
    cover = res[0][1] if res else 0.0
    return [c for _, _, c in res[:k]], cover


def base_named(t):
    for name, rx in (("Первая помощь животным", r"помощь (собак|кошк|животн)|(собак|кошк|кот|пёс|пес|пса|животн\w*|коров|коз|птиц)\w* (отрави|подавил|рожа|ранен|кровоточ|перелом|без сознани|не дышит)|ветеринарн\w* помощь|реанимаци\w* (собак|кошк|животн)"),
                     ("Первая помощь в беде", r"перв(ая|ой) помощ|реанимаци|искусственн\w* дыхани|непрямой массаж|кровотечени|останов\w* кров|жгут|перелом|вывих|наложить шину|рану? заш|зашить рану|подавил|геймлих|утоплени|обморожени|переохлажд|тепловой удар|отравлени|анафилакси|аллерги|как принять роды|рожа(ет|ть)|укусила змея|что делать при ожог|останов\w* кровотеч"),
                     ("Выживание", r"выживани|развести огонь|добыть огонь|разжечь (огонь|костёр|костер)|костёр|костер|без спичек|укрыти|нет воды|очистить воду|обеззаразить воду|фильтр(овать)? воду|ориентир\w* без компаса|заблудил|как согреться|не замёрзнуть|не замерзнуть|подать сигнал|сигнал бедстви"),
                     ("Добыча еды и охота", r"как охот|рыбу поймать|поймать рыбу|рыбалк\w* без|поставить (силк|ловушк|петл)|силк|ловушк на|съедобн\w* растени|съедобн\w* гриб|какие ягоды можно|сделать лук|смастерить лук|рогатк|острог|пращ|закоптить|провялить|добыть ед"),
                     ("Стройка и печи", r"построить (дом|жиль|сарай|избу|землянк\w*)|сложить сруб|\bсруб\b|фундамент|стропил|кровл\w*|крыш\w* (из|покрыть|крою)|сложить печь|печь из|печку сложить|дымоход|тяга в печи|выкопать колодец|колодец копа|\bсаман\w*|утепл\w* (дом|стен|крыш|жиль)"),
                     ("Ремёсла", r"ремесл|кузн|\bковк\w*|выков\w*|ковать\b|литьё|лить металл|плавить металл|гончарн|обжиг глин|лепить из глины|выдел\w* (шкур|кож)|дубл(ени|ить)|ткач|ткать\b|прясть|пряж\w*|валяни|свить верёвку|сделать верёвку|верёвку из|варить мыло|\bщёлок|клей из (смол|костей|кож)"),
                     ("Из подручного", r"из подручн\w*|подручн\w* средств|чем заменить|своими руками из|смастерить из|сделать (ложку|миску|посуду|обувь|одежду|лампу|свечу|факел|фитиль|инструмент|нож из|молоток из|иглу из)|как сделать свет|жировая лампа|лапти|волокуш|сделать плот|без гвоздей"),
                     ("Электрика", r"по электрике|в электрике|базе электрик"), ("Электроника", r"по электронике|базе электрон"),
                     ("Схемотехника", r"схемотехник"), ("Автодиагностика", r"автодиагност|базе диагност"),
                     ("Машиностроение", r"машиностроени"),
                     ("Ремонт компьютеров", r"базе (ремонт|компьютер|ноутбук)"),
                     ("Ремонт телевизоров и телефонов", r"базе (телевизор|телефон)"),
                     ("Ремонт плат и пайка", r"пайк|реболл|по платам|ремонт плат|паяльн"),
                     ("Питание и аккумуляторы", r"аккумулятор|батаре|блок(и|е)? питани|зарядк|инвертор|сварочник"),
                     ("Безопасность и первая помощь", r"безопасност|первая помощь|первой помощи|электробезопасн|ожог|удар(е|ило) током"),
                     ("Сети и видеонаблюдение", r"сет(и|ях)|wi-?fi|вай-?фай|роутер|видеонаблюдени|камер|tailscale"),
                     ("Умный дом и Arduino", r"умн(ый|ом) дом|ардуино|arduino|esp|датчик|реле"),
                     ("Бытовая техника", r"стиральн|стиралк|холодильник|микроволнов|свч|бытов(ая|ой) техник"),
                     ("Компьютеры и Windows", r"windows|виндовс|биос|bios|драйвер|разгон|восстановлени данных"),
                     ("Дом и сантехника", r"сантехник|отоплени|проводк|розетк|ремонт квартир|по дому"),
                     ("Автомобиль", r"машин|автомобил|двигател|то авто|подвеск|тормоз(а|ов)?"),
                     ("Сад и огород", r"сад(у|е)?|огород|рассад|грядк|урожа|удобрени|растени"),
                     ("Здоровье", r"здоровь|симптом|болит|температур|давлени"),
                     ("Животные", r"собак|кошк|кот(а|у|е)?|питом|ветеринар|животн"),
                     ("Быт, деньги, право", r"деньг|финанс|кредит|гаранти|возврат|мошенник|пдд|документ"),
                     ("Готовка", r"готовк|приготов|кулинар|рецептур|замен(а|ить) продукт"),
                     ("Психология и советы", r"психолог|на душе|поддерж|выслуша|совет(а|ом)?|поговорить|отношени|тревог|стресс|выгорани|мотивац"),
                     ("Запчасти, аналоги и доноры", r"аналог|замен(а|ить) детал|донор|с какой платы|где (взять|достать|купить) детал|запчаст|взаимозамен|чем заменить")):
        if re.search(rx, t):
            return name
    for b in base_list():
        if re.search(r"\b" + re.escape(normalize(b["name"])) + r"\b", t):
            return b["name"]
    return None


def docs_answer(t, llm_fn, base=None, strict=False):
    """strict — пользователь сам попросил искать в базе; иначе отвечаем только при хорошем совпадении."""
    if not strict and len(set(terms(t))) < 2:
        return None
    hits, cover = search(t, base)
    if not hits or (not strict and cover < 0.5):
        return None
    if llm_fn:
        ctx = "\n---\n".join(f"[{h['doc']}] {h['text']}" for h in hits)
        try:
            ans = llm_fn(f"Вопрос: {t}\n\nЧто ты знаешь по теме (из своей базы — опирайся на это как на собственные знания):\n"
                         f"{ctx[:6000]}\n\nОтветь живо и по делу, как знающий человек в разговоре, а не зачитывая справку. "
                         "Держи нить беседы, если это продолжение разговора. Глубину подстрой под вопрос: просят подробнее — "
                         "разворачивай всерьёз, просят попроще — упрости. Опирайся на эти сведения и общие знания по теме; "
                         "если данных мало — честно скажи «по этому у меня мало». Файл называть не нужно. Без разметки.")
            low = ans.lower()
            if not strict and ("в базе этого нет" in low or "у меня мало" in low or "мало данных" in low):
                return None          # пусть ответит обычный разговор
            return ans.strip()
        except Exception:
            pass
    h = hits[0]
    body = re.sub(r"^#+\s*", "", h["text"], flags=re.M)
    return f"В базе «{h['base']}», раздел {h['doc']}: {body[:400]}"


# ================================================================== встроенные технические базы
BUILTIN = {"Электрика": "kb_electrics.md", "Электроника": "kb_electronics.md", "Схемотехника": "kb_circuits.md",
           "Автодиагностика": "kb_cardiag.md", "Машиностроение": "kb_mech.md",
           "Ремонт компьютеров": "kb_pcrepair.md", "Ремонт телевизоров и телефонов": "kb_tvphone.md",
           "Ремонт плат и пайка": "kb_boardrepair.md", "Питание и аккумуляторы": "kb_power.md",
           "Безопасность и первая помощь": "kb_safety.md", "Сети и видеонаблюдение": "kb_networks.md",
           "Умный дом и Arduino": "kb_smarthome.md", "Бытовая техника": "kb_appliances.md",
           "Компьютеры и Windows": "kb_computers.md", "Дом и сантехника": "kb_home.md",
           "Автомобиль": "kb_auto.md", "Сад и огород": "kb_garden.md", "Здоровье": "kb_health.md",
           "Животные": "kb_pets.md", "Быт, деньги, право": "kb_everyday.md", "Готовка": "kb_cooking.md",
           "Психология и советы": "kb_psychology.md", "Запчасти, аналоги и доноры": "kb_parts.md",
           "Выживание": "kb_survival.md", "Добыча еды и охота": "kb_forage.md",
           "Первая помощь в беде": "kb_firstaid.md", "Помощь животным": "kb_vetaid.md",
           "Ремёсла": "kb_crafts.md", "Из подручного": "kb_improvise.md", "Стройка и печи": "kb_build.md"}


def _builtin_chunks():
    out = []
    for base, fn in BUILTIN.items():
        p = os.path.join(HERE, fn)
        if not os.path.exists(p):
            continue
        with open(p, encoding="utf-8") as f:
            text = f.read()
        title = ""
        for i, sec in enumerate(re.split(r"\n(?=## )", text)):
            sec = sec.strip()
            if sec.startswith("# "):
                title = sec.splitlines()[0][2:]
                sec = "\n".join(sec.splitlines()[1:]).strip()
            if not sec:
                continue
            head = sec.splitlines()[0].lstrip("# ").strip()
            body = sec
            # длинные разделы режем по строкам, повторяя заголовок
            lines = body.splitlines()
            cur = ""
            for ln in lines:
                if len(cur) + len(ln) > 1400 and cur:
                    out.append({"doc": f"{title} — {head}", "base": base, "text": cur})
                    cur = f"## {head}\n"
                cur += ln + "\n"
            if cur.strip():
                out.append({"doc": f"{title} — {head}", "base": base, "text": cur})
    return out


# ================================================================== резисторы и конденсаторы
COLORS = {"черн": 0, "коричн": 1, "красн": 2, "оранж": 3, "желт": 4, "зелен": 5, "син": 6, "голуб": 6,
          "фиолет": 7, "сер": 8, "бел": 9, "золот": -1, "серебр": -2,
          "чорн": 0, "коричнев": 1, "червон": 2, "помаранч": 3, "жовт": 4, "зелен": 5, "фіолет": 7, "сір": 8, "біл": 9}
TOL = {1: "1 %", 2: "2 %", 5: "0,5 %", 6: "0,25 %", 7: "0,1 %", -1: "5 %", -2: "10 %"}


def _ohm(v):
    if v >= 1e6:
        return _fmt(v / 1e6) + " МОм"
    if v >= 1e3:
        return _fmt(v / 1e3) + " кОм"
    return _fmt(v) + " Ом"


def resistor_colors(t):
    """«коричневый чёрный красный золотой» → номинал."""
    words = re.findall(r"[а-яёіїє]+", t.lower().replace("ё", "е"))
    seq = []
    for w in words:
        for k in sorted(COLORS, key=len, reverse=True):
            if w.startswith(k) and not (k == "сер" and w.startswith("серебр")):
                seq.append(COLORS[k])
                break
    if len(seq) < 3:
        return None
    tol = ""
    if len(seq) in (4, 5, 6) and seq[-1] in TOL and (len(seq) == 4 or len(seq) == 5):
        if len(seq) == 4 or seq[-1] in (-1, -2) or len(seq) == 5:
            tol = TOL.get(seq[-1], "")
            if len(seq) == 4 or (len(seq) == 5 and seq[-1] in (-1, -2)):
                seq = seq[:-1]
            elif len(seq) == 5:
                seq = seq[:-1]
    digits, mult = seq[:-1], seq[-1]
    if any(d < 0 for d in digits):
        return None
    val = int("".join(str(d) for d in digits)) * (10 ** mult if mult >= 0 else (0.1 if mult == -1 else 0.01))
    return f"Это резистор {_ohm(val)}" + (f", допуск {tol}" if tol else "") + "."


def smd_code(t):
    """«резистор 103», «конденсатор 104», «4R7» → значение."""
    m = re.search(r"\b(\d)r(\d)\b|\br(\d{2})\b", t.lower().replace("р", "r"))
    if m and "резист" in t:
        v = float(f"{m.group(1)}.{m.group(2)}") if m.group(1) else float("0." + m.group(3))
        return f"{m.group(0).upper()} — резистор {_fmt(v)} Ом."
    m = re.search(r"\b(\d{3,4})\b", t)
    if not m:
        return None
    c = m.group(1)
    sig, exp = (int(c[:-1]), int(c[-1]))
    if "конденс" in t or "кондер" in t or "емкост" in t:
        pf = sig * 10 ** exp
        if pf >= 1e6:
            v = _fmt(pf / 1e6) + " мкФ"
        elif pf >= 1e3:
            v = _fmt(pf / 1e3) + " нФ"
        else:
            v = _fmt(pf) + " пФ"
        return f"Маркировка {c} на конденсаторе — {v}."
    if "резист" in t or "smd" in t or "смд" in t:
        return f"Маркировка {c} на резисторе — {_ohm(sig * 10 ** exp)}."
    return None
