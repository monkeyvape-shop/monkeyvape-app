from __future__ import annotations
import asyncio
import base64
import csv
import hashlib
import hmac
import html
import io
import json
import os
import re
import shutil
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta
from contextlib import asynccontextmanager
from urllib.parse import quote, unquote, parse_qs
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.types import (
    Message, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton,
    WebAppInfo, MenuButtonWebApp, BufferedInputFile, CallbackQuery,
    PreCheckoutQuery, LabeledPrice
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_API_URL = "https://api.monkeyshop.org"
WEBAPP_URL = "https://monkeyvape-shop.github.io/monkeyvape-app/"
TUNNEL_FILE = os.path.join(BASE_DIR, "tunnel_url.txt")
WEBAPP_CACHE_VER = str(int(time.time()))

LEGACY_TUNNEL_MARKERS = ("ngrok", "pinggy", "trycloudflare", "loca.lt")
ALLOWED_ORIGINS = {
    "https://monkeyvape-shop.github.io",
    "https://api.monkeyshop.org",
    "https://web.telegram.org",
}

def is_legacy_tunnel_url(url: str) -> bool:
    low = (url or "").lower()
    return any(m in low for m in LEGACY_TUNNEL_MARKERS)

def load_env_config() -> dict[str, str]:
    cfg: dict[str, str] = {}
    for k, v in os.environ.items():
        cfg[k.upper()] = v
    for env_path in (os.path.join(BASE_DIR, ".env"), ".env"):
        if os.path.exists(env_path):
            try:
                with open(env_path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith("#") and "=" in line:
                            key, val = line.split("=", 1)
                            cfg[key.strip().upper()] = val.strip().strip('"').strip("'")
                break
            except Exception:
                pass
    return cfg

ENV_CFG = load_env_config()

def load_token_from_env() -> str | None:
    for priority_key in ("BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "TOKEN"):
        if ENV_CFG.get(priority_key):
            return ENV_CFG[priority_key]
    for key, val in ENV_CFG.items():
        if "TOKEN" in key and val:
            return val
    return None

def load_public_api_url_from_env() -> str:
    for k in ("PUBLIC_API_URL", "API_URL", "BACKEND_URL", "BASE_URL"):
        val = (ENV_CFG.get(k) or "").strip().rstrip("/")
        if (val.startswith("https://") or val.startswith("http://")) and not is_legacy_tunnel_url(val):
            return val
    return ""

def load_primary_owner_ids_from_env() -> list[int]:
    if "PRIMARY_OWNER_IDS" in ENV_CFG:
        ids: list[int] = []
        for part in re.split(r"[,;\s\[\]]+", ENV_CFG["PRIMARY_OWNER_IDS"]):
            part = part.strip()
            if part.isdigit():
                uid = int(part)
                if uid > 0 and uid not in ids:
                    ids.append(uid)
        return ids
    return []

def load_default_courier_ids_from_env() -> list[int]:
    ids: list[int] = []
    for env_key in ("DEFAULT_COURIER_IDS", "COURIER_IDS"):
        if env_key in ENV_CFG:
            for part in re.split(r"[,;\s\[\]]+", ENV_CFG[env_key]):
                part = part.strip()
                if part.isdigit():
                    uid = int(part)
                    if uid > 0 and uid not in ids:
                        ids.append(uid)
    return ids

FALLBACK_TOKEN = "ВСТАВЬ_СВОЙ_ТОКЕН_ЕСЛИ_ЕГО_НЕТ_В_ENV"
TOKEN = load_token_from_env() or FALLBACK_TOKEN
CLAIM_SECRET = ENV_CFG.get("CLAIM_SECRET", "").strip()
BOT_USERNAME = ENV_CFG.get("BOT_USERNAME", "").strip().lstrip("@")

def load_tunnel_url() -> str:
    env_url = load_public_api_url_from_env()
    if env_url:
        return env_url
    for candidate in (TUNNEL_FILE, "tunnel_url.txt"):
        if os.path.exists(candidate):
            try:
                with open(candidate, "r", encoding="utf-8") as f:
                    saved = f.read().strip().rstrip("/")
                    if saved.startswith("http") and not is_legacy_tunnel_url(saved):
                        return saved
            except Exception:
                pass
    return DEFAULT_API_URL

PUBLIC_TUNNEL_URL = load_tunnel_url()

def normalize_public_asset_url(raw_url: str) -> str:
    clean = (raw_url or "").strip()
    if not clean or clean.startswith("data:") or clean.startswith("blob:"):
        return clean
    base = PUBLIC_TUNNEL_URL.strip().rstrip("/") or DEFAULT_API_URL
    if is_legacy_tunnel_url(clean):
        clean = re.sub(r"^https?://[^/]+", base, clean)
    return clean

PRIMARY_OWNER_IDS = load_primary_owner_ids_from_env()
DEFAULT_COURIER_IDS = load_default_courier_ids_from_env()
DB_FILE = os.path.join(BASE_DIR, "database.db")
BACKUP_DIR = os.path.join(BASE_DIR, "backups")
AUDIO_DIR = os.path.join(BASE_DIR, "uploaded_audio")
IMAGES_DIR = os.path.join(BASE_DIR, "uploaded_images")
LICENSE_KEY = ENV_CFG.get("LICENSE_KEY", "").strip()
LICENSE_SERVER_URL = ENV_CFG.get("LICENSE_SERVER_URL", "").strip().rstrip("/")

ALLOWED_CURRENCIES = ("р.", "₽", "₸", "$", "₴")
ALLOWED_DELIVERY_MODES = ("metro", "districts", "pickup", "free_address")

DEFAULT_DELIVERY_LOCATIONS = ["Центральный район", "Советский район", "Первомайский район"]
DEFAULT_PICKUP_LOCATIONS = ["ТЦ Призма"]
DEFAULT_TOP_NOTICE_TEXT = "Возьми две жижи в подарок"
DEFAULT_TOP_NOTICE_SLIDES = [{"id": "tn_default_1", "icon": "🎁", "text": DEFAULT_TOP_NOTICE_TEXT, "style": "emerald"}]

DEFAULT_WELCOME_TEXT = (
    "Здравствуйте, <b>{user}</b>! Добро пожаловать в <b>{brand}</b> 👋\n\n"
    "Актуальное наличие и быстрое оформление заказа.\n"
    "Нажмите кнопку ниже, чтобы открыть каталог:"
)

DEFAULT_UI_THEME = {
    "bg_color": "#0b0f0c", "topbar_bg": "#0b0f0c", "bottomnav_bg": "#0b0f0c",
    "card_bg": "#131b14", "banner_bg": "#132b17", "border_color": "#223525",
    "accent_color": "#00ff66", "icon_color": "#00ff66",
    "logo_color_1": "#ffffff", "logo_color_2": "#00ff66",
    "text_main": "#ffffff", "text_secondary": "#9ca3af"
}

DEFAULT_CATEGORIES = [
    {"id": "liquid", "name": "Жидкости"},
    {"id": "pod", "name": "Поды и Вейпы"},
    {"id": "disposable", "name": "Одноразки"},
    {"id": "accessory", "name": "Расходники"}
]

DEFAULT_OPTIONS_BY_CAT = {
    "liquid": ["Кола", "Клубника", "Skittles", "Малина", "Манго"],
    "disposable": ["Кола", "Клубника", "Skittles", "Малина", "Манго"],
    "pod": ["Черный мат", "Градиент", "Серебряный", "Зеленый неон"],
    "accessory": ["0.6 Ом", "0.8 Ом", "1.0 Ом", "1.2 Ом"]
}

def make_default_options_json(category: str) -> str:
    opts = DEFAULT_OPTIONS_BY_CAT.get(category, ["Стандарт"])
    return json.dumps([{"name": o, "available": True} for o in opts], ensure_ascii=False)

INITIAL_PRODUCTS = [
    (1, "ANIMAL LOVE Killer 50mg", "liquid", 17.00, 0.0, "жидкость", "🧪", 1, "", 0, 0, make_default_options_json("liquid")),
    (2, "OGGO Rush 20mg", "liquid", 13.00, 0.0, "жидкость", "🧪", 1, "", 0, 0, make_default_options_json("liquid")),
    (3, "OGGO Cherry 20mg", "liquid", 13.00, 0.0, "жидкость", "🧪", 1, "", 0, 0, make_default_options_json("liquid")),
    (4, "BJORN ZLOY 60mg", "liquid", 13.00, 0.0, "хит", "🧪", 1, "", 0, 0, make_default_options_json("liquid")),
    (5, "XROS 3 Mini Pod Kit", "pod", 55.00, 0.0, "вейп", "⚡", 1, "", 0, 0, make_default_options_json("pod")),
    (6, "Vaporesso XROS Pro", "pod", 85.00, 0.0, "вейп", "⚡", 1, "", 0, 0, make_default_options_json("pod")),
    (7, "Lost Mary BM5000", "disposable", 25.00, 0.0, "одноразка", "💨", 1, "", 0, 0, make_default_options_json("disposable")),
    (8, "Сменный картридж XROS", "accessory", 9.00, 0.0, "расходник", "📦", 1, "", 0, 0, make_default_options_json("accessory")),
]

DEFAULT_TIME_SLOTS = ["12:00", "14:30", "16:30", "18:10", "21:00"]

DEFAULT_METRO_STATIONS = {
    "green": [
        {"name": "Юбилейная площадь", "line": "Зеленая ветка"}, {"name": "Площадь Франтишка Богушевича", "line": "Зеленая ветка"},
        {"name": "Вокзальная", "line": "Зеленая ветка"}, {"name": "Ковальская Слобода", "line": "Зеленая ветка"},
        {"name": "Аэродромная", "line": "Зеленая ветка"}, {"name": "Неморшанский Сад", "line": "Зеленая ветка"},
        {"name": "Слуцкий Гостинец", "line": "Зеленая ветка"}
    ],
    "blue": [
        {"name": "Уручье", "line": "Синяя ветка"}, {"name": "Борисовский тракт", "line": "Синяя ветка"},
        {"name": "Восток", "line": "Синяя ветка"}, {"name": "Московская", "line": "Синяя ветка"},
        {"name": "Парк Челюскинцев", "line": "Синяя ветка"}, {"name": "Академия наук", "line": "Синяя ветка"},
        {"name": "Площадь Якуба Коласа", "line": "Синяя ветка"}, {"name": "Площадь Победы", "line": "Синяя ветка"},
        {"name": "Октябрьская", "line": "Синяя ветка"}, {"name": "Площадь Ленина", "line": "Синяя ветка"},
        {"name": "Институт культуры", "line": "Синяя ветка"}, {"name": "Грушевка", "line": "Синяя ветка"},
        {"name": "Михалово", "line": "Синяя ветка"}, {"name": "Петровщина", "line": "Синяя ветка"},
        {"name": "Малиновка", "line": "Синяя ветка"}
    ],
    "red": [
        {"name": "Каменная Горка", "line": "Красная ветка"}, {"name": "Кунцевщина", "line": "Красная ветка"},
        {"name": "Спортивная", "line": "Красная ветка"}, {"name": "Пушкинская", "line": "Красная ветка"},
        {"name": "Молодежная", "line": "Красная ветка"}, {"name": "Фрунзенская", "line": "Красная ветка"},
        {"name": "Немига", "line": "Красная ветка"}, {"name": "Купаловская", "line": "Красная ветка"},
        {"name": "Первомайская", "line": "Красная ветка"}, {"name": "Пролетарская", "line": "Красная ветка"},
        {"name": "Тракторный завод", "line": "Красная ветка"}, {"name": "Партизанская", "line": "Красная ветка"},
        {"name": "Автозаводская", "line": "Красная ветка"}, {"name": "Могилевская", "line": "Красная ветка"}
    ]
}

LINE_NAMES = {"green": "Зеленая ветка", "blue": "Синяя ветка", "red": "Красная ветка"}

def normalize_tg_link(raw: str) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    if val.startswith("@"):
        return f"https://t.me/{val[1:]}"
    if val.startswith("t.me/"):
        return f"https://{val}"
    if val.startswith("http://") or val.startswith("https://"):
        return val
    return f"https://t.me/{val}"

def extract_tg_chat_target(raw_link: str) -> str:
    val = (raw_link or "").strip()
    if not val:
        return ""
    if val.startswith("-100") or val.lstrip("-").isdigit():
        return val
    if val.startswith("@"):
        return val
    m = re.search(r"(?:https?://)?t\.me/([A-Za-z0-9_]{4,})", val)
    if m:
        slug = m.group(1)
        if not slug.startswith("+"):
            return f"@{slug}"
    return ""

def get_location_label(delivery_mode: str) -> str:
    return {"metro": "Станция метро", "districts": "Район города", "pickup": "Пункт выдачи", "free_address": "Адрес доставки"}.get(delivery_mode, "Локация")

def get_delivery_mode_title(delivery_mode: str) -> str:
    return {"metro": "Метро", "districts": "По районам", "pickup": "Пункт выдачи", "free_address": "Доставка по адресу"}.get(delivery_mode, delivery_mode or "Метро")

def format_location_value(station: str, delivery_mode: str) -> str:
    st = (station or "").strip()
    if not st:
        return ""
    if delivery_mode == "metro":
        return st if st.startswith("м.") else f"м. {st}"
    return st

def render_welcome_message(template_text: str, user_first_name: str, brand_name: str) -> str:
    tpl = (template_text or "").strip() or DEFAULT_WELCOME_TEXT
    return tpl.replace("{user}", html.escape(user_first_name or "друг")).replace("{brand}", html.escape(brand_name or "Monkey Vape"))

async def get_setting_raw(db, key: str, default: str = "") -> str:
    async with db.execute("SELECT value FROM shop_settings WHERE key = ?", (key,)) as cursor:
        row = await cursor.fetchone()
        if row and row[0] is not None:
            return row[0]
    return default

async def set_setting_raw(db, key: str, value: str):
    await db.execute("INSERT OR REPLACE INTO shop_settings (key, value) VALUES (?, ?)", (key, value))

async def get_setting_list(db, key: str, default_list=None) -> list:
    raw = await get_setting_raw(db, key, "")
    if not raw:
        return list(default_list) if default_list is not None else []
    try:
        return json.loads(raw)
    except Exception:
        return list(default_list) if default_list is not None else []

async def set_setting_list(db, key: str, values: list):
    await set_setting_raw(db, key, json.dumps(values, ensure_ascii=False))

def sanitize_string_list(raw_items: list | None) -> list[str]:
    clean: list[str] = []
    seen: set[str] = set()
    for item in (raw_items or []):
        name = item.get("name", "") if isinstance(item, dict) else str(item or "")
        name = name.strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            clean.append(name)
    return clean

def normalize_audio_track(raw_item: dict, idx: int = 0) -> dict | None:
    if not isinstance(raw_item, dict):
        return None
    url = normalize_public_asset_url(str(raw_item.get("url") or "").strip())
    if not url:
        return None
    tid = str(raw_item.get("id") or f"trk_{int(time.time() * 1000)}_{idx}").strip()
    title = str(raw_item.get("title") or "").strip() or f"Трек {idx + 1}"
    return {"id": tid, "title": title, "url": url}

def cleanup_orphaned_audio_files(keep_urls: list[str]):
    if not os.path.isdir(AUDIO_DIR):
        return
    keep_names: set[str] = set()
    for u in keep_urls:
        m = re.search(r"/api/music/([^?#\s]+)", u or "")
        if m:
            keep_names.add(os.path.basename(m.group(1)))
    for fname in os.listdir(AUDIO_DIR):
        if fname not in keep_names:
            fpath = os.path.join(AUDIO_DIR, fname)
            if os.path.isfile(fpath):
                try:
                    os.remove(fpath)
                except Exception:
                    pass

async def get_audio_library_state(db) -> dict:
    raw_tracks = await get_setting_raw(db, "audio_tracks", "")
    tracks: list[dict] = []
    if raw_tracks:
        try:
            parsed = json.loads(raw_tracks)
            if isinstance(parsed, list):
                for i, item in enumerate(parsed):
                    norm = normalize_audio_track(item, i)
                    if norm:
                        tracks.append(norm)
        except Exception:
            pass
    legacy_url = normalize_public_asset_url((await get_setting_raw(db, "music_url", "")).strip())
    legacy_title = (await get_setting_raw(db, "music_title", "Фоновый трек")).strip() or "Фоновый трек"
    if not tracks and legacy_url:
        tracks = [{"id": "trk_legacy_1", "title": legacy_title, "url": legacy_url}]
    loop_mode = (await get_setting_raw(db, "audio_loop_mode", "sequence")).strip()
    if loop_mode not in ("sequence", "single"):
        loop_mode = "sequence"
    active_id = (await get_setting_raw(db, "audio_active_track_id", "")).strip()
    active_track = next((t for t in tracks if t["id"] == active_id), None)
    if not active_track and tracks:
        active_track = tracks[0]
        active_id = active_track["id"]
    raw_def_vol = await get_setting_raw(db, "audio_default_volume", "")
    if raw_def_vol != "":
        try:
            default_vol_100 = max(0, min(100, int(round(float(raw_def_vol)))))
        except Exception:
            default_vol_100 = 35
    else:
        try:
            legacy_vol = max(0.0, min(1.0, float(await get_setting_raw(db, "music_volume", "0.35") or 0.35)))
            default_vol_100 = max(0, min(100, int(round(legacy_vol * 100))))
        except Exception:
            default_vol_100 = 35
    return {
        "audio_tracks": tracks,
        "audio_loop_mode": loop_mode,
        "audio_active_track_id": active_id,
        "audio_default_volume": default_vol_100,
        "music_url": active_track["url"] if active_track else legacy_url,
        "music_title": active_track["title"] if active_track else legacy_title,
        "music_volume": round(default_vol_100 / 100.0, 2)
    }

def normalize_banner_item(raw_item: dict, idx: int = 0) -> dict:
    valid_layouts = ("classic", "media_left", "hero_bg", "full_image", "editorial", "split", "centered", "badge_top", "vertical", "reverse", "spotlight")
    lay = str(raw_item.get("layout") or "classic").strip()
    if lay not in valid_layouts:
        lay = "classic"
    raw_action_mode = str(raw_item.get("action_mode") or "button").strip()
    action_mode = raw_action_mode if raw_action_mode in ("button", "image", "none") else "button"
    raw_img_size = str(raw_item.get("image_size") or "lg").strip()
    img_size = raw_img_size if raw_img_size in ("sm", "md", "lg", "xl") else "lg"
    raw_img = normalize_public_asset_url(str(raw_item.get("image_url") or "").strip())
    raw_badge = raw_item.get("badge_text")
    badge_text = "АКЦИЯ" if raw_badge is None else str(raw_badge).strip()
    return {
        "id": str(raw_item.get("id") or f"banner_{int(time.time() * 1000)}_{idx}").strip(),
        "title": str(raw_item.get("title") or "").strip(),
        "desc": str(raw_item.get("desc") or "").strip(),
        "style": str(raw_item.get("style") or "emerald").strip() or "emerald",
        "layout": lay,
        "badge_text": badge_text,
        "action_mode": action_mode,
        "image_size": img_size,
        "image_url": raw_img,
        "btn_text": str(raw_item.get("btn_text") or "").strip() or "Скопировать",
        "promo_code": str(raw_item.get("promo_code") or "").strip()
    }

async def get_banners_list(db) -> list[dict]:
    raw = await get_setting_raw(db, "banners", "")
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [normalize_banner_item(item, i) for i, item in enumerate(parsed) if isinstance(item, dict)]
        except Exception:
            pass
    legacy_title = await get_setting_raw(db, "banner_title", "СКИДКА НЕДЕЛИ -20%")
    legacy_desc = await get_setting_raw(db, "banner_desc", "Популярные товары и новинки уже в каталоге")
    legacy_badge = await get_setting_raw(db, "banner_badge", "-20%")
    return [normalize_banner_item({
        "id": "banner_default_1", "title": legacy_title, "desc": legacy_desc,
        "style": "emerald", "layout": "classic", "badge_text": "АКЦИЯ",
        "btn_text": "Скопировать", "promo_code": legacy_badge if legacy_badge and not legacy_badge.startswith("-") else "MONKEY3"
    }, 0)]

def normalize_top_notice_slide(raw_item: dict, idx: int = 0) -> dict:
    return {
        "id": str(raw_item.get("id") or f"tn_{int(time.time() * 1000)}_{idx}").strip(),
        "icon": str(raw_item.get("icon") if raw_item.get("icon") is not None else "🎁").strip(),
        "text": str(raw_item.get("text") or "").strip() or DEFAULT_TOP_NOTICE_TEXT,
        "style": str(raw_item.get("style") or "emerald").strip() or "emerald"
    }

async def get_top_notice_state(db) -> dict:
    enabled = (await get_setting_raw(db, "top_notice_enabled", "1")) == "1"
    try:
        interval = max(0, min(120, int(await get_setting_raw(db, "top_notice_interval", "4") or 4)))
    except Exception:
        interval = 4
    legacy_text = (await get_setting_raw(db, "top_notice_text", DEFAULT_TOP_NOTICE_TEXT)).strip() or DEFAULT_TOP_NOTICE_TEXT
    raw_slides = await get_setting_raw(db, "top_notice_slides", "")
    slides: list[dict] = []
    if raw_slides:
        try:
            parsed = json.loads(raw_slides)
            if isinstance(parsed, list):
                slides = [normalize_top_notice_slide(item, i) for i, item in enumerate(parsed) if isinstance(item, dict)]
        except Exception:
            pass
    if not slides:
        slides = [normalize_top_notice_slide({"id": "tn_default_1", "icon": "🎁", "text": legacy_text, "style": "emerald"}, 0)]
    return {"enabled": enabled, "text": slides[0]["text"], "interval": interval, "slides": slides}

def normalize_donate_wallet(raw_w: dict, idx: int = 0) -> dict | None:
    if not isinstance(raw_w, dict):
        return None
    coin = str(raw_w.get("coin") or "").strip() or f"CRYPTO #{idx + 1}"
    network = str(raw_w.get("network") or "").strip()
    address = str(raw_w.get("address") or "").strip()
    pay_url = str(raw_w.get("pay_url") or "").strip()
    if not address and not pay_url:
        return None
    return {
        "id": str(raw_w.get("id") or f"w_{int(time.time() * 1000)}_{idx}").strip(),
        "coin": coin,
        "network": network,
        "address": address,
        "pay_url": pay_url
    }

async def get_donate_config_state(db) -> dict:
    raw = await get_setting_raw(db, "donate_config", "")
    supp_default = (await get_setting_raw(db, "support_username", "@warat_24")).strip() or "@warat_24"
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                wallets_clean = []
                for i, w in enumerate(parsed.get("wallets") or []):
                    nw = normalize_donate_wallet(w, i)
                    if nw:
                        wallets_clean.append(nw)
                return {
                    "enabled": bool(parsed.get("enabled", True)),
                    "title": str(parsed.get("title") or "Поддержать проект").strip() or "Поддержать проект",
                    "subtitle": str(parsed.get("subtitle") or "Звёзды Telegram или криптовалюта на развитие магазина").strip(),
                    "stars_enabled": bool(parsed.get("stars_enabled", True)),
                    "stars_username": str(parsed.get("stars_username") or supp_default).strip(),
                    "stars_bot_invoice": bool(parsed.get("stars_bot_invoice", True)),
                    "wallets": wallets_clean
                }
        except Exception:
            pass
    return {
        "enabled": True,
        "title": "Поддержать проект",
        "subtitle": "Звёзды Telegram или криптовалюта на развитие магазина",
        "stars_enabled": True,
        "stars_username": supp_default,
        "stars_bot_invoice": True,
        "wallets": []
    }

async def get_delivery_settings_state(db) -> dict:
    primary_mode = await get_setting_raw(db, "delivery_mode", "metro")
    if primary_mode not in ALLOWED_DELIVERY_MODES:
        primary_mode = "metro"
    raw_enabled = await get_setting_raw(db, "enabled_delivery_modes", "")
    enabled_modes: list[str] = []
    if raw_enabled:
        try:
            parsed = json.loads(raw_enabled)
            if isinstance(parsed, list):
                for m in parsed:
                    ms = str(m or "").strip()
                    if ms in ALLOWED_DELIVERY_MODES and ms not in enabled_modes:
                        enabled_modes.append(ms)
        except Exception:
            pass
    if not enabled_modes:
        enabled_modes = [primary_mode]
    legacy_locs = await get_setting_list(db, "delivery_locations", DEFAULT_DELIVERY_LOCATIONS)
    raw_districts = await get_setting_raw(db, "district_locations", "")
    district_locs = sanitize_string_list(json.loads(raw_districts)) if raw_districts != "" else (list(legacy_locs) if primary_mode == "districts" else list(DEFAULT_DELIVERY_LOCATIONS))
    raw_pickups = await get_setting_raw(db, "pickup_locations", "")
    pickup_locs = sanitize_string_list(json.loads(raw_pickups)) if raw_pickups != "" else (list(legacy_locs) if primary_mode == "pickup" else list(DEFAULT_PICKUP_LOCATIONS))
    return {
        "delivery_mode": enabled_modes[0], "enabled_delivery_modes": enabled_modes,
        "district_locations": district_locs, "pickup_locations": pickup_locs, "delivery_locations": legacy_locs
    }

async def get_ui_theme_dict(db) -> dict:
    raw = await get_setting_raw(db, "ui_theme", "")
    theme = dict(DEFAULT_UI_THEME)
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                for k in DEFAULT_UI_THEME:
                    if k in parsed and str(parsed[k]).strip():
                        theme[k] = str(parsed[k]).strip()
        except Exception:
            pass
    return theme

async def get_shop_brand_name(db) -> str:
    p1 = (await get_setting_raw(db, "logo_part1", "MONKEY")).strip()
    p2 = (await get_setting_raw(db, "logo_part2", "VAPE")).strip()
    return f"{p1} {p2}".strip() or "Monkey Vape"

async def get_categories_list(db) -> list:
    raw = await get_setting_raw(db, "categories", "")
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, list) and len(data) > 0:
                return [{"id": str(c.get("id", "")), "name": str(c.get("name", ""))} for c in data if c.get("id") and c.get("name")]
        except Exception:
            pass
    return json.loads(json.dumps(DEFAULT_CATEGORIES, ensure_ascii=False))

async def get_metro_map(db) -> dict:
    raw = await get_setting_raw(db, "metro_stations", "")
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict) and "green" in data:
                return data
        except Exception:
            pass
    return json.loads(json.dumps(DEFAULT_METRO_STATIONS))

async def get_primary_owner_ids(db) -> list[int]:
    claimed = await get_setting_list(db, "claimed_primary_owners")
    combined = set(PRIMARY_OWNER_IDS)
    for x in claimed:
        try:
            uid = int(x)
            if uid > 0:
                combined.add(uid)
        except Exception:
            pass
    return list(combined)

async def get_all_owner_ids(db) -> list[int]:
    extra = await get_setting_list(db, "extra_owners")
    combined = set(await get_primary_owner_ids(db))
    for x in extra:
        try:
            uid = int(x)
            if uid > 0:
                combined.add(uid)
        except Exception:
            pass
    return list(combined)

def normalize_hhmm(raw: str, fallback: str) -> str:
    m = re.match(r"^(\d{1,2}):(\d{2})$", (raw or "").strip())
    if not m:
        return fallback
    hh, mm = int(m.group(1)), int(m.group(2))
    return f"{hh:02d}:{mm:02d}" if (0 <= hh <= 23 and 0 <= mm <= 59) else fallback

def hhmm_to_minutes(hhmm: str, default_mins: int) -> int:
    m = re.match(r"^(\d{1,2}):(\d{2})$", (hhmm or "").strip())
    if not m:
        return default_mins
    hh, mm = int(m.group(1)), int(m.group(2))
    return (hh * 60 + mm) if (0 <= hh <= 23 and 0 <= mm <= 59) else default_mins

def is_within_schedule(now_dt: datetime, open_time_str: str, close_time_str: str) -> bool:
    open_mins = hhmm_to_minutes(open_time_str, 10 * 60)
    close_mins = hhmm_to_minutes(close_time_str, 22 * 60)
    now_mins = now_dt.hour * 60 + now_dt.minute
    if open_mins == close_mins:
        return True
    if open_mins < close_mins:
        return open_mins <= now_mins < close_mins
    return now_mins >= open_mins or now_mins < close_mins

async def get_all_courier_ids(db) -> list[int]:
    extra = await get_setting_list(db, "extra_couriers")
    removed_list = {int(x) for x in await get_setting_list(db, "removed_default_couriers") if str(x).isdigit()}
    owners = await get_all_owner_ids(db)
    base_defaults = [cid for cid in DEFAULT_COURIER_IDS if cid not in removed_list]
    combined = set(base_defaults + owners)
    for x in extra:
        try:
            cid_int = int(x)
            if cid_int not in removed_list:
                combined.add(cid_int)
        except Exception:
            pass
    return list(combined)

async def check_is_owner(db, uid: int) -> bool:
    return int(uid) in await get_all_owner_ids(db)

async def check_is_courier(db, uid: int) -> bool:
    return int(uid) in await get_all_courier_ids(db)

async def get_courier_anon_ids(db) -> list[int]:
    raw_map = await get_setting_raw(db, "courier_anon_map", "{}")
    try:
        anon_map = json.loads(raw_map) if raw_map else {}
    except Exception:
        anon_map = {}
    if not isinstance(anon_map, dict):
        return []
    res = []
    for k, v in anon_map.items():
        if v and str(k).isdigit():
            res.append(int(k))
    return res

async def resolve_courier_public_label(db, courier_id: int, real_name: str) -> str:
    cid_int = int(courier_id or 0)
    if cid_int <= 0:
        return real_name or ""
    if (await get_setting_raw(db, "courier_anonymity_enabled", "0")) == "1":
        anon_ids = await get_courier_anon_ids(db)
        if cid_int in anon_ids:
            return "🎭 Анонимный курьер"
    return real_name or f"Курьер {cid_int}" 

def sign_webapp_uid(uid: int) -> str:
    if not TOKEN or TOKEN == FALLBACK_TOKEN or int(uid or 0) <= 0:
        return ""
    return hmac.new(TOKEN.encode("utf-8"), f"webapp_uid:{int(uid)}".encode("utf-8"), hashlib.sha256).hexdigest()[:24]

def verify_webapp_uid_sig(uid: int, sig: str) -> bool:
    if not sig or int(uid or 0) <= 0:
        return False
    expected = sign_webapp_uid(int(uid))
    return bool(expected) and hmac.compare_digest(expected, sig.strip())

def build_personal_url(uid: int, uname: str = "User", is_owner: bool = False, is_courier: bool = False) -> str:
    role = "client"
    if uid in PRIMARY_OWNER_IDS or is_owner:
        role = "owner"
    elif is_courier:
        role = "courier"
    api_base = (PUBLIC_TUNNEL_URL or DEFAULT_API_URL).strip().rstrip("/")
    if is_legacy_tunnel_url(api_base):
        api_base = DEFAULT_API_URL
    sig = sign_webapp_uid(uid)
    sig_part = f"&sig={sig}" if sig else ""
    return f"{WEBAPP_URL}?uid={uid}&uname={quote(uname)}&role={role}&api={quote(api_base)}&v={WEBAPP_CACHE_VER}{sig_part}"

def parse_product_options(raw_json: str, category: str) -> list:
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, list) and len(parsed) > 0:
                res = []
                for x in parsed:
                    if not isinstance(x, dict) or not x.get("name"):
                        continue
                    raw_sq = x.get("stock_qty", -1)
                    try:
                        sq = int(raw_sq) if raw_sq is not None and str(raw_sq).strip() != "" else -1
                    except Exception:
                        sq = -1
                    if sq < 0:
                        sq = -1
                    avail = bool(x.get("available", True)) and (sq < 0 or sq > 0)
                    show_sq = bool(x.get("show_stock", False))
                    res.append({"name": str(x.get("name", "")), "available": avail, "stock_qty": sq, "show_stock": show_sq})
                if res:
                    return res
        except Exception:
            pass
    return [{"name": o, "available": True, "stock_qty": -1, "show_stock": False} for o in DEFAULT_OPTIONS_BY_CAT.get(category, ["Стандарт"])]

