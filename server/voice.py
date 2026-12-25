"""Голоса через БЕСПЛАТНЫЙ ключ Gemini (тот же gemini_api_key, что уже у Каспера).

Google Cloud (платный, с картой) у пользователя заблокирован — поэтому идём через
Gemini API text-to-speech: ключ из AI Studio, без карты, бесплатный уровень.

Правила озвучки (как просил пользователь):
 - ПРОСТЫЕ команды (музыка, свет, громче/тише, питание, пробуждение) → офлайн-Руслан.
   Так и быстрее, и бесплатный лимит Gemini бережём.
 - СЕРЬЁЗНЫЕ ответы (базы, информация, подсказки, задачи, напоминания) → голос Gemini.
   Среди серьёзных: деловое → мужской Puck, бытовое → женский Leda.
 - Кончился дневной лимит Gemini (или любая осечка) → откат на Руслана до следующего дня.
   На следующий день премиум-голоса возвращаются сами.

Сервер только СИНТЕЗИРУЕТ аудио (сырой PCM 24кГц моно) и отдаёт приложению;
воспроизведение — в приложении. Язык (ru/uk) Gemini определяет сам.
"""
import base64
import json
import os
import time
import urllib.error
import urllib.request

import config

STATE = os.path.join(config.DATA, "voice_usage.json")
API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"

# ПРОСТЫЕ команды → офлайн-Руслан (не тратим лимит Gemini)
SIMPLE_INTENTS = {"play", "pause", "mute", "vol_up", "vol_down", "power", "wake", "wake_pc",
                  "wake_not_configured", "device", "devices_list", "device_names", "switch",
                  "tv_browser", "pc_confirm", "pc_cancel"}
SIMPLE_PREFIXES = ("vol", "music", "media", "light", "lamp", "tv_", "pc_", "wake", "power",
                   "device", "play", "pause", "next", "prev", "mute", "sound")

# среди СЕРЬЁЗНЫХ: что считаем «бытовым» (женский Leda); остальное серьёзное — «деловое» (Puck)
HOME_INTENTS = {"kb_recipe", "kb_recipe_from", "kb_recipe_llm", "kb_med", "weather",
                "greeting", "kb_auto", "zim"}
HOME_PREFIXES = ("sec_", "reminder", "note", "alarm", "timer", "teach", "memory", "triage")

_MODEL_OK = None   # кэш рабочего имени модели в рамках процесса


def _models(cfg):
    want = (cfg.get("tts_model") or "").strip()
    cands = [want, "gemini-2.5-flash-preview-tts", "gemini-2.5-pro-preview-tts"]
    seen, out = set(), []
    for m in cands:
        if m and m not in seen:
            seen.add(m); out.append(m)
    return out


def _say(text, lang):
    """Префикс-инструкция, чтобы модель ОЗВУЧИЛА текст, а не ответила на него.
    Модель произносит только то, что после двоеточия (как в примере Google 'Say cheerfully: ...')."""
    text = (text or "").strip()
    if lang == "uk":
        return "Скажи спокійно: " + text
    return "Скажи спокойно: " + text


def _today():
    return time.strftime("%Y-%m-%d")


