"""Настройки Каспера: data/config.json и секретный ключ data/key."""
import json
import os
import secrets

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
CFG_PATH = os.path.join(DATA, "config.json")
KEY_PATH = os.path.join(DATA, "key")

DEFAULTS = {
    "port": 8765,
    "city": "Киев",
    "gemini_api_key": "",
    "gemini_model": "gemini-flash-latest",
    "tts_enabled": True,
    "tts_model": "gemini-2.5-flash-preview-tts",
    "tts_daily_limit": 200,
    "voice_work": "Puck",
    "voice_home": "Leda",
    "pc_mac": "",
    "zim_dir": "",
    "kiwix_url": "",
    "allow_lan": False,
    "roapp_api_key": "",
    "roapp_branch_id": "",
    "roapp_order_type_id": "",
    "fs_url": "",
    "fs_email": "",
    "fs_password": "",
}

_cache = {"mtime": None, "cfg": dict(DEFAULTS)}


def ensure():
    os.makedirs(DATA, exist_ok=True)
    if not os.path.exists(CFG_PATH):
        save(dict(DEFAULTS))
    key()


def get():
    try:
        m = os.path.getmtime(CFG_PATH)
    except OSError:
        return dict(DEFAULTS)
    if m != _cache["mtime"]:
        try:
            with open(CFG_PATH, encoding="utf-8") as f:
                cfg = {**DEFAULTS, **json.load(f)}
            _cache.update(mtime=m, cfg=cfg)
        except Exception:
            pass
    return _cache["cfg"]


def save(cfg):
    os.makedirs(DATA, exist_ok=True)
    tmp = CFG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CFG_PATH)
    try:
        os.chmod(CFG_PATH, 0o600)
    except OSError:
        pass


def key():
    if not os.path.exists(KEY_PATH):
        os.makedirs(DATA, exist_ok=True)
        with open(KEY_PATH, "w") as f:
            f.write(secrets.token_urlsafe(18))
        os.chmod(KEY_PATH, 0o600)
    with open(KEY_PATH) as f:
        return f.read().strip()