def parse_product_categories(raw_json: str, primary_cat: str) -> list[str]:
    res: list[str] = []
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, list):
                for item in parsed:
                    cid = str(item or "").strip()
                    if cid and cid not in res:
                        res.append(cid)
        except Exception:
            pass
    p_clean = (primary_cat or "").strip()
    if p_clean and p_clean not in res:
        res.insert(0, p_clean)
    return res

async def notify_stock_subscribers(db, product_id: int, product_title: str, available_options: list[str] = None, all_restocked: bool = False):
    brand_name = await get_shop_brand_name(db)
    async with db.execute("SELECT id, user_id, option_name FROM stock_notifications WHERE product_id = ?", (product_id,)) as cur:
        rows = await cur.fetchall()
    to_delete = []
    for sub_id, uid, opt_name in rows:
        should_notify = (all_restocked and not opt_name) or (opt_name and available_options and opt_name in available_options) or (all_restocked and opt_name and (not available_options or opt_name in available_options))
        if should_notify:
            to_delete.append(sub_id)
            opt_part = f" • {html.escape(opt_name)}" if opt_name else ""
            try:
                await bot.send_message(uid, f"🔔 <b>Пополнение на витрине {html.escape(brand_name)}!</b>\n\n✨ <b>{html.escape(product_title)}{opt_part}</b> снова в наличии.", parse_mode="HTML")
            except Exception:
                pass
    for sub_id in to_delete:
        await db.execute("DELETE FROM stock_notifications WHERE id = ?", (sub_id,))

async def init_db():
    try:
        with open(TUNNEL_FILE, "w", encoding="utf-8") as f:
            f.write(PUBLIC_TUNNEL_URL)
    except Exception:
        pass
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
    except Exception:
        pass
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("PRAGMA journal_mode=WAL;")
        await db.execute("PRAGMA synchronous=NORMAL;")
        await db.execute("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, user_name TEXT DEFAULT '', joined_at TEXT DEFAULT '')")
        await db.execute("CREATE TABLE IF NOT EXISTS broadcasts (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, text TEXT, sent INTEGER DEFAULT 0, failed INTEGER DEFAULT 0, total INTEGER DEFAULT 0)")
        await db.execute("CREATE TABLE IF NOT EXISTS stock_notifications (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, product_id INTEGER, option_name TEXT DEFAULT '')")
        await db.execute("CREATE TABLE IF NOT EXISTS reviews (id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT, user_id INTEGER, user_name TEXT DEFAULT '', stars INTEGER DEFAULT 5, comment TEXT DEFAULT '', items_summary TEXT DEFAULT '', created_at TEXT DEFAULT '')")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS user_coupons (
                id TEXT PRIMARY KEY, user_id INTEGER, title TEXT, description TEXT DEFAULT '',
                reward_category TEXT DEFAULT 'all', selected_product_id INTEGER DEFAULT 0,
                selected_product_title TEXT DEFAULT '', selected_option TEXT DEFAULT '',
                status TEXT DEFAULT 'available', order_id TEXT DEFAULT '', created_at TEXT DEFAULT ''
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS user_progress (
                user_id INTEGER PRIMARY KEY, current_spent REAL DEFAULT 0.0, stage_index INTEGER DEFAULT 0
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, category TEXT, price REAL, old_price REAL DEFAULT 0,
                tag TEXT DEFAULT '', icon TEXT DEFAULT '🧪', available INTEGER DEFAULT 1, image_url TEXT DEFAULT '',
                has_discount INTEGER DEFAULT 0, low_stock INTEGER DEFAULT 0, options_json TEXT DEFAULT ''
            )
        """)
        for col_sql in [
            "ALTER TABLE products ADD COLUMN old_price REAL DEFAULT 0",
            "ALTER TABLE products ADD COLUMN image_url TEXT DEFAULT ''",
            "ALTER TABLE products ADD COLUMN has_discount INTEGER DEFAULT 0",
            "ALTER TABLE products ADD COLUMN low_stock INTEGER DEFAULT 0",
            "ALTER TABLE products ADD COLUMN options_json TEXT DEFAULT ''",
            "ALTER TABLE products ADD COLUMN categories_json TEXT DEFAULT ''",
            "ALTER TABLE products ADD COLUMN stock_qty INTEGER DEFAULT -1",
            "ALTER TABLE products ADD COLUMN low_stock_threshold INTEGER DEFAULT 0",
            "ALTER TABLE products ADD COLUMN promo_only INTEGER DEFAULT 0"
        ]:
            try:
                await db.execute(col_sql)
            except Exception:
                pass
        async with db.execute("SELECT COUNT(*) FROM products") as cur:
            row = await cur.fetchone()
            if row and row[0] == 0:
                await db.executemany(
                    "INSERT INTO products (id, title, category, price, old_price, tag, icon, available, image_url, has_discount, low_stock, options_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    INITIAL_PRODUCTS
                )
        await db.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id TEXT PRIMARY KEY, user_id INTEGER, user_name TEXT, station TEXT, time TEXT, total REAL, items TEXT,
                status TEXT DEFAULT 'active', time_changed INTEGER DEFAULT 0, hidden_by_courier INTEGER DEFAULT 0,
                promo_code TEXT DEFAULT '', discount REAL DEFAULT 0, delivery_fee REAL DEFAULT 0, created_at TEXT DEFAULT '',
                cancelled_by TEXT DEFAULT '', claimed_by_id INTEGER DEFAULT 0, claimed_by_name TEXT DEFAULT '', delivery_mode TEXT DEFAULT ''
            )
        """)
        for col_sql in [
            "ALTER TABLE orders ADD COLUMN hidden_by_courier INTEGER DEFAULT 0",
            "ALTER TABLE orders ADD COLUMN promo_code TEXT DEFAULT ''",
            "ALTER TABLE orders ADD COLUMN discount REAL DEFAULT 0",
            "ALTER TABLE orders ADD COLUMN delivery_fee REAL DEFAULT 0",
            "ALTER TABLE orders ADD COLUMN created_at TEXT DEFAULT ''",
            "ALTER TABLE orders ADD COLUMN cancelled_by TEXT DEFAULT ''",
            "ALTER TABLE orders ADD COLUMN claimed_by_id INTEGER DEFAULT 0",
            "ALTER TABLE orders ADD COLUMN claimed_by_name TEXT DEFAULT ''",
            "ALTER TABLE orders ADD COLUMN delivery_mode TEXT DEFAULT ''"
        ]:
            try:
                await db.execute(col_sql)
            except Exception:
                pass
        await db.execute("INSERT OR IGNORE INTO users (user_id, user_name, joined_at) SELECT DISTINCT user_id, user_name, '' FROM orders WHERE user_id > 0")
        await db.execute("CREATE TABLE IF NOT EXISTS shop_settings (key TEXT PRIMARY KEY, value TEXT)")

        async with db.execute("SELECT id, image_url FROM products WHERE image_url LIKE 'http%'") as pcur:
            for pid, old_img in await pcur.fetchall():
                if is_legacy_tunnel_url(old_img):
                    await db.execute("UPDATE products SET image_url = ? WHERE id = ?", (normalize_public_asset_url(old_img), pid))

        default_shop_settings = [
            ("currency", "р."), ("delivery_mode", "metro"),
            ("enabled_delivery_modes", json.dumps(["metro"], ensure_ascii=False)),
            ("delivery_locations", json.dumps(DEFAULT_DELIVERY_LOCATIONS, ensure_ascii=False)),
            ("district_locations", json.dumps(DEFAULT_DELIVERY_LOCATIONS, ensure_ascii=False)),
            ("pickup_locations", json.dumps(DEFAULT_PICKUP_LOCATIONS, ensure_ascii=False)),
            ("splash_emoji", "🐵"), ("splash_image", ""), ("welcome_text", DEFAULT_WELCOME_TEXT),
            ("min_order_amount", "0"), ("delivery_fee", "0"), ("free_delivery_threshold", "0"),
            ("auto_schedule_enabled", "0"), ("open_time", "10:00"), ("close_time", "22:00"),
            ("logo_image", ""), ("logo_display_mode", "both"), ("splash_title_1", ""), ("splash_title_2", ""), ("splash_style", "energy"),
            ("courier_anonymity_enabled", "0"), ("courier_anon_map", "{}"),
            ("music_enabled", "0"), ("music_paused", "0"), ("music_url", ""), ("music_title", "Фоновый трек"),
            ("music_volume", "0.35"), ("audio_tracks", "[]"), ("audio_loop_mode", "sequence"),
            ("audio_active_track_id", ""), ("audio_default_volume", "35"),
            ("top_notice_enabled", "1"), ("top_notice_text", DEFAULT_TOP_NOTICE_TEXT),
            ("top_notice_interval", "4"), ("top_notice_slides", json.dumps(DEFAULT_TOP_NOTICE_SLIDES, ensure_ascii=False)),
            ("banner_interval", "5"), ("saved_ui_themes", "[]"),
            ("age_check_enabled", "1"), ("age_min_years", "18"), ("age_modal_bg", "#131b14"), ("age_modal_opacity", "95"),
            ("welcome_overlay_enabled", "1"), ("welcome_overlay_text", "Вас приветствует Monkey Shop"), ("welcome_overlay_bg", "#0b0f0c"), ("welcome_overlay_opacity", "40"),
            ("smart_bar_enabled", "1"), ("smart_bar_target", "100"), ("smart_bar_reward", "Бесплатная жижа"),
            ("smart_bar_stages", json.dumps([{"id": "st_1", "target": 100.0, "reward_title": "Бесплатная жижа", "reward_category": "liquid"}], ensure_ascii=False)),
            ("store_promos", "[]"),
            ("donate_config", json.dumps({
                "enabled": True,
                "title": "Поддержать проект",
                "subtitle": "Звёзды Telegram или криптовалюта на развитие магазина",
                "stars_enabled": True,
                "stars_username": "@warat_24",
                "stars_bot_invoice": True,
                "wallets": []
            }, ensure_ascii=False))
        ]
        for s_key, s_val in default_shop_settings:
            await db.execute("INSERT OR IGNORE INTO shop_settings (key, value) VALUES (?, ?)", (s_key, s_val))

        await db.execute("CREATE TABLE IF NOT EXISTS promocodes (code TEXT PRIMARY KEY, discount REAL, discount_type TEXT DEFAULT 'rub', max_uses INTEGER DEFAULT 0, used_count INTEGER DEFAULT 0)")
        async with db.execute("SELECT COUNT(*) FROM promocodes") as cur:
            row = await cur.fetchone()
            if row and row[0] == 0:
                await db.execute("INSERT INTO promocodes (code, discount, discount_type, max_uses, used_count) VALUES (?, ?, 'rub', 0, 0)", ("MONKEY3", 3.0))
        try:
            os.makedirs(AUDIO_DIR, exist_ok=True)
            os.makedirs(IMAGES_DIR, exist_ok=True)
        except Exception:
            pass
        await db.commit()

async def apply_auto_schedule_tick():
    notify_uids: list[int] = []
    brand_name = "Monkey Vape"
    async with aiosqlite.connect(DB_FILE) as db:
        if (await get_setting_raw(db, "auto_schedule_enabled", "0")) != "1":
            return
        open_t = normalize_hhmm(await get_setting_raw(db, "open_time", "10:00"), "10:00")
        close_t = normalize_hhmm(await get_setting_raw(db, "close_time", "22:00"), "22:00")
        should_be_open = is_within_schedule(datetime.now(), open_t, close_t)
        currently_open = (await get_setting_raw(db, "shop_open", "1")) == "1"
        if should_be_open and not currently_open:
            await set_setting_raw(db, "shop_open", "1")
            brand_name = await get_shop_brand_name(db)
            notify_uids = [int(x) for x in await get_setting_list(db, "shop_open_subscribers")]
            if notify_uids:
                await set_setting_list(db, "shop_open_subscribers", [])
            await db.commit()
    for uid in notify_uids:
        try:
            await bot.send_message(uid, f"🟢 <b>Магазин {html.escape(brand_name)} открылся по расписанию!</b>", parse_mode="HTML")
            await asyncio.sleep(0.05)
        except Exception:
            pass

LAST_AUTO_BACKUP_DATE = ""
LAST_LICENSE_CHECK_TS = 0.0

def verify_product_license_sync() -> bool:
    if not LICENSE_SERVER_URL:
        return True
    if not LICENSE_KEY:
        raise RuntimeError("LICENSE_KEY не задан в .env — запуск остановлен.")
    token_hash = hashlib.sha256((TOKEN or "").encode("utf-8")).hexdigest()[:32]
    payload = json.dumps({
        "license_key": LICENSE_KEY,
        "bot_hash": token_hash,
        "api_url": PUBLIC_TUNNEL_URL,
        "ts": int(time.time())
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{LICENSE_SERVER_URL}/api/verify_license",
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "MonkeyShopGuard/1.0"},
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        data = json.loads(resp.read().decode("utf-8") or "{}")
        if not data.get("valid"):
            raise RuntimeError(data.get("reason") or "Лицензия недействительна или заблокирована.")
    return True

def perform_daily_local_backup():
    global LAST_AUTO_BACKUP_DATE
    today_key = datetime.now().strftime("%Y-%m-%d")
    if LAST_AUTO_BACKUP_DATE == today_key or not os.path.exists(DB_FILE):
        return
    os.makedirs(BACKUP_DIR, exist_ok=True)
    dst = os.path.join(BACKUP_DIR, f"database_{today_key}.db")
    shutil.copy2(DB_FILE, dst)
    LAST_AUTO_BACKUP_DATE = today_key
    files = sorted([f for f in os.listdir(BACKUP_DIR) if f.startswith("database_") and f.endswith(".db")])
    while len(files) > 7:
        oldest = files.pop(0)
        try:
            os.remove(os.path.join(BACKUP_DIR, oldest))
        except Exception:
            pass

async def auto_schedule_worker():
    global LAST_LICENSE_CHECK_TS
    while True:
        try:
            await apply_auto_schedule_tick()
            await asyncio.to_thread(perform_daily_local_backup)
            if LICENSE_SERVER_URL and (time.time() - LAST_LICENSE_CHECK_TS) >= 43200:
                await asyncio.to_thread(verify_product_license_sync)
                LAST_LICENSE_CHECK_TS = time.time()
        except RuntimeError as lic_err:
            print(f"[LICENSE GUARD] {lic_err}")
            os._exit(1)
        except Exception:
            pass
        await asyncio.sleep(60)

@asynccontextmanager
async def lifespan(app: FastAPI):
    global BOT_USERNAME, LAST_LICENSE_CHECK_TS
    if LICENSE_SERVER_URL:
        await asyncio.to_thread(verify_product_license_sync)
        LAST_LICENSE_CHECK_TS = time.time()
    await init_db()
    try:
        me = await bot.get_me()
        if me and me.username:
            BOT_USERNAME = me.username.strip()
    except Exception:
        pass
    try:
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text="Магазин", web_app=WebAppInfo(url=f"{WEBAPP_URL}?api={quote(PUBLIC_TUNNEL_URL)}&v={WEBAPP_CACHE_VER}"))
        )
    except Exception:
        pass
    sched_task = asyncio.create_task(auto_schedule_worker())
    try:
        yield
    finally:
        sched_task.cancel()

bot = Bot(token=TOKEN)
dp = Dispatcher()

def verify_telegram_init_data(init_data: str, max_age_sec: int = 86400 * 3) -> tuple[int, str]:
    raw = (init_data or "").strip()
    if not raw or not TOKEN or TOKEN == FALLBACK_TOKEN:
        return 0, ""
    try:
        parsed = parse_qs(raw, keep_blank_values=True)
        received_hash = (parsed.get("hash") or [""])[0]
        if not received_hash:
            return 0, ""
        auth_date = int((parsed.get("auth_date") or ["0"])[0])
        if auth_date <= 0 or (time.time() - auth_date) > max_age_sec:
            return 0, ""
        data_check_lines = [f"{k}={parsed[k][0]}" for k in sorted(parsed.keys()) if k != "hash"]
        secret_key = hmac.new(b"WebAppData", TOKEN.encode("utf-8"), hashlib.sha256).digest()
        calculated_hash = hmac.new(secret_key, "\n".join(data_check_lines).encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated_hash, received_hash):
            return 0, ""
        user_json_str = (parsed.get("user") or [""])[0]
        if user_json_str:
            uobj = json.loads(user_json_str)
            uid = int(uobj.get("id") or 0)
            uname = f"@{uobj['username']}" if uobj.get("username") else str(uobj.get("first_name") or "")
            return uid, uname
    except Exception:
        pass
    return 0, ""

def resolve_request_telegram_user(request: Request, fallback_uid: int = 0, fallback_uname: str = "") -> tuple[int, str]:
    v_uid, v_uname = verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if v_uid > 0:
        return v_uid, v_uname
    hdr_uid_raw = (request.headers.get("X-Telegram-User-Id") or "").strip()
    hdr_uname = unquote((request.headers.get("X-Telegram-User-Name") or "").strip())
    hdr_sig = (request.headers.get("X-Telegram-Url-Sig") or "").strip()
    cand_uid = int(hdr_uid_raw) if hdr_uid_raw.isdigit() else 0
    if cand_uid <= 0 and int(fallback_uid or 0) > 0:
        cand_uid = int(fallback_uid)
    # Require cryptographic HMAC URL signature when Telegram Desktop leaves initData empty
    if cand_uid > 0 and hdr_sig and verify_webapp_uid_sig(cand_uid, hdr_sig):
        return cand_uid, (hdr_uname or (fallback_uname or "").strip())
    return 0, ""

async def require_verified_owner(db, request: Request, claimed_uid: int = 0) -> int:
    v_uid, _ = resolve_request_telegram_user(request, claimed_uid)
    if v_uid <= 0:
        raise HTTPException(status_code=401, detail="Требуется вход через Telegram Mini App")
    if claimed_uid and int(claimed_uid) != v_uid:
        raise HTTPException(status_code=403, detail="Несоответствие Telegram ID")
    if not await check_is_owner(db, v_uid):
        raise HTTPException(status_code=403, detail="Доступ только для владельца")
    return v_uid

async def require_verified_courier(db, request: Request, claimed_uid: int = 0) -> int:
    v_uid, _ = resolve_request_telegram_user(request, claimed_uid)
    if v_uid <= 0:
        raise HTTPException(status_code=401, detail="Требуется вход через Telegram Mini App")
    if claimed_uid and int(claimed_uid) != v_uid:
        raise HTTPException(status_code=403, detail="Несоответствие Telegram ID")
    if not await check_is_courier(db, v_uid):
        raise HTTPException(status_code=403, detail="Доступ только для курьера или владельца")
    return v_uid