def _load():
    try:
        with open(STATE, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        d = {}
    if d.get("day") != _today():            # новый день — счётчик и блокировка сбрасываются
        d = {"day": _today(), "n": 0, "blocked": False}
    return d


def _save(d):
    try:
        os.makedirs(config.DATA, exist_ok=True)
        with open(STATE, "w", encoding="utf-8") as f:
            json.dump(d, f)
    except Exception:
        pass


def used_today():
    return _load().get("n", 0)


def _note_ok():
    d = _load(); d["n"] = d.get("n", 0) + 1; _save(d)


def _note_blocked():
    d = _load(); d["blocked"] = True; _save(d)


def _blocked_today():
    return bool(_load().get("blocked"))


def is_simple(intent):
    intent = intent or ""
    return intent in SIMPLE_INTENTS or intent.startswith(SIMPLE_PREFIXES)


def category(intent):
    intent = intent or ""
    if intent in HOME_INTENTS or intent.startswith(HOME_PREFIXES):
        return "home"
    return "work"


def enabled(cfg):
    return bool(cfg.get("gemini_api_key")) and bool(cfg.get("tts_enabled", True))


def voice_for(intent, cfg):
    """(provider, voice_name, category) или ('offline', None, None) — тогда говорит Руслан."""
    if not enabled(cfg):
        return ("offline", None, None)
    if is_simple(intent):
        return ("offline", None, None)      # простая команда → Руслан
    if _blocked_today():
        return ("offline", None, None)      # дневной лимит выбран → Руслан до завтра
    limit = int(cfg.get("tts_daily_limit") or 200)
    if used_today() >= limit:
        return ("offline", None, None)
    cat = category(intent)
    voice = (cfg.get("voice_home") or "Leda") if cat == "home" else (cfg.get("voice_work") or "Puck")
    return ("gemini", voice, cat)


def synth(text, voice, lang, cfg):
    """Синтез через Gemini TTS → (mime, bytes) или None (осечка = офлайн-откат).
    Возвращает сырой PCM 24кГц, моно, 16 бит (приложение играет его напрямую)."""
    global _MODEL_OK
    key = (cfg.get("gemini_api_key") or "").strip()
    if not key or not (text or "").strip():
        return None
    payload = json.dumps({
        "contents": [{"parts": [{"text": _say(text, lang)[:950]}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}},
        },
    }).encode()
    models = [_MODEL_OK] if _MODEL_OK else _models(cfg)
    for model in models:
        if not model:
            continue
        req = urllib.request.Request(API.format(model=model, key=key), data=payload,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read().decode())
            part = data["candidates"][0]["content"]["parts"][0]["inlineData"]
            audio = base64.b64decode(part["data"])
            mime = part.get("mimeType", "audio/L16;rate=24000")
            _MODEL_OK = model
            _note_ok()
            return (mime, audio)
        except urllib.error.HTTPError as e:
            if e.code == 429:                               # дневной лимит Gemini
                _note_blocked()
                return None
            continue                                        # 404 и пр. — пробуем следующую модель
        except Exception:
            continue
    return None


LAST = {"ask": None, "tts": None}


def note_ask(intent, prov, vname):
    LAST["ask"] = {"intent": intent, "tts": prov, "voice": vname or ""}


def note_tts(voice_in, outcome):
    LAST["tts"] = {"voice_in": voice_in, "outcome": outcome}


def check(cfg):
    """Диагностика: один реальный запрос к Gemini TTS, возвращает точную причину осечки.
    Открывается в браузере на телефоне-сервере: http://127.0.0.1:8765/api/voice_check"""
    key = (cfg.get("gemini_api_key") or "").strip()
    info = {"enabled": enabled(cfg), "key_present": bool(key),
            "voice_home": cfg.get("voice_home") or "Leda",
            "voice_work": cfg.get("voice_work") or "Puck",
            "model_pref": cfg.get("tts_model") or "",
            "last": LAST,
            "tries": []}
    if not key:
        info["result"] = "НЕТ ключа gemini_api_key в настройках"
        return info
    vn = cfg.get("voice_home") or "Leda"
    payload = json.dumps({
        "contents": [{"parts": [{"text": _say("Проверка связи, раз, два, три.", "ru")}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": vn}}},
        },
    }).encode()
    for model in _models(cfg):
        if not model:
            continue
        req = urllib.request.Request(API.format(model=model, key=key), data=payload,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read().decode())
            part = data["candidates"][0]["content"]["parts"][0]["inlineData"]
            audio = base64.b64decode(part["data"])
            info["result"] = "OK — голос Gemini работает"
            info["model_ok"] = model
            info["audio_bytes"] = len(audio)
            info["mime"] = part.get("mimeType", "")
            return info
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "ignore")[:300]
            except Exception:
                pass
            info["tries"].append({"model": model, "http": e.code, "body": body})
        except Exception as e:
            info["tries"].append({"model": model, "error": str(e)[:200]})
    info["result"] = "НИ ОДНА модель не прошла — смотри tries"
    return info


def status(cfg):
    return {
        "enabled": enabled(cfg),
        "used_today": used_today(),
        "blocked_today": _blocked_today(),
        "daily_limit": int(cfg.get("tts_daily_limit") or 200),
        "voice_work": cfg.get("voice_work") or "Puck",
        "voice_home": cfg.get("voice_home") or "Leda",
        "model": _MODEL_OK or "(ещё не выбрана)",
        "day": _today(),
    }