async def send_tg_dm(chat_id: int, text: str, reply_markup=None) -> bool:
    try:
        cid = int(chat_id or 0)
    except Exception:
        cid = 0
    if cid <= 0:
        return False
    try:
        await bot.send_message(chat_id=cid, text=text, parse_mode="HTML", reply_markup=reply_markup)
        return True
    except Exception:
        pass
    if reply_markup is not None:
        try:
            await bot.send_message(chat_id=cid, text=text, parse_mode="HTML")
            return True
        except Exception:
            pass
    try:
        async with Bot(token=TOKEN) as temp_bot:
            try:
                await temp_bot.send_message(chat_id=cid, text=text, parse_mode="HTML", reply_markup=reply_markup)
            except Exception:
                await temp_bot.send_message(chat_id=cid, text=text, parse_mode="HTML")
        return True
    except Exception:
        return False

app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(CORSMiddleware, allow_origins=list(ALLOWED_ORIGINS), allow_credentials=True, allow_methods=["GET", "POST", "OPTIONS"], allow_headers=["*"])

RATE_LIMIT_GENERAL: dict[str, list[float]] = defaultdict(list)
RATE_LIMIT_SENSITIVE: dict[str, list[float]] = defaultdict(list)
RATE_LIMIT_MEDIA: dict[str, list[float]] = defaultdict(list)
SENSITIVE_PATHS = {"/api/create_order", "/api/admin/upload_image", "/api/admin/upload_music", "/api/admin/broadcast", "/api/admin/send_backup"}
MEDIA_PREFIXES = ("/api/user_avatar/", "/api/tg_photo/", "/api/tg_audio/")

def _get_client_ip(request: Request) -> str:
    cf_ip = request.headers.get("CF-Connecting-IP", "").strip()
    if cf_ip:
        return cf_ip
    xff = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
    return xff or (request.client.host if request.client else "unknown")

@app.middleware("http")
async def security_and_rate_limit_middleware(request: Request, call_next):
    origin = (request.headers.get("origin") or "").strip()
    allow_origin = origin if origin in ALLOWED_ORIGINS else "https://monkeyvape-shop.github.io"
    if request.method == "OPTIONS":
        r = Response(status_code=200)
        r.headers["Access-Control-Allow-Origin"] = allow_origin
        r.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        r.headers["Access-Control-Allow-Headers"] = "*"
        r.headers["Access-Control-Allow-Private-Network"] = "true"
        return r
    now_ts = time.time()
    client_ip = _get_client_ip(request)
    path = request.url.path
    if path.startswith("/api/"):
        gen_hits = [t for t in RATE_LIMIT_GENERAL[client_ip] if now_ts - t < 60.0]
        if len(gen_hits) >= 150:
            return JSONResponse(status_code=429, content={"detail": "Слишком много запросов. Попробуйте через минуту."})
        gen_hits.append(now_ts)
        RATE_LIMIT_GENERAL[client_ip] = gen_hits
        if path.startswith(MEDIA_PREFIXES):
            med_hits = [t for t in RATE_LIMIT_MEDIA[client_ip] if now_ts - t < 60.0]
            if len(med_hits) >= 45:
                return JSONResponse(status_code=429, content={"detail": "Слишком много запросов к медиафайлам."})
            med_hits.append(now_ts)
            RATE_LIMIT_MEDIA[client_ip] = med_hits
        if path in SENSITIVE_PATHS:
            sens_hits = [t for t in RATE_LIMIT_SENSITIVE[client_ip] if now_ts - t < 60.0]
            if len(sens_hits) >= 15:
                return JSONResponse(status_code=429, content={"detail": "Превышен лимит запросов. Подождите минуту."})
            sens_hits.append(now_ts)
            RATE_LIMIT_SENSITIVE[client_ip] = sens_hits
    try:
        response = await call_next(request)
    except RuntimeError as exc:
        if "No response returned" in str(exc):
            return Response(status_code=204)
        raise
    except Exception as exc:
        err_resp = JSONResponse(status_code=500, content={"detail": f"Внутренняя ошибка сервера: {exc}"})
        err_resp.headers["Access-Control-Allow-Origin"] = allow_origin
        err_resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        err_resp.headers["Access-Control-Allow-Headers"] = "*"
        err_resp.headers["Access-Control-Allow-Private-Network"] = "true"
        return err_resp
    response.headers["Access-Control-Allow-Origin"] = allow_origin
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "*"
    response.headers["Access-Control-Allow-Private-Network"] = "true"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response

class OrderSchema(BaseModel):
    id: str
    user_id: int
    user_name: str
    items: list
    total: float
    station: str
    time: str
    delivery_mode: str = ""
    status: str = "active"
    promo_code: str = ""
    discount: float = 0.0
    delivery_fee: float = 0.0
    created_at: str = ""
    cancelled_by: str = ""

class StatusUpdateSchema(BaseModel):
    order_id: str
    status: str
    cancelled_by: str = ""
    courier_id: int = 0
    courier_name: str = ""

class CourierClaimSchema(BaseModel):
    order_id: str
    courier_id: int
    courier_name: str

class CourierArrivedSchema(BaseModel):
    order_id: str
    courier_id: int = 0
    courier_name: str = ""

class TopNoticePayload(BaseModel):
    enabled: bool = True
    text: str = DEFAULT_TOP_NOTICE_TEXT
    interval: int | None = None
    slides: list | None = None

class CourierBannerSchema(BaseModel):
    user_id: int
    enabled: bool = True
    title: str = ""
    desc: str = ""
    badge: str = ""
    layout: str = "classic"
    badge_text: str = "АКЦИЯ"
    banner_interval: int | None = None
    interval: int | None = None
    banners: list | None = None
    top_notice: TopNoticePayload | dict | None = None
    top_notice_enabled: bool | None = None
    top_notice_text: str | None = None

class AdminTopNoticeSchema(BaseModel):
    user_id: int
    enabled: bool = True
    text: str = DEFAULT_TOP_NOTICE_TEXT
    interval: int | None = None
    slides: list | None = None

class AdminBrandingSchema(BaseModel):
    user_id: int
    logo_part1: str = ""
    logo_part2: str = ""
    logo_image: str | None = None
    logo_display_mode: str | None = None
    splash_title_1: str | None = None
    splash_title_2: str | None = None
    splash_emoji: str = ""
    splash_image: str | None = None
    splash_style: str | None = None
    welcome_text: str = ""

class CouponActivateSchema(BaseModel):
    user_id: int
    coupon_id: str
    product_id: int
    option_name: str = ""

class CouponDeactivateSchema(BaseModel):
    user_id: int
    coupon_id: str

class AdminIssueCouponSchema(BaseModel):
    user_id: int
    target_user_id: int
    title: str
    description: str = ""
    reward_category: str = "all"

class AdminDeleteCouponSchema(BaseModel):
    user_id: int
    coupon_id: str

class AdminStorePromosSchema(BaseModel):
    user_id: int
    store_promos: list = []

class AdminCourierAnonymitySchema(BaseModel):
    user_id: int
    enabled: bool = False

class CourierToggleAnonymitySchema(BaseModel):
    courier_id: int
    anonymous: bool | None = None

class AdminMusicSchema(BaseModel):
    user_id: int
    music_enabled: bool = False
    music_paused: bool = False
    music_url: str = ""
    music_title: str = "Фоновый трек"
    music_volume: float = 0.35

class AdminAudioSchema(BaseModel):
    user_id: int
    audio_tracks: list | None = None
    audio_loop_mode: str | None = None
    audio_active_track_id: str | None = None
    audio_default_volume: int | float | None = None
    music_enabled: bool | None = None
    music_paused: bool | None = None

class AdminMusicUploadSchema(BaseModel):
    user_id: int
    filename: str = "track.mp3"
    data_base64: str = ""
    music_title: str = ""
    music_enabled: bool = True
    music_volume: float | None = None

class AdminImageUploadSchema(BaseModel):
    user_id: int
    filename: str = "product.jpg"
    data_base64: str = ""

class AdminLocalizationSchema(BaseModel):
    user_id: int
    currency: str = "р."
    delivery_mode: str = "metro"
    enabled_delivery_modes: list | None = None
    delivery_locations: list = []
    district_locations: list | None = None
    pickup_locations: list | None = None
    splash_emoji: str = "🐵"
    splash_image: str | None = None
    welcome_text: str = ""
    min_order_amount: float | None = None
    delivery_fee: float | None = None
    free_delivery_threshold: float | None = None

class AdminDeliveryPricingSchema(BaseModel):
    user_id: int
    min_order_amount: float = 0.0
    delivery_fee: float = 0.0
    free_delivery_threshold: float = 0.0
    smart_bar_enabled: bool | None = None
    smart_bar_target: float | None = None
    smart_bar_reward: str | None = None

class AdminSmartBarSchema(BaseModel):
    user_id: int
    enabled: bool = True
    target: float = 0.0
    reward: str = "Бесплатная жижа"
    stages: list | None = None

class AdminUiThemeSchema(BaseModel):
    user_id: int
    theme: dict = {}
    reset: bool = False

class AdminSavedUiThemesSchema(BaseModel):
    user_id: int
    action: str = "save"
    id: str = ""
    name: str = ""
    theme: dict = {}

class AdminAgeSettingsSchema(BaseModel):
    user_id: int
    enabled: bool = True
    min_years: int = 18
    bg_color: str = "#131b14"
    opacity: int = 95

class AdminWelcomeOverlaySchema(BaseModel):
    user_id: int
    enabled: bool = True
    text: str = "Вас приветствует Monkey Shop"
    bg_color: str = "#0b0f0c"
    opacity: int = 40

class AdminChannelsSchema(BaseModel):
    user_id: int
    news_channel_url: str = ""
    reviews_channel_url: str = ""
    support_username: str = "@warat_24"
    channel_check_enabled: bool | None = None
    required_channel: str | None = None

class AdminChannelCheckSchema(BaseModel):
    user_id: int
    channel_check_enabled: bool = False
    required_channel: str = ""

class AdminDonateConfigSchema(BaseModel):
    user_id: int
    enabled: bool = True
    title: str = "Поддержать проект"
    subtitle: str = "Звёзды Telegram или криптовалюта на развитие магазина"
    stars_enabled: bool = True
    stars_username: str = "@warat_24"
    stars_bot_invoice: bool = True
    wallets: list = []

class DonateStarsInvoiceSchema(BaseModel):
    user_id: int = 0
    amount: int = 50

class AdminCategoryManageSchema(BaseModel):
    user_id: int
    action: str
    id: str = ""
    name: str = ""

class TimeUpdateSchema(BaseModel):
    order_id: str
    time: str

class DeleteOrderSchema(BaseModel):
    order_id: str

class StockNotifySchema(BaseModel):
    user_id: int
    product_id: int
    option_name: str = ""

class ShopOpenNotifySchema(BaseModel):
    user_id: int

class AdminStationToggleSchema(BaseModel):
    user_id: int
    station: str

class AdminTimeToggleSchema(BaseModel):
    user_id: int
    time: str

class AdminMetroManageSchema(BaseModel):
    user_id: int
    line: str
    station: str
    action: str

class AdminTimeManageSchema(BaseModel):
    user_id: int
    time: str
    action: str

class AdminAppearanceSchema(BaseModel):
    user_id: int
    season_effect: str = "none"
    hit_color: str = "#ffcc00"

class AdminPromoSaveSchema(BaseModel):
    user_id: int
    code: str
    discount: float
    discount_type: str = "rub"
    max_uses: int = 0

class AdminPromoDeleteSchema(BaseModel):
    user_id: int
    code: str

class AdminBroadcastSchema(BaseModel):
    user_id: int
    text: str

class AdminShopStatusSchema(BaseModel):
    user_id: int
    is_open: bool
    closed_message: str = ""

class AdminProductSaveSchema(BaseModel):
    user_id: int
    id: int = 0
    title: str
    category: str = ""
    categories: list = []
    price: float
    old_price: float = 0.0
    tag: str = ""
    icon: str = "🧪"
    available: bool = True
    image_url: str = ""
    has_discount: bool = False
    low_stock: bool = False
    stock_qty: int = -1
    low_stock_threshold: int = 0
    promo_only: bool = False
    options: list = []

class AdminProductToggleSchema(BaseModel):
    user_id: int
    product_id: int
    field: str

class AdminProductDeleteSchema(BaseModel):
    user_id: int
    product_id: int

class AdminRoleManageSchema(BaseModel):
    user_id: int
    target_id: int
    action: str

class AdminScheduleSchema(BaseModel):
    user_id: int
    auto_schedule_enabled: bool = False
    open_time: str = "10:00"
    close_time: str = "22:00"

class AdminUserActionSchema(BaseModel):
    user_id: int

@app.get("/api/user_avatar/{user_id}")
async def get_user_avatar(user_id: int):
    if not user_id or int(user_id) <= 0:
        raise HTTPException(status_code=404, detail="No user id")
    try:
        photos = await bot.get_user_profile_photos(user_id=user_id, limit=1)
        if photos.total_count > 0 and photos.photos:
            tg_file = await bot.get_file(photos.photos[0][-1].file_id)
            file_bytes_io = await bot.download_file(tg_file.file_path)
            return Response(content=file_bytes_io.read(), media_type="image/jpeg")
    except Exception:
        pass
    raise HTTPException(status_code=404, detail="Avatar not found")

@app.get("/api/tg_photo/{file_id}")
async def get_tg_photo(file_id: str):
    if not re.match(r"^[A-Za-z0-9_-]{10,200}$", file_id or ""):
        raise HTTPException(status_code=400, detail="Invalid file id")
    try:
        tg_file = await bot.get_file(file_id)
        file_bytes_io = await bot.download_file(tg_file.file_path)
        return Response(content=file_bytes_io.read(), media_type="image/jpeg")
    except Exception:
        raise HTTPException(status_code=404, detail="Photo not found")

@app.get("/api/tg_audio/{file_id}")
async def get_tg_audio(file_id: str):
    if not re.match(r"^[A-Za-z0-9_-]{10,200}$", file_id or ""):
        raise HTTPException(status_code=400, detail="Invalid file id")
    try:
        tg_file = await bot.get_file(file_id)
        file_bytes_io = await bot.download_file(tg_file.file_path)
        raw_bytes = file_bytes_io.read()
        fp = (tg_file.file_path or "").lower()
        if fp.endswith(".ogg") or fp.endswith(".oga"):
            mtype = "audio/ogg"
        elif fp.endswith(".wav"):
            mtype = "audio/wav"
        elif fp.endswith(".m4a") or fp.endswith(".mp4"):
            mtype = "audio/mp4"
        elif fp.endswith(".webm"):
            mtype = "audio/webm"
        else:
            mtype = "audio/mpeg"
        return Response(content=raw_bytes, media_type=mtype, headers={"Accept-Ranges": "bytes"})
    except Exception:
        raise HTTPException(status_code=404, detail="Audio not found")


def normalize_smart_bar_stage(raw_s: dict, idx: int = 0) -> dict | None:
    if not isinstance(raw_s, dict):
        return None
    try:
        target = max(0.0, round(float(raw_s.get("target") or 0), 2))
    except Exception:
        target = 0.0
    title = str(raw_s.get("reward_title") or raw_s.get("reward") or "").strip() or f"Награда #{idx + 1}"
    cat = str(raw_s.get("reward_category") or "all").strip() or "all"
    sid = str(raw_s.get("id") or f"st_{int(time.time() * 1000)}_{idx}").strip()
    return {"id": sid, "target": target, "reward_title": title, "reward_category": cat}

async def get_smart_bar_stages(db) -> list[dict]:
    raw = await get_setting_raw(db, "smart_bar_stages", "")
    stages: list[dict] = []
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                for i, item in enumerate(parsed):
                    ns = normalize_smart_bar_stage(item, i)
                    if ns and ns["target"] > 0:
                        stages.append(ns)
        except Exception:
            pass
    if not stages:
        leg_t = float(await get_setting_raw(db, "smart_bar_target", "100") or 100)
        leg_r = (await get_setting_raw(db, "smart_bar_reward", "Бесплатная жижа")).strip() or "Бесплатная жижа"
        if leg_t > 0:
            stages = [{"id": "st_1", "target": round(leg_t, 2), "reward_title": leg_r, "reward_category": "liquid"}]
    return stages

def normalize_store_promo_item(raw_p: dict, idx: int = 0) -> dict | None:
    if not isinstance(raw_p, dict):
        return None
    title = str(raw_p.get("title") or "").strip()
    if not title:
        return None
    return {
        "id": str(raw_p.get("id") or f"sp_{int(time.time() * 1000)}_{idx}").strip(),
        "title": title,
        "desc": str(raw_p.get("desc") or "").strip(),
        "badge": str(raw_p.get("badge") or "АКЦИЯ").strip(),
        "promo_code": str(raw_p.get("promo_code") or "").strip().upper(),
        "image_url": normalize_public_asset_url(str(raw_p.get("image_url") or "").strip())
    }

async def get_store_promos_list(db) -> list[dict]:
    raw = await get_setting_raw(db, "store_promos", "[]")
    res: list[dict] = []
    try:
        parsed = json.loads(raw) if raw else []
        if isinstance(parsed, list):
            for i, item in enumerate(parsed):
                np = normalize_store_promo_item(item, i)
                if np:
                    res.append(np)
    except Exception:
        pass
    return res

async def get_user_rewards_state(db, user_id: int) -> dict:
    uid = int(user_id or 0)
    stages = await get_smart_bar_stages(db)
    cur_spent = 0.0
    stage_idx = 0
    if uid > 0:
        async with db.execute("SELECT current_spent, stage_index FROM user_progress WHERE user_id = ?", (uid,)) as cur:
            prow = await cur.fetchone()
            if prow:
                cur_spent = round(float(prow[0] or 0.0), 2)
                stage_idx = max(0, int(prow[1] or 0))
    if stages:
        stage_idx = stage_idx % len(stages)
    else:
        stage_idx = 0
    coupons: list[dict] = []
    if uid > 0:
        async with db.execute(
            "SELECT id, title, description, reward_category, selected_product_id, selected_product_title, selected_option, status, order_id, created_at FROM user_coupons WHERE user_id = ? AND status IN ('available', 'activated') ORDER BY rowid DESC",
            (uid,)
        ) as ccur:
            for r in await ccur.fetchall():
                coupons.append({
                    "id": str(r[0]), "title": str(r[1] or ""), "description": str(r[2] or ""),
                    "reward_category": str(r[3] or "all"), "selected_product_id": int(r[4] or 0),
                    "selected_product_title": str(r[5] or ""), "selected_option": str(r[6] or ""),
                    "status": str(r[7] or "available"), "order_id": str(r[8] or ""),
                    "created_at": str(r[9] or "")
                })
    return {
        "coupons": coupons,
        "progress": {"current_spent": cur_spent, "stage_index": stage_idx},
        "stages": stages
    }

@app.get("/api/shop_config")
async def get_shop_config():
    async with aiosqlite.connect(DB_FILE) as db:
        disabled_stations = await get_setting_list(db, "disabled_stations")
        disabled_times = await get_setting_list(db, "disabled_times")
        time_slots = await get_setting_list(db, "time_slots", DEFAULT_TIME_SLOTS)
        metro_stations = await get_metro_map(db)
        categories = await get_categories_list(db)
        ui_theme = await get_ui_theme_dict(db)
        shop_open_raw = await get_setting_raw(db, "shop_open", "1")
        closed_message = await get_setting_raw(db, "closed_message", "Витрина сейчас на паузе, скоро вернёмся в онлайн.")
        season_effect = await get_setting_raw(db, "season_effect", "none")
        hit_color = await get_setting_raw(db, "hit_color", "#ffcc00")
        logo_part1 = await get_setting_raw(db, "logo_part1", "MONKEY")
        logo_part2 = await get_setting_raw(db, "logo_part2", "VAPE")
        logo_image = normalize_public_asset_url((await get_setting_raw(db, "logo_image", "")).strip())
        logo_display_mode = (await get_setting_raw(db, "logo_display_mode", "both")).strip() or "both"
        if logo_display_mode not in ("both", "image_only", "text"):
            logo_display_mode = "both"
        splash_title_1 = await get_setting_raw(db, "splash_title_1", "")
        splash_title_2 = await get_setting_raw(db, "splash_title_2", "")
        splash_style = (await get_setting_raw(db, "splash_style", "energy")).strip() or "energy"
        courier_anonymity_enabled = (await get_setting_raw(db, "courier_anonymity_enabled", "0")) == "1"
        courier_anon_ids = await get_courier_anon_ids(db)
        music_enabled = (await get_setting_raw(db, "music_enabled", "0")) == "1"
        music_paused = (await get_setting_raw(db, "music_paused", "0")) == "1"

        audio_state = await get_audio_library_state(db)
        currency = await get_setting_raw(db, "currency", "р.")
        if currency not in ALLOWED_CURRENCIES:
            currency = "р."

        deliv_state = await get_delivery_settings_state(db)
        splash_emoji = (await get_setting_raw(db, "splash_emoji", "🐵")).strip() or "🐵"
        splash_image = normalize_public_asset_url((await get_setting_raw(db, "splash_image", "")).strip())
        welcome_text = await get_setting_raw(db, "welcome_text", DEFAULT_WELCOME_TEXT)
        min_order_amount = float(await get_setting_raw(db, "min_order_amount", "0") or 0)
        delivery_fee = float(await get_setting_raw(db, "delivery_fee", "0") or 0)
        free_delivery_threshold = float(await get_setting_raw(db, "free_delivery_threshold", "0") or 0)
        auto_schedule_enabled = (await get_setting_raw(db, "auto_schedule_enabled", "0")) == "1"
        open_time = normalize_hhmm(await get_setting_raw(db, "open_time", "10:00"), "10:00")
        close_time = normalize_hhmm(await get_setting_raw(db, "close_time", "22:00"), "22:00")

        news_channel_url = await get_setting_raw(db, "news_channel_url", "")
        reviews_channel_url = await get_setting_raw(db, "reviews_channel_url", "")
        support_username = await get_setting_raw(db, "support_username", "@warat_24")
        channel_check_enabled = (await get_setting_raw(db, "channel_check_enabled", "0")) == "1"
        required_channel = await get_setting_raw(db, "required_channel", "")
        donate_cfg = await get_donate_config_state(db)

        top_notice_state = await get_top_notice_state(db)
        banner_enabled = await get_setting_raw(db, "banner_enabled", "1") == "1"
        try:
            banner_interval = max(0, min(120, int(await get_setting_raw(db, "banner_interval", "5") or 5)))
        except Exception:
            banner_interval = 5
        banners_list = await get_banners_list(db)
        first_banner = banners_list[0] if banners_list else {"title": "СКИДКА НЕДЕЛИ -20%", "desc": "Популярные товары и новинки уже в каталоге", "promo_code": "MONKEY3"}

        saved_ui_themes = await get_setting_list(db, "saved_ui_themes", [])
        age_check_enabled = (await get_setting_raw(db, "age_check_enabled", "1")) == "1"
        try:
            age_min_years = max(14, min(99, int(await get_setting_raw(db, "age_min_years", "18") or 18)))
        except Exception:
            age_min_years = 18
        age_modal_bg = (await get_setting_raw(db, "age_modal_bg", "#131b14")).strip() or "#131b14"
        try:
            age_modal_opacity = max(10, min(100, int(await get_setting_raw(db, "age_modal_opacity", "95") or 95)))
        except Exception:
            age_modal_opacity = 95

        welcome_ov_enabled = (await get_setting_raw(db, "welcome_overlay_enabled", "1")) == "1"
        welcome_ov_text = (await get_setting_raw(db, "welcome_overlay_text", "Вас приветствует Monkey Shop")).strip() or "Вас приветствует Monkey Shop"
        welcome_ov_bg = (await get_setting_raw(db, "welcome_overlay_bg", "#0b0f0c")).strip() or "#0b0f0c"
        try:
            welcome_ov_opacity = max(0, min(100, int(await get_setting_raw(db, "welcome_overlay_opacity", "40") or 40)))
        except Exception:
            welcome_ov_opacity = 40

        smart_bar_enabled = (await get_setting_raw(db, "smart_bar_enabled", "1")) == "1"
        smart_bar_target = float(await get_setting_raw(db, "smart_bar_target", "0") or 0)
        smart_bar_reward = (await get_setting_raw(db, "smart_bar_reward", "Бесплатная доставка")).strip() or "Бесплатная доставка"

        banned_users = [int(x) for x in await get_setting_list(db, "banned_users")]
        owner_ids = await get_all_owner_ids(db)
        courier_ids = await get_all_courier_ids(db)

        promos = {}
        async with db.execute("SELECT code, discount, discount_type, max_uses, used_count FROM promocodes") as cursor:
            for r in await cursor.fetchall():
                promos[r[0]] = {"discount": float(r[1]), "type": r[2] or "rub", "max_uses": int(r[3] or 0), "used_count": int(r[4] or 0)}

        global BOT_USERNAME
        if not BOT_USERNAME:
            try:
                me = await bot.get_me()
                if me and me.username:
                    BOT_USERNAME = me.username.strip()
            except Exception:
                pass
        products_list = []
        async with db.execute("SELECT id, title, category, price, old_price, tag, icon, available, image_url, has_discount, low_stock, options_json, categories_json, stock_qty, low_stock_threshold, promo_only FROM products ORDER BY id ASC") as cursor:
            for pr in await cursor.fetchall():
                cat = pr[2] or "liquid"
                cats_arr = parse_product_categories(pr[12] or "", cat)
                primary_c = cats_arr[0] if cats_arr else cat
                s_qty = int(pr[13]) if pr[13] is not None else -1
                l_thr = max(0, int(pr[14] or 0))
                is_av = bool(pr[7]) and (s_qty < 0 or s_qty > 0)
                products_list.append({
                    "id": pr[0], "title": pr[1], "category": primary_c, "categories": cats_arr,
                    "price": float(pr[3]), "old_price": float(pr[4] or 0.0), "tag": pr[5] or "",
                    "icon": pr[6] or "🧪", "available": is_av,
                    "image_url": normalize_public_asset_url(pr[8] or ""),
                    "has_discount": bool(pr[9]), "low_stock": bool(pr[10]),
                    "stock_qty": s_qty, "low_stock_threshold": l_thr,
                    "promo_only": bool(pr[15]) if len(pr) > 15 else False,
                    "options": parse_product_options(pr[11] or "", primary_c)
                })

        return {
            "bot_username": BOT_USERNAME,
            "shop_open": shop_open_raw == "1", "closed_message": closed_message,
            "season_effect": season_effect, "hit_color": hit_color,
            "ui_theme": ui_theme, "saved_ui_themes": saved_ui_themes,
            "age_settings": {"enabled": age_check_enabled, "min_years": age_min_years, "bg_color": age_modal_bg, "opacity": age_modal_opacity},
            "welcome_overlay": {"enabled": welcome_ov_enabled, "text": welcome_ov_text, "bg_color": welcome_ov_bg, "opacity": welcome_ov_opacity},
            "smart_bar": {"enabled": smart_bar_enabled, "target": smart_bar_target, "reward": smart_bar_reward, "stages": await get_smart_bar_stages(db)},
            "store_promos": await get_store_promos_list(db),
            "logo_part1": logo_part1, "logo_part2": logo_part2, "logo_image": logo_image,
            "logo_display_mode": logo_display_mode, "splash_title_1": splash_title_1, "splash_title_2": splash_title_2,
            "splash_style": splash_style,
            "courier_anonymity_enabled": courier_anonymity_enabled, "courier_anon_ids": courier_anon_ids,
            "music_enabled": music_enabled, "music_paused": music_paused,
            "music_url": audio_state["music_url"], "music_title": audio_state["music_title"], "music_volume": audio_state["music_volume"],
            "audio_tracks": audio_state["audio_tracks"], "audio_loop_mode": audio_state["audio_loop_mode"],
            "audio_active_track_id": audio_state["audio_active_track_id"], "audio_default_volume": audio_state["audio_default_volume"],
            "currency": currency,
            "delivery_mode": deliv_state["delivery_mode"], "enabled_delivery_modes": deliv_state["enabled_delivery_modes"],
            "district_locations": deliv_state["district_locations"], "pickup_locations": deliv_state["pickup_locations"],
            "delivery_locations": deliv_state["delivery_locations"],
            "splash_emoji": splash_emoji, "splash_image": splash_image, "welcome_text": welcome_text,
            "min_order_amount": min_order_amount, "delivery_fee": delivery_fee, "free_delivery_threshold": free_delivery_threshold,
            "auto_schedule_enabled": auto_schedule_enabled, "open_time": open_time, "close_time": close_time,
            "news_channel_url": news_channel_url, "reviews_channel_url": reviews_channel_url, "support_username": support_username,
            "channel_check_enabled": channel_check_enabled, "required_channel": required_channel,
            "donate_config": donate_cfg,
            "categories": categories, "top_notice": top_notice_state,
            "banner_interval": banner_interval, "banners": banners_list,
            "banner": {
                "enabled": banner_enabled, "interval": banner_interval, "banners": banners_list,
                "title": first_banner.get("title", ""), "desc": first_banner.get("desc", ""), "badge": first_banner.get("promo_code", "")
            },
            "time_slots": time_slots, "metro_stations": metro_stations,
            "disabled_stations": disabled_stations, "disabled_times": disabled_times,
            "promocodes": promos, "products": products_list
        }

@app.post("/api/admin/donate_config")
async def update_admin_donate_config(data: AdminDonateConfigSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        wallets_clean = []
        for i, w in enumerate(data.wallets or []):
            nw = normalize_donate_wallet(w, i)
            if nw:
                wallets_clean.append(nw)
        st_user = (data.stars_username or "").strip()
        if st_user and not st_user.startswith("@") and not st_user.startswith("http"):
            st_user = "@" + st_user
        cfg_obj = {
            "enabled": bool(data.enabled),
            "title": (data.title or "").strip() or "Поддержать проект",
            "subtitle": (data.subtitle or "").strip() or "Звёзды Telegram или криптовалюта на развитие магазина",
            "stars_enabled": bool(data.stars_enabled),
            "stars_username": st_user,
            "stars_bot_invoice": bool(data.stars_bot_invoice),
            "wallets": wallets_clean
        }
        await set_setting_raw(db, "donate_config", json.dumps(cfg_obj, ensure_ascii=False))
        await db.commit()
    return {"success": True, "donate_config": cfg_obj}

@app.post("/api/donate/stars_invoice")
async def create_stars_donate_invoice(data: DonateStarsInvoiceSchema, request: Request):
    v_uid, _ = resolve_request_telegram_user(request, data.user_id)
    if v_uid <= 0:
        raise HTTPException(status_code=401, detail="Откройте магазин внутри Telegram")
    target_uid = v_uid
    amt = max(1, min(25000, int(data.amount or 50)))
    async with aiosqlite.connect(DB_FILE) as db:
        brand_name = await get_shop_brand_name(db)
        cfg = await get_donate_config_state(db)
    if not cfg.get("enabled") or not cfg.get("stars_enabled"):
        raise HTTPException(status_code=400, detail="Оплата звёздами через бота сейчас отключена")
    prices = [LabeledPrice(label=f"Поддержка {brand_name}", amount=amt)]
    try:
        link = await bot.create_invoice_link(
            title=f"Поддержка {brand_name}",
            description=f"Донат {amt} Telegram Stars на развитие проекта {brand_name}",
            payload=f"donate_stars:{target_uid}:{amt}:{int(time.time())}",
            currency="XTR",
            prices=prices
        )
        return {"success": True, "invoice_link": link}
    except Exception:
        try:
            await bot.send_invoice(
                chat_id=target_uid,
                title=f"Поддержка {brand_name}",
                description=f"Донат {amt} Telegram Stars на развитие проекта {brand_name}",
                payload=f"donate_stars:{target_uid}:{amt}:{int(time.time())}",
                currency="XTR",
                prices=prices
            )
            return {"success": True, "sent_to_chat": True}
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Не удалось создать счёт на звёзды: {e}")

@app.post("/api/admin/ui_theme")
async def update_admin_ui_theme(data: AdminUiThemeSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        if data.reset:
            new_theme = dict(DEFAULT_UI_THEME)
        else:
            new_theme = await get_ui_theme_dict(db)
            for k, v in (data.theme or {}).items():
                if k in DEFAULT_UI_THEME and str(v).strip():
                    new_theme[k] = str(v).strip()
        await set_setting_raw(db, "ui_theme", json.dumps(new_theme, ensure_ascii=False))
        await db.commit()
    return {"success": True, "ui_theme": new_theme}

@app.post("/api/admin/saved_ui_themes")
async def update_admin_saved_ui_themes(data: AdminSavedUiThemesSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        themes_list = await get_setting_list(db, "saved_ui_themes", [])
        if not isinstance(themes_list, list):
            themes_list = []
        if data.action == "save":
            clean_name = (data.name or "").strip() or f"Моя тема #{len(themes_list) + 1}"
            clean_theme = dict(DEFAULT_UI_THEME)
            for k, v in (data.theme or {}).items():
                if k in DEFAULT_UI_THEME and str(v).strip():
                    clean_theme[k] = str(v).strip()
            tid = (data.id or "").strip() or f"utheme_{int(time.time() * 1000)}_{os.urandom(2).hex()}"
            existing = next((t for t in themes_list if isinstance(t, dict) and t.get("id") == tid), None)
            if existing:
                existing["name"] = clean_name
                existing["theme"] = clean_theme
            else:
                themes_list.append({"id": tid, "name": clean_name, "theme": clean_theme})
        elif data.action == "delete":
            tid = (data.id or "").strip()
            themes_list = [t for t in themes_list if isinstance(t, dict) and t.get("id") != tid]
        await set_setting_list(db, "saved_ui_themes", themes_list)
        await db.commit()
    return {"success": True, "saved_ui_themes": themes_list}

@app.post("/api/admin/age_settings")
async def update_admin_age_settings(data: AdminAgeSettingsSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        min_y = max(14, min(99, int(data.min_years or 18)))
        bg_c = (data.bg_color or "").strip() or "#131b14"
        op_pct = max(10, min(100, int(data.opacity if data.opacity is not None else 95)))
        await set_setting_raw(db, "age_check_enabled", "1" if data.enabled else "0")
        await set_setting_raw(db, "age_min_years", str(min_y))
        await set_setting_raw(db, "age_modal_bg", bg_c)
        await set_setting_raw(db, "age_modal_opacity", str(op_pct))
        await db.commit()
    return {"success": True, "age_settings": {"enabled": bool(data.enabled), "min_years": min_y, "bg_color": bg_c, "opacity": op_pct}}

@app.post("/api/admin/welcome_overlay")
async def update_admin_welcome_overlay(data: AdminWelcomeOverlaySchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        w_text = (data.text or "").strip() or "Вас приветствует Monkey Shop"
        bg_c = (data.bg_color or "").strip() or "#0b0f0c"
        op_pct = max(0, min(100, int(data.opacity if data.opacity is not None else 40)))
        await set_setting_raw(db, "welcome_overlay_enabled", "1" if data.enabled else "0")
        await set_setting_raw(db, "welcome_overlay_text", w_text)
        await set_setting_raw(db, "welcome_overlay_bg", bg_c)
        await set_setting_raw(db, "welcome_overlay_opacity", str(op_pct))
        await db.commit()
    return {"success": True, "welcome_overlay": {"enabled": bool(data.enabled), "text": w_text, "bg_color": bg_c, "opacity": op_pct}}

@app.post("/api/admin/branding")
async def update_admin_branding(data: AdminBrandingSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        p1 = str(data.logo_part1 or "")
        p2 = str(data.logo_part2 or "")
        logo_img = (data.logo_image or "").strip() if data.logo_image is not None else (await get_setting_raw(db, "logo_image", "")).strip()
        if not p1.strip() and not p2.strip() and not logo_img:
            raise HTTPException(status_code=400, detail="Logo cannot be empty")
        await set_setting_raw(db, "logo_part1", p1)
        await set_setting_raw(db, "logo_part2", p2)
        if data.logo_image is not None:
            await set_setting_raw(db, "logo_image", normalize_public_asset_url(data.logo_image.strip()))
        if data.logo_display_mode is not None and data.logo_display_mode.strip() in ("both", "image_only", "text"):
            await set_setting_raw(db, "logo_display_mode", data.logo_display_mode.strip())
        if data.splash_title_1 is not None:
            await set_setting_raw(db, "splash_title_1", str(data.splash_title_1))
        if data.splash_title_2 is not None:
            await set_setting_raw(db, "splash_title_2", str(data.splash_title_2))
        if data.splash_emoji.strip():
            await set_setting_raw(db, "splash_emoji", data.splash_emoji.strip())
        if data.splash_image is not None:
            await set_setting_raw(db, "splash_image", normalize_public_asset_url(data.splash_image.strip()))
        if data.splash_style is not None and data.splash_style.strip() in ("energy", "neon", "minimal", "orbit", "pulse", "glass"):
            await set_setting_raw(db, "splash_style", data.splash_style.strip())
        if data.welcome_text is not None:
            w_clean = data.welcome_text.strip()
            await set_setting_raw(db, "welcome_text", w_clean if w_clean else DEFAULT_WELCOME_TEXT)
        saved_l_img = await get_setting_raw(db, "logo_image", "")
        saved_l_mode = await get_setting_raw(db, "logo_display_mode", "both")
        saved_sp1 = await get_setting_raw(db, "splash_title_1", "")
        saved_sp2 = await get_setting_raw(db, "splash_title_2", "")
        saved_sp_img = await get_setting_raw(db, "splash_image", "")
        saved_sp_st = await get_setting_raw(db, "splash_style", "energy")
        saved_wel = await get_setting_raw(db, "welcome_text", DEFAULT_WELCOME_TEXT)
        await db.commit()
    return {
        "success": True, "logo_part1": p1, "logo_part2": p2, "logo_image": saved_l_img,
        "logo_display_mode": saved_l_mode, "splash_title_1": saved_sp1, "splash_title_2": saved_sp2,
        "splash_image": saved_sp_img, "splash_style": saved_sp_st, "welcome_text": saved_wel
    }

def _detect_audio_media_type(filename: str) -> str:
    ext = os.path.splitext((filename or "").lower())[1]
    return {".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".oga": "audio/ogg", ".wav": "audio/wav", ".m4a": "audio/mp4", ".aac": "audio/aac", ".webm": "audio/webm", ".flac": "audio/flac"}.get(ext, "audio/mpeg")

def _sanitize_audio_ext(filename: str, raw_b64: str) -> str:
    ext = os.path.splitext((filename or "").lower())[1]
    if ext in (".mp3", ".ogg", ".oga", ".wav", ".m4a", ".aac", ".webm", ".flac"):
        return ".ogg" if ext == ".oga" else ext
    low = (raw_b64[:80] or "").lower()
    if "audio/ogg" in low:
        return ".ogg"
    if "audio/wav" in low:
        return ".wav"
    if "audio/mp4" in low or "audio/m4a" in low:
        return ".m4a"
    if "audio/webm" in low:
        return ".webm"
    return ".mp3"

@app.post("/api/admin/upload_music")
async def upload_admin_music(data: AdminMusicUploadSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        raw_payload = (data.data_base64 or "").strip()
        if not raw_payload:
            raise HTTPException(status_code=400, detail="Пустой аудиофайл")
        if "," in raw_payload and raw_payload.startswith("data:"):
            raw_payload = raw_payload.split(",", 1)[1]
        try:
            audio_bytes = base64.b64decode(raw_payload, validate=False)
        except Exception:
            raise HTTPException(status_code=400, detail="Некорректный формат аудиоданных")
        if not audio_bytes or len(audio_bytes) > 25 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="Размер аудиофайла должен быть от 1 Б до 25 МБ")
        os.makedirs(AUDIO_DIR, exist_ok=True)
        ext = _sanitize_audio_ext(data.filename, data.data_base64)
        uniq = f"{int(time.time() * 1000)}_{os.urandom(2).hex()}"
        stored_name = f"track_{uniq}{ext}"
        with open(os.path.join(AUDIO_DIR, stored_name), "wb") as f:
            f.write(audio_bytes)
        track_url = f"/api/music/{stored_name}"
        clean_title = (data.music_title or "").strip() or os.path.splitext(data.filename or "Фоновый трек")[0] or "Фоновый трек"
        audio_state = await get_audio_library_state(db)
        tracks = list(audio_state["audio_tracks"])
        new_track_id = f"trk_{uniq}"
        tracks.append({"id": new_track_id, "title": clean_title, "url": track_url})
        cleanup_orphaned_audio_files([t["url"] for t in tracks])
        await set_setting_raw(db, "audio_tracks", json.dumps(tracks, ensure_ascii=False))
        await set_setting_raw(db, "audio_active_track_id", new_track_id)
        await set_setting_raw(db, "music_url", track_url)
        await set_setting_raw(db, "music_title", clean_title)
        await set_setting_raw(db, "music_enabled", "1")
        await set_setting_raw(db, "music_paused", "0")
        if data.music_volume is not None:
            m_vol = max(0.0, min(1.0, round(float(data.music_volume), 2)))
            def_vol_100 = max(0, min(100, int(round(m_vol * 100))))
            await set_setting_raw(db, "music_volume", str(m_vol))
            await set_setting_raw(db, "audio_default_volume", str(def_vol_100))
        else:
            m_vol = audio_state["music_volume"]
            def_vol_100 = audio_state["audio_default_volume"]
        await db.commit()
    return {
        "success": True, "music_url": track_url, "music_title": clean_title,
        "music_enabled": True, "music_paused": False, "music_volume": m_vol,
        "audio_tracks": tracks, "audio_loop_mode": audio_state["audio_loop_mode"],
        "audio_active_track_id": new_track_id, "audio_default_volume": def_vol_100
    }

@app.post("/api/admin/audio")
async def update_admin_audio(data: AdminAudioSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        audio_state = await get_audio_library_state(db)
        tracks = list(audio_state["audio_tracks"])
        loop_mode = audio_state["audio_loop_mode"]
        active_id = audio_state["audio_active_track_id"]
        def_vol_100 = audio_state["audio_default_volume"]
        if data.audio_tracks is not None:
            tracks = [norm for i, item in enumerate(data.audio_tracks) if (norm := normalize_audio_track(item, i))]
            cleanup_orphaned_audio_files([t["url"] for t in tracks])
        if data.audio_loop_mode in ("sequence", "single"):
            loop_mode = data.audio_loop_mode
        if data.audio_active_track_id is not None:
            cand_id = str(data.audio_active_track_id or "").strip()
            if any(t["id"] == cand_id for t in tracks):
                active_id = cand_id
            elif tracks:
                active_id = tracks[0]["id"]
            else:
                active_id = ""
        elif tracks and not any(t["id"] == active_id for t in tracks):
            active_id = tracks[0]["id"]
        elif not tracks:
            active_id = ""
        if data.audio_default_volume is not None:
            try:
                def_vol_100 = max(0, min(100, int(round(float(data.audio_default_volume)))))
            except Exception:
                pass
        active_track = next((t for t in tracks if t["id"] == active_id), None)
        eff_url = active_track["url"] if active_track else ""
        eff_title = active_track["title"] if active_track else "Фоновый трек"
        eff_vol_float = round(def_vol_100 / 100.0, 2)
        m_enabled = bool(data.music_enabled) if data.music_enabled is not None else (((await get_setting_raw(db, "music_enabled", "0")) == "1") if tracks else False)
        m_paused = bool(data.music_paused) if data.music_paused is not None else ((await get_setting_raw(db, "music_paused", "0")) == "1")
        await set_setting_raw(db, "audio_tracks", json.dumps(tracks, ensure_ascii=False))
        await set_setting_raw(db, "audio_loop_mode", loop_mode)
        await set_setting_raw(db, "audio_active_track_id", active_id)
        await set_setting_raw(db, "audio_default_volume", str(def_vol_100))
        await set_setting_raw(db, "music_url", eff_url)
        await set_setting_raw(db, "music_title", eff_title)
        await set_setting_raw(db, "music_volume", str(eff_vol_float))
        await set_setting_raw(db, "music_enabled", "1" if m_enabled else "0")
        await set_setting_raw(db, "music_paused", "1" if m_paused else "0")
        await db.commit()
    return {"success": True, "audio_tracks": tracks, "audio_loop_mode": loop_mode, "audio_active_track_id": active_id, "audio_default_volume": def_vol_100, "music_enabled": m_enabled, "music_paused": m_paused, "music_url": eff_url, "music_title": eff_title, "music_volume": eff_vol_float}

@app.get("/api/music/{filename}")
async def serve_uploaded_music(filename: str):
    safe_name = os.path.basename(filename or "")
    if not safe_name or not re.match(r"^[A-Za-z0-9_.-]+$", safe_name):
        raise HTTPException(status_code=400, detail="Invalid filename")
    file_path = os.path.join(AUDIO_DIR, safe_name)
    if not os.path.isfile(file_path):
        raise HTTPException(status_code=404, detail="Audio file not found")
    with open(file_path, "rb") as f:
        content = f.read()
    return Response(content=content, media_type=_detect_audio_media_type(safe_name), headers={"Accept-Ranges": "bytes", "Content-Length": str(len(content)), "Cache-Control": "public, max-age=3600"})

def _detect_valid_image_ext(img_bytes: bytes) -> str | None:
    if len(img_bytes) >= 3 and img_bytes[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if len(img_bytes) >= 8 and img_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if len(img_bytes) >= 12 and img_bytes[:4] == b"RIFF" and img_bytes[8:12] == b"WEBP":
        return ".webp"
    return None

@app.post("/api/admin/upload_image")
async def upload_admin_image(data: AdminImageUploadSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
    raw_payload = (data.data_base64 or "").strip()
    if not raw_payload:
        raise HTTPException(status_code=400, detail="Пустой файл изображения")
    if "," in raw_payload and raw_payload.startswith("data:"):
        raw_payload = raw_payload.split(",", 1)[1]
    try:
        img_bytes = base64.b64decode(raw_payload, validate=False)
    except Exception:
        raise HTTPException(status_code=400, detail="Некорректный формат изображения")
    if not img_bytes or len(img_bytes) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Размер изображения должен быть до 10 МБ")
    ext = _detect_valid_image_ext(img_bytes)
    if not ext:
        raise HTTPException(status_code=400, detail="Разрешены только изображения JPG, PNG или WEBP")
    os.makedirs(IMAGES_DIR, exist_ok=True)
    stored_name = f"prod_{int(time.time() * 1000)}_{os.urandom(3).hex()}{ext}"
    with open(os.path.join(IMAGES_DIR, stored_name), "wb") as f:
        f.write(img_bytes)
    return {"success": True, "image_url": f"/api/product_image/{stored_name}"}

@app.get("/api/product_image/{filename}")
async def serve_uploaded_product_image(filename: str):
    safe_name = os.path.basename(filename or "")
    if not safe_name or not re.match(r"^[A-Za-z0-9_.-]+$", safe_name):
        raise HTTPException(status_code=400, detail="Invalid filename")
    file_path = os.path.join(IMAGES_DIR, safe_name)
    if not os.path.isfile(file_path):
        raise HTTPException(status_code=404, detail="Image not found")
    ext = os.path.splitext(safe_name.lower())[1]
    mtype = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
    with open(file_path, "rb") as f:
        content = f.read()
    return Response(content=content, media_type=mtype, headers={"Cache-Control": "public, max-age=86400"})

@app.post("/api/admin/music")
async def update_admin_music(data: AdminMusicSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        m_url = normalize_public_asset_url((data.music_url or "").strip())
        m_title = (data.music_title or "").strip() or "Фоновый трек"
        m_vol = max(0.0, min(1.0, round(float(data.music_volume if data.music_volume is not None else 0.35), 2)))
        def_vol_100 = max(0, min(100, int(round(m_vol * 100))))
        audio_state = await get_audio_library_state(db)
        tracks = list(audio_state["audio_tracks"])
        active_id = audio_state["audio_active_track_id"]
        if m_url:
            found = next((t for t in tracks if t["id"] == active_id), None)
            if found:
                found["url"] = m_url
                found["title"] = m_title
            else:
                new_id = f"trk_{int(time.time() * 1000)}_{os.urandom(2).hex()}"
                tracks.append({"id": new_id, "title": m_title, "url": m_url})
                active_id = new_id
        else:
            tracks = []
            active_id = ""
            cleanup_orphaned_audio_files([])
        await set_setting_raw(db, "music_enabled", "1" if data.music_enabled else "0")
        await set_setting_raw(db, "music_paused", "1" if data.music_paused else "0")
        await set_setting_raw(db, "music_url", m_url)
        await set_setting_raw(db, "music_title", m_title)
        await set_setting_raw(db, "music_volume", str(m_vol))
        await set_setting_raw(db, "audio_tracks", json.dumps(tracks, ensure_ascii=False))
        await set_setting_raw(db, "audio_active_track_id", active_id)
        await set_setting_raw(db, "audio_default_volume", str(def_vol_100))
        await db.commit()
    return {"success": True, "music_enabled": bool(data.music_enabled), "music_paused": bool(data.music_paused), "music_url": m_url, "music_title": m_title, "music_volume": m_vol, "audio_tracks": tracks, "audio_active_track_id": active_id, "audio_default_volume": def_vol_100}

@app.post("/api/admin/localization")
async def update_admin_localization(data: AdminLocalizationSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        cur = data.currency.strip() if data.currency.strip() in ALLOWED_CURRENCIES else "р."
        dmode = data.delivery_mode.strip() if data.delivery_mode.strip() in ALLOWED_DELIVERY_MODES else "metro"
        clean_enabled_modes: list[str] = []
        if data.enabled_delivery_modes is not None:
            for m in data.enabled_delivery_modes:
                ms = str(m or "").strip()
                if ms in ALLOWED_DELIVERY_MODES and ms not in clean_enabled_modes:
                    clean_enabled_modes.append(ms)
        if not clean_enabled_modes:
            clean_enabled_modes = [dmode]
        dmode = clean_enabled_modes[0]
        clean_locs = sanitize_string_list(data.delivery_locations)
        deliv_state = await get_delivery_settings_state(db)
        district_locs = sanitize_string_list(data.district_locations) if data.district_locations is not None else deliv_state["district_locations"]
        pickup_locs = sanitize_string_list(data.pickup_locations) if data.pickup_locations is not None else deliv_state["pickup_locations"]
        if not clean_locs:
            clean_locs = list(district_locs) if dmode == "districts" else (list(pickup_locs) if dmode == "pickup" else [])
        emoji = (data.splash_emoji or "").strip() or "🐵"
        w_text = (data.welcome_text or "").strip() or DEFAULT_WELCOME_TEXT
        await set_setting_raw(db, "currency", cur)
        await set_setting_raw(db, "delivery_mode", dmode)
        await set_setting_list(db, "enabled_delivery_modes", clean_enabled_modes)
        await set_setting_list(db, "delivery_locations", clean_locs)
        await set_setting_list(db, "district_locations", district_locs)
        await set_setting_list(db, "pickup_locations", pickup_locs)
        await set_setting_raw(db, "splash_emoji", emoji)
        if data.splash_image is not None:
            await set_setting_raw(db, "splash_image", normalize_public_asset_url(data.splash_image.strip()))
        await set_setting_raw(db, "welcome_text", w_text)
        if data.min_order_amount is not None:
            await set_setting_raw(db, "min_order_amount", str(max(0.0, round(float(data.min_order_amount), 2))))
        if data.delivery_fee is not None:
            await set_setting_raw(db, "delivery_fee", str(max(0.0, round(float(data.delivery_fee), 2))))
        if data.free_delivery_threshold is not None:
            await set_setting_raw(db, "free_delivery_threshold", str(max(0.0, round(float(data.free_delivery_threshold), 2))))
        await db.commit()
    return {"success": True, "currency": cur, "delivery_mode": dmode, "enabled_delivery_modes": clean_enabled_modes, "district_locations": district_locs, "pickup_locations": pickup_locs, "delivery_locations": clean_locs, "splash_emoji": emoji, "welcome_text": w_text}

@app.post("/api/admin/delivery_pricing")
async def update_admin_delivery_pricing(data: AdminDeliveryPricingSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        min_amt = max(0.0, round(float(data.min_order_amount or 0.0), 2))
        d_fee = max(0.0, round(float(data.delivery_fee or 0.0), 2))
        free_thr = max(0.0, round(float(data.free_delivery_threshold or 0.0), 2))
        await set_setting_raw(db, "min_order_amount", str(min_amt))
        await set_setting_raw(db, "delivery_fee", str(d_fee))
        await set_setting_raw(db, "free_delivery_threshold", str(free_thr))
        if data.smart_bar_enabled is not None:
            await set_setting_raw(db, "smart_bar_enabled", "1" if data.smart_bar_enabled else "0")
        if data.smart_bar_target is not None:
            await set_setting_raw(db, "smart_bar_target", str(max(0.0, round(float(data.smart_bar_target), 2))))
        if data.smart_bar_reward is not None:
            await set_setting_raw(db, "smart_bar_reward", data.smart_bar_reward.strip() or "Бесплатная доставка")
        await db.commit()
    return {"success": True, "min_order_amount": min_amt, "delivery_fee": d_fee, "free_delivery_threshold": free_thr}

@app.post("/api/admin/smart_bar")
async def update_admin_smart_bar(data: AdminSmartBarSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        clean_stages: list[dict] = []
        if data.stages is not None:
            for i, st in enumerate(data.stages):
                ns = normalize_smart_bar_stage(st, i)
                if ns and ns["target"] > 0:
                    clean_stages.append(ns)
        else:
            sb_t = max(0.0, round(float(data.target or 0.0), 2))
            sb_r = (data.reward or "").strip() or "Бесплатная жижа"
            if sb_t > 0:
                clean_stages = [{"id": "st_1", "target": sb_t, "reward_title": sb_r, "reward_category": "liquid"}]
        first_t = clean_stages[0]["target"] if clean_stages else max(0.0, round(float(data.target or 0.0), 2))
        first_r = clean_stages[0]["reward_title"] if clean_stages else ((data.reward or "").strip() or "Бесплатная жижа")
        await set_setting_raw(db, "smart_bar_enabled", "1" if data.enabled else "0")
        await set_setting_raw(db, "smart_bar_target", str(first_t))
        await set_setting_raw(db, "smart_bar_reward", first_r)
        await set_setting_raw(db, "smart_bar_stages", json.dumps(clean_stages, ensure_ascii=False))
        await db.commit()
    return {"success": True, "smart_bar": {"enabled": bool(data.enabled), "target": first_t, "reward": first_r, "stages": clean_stages}}

@app.post("/api/admin/store_promos")
async def update_admin_store_promos(data: AdminStorePromosSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        clean_promos = [np for i, item in enumerate(data.store_promos or []) if (np := normalize_store_promo_item(item, i))]
        await set_setting_raw(db, "store_promos", json.dumps(clean_promos, ensure_ascii=False))
        await db.commit()
    return {"success": True, "store_promos": clean_promos}

@app.get("/api/user_rewards/{user_id}")
async def api_get_user_rewards(user_id: int, request: Request):
    v_uid, _ = resolve_request_telegram_user(request, user_id)
    if v_uid <= 0:
        raise HTTPException(status_code=401, detail="Требуется вход через Telegram")
    async with aiosqlite.connect(DB_FILE) as db:
        if v_uid != int(user_id) and not await check_is_owner(db, v_uid):
            raise HTTPException(status_code=403, detail="Нет доступа к наградам другого пользователя")
        state = await get_user_rewards_state(db, int(user_id))
    return state

@app.post("/api/coupons/activate")
async def api_activate_user_coupon(data: CouponActivateSchema, request: Request):
    v_uid, _ = resolve_request_telegram_user(request, data.user_id)
    if v_uid <= 0:
        raise HTTPException(status_code=401, detail="Требуется вход через Telegram")
    uid = v_uid
    cid = (data.coupon_id or "").strip()
    pid = int(data.product_id or 0)
    opt_name = (data.option_name or "").strip()
    async with aiosqlite.connect(DB_FILE) as db:
        async with db.execute("SELECT id, title, reward_category, status FROM user_coupons WHERE id = ? AND user_id = ?", (cid, uid)) as cur:
            crow = await cur.fetchone()
        if not crow:
            raise HTTPException(status_code=404, detail="Купон не найден")
        if crow[3] not in ("available", "activated"):
            raise HTTPException(status_code=400, detail="Этот купон уже использован")
        req_cat = (crow[2] or "all").strip()
        async with db.execute("SELECT id, title, category, categories_json, available, stock_qty, options_json FROM products WHERE id = ?", (pid,)) as pcur:
            prow = await pcur.fetchone()
        if not prow:
            raise HTTPException(status_code=404, detail="Выбранный товар не найден")
        p_title = str(prow[1])
        p_cats = parse_product_categories(prow[3] or "", prow[2] or "liquid")
        if req_cat and req_cat != "all" and req_cat not in p_cats:
            raise HTTPException(status_code=400, detail="Этот товар не подходит под категорию купона")
        p_avail = bool(prow[4])
        p_stock = int(prow[5]) if prow[5] is not None else -1
        if not p_avail or (p_stock >= 0 and p_stock <= 0):
            raise HTTPException(status_code=400, detail=f"Товар «{p_title}» сейчас недоступен")
        p_opts = parse_product_options(prow[6] or "", prow[2] or "liquid")
        chosen_opt = opt_name
        if p_opts:
            matched = next((o for o in p_opts if o["name"].strip().lower() == chosen_opt.lower()), None) if chosen_opt else next((o for o in p_opts if o.get("available", True)), p_opts[0])
            if not matched:
                raise HTTPException(status_code=400, detail="Выбранный вариант не найден")
            osq = int(matched.get("stock_qty", -1))
            if not matched.get("available", True) or (osq >= 0 and osq <= 0):
                raise HTTPException(status_code=400, detail=f"Вариант «{matched['name']}» сейчас недоступен")
            chosen_opt = matched["name"]
        await db.execute(
            "UPDATE user_coupons SET selected_product_id = ?, selected_product_title = ?, selected_option = ?, status = 'activated' WHERE id = ? AND user_id = ?",
            (pid, p_title, chosen_opt, cid, uid)
        )
        await db.commit()
        state = await get_user_rewards_state(db, uid)
    return {"success": True, **state}

@app.post("/api/coupons/deactivate")
async def api_deactivate_user_coupon(data: CouponDeactivateSchema, request: Request):
    v_uid, _ = resolve_request_telegram_user(request, data.user_id)
    if v_uid <= 0:
        raise HTTPException(status_code=401, detail="Требуется вход через Telegram")
    uid = v_uid
    cid = (data.coupon_id or "").strip()
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute(
            "UPDATE user_coupons SET status = 'available' WHERE id = ? AND user_id = ? AND status = 'activated'",
            (cid, uid)
        )
        await db.commit()
        state = await get_user_rewards_state(db, uid)
    return {"success": True, **state}

@app.post("/api/admin/issue_coupon")
async def api_admin_issue_coupon(data: AdminIssueCouponSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        target_uid = int(data.target_user_id or 0)
        if target_uid <= 0:
            raise HTTPException(status_code=400, detail="Укажите корректный Telegram ID пользователя")
        title = (data.title or "").strip() or "Подарок от магазина"
        desc = (data.description or "").strip() or "Личный купон от администрации! Выберите приз и активируйте перед следующим заказом."
        rcat = (data.reward_category or "all").strip() or "all"
        cpn_id = f"CPN-{int(time.time() * 1000)}-{os.urandom(2).hex().upper()}"
        now_str = datetime.now().strftime("%d.%m.%Y, %H:%M")
        await db.execute(
            "INSERT INTO user_coupons (id, user_id, title, description, reward_category, status, created_at) VALUES (?, ?, ?, ?, ?, 'available', ?)",
            (cpn_id, target_uid, title, desc, rcat, now_str)
        )
        brand_name = await get_shop_brand_name(db)
        await db.commit()
    await send_tg_dm(target_uid, f"🎁 <b>Вам выдан личный купон в {html.escape(brand_name)}!</b>\n\n🎟 <b>{html.escape(title)}</b>\n{html.escape(desc)}\n\nОткройте вкладку <b>«Акции» → «Личные купоны»</b>, чтобы выбрать подарок и активировать его к следующему заказу!")
    return {"success": True, "coupon_id": cpn_id}

@app.post("/api/admin/delete_coupon")
async def api_admin_delete_coupon(data: AdminDeleteCouponSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        await db.execute("DELETE FROM user_coupons WHERE id = ?", ((data.coupon_id or "").strip(),))
        await db.commit()
    return {"success": True}

@app.post("/api/admin/channels")
async def update_admin_channels(data: AdminChannelsSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        news_url = normalize_tg_link(data.news_channel_url)
        reviews_url = normalize_tg_link(data.reviews_channel_url)
        supp = data.support_username.strip() or "@warat_24"
        if not supp.startswith("@") and not supp.startswith("http"):
            supp = "@" + supp
        await set_setting_raw(db, "news_channel_url", news_url)
        await set_setting_raw(db, "reviews_channel_url", reviews_url)
        await set_setting_raw(db, "support_username", supp)
        if data.channel_check_enabled is not None:
            await set_setting_raw(db, "channel_check_enabled", "1" if data.channel_check_enabled else "0")
        if data.required_channel is not None:
            await set_setting_raw(db, "required_channel", data.required_channel.strip())
        await db.commit()
    return {"success": True, "news_channel_url": news_url, "reviews_channel_url": reviews_url, "support_username": supp}

@app.post("/api/admin/channel_check")
async def update_admin_channel_check(data: AdminChannelCheckSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        req_ch = (data.required_channel or "").strip()
        await set_setting_raw(db, "channel_check_enabled", "1" if data.channel_check_enabled else "0")
        await set_setting_raw(db, "required_channel", req_ch)
        await db.commit()
    return {"success": True, "channel_check_enabled": bool(data.channel_check_enabled), "required_channel": req_ch}

@app.post("/api/admin/manage_category")
async def admin_manage_category(data: AdminCategoryManageSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        cats = await get_categories_list(db)
        if data.action == "add":
            c_name = data.name.strip()
            if not c_name:
                raise HTTPException(status_code=400, detail="Empty category name")
            if not any(c["name"].lower() == c_name.lower() for c in cats):
                cats.append({"id": f"cat_{int(time.time() * 1000)}", "name": c_name})
        elif data.action == "rename":
            for c in cats:
                if c["id"] == data.id.strip():
                    c["name"] = data.name.strip()
        elif data.action == "delete":
            cats = [c for c in cats if c["id"] != data.id.strip()]
        await set_setting_raw(db, "categories", json.dumps(cats, ensure_ascii=False))
        await db.commit()
    return {"success": True, "categories": cats}

@app.post("/api/admin/top_notice")
async def update_admin_top_notice(data: AdminTopNoticeSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        cur_state = await get_top_notice_state(db)
        safe_iv = max(0, min(120, int(data.interval))) if data.interval is not None else cur_state["interval"]
        if data.slides is not None:
            norm_slides = [normalize_top_notice_slide(s, i) for i, s in enumerate(data.slides) if isinstance(s, dict)]
        else:
            clean_text = (data.text or "").strip() or DEFAULT_TOP_NOTICE_TEXT
            norm_slides = list(cur_state["slides"])
            if norm_slides:
                norm_slides[0]["text"] = clean_text
            else:
                norm_slides = [normalize_top_notice_slide({"text": clean_text}, 0)]
        first_text = norm_slides[0]["text"] if norm_slides else DEFAULT_TOP_NOTICE_TEXT
        await set_setting_raw(db, "top_notice_enabled", "1" if data.enabled else "0")
        await set_setting_raw(db, "top_notice_text", first_text)
        await set_setting_raw(db, "top_notice_interval", str(safe_iv))
        await set_setting_raw(db, "top_notice_slides", json.dumps(norm_slides, ensure_ascii=False))
        await db.commit()
    return {"success": True, "top_notice": {"enabled": bool(data.enabled), "text": first_text, "interval": safe_iv, "slides": norm_slides}}

async def _save_banner_settings_db(db, data: CourierBannerSchema) -> dict:
    await set_setting_raw(db, "banner_enabled", "1" if data.enabled else "0")
    raw_interval = data.banner_interval if data.banner_interval is not None else data.interval
    if raw_interval is not None:
        safe_interval = max(0, min(120, int(raw_interval)))
        await set_setting_raw(db, "banner_interval", str(safe_interval))
    else:
        safe_interval = max(0, min(120, int(await get_setting_raw(db, "banner_interval", "5") or 5)))

    if data.banners is not None:
        norm_banners = [normalize_banner_item(b, i) for i, b in enumerate(data.banners) if isinstance(b, dict)]
        await set_setting_raw(db, "banners", json.dumps(norm_banners, ensure_ascii=False))
        if norm_banners:
            await set_setting_raw(db, "banner_title", norm_banners[0]["title"])
            await set_setting_raw(db, "banner_desc", norm_banners[0]["desc"])
            await set_setting_raw(db, "banner_badge", norm_banners[0]["promo_code"])
    else:
        norm_banners = await get_banners_list(db)
        if norm_banners:
            norm_banners[0]["title"] = data.title.strip()
            norm_banners[0]["desc"] = data.desc.strip()
            norm_banners[0]["layout"] = data.layout or "classic"
            norm_banners[0]["badge_text"] = data.badge_text or "АКЦИЯ"
            if data.badge.strip():
                norm_banners[0]["promo_code"] = data.badge.strip()
            await set_setting_raw(db, "banners", json.dumps(norm_banners, ensure_ascii=False))

    if data.top_notice is not None:
        tn_d = data.top_notice if isinstance(data.top_notice, dict) else data.top_notice.model_dump()
        await set_setting_raw(db, "top_notice_enabled", "1" if bool(tn_d.get("enabled", True)) else "0")
        if tn_d.get("interval") is not None:
            await set_setting_raw(db, "top_notice_interval", str(max(0, min(120, int(tn_d["interval"])))))
        if isinstance(tn_d.get("slides"), list):
            norm_tn = [normalize_top_notice_slide(s, i) for i, s in enumerate(tn_d["slides"]) if isinstance(s, dict)]
            await set_setting_raw(db, "top_notice_slides", json.dumps(norm_tn, ensure_ascii=False))
            if norm_tn:
                await set_setting_raw(db, "top_notice_text", norm_tn[0]["text"])

    return {"enabled": bool(data.enabled), "banner_interval": safe_interval, "banners": norm_banners, "top_notice": await get_top_notice_state(db)}

@app.post("/api/admin/banner")
async def update_admin_banner(data: CourierBannerSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        saved = await _save_banner_settings_db(db, data)
        await db.commit()
    return {"success": True, **saved}

@app.post("/api/courier/banner")
async def update_courier_banner(data: CourierBannerSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_courier(db, request, data.user_id)
        saved = await _save_banner_settings_db(db, data)
        await db.commit()
    return {"success": True, **saved}

@app.post("/api/subscribe_stock")
async def subscribe_stock(data: StockNotifySchema, request: Request):
    v_uid, _ = resolve_request_telegram_user(request, data.user_id)
    if v_uid <= 0:
        raise HTTPException(status_code=401, detail="Требуется вход через Telegram")
    async with aiosqlite.connect(DB_FILE) as db:
        async with db.execute("SELECT id FROM stock_notifications WHERE user_id = ? AND product_id = ? AND option_name = ?", (v_uid, data.product_id, data.option_name.strip())) as cur:
            if not await cur.fetchone():
                await db.execute("INSERT INTO stock_notifications (user_id, product_id, option_name) VALUES (?, ?, ?)", (v_uid, data.product_id, data.option_name.strip()))
                await db.commit()
    return {"success": True}

@app.post("/api/subscribe_shop_open")
async def subscribe_shop_open(data: ShopOpenNotifySchema, request: Request):
    v_uid, _ = resolve_request_telegram_user(request, data.user_id)
    if v_uid <= 0:
        raise HTTPException(status_code=401, detail="Требуется вход через Telegram")
    async with aiosqlite.connect(DB_FILE) as db:
        subs = [int(x) for x in await get_setting_list(db, "shop_open_subscribers")]
        if v_uid not in subs:
            subs.append(v_uid)
            await set_setting_list(db, "shop_open_subscribers", subs)
            await db.commit()
    return {"success": True}

@app.post("/api/admin/shop_status")
async def admin_shop_status(data: AdminShopStatusSchema, request: Request):
    notify_uids = []
    brand_name = "Monkey Vape"
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        brand_name = await get_shop_brand_name(db)
        was_open = (await get_setting_raw(db, "shop_open", "1")) == "1"
        await set_setting_raw(db, "shop_open", "1" if data.is_open else "0")
        if data.closed_message.strip():
            await set_setting_raw(db, "closed_message", data.closed_message.strip())
        if data.is_open and not was_open:
            notify_uids = [int(x) for x in await get_setting_list(db, "shop_open_subscribers")]
            if notify_uids:
                await set_setting_list(db, "shop_open_subscribers", [])
        await db.commit()
    for uid in notify_uids:
        try:
            await bot.send_message(uid, f"🟢 <b>Магазин {html.escape(brand_name)} снова открыт!</b>", parse_mode="HTML")
            await asyncio.sleep(0.05)
        except Exception:
            pass
    return {"success": True}

@app.post("/api/admin/appearance")
async def admin_appearance(data: AdminAppearanceSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        season = data.season_effect if data.season_effect in ("none", "winter", "autumn", "spring", "summer", "rain", "storm_rain", "thunder", "garland", "fireworks", "aurora", "bokeh") else "none"
        await set_setting_raw(db, "season_effect", season)
        await set_setting_raw(db, "hit_color", data.hit_color.strip() or "#ffcc00")
        await db.commit()
    return {"success": True}

@app.post("/api/admin/manage_metro")
async def admin_manage_metro(data: AdminMetroManageSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        if data.line not in ("green", "blue", "red"):
            raise HTTPException(status_code=400, detail="Invalid line")
        st_name = data.station.strip()
        metro_map = await get_metro_map(db)
        if data.action == "add" and st_name and not any(s["name"].lower() == st_name.lower() for s in metro_map[data.line]):
            metro_map[data.line].append({"name": st_name, "line": LINE_NAMES[data.line]})
        elif data.action == "delete":
            metro_map[data.line] = [s for s in metro_map[data.line] if s["name"] != st_name]
        await set_setting_raw(db, "metro_stations", json.dumps(metro_map, ensure_ascii=False))
        await db.commit()
    return {"success": True}

@app.post("/api/admin/manage_time")
async def admin_manage_time(data: AdminTimeManageSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        t_str = data.time.strip()
        slots = await get_setting_list(db, "time_slots", DEFAULT_TIME_SLOTS)
        if data.action == "add" and t_str and t_str not in slots:
            slots.append(t_str)
            slots.sort()
        elif data.action == "delete":
            slots = [s for s in slots if s != t_str]
        await set_setting_list(db, "time_slots", slots)
        await db.commit()
    return {"success": True}

@app.post("/api/admin/toggle_station")
async def admin_toggle_station(data: AdminStationToggleSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        stations = await get_setting_list(db, "disabled_stations")
        if data.station in stations:
            stations.remove(data.station)
        else:
            stations.append(data.station)
        await set_setting_list(db, "disabled_stations", stations)
        await db.commit()
    return {"success": True, "disabled_stations": stations}

@app.post("/api/admin/toggle_time")
async def admin_toggle_time(data: AdminTimeToggleSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        times = await get_setting_list(db, "disabled_times")
        if data.time in times:
            times.remove(data.time)
        else:
            times.append(data.time)
        await set_setting_list(db, "disabled_times", times)
        await db.commit()
    return {"success": True, "disabled_times": times}

@app.post("/api/admin/save_promo")
async def admin_save_promo(data: AdminPromoSaveSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        code = data.code.strip().upper()
        dtype = data.discount_type if data.discount_type in ("rub", "percent") else "rub"
        await db.execute(
            "INSERT INTO promocodes (code, discount, discount_type, max_uses, used_count) VALUES (?, ?, ?, ?, 0) ON CONFLICT(code) DO UPDATE SET discount = excluded.discount, discount_type = excluded.discount_type, max_uses = excluded.max_uses",
            (code, float(data.discount), dtype, max(0, int(data.max_uses or 0)))
        )
        await db.commit()
    return {"success": True}

@app.post("/api/admin/delete_promo")
async def admin_delete_promo(data: AdminPromoDeleteSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        await db.execute("DELETE FROM promocodes WHERE code = ?", (data.code.strip().upper(),))
        await db.commit()
    return {"success": True}

@app.post("/api/admin/save_product")
async def admin_save_product(data: AdminProductSaveSchema, request: Request):
    clean_cats = [str(c).strip() for c in (data.categories or []) if str(c).strip()]
    if not clean_cats and (data.category or "").strip():
        clean_cats = [(data.category or "").strip()]
    if not clean_cats:
        clean_cats = ["liquid"]
    primary_cat = clean_cats[0]
    clean_opts = []
    for o in (data.options or []):
        oname = str(o.get("name", "")).strip()
        if not oname:
            continue
        raw_osq = o.get("stock_qty", -1)
        try:
            osq = int(raw_osq) if raw_osq is not None and str(raw_osq).strip() != "" else -1
        except Exception:
            osq = -1
        if osq < 0:
            osq = -1
        oavail = bool(o.get("available", True)) and (osq < 0 or osq > 0)
        oshow = bool(o.get("show_stock", False))
        clean_opts.append({"name": oname, "available": oavail, "stock_qty": osq, "show_stock": oshow})
    if not clean_opts:
        clean_opts = [{"name": o, "available": True, "stock_qty": -1, "show_stock": False} for o in DEFAULT_OPTIONS_BY_CAT.get(primary_cat, ["Стандарт"])]
    clean_img_url = normalize_public_asset_url(data.image_url.strip())
    s_qty = int(data.stock_qty) if data.stock_qty is not None else -1
    if s_qty < 0:
        s_qty = -1
    l_thr = max(0, int(data.low_stock_threshold or 0))
    p_only = 1 if data.promo_only else 0
    any_opt_avail = any(o["available"] for o in clean_opts)
    eff_avail = bool(data.available) and (s_qty < 0 or s_qty > 0) and any_opt_avail
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        if data.id and data.id > 0:
            async with db.execute("SELECT available FROM products WHERE id = ?", (data.id,)) as cur:
                old_row = await cur.fetchone()
            was_avail = bool(old_row[0]) if old_row else False
            await db.execute(
                "UPDATE products SET title = ?, category = ?, categories_json = ?, price = ?, old_price = ?, tag = ?, icon = ?, available = ?, image_url = ?, has_discount = ?, low_stock = ?, stock_qty = ?, low_stock_threshold = ?, promo_only = ?, options_json = ? WHERE id = ?",
                (data.title.strip(), primary_cat, json.dumps(clean_cats, ensure_ascii=False), float(data.price), float(data.old_price or 0.0), data.tag.strip(), data.icon.strip() or "🧪", 1 if eff_avail else 0, clean_img_url, 1 if data.has_discount else 0, 1 if data.low_stock else 0, s_qty, l_thr, p_only, json.dumps(clean_opts, ensure_ascii=False), data.id)
            )
            if eff_avail:
                await notify_stock_subscribers(db, data.id, data.title.strip(), [o["name"] for o in clean_opts if o["available"]], all_restocked=(not was_avail))
        else:
            await db.execute(
                "INSERT INTO products (title, category, categories_json, price, old_price, tag, icon, available, image_url, has_discount, low_stock, stock_qty, low_stock_threshold, promo_only, options_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (data.title.strip(), primary_cat, json.dumps(clean_cats, ensure_ascii=False), float(data.price), float(data.old_price or 0.0), data.tag.strip(), data.icon.strip() or "🧪", 1 if eff_avail else 0, clean_img_url, 1 if data.has_discount else 0, 1 if data.low_stock else 0, s_qty, l_thr, p_only, json.dumps(clean_opts, ensure_ascii=False))
            )
        await db.commit()
    return {"success": True}

@app.post("/api/admin/toggle_product")
async def admin_toggle_product(data: AdminProductToggleSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        if data.field == "available":
            async with db.execute("SELECT title, available, category, options_json, stock_qty FROM products WHERE id = ?", (data.product_id,)) as cur:
                row = await cur.fetchone()
            await db.execute(
                "UPDATE products SET available = CASE WHEN available = 1 THEN 0 ELSE 1 END, stock_qty = CASE WHEN available = 0 AND stock_qty = 0 THEN 1 ELSE stock_qty END WHERE id = ?",
                (data.product_id,)
            )
            if row and not bool(row[1]):
                opts = parse_product_options(row[3] or "", row[2])
                await notify_stock_subscribers(db, data.product_id, row[0], [o["name"] for o in opts if o["available"]], all_restocked=True)
        elif data.field == "hit":
            await db.execute("UPDATE products SET tag = CASE WHEN tag = 'хит' THEN '' ELSE 'хит' END WHERE id = ?", (data.product_id,))
        elif data.field == "discount":
            await db.execute("UPDATE products SET has_discount = CASE WHEN has_discount = 1 THEN 0 ELSE 1 END WHERE id = ?", (data.product_id,))
        elif data.field == "low_stock":
            await db.execute("UPDATE products SET low_stock = CASE WHEN low_stock = 1 THEN 0 ELSE 1 END WHERE id = ?", (data.product_id,))
        elif data.field == "promo_only":
            await db.execute("UPDATE products SET promo_only = CASE WHEN promo_only = 1 THEN 0 ELSE 1 END WHERE id = ?", (data.product_id,))
        await db.commit()
    return {"success": True}

@app.post("/api/admin/delete_product")
async def admin_delete_product(data: AdminProductDeleteSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        await db.execute("DELETE FROM products WHERE id = ?", (data.product_id,))
        await db.execute("DELETE FROM stock_notifications WHERE product_id = ?", (data.product_id,))
        await db.commit()
    return {"success": True}

@app.get("/api/admin/roles/{user_id}")
async def get_admin_roles(user_id: int, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, user_id)
        owner_ids = await get_all_owner_ids(db)
        courier_ids = await get_all_courier_ids(db)
        banned_users = [int(x) for x in await get_setting_list(db, "banned_users")]
    return {
        "owner_ids": owner_ids,
        "courier_ids": courier_ids,
        "banned_users": banned_users
    }

@app.post("/api/admin/manage_role")
async def admin_manage_role(data: AdminRoleManageSchema, request: Request):
    tid = int(data.target_id or 0)
    if tid <= 0:
        raise HTTPException(status_code=400, detail="Некорректный Telegram ID")
    action = (data.action or "").strip()
    if action not in ("add_owner", "remove_owner", "add_courier", "remove_courier", "ban_user", "unban_user"):
        raise HTTPException(status_code=400, detail="Неизвестное действие с ролью")
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        primary_owners = await get_primary_owner_ids(db)
        if action == "add_owner":
            owners = [int(x) for x in await get_setting_list(db, "extra_owners") if str(x).isdigit()]
            if tid not in owners and tid not in primary_owners:
                owners.append(tid)
                await set_setting_list(db, "extra_owners", owners)
            await set_setting_list(db, "banned_users", [int(x) for x in await get_setting_list(db, "banned_users") if str(x).isdigit() and int(x) != tid])
        elif action == "remove_owner":
            if tid in primary_owners:
                raise HTTPException(status_code=400, detail="Нельзя удалить главного владельца")
            await set_setting_list(db, "extra_owners", [int(x) for x in await get_setting_list(db, "extra_owners") if str(x).isdigit() and int(x) != tid])
        elif action == "add_courier":
            await set_setting_list(db, "removed_default_couriers", [int(x) for x in await get_setting_list(db, "removed_default_couriers") if str(x).isdigit() and int(x) != tid])
            couriers = [int(x) for x in await get_setting_list(db, "extra_couriers") if str(x).isdigit()]
            if tid not in couriers and tid not in DEFAULT_COURIER_IDS:
                couriers.append(tid)
                await set_setting_list(db, "extra_couriers", couriers)
        elif action == "remove_courier":
            await set_setting_list(db, "extra_couriers", [int(x) for x in await get_setting_list(db, "extra_couriers") if str(x).isdigit() and int(x) != tid])
            removed_defs = [int(x) for x in await get_setting_list(db, "removed_default_couriers") if str(x).isdigit()]
            if tid not in removed_defs:
                removed_defs.append(tid)
                await set_setting_list(db, "removed_default_couriers", removed_defs)
        elif action == "ban_user":
            if await check_is_owner(db, tid):
                raise HTTPException(status_code=400, detail="Нельзя заблокировать владельца")
            banned = [int(x) for x in await get_setting_list(db, "banned_users") if str(x).isdigit()]
            if tid not in banned:
                banned.append(tid)
                await set_setting_list(db, "banned_users", banned)
        elif action == "unban_user":
            await set_setting_list(db, "banned_users", [int(x) for x in await get_setting_list(db, "banned_users") if str(x).isdigit() and int(x) != tid])
        await db.commit()
        owner_ids = await get_all_owner_ids(db)
        courier_ids = await get_all_courier_ids(db)
        banned_users = [int(x) for x in await get_setting_list(db, "banned_users") if str(x).isdigit()]
    return {
        "success": True,
        "owner_ids": owner_ids,
        "courier_ids": courier_ids,
        "banned_users": banned_users
    }

@app.post("/api/admin/schedule")
async def update_admin_schedule(data: AdminScheduleSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        open_t = normalize_hhmm(data.open_time, "10:00")
        close_t = normalize_hhmm(data.close_time, "22:00")
        await set_setting_raw(db, "auto_schedule_enabled", "1" if data.auto_schedule_enabled else "0")
        await set_setting_raw(db, "open_time", open_t)
        await set_setting_raw(db, "close_time", close_t)
        await db.commit()
    if data.auto_schedule_enabled:
        await apply_auto_schedule_tick()
    async with aiosqlite.connect(DB_FILE) as db:
        cur_open = (await get_setting_raw(db, "shop_open", "1")) == "1"
    return {"success": True, "auto_schedule_enabled": bool(data.auto_schedule_enabled), "open_time": open_t, "close_time": close_t, "shop_open": cur_open}

async def build_orders_report_csv_bytes() -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    async with aiosqlite.connect(DB_FILE) as db:
        currency = await get_setting_raw(db, "currency", "р.")
        default_deliv_mode = await get_setting_raw(db, "delivery_mode", "metro")
        banned_set = {int(x) for x in await get_setting_list(db, "banned_users")}
        writer.writerow(["ID заказа", "Дата оформления", "Статус", "Кем отменён", "ID клиента", "Имя клиента", "Формат доставки", "Локация / Адрес", "Время встречи", "Курьер", "Состав заказа", "Промокод", "Скидка", "Доставка", "Итого", "Валюта"])
        user_stats: dict[int, dict] = {}
        async with db.execute("SELECT id, created_at, status, cancelled_by, user_id, user_name, delivery_mode, station, time, claimed_by_name, items, promo_code, discount, delivery_fee, total FROM orders ORDER BY rowid DESC") as cur:
            for row in await cur.fetchall():
                (oid, created_at, status, cancelled_by, uid, uname, ord_dmode, station, meet_time, courier_name, items_json, promo_code, discount, deliv_fee, total) = row
                uid_int = int(uid or 0)
                tot_val = float(total or 0.0)
                eff_dmode = (ord_dmode or "").strip() or default_deliv_mode
                try:
                    items_text = ", ".join(f"{it.get('title', 'Товар')} x{it.get('qty', 1)} ({float(it.get('price', 0)):.2f})" for it in json.loads(items_json or "[]"))
                except Exception:
                    items_text = str(items_json or "")
                writer.writerow([str(oid or ""), str(created_at or ""), {"active": "Активен", "completed": "Выдан", "cancelled": "Отменён"}.get(status, str(status or "")), {"client": "Клиент", "courier": "Курьер"}.get(cancelled_by, str(cancelled_by or "")), uid_int, str(uname or ""), get_delivery_mode_title(eff_dmode), str(station or ""), str(meet_time or ""), str(courier_name or ""), items_text, str(promo_code or ""), f"{float(discount or 0):.2f}", f"{float(deliv_fee or 0):.2f}", f"{tot_val:.2f}", currency])
                if uid_int > 0:
                    st_entry = user_stats.setdefault(uid_int, {"user_name": str(uname or ""), "joined_at": "", "total_orders": 0, "completed_orders": 0, "total_spent": 0.0})
                    if not st_entry["user_name"] and uname:
                        st_entry["user_name"] = str(uname)
                    st_entry["total_orders"] += 1
                    if status == "completed":
                        st_entry["completed_orders"] += 1
                        st_entry["total_spent"] = round(st_entry["total_spent"] + tot_val, 2)
        async with db.execute("SELECT user_id, user_name, joined_at FROM users WHERE user_id > 0 ORDER BY rowid DESC") as ucur:
            for uid, uname, joined_at in await ucur.fetchall():
                uid_int = int(uid)
                st_entry = user_stats.setdefault(uid_int, {"user_name": str(uname or ""), "joined_at": str(joined_at or ""), "total_orders": 0, "completed_orders": 0, "total_spent": 0.0})
                if uname:
                    st_entry["user_name"] = str(uname)
                if joined_at:
                    st_entry["joined_at"] = str(joined_at)
        writer.writerow([])
        writer.writerow(["БАЗА КЛИЕНТОВ"])
        writer.writerow(["ID клиента", "Имя / Username", "Дата регистрации", "Всего заказов", "Выдано заказов", f"Сумма выкупа ({currency})", "Статус"])
        for uid_int, info in user_stats.items():
            writer.writerow([uid_int, info["user_name"], info["joined_at"], info["total_orders"], info["completed_orders"], f"{info['total_spent']:.2f}", "Заблокирован" if uid_int in banned_set else "Активен"])
    return buf.getvalue().encode("utf-8-sig")

async def send_backup_files_to_owner(target_uid: int):
    now_label = datetime.now().strftime("%d.%m.%Y %H:%M")
    csv_bytes = await build_orders_report_csv_bytes()
    if os.path.exists(DB_FILE):
        with open(DB_FILE, "rb") as f:
            await bot.send_document(target_uid, BufferedInputFile(f.read(), filename="database.db"), caption=f"🗄 <b>Резервная копия базы данных</b> ({html.escape(now_label)})", parse_mode="HTML")
    await bot.send_document(target_uid, BufferedInputFile(csv_bytes, filename="orders_report.csv"), caption=f"📊 <b>Отчёт по заказам и клиентам</b> ({html.escape(now_label)})", parse_mode="HTML")

@app.post("/api/admin/send_backup")
async def admin_send_backup(data: AdminUserActionSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        v_uid = await require_verified_owner(db, request, data.user_id)
    try:
        await send_backup_files_to_owner(v_uid)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Не удалось отправить файлы в Telegram: {e}")
    return {"success": True}

@app.post("/api/admin/clear_test_orders")
async def admin_clear_test_orders(data: AdminUserActionSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        await db.execute("DELETE FROM orders")
        await db.execute("UPDATE promocodes SET used_count = 0")
        await db.execute("DELETE FROM broadcasts")
        await db.commit()
    return {"success": True}

@app.get("/api/admin/stats/{user_id}")
async def admin_stats(user_id: int, request: Request):
    now = datetime.now()
    today_prefix = now.strftime("%d.%m.%Y")
    week_ago = now - timedelta(days=7)
    today_rev = week_rev = total_rev = 0.0
    today_cnt = week_cnt = total_cnt = cancelled_cnt = active_cnt = 0
    item_counts, station_counts, courier_map = {}, {}, {}
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, user_id)
        async with db.execute("SELECT total, status, created_at, items, station, claimed_by_id, claimed_by_name FROM orders") as cursor:
            for total, status, created_at, items_json, station, c_id, c_name in await cursor.fetchall():
                val = float(total or 0)
                c_str = created_at or ""
                if status == "completed":
                    total_rev += val
                    total_cnt += 1
                    if c_str.startswith(today_prefix):
                        today_rev += val
                        today_cnt += 1
                    try:
                        if datetime.strptime(c_str[:10], "%d.%m.%Y") >= week_ago.replace(hour=0, minute=0, second=0, microsecond=0):
                            week_rev += val
                            week_cnt += 1
                    except Exception:
                        pass
                    if station:
                        station_counts[station] = station_counts.get(station, 0) + 1
                    c_label = c_name if c_name else (f"ID {c_id}" if c_id else "Без закрепления")
                    if c_label not in courier_map:
                        courier_map[c_label] = {"name": c_label, "count": 0, "revenue": 0.0}
                    courier_map[c_label]["count"] += 1
                    courier_map[c_label]["revenue"] = round(courier_map[c_label]["revenue"] + val, 2)
                    try:
                        for it in json.loads(items_json or "[]"):
                            item_counts[it.get("title", "Товар")] = item_counts.get(it.get("title", "Товар"), 0) + int(it.get("qty", 1))
                    except Exception:
                        pass
                elif status == "cancelled":
                    cancelled_cnt += 1
                elif status == "active":
                    active_cnt += 1
    return {
        "today_rev": round(today_rev, 2), "today_cnt": today_cnt,
        "week_rev": round(week_rev, 2), "week_cnt": week_cnt,
        "total_rev": round(total_rev, 2), "total_cnt": total_cnt,
        "cancelled_cnt": cancelled_cnt, "active_cnt": active_cnt,
        "top_items": [{"title": k, "qty": v} for k, v in sorted(item_counts.items(), key=lambda x: x[1], reverse=True)[:5]],
        "top_stations": [{"station": k, "count": v} for k, v in sorted(station_counts.items(), key=lambda x: x[1], reverse=True)[:5]],
        "courier_stats": sorted(courier_map.values(), key=lambda x: x["revenue"], reverse=True)
    }

@app.get("/api/admin/broadcast_history/{user_id}")
async def admin_broadcast_history(user_id: int, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, user_id)
        async with db.execute("SELECT COUNT(*) FROM users WHERE user_id > 0") as cur:
            u_row = await cur.fetchone()
            subscribers_count = u_row[0] if u_row else 0
        history = []
        async with db.execute("SELECT id, created_at, text, sent, failed, total FROM broadcasts ORDER BY id DESC LIMIT 15") as cursor:
            for r in await cursor.fetchall():
                history.append({"id": r[0], "created_at": r[1], "text": r[2], "sent": r[3], "failed": r[4], "total": r[5]})
    return {"subscribers_count": subscribers_count, "history": history}

@app.post("/api/admin/courier_anonymity")
async def admin_set_courier_anonymity(data: AdminCourierAnonymitySchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        await set_setting_raw(db, "courier_anonymity_enabled", "1" if data.enabled else "0")
        await db.commit()
    return {"success": True, "courier_anonymity_enabled": bool(data.enabled)}

@app.post("/api/courier/toggle_anonymity")
async def courier_toggle_anonymity(data: CourierToggleAnonymitySchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        v_uid = await require_verified_courier(db, request, data.courier_id)
        if (await get_setting_raw(db, "courier_anonymity_enabled", "0")) != "1":
            raise HTTPException(status_code=403, detail="Анонимность курьеров отключена администратором")
        raw_map = await get_setting_raw(db, "courier_anon_map", "{}")
        try:
            anon_map = json.loads(raw_map) if raw_map else {}
        except Exception:
            anon_map = {}
        if not isinstance(anon_map, dict):
            anon_map = {}
        key = str(v_uid)
        new_val = (not bool(anon_map.get(key))) if data.anonymous is None else bool(data.anonymous)
        anon_map[key] = new_val
        await set_setting_raw(db, "courier_anon_map", json.dumps(anon_map, ensure_ascii=False))
        await db.commit()
        anon_ids = [int(k) for k, v in anon_map.items() if v and str(k).isdigit()]
    return {"success": True, "is_anonymous": new_val, "courier_anon_ids": anon_ids}

@app.post("/api/admin/broadcast")
async def admin_broadcast(data: AdminBroadcastSchema, request: Request):
    text = data.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Empty text")
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_owner(db, request, data.user_id)
        async with db.execute("SELECT user_id FROM users WHERE user_id > 0") as cursor:
            rows = await cursor.fetchall()
    user_ids = [r[0] for r in rows]
    sent = failed = 0
    for uid in user_ids:
        try:
            await bot.send_message(uid, text)
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            failed += 1
    now_str = datetime.now().strftime("%d.%m.%Y, %H:%M")
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("INSERT INTO broadcasts (created_at, text, sent, failed, total) VALUES (?, ?, ?, ?, ?)", (now_str, text[:300], sent, failed, len(user_ids)))
        await db.commit()
    return {"success": True, "sent": sent, "failed": failed, "total": len(user_ids)}

@app.post("/api/create_order")
async def create_order(order: OrderSchema, request: Request):
    order_id = str(order.id).strip()
    created_at = order.created_at or datetime.now().strftime("%d.%m.%Y, %H:%M")
    init_uid, init_uname = resolve_request_telegram_user(request, order.user_id, order.user_name)
    if init_uid <= 0:
        raise HTTPException(status_code=401, detail="Оформление заказа доступно только внутри Telegram")
    order.user_id = init_uid
    order.user_name = init_uname or (order.user_name or "").strip() or "User"

    async with aiosqlite.connect(DB_FILE) as db:
        if (await get_setting_raw(db, "shop_open", "1")) != "1":
            raise HTTPException(status_code=403, detail=await get_setting_raw(db, "closed_message", "Витрина сейчас на паузе, скоро вернёмся в онлайн."))
        banned = [int(x) for x in await get_setting_list(db, "banned_users")]
        if int(order.user_id) in banned:
            raise HTTPException(status_code=403, detail="Ваш аккаунт заблокирован в магазине.")
        if not await check_is_courier(db, int(order.user_id)):
            async with db.execute("SELECT COUNT(*) FROM orders WHERE user_id = ? AND status = 'active'", (int(order.user_id),)) as act_cur:
                act_row = await act_cur.fetchone()
                if act_row and int(act_row[0] or 0) >= 3:
                    raise HTTPException(status_code=429, detail="У вас уже есть 3 активных заказа. Дождитесь их завершения.")
        currency = await get_setting_raw(db, "currency", "р.")
        if currency not in ALLOWED_CURRENCIES:
            currency = "р."
        deliv_state = await get_delivery_settings_state(db)
        enabled_modes = deliv_state["enabled_delivery_modes"]
        requested_dmode = (order.delivery_mode or "").strip()
        delivery_mode = requested_dmode if (requested_dmode in ALLOWED_DELIVERY_MODES and (not enabled_modes or requested_dmode in enabled_modes)) else deliv_state["delivery_mode"]
        min_order_amount = float(await get_setting_raw(db, "min_order_amount", "0") or 0)
        configured_delivery_fee = float(await get_setting_raw(db, "delivery_fee", "0") or 0)
        free_delivery_threshold = float(await get_setting_raw(db, "free_delivery_threshold", "0") or 0)
        if not order.items:
            raise HTTPException(status_code=400, detail="Корзина пуста.")
        station_clean = (order.station or "").strip()
        if not station_clean:
            raise HTTPException(status_code=400, detail=f"Укажите: {get_location_label(delivery_mode).lower()}.")

        if (await get_setting_raw(db, "channel_check_enabled", "0")) == "1" and not await check_is_owner(db, order.user_id):
            req_ch_raw = (await get_setting_raw(db, "required_channel", "")).strip() or (await get_setting_raw(db, "news_channel_url", "")).strip()
            chat_target = extract_tg_chat_target(req_ch_raw)
            if chat_target:
                try:
                    member = await bot.get_chat_member(chat_id=chat_target, user_id=int(order.user_id))
                    st_val = getattr(member, "status", "")
                    if hasattr(st_val, "value"):
                        st_val = st_val.value
                    if str(st_val) in ("left", "kicked", "banned"):
                        ch_link = normalize_tg_link(req_ch_raw)
                        raise HTTPException(status_code=403, detail=f"Для оформления заказа подпишитесь на наш канал: {ch_link}")
                except HTTPException:
                    raise
                except Exception:
                    pass

        verified_items = []
        items_subtotal = 0.0
        for raw_it in order.items:
            try:
                pid = int(raw_it.get("id") or 0)
            except Exception:
                pid = 0
            qty = max(1, min(50, int(raw_it.get("qty") or 1)))
            raw_title = str(raw_it.get("title") or "").strip()
            opt_name = str(raw_it.get("optionName") or "").strip()
            m_opt = re.match(r"^(.+?)\s*\(([^()]+)\)\s*$", raw_title)
            base_title = m_opt.group(1).strip() if m_opt else raw_title
            if not opt_name and m_opt:
                opt_name = m_opt.group(2).strip()

            prow = None
            if pid > 0:
                async with db.execute("SELECT id, title, price, available, stock_qty, options_json, category FROM products WHERE id = ?", (pid,)) as pcur:
                    prow = await pcur.fetchone()
            if not prow and base_title:
                async with db.execute("SELECT id, title, price, available, stock_qty, options_json, category FROM products WHERE LOWER(TRIM(title)) = LOWER(TRIM(?)) LIMIT 1", (base_title,)) as pcur:
                    prow = await pcur.fetchone()
            if not prow and raw_title and raw_title != base_title:
                async with db.execute("SELECT id, title, price, available, stock_qty, options_json, category FROM products WHERE LOWER(TRIM(title)) = LOWER(TRIM(?)) LIMIT 1", (raw_title,)) as pcur:
                    prow = await pcur.fetchone()
            if not prow:
                raise HTTPException(status_code=400, detail="Один из товаров не найден в каталоге.")
            db_pid, db_title, db_price, db_avail = int(prow[0]), str(prow[1]), float(prow[2]), bool(prow[3])
            db_stock = int(prow[4]) if prow[4] is not None else -1
            db_opts = parse_product_options(prow[5] or "", prow[6] or "liquid")
            if not db_avail or (db_stock >= 0 and db_stock <= 0):
                raise HTTPException(status_code=400, detail=f"Товар «{db_title}» сейчас недоступен.")
            if db_stock >= 0 and qty > db_stock:
                raise HTTPException(status_code=400, detail=f"Товара «{db_title}» осталось всего {db_stock} шт.")
            matched_opt = None
            if opt_name:
                matched_opt = next((o for o in db_opts if o["name"].strip().lower() == opt_name.strip().lower()), None)
                if matched_opt:
                    o_sq = int(matched_opt.get("stock_qty", -1))
                    if not matched_opt.get("available", True) or (o_sq >= 0 and o_sq <= 0):
                        raise HTTPException(status_code=400, detail=f"Вариант «{db_title} ({opt_name})» сейчас недоступен.")
                    if o_sq >= 0 and qty > o_sq:
                        raise HTTPException(status_code=400, detail=f"Варианта «{db_title} ({opt_name})» осталось всего {o_sq} шт.")
            real_price = round(db_price, 2)
            display_title = f"{db_title} ({opt_name})" if opt_name else db_title
            item_copy = dict(raw_it)
            item_copy["id"] = db_pid
            item_copy["title"] = display_title
            item_copy["optionName"] = opt_name
            item_copy["price"] = real_price
            item_copy["qty"] = qty
            item_copy["_db_stock"] = db_stock
            item_copy["_db_opts"] = db_opts
            verified_items.append(item_copy)
            items_subtotal = round(items_subtotal + real_price * qty, 2)

        # Check aggregate quantities per product ID and per (product ID, option)
        qty_by_pid: dict[int, int] = {}
        stock_by_pid: dict[int, tuple[str, int, list]] = {}
        qty_by_opt: dict[tuple[int, str], int] = {}
        for vit in verified_items:
            v_pid = int(vit["id"])
            v_q = int(vit["qty"])
            qty_by_pid[v_pid] = qty_by_pid.get(v_pid, 0) + v_q
            stock_by_pid[v_pid] = (vit["title"], int(vit.get("_db_stock", -1)), vit.get("_db_opts") or [])
            v_opt = str(vit.get("optionName") or "").strip().lower()
            if v_opt:
                qty_by_opt[(v_pid, v_opt)] = qty_by_opt.get((v_pid, v_opt), 0) + v_q
        for v_pid, total_q in qty_by_pid.items():
            v_title, v_stock, _ = stock_by_pid[v_pid]
            if v_stock >= 0 and total_q > v_stock:
                raise HTTPException(status_code=400, detail=f"Товара «{v_title}» в наличии всего {v_stock} шт.")
        for (v_pid, v_opt_low), total_oq in qty_by_opt.items():
            _, _, v_opts = stock_by_pid[v_pid]
            m_opt = next((o for o in v_opts if o["name"].strip().lower() == v_opt_low), None)
            if m_opt:
                o_sq = int(m_opt.get("stock_qty", -1))
                if o_sq >= 0 and total_oq > o_sq:
                    raise HTTPException(status_code=400, detail=f"Варианта «{m_opt['name']}» в наличии всего {o_sq} шт.")
        for v_pid, total_q in qty_by_pid.items():
            _, v_stock, v_opts = stock_by_pid[v_pid]
            opts_changed = False
            for o in v_opts:
                key_opt = (v_pid, o["name"].strip().lower())
                if key_opt in qty_by_opt:
                    o_sq = int(o.get("stock_qty", -1))
                    if o_sq >= 0:
                        new_osq = max(0, o_sq - qty_by_opt[key_opt])
                        o["stock_qty"] = new_osq
                        o["available"] = bool(o.get("available", True)) and (new_osq > 0)
                        opts_changed = True
            new_stock = max(0, v_stock - total_q) if v_stock >= 0 else -1
            any_opt_still_avail = any(o.get("available", True) for o in v_opts) if v_opts else True
            new_avail = 1 if ((new_stock < 0 or new_stock > 0) and any_opt_still_avail) else 0
            if opts_changed:
                await db.execute(
                    "UPDATE products SET stock_qty = ?, available = ?, options_json = ? WHERE id = ?",
                    (new_stock, new_avail, json.dumps(v_opts, ensure_ascii=False), v_pid)
                )
            elif v_stock >= 0:
                await db.execute("UPDATE products SET stock_qty = ?, available = ? WHERE id = ?", (new_stock, new_avail, v_pid))
        for vit in verified_items:
            vit.pop("_db_stock", None)
            vit.pop("_db_opts", None)

        activated_coupon_ids: list[str] = []
        async with db.execute(
            "SELECT id, title, selected_product_id, selected_product_title, selected_option FROM user_coupons WHERE user_id = ? AND status = 'activated' ORDER BY rowid ASC",
            (int(order.user_id),)
        ) as ccur:
            act_coupons = await ccur.fetchall()
        for c_id, c_title, c_pid, c_ptitle, c_opt in act_coupons:
            c_pid_int = int(c_pid or 0)
            if c_pid_int <= 0:
                continue
            async with db.execute("SELECT id, title, available, stock_qty, options_json, category FROM products WHERE id = ?", (c_pid_int,)) as cpcur:
                cprow = await cpcur.fetchone()
            if not cprow:
                continue
            cp_avail = bool(cprow[2])
            cp_stock = int(cprow[3]) if cprow[3] is not None else -1
            cp_opts = parse_product_options(cprow[4] or "", cprow[5] or "liquid")
            if not cp_avail or (cp_stock >= 0 and cp_stock <= 0):
                raise HTTPException(status_code=400, detail=f"Подарок по купону «{cprow[1]}» закончился — выберите другой вариант во вкладке «Акции».")
            c_opt_clean = (c_opt or "").strip()
            cp_opts_changed = False
            if c_opt_clean:
                m_copt = next((o for o in cp_opts if o["name"].strip().lower() == c_opt_clean.lower()), None)
                if m_copt:
                    osq = int(m_copt.get("stock_qty", -1))
                    if not m_copt.get("available", True) or (osq >= 0 and osq <= 0):
                        raise HTTPException(status_code=400, detail=f"Вариант «{c_opt_clean}» по купону закончился — выберите другой во вкладке «Акции».")
                    if osq >= 0:
                        m_copt["stock_qty"] = max(0, osq - 1)
                        m_copt["available"] = m_copt["stock_qty"] > 0
                        cp_opts_changed = True
            new_cp_stock = max(0, cp_stock - 1) if cp_stock >= 0 else -1
            any_cp_opt_avail = any(o.get("available", True) for o in cp_opts) if cp_opts else True
            new_cp_avail = 1 if ((new_cp_stock < 0 or new_cp_stock > 0) and any_cp_opt_avail) else 0
            if cp_opts_changed:
                await db.execute("UPDATE products SET stock_qty = ?, available = ?, options_json = ? WHERE id = ?", (new_cp_stock, new_cp_avail, json.dumps(cp_opts, ensure_ascii=False), c_pid_int))
            elif cp_stock >= 0:
                await db.execute("UPDATE products SET stock_qty = ?, available = ? WHERE id = ?", (new_cp_stock, new_cp_avail, c_pid_int))
            gift_disp = f"🎁 [КУПОН] {cprow[1]} ({c_opt_clean})" if c_opt_clean else f"🎁 [КУПОН] {cprow[1]}"
            verified_items.append({
                "id": c_pid_int, "title": gift_disp, "optionName": c_opt_clean,
                "price": 0.0, "qty": 1, "is_coupon_gift": True, "coupon_id": str(c_id)
            })
            activated_coupon_ids.append(str(c_id))

        if min_order_amount > 0 and items_subtotal + 1e-6 < min_order_amount:
            raise HTTPException(status_code=400, detail=f"Минимальная сумма заказа: {min_order_amount:.2f} {currency}")
        applied_delivery_fee = 0.0 if (configured_delivery_fee <= 0 or (free_delivery_threshold > 0 and items_subtotal >= free_delivery_threshold)) else round(configured_delivery_fee, 2)
        applied_discount = 0.0
        if order.promo_code:
            code_up = order.promo_code.strip().upper()
            async with db.execute("SELECT discount, discount_type, max_uses, used_count FROM promocodes WHERE code = ?", (code_up,)) as cur:
                p_row = await cur.fetchone()
                if p_row:
                    p_disc, p_type = float(p_row[0] or 0), (p_row[1] or "rub")
                    m_uses, u_cnt = int(p_row[2] or 0), int(p_row[3] or 0)
                    if m_uses > 0 and u_cnt >= m_uses:
                        raise HTTPException(status_code=400, detail="Лимит использований промокода исчерпан.")
                    if p_disc > 0:
                        applied_discount = min(items_subtotal, round(items_subtotal * (p_disc / 100.0), 2)) if p_type == "percent" else min(items_subtotal, round(p_disc, 2))
                    await db.execute("UPDATE promocodes SET used_count = used_count + 1 WHERE code = ?", (code_up,))

        final_total = round(max(0.0, round(items_subtotal - applied_discount, 2)) + applied_delivery_fee, 2)
        await db.execute("INSERT OR IGNORE INTO users (user_id, user_name, joined_at) VALUES (?, ?, ?)", (order.user_id, order.user_name, created_at))
        await db.execute(
            "INSERT OR REPLACE INTO orders (id, user_id, user_name, station, time, total, items, status, time_changed, hidden_by_courier, promo_code, discount, delivery_fee, created_at, cancelled_by, claimed_by_id, claimed_by_name, delivery_mode) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', 0, 0, ?, ?, ?, ?, '', 0, '', ?)",
            (order_id, order.user_id, order.user_name, station_clean, order.time, final_total, json.dumps(verified_items), order.promo_code, applied_discount, applied_delivery_fee, created_at, delivery_mode)
        )
        for used_cid in activated_coupon_ids:
            await db.execute("UPDATE user_coupons SET status = 'used_pending', order_id = ? WHERE id = ?", (order_id, used_cid))
        all_couriers = await get_all_courier_ids(db)
        all_owners = await get_all_owner_ids(db)
        await db.commit()

    safe_cur = html.escape(currency)
    safe_user = html.escape(order.user_name or "User")
    mode_title = html.escape(get_delivery_mode_title(delivery_mode))
    loc_label = html.escape(get_location_label(delivery_mode))
    loc_value = html.escape(format_location_value(station_clean, delivery_mode))
    safe_time = html.escape(order.time or "")
    items_str = "\n".join([f"• {html.escape(str(i['title']))} × {i['qty']} — {(i['price'] * i['qty']):.2f} {safe_cur}" for i in verified_items])
    promo_line = f"\n🎟 <b>Промокод:</b> {html.escape(order.promo_code)} (-{applied_discount:.2f} {safe_cur})" if order.promo_code and applied_discount > 0 else ""
    deliv_line = f"\n🚚 <b>Доставка:</b> {applied_delivery_fee:.2f} {safe_cur}" if applied_delivery_fee > 0 else (f"\n🚚 <b>Доставка:</b> бесплатно (от {free_delivery_threshold:.2f} {safe_cur})" if configured_delivery_fee > 0 and free_delivery_threshold > 0 else "")

    courier_text = f"🛵 <b>Новый заказ #{html.escape(order_id)}!</b>\n\n👤 <b>Покупатель:</b> {safe_user} (<code>{order.user_id}</code>)\n🚚 <b>Формат:</b> {mode_title}\n📍 <b>{loc_label}:</b> {loc_value}\n⏰ <b>Время встречи:</b> {safe_time}\n💰 <b>К получению:</b> {final_total:.2f} {safe_cur}\n\n📦 <b>Состав заказа:</b>\n{items_str}{promo_line}{deliv_line}"
    for cid in all_couriers:
        courier_url = build_personal_url(cid, "Courier", is_owner=(cid in all_owners), is_courier=True)
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🛵 Открыть панель курьера", web_app=WebAppInfo(url=courier_url))]])
        await send_tg_dm(int(cid), courier_text, reply_markup=kb)

    user_text = f"✨ <b>Электронный чек • Заказ #{html.escape(order_id)} принят!</b>\n📅 <b>Оформлен:</b> {html.escape(created_at)}\n\n🚚 <b>Формат:</b> {mode_title}\n📍 <b>{loc_label}:</b> {loc_value}\n⏰ <b>Время встречи:</b> {safe_time}\n\n📦 <b>Состав заказа:</b>\n{items_str}{promo_line}{deliv_line}\n\n💰 <b>Итого к оплате:</b> {final_total:.2f} {safe_cur}"
    await send_tg_dm(int(order.user_id), user_text)
    return {"success": True, "order_id": order_id, "delivery_mode": delivery_mode, "station": station_clean, "total": final_total, "delivery_fee": applied_delivery_fee}

@app.post("/api/courier/claim_order")
async def courier_claim_order(data: CourierClaimSchema, request: Request):
    oid = str(data.order_id).strip()
    async with aiosqlite.connect(DB_FILE) as db:
        v_uid = await require_verified_courier(db, request, data.courier_id)
        default_dmode = await get_setting_raw(db, "delivery_mode", "metro")
        async with db.execute("SELECT user_id, claimed_by_id, claimed_by_name, station, time, status, delivery_mode FROM orders WHERE id = ?", (oid,)) as cur:
            row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Заказ не найден")
        buyer_id, current_cid, current_cname, station, time_str, status = row[0], int(row[1] or 0), row[2], row[3], row[4], row[5]
        delivery_mode = (row[6] or "").strip() or default_dmode
        if status != "active":
            raise HTTPException(status_code=400, detail="Заказ уже завершён")
        if current_cid != 0 and current_cid != v_uid:
            raise HTTPException(status_code=409, detail=f"Заказ уже взял {current_cname}")
        real_cname = data.courier_name.strip() or f"Курьер {v_uid}"
        await db.execute("UPDATE orders SET claimed_by_id = ?, claimed_by_name = ? WHERE id = ?", (v_uid, real_cname, oid))
        public_cname = await resolve_courier_public_label(db, v_uid, real_cname)
        await db.commit()
    if buyer_id and current_cid == 0:
        await send_tg_dm(int(buyer_id), f"🛵 <b>Курьер уже везёт ваш заказ #{html.escape(oid)}!</b>\n👤 Курьер: {html.escape(public_cname)}\n📍 {html.escape(get_location_label(delivery_mode))}: {html.escape(format_location_value(station, delivery_mode))} в {html.escape(time_str)}")
    return {"success": True}

@app.post("/api/courier/arrived")
async def courier_arrived(data: CourierArrivedSchema, request: Request):
    oid = str(data.order_id).strip()
    async with aiosqlite.connect(DB_FILE) as db:
        v_uid = await require_verified_courier(db, request, data.courier_id)
        default_dmode = await get_setting_raw(db, "delivery_mode", "metro")
        async with db.execute("SELECT user_id, station, claimed_by_id, delivery_mode FROM orders WHERE id = ?", (oid,)) as cur:
            row = await cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    buyer_id, station, claimed_id = row[0], row[1], int(row[2] or 0)
    delivery_mode = (row[3] or "").strip() or default_dmode
    if claimed_id == 0:
        raise HTTPException(status_code=400, detail="Сначала возьмите заказ в работу")
    if claimed_id != v_uid:
        raise HTTPException(status_code=403, detail="Этот заказ ведёт другой курьер")
    if buyer_id:
        await send_tg_dm(int(buyer_id), f"📍 <b>Курьер на месте ({html.escape(format_location_value(station, delivery_mode))})!</b>\nЗаказ #{html.escape(oid)} ожидает вас на месте встречи.")
    return {"success": True}

@app.get("/api/orders")
async def get_orders(request: Request, courier_id: int = 0):
    async with aiosqlite.connect(DB_FILE) as db:
        v_uid = await require_verified_courier(db, request, courier_id)
        is_owner = await check_is_owner(db, v_uid)
        default_dmode = await get_setting_raw(db, "delivery_mode", "metro")
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM orders WHERE hidden_by_courier = 0 ORDER BY rowid DESC") as cursor:
            result = []
            for row in await cursor.fetchall():
                c_id = int(row["claimed_by_id"] or 0)
                if not is_owner and c_id != 0 and c_id != v_uid:
                    continue
                result.append({
                    "id": str(row["id"]), "user_id": row["user_id"], "user_name": row["user_name"],
                    "delivery_mode": (row["delivery_mode"] or "").strip() or default_dmode,
                    "station": row["station"], "time": row["time"], "total": row["total"],
                    "items": json.loads(row["items"]), "status": row["status"],
                    "time_changed": bool(row["time_changed"]), "hidden_by_courier": bool(row["hidden_by_courier"]),
                    "promo_code": row["promo_code"] or "", "discount": row["discount"] or 0.0,
                    "delivery_fee": row["delivery_fee"] or 0.0, "created_at": row["created_at"] or "",
                    "cancelled_by": row["cancelled_by"] or "", "claimed_by_id": c_id, "claimed_by_name": row["claimed_by_name"] or ""
                })
            return result

@app.get("/api/user_orders/{user_id}")
async def get_user_orders(user_id: int, request: Request):
    v_uid, _ = resolve_request_telegram_user(request, user_id)
    if v_uid <= 0:
        raise HTTPException(status_code=401, detail="Требуется вход через Telegram")
    async with aiosqlite.connect(DB_FILE) as db:
        if v_uid != int(user_id) and not await check_is_courier(db, v_uid):
            raise HTTPException(status_code=403, detail="Нет доступа к заказам другого пользователя")
        default_dmode = await get_setting_raw(db, "delivery_mode", "metro")
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM orders WHERE user_id = ? ORDER BY rowid DESC", (user_id,)) as cursor:
            rows = await cursor.fetchall()
            out_orders = []
            for row in rows:
                c_id = int(row["claimed_by_id"] or 0)
                pub_cname = await resolve_courier_public_label(db, c_id, row["claimed_by_name"] or "") if c_id > 0 else ""
                out_orders.append({
                    "id": str(row["id"]), "user_id": row["user_id"], "user_name": row["user_name"],
                    "delivery_mode": (row["delivery_mode"] or "").strip() or default_dmode,
                    "station": row["station"], "time": row["time"], "total": row["total"],
                    "items": json.loads(row["items"]), "status": row["status"],
                    "time_changed": bool(row["time_changed"]), "promo_code": row["promo_code"] or "",
                    "discount": row["discount"] or 0.0, "delivery_fee": row["delivery_fee"] or 0.0,
                    "created_at": row["created_at"] or "", "cancelled_by": row["cancelled_by"] or "",
                    "claimed_by_id": c_id, "claimed_by_name": pub_cname
                })
            return out_orders

@app.post("/api/update_order_status")
async def update_order_status(data: StatusUpdateSchema, request: Request):
    v_uid, _ = resolve_request_telegram_user(request, data.courier_id)
    if v_uid <= 0:
        raise HTTPException(status_code=401, detail="Требуется вход через Telegram")
    cancelled_by = data.cancelled_by if data.status == 'cancelled' else ''
    async with aiosqlite.connect(DB_FILE) as db:
        default_dmode = await get_setting_raw(db, "delivery_mode", "metro")
        async with db.execute("SELECT user_id, user_name, station, time, claimed_by_id, delivery_mode FROM orders WHERE id = ?", (str(data.order_id),)) as cursor:
            row = await cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Order not found")
        user_id, user_name, station, time_val, existing_claimed_id = row[0], row[1], row[2], row[3], int(row[4] or 0)
        delivery_mode = (row[5] or "").strip() or default_dmode
        is_cour = await check_is_courier(db, v_uid)
        if cancelled_by == 'client':
            if v_uid != int(user_id or 0) and not is_cour:
                raise HTTPException(status_code=403, detail="Вы не можете отменить чужой заказ")
        else:
            if not is_cour:
                raise HTTPException(status_code=403, detail="Нет прав курьера")
            if existing_claimed_id == 0:
                raise HTTPException(status_code=400, detail="Сначала возьмите заказ в работу")
            if existing_claimed_id != v_uid and not await check_is_owner(db, v_uid):
                raise HTTPException(status_code=403, detail="Этот заказ закреплён за другим курьером")
        async with db.execute("SELECT status, items FROM orders WHERE id = ?", (str(data.order_id),)) as st_cur:
            prev_ord = await st_cur.fetchone()
        prev_status = (prev_ord[0] if prev_ord else "") or ""
        prev_items_raw = (prev_ord[1] if prev_ord else "") or "[]"
        if is_cour and cancelled_by != 'client':
            await db.execute(
                "UPDATE orders SET status = ?, cancelled_by = ?, claimed_by_id = CASE WHEN claimed_by_id = 0 THEN ? ELSE claimed_by_id END, claimed_by_name = CASE WHEN claimed_by_name = '' THEN ? ELSE claimed_by_name END WHERE id = ?",
                (data.status, cancelled_by, v_uid, data.courier_name, str(data.order_id))
            )
        else:
            await db.execute("UPDATE orders SET status = ?, cancelled_by = ? WHERE id = ?", (data.status, cancelled_by, str(data.order_id)))
        if data.status == "cancelled" and prev_status == "active":
            try:
                for cit in json.loads(prev_items_raw):
                    cpid = int(cit.get("id") or 0)
                    cqty = max(1, int(cit.get("qty") or 1))
                    c_opt = str(cit.get("optionName") or "").strip()
                    if not c_opt:
                        m_c = re.match(r"^.+?\s*\(([^()]+)\)\s*$", str(cit.get("title") or "").strip())
                        if m_c:
                            c_opt = m_c.group(1).strip()
                    if cpid > 0:
                        async with db.execute("SELECT stock_qty, options_json, category FROM products WHERE id = ?", (cpid,)) as rcur:
                            rprod = await rcur.fetchone()
                        if rprod:
                            cur_sq = int(rprod[0]) if rprod[0] is not None else -1
                            cur_opts = parse_product_options(rprod[1] or "", rprod[2] or "liquid")
                            opt_restored = False
                            if c_opt:
                                for o in cur_opts:
                                    if o["name"].strip().lower() == c_opt.lower() and int(o.get("stock_qty", -1)) >= 0:
                                        o["stock_qty"] = int(o["stock_qty"]) + cqty
                                        o["available"] = True
                                        opt_restored = True
                            upd_sq = (cur_sq + cqty) if cur_sq >= 0 else -1
                            if opt_restored and upd_sq >= 0:
                                await db.execute(
                                    "UPDATE products SET stock_qty = ?, available = 1, options_json = ? WHERE id = ?",
                                    (upd_sq, json.dumps(cur_opts, ensure_ascii=False), cpid)
                                )
                            elif opt_restored:
                                await db.execute(
                                    "UPDATE products SET available = 1, options_json = ? WHERE id = ?",
                                    (json.dumps(cur_opts, ensure_ascii=False), cpid)
                                )
                            elif upd_sq >= 0:
                                await db.execute(
                                    "UPDATE products SET stock_qty = ?, available = 1 WHERE id = ?",
                                    (upd_sq, cpid)
                                )
            except Exception:
                pass
        progress_reward_notices: list[str] = []
        if data.status == "cancelled" and prev_status == "active":
            await db.execute(
                "UPDATE user_coupons SET status = 'activated', order_id = '' WHERE order_id = ? AND status = 'used_pending'",
                (str(data.order_id),)
            )
        elif data.status == "completed" and prev_status == "active":
            await db.execute(
                "UPDATE user_coupons SET status = 'consumed' WHERE order_id = ? AND status = 'used_pending'",
                (str(data.order_id),)
            )
            if user_id and (await get_setting_raw(db, "smart_bar_enabled", "1")) == "1":
                stages = await get_smart_bar_stages(db)
                if stages:
                    async with db.execute("SELECT total FROM orders WHERE id = ?", (str(data.order_id),)) as tcur:
                        trow = await tcur.fetchone()
                    ord_tot = float(trow[0] or 0.0) if trow else 0.0
                    if ord_tot > 0:
                        currency_lbl = await get_setting_raw(db, "currency", "р.")
                        async with db.execute("SELECT current_spent, stage_index FROM user_progress WHERE user_id = ?", (int(user_id),)) as pcur:
                            prow = await pcur.fetchone()
                        cur_sp = float(prow[0] or 0.0) if prow else 0.0
                        st_idx = int(prow[1] or 0) if prow else 0
                        st_idx = st_idx % len(stages)
                        cur_sp = round(cur_sp + ord_tot, 2)
                        guard = 0
                        while guard < 10 and stages[st_idx]["target"] > 0 and cur_sp + 1e-6 >= stages[st_idx]["target"]:
                            guard += 1
                            st_obj = stages[st_idx]
                            cur_sp = round(max(0.0, cur_sp - st_obj["target"]), 2)
                            new_cpn_id = f"CPN-{int(time.time() * 1000)}-{os.urandom(2).hex().upper()}"
                            now_cpn_str = datetime.now().strftime("%d.%m.%Y, %H:%M")
                            cpn_desc = f"Награда за выполнение цели прогресс-бара ({st_obj['target']:.0f} {currency_lbl})! Выберите приз и активируйте перед следующим заказом."
                            await db.execute(
                                "INSERT INTO user_coupons (id, user_id, title, description, reward_category, status, created_at) VALUES (?, ?, ?, ?, ?, 'available', ?)",
                                (new_cpn_id, int(user_id), st_obj["reward_title"], cpn_desc, st_obj["reward_category"], now_cpn_str)
                            )
                            progress_reward_notices.append(st_obj["reward_title"])
                            st_idx = (st_idx + 1) % len(stages)
                        await db.execute(
                            "INSERT OR REPLACE INTO user_progress (user_id, current_spent, stage_index) VALUES (?, ?, ?)",
                            (int(user_id), cur_sp, st_idx)
                        )
        all_couriers = await get_all_courier_ids(db)
        news_url = await get_setting_raw(db, "news_channel_url", "")
        reviews_url = await get_setting_raw(db, "reviews_channel_url", "")
        await db.commit()
        all_owners = await get_all_owner_ids(db)
        safe_user = html.escape(user_name or "User")
        loc_value = html.escape(format_location_value(station, delivery_mode))
        if data.status == 'cancelled':
            who_text = "Отменено клиентом" if cancelled_by == 'client' else ("Отменено курьером" if cancelled_by == 'courier' else "Заказ отменён")
            if user_id:
                await send_tg_dm(int(user_id), f"❌ <b>Заказ #{html.escape(str(data.order_id))} отменён</b> ({who_text}).\n📍 Локация: {loc_value} • ⏰ {html.escape(str(time_val or ''))}")
            notify_targets = list({int(existing_claimed_id)} | {int(x) for x in all_owners}) if (existing_claimed_id != 0 and cancelled_by == 'client') else list({int(x) for x in (all_couriers + all_owners)})
            for cid in notify_targets:
                if cid:
                    await send_tg_dm(int(cid), f"❌ <b>Заказ #{html.escape(str(data.order_id))} отменён</b> ({who_text})\n👤 Покупатель: {safe_user} (<code>{user_id}</code>)\n📍 Локация: {loc_value} • ⏰ {html.escape(str(time_val or ''))}")
        elif data.status == 'completed':
            clean_reviews_url = normalize_tg_link(reviews_url)
            clean_news_url = normalize_tg_link(news_url)
            if user_id:
                oid_safe = html.escape(str(data.order_id))
                completed_msg = f"🎉 <b>Заказ #{oid_safe} успешно выдан! Спасибо, что выбираешь нас.</b>\n\n⭐ <b>Оцените качество заказа и работы курьера в 1 клик:</b>"
                star_row = [InlineKeyboardButton(text=f"⭐ {s}", callback_data=f"rate:{data.order_id}:{s}") for s in range(1, 6)]
                kb_rows = [star_row]
                if clean_reviews_url.startswith(("http://", "https://")):
                    kb_rows.append([InlineKeyboardButton(text="💬 Канал с отзывами", url=clean_reviews_url)])
                if clean_news_url.startswith(("http://", "https://")):
                    kb_rows.append([InlineKeyboardButton(text="✈️ Канал с новостями", url=clean_news_url)])
                await send_tg_dm(int(user_id), completed_msg, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows))
                for r_title in progress_reward_notices:
                    await send_tg_dm(int(user_id), f"🎁 <b>Поздравляем! Цель прогресс-бара достигнута!</b>\n\nВам начислен личный купон: <b>{html.escape(r_title)}</b>.\nОткройте в магазине вкладку <b>«Акции» → «Личные купоны»</b>, выберите приз и активируйте купон к следующему заказу!")
            for oid_owner in all_owners:
                if oid_owner and int(oid_owner) != int(user_id or 0):
                    await send_tg_dm(int(oid_owner), f"✅ <b>Заказ #{html.escape(str(data.order_id))} успешно выдан!</b>\n👤 Покупатель: {safe_user} • 📍 {loc_value}")
    return {"success": True}

@app.post("/api/delete_completed_order")
async def delete_completed_order(data: DeleteOrderSchema, request: Request):
    async with aiosqlite.connect(DB_FILE) as db:
        await require_verified_courier(db, request)
        await db.execute("UPDATE orders SET hidden_by_courier = 1 WHERE id = ? AND status IN ('completed', 'cancelled')", (str(data.order_id),))
        await db.commit()
    return {"success": True}

@app.post("/api/update_order_time")
async def update_order_time(data: TimeUpdateSchema, request: Request):
    v_uid, _ = resolve_request_telegram_user(request)
    if v_uid <= 0:
        raise HTTPException(status_code=401, detail="Требуется вход через Telegram")
    async with aiosqlite.connect(DB_FILE) as db:
        default_dmode = await get_setting_raw(db, "delivery_mode", "metro")
        async with db.execute("SELECT user_id, user_name, station, claimed_by_id, delivery_mode FROM orders WHERE id = ?", (str(data.order_id),)) as cursor:
            row = await cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Заказ не найден")
        user_id, user_name, station, claimed_id = row[0], row[1], row[2], int(row[3] or 0)
        if v_uid != int(user_id or 0) and not await check_is_courier(db, v_uid):
            raise HTTPException(status_code=403, detail="Нет доступа к этому заказу")
        await db.execute("UPDATE orders SET time = ?, time_changed = 1 WHERE id = ?", (data.time, str(data.order_id)))
        all_couriers = await get_all_courier_ids(db)
        await db.commit()
        delivery_mode = (row[4] or "").strip() or default_dmode
        safe_user = html.escape(user_name or "User")
        loc_label = html.escape(get_location_label(delivery_mode))
        loc_value = html.escape(format_location_value(station, delivery_mode))
        for cid in ([claimed_id] if claimed_id != 0 else all_couriers):
            if cid:
                await send_tg_dm(int(cid), f"⏰ <b>Клиент перенёс время заказа #{html.escape(str(data.order_id))}</b>\n👤 Покупатель: {safe_user} (<code>{user_id}</code>)\n📍 {loc_label}: {loc_value}\n🕒 Новое время: <b>{html.escape(data.time)}</b>")
        if user_id:
            await send_tg_dm(int(user_id), f"⏰ <b>Время встречи по заказу #{html.escape(str(data.order_id))} обновлено!</b>\n📍 {loc_label}: {loc_value}\n🕒 Новое время: <b>{html.escape(data.time)}</b>")
    return {"success": True}

@app.get("/api/check_role/{user_id}")
async def check_role(user_id: int, request: Request):
    v_uid, _ = resolve_request_telegram_user(request, user_id)
    if v_uid <= 0:
        return {"role": "client"}
    async with aiosqlite.connect(DB_FILE) as db:
        is_banned = int(v_uid) in [int(x) for x in await get_setting_list(db, "banned_users")]
        if await check_is_owner(db, v_uid):
            return {"role": "owner", "banned": False}
        if await check_is_courier(db, v_uid):
            return {"role": "courier", "banned": is_banned}
        return {"role": "client", "banned": is_banned}

@dp.message(F.photo)
async def handle_owner_photo_upload(message: Message):
    async with aiosqlite.connect(DB_FILE) as db:
        if not await check_is_owner(db, message.from_user.id):
            return
    base = PUBLIC_TUNNEL_URL.strip().rstrip("/") or DEFAULT_API_URL
    await message.answer(f"🖼 <b>Прямая ссылка на фото готова!</b>\n\n<code>{html.escape(f'{base}/api/tg_photo/{message.photo[-1].file_id}')}</code>", parse_mode="HTML")

@dp.message(F.audio | F.voice)
async def handle_owner_audio_upload(message: Message):
    async with aiosqlite.connect(DB_FILE) as db:
        if not await check_is_owner(db, message.from_user.id):
            return
        audio_obj = message.audio or message.voice
        if not audio_obj:
            return
        track_title = re.sub(r"\.[^/.]+$", "", str(getattr(audio_obj, "title", None) or getattr(audio_obj, "file_name", None) or "Трек из Telegram")).strip() or "Трек из Telegram"
        audio_url = f"/api/tg_audio/{audio_obj.file_id}"
        audio_state = await get_audio_library_state(db)
        tracks = list(audio_state["audio_tracks"])
        new_id = f"trk_{int(time.time() * 1000)}_{os.urandom(2).hex()}"
        tracks.append({"id": new_id, "title": track_title, "url": audio_url})
        await set_setting_raw(db, "audio_tracks", json.dumps(tracks, ensure_ascii=False))
        await set_setting_raw(db, "audio_active_track_id", new_id)
        await set_setting_raw(db, "music_url", audio_url)
        await set_setting_raw(db, "music_title", track_title)
        await set_setting_raw(db, "music_enabled", "1")
        await set_setting_raw(db, "music_paused", "0")
        await db.commit()
    await message.answer(f"🎵 <b>Аудиофайл сохранён:</b> <b>{html.escape(track_title)}</b> (треков: {len(tracks)})", parse_mode="HTML")

@dp.message(F.text.startswith("/seturl"))
async def cmd_set_tunnel_url(message: Message):
    global PUBLIC_TUNNEL_URL, WEBAPP_CACHE_VER
    async with aiosqlite.connect(DB_FILE) as db:
        if not await check_is_owner(db, message.from_user.id):
            return
    new_url = message.text[7:].strip().rstrip("/")
    if not new_url.startswith("http"):
        await message.answer("Укажи ссылку после команды, например: <code>/seturl https://api.monkeyshop.org</code>", parse_mode="HTML")
        return
    PUBLIC_TUNNEL_URL = new_url
    WEBAPP_CACHE_VER = str(int(time.time()))
    try:
        with open(TUNNEL_FILE, "w", encoding="utf-8") as f:
            f.write(new_url)
    except Exception:
        pass
    try:
        await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Магазин", web_app=WebAppInfo(url=f"{WEBAPP_URL}?api={quote(PUBLIC_TUNNEL_URL)}&v={WEBAPP_CACHE_VER}")))
    except Exception:
        pass
    await message.answer(f"✅ Новый адрес сервера сохранён: <code>{html.escape(new_url)}</code>", parse_mode="HTML")

@dp.message(F.text == "/stats")
async def cmd_owner_stats(message: Message):
    async with aiosqlite.connect(DB_FILE) as db:
        if not await check_is_owner(db, message.from_user.id):
            return
        currency = html.escape(await get_setting_raw(db, "currency", "р."))
        now = datetime.now()
        today_prefix = now.strftime("%d.%m.%Y")
        week_ago = now - timedelta(days=7)
        today_rev = week_rev = total_rev = 0.0
        today_cnt = week_cnt = total_cnt = active_cnt = 0
        async with db.execute("SELECT total, status, created_at FROM orders") as cursor:
            for total, status, created_at in await cursor.fetchall():
                val = float(total or 0)
                c_str = created_at or ""
                if status == "completed":
                    total_rev += val
                    total_cnt += 1
                    if c_str.startswith(today_prefix):
                        today_rev += val
                        today_cnt += 1
                    try:
                        if datetime.strptime(c_str[:10], "%d.%m.%Y") >= week_ago.replace(hour=0, minute=0, second=0, microsecond=0):
                            week_rev += val
                            week_cnt += 1
                    except Exception:
                        pass
                elif status == "active":
                    active_cnt += 1
        async with db.execute("SELECT COUNT(*) FROM users WHERE user_id > 0") as cur:
            u_row = await cur.fetchone()
            subs_cnt = u_row[0] if u_row else 0
    await message.answer(f"📊 <b>Аналитика витрины:</b>\n\n📅 Сегодня: {today_rev:.2f} {currency} ({today_cnt})\n🗓 За 7 дней: {week_rev:.2f} {currency} ({week_cnt})\n💰 Всего: {total_rev:.2f} {currency} ({total_cnt})\n🛵 Активных: {active_cnt}\n👥 Клиентов: {subs_cnt}", parse_mode="HTML")

@dp.message(F.text == "/open")
async def cmd_owner_open_shop(message: Message):
    notify_uids = []
    async with aiosqlite.connect(DB_FILE) as db:
        if not await check_is_owner(db, message.from_user.id):
            return
        brand_name = await get_shop_brand_name(db)
        was_open = (await get_setting_raw(db, "shop_open", "1")) == "1"
        await set_setting_raw(db, "shop_open", "1")
        if not was_open:
            notify_uids = [int(x) for x in await get_setting_list(db, "shop_open_subscribers")]
            if notify_uids:
                await set_setting_list(db, "shop_open_subscribers", [])
        await db.commit()
    for uid in notify_uids:
        try:
            await bot.send_message(uid, f"🟢 <b>Магазин {html.escape(brand_name)} снова открыт!</b>", parse_mode="HTML")
            await asyncio.sleep(0.05)
        except Exception:
            pass
    await message.answer("🟢 <b>Витрина открыта!</b>", parse_mode="HTML")

@dp.message(F.text.startswith("/close"))
async def cmd_owner_close_shop(message: Message):
    async with aiosqlite.connect(DB_FILE) as db:
        if not await check_is_owner(db, message.from_user.id):
            return
        await set_setting_raw(db, "shop_open", "0")
        reason = message.text[6:].strip()
        if reason:
            await set_setting_raw(db, "closed_message", reason)
        cur_msg = await get_setting_raw(db, "closed_message", "Витрина сейчас на паузе, скоро вернёмся в онлайн.")
        await db.commit()
    await message.answer(f"🔴 <b>Витрина закрыта!</b>\nСтатус: <i>{html.escape(cur_msg)}</i>", parse_mode="HTML")

@dp.message(F.text.startswith("/post"))
async def cmd_post_broadcast(message: Message):
    async with aiosqlite.connect(DB_FILE) as db:
        if not await check_is_owner(db, message.from_user.id):
            return
        async with db.execute("SELECT user_id FROM users WHERE user_id > 0") as cursor:
            rows = await cursor.fetchall()
    inline_text = message.text[5:].strip()
    if not message.reply_to_message and not inline_text:
        await message.answer("📢 Ответьте <code>/post</code> на пост или напишите <code>/post Текст</code>", parse_mode="HTML")
        return
    user_ids = [r[0] for r in rows]
    status_msg = await message.answer(f"⏳ Рассылка ({len(user_ids)} чел.)...")
    sent = failed = 0
    for uid in user_ids:
        try:
            if message.reply_to_message:
                await message.reply_to_message.copy_to(chat_id=uid)
            else:
                await bot.send_message(uid, inline_text)
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            failed += 1
    post_preview = inline_text or (message.reply_to_message.text or message.reply_to_message.caption or "[Медиа-пост]")
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("INSERT INTO broadcasts (created_at, text, sent, failed, total) VALUES (?, ?, ?, ?, ?)", (datetime.now().strftime("%d.%m.%Y, %H:%M"), post_preview[:300], sent, failed, len(user_ids)))
        await db.commit()
    await status_msg.edit_text(f"✅ <b>Рассылка завершена!</b>\n📨 Доставлено: <b>{sent}</b> • 🚫 Ошибок: <b>{failed}</b>", parse_mode="HTML")

CLAIM_FAILED_ATTEMPTS: dict[int, list[float]] = defaultdict(list)

@dp.message(F.text.startswith("/claim"))
async def cmd_claim_owner(message: Message):
    uid = message.from_user.id
    now_ts = time.time()
    recent_fails = [t for t in CLAIM_FAILED_ATTEMPTS[uid] if now_ts - t < 3600]
    CLAIM_FAILED_ATTEMPTS[uid] = recent_fails
    if len(recent_fails) >= 5:
        await message.answer("⛔ Превышено число попыток. Повторите через 1 час.")
        return
    secret_arg = message.text[6:].strip()
    if not CLAIM_SECRET:
        await message.answer("⚠️ <code>CLAIM_SECRET</code> не задан в <code>.env</code>.", parse_mode="HTML")
        return
    if not secret_arg:
        await message.answer("🔑 Укажите ключ: <code>/claim ключ</code>", parse_mode="HTML")
        return
    if not hmac.compare_digest(secret_arg, CLAIM_SECRET):
        CLAIM_FAILED_ATTEMPTS[uid].append(now_ts)
        await message.answer("❌ Неверный секретный ключ.")
        return
    CLAIM_FAILED_ATTEMPTS.pop(uid, None)
    uname = f"@{message.from_user.username}" if message.from_user.username else (message.from_user.first_name or "Владелец")
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("INSERT OR REPLACE INTO users (user_id, user_name, joined_at) VALUES (?, ?, ?)", (uid, uname, datetime.now().strftime("%d.%m.%Y, %H:%M")))
        claimed = [int(x) for x in await get_setting_list(db, "claimed_primary_owners")]
        if uid not in claimed:
            claimed.append(uid)
            await set_setting_list(db, "claimed_primary_owners", claimed)
        await set_setting_list(db, "banned_users", [int(x) for x in await get_setting_list(db, "banned_users") if int(x) != uid])
        brand_name = await get_shop_brand_name(db)
        await db.commit()
    personal_url = build_personal_url(uid, uname, is_owner=True, is_courier=True)
    try:
        await bot.set_chat_menu_button(chat_id=uid, menu_button=MenuButtonWebApp(text="Магазин", web_app=WebAppInfo(url=personal_url)))
    except Exception:
        pass
    kb = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=f"🛍 Открыть {brand_name}", web_app=WebAppInfo(url=personal_url))]], resize_keyboard=True)
    await message.answer("👑 <b>Права главного владельца активированы!</b>", reply_markup=kb, parse_mode="HTML")

@dp.message(F.text == "/backup")
async def cmd_owner_backup(message: Message):
    async with aiosqlite.connect(DB_FILE) as db:
        if not await check_is_owner(db, message.from_user.id):
            return
    status_msg = await message.answer("⏳ Формирую бэкап...")
    try:
        await send_backup_files_to_owner(message.from_user.id)
        await status_msg.delete()
    except Exception as e:
        await status_msg.edit_text(f"❌ Ошибка: {html.escape(str(e))}", parse_mode="HTML")

@dp.message(F.text.startswith("/start"))
async def cmd_start(message: Message):
    uid = message.from_user.id
    first_name = message.from_user.first_name or "друг"
    uname = f"@{message.from_user.username}" if message.from_user.username else first_name
    start_arg = (message.text or "")[6:].strip()
    shared_prod = None
    currency_lbl = "р."
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("INSERT OR REPLACE INTO users (user_id, user_name, joined_at) VALUES (?, ?, ?)", (uid, uname, datetime.now().strftime("%d.%m.%Y, %H:%M")))
        is_own = await check_is_owner(db, uid)
        is_cour = await check_is_courier(db, uid)
        brand_name = await get_shop_brand_name(db)
        welcome_tpl = await get_setting_raw(db, "welcome_text", DEFAULT_WELCOME_TEXT)
        currency_lbl = await get_setting_raw(db, "currency", "р.")
        if start_arg.startswith("prod_") and start_arg[5:].isdigit():
            pid = int(start_arg[5:])
            async with db.execute("SELECT id, title, price, old_price, icon FROM products WHERE id = ?", (pid,)) as pcur:
                shared_prod = await pcur.fetchone()
        await db.commit()
    base_personal_url = build_personal_url(uid, uname, is_owner=is_own, is_courier=is_cour)
    target_url = f"{base_personal_url}&prod={shared_prod[0]}&dl_ts={int(time.time())}" if shared_prod else base_personal_url
    try:
        await bot.set_chat_menu_button(chat_id=uid, menu_button=MenuButtonWebApp(text="Магазин", web_app=WebAppInfo(url=base_personal_url)))
    except Exception:
        pass
    kb = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=f"🛍 Открыть {brand_name}", web_app=WebAppInfo(url=base_personal_url))]], resize_keyboard=True)
    await message.answer(render_welcome_message(welcome_tpl, first_name, brand_name), reply_markup=kb, parse_mode="HTML")
    if shared_prod:
        sp_id, sp_title, sp_price, sp_old, sp_icon = shared_prod
        price_txt = f"{float(sp_price):.2f} {html.escape(currency_lbl)}"
        inline_kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"🛍 Открыть «{sp_title[:28]}»", web_app=WebAppInfo(url=target_url))]])
        await message.answer(
            f"{html.escape(sp_icon or '🛍')} <b>{html.escape(sp_title)}</b>\n💰 Цена: <b>{price_txt}</b>\n\nНажмите кнопку ниже, чтобы открыть этот товар в магазине:",
            reply_markup=inline_kb,
            parse_mode="HTML"
        )

@dp.pre_checkout_query()
async def handle_stars_pre_checkout(pre_checkout_query: PreCheckoutQuery):
    try:
        await bot.answer_pre_checkout_query(pre_checkout_query.id, ok=True)
    except Exception:
        pass

@dp.message(F.successful_payment)
async def handle_successful_stars_payment(message: Message):
    sp = message.successful_payment
    if not sp:
        return
    stars_cnt = int(sp.total_amount or 0)
    try:
        await message.answer(f"💖 <b>Спасибо за поддержку проекта!</b>\n\nПолучено <b>{stars_cnt} ⭐</b>.", parse_mode="HTML")
    except Exception:
        pass

PENDING_REVIEW_STATES: dict[int, dict] = {}

def format_review_author_label(author_mode: str, username: str, display_name: str) -> str:
    mode = (author_mode or "user").strip()
    if mode == "anon":
        return "Анонимный покупатель"
    if mode == "nick":
        return (display_name or "").strip() or (username or "").lstrip("@").strip() or "Покупатель"
    if username:
        return username if username.startswith("@") else f"@{username}"
    return (display_name or "").strip() or "Покупатель"

async def publish_review_record(uid: int, author_label: str, raw_user_name: str, order_id: str, stars: int, comment: str = ""):
    stars_clamped = max(1, min(5, int(stars)))
    stars_visual = "⭐" * stars_clamped
    now_dt = datetime.now()
    now_str = now_dt.strftime("%d.%m.%Y, %H:%M")
    date_only_str = now_dt.strftime("%d.%m.%Y")
    items_summary = ""
    async with aiosqlite.connect(DB_FILE) as db:
        async with db.execute("SELECT items FROM orders WHERE id = ?", (str(order_id),)) as cur:
            orow = await cur.fetchone()
            if orow and orow[0]:
                try:
                    items_summary = ", ".join(f"{it.get('title', 'Товар')} ×{it.get('qty', 1)}" for it in json.loads(orow[0]))
                except Exception:
                    pass
        await db.execute(
            "INSERT INTO reviews (order_id, user_id, user_name, stars, comment, items_summary, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (str(order_id), int(uid), author_label, stars_clamped, comment.strip(), items_summary, now_str)
        )
        reviews_url = await get_setting_raw(db, "reviews_channel_url", "")
        all_owners = await get_all_owner_ids(db)
        brand_name = await get_shop_brand_name(db)
        await db.commit()

    comment_block = f"\n💬 <b>Отзыв:</b> {html.escape(comment.strip())}" if comment.strip() else ""
    items_block = f"\n🛍 <b>Заказ:</b> {html.escape(items_summary)}" if items_summary else ""
    channel_post = f"🌟 <b>Новый отзыв о {html.escape(brand_name)}!</b>\n\n👤 <b>Клиент:</b> {html.escape(author_label or 'Покупатель')}\n📊 <b>Оценка:</b> {stars_visual} ({stars_clamped}/5){items_block}{comment_block}\n📅 <i>{html.escape(date_only_str)}</i>"

    target_channel = extract_tg_chat_target(reviews_url)
    published_to_channel = False
    if target_channel:
        try:
            await bot.send_message(chat_id=target_channel, text=channel_post, parse_mode="HTML")
            published_to_channel = True
        except Exception:
            pass

    owner_post = f"⭐ <b>Новый отзыв по заказу #{html.escape(str(order_id))}!</b>\n👤 Подпись: <b>{html.escape(author_label)}</b> ({html.escape(raw_user_name or 'Покупатель')}, <code>{uid}</code>)\n📊 Оценка: {stars_visual} ({stars_clamped}/5){items_block}{comment_block}\n{'✅ Опубликовано в канал отзывов' if published_to_channel else 'ℹ️ Сохранено в базе'}"
    for oid_owner in all_owners:
        if oid_owner:
            await send_tg_dm(int(oid_owner), owner_post)

def build_review_choice_keyboard(order_id: str, stars: int, current_mode: str, has_username: bool) -> InlineKeyboardMarkup:
    mode_row = []
    if has_username:
        mode_row.append(InlineKeyboardButton(text=f"{'✓ ' if current_mode == 'user' else ''}С @username", callback_data=f"revmode:{order_id}:{stars}:user"))
    mode_row.append(InlineKeyboardButton(text=f"{'✓ ' if current_mode == 'nick' else ''}Только имя", callback_data=f"revmode:{order_id}:{stars}:nick"))
    mode_row.append(InlineKeyboardButton(text=f"{'✓ ' if current_mode == 'anon' else ''}🎭 Анонимно", callback_data=f"revmode:{order_id}:{stars}:anon"))
    return InlineKeyboardMarkup(inline_keyboard=[
        mode_row,
        [InlineKeyboardButton(text="✅ Опубликовать без текста", callback_data=f"pubrev:{order_id}:{stars}:{current_mode}")]
    ])

def build_review_prompt_text(order_id: str, stars: int, author_label: str) -> str:
    return (
        f"Спасибо за оценку {'⭐' * stars} (<b>{stars}/5</b>) по заказу <b>#{html.escape(order_id)}</b>!\n\n"
        f"👤 Подпись в канале: <b>{html.escape(author_label)}</b>\n"
        f"<i>Выберите формат подписи (с @username, только имя или анонимно):</i>\n\n"
        f"✍️ Напишите ответным сообщением текст отзыва или нажмите <b>«Опубликовать без текста»</b>:"
    )

@dp.callback_query(F.data.startswith("rate:"))
async def handle_one_click_rating(callback: CallbackQuery):
    parts = (callback.data or "").split(":")
    if len(parts) < 3:
        await callback.answer("Некорректные данные оценки")
        return
    order_id = parts[1].strip()
    try:
        stars = max(1, min(5, int(parts[2])))
    except Exception:
        stars = 5
    uid = callback.from_user.id
    tg_username = f"@{callback.from_user.username}" if callback.from_user.username else ""
    display_name = f"{callback.from_user.first_name or ''} {callback.from_user.last_name or ''}".strip() or "Покупатель"
    default_mode = "user" if tg_username else "nick"
    PENDING_REVIEW_STATES[uid] = {"order_id": order_id, "stars": stars, "username": tg_username, "display_name": display_name, "author_mode": default_mode, "expires_at": time.time() + 900}
    await callback.answer(f"Оценка {'⭐' * stars} принята!")
    try:
        await callback.message.answer(build_review_prompt_text(order_id, stars, format_review_author_label(default_mode, tg_username, display_name)), parse_mode="HTML", reply_markup=build_review_choice_keyboard(order_id, stars, default_mode, bool(tg_username)))
    except Exception:
        pass

@dp.callback_query(F.data.startswith("revmode:"))
async def handle_review_author_mode(callback: CallbackQuery):
    parts = (callback.data or "").split(":")
    if len(parts) < 4:
        await callback.answer()
        return
    order_id = parts[1].strip()
    try:
        stars = max(1, min(5, int(parts[2])))
    except Exception:
        stars = 5
    chosen_mode = parts[3].strip() if parts[3].strip() in ("user", "nick", "anon") else "anon"
    uid = callback.from_user.id
    tg_username = f"@{callback.from_user.username}" if callback.from_user.username else ""
    display_name = (callback.from_user.first_name or "").strip() or "Покупатель"
    state = PENDING_REVIEW_STATES.get(uid) or {"order_id": order_id, "stars": stars, "username": tg_username, "display_name": display_name, "expires_at": time.time() + 900}
    state["author_mode"] = chosen_mode
    state["expires_at"] = time.time() + 900
    PENDING_REVIEW_STATES[uid] = state
    author_label = format_review_author_label(chosen_mode, state.get("username", tg_username), state.get("display_name", display_name))
    await callback.answer(f"Подпись: {author_label}")
    try:
        await callback.message.edit_text(build_review_prompt_text(order_id, stars, author_label), parse_mode="HTML", reply_markup=build_review_choice_keyboard(order_id, stars, chosen_mode, bool(state.get("username", tg_username))))
    except Exception:
        pass

@dp.callback_query(F.data.startswith("pubrev:"))
async def handle_publish_rating_only(callback: CallbackQuery):
    parts = (callback.data or "").split(":")
    order_id = parts[1].strip() if len(parts) > 1 else ""
    try:
        stars = max(1, min(5, int(parts[2]))) if len(parts) > 2 else 5
    except Exception:
        stars = 5
    url_mode = parts[3].strip() if len(parts) > 3 else ""
    uid = callback.from_user.id
    state = PENDING_REVIEW_STATES.pop(uid, None)
    tg_username = (state or {}).get("username") or (f"@{callback.from_user.username}" if callback.from_user.username else "")
    display_name = (state or {}).get("display_name") or (callback.from_user.first_name or "Покупатель")
    author_mode = url_mode or (state or {}).get("author_mode") or ("user" if tg_username else "nick")
    author_label = format_review_author_label(author_mode, tg_username, display_name)
    await callback.answer("✅ Отзыв опубликован!")
    await publish_review_record(uid, author_label, tg_username or display_name, order_id, stars, "")
    try:
        await callback.message.edit_text(f"✅ <b>Спасибо! Ваша оценка {'⭐' * stars} ({stars}/5) опубликована.</b>\n👤 Подпись: <b>{html.escape(author_label)}</b>", parse_mode="HTML")
    except Exception:
        pass

@dp.message(F.text & ~F.text.startswith("/"))
async def handle_pending_review_text(message: Message):
    uid = message.from_user.id
    state = PENDING_REVIEW_STATES.get(uid)
    if not state or time.time() > float(state.get("expires_at", 0)):
        PENDING_REVIEW_STATES.pop(uid, None)
        return
    PENDING_REVIEW_STATES.pop(uid, None)
    tg_username = state.get("username") or (f"@{message.from_user.username}" if message.from_user.username else "")
    display_name = state.get("display_name") or (message.from_user.first_name or "Покупатель")
    author_mode = state.get("author_mode") or ("user" if tg_username else "nick")
    author_label = format_review_author_label(author_mode, tg_username, display_name)
    await publish_review_record(uid, author_label, tg_username or display_name, state["order_id"], int(state["stars"]), (message.text or "").strip())
    await message.answer(f"✅ <b>Спасибо за ваш отзыв!</b>\n👤 Подпись: <b>{html.escape(author_label)}</b>\nОценка: {'⭐' * int(state['stars'])} ({state['stars']}/5)", parse_mode="HTML")

async def main():
    asyncio.create_task(dp.start_polling(bot))
    config = uvicorn.Config(app, host="127.0.0.1", port=8000, log_level="info")
    await uvicorn.Server(config).serve()

if __name__ == "__main__":
    asyncio.run(main())
