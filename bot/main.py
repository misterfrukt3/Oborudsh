"""Оборудыш - Mini App backend (тестовый бот).

Один процесс (python main.py):
  * aiohttp: раздача prototype/ + JSON API для Mini App (/api/...);
  * aiogram: /start с кнопкой Mini App, карточки заявок в админ-чат,
    уведомления пользователям о статусах, чат заявитель<->куратор.

Авторизация - проверка подписи Telegram initData (HMAC от токена бота).
Хранение - SQLite (bot/oborudka.db). Каталог живёт на фронте (catalog.js).

Расписание проверяется на сервере. Сводки приходят в 08:00 и 22:00 по Москве;
автоматической отмены заявок и опросов по поиску куратора нет.
"""
import asyncio
import base64
import csv
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputRichMessage,
    MenuButtonWebApp,
    Message,
    ReplyKeyboardRemove,
    WebAppInfo,
)
import aiohttp
from aiohttp import web
from dotenv import load_dotenv
import texts as tx
from media_trip import MediaTrip

MEDIA_TRIP = MediaTrip(globals())

BASE = Path(__file__).resolve().parent
load_dotenv(BASE / ".env")

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
WEBAPP_URL = os.getenv("WEBAPP_URL", "")
PORT = int(os.getenv("PORT", "8737"))
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID", "0") or 0)
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
SENIOR_ADMIN_IDS = {int(x) for x in os.getenv("SENIOR_ADMIN_IDS", "").replace(" ", "").split(",") if x}
SENIOR_ADMIN_IDS.add(538610814)  # Назначение владельцем проекта, 05.11.2026.
EXTRA_ADMIN_IDS = set()  # обычные админы, добавленные командой /addadmin (не из .env)
WEBAPP_DIR = BASE.parent / "prototype"
DB_PATH = BASE / "oborudka.db"
UPLOADS = BASE / "uploads"
# ДЕВ-режим для локальных тестов БЕЗ Telegram: DEV_USER_ID=123 в .env -
# запросы без валидной подписи считаются этим пользователем. На проде не задавать!
DEV_USER_ID = int(os.getenv("DEV_USER_ID", "0") or 0)
# автосверка Media BMSTU: опубликованный в веб CSV листа 'список ребят'. Пусто - сверка выключена (MB = авто-ok).
MB_SHEET_URL = os.getenv("MB_SHEET_URL", "")
# автосверка организаций (СО/ССФ): локальный файл, который делает bot/make_members.py из Excel. Пусто/нет - сверка выключена.
ORG_MEMBERS_FILE = os.getenv("ORG_MEMBERS_FILE", str(BASE / "org_members.csv"))
# справочник для автозаполнения по username (если файла нет - работает по старому шаблону)
DIRECTORY_FILE = os.getenv("DIRECTORY_FILE", "")
# Закрытый справочник участников: точное ФИО -> организации, отделы и роль.
MEMBERS_SHEET_ID = os.getenv("MEMBERS_SHEET_ID", "").strip()
MEMBERS_SHEET_TAB = os.getenv("MEMBERS_SHEET_TAB", "люди").strip() or "люди"
GOOGLE_SERVICE_ACCOUNT_FILE = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip()
if GOOGLE_SERVICE_ACCOUNT_FILE:
    _google_key_path = Path(GOOGLE_SERVICE_ACCOUNT_FILE)
    GOOGLE_SERVICE_ACCOUNT_FILE = str(
        _google_key_path if _google_key_path.is_absolute() else BASE / _google_key_path
    )
# Одноразовый импорт адресатов из старой кнопочной версии.
_legacy_path = Path(os.getenv("LEGACY_DB_PATH", "equipment_bot.sqlite3"))
LEGACY_DB_PATH = _legacy_path if _legacy_path.is_absolute() else BASE / _legacy_path
LEGACY_MIGRATION_PASSWORD = os.getenv("LEGACY_MIGRATION_PASSWORD", "")
LEGACY_MIGRATION_WAITING = set()


def env_bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, "1" if default else "0").strip().lower() in ("1", "true", "yes", "on")


ENABLE_PRODUCTION_ROLE = env_bool("ENABLE_PRODUCTION_ROLE")
ADMIN_ONLY_MODE = env_bool("ADMIN_ONLY_MODE")
ADMIN_ONLY_MESSAGE = "Оборудыш временно доступен только администраторам."
BOOKING_PAUSED_MESSAGE = "Новые заявки временно не принимаются."
GOOGLE_SHEETS_ENABLED = env_bool("GOOGLE_SHEETS_ENABLED")
GOOGLE_SHEET_ID = os.getenv("GOOGLE_SHEET_ID", "").strip()
GOOGLE_SERVICE_ACCOUNT_JSON_B64 = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON_B64", "").strip()
GOOGLE_SHEET_EVENTS_TAB = os.getenv("GOOGLE_SHEET_EVENTS_TAB", "Начисления").strip() or "Начисления"
GOOGLE_SHEET_SUMMARY_TAB = os.getenv("GOOGLE_SHEET_SUMMARY_TAB", "Админы").strip() or "Админы"
INVENTORY_SOURCE_SHEET_ID = os.getenv("INVENTORY_SOURCE_SHEET_ID", "").strip()
INVENTORY_SOURCE_SHEET_TAB = os.getenv("INVENTORY_SOURCE_SHEET_TAB", "Инвентарь").strip() or "Инвентарь"
GOOGLE_SHEET_REQUESTS_TAB = os.getenv("GOOGLE_SHEET_REQUESTS_TAB", "Заявки").strip() or "Заявки"
GOOGLE_SHEET_626_TAB = os.getenv("GOOGLE_SHEET_626_TAB", "626").strip() or "626"


def env_decimal(name: str, default: str) -> Decimal:
    try:
        value = Decimal(os.getenv(name, default).strip())
        if value < 0:
            raise InvalidOperation
        return value
    except (InvalidOperation, ValueError):
        return Decimal(default)


SCORE_DAILY_ADMIN = env_decimal("SCORE_DAILY_ADMIN", "0.1")
SCORE_REQUEST = env_decimal("SCORE_REQUEST", "0.01")
SCORE_626 = env_decimal("SCORE_626", "0.05")

MSK = timezone(timedelta(hours=3))
REQUEST_GRACE = timedelta(hours=6)
log = logging.getLogger("oborudka")

bot: Bot = None  # type: ignore  # создаётся в main()
BOT_USERNAME = ""
dp = Dispatcher()
SSE_CLIENTS = set()


# ================= БД =================

class ClosingConnection(sqlite3.Connection):
    """sqlite3 context manager that commits/rolls back and always closes."""

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=5, factory=ClosingConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    return conn



def studio_started(b):
    bounds = _slot_bounds(b["slot"])
    start = parse_dt(b["day"], bounds[0]) if bounds else None
    return not start or datetime.now(MSK) >= start


def workflow_schema():
    MEDIA_TRIP.schema()
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS photo_receipts(kind TEXT, ref INTEGER, digest TEXT, recipient INTEGER,
            PRIMARY KEY(kind,ref,digest,recipient));
        CREATE TABLE IF NOT EXISTS admin_offers(ref INTEGER, admin_id INTEGER, sent INTEGER DEFAULT 0,
            answer TEXT DEFAULT '', sent_at REAL DEFAULT 0, PRIMARY KEY(ref,admin_id));
        CREATE TABLE IF NOT EXISTS offer_escalations(ref INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS offer_escalation_receipts(ref INTEGER, recipient INTEGER,
            PRIMARY KEY(ref,recipient));
        CREATE TABLE IF NOT EXISTS time_changes(kind TEXT,ref INTEGER,reason TEXT,
            requested_by INTEGER,requested_at TEXT,PRIMARY KEY(kind,ref));
        CREATE TABLE IF NOT EXISTS user_preferences(user_id INTEGER PRIMARY KEY,
            start_page TEXT NOT NULL DEFAULT 'home', show_past INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS appeals(id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL, anonymous INTEGER NOT NULL DEFAULT 0,
            text TEXT NOT NULL, photo_count INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'open', created_at TEXT, closed_at TEXT, closed_by INTEGER);
        """)
        offer_columns = {
            row["name"] for row in c.execute("PRAGMA table_info(admin_offers)").fetchall()
        }
        if "sent_at" not in offer_columns:
            c.execute("ALTER TABLE admin_offers ADD COLUMN sent_at REAL DEFAULT 0")
        request_columns = {row['name'] for row in c.execute('PRAGMA table_info(requests)')}
        if request_columns and 'review_pending' not in request_columns:
            c.execute('ALTER TABLE requests ADD COLUMN review_pending INTEGER NOT NULL DEFAULT 0')
        for table in ('requests', 'b626'):
            columns = {r['name'] for r in c.execute(f'PRAGMA table_info({table})')}
            if columns and 'approved_by' not in columns:
                c.execute(f'ALTER TABLE {table} ADD COLUMN approved_by INTEGER')
                c.execute(f"ALTER TABLE {table} ADD COLUMN approved_at TEXT DEFAULT ''")
                if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='actions'").fetchone():
                    c.execute(f"""UPDATE {table} SET
                        approved_by=(SELECT admin_id FROM actions WHERE kind=? AND ref={table}.id
                            AND action='approved' ORDER BY id DESC LIMIT 1),
                        approved_at=COALESCE((SELECT ts FROM actions WHERE kind=? AND ref={table}.id
                            AND action='approved' ORDER BY id DESC LIMIT 1),'')
                        WHERE status IN ('approved','issued','ret','closed')
                        {'AND review_pending=0' if table=='requests' else ''}""", (table,table))


async def deliver_return_photos(kind, ref, curator, photos, caption):
    import hashlib
    digest = hashlib.sha256(b"".join(photos) + caption.encode()).hexdigest()
    recipients = set(filter(None, [curator, ADMIN_CHAT_ID]))
    if bot is None and DEV_USER_ID:
        return None
    if bot is None or not recipients:
        return "Не настроен получатель фотографий. Обратитесь к старшему администратору."
    for recipient in recipients:
        with db() as c:
            done = c.execute("SELECT 1 FROM photo_receipts WHERE kind=? AND ref=? AND digest=? AND recipient=?", (kind,ref,digest,recipient)).fetchone()
        if done:
            continue
        try:
            await _send_blobs(recipient, photos, caption, strict=True)
        except Exception as exc:
            return "Фото не доставлены: " + str(exc)[:250] + ". Повторите отправку — фотографии сохранены в форме."
        with db() as c:
            c.execute("INSERT OR IGNORE INTO photo_receipts VALUES(?,?,?,?)", (kind,ref,digest,recipient))
    return None


def init_db() -> None:
    workflow_schema()
    with db() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(
          id INTEGER PRIMARY KEY, name TEXT DEFAULT '', username TEXT DEFAULT '',
          photo TEXT DEFAULT '', orgs TEXT DEFAULT '[]', deps TEXT DEFAULT '[]',
          role TEXT DEFAULT 'СО/ССФ', agreed INTEGER DEFAULT 0,
          verified TEXT DEFAULT 'none', block_reason TEXT DEFAULT '', block_until TEXT DEFAULT '', created TEXT);
        CREATE TABLE IF NOT EXISTS requests(
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, items TEXT,
          dfrom TEXT, dto TEXT, event TEXT, comment TEXT DEFAULT '',
          media INTEGER DEFAULT 0, pw INTEGER DEFAULT 0,
          status TEXT DEFAULT 'new', curator INTEGER, history TEXT DEFAULT '[]',
          taken_at TEXT, returned_at TEXT, admin_msg INTEGER,
          dfrom_iso TEXT DEFAULT '', dto_iso TEXT DEFAULT '',
          tfrom TEXT DEFAULT '', tto TEXT DEFAULT '',
          created_ts REAL DEFAULT 0, notif TEXT DEFAULT '{}', escalated INTEGER DEFAULT 0,
          nums TEXT DEFAULT '{}', issued_by INTEGER, returned_by INTEGER,
          review_pending INTEGER NOT NULL DEFAULT 0, approved_by INTEGER, approved_at TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS b626(
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, day TEXT, slot TEXT,
          goal TEXT, needs TEXT DEFAULT '[]', status TEXT DEFAULT 'new',
          curator INTEGER, history TEXT DEFAULT '[]', admin_msg INTEGER,
          created_ts REAL DEFAULT 0, notif TEXT DEFAULT '{}', approved_by INTEGER, approved_at TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS messages(
          id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, ref INTEGER,
          sender INTEGER, text TEXT, tm TEXT, role TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS extra_items(
          id INTEGER PRIMARY KEY AUTOINCREMENT, cat TEXT, short TEXT UNIQUE,
          full TEXT DEFAULT '', total INTEGER DEFAULT 1, level TEXT DEFAULT '', created TEXT);
        CREATE TABLE IF NOT EXISTS cat_blocks(
          cat TEXT PRIMARY KEY, until TEXT DEFAULT '', term TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS removed_items(short TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS fav_sets(
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, name TEXT, items TEXT, created TEXT);
        CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS reads(
          user_id INTEGER, kind TEXT, ref INTEGER, seen INTEGER DEFAULT 0,
          PRIMARY KEY(user_id, kind, ref));
        CREATE TABLE IF NOT EXISTS actions(
          id INTEGER PRIMARY KEY AUTOINCREMENT, admin_id INTEGER, kind TEXT, ref INTEGER,
          action TEXT, ts TEXT);
        CREATE TABLE IF NOT EXISTS extra_admins(
          user_id INTEGER PRIMARY KEY, added_by INTEGER, added_ts TEXT);
        CREATE TABLE IF NOT EXISTS equipment_units(
          short TEXT, num INTEGER, serial TEXT DEFAULT '', note TEXT DEFAULT '',
          state TEXT DEFAULT 'ready', updated_at TEXT DEFAULT '', updated_by INTEGER,
          PRIMARY KEY(short, num));
        CREATE TABLE IF NOT EXISTS inventory_events(
          id INTEGER PRIMARY KEY AUTOINCREMENT, created_by INTEGER, created_at TEXT,
          status TEXT DEFAULT 'active', finished_at TEXT DEFAULT '',
          emergency_finished INTEGER DEFAULT 0, participants TEXT DEFAULT '[]',
          source_headers TEXT DEFAULT '[]', export_error TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS inventory_categories(
          event_id INTEGER, category TEXT, locked_by INTEGER,
          status TEXT DEFAULT 'free', started_at TEXT DEFAULT '', finished_at TEXT DEFAULT '',
          PRIMARY KEY(event_id, category));
        CREATE TABLE IF NOT EXISTS inventory_items(
          id INTEGER PRIMARY KEY AUTOINCREMENT, event_id INTEGER, equipment_id TEXT,
          category TEXT, name TEXT, inventory_num TEXT, source_data TEXT DEFAULT '{}',
          source_rental INTEGER DEFAULT 1, found INTEGER, state TEXT DEFAULT '',
          source TEXT DEFAULT '', rental INTEGER, storage_location TEXT DEFAULT '',
          issued_to TEXT DEFAULT '', issued_until TEXT DEFAULT '', comment TEXT DEFAULT '',
          checked_by INTEGER, checked_at TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS storage_locations(
          id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE, active INTEGER DEFAULT 1,
          created_by INTEGER, created_at TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS score_events(
          event_id TEXT PRIMARY KEY, happened_at TEXT, fio TEXT, admin_id INTEGER,
          kind TEXT, object_id TEXT, points TEXT, details TEXT DEFAULT '',
          status TEXT DEFAULT 'pending', attempts INTEGER DEFAULT 0,
          next_retry REAL DEFAULT 0, sent_at TEXT DEFAULT '', last_error TEXT DEFAULT '');
        CREATE INDEX IF NOT EXISTS idx_requests_user_id ON requests(user_id, id DESC);
        CREATE INDEX IF NOT EXISTS idx_requests_status_dates ON requests(status, dfrom_iso, dto_iso);
        CREATE INDEX IF NOT EXISTS idx_b626_user_id ON b626(user_id, id DESC);
        CREATE INDEX IF NOT EXISTS idx_b626_status_day ON b626(status, day);
        CREATE INDEX IF NOT EXISTS idx_messages_ref ON messages(kind, ref, id);
        CREATE INDEX IF NOT EXISTS idx_actions_ref ON actions(kind, ref, action, admin_id);
        CREATE INDEX IF NOT EXISTS idx_actions_ts ON actions(ts, admin_id);
        CREATE INDEX IF NOT EXISTS idx_score_events_due ON score_events(status, next_retry);
        CREATE INDEX IF NOT EXISTS idx_equipment_units_state ON equipment_units(short, state, num);
        CREATE INDEX IF NOT EXISTS idx_inventory_items_event_cat ON inventory_items(event_id, category, checked_at);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_inventory_one_active ON inventory_events(status) WHERE status='active';
        """)
        for location in DEFAULT_STORAGE_LOCATIONS:
            c.execute("INSERT OR IGNORE INTO storage_locations(name, active, created_by, created_at) VALUES(?,1,0,?)",
                      (location, datetime.now(MSK).strftime("%Y-%m-%d %H:%M")))
    _ensure_revision_triggers()


REVISION_TABLES = (
    "users", "requests", "b626", "messages", "extra_items", "cat_blocks",
    "removed_items", "fav_sets", "reads", "actions", "extra_admins", "equipment_units",
    "inventory_events", "inventory_categories", "inventory_items", "storage_locations",
    "trip_settings", "trip_teams", "trip_members", "trip_blocks", "trip_items",
    "trip_requests", "trip_history", "trip_outbox", "time_changes",
    "user_preferences", "appeals",
)


def _ensure_revision_triggers() -> None:
    """Change the revision after every user-visible database mutation."""
    with db() as c:
        c.execute("INSERT OR IGNORE INTO meta(k, v) VALUES('_revision', '0')")
        for table in REVISION_TABLES:
            for op in ("INSERT", "UPDATE", "DELETE"):
                name = "revision_%s_%s" % (table, op.lower())
                c.execute(
                    "CREATE TRIGGER IF NOT EXISTS %s AFTER %s ON %s "
                    "BEGIN UPDATE meta SET v=CAST(v AS INTEGER)+1 WHERE k='_revision'; END"
                    % (name, op, table)
                )


def db_revision() -> str:
    with db() as c:
        row = c.execute("SELECT v FROM meta WHERE k='_revision'").fetchone()
    return row["v"] if row else "0"


def _migrate() -> None:
    """Догоняем схему на старых базах (ALTER TABLE, если колонок нет)."""
    workflow_schema()
    adds = {
        "requests": {"dfrom_iso": "TEXT DEFAULT ''", "dto_iso": "TEXT DEFAULT ''",
                     "tfrom": "TEXT DEFAULT ''", "tto": "TEXT DEFAULT ''",
                     "created_ts": "REAL DEFAULT 0", "notif": "TEXT DEFAULT '{}'",
                     "escalated": "INTEGER DEFAULT 0", "nums": "TEXT DEFAULT '{}'",
                     "issued_by": "INTEGER", "returned_by": "INTEGER"},
        "b626": {"created_ts": "REAL DEFAULT 0", "notif": "TEXT DEFAULT '{}'"},
        "users": {"block_until": "TEXT DEFAULT ''"},
        "messages": {"role": "TEXT DEFAULT ''"},
    }
    # миграция для новой таблицы actions (полностью новые таблицы не мигрируют, но проверим на всякий случай)
    with db() as c:
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "actions" not in tables:
            c.execute("CREATE TABLE actions(id INTEGER PRIMARY KEY AUTOINCREMENT, admin_id INTEGER, kind TEXT, ref INTEGER, action TEXT, ts TEXT)")
        if "extra_admins" not in tables:
            c.execute("CREATE TABLE extra_admins(user_id INTEGER PRIMARY KEY, added_by INTEGER, added_ts TEXT)")
        if "score_events" not in tables:
            c.execute("""CREATE TABLE score_events(
              event_id TEXT PRIMARY KEY, happened_at TEXT, fio TEXT, admin_id INTEGER,
              kind TEXT, object_id TEXT, points TEXT, details TEXT DEFAULT '',
              status TEXT DEFAULT 'pending', attempts INTEGER DEFAULT 0,
              next_retry REAL DEFAULT 0, sent_at TEXT DEFAULT '', last_error TEXT DEFAULT '')""")
        if "equipment_units" not in tables:
            c.execute("""CREATE TABLE equipment_units(
              short TEXT, num INTEGER, serial TEXT DEFAULT '', note TEXT DEFAULT '',
              state TEXT DEFAULT 'ready', updated_at TEXT DEFAULT '', updated_by INTEGER,
              PRIMARY KEY(short, num))""")
    with db() as c:
        for table, cols in adds.items():
            have = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            for k, v in cols.items():
                if k not in have:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {k} {v}")
        c.executescript("""
        CREATE INDEX IF NOT EXISTS idx_requests_user_id ON requests(user_id, id DESC);
        CREATE INDEX IF NOT EXISTS idx_requests_status_dates ON requests(status, dfrom_iso, dto_iso);
        CREATE INDEX IF NOT EXISTS idx_b626_user_id ON b626(user_id, id DESC);
        CREATE INDEX IF NOT EXISTS idx_b626_status_day ON b626(status, day);
        CREATE INDEX IF NOT EXISTS idx_messages_ref ON messages(kind, ref, id);
        CREATE INDEX IF NOT EXISTS idx_actions_ref ON actions(kind, ref, action, admin_id);
        CREATE INDEX IF NOT EXISTS idx_actions_ts ON actions(ts, admin_id);
        CREATE INDEX IF NOT EXISTS idx_score_events_due ON score_events(status, next_retry);
        CREATE INDEX IF NOT EXISTS idx_equipment_units_state ON equipment_units(short, state, num);
        CREATE INDEX IF NOT EXISTS idx_inventory_items_event_cat ON inventory_items(event_id, category, checked_at);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_inventory_one_active ON inventory_events(status) WHERE status='active';
        """)
        for location in DEFAULT_STORAGE_LOCATIONS:
            c.execute("INSERT OR IGNORE INTO storage_locations(name, active, created_by, created_at) VALUES(?,1,0,?)",
                      (location, datetime.now(MSK).strftime("%Y-%m-%d %H:%M")))
    _ensure_revision_triggers()


# ---- каталог на сервере: общее кол-во по позициям (для проверки занятости) ----
TOTALS = {}
CATALOG_META = {}
BOOKING_LOCK = asyncio.Lock()
ACTION_LOCK = asyncio.Lock()


def _item_numbers(item: dict) -> list[int]:
    total = max(1, int(item.get("total") or 1))
    raw = item.get("numbers")
    if not isinstance(raw, list):
        return list(range(1, total + 1))
    numbers = []
    for value in raw:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number > 0 and number not in numbers:
            numbers.append(number)
    return sorted(numbers) or list(range(1, total + 1))


def load_catalog() -> None:
    """Загрузить каталог, включая допустимые номера экземпляров."""
    global TOTALS, CATALOG_META
    try:
        raw = (WEBAPP_DIR / "catalog.js").read_text(encoding="utf-8")
        data = json.loads(raw[raw.index("["):raw.rindex("]") + 1])
        items = [(c, i) for c in data for i in c["items"]]
        shorts = [item["short"] for _, item in items]
        if len(shorts) != len(set(shorts)):
            raise ValueError("короткие имена позиций должны быть уникальны")
        TOTALS = {
            item["short"]: int(item.get("total") or 1) for _, item in items
        }
        CATALOG_META = {
            item["short"]: {
                "cat": cat["cat"],
                "total": int(item.get("total") or 1),
                "level": item.get("level") or "",
                "numbers": _item_numbers(item),
            }
            for cat, item in items
        }
    except Exception as exc:
        TOTALS, CATALOG_META = {}, {}
        log.warning(
            "prototype/catalog.js не прочитан (%s) — проверка наличия ограничена",
            exc,
        )
    try:
        with db() as connection:
            for row in connection.execute(
                "SELECT cat, short, total, level FROM extra_items"
            ).fetchall():
                total = int(row["total"] or 1)
                TOTALS[row["short"]] = total
                CATALOG_META[row["short"]] = {
                    "cat": row["cat"],
                    "total": total,
                    "level": row["level"] or "",
                    "numbers": list(range(1, total + 1)),
                }
            for row in connection.execute(
                "SELECT short FROM removed_items"
            ).fetchall():
                TOTALS.pop(row["short"], None)
                CATALOG_META.pop(row["short"], None)
    except Exception as exc:
        log.warning("extra_items/removed_items не прочитаны: %s", exc)
    log.info("Каталог: %s позиций", len(TOTALS))


def sync_equipment_units() -> None:
    """Создать паспорта для всех допустимых номеров, не удаляя историю."""
    stamp = datetime.now(MSK).strftime("%Y-%m-%d %H:%M")
    with db() as connection:
        for short, meta in CATALOG_META.items():
            for number in meta.get("numbers") or []:
                connection.execute(
                    "INSERT OR IGNORE INTO equipment_units(short, num, updated_at) "
                    "VALUES(?,?,?)",
                    (short, number, stamp),
                )


def ready_numbers(short: str) -> list[int]:
    """Исправные номера из допустимого для позиции пула."""
    meta = CATALOG_META.get(short) or {}
    allowed = set(meta.get("numbers") or [])
    if not allowed:
        return []
    with db() as connection:
        rows = connection.execute(
            "SELECT num FROM equipment_units "
            "WHERE short=? AND state='ready' ORDER BY num",
            (short,),
        ).fetchall()
    return [row["num"] for row in rows if row["num"] in allowed]


def ready_capacity(short: str) -> int:
    """Фактическая ёмкость не превышает общее количество из таблицы."""
    meta = CATALOG_META.get(short) or {}
    return min(int(meta.get("total") or 0), len(ready_numbers(short)))


# ---- автосверка Media BMSTU по опубликованной таблице (лист 'список ребят') ----
_MB_CACHE = {"ts": 0.0, "names": None}


def _norm_name(s: str) -> str:
    return " ".join((s or "").lower().replace("ё", "е").split())

def clean_text(value, limit):
    """Очистить пользовательский текст от опасных символов и ограничить длину."""
    return str(value or "").replace("<", "").replace(">", "").replace('"', "").replace("'", "").strip()[:limit]


async def mb_members():
    """Множество нормализованных ФИО из таблицы; None - сверка выключена (URL не задан)."""
    if not MB_SHEET_URL:
        return None
    if _MB_CACHE["names"] is not None and time.time() - _MB_CACHE["ts"] < 600:
        return _MB_CACHE["names"]
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(MB_SHEET_URL, timeout=aiohttp.ClientTimeout(total=10)) as r:
                text = await r.text()
        names = set()
        for line in text.splitlines():
            for cell in line.split(","):
                n = _norm_name(cell.strip().strip('"'))
                if len(n.split()) >= 2:  # похоже на ФИО (повторы схлопнутся в set)
                    names.add(n)
        _MB_CACHE["names"] = names
        _MB_CACHE["ts"] = time.time()
        log.info("Список Media BMSTU: %s имён", len(names))
        return names
    except Exception as e:
        log.warning("MB_SHEET_URL не прочитан (%s) - регистрация MB уйдёт к старшим", e)
        return _MB_CACHE["names"] or set()


async def mb_ok(name: str) -> bool:
    members = await mb_members()
    if members is None:
        return True  # сверка выключена - MB авто-ok (как раньше)
    return _norm_name(name) in members


_ORG_CACHE = {"ts": 0.0, "names": None}


def org_members():
    """Множество нормализованных ФИО из локального файла организаций (bot/make_members.py); None - файла нет."""
    p = Path(ORG_MEMBERS_FILE)
    if not ORG_MEMBERS_FILE or not p.is_file():
        return None
    mtime = p.stat().st_mtime
    if _ORG_CACHE["names"] is not None and _ORG_CACHE["ts"] == mtime:
        return _ORG_CACHE["names"]
    names = set()
    try:
        for line in p.read_text(encoding="utf-8-sig").splitlines():
            for cell in line.split(","):
                n = _norm_name(cell.strip().strip('"'))
                if len(n.split()) >= 2:
                    names.add(n)
    except Exception as e:
        log.warning("org_members не прочитан (%s)", e)
        return _ORG_CACHE["names"] or set()
    _ORG_CACHE["names"] = names
    _ORG_CACHE["ts"] = mtime
    log.info("Список организаций: %s имён", len(names))
    return names


def org_ok(name: str) -> bool:
    members = org_members()
    if members is None:
        return False  # файла нет - организации проверяет старший вручную (как раньше)
    return _norm_name(name) in members


# ---- справочник для автозаполнения по username ----
_DIR_CACHE = {"ts": 0.0, "data": None}


def directory() -> dict:
    """Словарь username -> {name, deps: [], role}. None - справочник не настроен."""
    p = Path(DIRECTORY_FILE)
    if not DIRECTORY_FILE or not p.is_file():
        return {}
    mtime = p.stat().st_mtime
    if _DIR_CACHE["data"] is not None and _DIR_CACHE["ts"] == mtime:
        return _DIR_CACHE["data"]
    data = {}
    try:
        for line in p.read_text(encoding="utf-8-sig").splitlines():
            parts = line.split(";")
            if len(parts) >= 3:
                username = parts[0].strip()
                if not username:
                    continue
                name = parts[1].strip()
                deps = [d.strip() for d in parts[2].split(",") if d.strip()]
                role = parts[3].strip() if len(parts) > 3 else ""
                data[username] = {"name": name, "deps": deps, "role": role}
    except Exception as e:
        log.warning("directory не прочитан (%s)", e)
    _DIR_CACHE["data"] = data
    _DIR_CACHE["ts"] = mtime
    log.info("Справочник: %s записей", len(data))
    return data


_MEMBERS_CACHE = {
    "ts": 0.0,
    "by_name": None,
    "by_username": None,
    "error": "",
}


def _split_sheet_values(value: str) -> list[str]:
    return [
        part.strip()
        for part in str(value or "").split(",")
        if part.strip() and part.strip() != "-"
    ]


def _norm_username(value: str) -> str:
    value = str(value or "").strip()
    if "t.me/" in value.casefold():
        value = value.rstrip("/").rsplit("/", 1)[-1]
    return value.lstrip("@").strip().casefold()


def _member_rows(values: list[list]) -> list[dict]:
    if not values:
        return []
    headers = {str(value).strip(): index for index, value in enumerate(values[0])}
    required = {
        "ФИО", "ТГ", "Отделы Media BMSTU", "Роль Media BMSTU", "Организации"
    }
    missing = required - set(headers)
    if missing:
        raise RuntimeError(
            "В листе люди нет колонок: " + ", ".join(sorted(missing))
        )
    department_map = {"SMM": "СММ"}
    members = []
    for source in values[1:]:
        row = list(source) + [""] * len(headers)
        name = str(row[headers["ФИО"]]).strip()
        if not name:
            continue
        deps = [
            department_map.get(value, value)
            for value in _split_sheet_values(
                row[headers["Отделы Media BMSTU"]]
            )
        ]
        external_orgs = _split_sheet_values(row[headers["Организации"]])
        orgs = (["Media BMSTU"] if deps else []) + external_orgs
        role_label = str(
            row[headers["Роль Media BMSTU"]]
        ).strip().casefold()
        if role_label == "активист":
            role = "активист"
        elif role_label in ("стажёр", "стажер"):
            role = "стажёр"
        elif external_orgs:
            role = "СО/ССФ"
        else:
            role = ""
        members.append({
            "name": name,
            "telegram": str(row[headers["ТГ"]]).strip(),
            "orgs": list(dict.fromkeys(orgs)),
            "deps": list(dict.fromkeys(deps)),
            "role": role,
        })
    return members


def _build_member_directory(values: list[list]) -> dict[str, list[dict]]:
    by_name: dict[str, list[dict]] = {}
    for member in _member_rows(values):
        by_name.setdefault(_norm_name(member["name"]), []).append(member)
    return by_name


def _merge_members(matches: list[dict]) -> dict:
    role_order = {"": 0, "СО/ССФ": 1, "стажёр": 2, "активист": 3}
    merged = {
        "name": matches[0]["name"],
        "telegram": matches[0]["telegram"],
        "orgs": [],
        "deps": [],
        "role": "",
    }
    for member in matches:
        for key in ("orgs", "deps"):
            for value in member[key]:
                if value not in merged[key]:
                    merged[key].append(value)
        if role_order.get(member["role"], 0) > role_order.get(merged["role"], 0):
            merged["role"] = member["role"]
    if not merged["role"]:
        merged["role"] = (
            "активист" if "Media BMSTU" in merged["orgs"] else "СО/ССФ"
        )
    return merged


def _build_member_username_directory(values: list[list]) -> dict[str, dict]:
    grouped: dict[str, list[dict]] = {}
    for member in _member_rows(values):
        username = _norm_username(member["telegram"])
        if username:
            grouped.setdefault(username, []).append(member)
    return {
        username: _merge_members(matches)
        for username, matches in grouped.items()
    }


def _members_snapshot(force: bool = False) -> dict[str, list[dict]]:
    if not MEMBERS_SHEET_ID:
        return {}
    if (
        not force
        and _MEMBERS_CACHE["by_name"] is not None
        and time.time() - _MEMBERS_CACHE["ts"] < 600
    ):
        return _MEMBERS_CACHE["by_name"]
    try:
        service = _google_service(readonly=True)
        result = (
            service.spreadsheets()
            .values()
            .get(
                spreadsheetId=MEMBERS_SHEET_ID,
                range=_score_tab_range(MEMBERS_SHEET_TAB, "A:E"),
            )
            .execute()
        )
        values = result.get("values", [])
        by_name = _build_member_directory(values)
        by_username = _build_member_username_directory(values)
        _MEMBERS_CACHE.update({
            "ts": time.time(),
            "by_name": by_name,
            "by_username": by_username,
            "error": "",
        })
        log.info(
            "Лист люди: %s ФИО, %s Telegram-ников",
            len(by_name),
            len(by_username),
        )
        return by_name
    except Exception as exc:
        _MEMBERS_CACHE["error"] = str(exc)
        if _MEMBERS_CACHE["by_name"] is not None:
            log.warning(
                "Лист люди временно недоступен, используется кэш: %s", exc
            )
            return _MEMBERS_CACHE["by_name"]
        raise


def _lookup_member_sync(name: str, force: bool = False) -> dict:
    if not MEMBERS_SHEET_ID:
        return {"status": "disabled", "member": None}
    try:
        matches = _members_snapshot(force).get(_norm_name(name), [])
    except Exception as exc:
        return {"status": "error", "member": None, "error": str(exc)}
    if not matches:
        return {"status": "not_found", "member": None}
    if len(matches) != 1:
        return {"status": "duplicate", "member": None}
    return {"status": "found", "member": matches[0]}


def _lookup_member_by_username_sync(
    username: str, force: bool = False
) -> dict:
    if not MEMBERS_SHEET_ID:
        return {"status": "disabled", "member": None}
    normalized = _norm_username(username)
    if not normalized:
        return {"status": "no_username", "member": None}
    try:
        _members_snapshot(force)
        member = (_MEMBERS_CACHE["by_username"] or {}).get(normalized)
    except Exception as exc:
        return {"status": "error", "member": None, "error": str(exc)}
    if not member:
        return {"status": "not_found", "member": None}
    return {"status": "found", "member": member}


async def lookup_member(name: str, force: bool = False) -> dict:
    return await asyncio.to_thread(_lookup_member_sync, name, force)


async def lookup_member_by_username(
    username: str, force: bool = False
) -> dict:
    return await asyncio.to_thread(
        _lookup_member_by_username_sync, username, force
    )


ACTIVE_STS = ("new", "curator", "approved", "issued", "ret")


def _intervals_overlap(start_a, end_a, start_b, end_b) -> bool:
    """Полуоткрытые интервалы: соседние брони не конфликтуют."""
    return bool(start_a and end_a and start_b and end_b and start_a < end_b and end_a > start_b)


def _request_interval(d1: str, d2: str, t1: str, t2: str):
    return parse_dt(d1, t1 or "00:00"), parse_dt(d2, t2 or "23:59")


def busy_map(d1: str, d2: str, t1: str = "00:00", t2: str = "23:59",
             exclude_rid: int = 0) -> dict:
    """Сколько единиц занято на точном пересечении дат и времени."""
    out, events = {}, {}
    wanted_start, wanted_end = _request_interval(d1, d2, t1, t2)
    if not wanted_start or not wanted_end:
        return out
    with db() as c:
        rows = c.execute(
            "SELECT id, items, dfrom_iso, dto_iso, tfrom, tto FROM requests "
            "WHERE status IN (%s) AND dfrom_iso<>'' "
            "AND dfrom_iso<=? AND dto_iso>=? AND id<>?" % ",".join("?" * len(ACTIVE_STS)),
            (*ACTIVE_STS, d2, d1, exclude_rid)).fetchall()
    for r in rows:
        start, end = _request_interval(
            r["dfrom_iso"], r["dto_iso"], r["tfrom"], r["tto"]
        )
        if not _intervals_overlap(start, end, wanted_start, wanted_end):
            continue
        for s, q in json.loads(r["items"]):
            events.setdefault(s, []).extend([(max(start, wanted_start), int(q)), (min(end, wanted_end), -int(q))])
    for short, points in events.items():
        current = peak = 0
        for _, delta in sorted(points):
            current += delta
            peak = max(peak, current)
        out[short] = peak
    return out


def check_availability(items, d1, d2, t1="00:00", t2="23:59", exclude_rid=0):
    """None, если всё свободно; иначе текст ошибки."""
    if not TOTALS or not d1 or not d2:
        return None
    busy = busy_map(d1, d2, t1, t2, exclude_rid)
    bad = [s for s, q in items
           if s in CATALOG_META and busy.get(s, 0) + int(q) > ready_capacity(s)]
    if bad:
        return "На выбранные даты не хватает исправных экземпляров: " + ", ".join(bad) + ". Уберите позиции или смените даты."
    return None


def _parse_iso_day(value):
    try: return datetime.strptime(value or "", "%Y-%m-%d").date()
    except (TypeError, ValueError): return None


def _valid_time(value):
    try:
        datetime.strptime(value or "", "%H:%M")
        return True
    except (TypeError, ValueError):
        return False


def equipment_schedule_error(d1, d2, uid):
    if not is_senior(uid) and any(day and day.weekday() == 6 for day in (_parse_iso_day(d1), _parse_iso_day(d2))):
        return "Выдача и возврат оборудования по воскресеньям недоступны. Выберите другой день."
    return None


def equipment_action_error(uid):
    if datetime.now(MSK).weekday() == 6 and not is_senior(uid):
        return "Выдача и сдача оборудования по воскресеньям недоступны."
    return None


def validate_request_window(d1, d2, t1, t2, uid=None):
    first, last = _parse_iso_day(d1), _parse_iso_day(d2)
    start, end = _request_interval(d1, d2, t1, t2)
    if not first or not last or not _valid_time(t1) or not _valid_time(t2):
        return "Укажите корректные даты и время."
    if not start or not end or end <= start:
        return "Дата возврата должна быть позже даты получения."
    if (last - first).days > 61: return "Максимальный срок бронирования — 62 дня."
    current_minute = datetime.now(MSK).replace(second=0, microsecond=0)
    if start < current_minute:
        return "Нельзя поставить получение на прошедшее время."
    if uid is not None:
        error = equipment_schedule_error(d1, d2, uid)
        if error:
            return error
        if not is_admin(uid) and start > current_minute + timedelta(days=7):
            return "Заявку можно подать не раньше чем за 7 дней до выдачи."
    return None


def _active_cat_blocks():
    with db() as c: rows = c.execute("SELECT cat, until FROM cat_blocks").fetchall()
    return {r["cat"] for r in rows if not r["until"] or not _cat_until_passed(r["until"])}


def validate_items(uid, raw_items, media=False, allow_restricted=False):
    if not isinstance(raw_items, list) or not raw_items: return None, "Добавьте хотя бы одну позицию в заявку."
    blocks, user, out, seen = _active_cat_blocks(), get_user(uid), [], set()
    role = user["role"] if user else ""
    for pair in raw_items:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2: return None, "Некорректный формат позиции."
        short, qty = pair
        if not isinstance(short, str): return None, "Некорректное название позиции."
        if not short or short in seen or short not in CATALOG_META: return None, "В заявке есть неизвестная или повторяющаяся позиция."
        if isinstance(qty, bool): return None, "Некорректное количество экземпляров."
        try: qty = int(qty)
        except (TypeError, ValueError): return None, "Некорректное количество экземпляров."
        meta = CATALOG_META[short]
        if qty < 1 or qty > meta["total"]: return None, "Количество экземпляров превышает доступное в каталоге."
        if meta["cat"] in blocks: return None, "Категория «%s» временно недоступна." % meta["cat"]
        if meta["level"] == "none":
            return None, "Эта позиция сейчас не выдаётся."
        if not allow_restricted:
            if meta["level"] == "глава" and not is_senior(uid): return None, "Эта позиция доступна только старшим администраторам."
            if meta["level"] == "акт" and role not in ("активист", "production") and not media: return None, "Эта позиция доступна активистам или ответственному за медиа."
        out.append([short, qty]); seen.add(short)
    return out, None


def _slot_bounds(slot):
    try:
        a, b = (slot or "").replace("–", "-").replace("—", "-").split("-", 1); a, b = a.strip(), b.strip()
        return (a, b) if _valid_time(a) and _valid_time(b) and b > a else None
    except (AttributeError, ValueError): return None


def studio_schedule_error(day, start, uid):
    date = _parse_iso_day(day)
    if date and not is_admin(uid):
        if date.weekday() == 6:
            return "По воскресеньям бронирование 626 недоступно. Выберите другой день."
        if date.weekday() == 0 and start < '14:00':
            return "По понедельникам 626 доступна с 14:00. Выберите другое время."
    return None


def validate_626_window(day, slot, uid=None):
    date, bounds = _parse_iso_day(day), _slot_bounds(slot)
    if not date or not bounds:
        return None, "Укажите корректную дату и время для 626."
    start, end = parse_dt(day, bounds[0]), parse_dt(day, bounds[1])
    if not start or not end or end <= start:
        return None, "Время окончания должно быть позже времени начала."
    if start < datetime.now(MSK).replace(second=0, microsecond=0):
        return None, "Нельзя поставить бронь 626 на прошедшее время."
    if uid is not None:
        error = studio_schedule_error(day, bounds[0], uid)
        if error:
            return None, error
    return bounds[0] + "–" + bounds[1], None


def _numbers_from_value(value):
    vals, out = (value if isinstance(value, list) else [value]), []
    for value in vals:
        try: out.append(int(value))
        except (TypeError, ValueError): pass
    return out


def held_units(short, exclude_rid=0):
    with db() as c:
        rows = c.execute("SELECT id,user_id,nums FROM requests WHERE status IN ('issued','ret') AND id<>?", (exclude_rid,)).fetchall()
    return [{"num": n, "requestId": r["id"], "holder": _disp_user(r["user_id"])}
            for r in rows for n in _numbers_from_value(json.loads(r["nums"] or "{}").get(short))]


def used_numbers(short, d1, d2, t1="00:00", t2="23:59", exclude_rid=0):
    # A physical handover is blocked until the previous return is accepted.
    used = {unit["num"] for unit in held_units(short, exclude_rid)}
    wanted_start, wanted_end = _request_interval(d1, d2, t1, t2)
    with db() as c:
        rows = c.execute("SELECT nums,dfrom_iso,dto_iso,tfrom,tto FROM requests WHERE status IN ('new','curator','approved') AND id<>?", (exclude_rid,)).fetchall()
    for row in rows:
        start, end = _request_interval(row["dfrom_iso"], row["dto_iso"], row["tfrom"], row["tto"])
        if _intervals_overlap(start, end, wanted_start, wanted_end):
            used.update(_numbers_from_value(json.loads(row["nums"] or "{}").get(short)))
    return used


def assign_numbers(items, d1, d2, t1="00:00", t2="23:59",
                   exclude_rid=0, preferred=None):
    """Назначить только исправные и свободные номера, проверив выбор администратора."""
    result, preferred = {}, preferred or {}
    for short, qty in items:
        used = used_numbers(short, d1, d2, t1, t2, exclude_rid)
        free = [num for num in ready_numbers(short) if num not in used]
        wanted = _numbers_from_value(preferred.get(short))
        chosen = wanted if len(wanted) == int(qty) else free[:int(qty)]
        if len(set(chosen)) != int(qty) or any(num not in free for num in chosen):
            holders = held_units(short, exclude_rid)
            detail = "; ".join("№%s у %s (заявка %s)" % (h["num"], h["holder"], h["requestId"]) for h in holders)
            return None, "Не хватает исправных свободных экземпляров позиции «%s». %s" % (short, detail)
        result[short] = chosen
    return result, None


def dayload_map() -> dict:
    """Сколько активных заявок пересекает каждый день (для подсветки календаря)."""
    out = {}
    with db() as c:
        rows = c.execute(
            "SELECT dfrom_iso, dto_iso FROM requests WHERE status IN (%s) AND dfrom_iso<>''"
            % ",".join("?" * len(ACTIVE_STS)), ACTIVE_STS).fetchall()
    for r in rows:
        try:
            d = datetime.strptime(r["dfrom_iso"], "%Y-%m-%d")
            end = datetime.strptime(r["dto_iso"], "%Y-%m-%d")
        except ValueError:
            continue
        for _ in range(62):  # защита от кривых диапазонов
            iso = d.strftime("%Y-%m-%d")
            out[iso] = out.get(iso, 0) + 1
            if d >= end:
                break
            d += timedelta(days=1)
    return out


def busy626_map() -> dict:
    """{день: [{from, to}]} по активным броням 626."""
    out = {}
    with db() as c:
        rows = c.execute("SELECT day, slot FROM b626 WHERE status IN ('new','approved')").fetchall()
    for r in rows:
        bounds = _slot_bounds(r["slot"])
        if bounds:
            out.setdefault(r["day"], []).append({"from": bounds[0], "to": bounds[1]})
    for intervals in out.values():
        intervals.sort(key=lambda item: (item["from"], item["to"]))
    return out


def studio_conflict(day: str, slot: str, exclude_bid: int = 0) -> bool:
    wanted = _slot_bounds(slot)
    if not wanted:
        return True
    wanted_start, wanted_end = parse_dt(day, wanted[0]), parse_dt(day, wanted[1])
    with db() as c:
        rows = c.execute(
            "SELECT slot FROM b626 WHERE day=? AND status IN ('new','approved') AND id<>?",
            (day, exclude_bid),
        ).fetchall()
    for row in rows:
        bounds = _slot_bounds(row["slot"])
        if bounds and _intervals_overlap(
            parse_dt(day, bounds[0]), parse_dt(day, bounds[1]), wanted_start, wanted_end
        ):
            return True
    return False


def parse_dt(iso: str, hm: str):
    try:
        return datetime.strptime(iso + " " + (hm or "23:59"), "%Y-%m-%d %H:%M").replace(tzinfo=MSK)
    except Exception:
        return None


def request_grace_expired(now: datetime, planned_at: datetime) -> bool:
    """Выдача/возврат считаются просроченными только после полного шестичасового запаса."""
    return bool(planned_at and now > planned_at + REQUEST_GRACE)


def now_str() -> str:
    return datetime.now(MSK).strftime("%d.%m, %H:%M")


def get_user(uid: int):
    with db() as c:
        return c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()


def is_senior(uid: int) -> bool:
    return uid in SENIOR_ADMIN_IDS


def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS or uid in SENIOR_ADMIN_IDS or uid in EXTRA_ADMIN_IDS


# ================= initData =================

def check_init_data(raw: str):
    """Проверка подписи Telegram WebApp initData. Возвращает dict user или None."""
    try:
        data = dict(parse_qsl(raw, keep_blank_values=True))
        got_hash = data.pop("hash", "")
        dcs = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, got_hash):
            return None
        if time.time() - int(data.get("auth_date", "0")) > 86400:
            return None
        return json.loads(data["user"])
    except Exception:
        return None


def touch_user(tg_user: dict):
    """Обновить username/фото/короткое имя из initData при каждом входе."""
    uid = tg_user["id"]
    uname = tg_user.get("username", "")
    photo = tg_user.get("photo_url", "")
    with db() as c:
        if not c.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone():
            c.execute("INSERT INTO users(id, username, photo, created) VALUES(?,?,?,?)",
                      (uid, uname, photo, now_str()))
        else:
            c.execute("""UPDATE users SET username=?, photo=?
                         WHERE id=? AND (username<>? OR photo<>?)""",
                      (uname, photo, uid, uname, photo))


# ================= Сериализация для фронта =================

def _disp_user(uid) -> str:
    u = get_user(uid) if uid else None
    if not u:
        return "админ"
    return ("@" + u["username"]) if u["username"] else (u["name"] or "админ")


def _disp_user_from(users: dict, uid) -> str:
    u = users.get(uid) if uid else None
    if not u:
        return "админ"
    return ("@" + u["username"]) if u["username"] else (u["name"] or "админ")


def _shape_chat(rows, owner_id: int, curator_id=None):
    out = []
    for m in rows:
        role = m["role"] or ""
        if m["sender"] == owner_id:
            label = "Пользователь"
        elif role == "senior":            # красным - только если писали из панели старшего
            label = "Старший"
        elif curator_id and m["sender"] == curator_id:
            label = "Куратор"
        else:
            label = "Админ"
        out.append({"who": "me" if m["sender"] == owner_id else "them", "text": m["text"], "tm": m["tm"],
                    "senior": role == "senior", "label": label})
    return out


def _unread_from(rows, seen: int, viewer: int) -> int:
    return sum(1 for row in rows if row["id"] > seen and row["sender"] != viewer)


def shape_req(r, viewer: int, users=None, messages=None, seen=None) -> dict:
    users = users or {}
    messages = messages or {}
    seen = seen or {}
    author = users.get(r["user_id"]) if users else get_user(r["user_id"])
    deps = json.loads(author["deps"]) if author else []
    can_chat = viewer == r["user_id"] or is_admin(viewer)
    chat_rows = messages.get(("req", r["id"]), []) if can_chat else []
    return {
        "id": r["id"], "me": r["user_id"] == viewer, "curMe": r["curator"] == viewer,
        "author": (author["name"] or _disp_user_from(users, r["user_id"])) if author else "?",
        "dep": deps[0] if deps else "",
        "deps": deps, "orgs": json.loads(author['orgs']) if author else [],
        "items": json.loads(r["items"]), "event": r["event"], "comment": r["comment"],
        "from": r["dfrom"], "to": r["dto"], "status": r["status"],
        "d1Iso": r["dfrom_iso"], "d2Iso": r["dto_iso"], "t1": r["tfrom"], "t2": r["tto"],
        "curator": _disp_user_from(users, r["curator"]) if r["curator"] else None,
        "approvedBy": (_disp_user_from(users, r['approved_by']) if r['approved_by'] in users else f"ID {r['approved_by']}") if r['approved_by'] else None,
        "approvedAt": r['approved_at'] or '',
        "pwUsed": bool(r["pw"]), "media": bool(r["media"]), "escalated": bool(r["escalated"]),
        "lateNote": late_note(r),
        "adminWarnings": booking_admin_warnings(r) if is_admin(viewer) else [],
        "reviewPending": bool(r['review_pending']),
        "timeChange": time_change('req', r['id']),
        "takenAt": r["taken_at"], "returnedAt": r["returned_at"],
        "history": json.loads(r["history"]),
        "chat": _shape_chat(chat_rows, r["user_id"], r["curator"]) if can_chat else [],
        "unread": _unread_from(chat_rows, seen.get(("req", r["id"]), 0), viewer) if can_chat else 0,
        "nums": json.loads(r["nums"] or "{}") if is_admin(viewer) else {},
        "issuedBy": _disp_user_from(users, r["issued_by"]) if r["issued_by"] else None,
        "returnedBy": _disp_user_from(users, r["returned_by"]) if r["returned_by"] else None,
    }


def shape_626(b, viewer: int, users=None, messages=None, seen=None) -> dict:
    users = users or {}
    messages = messages or {}
    seen = seen or {}
    author = users.get(b["user_id"]) if users else get_user(b["user_id"])
    can_chat = viewer == b["user_id"] or is_admin(viewer)
    chat_rows = messages.get(("626", b["id"]), []) if can_chat else []
    return {
        "id": b["id"], "me": b["user_id"] == viewer, "curMe": b["curator"] == viewer,
        "author": (author["name"] or _disp_user_from(users, b["user_id"])) if author else "?",
        "dep": (json.loads(author['deps']) or [''])[0] if author else '',
        "deps": json.loads(author['deps']) if author else [],
        "orgs": json.loads(author['orgs']) if author else [],
        "when": b["day"], "slot": b["slot"], "goal": b["goal"],
        "needs": json.loads(b["needs"]), "status": b["status"],
        "curator": _disp_user_from(users, b["curator"]) if b["curator"] else None,
        "approvedBy": (_disp_user_from(users, b['approved_by']) if b['approved_by'] in users else f"ID {b['approved_by']}") if b['approved_by'] else None,
        "approvedAt": b['approved_at'] or '',
        "lateNote": studio_late_note(b),
        "adminWarnings": booking_admin_warnings(b, studio=True) if is_admin(viewer) else [],
        "timeChange": time_change('626', b['id']),
        "history": json.loads(b["history"]),
        "chat": _shape_chat(chat_rows, b["user_id"], b["curator"]) if can_chat else [],
        "unread": _unread_from(chat_rows, seen.get(("626", b["id"]), 0), viewer) if can_chat else 0,
    }


def _block_expired(until: str) -> bool:
    if not until:
        return False
    try:
        return datetime.now(MSK).date() >= datetime.strptime(until, "%Y-%m-%d").date()
    except ValueError:
        return False


def _cat_until_passed(s: str) -> bool:
    """Истёк ли срок блокировки категории. Понимает "YYYY-MM-DD HH:MM" (новый формат, час-точный)
    и старые ISO/ДД.ММ.ГГГГ без времени (только по дате, для обратной совместимости)."""
    s = (s or "").strip()
    try:
        return datetime.now(MSK) >= datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=MSK)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y"):
        try:
            return datetime.now(MSK).date() > datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return False


def unit_summary() -> list:
    """Краткие паспорта только для позиций, которые существуют в текущем каталоге."""
    with db() as c:
        rows = c.execute("SELECT * FROM equipment_units ORDER BY short COLLATE NOCASE, num").fetchall()
    return [{
        "short": row["short"], "num": row["num"], "serial": row["serial"],
        "note": row["note"], "state": row["state"], "updatedAt": row["updated_at"],
        "updatedBy": _disp_user(row["updated_by"]) if row["updated_by"] else "система",
    } for row in rows
      if row["short"] in CATALOG_META
      and row["num"] in CATALOG_META[row["short"]].get("numbers", [])]


def unit_passport(short: str, num: int):
    with db() as c:
        unit = c.execute(
            "SELECT * FROM equipment_units WHERE short=? AND num=?", (short, num)
        ).fetchone()
        reqs = c.execute(
            "SELECT * FROM requests WHERE nums<>'{}' ORDER BY id DESC"
        ).fetchall()
    if (not unit or short not in CATALOG_META
            or num not in CATALOG_META[short].get("numbers", [])):
        return None
    history = []
    for row in reqs:
        try:
            nums = json.loads(row["nums"] or "{}")
        except (TypeError, ValueError):
            nums = {}
        if num not in _numbers_from_value(nums.get(short)):
            continue
        history.append({
            "requestId": row["id"], "user": _disp_user(row["user_id"]),
            "from": row["dfrom"], "to": row["dto"], "status": row["status"],
            "issuedBy": _disp_user(row["issued_by"]) if row["issued_by"] else "—",
            "returnedBy": _disp_user(row["returned_by"]) if row["returned_by"] else "—",
            "takenAt": row["taken_at"] or "—", "returnedAt": row["returned_at"] or "—",
        })
    return {
        "short": unit["short"], "num": unit["num"], "serial": unit["serial"],
        "note": unit["note"], "state": unit["state"], "updatedAt": unit["updated_at"],
        "updatedBy": _disp_user(unit["updated_by"]) if unit["updated_by"] else "система",
        "history": history,
    }


def boot_payload(uid: int) -> dict:
    with db() as c:
        users = {row["id"]: row for row in c.execute("SELECT * FROM users").fetchall()}
    u = users.get(uid)
    if u and u["verified"] == "blocked" and _block_expired(u["block_until"]):
        with db() as c:  # срок блокировки истёк - снимаем сами
            c.execute("UPDATE users SET verified='ok', block_reason='', block_until='' WHERE id=?", (uid,))
        with db() as c:
            users = {row["id"]: row for row in c.execute("SELECT * FROM users").fetchall()}
        u = users.get(uid)
    adm, sen = is_admin(uid), is_senior(uid)
    with db() as c:
        if adm:
            reqs = c.execute("SELECT * FROM requests ORDER BY id DESC").fetchall()
            b626s = c.execute("SELECT * FROM b626 ORDER BY id DESC").fetchall()
        else:
            reqs = c.execute("SELECT * FROM requests WHERE user_id=? ORDER BY id DESC", (uid,)).fetchall()
            b626s = c.execute("SELECT * FROM b626 WHERE user_id=? ORDER BY id DESC", (uid,)).fetchall()
        message_rows = c.execute("SELECT * FROM messages ORDER BY id").fetchall()
        read_rows = c.execute("SELECT kind, ref, seen FROM reads WHERE user_id=?", (uid,)).fetchall()
        extra_items = c.execute("SELECT * FROM extra_items ORDER BY id").fetchall()
        cat_blocks = c.execute("SELECT * FROM cat_blocks").fetchall()
        removed_items = c.execute("SELECT short FROM removed_items").fetchall()
        fav_sets = c.execute("SELECT * FROM fav_sets WHERE user_id=? ORDER BY id", (uid,)).fetchall()
        pend = c.execute("SELECT * FROM users WHERE verified='pending'").fetchall() if sen else []
        allu = c.execute("SELECT * FROM users WHERE agreed=1 ORDER BY name").fetchall() if sen else []
        preferences = c.execute('SELECT start_page,show_past FROM user_preferences WHERE user_id=?',(uid,)).fetchone()
        appeals = c.execute('SELECT * FROM appeals ORDER BY id DESC' if adm else
                            'SELECT * FROM appeals WHERE user_id=? ORDER BY id DESC', () if adm else (uid,)).fetchall()
    messages = {}
    for row in message_rows:
        messages.setdefault((row["kind"], row["ref"]), []).append(row)
    seen = {(row["kind"], row["ref"]): row["seen"] for row in read_rows}
    out = {
        "ok": True, "isAdmin": adm, "isSenior": sen,
        "mediaTrip": MEDIA_TRIP.payload(uid),
        "revision": db_revision(),
        "features": {"productionRole": ENABLE_PRODUCTION_ROLE, "adminOnly": ADMIN_ONLY_MODE},
        "registered": bool(u and u["agreed"]),
        "verified": u["verified"] if u else "none",
        "blockReason": (u["block_reason"] if u else "") or "",
        "requests": [shape_req(r, uid, users, messages, seen) for r in reqs],
        "bookings626": [shape_626(b, uid, users, messages, seen) for b in b626s],
        "dayload": dayload_map(),
        "busy626": busy626_map(),
        "inventoryActive": inventory_is_active(),
        "preferences": {"startPage": preferences['start_page'] if preferences else 'home',
                        "showPast": bool(preferences['show_past']) if preferences else True},
        "appeals": [{"id": a['id'], "me": a['user_id']==uid,
            "author": 'Аноним' if a['anonymous'] else _disp_user_from(users,a['user_id']),
            "anonymous": bool(a['anonymous']), "text": a['text'], "photoCount": a['photo_count'],
            "status": a['status'], "createdAt": a['created_at'], "closedAt": a['closed_at'],
            "closedBy": _disp_user_from(users,a['closed_by']) if a['closed_by'] else None,
            "chat": _shape_chat(messages.get(('appeal',a['id']),[]),a['user_id']),
            "unread": _unread_from(messages.get(('appeal',a['id']),[]),seen.get(('appeal',a['id']),0),uid)
        } for a in appeals],
    }
    inv = inventory_payload(uid)
    if (inv.get("active") and (inv.get("isParticipant") or inv.get("canManage"))) or sen:
        out["inventory"] = inv
    out["extraItems"] = [{"cat": r["cat"], "short": r["short"], "full": r["full"],
                          "total": r["total"], "level": r["level"] or None} for r in extra_items]
    out["catBlocks"] = {r["cat"]: {"until": r["until"], "term": r["term"]} for r in cat_blocks}
    out["removedItems"] = [r["short"] for r in removed_items]
    out["favSets"] = [{"id": r["id"], "name": r["name"], "items": json.loads(r["items"])} for r in fav_sets]
    if adm:
        out["equipmentUnits"] = unit_summary()
    if u:
        orgs = json.loads(u["orgs"])
        out["profile"] = {
            "name": u["name"], "short": short_name(u["name"]) or _disp_user_from(users, uid),
            "tg": ("@" + u["username"]) if u["username"] else "",
            "photo": u["photo"], "orgs": orgs, "deps": json.loads(u["deps"]),
            "status": u["role"],
        }
    if sen:
        out["verifQueue"] = [{
            "id": p["id"], "name": p["name"] or _disp_user_from(users, p["id"]),
            "org": ", ".join(json.loads(p["orgs"])), "role": p["role"],
            "tg": "@" + p["username"] if p["username"] else "id " + str(p["id"]),
        } for p in pend]
        out["users"] = [{
            "id": x["id"], "name": x["name"], "org": ", ".join(json.loads(x["orgs"])) or "-",
            "dep": ", ".join(json.loads(x["deps"])) or "-", "role": x["role"],
            "tg": "@" + x["username"] if x["username"] else "", "ok": x["verified"] == "ok",
            "verified": x["verified"], "reason": x["block_reason"] or "",
        } for x in allu]
    return out


def short_name(full: str) -> str:
    p = (full or "").split()
    return (p[1] + " " + p[0]) if len(p) >= 2 else full


# ================= Уведомления =================

async def notify(uid: int, text: str, reply_markup: InlineKeyboardMarkup = None, strict=False) -> None:
    if bot is None or not uid:
        if strict and not DEV_USER_ID:
            raise RuntimeError('Telegram-бот не запущен')
        return
    try:
        await bot.send_message(uid, text, reply_markup=reply_markup)
    except Exception as e:
        log.warning("notify %s failed: %s", uid, e)
        if strict:
            raise


async def notify_seniors(text: str) -> None:
    for uid in SENIOR_ADMIN_IDS:
        await notify(uid, text)


def app_button() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=tx.APP_BUTTON_TEXT, web_app=WebAppInfo(url=WEBAPP_URL)),
    ]])


def request_button(request_id: int, admin: bool = False, kind: str = 'req') -> InlineKeyboardMarkup:
    """Открыть Mini App сразу на пользовательской или админской карточке заявки."""
    parts = urlsplit(WEBAPP_URL)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.update({
        "open": "request",
        "requestId": str(request_id),
        "mode": "admin" if admin else "user",
    })
    if kind!='req':
        query['kind']=kind
    url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Открыть заявку", web_app=WebAppInfo(url=url)),
    ]])


def deeplink_kb() -> InlineKeyboardMarkup:
    """Для групп/каналов web_app-кнопки запрещены - даём t.me-ссылку."""
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=tx.DEEPLINK_BUTTON_TEXT, url=f"https://t.me/{BOT_USERNAME}?startapp"),
    ]])


def channel_request_button(request_id: int) -> InlineKeyboardMarkup:
    """В канале открываем админскую карточку через startapp, без web_app."""
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="Открыть заявку",
            url=f"https://t.me/{BOT_USERNAME}?startapp=request_{request_id}_admin",
        ),
    ]])


ST_LABEL = tx.STATUS_LABELS


def _risk_notes_for_point(day: str, hm: str, label: str) -> list[str]:
    notes = []
    try:
        date = datetime.strptime(day, "%Y-%m-%d").date()
        today = datetime.now(MSK).date()
        if date == today:
            notes.append(f"{label} сегодня")
        elif date == today + timedelta(days=1):
            notes.append(f"{label} завтра")
        if date.weekday() == 6:
            notes.append(f"{label} в воскресенье")
        if date.weekday() == 5 and hm >= "18:00":
            notes.append(f"{label} в субботу после 18:00")
        if hm < "09:00" or hm > "21:30":
            notes.append(f"{label} вне обычного времени 09:00–21:30")
    except (TypeError, ValueError):
        pass
    return notes


def late_note(r) -> str:
    notes = _risk_notes_for_point(r["dfrom_iso"], r["tfrom"] or "", "выдача")
    notes.extend(_risk_notes_for_point(r["dto_iso"], r["tto"] or "", "приём"))
    if any(day and day.weekday() == 5 for day in (_parse_iso_day(r['dfrom_iso']), _parse_iso_day(r['dto_iso']))):
        notes.append('команда может отменить субботнюю заявку, если не сможет работать в этот день')
    return "; ".join(notes)


def booking_admin_warnings(row, studio=False):
    if row['status'] not in ('new','curator','approved'):
        return []
    days = [row['day']] if studio else [row['dfrom_iso'], row['dto_iso']]
    notes = []
    if any(day and day.weekday() == 5 for day in map(_parse_iso_day, days)):
        notes.append('Заявка на субботу. Вы имеете полное право отменить заявку, если команда не может работать в этот день.')
    bounds = _slot_bounds(row['slot']) if studio else None
    start = parse_dt(row['day'], bounds[0]) if studio and bounds else (None if studio else parse_dt(row['dfrom_iso'], row['tfrom']))
    if start and row['created_ts'] and start.timestamp() - row['created_ts'] < 2 * 86400:
        notes.append('Заявка создана меньше чем за 2 дня до начала. Вы имеете полное право отменить заявку.')
    return notes


def studio_late_note(b) -> str:
    bounds = _slot_bounds(b["slot"])
    if not bounds:
        return ""
    notes = _risk_notes_for_point(b["day"], bounds[0], "бронь")
    try:
        if datetime.strptime(b["day"], "%Y-%m-%d").weekday() == 5 and bounds[1] >= "18:00":
            notes.append("окончание брони в субботу после 18:00")
    except ValueError:
        pass
    if bounds[1] < "09:00" or bounds[1] > "21:30":
        notes.append("окончание брони вне обычного времени 09:00–21:30")
    if _parse_iso_day(b['day']) and _parse_iso_day(b['day']).weekday() == 5:
        notes.append('команда может отменить субботнюю бронь, если не сможет работать в этот день')
    return "; ".join(dict.fromkeys(notes))


def req_card_text(r) -> str:
    author = get_user(r["user_id"])
    text = tx.request_card_message(
        r["id"], r["status"], author["name"] if author else "",
        _disp_user(r["user_id"]), r["dfrom"], r["dto"], r["event"],
        json.loads(r["items"]), r["comment"], late_note(r),
        _disp_user(r["curator"]) if r["curator"] else "",
    )
    if r['review_pending']:
        text += '\n🔴 Изменённый состав требует повторного согласования.'
    return text + ''.join('\n🔴 ' + note for note in booking_admin_warnings(r))


def b626_card_text(b) -> str:
    author = get_user(b["user_id"])
    text = tx.studio_card_message(
        b["id"], b["status"], author["name"] if author else "",
        _disp_user(b["user_id"]), b["day"], b["slot"], b["goal"],
        json.loads(b["needs"]), _disp_user(b["curator"]) if b["curator"] else "",
        studio_late_note(b),
    )
    return text + ''.join('\n🔴 ' + note for note in booking_admin_warnings(b, studio=True))


async def send_or_update_card(table: str, row) -> None:
    """Карточка в админ-канале: создаётся при новой заявке, редактируется при смене статуса."""
    if not ADMIN_CHAT_ID or bot is None:
        return
    text = req_card_text(row) if table == "requests" else b626_card_text(row)
    try:
        if row["admin_msg"]:
            await bot.edit_message_text(
                text, chat_id=ADMIN_CHAT_ID, message_id=row["admin_msg"],
                reply_markup=deeplink_kb(), parse_mode="MarkdownV2",
            )
        else:
            m = await bot.send_message(
                ADMIN_CHAT_ID, text, reply_markup=deeplink_kb(), parse_mode="MarkdownV2",
            )
            with db() as c:
                c.execute(f"UPDATE {table} SET admin_msg=? WHERE id=?", (m.message_id, row["id"]))
    except Exception as e:
        log.warning("admin card failed: %s", e)


# ================= ИНВЕНТАРИЗАЦИЯ =================

INVENTORY_STATES = {"stored", "issued", "lost", "broken"}
INVENTORY_SOURCES = {"grant", "university", "other"}
DEFAULT_STORAGE_LOCATIONS = [
    "шкаф 1", "шкаф 2", "шкаф 3", "шкаф 4",
    "стеллаж 1", "стеллаж 2", "стеллаж 3", "стеллаж 4",
    "нижняя дверца", "под столом", "склад", "студийка",
]


def inventory_is_active() -> bool:
    with db() as connection:
        return connection.execute(
            "SELECT 1 FROM inventory_events WHERE status='active' LIMIT 1"
        ).fetchone() is not None


def _bool_sheet(value, default=True) -> bool:
    text = str(value or "").strip().lower()
    if not text:
        return default
    return text in {"1", "да", "yes", "true", "y", "+", "рентал"}


def _header_index(headers: list[str], aliases: tuple[str, ...]):
    normalized = {str(value).strip().lower().replace("ё", "е"): i for i, value in enumerate(headers)}
    for alias in aliases:
        if alias in normalized:
            return normalized[alias]
    return None


def _inventory_source_rows() -> tuple[list[str], list[dict]]:
    """Снимок отдельного инвентарного листа; без настройки — текущие паспорта."""
    if INVENTORY_SOURCE_SHEET_ID:
        service = _google_service(readonly=True)
        values = service.spreadsheets().values().get(
            spreadsheetId=INVENTORY_SOURCE_SHEET_ID,
            range="'%s'!A:ZZ" % INVENTORY_SOURCE_SHEET_TAB.replace("'", "''"),
        ).execute().get("values", [])
        if not values:
            raise ValueError("Исходный лист инвентаризации пуст.")
        headers = [str(value).strip() for value in values[0]]
        cat_i = _header_index(headers, ("категория", "раздел"))
        name_i = _header_index(headers, ("название", "наименование", "оборудование", "короткое название"))
        inv_i = _header_index(headers, ("инвентарный номер", "инв. номер", "инв №", "номер экземпляра"))
        rental_i = _header_index(headers, ("рентал", "участие в рентале", "в рентале"))
        source_i = _header_index(headers, ("источник", "источник имущества"))
        if cat_i is None or name_i is None:
            raise ValueError("В исходном листе нужны колонки «Категория» и «Название».")
        rows, seen = [], {}
        for raw in values[1:]:
            padded = list(raw) + [""] * max(0, len(headers) - len(raw))
            category, name = str(padded[cat_i]).strip(), str(padded[name_i]).strip()
            if not category or not name:
                continue
            inv = str(padded[inv_i]).strip() if inv_i is not None else ""
            key = inv or name
            seen[key] = seen.get(key, 0) + 1
            rows.append({
                "equipment_id": inv or "%s · %s" % (name, seen[key]),
                "category": category, "name": name, "inventory_num": inv,
                "source_rental": _bool_sheet(padded[rental_i] if rental_i is not None else "", True),
                "source": str(padded[source_i]).strip() if source_i is not None else "",
                "source_data": {headers[i]: (padded[i] if i < len(padded) else "") for i in range(len(headers))},
            })
        if not rows:
            raise ValueError("В исходном листе нет строк оборудования.")
        return headers, rows

    headers = ["Категория", "Название", "Инвентарный номер", "Серийный номер", "Текущее состояние", "Заметка", "Источник", "Рентал"]
    with db() as connection:
        units = connection.execute(
            "SELECT * FROM equipment_units ORDER BY short COLLATE NOCASE, num"
        ).fetchall()
    rows = []
    for unit in units:
        meta = CATALOG_META.get(unit["short"])
        if not meta or unit["num"] not in meta.get("numbers", []):
            continue
        inv = "%s · №%s" % (unit["short"], unit["num"])
        source_data = {
            "Категория": meta["cat"], "Название": unit["short"],
            "Инвентарный номер": inv, "Серийный номер": unit["serial"],
            "Текущее состояние": unit["state"], "Заметка": unit["note"],
            "Источник": "", "Рентал": "да",
            "short": unit["short"], "num": unit["num"],
        }
        rows.append({"equipment_id": inv, "category": meta["cat"], "name": unit["short"],
                     "inventory_num": inv, "source_rental": True, "source": "",
                     "source_data": source_data})
    if not rows:
        raise ValueError("Каталог оборудования пуст.")
    return headers, rows


def _inventory_event_row():
    with db() as connection:
        return connection.execute(
            "SELECT * FROM inventory_events WHERE status='active' ORDER BY id DESC LIMIT 1"
        ).fetchone()


def _inventory_summary(event_id: int) -> dict:
    with db() as connection:
        rows = connection.execute(
            "SELECT found, state, rental, checked_at FROM inventory_items WHERE event_id=?", (event_id,)
        ).fetchall()
    checked = [row for row in rows if row["checked_at"]]
    return {
        "total": len(rows), "checked": len(checked),
        "ready": sum(1 for row in checked if row["found"] == 1 and row["state"] == "stored" and row["rental"] == 1),
        "missing": sum(1 for row in checked if row["found"] == 0),
        "broken": sum(1 for row in checked if row["state"] == "broken"),
        "noRental": sum(1 for row in checked if row["rental"] == 0),
    }


def inventory_payload(uid: int):
    event = _inventory_event_row()
    with db() as connection:
        locations = [row["name"] for row in connection.execute(
            "SELECT name FROM storage_locations WHERE active=1 ORDER BY name COLLATE NOCASE"
        ).fetchall()]
    if not event:
        return {"active": False, "canStart": is_senior(uid), "locations": locations}
    participants = json.loads(event["participants"] or "[]")
    allowed = uid in participants or is_senior(uid)
    base = {"active": True, "isParticipant": uid in participants,
            "canManage": is_senior(uid), "locations": locations}
    if not allowed:
        return base
    with db() as connection:
        cats = connection.execute(
            "SELECT * FROM inventory_categories WHERE event_id=? ORDER BY category COLLATE NOCASE", (event["id"],)
        ).fetchall()
        counts = {row["category"]: row for row in connection.execute(
            "SELECT category, COUNT(*) total, SUM(CASE WHEN checked_at<>'' THEN 1 ELSE 0 END) checked "
            "FROM inventory_items WHERE event_id=? GROUP BY category", (event["id"],)
        ).fetchall()}
    base.update({
        "id": event["id"], "createdById": event["created_by"],
        "createdBy": _disp_user(event["created_by"]), "createdAt": event["created_at"],
        "participants": [{"id": person, "name": _disp_user(person)} for person in participants],
        "categories": [{"name": row["category"], "status": row["status"],
            "lockedById": row["locked_by"], "lockedBy": _disp_user(row["locked_by"]) if row["locked_by"] else "",
            "mine": row["locked_by"] == uid, "total": counts.get(row["category"], {"total": 0})["total"],
            "checked": counts.get(row["category"], {"checked": 0})["checked"] or 0}
            for row in cats],
        "summary": _inventory_summary(event["id"]),
        "canFinish": is_senior(uid) and event["created_by"] == uid,
        "canEmergency": is_senior(uid),
    })
    return base


def _shape_inventory_item(row) -> dict:
    source_data = json.loads(row["source_data"] or "{}")
    return {"id": row["id"], "category": row["category"], "name": row["name"],
            "inventoryNum": row["inventory_num"], "sourceRental": bool(row["source_rental"]),
            "sourceInitial": source_data.get("Источник", source_data.get("Источник имущества", "")),
            "currentData": source_data, "found": None if row["found"] is None else bool(row["found"]),
            "state": row["state"], "source": row["source"],
            "rental": None if row["rental"] is None else bool(row["rental"]),
            "storageLocation": row["storage_location"], "issuedTo": row["issued_to"],
            "issuedUntil": row["issued_until"], "comment": row["comment"],
            "checked": bool(row["checked_at"]), "checkedBy": _disp_user(row["checked_by"]) if row["checked_by"] else ""}


def _safe_sheet_title(title: str) -> str:
    return re.sub(r"[\\/?*\[\]:]", "-", title)[:100]


def _export_inventory(event_id: int) -> str:
    if not GOOGLE_SHEETS_ENABLED or not GOOGLE_SHEET_ID:
        return "Google Sheets выключен или не задан GOOGLE_SHEET_ID"
    with db() as connection:
        event = connection.execute("SELECT * FROM inventory_events WHERE id=?", (event_id,)).fetchone()
        items = connection.execute("SELECT * FROM inventory_items WHERE event_id=? ORDER BY category, name, inventory_num", (event_id,)).fetchall()
    headers = json.loads(event["source_headers"] or "[]")
    date = (event["created_at"] or datetime.now(MSK).strftime("%d.%m.%Y")).split(",")[0]
    inv_title = _safe_sheet_title("Инвентарка — " + date)
    rental_title = _safe_sheet_title("Итоги рентал — " + date)
    result_headers = ["категория", "название", "инвентарный номер", "источник", "рентал", "найдено",
                      "состояние", "место хранения", "кому выдано", "срок возврата", "комментарий", "кто проверил"]
    rental_extra = ["доступно к выдаче", "актуальное состояние", "актуальное место хранения",
                    "инвентарный номер", "кому выдано", "срок возврата"]
    inv_values = [headers + result_headers]
    rental_values = [headers + rental_extra]
    for row in items:
        source_data = json.loads(row["source_data"] or "{}")
        original = [source_data.get(header, "") for header in headers]
        found = "да" if row["found"] == 1 else ("нет" if row["found"] == 0 else "")
        rental = "да" if row["rental"] == 1 else ("нет" if row["rental"] == 0 else "")
        checked_by = _disp_user(row["checked_by"]) if row["checked_by"] else ""
        inv_values.append(original + [row["category"], row["name"], row["inventory_num"], row["source"], rental,
            found, row["state"], row["storage_location"], row["issued_to"], row["issued_until"], row["comment"], checked_by])
        available = row["found"] == 1 and row["state"] == "stored" and row["rental"] == 1
        rental_values.append(original + ["да" if available else "нет", row["state"], row["storage_location"],
                                          row["inventory_num"], row["issued_to"], row["issued_until"]])
    service = _google_service()
    sheets = service.spreadsheets()
    meta = sheets.get(spreadsheetId=GOOGLE_SHEET_ID, fields="sheets.properties.title").execute()
    existing = {sheet["properties"]["title"] for sheet in meta.get("sheets", [])}
    requests_to_add = [{"addSheet": {"properties": {"title": title}}}
                       for title in (inv_title, rental_title) if title not in existing]
    if requests_to_add:
        sheets.batchUpdate(spreadsheetId=GOOGLE_SHEET_ID, body={"requests": requests_to_add}).execute()
    values = sheets.values()
    for title, rows in ((inv_title, inv_values), (rental_title, rental_values)):
        values.clear(spreadsheetId=GOOGLE_SHEET_ID, range="'%s'" % title, body={}).execute()
        values.update(spreadsheetId=GOOGLE_SHEET_ID, range="'%s'!A1" % title,
                      valueInputOption="RAW", body={"values": rows}).execute()
    return ""


# ================= API =================

def time_change(kind, ref):
    with db() as c:
        row = c.execute('SELECT reason,requested_by,requested_at FROM time_changes WHERE kind=? AND ref=?', (kind, ref)).fetchone()
    return dict(row) if row else None


def reset_booking_review(kind, ref, keep_curator=False, clear_time_change=True):
    table = 'requests' if kind == 'req' else 'b626'
    with db() as c:
        curator_sql = '' if keep_curator else ',curator=NULL'
        c.execute(f"UPDATE {table} SET status='new',notif='{{}}',approved_by=NULL,approved_at=''{curator_sql} WHERE id=?", (ref,))
        if kind == 'req':
            c.execute('UPDATE requests SET review_pending=0 WHERE id=?', (ref,))
        if clear_time_change:
            c.execute('DELETE FROM time_changes WHERE kind=? AND ref=?', (kind, ref))
        if kind == 'req':
            c.execute('DELETE FROM admin_offers WHERE ref=?', (ref,))
            c.execute('DELETE FROM offer_escalations WHERE ref=?', (ref,))
            c.execute('DELETE FROM offer_escalation_receipts WHERE ref=?', (ref,))
    _push_hist(table,ref,'new','изменение данных → повторное согласование')



def jerr(msg: str, status: int = 400) -> web.Response:
    return web.json_response({"error": msg}, status=status)


async def sse_broadcast() -> None:
    dead = []
    for queue in tuple(SSE_CLIENTS):
        try:
            if queue.empty():
                queue.put_nowait(db_revision())
        except (asyncio.QueueFull, RuntimeError):
            dead.append(queue)
    for queue in dead:
        SSE_CLIENTS.discard(queue)


def auth(handler):
    async def wrapped(request: web.Request):
        body = await request.json()
        tg_user = check_init_data(body.get("initData", ""))
        if not tg_user and DEV_USER_ID:
            tg_user = {"id": DEV_USER_ID, "username": "dev", "first_name": "Dev"}
        if not tg_user:
            return jerr("Не удалось проверить подпись Telegram. Откройте приложение из Telegram.", 401)
        if ADMIN_ONLY_MODE:
            if not is_admin(tg_user["id"]):
                return web.json_response({"error": ADMIN_ONLY_MESSAGE, "code": "admin_only"}, status=403)
            if handler.__name__ in ("api_req_create", "api_626_create") or (
                handler.__name__ == "api_media_trip" and body.get("action") == "create"
            ):
                return jerr(BOOKING_PAUSED_MESSAGE, 423)
        before = db_revision()
        touch_user(tg_user)
        if handler.__name__ in ("api_req_action", "api_626_action", "api_req_update", "api_time_change", "api_booking_time", "api_appeal_action"):
            async with ACTION_LOCK:
                response = await handler(request, body, tg_user["id"])
        else:
            response = await handler(request, body, tg_user["id"])
        if db_revision() != before:
            await sse_broadcast()
        return response
    wrapped.__wrapped__ = handler
    return wrapped


@auth
async def api_time_change(request, body, uid):
    kind, ref = body.get('kind'), body.get('id')
    if kind not in ('req','626'):
        return jerr('Неизвестный тип заявки.')
    table = 'requests' if kind == 'req' else 'b626'
    with db() as c:
        row = c.execute(f'SELECT * FROM {table} WHERE id=?',(ref,)).fetchone()
    if not row:
        return jerr('Заявка не найдена.',404)
    if not is_admin(uid) or (kind == '626' and not (is_senior(uid) or row['curator']==uid)):
        return jerr('Недостаточно прав.',403)
    if row['status'] not in ('new','curator','approved') or (kind == '626' and studio_started(row)):
        return jerr('Менять время можно только до выдачи оборудования / начала брони 626.')
    reason = clean_text(body.get('reason'),500)
    if not reason:
        return jerr('Напишите, что нужно поменять во времени.')
    try:
        await notify(row['user_id'], f"По {'заявке ID' if kind=='req' else 'брони 626 №'} {ref} нужно изменить время.\n{reason}\nОткройте заявку и нажмите «Изменить время». После изменения мы согласуем её заново.",
                     reply_markup=request_button(ref,kind=kind),strict=True)
    except Exception:
        return jerr('Не удалось доставить просьбу пользователю. Повторите отправку.',502)
    with db() as c:
        c.execute('INSERT INTO time_changes VALUES(?,?,?,?,?) ON CONFLICT(kind,ref) DO UPDATE SET reason=excluded.reason,requested_by=excluded.requested_by,requested_at=excluded.requested_at',
                  (kind,ref,reason,uid,now_str()))
    _push_hist(table,ref,row['status'],'просим изменить время: '+reason)
    _log_action(uid,table,ref,'request_time')
    return web.json_response(boot_payload(uid))


@auth
async def api_booking_time(request, body, uid):
    kind, ref = body.get('kind'), body.get('id')
    if kind not in ('req','626'):
        return jerr('Неизвестный тип заявки.')
    table = 'requests' if kind=='req' else 'b626'
    with db() as c:
        row = c.execute(f'SELECT * FROM {table} WHERE id=?',(ref,)).fetchone()
    if not row:
        return jerr('Заявка не найдена.',404)
    pending = time_change(kind,ref)
    if not is_senior(uid) and not (row['user_id']==uid and (pending or row['status']=='new')):
        return jerr('Изменить время может владелец по просьбе администратора или старший.',403)
    if row['status'] not in ('new','curator','approved') or (kind=='626' and studio_started(row)):
        return jerr('Время уже начатой или завершённой заявки изменить нельзя.')
    d1,d2,t1,t2 = (body.get(k) or '' for k in ('d1','d2','t1','t2'))
    if kind=='req':
        error=validate_request_window(d1,d2,t1,t2,uid=uid)
        old=(row['dfrom_iso'],row['dto_iso'],row['tfrom'],row['tto'])
    else:
        slot,error=validate_626_window(d1,t1+'–'+t2,uid=uid)
        old=(row['day'],row['day'],*(_slot_bounds(row['slot']) or ('','')))
        d2=d1
    if error:
        return jerr(error)
    goal=clean_text(body.get('goal',row['goal']),100) if kind=='626' else ''
    needs=body.get('needs',json.loads(row['needs'])) if kind=='626' else []
    if kind=='626' and ('goal' in body or 'needs' in body) and not is_senior(uid):
        return jerr('Детали брони меняют только старшие.',403)
    if kind=='626' and (not goal or not isinstance(needs,list) or len(needs)>10 or any(not isinstance(n,str) or len(n)>200 for n in needs)):
        return jerr('Проверьте цель и дополнительное оборудование.')
    if (d1,d2,t1,t2)==old and (kind!='626' or (goal==row['goal'] and needs==json.loads(row['needs']))):
        return jerr('Выберите новое время или дату.')
    async with BOOKING_LOCK:
        if kind=='req':
            if inventory_is_active():
                return jerr('Во время инвентаризации нельзя менять заявки.',423)
            error=check_availability(json.loads(row['items']),d1,d2,t1,t2,exclude_rid=ref)
            if error:
                return jerr(error)
            with db() as c:
                c.execute('UPDATE requests SET dfrom_iso=?,dto_iso=?,tfrom=?,tto=?,dfrom=?,dto=? WHERE id=?',
                          (d1,d2,t1,t2,datetime.strptime(d1,'%Y-%m-%d').strftime('%d.%m')+', '+t1,
                           datetime.strptime(d2,'%Y-%m-%d').strftime('%d.%m')+', '+t2,ref))
        else:
            if studio_conflict(d1,slot,exclude_bid=ref):
                return jerr('На это время аудитория уже занята.')
            with db() as c:
                c.execute('UPDATE b626 SET day=?,slot=?,goal=?,needs=? WHERE id=?',(d1,slot,goal,json.dumps(needs,ensure_ascii=False),ref))
        reset_booking_review(kind,ref)
    _log_action(uid,table,ref,'edit_time')
    recipients={row['user_id'],row['curator'],pending['requested_by'] if pending else None,ADMIN_CHAT_ID}-{None,0}
    for recipient in recipients:
        await notify(recipient,f"Время {'заявки ID' if kind=='req' else 'брони 626 №'} {ref} изменено: {d1} {t1} → {d2} {t2}. Нужно повторное согласование.")
    with db() as c:
        updated=c.execute(f'SELECT * FROM {table} WHERE id=?',(ref,)).fetchone()
    await send_or_update_card(table,updated)
    return web.json_response(boot_payload(uid))


PHOTO_MAX = 5


def _decode_photos(photos) -> list:
    """base64 data-URL с фронта -> список bytes. На диск НЕ пишем (фото не хранятся на сервере)."""
    import base64
    out = []
    if not isinstance(photos, list):
        return out
    for p in photos[:PHOTO_MAX]:
        try:
            raw = base64.b64decode(p.split(",", 1)[1] if "," in p else p, validate=True)
            if not raw or len(raw) > 4 * 1024 * 1024:
                continue
            out.append(raw)
        except Exception as e:
            log.warning("photo decode failed: %s", e)
    return out


async def _send_blobs(chat_id: int, blobs, caption: str, parse_mode=None, strict=False) -> None:
    """Список bytes -> в чат одним сообщением (media group), подпись на первом."""
    if not chat_id or bot is None or not blobs:
        return
    try:
        if len(blobs) == 1:
            await bot.send_photo(
                chat_id, BufferedInputFile(blobs[0], tx.PHOTO_FILENAME),
                caption=caption or None, parse_mode=parse_mode,
            )
        else:
            media = [InputMediaPhoto(media=BufferedInputFile(b, f"photo{i + 1}.jpg"),
                                     caption=(caption if (i == 0 and caption) else None),
                                     parse_mode=(parse_mode if i == 0 else None))
                     for i, b in enumerate(blobs)]
            await bot.send_media_group(chat_id, media=media)
    except Exception as e:
        log.warning("send_photos %s failed: %s", chat_id, e)
        if strict:
            raise


async def send_photos_b64(chat_id: int, photos, caption: str) -> None:
    """Фото (base64 с фронта) -> в чат, без хранения на сервере."""
    await _send_blobs(chat_id, _decode_photos(photos), caption)


@auth
async def api_inventory_start(request, body, uid):
    if not is_senior(uid):
        return jerr("Запустить инвентаризацию может только старший администратор.", 403)
    if inventory_is_active():
        return jerr("Инвентаризация уже идёт.")
    participant_ids = []
    for value in body.get("participants") or []:
        try:
            person = int(value)
        except (TypeError, ValueError):
            continue
        if person not in participant_ids:
            participant_ids.append(person)
    if uid not in participant_ids:
        participant_ids.append(uid)
    with db() as connection:
        valid = {row["id"] for row in connection.execute(
            "SELECT id FROM users WHERE agreed=1 AND verified='ok'"
        ).fetchall()}
    participant_ids = [person for person in participant_ids if person in valid or person == uid]
    try:
        headers, items = await asyncio.to_thread(_inventory_source_rows)
    except Exception as exc:
        log.exception("inventory source failed")
        return jerr("Не удалось загрузить исходный инвентарный лист: %s" % exc)
    stamp = datetime.now(MSK).strftime("%d.%m.%Y, %H:%M")
    with db() as connection:
        cur = connection.execute(
            "INSERT OR IGNORE INTO inventory_events(created_by, created_at, participants, source_headers) VALUES(?,?,?,?)",
            (uid, stamp, json.dumps(participant_ids), json.dumps(headers, ensure_ascii=False)))
        if cur.rowcount != 1:
            return jerr("Инвентаризация уже идёт.", 409)
        event_id = cur.lastrowid
        for category in sorted({item["category"] for item in items}):
            connection.execute("INSERT INTO inventory_categories(event_id, category) VALUES(?,?)", (event_id, category))
        for item in items:
            connection.execute(
                "INSERT INTO inventory_items(event_id,equipment_id,category,name,inventory_num,source_data,source_rental,source,rental) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (event_id, item["equipment_id"], item["category"], item["name"], item["inventory_num"],
                 json.dumps(item["source_data"], ensure_ascii=False), int(item["source_rental"]), item["source"], int(item["source_rental"])))
    for person in participant_ids:
        if person != uid:
            await notify(person, "📋 Вы добавлены в инвентаризацию оборудования. Откройте «Оборудыш» и выберите свободную категорию.")
    try:
        export_error = await asyncio.to_thread(_export_inventory, event_id)
    except Exception as exc:
        log.exception("inventory initial export failed")
        export_error = str(exc)
    if export_error:
        with db() as connection:
            connection.execute("UPDATE inventory_events SET export_error=? WHERE id=?", (export_error[:1000], event_id))
    return web.json_response(boot_payload(uid))


@auth
async def api_inventory_claim(request, body, uid):
    event = _inventory_event_row()
    if not event or uid not in json.loads(event["participants"] or "[]"):
        return jerr("У вас нет доступа к активной инвентаризации.", 403)
    category = clean_text(body.get("category"), 120)
    stamp = datetime.now(MSK).strftime("%Y-%m-%d %H:%M")
    with db() as connection:
        own = connection.execute(
            "SELECT category FROM inventory_categories WHERE event_id=? AND locked_by=? AND status='working'",
            (event["id"], uid)).fetchone()
        if own and own["category"] != category:
            return jerr("Сначала завершите категорию «%s»." % own["category"])
        row = connection.execute("SELECT * FROM inventory_categories WHERE event_id=? AND category=?",
                                 (event["id"], category)).fetchone()
        if not row:
            return jerr("Категория не найдена.", 404)
        if row["status"] == "done":
            return jerr("Категория уже завершена.")
        if row["locked_by"] not in (None, uid):
            return jerr("Категорию уже проверяет %s." % _disp_user(row["locked_by"]), 409)
        claim = connection.execute(
            "UPDATE inventory_categories SET locked_by=?,status='working',started_at=CASE WHEN started_at='' THEN ? ELSE started_at END "
            "WHERE event_id=? AND category=? AND status<>'done' AND (locked_by IS NULL OR locked_by=?)",
            (uid, stamp, event["id"], category, uid))
        if claim.rowcount != 1:
            owner = connection.execute("SELECT locked_by FROM inventory_categories WHERE event_id=? AND category=?",
                                       (event["id"], category)).fetchone()
            return jerr("Категорию уже проверяет %s." % _disp_user(owner["locked_by"]), 409)
        rows = connection.execute(
            "SELECT * FROM inventory_items WHERE event_id=? AND category=? ORDER BY name COLLATE NOCASE, inventory_num",
            (event["id"], category)).fetchall()
    return web.json_response({"ok": True, "category": category,
                              "items": [_shape_inventory_item(row) for row in rows]})


@auth
async def api_inventory_item(request, body, uid):
    event = _inventory_event_row()
    if not event or uid not in json.loads(event["participants"] or "[]"):
        return jerr("У вас нет доступа к активной инвентаризации.", 403)
    try:
        item_id = int(body.get("id"))
    except (TypeError, ValueError):
        return jerr("Экземпляр не найден.")
    with db() as connection:
        item = connection.execute("SELECT * FROM inventory_items WHERE id=? AND event_id=?", (item_id, event["id"])).fetchone()
        category = connection.execute("SELECT * FROM inventory_categories WHERE event_id=? AND category=?",
                                      (event["id"], item["category"] if item else "")).fetchone()
    if not item or not category or category["locked_by"] != uid or category["status"] != "working":
        return jerr("Категория не закреплена за вами.", 409)
    found = body.get("found")
    if not isinstance(found, bool):
        return jerr("Укажите, найден ли экземпляр.")
    state = clean_text(body.get("state"), 20)
    source = clean_text(body.get("source"), 30)
    rental = body.get("rental")
    storage = clean_text(body.get("storageLocation"), 120)
    if state not in INVENTORY_STATES:
        return jerr("Выберите состояние экземпляра.")
    if source not in INVENTORY_SOURCES:
        return jerr("Выберите источник имущества.")
    if not isinstance(rental, bool):
        return jerr("Укажите участие в рентале.")
    if not storage:
        return jerr("Выберите место хранения.")
    stamp = datetime.now(MSK).strftime("%Y-%m-%d %H:%M")
    with db() as connection:
        connection.execute(
            "UPDATE inventory_items SET found=?,state=?,source=?,rental=?,storage_location=?,issued_to=?,issued_until=?,"
            "comment=?,checked_by=?,checked_at=? WHERE id=?",
            (int(found), state, source, int(rental), storage, clean_text(body.get("issuedTo"), 120),
             clean_text(body.get("issuedUntil"), 40), clean_text(body.get("comment"), 1000), uid, stamp, item_id))
        remaining = connection.execute(
            "SELECT COUNT(*) n FROM inventory_items WHERE event_id=? AND category=? AND checked_at=''",
            (event["id"], item["category"])).fetchone()["n"]
        if not remaining:
            connection.execute(
                "UPDATE inventory_categories SET status='done',finished_at=? WHERE event_id=? AND category=?",
                (stamp, event["id"], item["category"]))
        rows = connection.execute(
            "SELECT * FROM inventory_items WHERE event_id=? AND category=? ORDER BY name COLLATE NOCASE, inventory_num",
            (event["id"], item["category"])).fetchall()
    return web.json_response({"ok": True, "categoryDone": not remaining,
                              "items": [_shape_inventory_item(row) for row in rows],
                              "inventory": inventory_payload(uid)})


@auth
async def api_inventory_storage_add(request, body, uid):
    if not is_senior(uid):
        return jerr("Добавлять места хранения может только старший администратор.", 403)
    name = clean_text(body.get("name"), 120)
    if not name:
        return jerr("Введите название места хранения.")
    with db() as connection:
        connection.execute(
            "INSERT INTO storage_locations(name,active,created_by,created_at) VALUES(?,1,?,?) "
            "ON CONFLICT(name) DO UPDATE SET active=1",
            (name, uid, datetime.now(MSK).strftime("%Y-%m-%d %H:%M")))
    return web.json_response(boot_payload(uid))


@auth
async def api_inventory_finish(request, body, uid):
    event = _inventory_event_row()
    if not event:
        return jerr("Активной инвентаризации нет.")
    emergency = bool(body.get("emergency"))
    if not is_senior(uid):
        return jerr("Завершить инвентаризацию может только старший администратор.", 403)
    if not emergency and event["created_by"] != uid:
        return jerr("Штатно завершить событие может только создавший его старший администратор.", 403)
    with db() as connection:
        unfinished = connection.execute(
            "SELECT COUNT(*) n FROM inventory_categories WHERE event_id=? AND status<>'done'", (event["id"],)
        ).fetchone()["n"]
    if unfinished and not emergency:
        return jerr("Сначала завершите все категории. Осталось: %s." % unfinished)
    stamp = datetime.now(MSK).strftime("%d.%m.%Y, %H:%M")
    with db() as connection:
        connection.execute(
            "UPDATE inventory_events SET status='finished',finished_at=?,emergency_finished=? WHERE id=?",
            (stamp, int(emergency), event["id"]))
    try:
        export_error = await asyncio.to_thread(_export_inventory, event["id"])
    except Exception as exc:
        log.exception("inventory final export failed")
        export_error = str(exc)
    with db() as connection:
        connection.execute("UPDATE inventory_events SET export_error=? WHERE id=?", (export_error[:1000], event["id"]))
    summary = _inventory_summary(event["id"])
    await notify_seniors("📋 Инвентаризация завершена%s.\nГотово к выдаче: %s\nНе найдено: %s\nТребуется ремонт: %s%s" % (
        " экстренно" if emergency else "", summary["ready"], summary["missing"], summary["broken"],
        ("\n⚠️ Выгрузка в Google Sheets: " + export_error) if export_error else ""))
    payload = boot_payload(uid)
    payload["inventoryResult"] = summary
    payload["inventoryExportError"] = export_error
    return web.json_response(payload)

@auth
async def api_me(request, body, uid):
    started = time.perf_counter()
    response = web.json_response(boot_payload(uid))
    elapsed_ms = (time.perf_counter() - started) * 1000
    response.headers["Server-Timing"] = "boot;dur=%.1f" % elapsed_ms
    if elapsed_ms >= 300:
        log.warning("slow /api/me for %s: %.1f ms", uid, elapsed_ms)
    return response


@auth
async def api_revision(request, body, uid):
    return web.json_response({"ok": True, "revision": db_revision()})


async def api_events(request: web.Request):
    """Авторизованный SSE-сигнал: клиент сам проверяет revision и запрашивает /api/me."""
    tg_user = check_init_data(request.query.get("initData", ""))
    if not tg_user and DEV_USER_ID:
        tg_user = {"id": DEV_USER_ID, "username": "dev", "first_name": "Dev"}
    if not tg_user:
        raise web.HTTPUnauthorized(text="Telegram initData required")
    if ADMIN_ONLY_MODE and not is_admin(tg_user["id"]):
        raise web.HTTPForbidden(text=ADMIN_ONLY_MESSAGE)
    touch_user(tg_user)
    response = web.StreamResponse(status=200, headers={
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    })
    await response.prepare(request)
    queue = asyncio.Queue(maxsize=1)
    SSE_CLIENTS.add(queue)
    try:
        await response.write(("event: ready\ndata: %s\n\n" % db_revision()).encode())
        while True:
            try:
                revision = await asyncio.wait_for(queue.get(), timeout=20)
                await response.write(("event: change\ndata: %s\n\n" % revision).encode())
            except asyncio.TimeoutError:
                await response.write(b": keepalive\n\n")
    except (ConnectionResetError, asyncio.CancelledError, RuntimeError):
        pass
    finally:
        SSE_CLIENTS.discard(queue)
    return response


def _apply_sheet_member(uid: int, member: dict) -> None:
    with db() as connection:
        connection.execute(
            "UPDATE users SET name=?, orgs=?, deps=?, agreed=1, "
            "verified='ok', role=? WHERE id=?",
            (
                member["name"],
                json.dumps(member["orgs"], ensure_ascii=False),
                json.dumps(member["deps"], ensure_ascii=False),
                member["role"],
                uid,
            ),
        )


def sync_registered_members(apply=False):
    """Refresh existing profiles from a fresh directory; never delete people or unblock them."""
    if not MEMBERS_SHEET_ID:
        raise ValueError('Не настроен лист «люди» (MEMBERS_SHEET_ID).')
    directory = _members_snapshot(force=True)
    if _MEMBERS_CACHE['error']:
        raise ValueError('Свежий список недоступен. Изменения не применены; повторите позже.')
    by_username = {}
    for matches in directory.values():
        for member in matches:
            username = _norm_username(member['telegram'])
            if username:
                by_username.setdefault(username, []).append(member)
    report = dict(checked=0, matched=0, changed=[], missing=[], ambiguous=[], blocked=0)
    with db() as c:
        for user in c.execute('SELECT * FROM users WHERE agreed=1 ORDER BY id').fetchall():
            report['checked'] += 1
            if user['verified'] == 'blocked':
                report['blocked'] += 1
                continue
            matches = by_username.get(_norm_username(user['username']), [])
            if matches and len({_norm_name(m['name']) for m in matches}) != 1:
                report['ambiguous'].append(user['id'])
                continue
            if not matches:
                matches = directory.get(_norm_name(user['name']), [])
                if len(matches) > 1:
                    report['ambiguous'].append(user['id'])
                    continue
            if not matches:
                report['missing'].append(user['id'])
                continue
            member = _merge_members(matches)
            report['matched'] += 1
            changes = []
            for key, label in [('name', 'ФИО'), ('role', 'Роль')]:
                if user[key] != member[key]:
                    changes.append(f"{label}: {user[key] or 'не указано'} → {member[key] or 'не указано'}")
            for key, label in [('deps', 'Отделы'), ('orgs', 'Организации')]:
                previous = json.loads(user[key] or '[]')
                if set(previous) != set(member[key]):
                    before = ', '.join(previous) or 'нет'
                    after = ', '.join(member[key]) or 'нет'
                    changes.append(f'{label}: {before} → {after}')
            if not changes:
                continue
            report['changed'].append(f"{member['name']} (ID {user['id']})\n" + '\n'.join(changes))
            if apply:
                c.execute('UPDATE users SET name=?,role=?,orgs=?,deps=? WHERE id=?',
                          (member['name'], member['role'], json.dumps(member['orgs'], ensure_ascii=False),
                           json.dumps(member['deps'], ensure_ascii=False), user['id']))
    return report


@auth
async def api_agree(request, body, uid):
    user = get_user(uid)
    result = await lookup_member_by_username(
        user["username"] if user else ""
    )
    if result["status"] == "found":
        _apply_sheet_member(uid, result["member"])
        payload = boot_payload(uid)
        payload["autoRegistered"] = True
        payload["memberStatus"] = "found"
        return web.json_response(payload)
    payload = boot_payload(uid)
    payload["autoRegistered"] = False
    payload["memberStatus"] = result["status"]
    return web.json_response(payload)


@auth
async def api_member_lookup(request, body, uid):
    name = clean_text(body.get("name"), 80)
    if len(name.split()) < 3:
        return jerr("Введите ФИО полностью — фамилия, имя и отчество.")
    result = await lookup_member(name)
    messages = {
        "found": "Нашли вас в списке. Данные заполнятся автоматически.",
        "not_found": "Не удалось найти вас в таблице пользователей. Заполните свои данные вручную.",
        "duplicate": "Найдено несколько одинаковых ФИО. Нужна ручная проверка.",
        "disabled": "Лист людей не подключён. Заполните данные вручную.",
        "error": "Лист людей временно недоступен. Заполните данные вручную.",
    }
    return web.json_response({
        "ok": True,
        "status": result["status"],
        "found": result["status"] == "found",
        "member": result.get("member"),
        "message": messages[result["status"]],
    })


@auth
async def api_register(request, body, uid):
    name = clean_text(body.get("name"), 80)
    if not name:
        return jerr("Укажите ФИО — без него регистрация невозможна.")
    if len(name.split()) < 3:
        return jerr(
            "Введите ФИО полностью — фамилия, имя и отчество (три слова)."
        )

    member_result = await lookup_member(name)
    member = member_result.get("member")
    if member:
        name = member["name"]
        orgs = member["orgs"]
        deps = member["deps"]
        want_role = member["role"]
    else:
        orgs = [clean_text(value, 100) for value in (body.get("orgs") or [])]
        deps = [clean_text(value, 40) for value in (body.get("deps") or [])]
        if not orgs:
            return jerr("Выберите организацию.")
        if "Media BMSTU" in orgs and not deps:
            return jerr("Выберите хотя бы один отдел Media BMSTU.")
        want_role = str(body.get("role") or "").strip()

    allowed_roles = ("активист", "стажёр", "СО/ССФ")
    if want_role not in allowed_roles:
        want_role = "активист" if "Media BMSTU" in orgs else "СО/ССФ"

    user = get_user(uid)
    verified = user["verified"]
    role = user["role"]
    name_changed = _norm_name(name) != _norm_name(user["name"] or "")

    if member:
        verified = "ok"
        role = want_role
    else:
        dir_info = (
            directory().get(user["username"] or "")
            if user and user["username"]
            else None
        )
        if dir_info:
            if dir_info.get("role") in allowed_roles:
                role = dir_info["role"]
            if "Media BMSTU" in orgs and dir_info.get("deps"):
                deps = dir_info["deps"]
        if verified != "ok" or name_changed:
            if MEMBERS_SHEET_ID and member_result["status"] in (
                "not_found", "duplicate"
            ):
                found = False
            else:
                found = (
                    await mb_ok(name)
                    if "Media BMSTU" in orgs
                    else org_ok(name)
                )
            verified = "ok" if found else "pending"
            role = want_role or role
        elif want_role:
            role = want_role

    with db() as connection:
        connection.execute(
            "UPDATE users SET name=?, orgs=?, deps=?, agreed=1, "
            "verified=?, role=? WHERE id=?",
            (
                name,
                json.dumps(orgs, ensure_ascii=False),
                json.dumps(deps if "Media BMSTU" in orgs else [], ensure_ascii=False),
                verified,
                role,
                uid,
            ),
        )
    if verified == "pending":
        reason = {
            "not_found": "ФИО не найдено в листе люди",
            "duplicate": "в листе люди несколько одинаковых ФИО",
        }.get(member_result["status"], "нужна ручная проверка")
        text = (
            f"⏳ Заявка на верификацию: {name} ({_disp_user(uid)}), "
            f"орг.: {', '.join(orgs)} · {reason}. Решение — в приложении."
        )
        if ADMIN_CHAT_ID and bot is not None:
            try:
                await bot.send_message(ADMIN_CHAT_ID, text)
            except Exception as exc:
                log.warning("verif card failed: %s", exc)
                await notify_seniors(text)
        else:
            await notify_seniors(text)
    return web.json_response(boot_payload(uid))


@auth
async def api_req_create(request, body, uid):
    if inventory_is_active():
        return jerr("Во время инвентаризации оборудование нельзя бронировать.", 423)
    u = get_user(uid)
    if not (u and u["agreed"] and u["verified"] == "ok"):
        return jerr("Сначала завершите регистрацию и верификацию.")
    d1, d2, t1, t2 = body.get("d1") or "", body.get("d2") or "", body.get("t1") or "", body.get("t2") or ""
    err = validate_request_window(d1, d2, t1, t2, uid=uid)
    if err:
        return jerr(err)
    items, err = validate_items(uid, body.get("items"), bool(body.get("media")))
    if err:
        return jerr(err)
    event = clean_text(body.get("event"), 100)
    if not event:
        return jerr("Укажите название мероприятия.")
    hist = [["new", now_str()]]
    async with BOOKING_LOCK:
        err = check_availability(items, d1, d2, t1, t2)
        if err:
            return jerr(err)
        with db() as c:
            cur = c.execute(
                "INSERT INTO requests(user_id, items, dfrom, dto, event, comment, media, pw, history, dfrom_iso, dto_iso, tfrom, tto, created_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (uid, json.dumps(items, ensure_ascii=False), body.get("from", ""), body.get("to", ""), event,
                 clean_text(body.get("comment"), 500), int(bool(body.get("media"))), int(bool(body.get("pw"))),
                 json.dumps(hist, ensure_ascii=False), d1, d2, t1, t2, time.time()))
            rid = cur.lastrowid
            row = c.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone()
    await send_or_update_card("requests", row)
    return web.json_response(boot_payload(uid))

@auth
async def api_req_update(request, body, uid):
    if inventory_is_active():
        return jerr("Во время инвентаризации заявки на оборудование нельзя изменять.", 423)
    rid = body.get("id")
    with db() as c:
        r = c.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone()
    if not r:
        return jerr("Заявка не найдена.", 404)
    admin = is_admin(uid)
    issued = r['status'] in ('issued', 'ret')
    if r['status'] not in ('new', 'curator', 'approved', 'issued', 'ret') or (not admin and (r['user_id'] != uid or issued)):
        return jerr("Автор может менять заявку до выдачи, администратор — до приёма возврата.", 403)
    d1, d2, t1, t2 = (body.get(k, r[col]) for k, col in (('d1','dfrom_iso'),('d2','dto_iso'),('t1','tfrom'),('t2','tto')))
    old_window = (r['dfrom_iso'], r['dto_iso'], r['tfrom'], r['tto'])
    event = clean_text(body.get('event', r['event']), 100)
    comment = clean_text(body.get('comment', r['comment']), 500)
    media = bool(body.get('media', r['media']))
    if issued and ((d1,d2,t1,t2) != old_window or (event,comment,media) != (r['event'],r['comment'],bool(r['media']))):
        return jerr('После выдачи можно менять только состав оборудования.')
    if (d1,d2,t1,t2) != old_window:
        err = validate_request_window(d1,d2,t1,t2,uid=uid)
        if err:
            return jerr(err)
    items, err = validate_items(r['user_id'], body.get('items'), media, allow_restricted=admin)
    if err:
        return jerr(err)
    if not event:
        return jerr('Укажите название мероприятия.')
    if items == json.loads(r['items']) and (d1,d2,t1,t2) == old_window and (event,comment,media) == (r['event'],r['comment'],bool(r['media'])):
        return jerr('В заявке нет изменений.')
    from_text, to_text = r['dfrom'], r['dto']
    if (d1,d2,t1,t2) != old_window:
        from_text = datetime.strptime(d1,'%Y-%m-%d').strftime('%d.%m')+', '+t1
        to_text = datetime.strptime(d2,'%Y-%m-%d').strftime('%d.%m')+', '+t2
    async with BOOKING_LOCK:
        # Выданное оборудование остаётся выданным, включая его номера и держателя.
        err = check_availability(items,d1,d2,t1,t2,exclude_rid=rid)
        if err:
            return jerr(err)
        nums = json.loads(r['nums'] or '{}')
        if issued:
            preferred = {}
            for short, qty in items:
                kept = _numbers_from_value(nums.get(short, []))[:qty]
                used = used_numbers(short,d1,d2,t1,t2,exclude_rid=rid)
                extra = [n for n in ready_numbers(short) if n not in used and n not in kept]
                preferred[short] = kept + extra[:max(0,qty-len(kept))]
            nums, err = assign_numbers(items,d1,d2,t1,t2,exclude_rid=rid,preferred=preferred)
            if err:
                return jerr(err)
        with db() as c:
            c.execute("UPDATE requests SET items=?, dfrom=?, dto=?, event=?, comment=?, media=?, dfrom_iso=?, dto_iso=?, tfrom=?, tto=?, nums=?, review_pending=?,approved_by=NULL,approved_at='' WHERE id=?",
                      (json.dumps(items,ensure_ascii=False),from_text,to_text,event,comment,int(media),d1,d2,t1,t2,
                       json.dumps(nums if issued else {},ensure_ascii=False),int(issued),rid))
        if issued:
            _push_hist('requests',rid,r['status'],'состав изменён → повторное согласование')
        else:
            reset_booking_review('req',rid,keep_curator=True,clear_time_change=(d1,d2,t1,t2) != old_window)
    _log_action(uid,'requests',rid,'edit')
    if r['curator']:
        await notify(r['curator'],f'✏️ Заявка ID {rid} изменилась. Проверьте состав и согласуйте заявку заново.',reply_markup=request_button(rid,admin=True))
    if uid != r['user_id']:
        await notify(r['user_id'],f'В заявке ID {rid} администратор изменил состав. Требуется повторное согласование.',reply_markup=request_button(rid))
    with db() as c:
        row = c.execute('SELECT * FROM requests WHERE id=?',(rid,)).fetchone()
    await send_or_update_card('requests',row)
    return web.json_response(boot_payload(uid))

@auth
async def api_availability(request, body, uid):
    """Занятость и свободные исправные номера на точный интервал."""
    d1, d2 = body.get("d1") or "", body.get("d2") or ""
    t1, t2 = body.get("t1") or "00:00", body.get("t2") or "23:59"
    exclude = int(body.get("exclude") or 0)
    free_nums = {}
    for item in body.get("items") or []:
        short = item[0] if isinstance(item, (list, tuple)) and item else ""
        if short in CATALOG_META:
            used = used_numbers(short, d1, d2, t1, t2, exclude)
            free_nums[short] = [num for num in ready_numbers(short) if num not in used]
    return web.json_response({
        "ok": True,
        "busy": busy_map(d1, d2, t1, t2, exclude),
        "capacity": {
            short: ready_capacity(short) for short in CATALOG_META
        },
        "freeNums": free_nums,
        "heldUnits": {short: held_units(short, exclude) for short in free_nums} if is_admin(uid) else {},
    })


@auth
async def api_equipment_unit(request, body, uid):
    if not is_admin(uid):
        return jerr("Только для администраторов.", 403)
    short = str(body.get("short") or "")
    try:
        num = int(body.get("num"))
    except (TypeError, ValueError):
        return jerr("Некорректный номер экземпляра.")
    passport = unit_passport(short, num)
    if not passport:
        return jerr("Экземпляр не найден.", 404)
    return web.json_response({"ok": True, "unit": passport})


@auth
async def api_equipment_unit_update(request, body, uid):
    if not is_admin(uid):
        return jerr("Только для администраторов.", 403)
    short = str(body.get("short") or "")
    try:
        num = int(body.get("num"))
    except (TypeError, ValueError):
        return jerr("Некорректный номер экземпляра.")
    state = clean_text(body.get("state") or "ready", 20)
    if state not in ("ready", "repair", "retired"):
        return jerr("Некорректное состояние экземпляра.")
    if not unit_passport(short, num):
        return jerr("Экземпляр не найден.", 404)
    with db() as c:
        c.execute(
            "UPDATE equipment_units SET serial=?, note=?, state=?, updated_at=?, updated_by=? "
            "WHERE short=? AND num=?",
            (clean_text(body.get("serial"), 120), clean_text(body.get("note"), 1000),
             state, datetime.now(MSK).strftime("%Y-%m-%d %H:%M"), uid, short, num),
        )
    return web.json_response(boot_payload(uid))


def _push_hist(table: str, rid: int, status: str, note: str = "") -> None:
    with db() as c:
        row = c.execute(f"SELECT history FROM {table} WHERE id=?", (rid,)).fetchone()
        h = json.loads(row["history"])
        h.append([status, now_str() + (" · " + note if note else "")])
        c.execute(f"UPDATE {table} SET history=? WHERE id=?", (json.dumps(h, ensure_ascii=False), rid))


def _log_action(admin_id: int, kind: str, ref: int, action: str) -> None:
    """Записывает действие админа в журнал админ-активности."""
    with db() as c:
        c.execute("INSERT INTO actions(admin_id, kind, ref, action, ts) VALUES (?,?,?,?,?)",
                  (admin_id, kind, ref, action, datetime.now(MSK).strftime("%Y-%m-%d %H:%M:%S")))


def _decimal_text(value: Decimal) -> str:
    return format(value.normalize(), "f")


def enqueue_score(event_id: str, admin_id: int, kind: str, object_id, points: Decimal, details: str) -> bool:
    """Persist one idempotent score event. Google can be configured later."""
    user = get_user(admin_id)
    fio = (user["name"] or "").strip() if user else ""
    if not fio:
        log.warning("score %s skipped: admin %s has no full name", event_id, admin_id)
        return False
    with db() as c:
        cur = c.execute("""INSERT OR IGNORE INTO score_events(
            event_id, happened_at, fio, admin_id, kind, object_id, points, details,
            status, attempts, next_retry) VALUES(?,?,?,?,?,?,?,?, 'pending',0,0)""",
            (event_id, datetime.now(MSK).isoformat(timespec="seconds"), fio, admin_id,
             kind, str(object_id), _decimal_text(points), details))
    return cur.rowcount > 0


def enqueue_request_scores(request_id: int) -> int:
    """After close, award every unique admin who issued or accepted the request."""
    with db() as c:
        rows = c.execute("""SELECT DISTINCT admin_id FROM actions
                            WHERE kind='requests' AND ref=?
                              AND action IN ('issue','return_closed')""", (request_id,)).fetchall()
    return sum(1 for row in rows if enqueue_score(
        "request:%s:%s" % (request_id, row["admin_id"]), row["admin_id"],
        "request", request_id, SCORE_REQUEST, "Выдача или приём оборудования"))


def _score_tab_range(tab: str, cells: str) -> str:
    return "'%s'!%s" % (tab.replace("'", "''"), cells)


def _pending_scores(force: bool = False):
    with db() as c:
        if force:
            return c.execute("SELECT * FROM score_events WHERE status='pending' ORDER BY happened_at").fetchall()
        return c.execute("""SELECT * FROM score_events
                            WHERE status='pending' AND next_retry<=?
                            ORDER BY happened_at""", (time.time(),)).fetchall()


def score_status() -> dict:
    with db() as c:
        counts = {row["status"]: row["n"] for row in c.execute(
            "SELECT status, COUNT(*) n FROM score_events GROUP BY status").fetchall()}
        failed = c.execute("SELECT COUNT(*) n FROM score_events WHERE status='pending' AND last_error<>''").fetchone()["n"]
        last_error = c.execute("""SELECT last_error FROM score_events
                                  WHERE last_error<>'' ORDER BY happened_at DESC LIMIT 1""").fetchone()
    return {
        "enabled": GOOGLE_SHEETS_ENABLED,
        "googleEnabled": GOOGLE_SHEETS_ENABLED, "failed": failed,
        "pending": counts.get("pending", 0),
        "sent": counts.get("sent", 0),
        "last_error": last_error["last_error"] if last_error else "",
    }


def _google_credentials(scopes: list[str]):
    try:
        from google.oauth2.service_account import Credentials
    except Exception as exc:
        raise RuntimeError("Не установлены Google API зависимости: %s" % exc) from exc
    try:
        if GOOGLE_SERVICE_ACCOUNT_JSON_B64:
            raw = base64.b64decode(GOOGLE_SERVICE_ACCOUNT_JSON_B64).decode("utf-8")
            return Credentials.from_service_account_info(
                json.loads(raw), scopes=scopes
            )
        if GOOGLE_SERVICE_ACCOUNT_FILE:
            return Credentials.from_service_account_file(
                GOOGLE_SERVICE_ACCOUNT_FILE, scopes=scopes
            )
    except Exception as exc:
        raise RuntimeError("Не удалось прочитать ключ Google: %s" % exc) from exc
    raise RuntimeError(
        "Не заполнены GOOGLE_SERVICE_ACCOUNT_JSON_B64 "
        "или GOOGLE_SERVICE_ACCOUNT_FILE"
    )


def _google_service(readonly: bool = False):
    try:
        from googleapiclient.discovery import build
    except Exception as exc:
        raise RuntimeError("Не установлены Google API зависимости: %s" % exc) from exc
    scope = (
        "https://www.googleapis.com/auth/spreadsheets.readonly"
        if readonly
        else "https://www.googleapis.com/auth/spreadsheets"
    )
    return build(
        "sheets",
        "v4",
        credentials=_google_credentials([scope]),
        cache_discovery=False,
    )


def _ensure_google_tabs(service) -> None:
    meta = service.spreadsheets().get(
        spreadsheetId=GOOGLE_SHEET_ID, fields="sheets.properties.title").execute()
    existing = {s["properties"]["title"] for s in meta.get("sheets", [])}
    requests = []
    for title in (
        GOOGLE_SHEET_EVENTS_TAB,
        GOOGLE_SHEET_SUMMARY_TAB,
        GOOGLE_SHEET_REQUESTS_TAB,
        GOOGLE_SHEET_626_TAB,
    ):
        if title not in existing:
            requests.append({"addSheet": {"properties": {"title": title}}})
    if requests:
        service.spreadsheets().batchUpdate(
            spreadsheetId=GOOGLE_SHEET_ID, body={"requests": requests}).execute()
    values = service.spreadsheets().values()
    values.update(
        spreadsheetId=GOOGLE_SHEET_ID,
        range=_score_tab_range(GOOGLE_SHEET_EVENTS_TAB, "A1:H1"),
        valueInputOption="RAW",
        body={"values": [["event_id", "дата и время", "ФИО", "Telegram ID", "тип",
                           "ID заявки/брони", "баллы", "описание"]]},
    ).execute()
    values.update(
        spreadsheetId=GOOGLE_SHEET_ID,
        range=_score_tab_range(GOOGLE_SHEET_SUMMARY_TAB, "A1:D1"),
        valueInputOption="RAW",
        body={"values": [["ФИО", "Telegram ID", "итоговые баллы", "последнее начисление"]]},
    ).execute()


TERMINAL_STATUSES = ("closed", "rejected", "canceled")


def _created_text(ts) -> str:
    try:
        return datetime.fromtimestamp(float(ts), MSK).isoformat(timespec="minutes")
    except (TypeError, ValueError, OSError):
        return ""


def _final_note(history_text: str) -> str:
    try:
        history = json.loads(history_text or "[]")
        if history:
            last = history[-1]
            return str(last[2]) if len(last) > 2 else ""
    except (TypeError, ValueError):
        pass
    return ""


def _terminal_sheet_data():
    with db() as c:
        users = {row["id"]: row for row in c.execute("SELECT * FROM users").fetchall()}
        requests = c.execute(
            "SELECT * FROM requests WHERE status IN (?,?,?) ORDER BY id",
            TERMINAL_STATUSES,
        ).fetchall()
        studio = c.execute(
            "SELECT * FROM b626 WHERE status IN (?,?,?) ORDER BY id",
            TERMINAL_STATUSES,
        ).fetchall()

    request_headers = [
        "ID", "Создана", "Статус", "Итог/причина", "Автор", "Telegram ID",
        "Telegram", "Отделы", "Организации", "Мероприятие", "Дата выдачи",
        "Время выдачи", "Дата возврата", "Время возврата", "Состав",
        "Номера экземпляров", "Куратор", "Выдал", "Принял", "Комментарий",
        "Риск-пометки",
    ]
    request_rows = []
    for row in requests:
        user = users.get(row["user_id"])
        items = "; ".join("%s × %s" % (short, qty) for short, qty in json.loads(row["items"] or "[]"))
        try:
            raw_nums = json.loads(row["nums"] or "{}")
        except (TypeError, ValueError):
            raw_nums = {}
        nums = "; ".join(
            "%s: %s" % (short, ", ".join(map(str, values)))
            for short, values in raw_nums.items()
        )
        request_rows.append([
            str(row["id"]), _created_text(row["created_ts"]),
            ST_LABEL.get(row["status"], row["status"]), _final_note(row["history"]),
            user["name"] if user else "", str(row["user_id"]),
            ("@" + user["username"]) if user and user["username"] else "",
            ", ".join(json.loads(user["deps"] or "[]")) if user else "",
            ", ".join(o for o in json.loads(user["orgs"] or "[]") if o != "Media BMSTU") if user else "",
            row["event"], row["dfrom_iso"], row["tfrom"], row["dto_iso"], row["tto"],
            items, nums,
            _disp_user_from(users, row["curator"]) if row["curator"] else "",
            _disp_user_from(users, row["issued_by"]) if row["issued_by"] else "",
            _disp_user_from(users, row["returned_by"]) if row["returned_by"] else "",
            row["comment"], late_note(row),
        ])

    studio_headers = [
        "ID", "Создана", "Статус", "Итог/причина", "Автор", "Telegram ID",
        "Telegram", "Отделы", "Организации", "Дата", "Начало", "Окончание",
        "Цель", "Потребности", "Куратор", "Риск-пометки",
    ]
    studio_rows = []
    for row in studio:
        user = users.get(row["user_id"])
        bounds = _slot_bounds(row["slot"]) or ("", "")
        studio_rows.append([
            str(row["id"]), _created_text(row["created_ts"]),
            ST_LABEL.get(row["status"], row["status"]), _final_note(row["history"]),
            user["name"] if user else "", str(row["user_id"]),
            ("@" + user["username"]) if user and user["username"] else "",
            ", ".join(json.loads(user["deps"] or "[]")) if user else "",
            ", ".join(o for o in json.loads(user["orgs"] or "[]") if o != "Media BMSTU") if user else "",
            row["day"], bounds[0], bounds[1], row["goal"],
            ", ".join(json.loads(row["needs"] or "[]")),
            _disp_user_from(users, row["curator"]) if row["curator"] else "",
            studio_late_note(row),
        ])
    return (
        (GOOGLE_SHEET_REQUESTS_TAB, request_headers, request_rows),
        (GOOGLE_SHEET_626_TAB, studio_headers, studio_rows),
    )


def _sheet_column(number: int) -> str:
    result = ""
    while number:
        number, remainder = divmod(number - 1, 26)
        result = chr(65 + remainder) + result
    return result


def _upsert_sheet_rows(values, tab: str, headers: list[str], rows: list[list]) -> None:
    last_column = _sheet_column(len(headers))
    values.update(
        spreadsheetId=GOOGLE_SHEET_ID,
        range=_score_tab_range(tab, f"A1:{last_column}1"),
        valueInputOption="RAW",
        body={"values": [headers]},
    ).execute()
    existing = values.get(
        spreadsheetId=GOOGLE_SHEET_ID,
        range=_score_tab_range(tab, "A2:A"),
    ).execute().get("values", [])
    row_numbers = {
        str(item[0]): index + 2 for index, item in enumerate(existing) if item
    }
    append_rows, update_rows = [], []
    for row in rows:
        row_number = row_numbers.get(str(row[0]))
        if row_number:
            update_rows.append({
                "range": _score_tab_range(tab, f"A{row_number}:{last_column}{row_number}"),
                "values": [row],
            })
        else:
            append_rows.append(row)
    if update_rows:
        values.batchUpdate(
            spreadsheetId=GOOGLE_SHEET_ID,
            body={"valueInputOption": "RAW", "data": update_rows},
        ).execute()
    if append_rows:
        values.append(
            spreadsheetId=GOOGLE_SHEET_ID,
            range=_score_tab_range(tab, f"A:{last_column}"),
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body={"values": append_rows},
        ).execute()


def _sync_terminal_sheets(service) -> None:
    values = service.spreadsheets().values()
    for tab, headers, rows in _terminal_sheet_data():
        _upsert_sheet_rows(values, tab, headers, rows)


def _mark_score_retry(event_ids, error: str) -> None:
    delays = (60, 300, 900, 3600)
    with db() as c:
        for event_id in event_ids:
            row = c.execute("SELECT attempts FROM score_events WHERE event_id=?", (event_id,)).fetchone()
            attempts = (row["attempts"] if row else 0) + 1
            delay = delays[min(attempts - 1, len(delays) - 1)]
            c.execute("""UPDATE score_events SET attempts=?, next_retry=?, last_error=?
                         WHERE event_id=?""", (attempts, time.time() + delay, error[:500], event_id))


def sync_scores_once(force: bool = False) -> dict:
    rows = _pending_scores(force)
    event_ids = [row["event_id"] for row in rows]
    try:
        service = _google_service()
        _ensure_google_tabs(service)
        _sync_terminal_sheets(service)
        if not rows:
            return {"sent": 0, "pending": score_status()["pending"]}
        values = service.spreadsheets().values()
        existing_result = values.get(
            spreadsheetId=GOOGLE_SHEET_ID,
            range=_score_tab_range(GOOGLE_SHEET_EVENTS_TAB, "A2:A"),
        ).execute()
        existing_ids = {str(row[0]) for row in existing_result.get("values", []) if row}
        append_rows = [[row["event_id"], row["happened_at"], row["fio"], str(row["admin_id"]),
                        row["kind"], row["object_id"], row["points"], row["details"]]
                       for row in rows if row["event_id"] not in existing_ids]
        if append_rows:
            values.append(
                spreadsheetId=GOOGLE_SHEET_ID,
                range=_score_tab_range(GOOGLE_SHEET_EVENTS_TAB, "A:H"),
                valueInputOption="RAW", insertDataOption="INSERT_ROWS",
                body={"values": append_rows},
            ).execute()

        ledger = values.get(
            spreadsheetId=GOOGLE_SHEET_ID,
            range=_score_tab_range(GOOGLE_SHEET_EVENTS_TAB, "A2:H"),
        ).execute().get("values", [])
        totals = {}
        for row in ledger:
            if len(row) < 7:
                continue
            fio = str(row[2]).strip()
            if not fio:
                continue
            try:
                points = Decimal(str(row[6]).replace(",", "."))
            except InvalidOperation:
                continue
            item = totals.setdefault(fio, {"admin_id": str(row[3]) if len(row) > 3 else "",
                                           "points": Decimal("0"), "last": ""})
            item["points"] += points
            happened = str(row[1]) if len(row) > 1 else ""
            if happened >= item["last"]:
                item["last"] = happened
                item["admin_id"] = str(row[3]) if len(row) > 3 else item["admin_id"]
        summary = [[fio, data["admin_id"], _decimal_text(data["points"]), data["last"]]
                   for fio, data in sorted(totals.items())]
        values.clear(
            spreadsheetId=GOOGLE_SHEET_ID,
            range=_score_tab_range(GOOGLE_SHEET_SUMMARY_TAB, "A2:D"), body={},
        ).execute()
        if summary:
            values.update(
                spreadsheetId=GOOGLE_SHEET_ID,
                range=_score_tab_range(GOOGLE_SHEET_SUMMARY_TAB, "A2:D"),
                valueInputOption="RAW", body={"values": summary},
            ).execute()
        with db() as c:
            now = datetime.now(MSK).isoformat(timespec="seconds")
            c.executemany("""UPDATE score_events SET status='sent', sent_at=?, last_error=''
                           WHERE event_id=?""", [(now, event_id) for event_id in event_ids])
        return {"sent": len(event_ids), "pending": score_status()["pending"]}
    except Exception as exc:
        _mark_score_retry(event_ids, str(exc))
        raise


async def sync_scores(force: bool = False) -> dict:
    if not GOOGLE_SHEETS_ENABLED:
        raise RuntimeError("Google Sheets выключен в .env")
    return await asyncio.to_thread(sync_scores_once, force)


async def score_worker() -> None:
    while True:
        if GOOGLE_SHEETS_ENABLED:
            try:
                await sync_scores()
            except Exception as exc:
                log.warning("Google Sheets score sync failed: %s", exc)
        await asyncio.sleep(60)


@auth
async def api_req_action(request, body, uid):
    rid, action = body.get("id"), body.get("action")
    comment = clean_text(body.get("comment"), 500)
    with db() as c:
        r = c.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone()
    if not r:
        return jerr("Заявка не найдена.", 404)
    owner = r["user_id"]
    curator_or_senior = r["curator"] == uid or is_senior(uid)
    if action in ('issue', 'userret', 'return'):
        error = equipment_action_error(uid)
        if error:
            return jerr(error, 403)

    if action == "cancel":
        if uid != owner or r["status"] not in ("new", "curator", "approved"):
            return jerr("Отменить заявку может только её владелец до выдачи.", 403)
        if not comment:
            return jerr("Укажите причину отмены.")
        with db() as c:
            c.execute("UPDATE requests SET status='canceled' WHERE id=?", (rid,))
        _push_hist("requests", rid, "canceled", comment)
        if r["curator"]:
            await notify(r["curator"], f"Заявка ID {rid} отменена пользователем. Причина: {comment}")
    elif action == "userret":
        if uid == owner and r["status"] == "ret":
            return web.json_response(boot_payload(uid))
        if uid != owner or r["status"] != "issued":
            return jerr("Сдать можно только выданную заявку.")
        photos = _decode_photos(body.get("photos"))
        if not isinstance(body.get("photos"), list) or not photos or len(photos) != len(body["photos"]):
            return jerr("Приложите от 1 до 5 корректных фотографий (до 4 МБ каждая).")
        error = await deliver_return_photos("requests", rid, r["curator"], photos, tx.request_return_caption(rid, comment))
        if error:
            return jerr(error, 502)
        with db() as c:
            c.execute("UPDATE requests SET status='ret' WHERE id=?", (rid,))
        _push_hist("requests", rid, "ret", "фото доставлены" + (" · " + comment if comment else ""))

    elif not is_admin(uid):
        return jerr("Недостаточно прав.", 403)
    elif action == "curator":
        if r["curator"] or r["status"] not in ("approved", "issued", "ret") or time_change('req', rid):
            return jerr("Эту заявку сейчас нельзя принять в кураторство.")
        new_status = r["status"]
        with db() as c:
            c.execute("UPDATE requests SET status=?, curator=? WHERE id=?", (new_status, uid, rid))
        _push_hist("requests", rid, "curator" if new_status == "approved" else new_status, "новый куратор")
        _log_action(uid, "requests", rid, "curator")
        await notify(
            owner,
            f"По заявке ID {rid} назначен куратор {_disp_user(uid)}. "
            "Откройте Оборудыш, чтобы посмотреть детали.",
        )
    elif action == "uncurator":
        if not curator_or_senior or not r['curator'] or r["status"] not in ("new", "curator", "approved", "issued", "ret"):
            return jerr("Снять кураторство может только текущий куратор активной заявки.")
        new_status = "new" if r["status"] == "curator" else r["status"]
        with db() as c:
            c.execute("UPDATE requests SET status=?, curator=NULL WHERE id=?", (new_status, rid))
            if new_status in ("new", "approved"):
                c.execute("DELETE FROM admin_offers WHERE ref=?", (rid,))
                c.execute("DELETE FROM offer_escalations WHERE ref=?", (rid,))
                c.execute("DELETE FROM offer_escalation_receipts WHERE ref=?", (rid,))
        _push_hist("requests", rid, new_status, "куратор снял себя")
        await notify(owner, f"По заявке ID {rid} куратор снял себя.")
    elif action in ("approved", "rejected"):
        if action == 'approved':
            if r['status'] not in ('new', 'curator') and not (r['status'] in ('issued','ret') and r['review_pending']):
                return jerr('Эта заявка уже согласована или завершена.')
            if time_change('req', rid):
                return jerr('Дождитесь изменения времени пользователем.')
        elif r['status'] not in ('new', 'curator', 'approved') or not (curator_or_senior or not r['curator'] or r['status']=='new' or booking_admin_warnings(r)):
            return jerr('Эту заявку сейчас нельзя отклонить.',403)
        if action == "rejected" and not comment:
            return jerr("Укажите причину отказа.")
        new_status = (r['status'] if r['status'] in ('issued','ret') else 'approved') if action == 'approved' else 'rejected'
        with db() as c:
            c.execute("UPDATE requests SET status=?,review_pending=0 WHERE id=?", (new_status, rid))
            if action == 'approved':
                c.execute('UPDATE requests SET approved_by=?,approved_at=? WHERE id=?',
                          (uid,datetime.now(MSK).strftime('%Y-%m-%d %H:%M'),rid))
        _push_hist("requests", rid, new_status, comment if action == "rejected" else
                   ('изменённый состав согласован' if r['review_pending'] else 'согласовал')+' · '+_disp_user(uid))
        _log_action(uid, "requests", rid, action)
        if action == "approved":
            with db() as c:
                c.execute('DELETE FROM admin_offers WHERE ref=?',(rid,))
                c.execute('DELETE FROM offer_escalations WHERE ref=?',(rid,))
                c.execute('DELETE FROM offer_escalation_receipts WHERE ref=?',(rid,))
            if r['status'] in ('issued','ret'):
                await notify(owner, f'✅ Изменённый состав заявки ID {rid} согласован.')
            else:
                await notify(owner, f"✅ Заявка ID {rid} согласована. Получение: {r['dfrom']}." + (' Куратор: '+_disp_user(r['curator']) if r['curator'] else ' Дождитесь назначения куратора.'))
        else:
            await notify(
                owner,
                f"⛔ Заявка ID {rid} отклонена."
                + (f" Причина: {comment}" if comment else ""),
            )
    elif action == "issue":
        if inventory_is_active():
            return jerr("Во время инвентаризации оборудование нельзя выдавать.", 423)
        if r["status"] != "approved" or not curator_or_senior or time_change('req',rid):
            return jerr("Выдать оборудование может только куратор заявки или старший.", 403)
        if not r['curator']:
            return jerr('Сначала станьте куратором заявки, затем выдайте оборудование.')
        raw_items = body.get("items") if body.get("items") is not None else json.loads(r["items"])
        items, err = validate_items(uid, raw_items, allow_restricted=True)
        if err:
            return jerr(err)
        if dict(items) != dict(json.loads(r['items'])):
            return jerr('Состав изменился. Сохраните его и согласуйте заявку заново перед выдачей.')
        async with BOOKING_LOCK:
            err = check_availability(
                items, r["dfrom_iso"], r["dto_iso"], r["tfrom"], r["tto"], exclude_rid=rid
            )
            if err:
                return jerr(err)
            nums, err = assign_numbers(
                items, r["dfrom_iso"], r["dto_iso"], r["tfrom"], r["tto"], exclude_rid=rid,
                preferred=body.get("nums"),
            )
            if err:
                return jerr(err)
            with db() as c:
                c.execute(
                    "UPDATE requests SET items=?, status='issued', taken_at=?, nums=?, issued_by=? WHERE id=?",
                    (json.dumps(items, ensure_ascii=False), now_str(),
                     json.dumps(nums, ensure_ascii=False), uid, rid),
                )
        note = "состав изменён" if items != json.loads(r["items"]) else ""
        _push_hist("requests", rid, "issued", (note + (" · " + comment if comment else "")).strip(" ·"))
        _log_action(uid, "requests", rid, "issue")
        await notify(owner, tx.equipment_issued_message(rid, items, r["dto"], comment, CATALOG_META))
    elif action == "return":
        if r['review_pending']:
            return jerr('Сначала согласуйте изменённый состав заявки.')
        if r["status"] != "ret":
            return jerr("Принять возврат можно только после сдачи пользователем.")
        if not curator_or_senior:
            return jerr("Принять возврат может только куратор заявки или старший.", 403)
        if comment and not is_senior(uid):
            with db() as c:
                c.execute("UPDATE requests SET escalated=1 WHERE id=?", (rid,))
                c.execute(
                    "INSERT INTO messages(kind, ref, sender, text, tm, role) "
                    "VALUES('req',?,?,?,?,'admin')",
                    (rid, uid, "Проблема при возврате: " + comment,
                     datetime.now(MSK).strftime("%H:%M")),
                )
            _push_hist("requests", rid, "ret", "проблемный возврат → старшим: " + comment)
            _log_action(uid, "requests", rid, "return_escalated")
            await notify_seniors(
                f"⚠️ Проблемный возврат по заявке ID {rid}: «{comment}». Подробности в приложении."
            )
        else:
            if r["escalated"] and not is_senior(uid):
                return jerr("Этот возврат уже передан старшим.")
            with db() as c:
                c.execute(
                    "UPDATE requests SET status='closed', escalated=0, "
                    "returned_at=COALESCE(returned_at, ?), returned_by=? WHERE id=?",
                    (now_str(), uid, rid),
                )
            _push_hist("requests", rid, "closed")
            _log_action(uid, "requests", rid, "return_closed")
            enqueue_request_scores(rid)
            await notify(owner, f"✅ Возврат по заявке ID {rid} принят, заявка закрыта. Спасибо!")
    else:
        return jerr("Действие недоступно.")
    with db() as c:
        row = c.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone()
    await send_or_update_card("requests", row)
    return web.json_response(boot_payload(uid))

@auth
async def api_626_create(request, body, uid):
    u = get_user(uid)
    if not (u and u["agreed"] and u["verified"] == "ok"):
        return jerr("Сначала завершите регистрацию и верификацию.")
    day = body.get("day") or ""
    slot, err = validate_626_window(day, body.get("slot") or "", uid=uid)
    if err: return jerr(err)
    goal = clean_text(body.get("goal"), 100)
    if not goal: return jerr("Укажите цель бронирования.")
    needs = body.get("needs") or []
    if not isinstance(needs, list) or len(needs) > 10 or any(not isinstance(item, str) for item in needs):
        return jerr("Некорректный список дополнительного оборудования.")
    async with BOOKING_LOCK:
        if studio_conflict(day, slot): return jerr("Этот интервал уже занят — выберите другое время.")
        hist = [["new", now_str()]]
        with db() as c:
            cur = c.execute("INSERT INTO b626(user_id, day, slot, goal, needs, history, created_ts) VALUES(?,?,?,?,?,?,?)", (uid, day, slot, goal, json.dumps([clean_text(item, 200) for item in needs], ensure_ascii=False), json.dumps(hist, ensure_ascii=False), time.time()))
            bid = cur.lastrowid; row = c.execute("SELECT * FROM b626 WHERE id=?", (bid,)).fetchone()
    await send_or_update_card("b626", row)
    await notify_seniors(f"🏛 Новая бронь 626 №{bid}: {day} {slot} — требуется согласование.")
    return web.json_response(boot_payload(uid))

@auth
async def api_626_action(request, body, uid):
    bid, action = body.get("id"), body.get("action")
    comment = clean_text(body.get("comment"), 500)
    with db() as c:
        b = c.execute("SELECT * FROM b626 WHERE id=?", (bid,)).fetchone()
    if not b:
        return jerr("Бронь не найдена.", 404)
    owner = b["user_id"]
    curator_or_senior = b["curator"] == uid or is_senior(uid)
    if action == "cancel":
        can_cancel = is_senior(uid) or ((uid == owner or (is_admin(uid) and (b['curator'] == uid or booking_admin_warnings(b, studio=True)))) and not studio_started(b))
        if b["status"] not in ("new", "approved") or not can_cancel:
            return jerr("Отменить бронь до начала может владелец или куратор, после начала — старший.", 403)
        if not comment:
            return jerr("Укажите причину отмены.")
        with db() as c:
            c.execute("UPDATE b626 SET status='canceled' WHERE id=?", (bid,))
        _push_hist("b626", bid, "canceled", comment)
        await notify(owner, f"Бронь 626 №{bid} отменена. {comment}")
        if b['curator'] and b['curator'] != owner:
            await notify(b['curator'], f"Бронь 626 №{bid} отменена. Причина: {comment}")
    elif action == "handover":
        if uid == owner and b["status"] == "ret":
            return web.json_response(boot_payload(uid))
        if uid != owner or b["status"] != "approved":
            return jerr("Сдать можно только согласованную бронь.")
        photos = _decode_photos(body.get("photos"))
        if not isinstance(body.get("photos"), list) or not photos or len(photos) != len(body["photos"]):
            return jerr("Приложите от 1 до 5 корректных фотографий (до 4 МБ каждая).")
        error = await deliver_return_photos("b626", bid, b["curator"], photos, tx.studio_return_caption(bid, comment))
        if error:
            return jerr(error, 502)
        with db() as c:
            c.execute("UPDATE b626 SET status='ret' WHERE id=?", (bid,))
        _push_hist("b626", bid, "ret", "фото доставлены" + (" · " + comment if comment else ""))

    elif action in ("approved", "rejected"):
        if not is_senior(uid):
            return jerr("Брони 626 согласуют только старшие администраторы.", 403)
        if b["status"] != "new":
            return jerr("Решение по этой брони уже принято.")
        if action == 'approved' and time_change('626',bid):
            return jerr('Дождитесь изменения времени пользователем.')
        if action == 'rejected' and not comment:
            return jerr('Укажите причину отказа.')
        with db() as c:
            c.execute("UPDATE b626 SET status=? WHERE id=?", (action, bid))
            if action == 'approved':
                c.execute('UPDATE b626 SET approved_by=?,approved_at=? WHERE id=?',
                          (uid,datetime.now(MSK).strftime('%Y-%m-%d %H:%M'),bid))
        _push_hist("b626", bid, action, comment if action == "rejected" else 'согласовал · '+_disp_user(uid))
        _log_action(uid, "b626", bid, action)
        if action == "approved":
            await notify(
                owner,
                f"✅ Бронь 626 №{bid} ({b['day']} {b['slot']}) согласована. "
                "Дождитесь назначения куратора.",
            )
        else:
            await notify(
                owner,
                f"⛔ Бронь 626 №{bid} отклонена."
                + (f" Причина: {comment}" if comment else ""),
            )
    elif action == "uncurator":
        if not curator_or_senior or b["status"] not in ("approved", "ret"):
            return jerr("Сменить куратора может текущий куратор или старший.", 403)
        with db() as c:
            c.execute("UPDATE b626 SET curator=NULL WHERE id=?", (bid,))
        _log_action(uid, "b626", bid, "uncurator")
        await notify(owner, f"По брони 626 №{bid} ожидается новый куратор.")
    elif action == "curator":
        if not is_admin(uid):
            return jerr("Недостаточно прав.", 403)
        if b["status"] not in ("approved", "ret") or b["curator"] or time_change('626',bid):
            return jerr("Куратором можно стать только у согласованной свободной брони.")
        with db() as c:
            c.execute("UPDATE b626 SET curator=? WHERE id=?", (uid, bid))
        _log_action(uid, "b626", bid, "curator")
        await notify(owner, f"По брони 626 №{bid} назначен куратор {_disp_user(uid)}.")
    elif action == "closed":
        if b["status"] != "ret":
            return jerr("Завершить можно только бронь после сдачи.")
        if not curator_or_senior:
            return jerr("Завершить бронь может её куратор или старший.", 403)
        with db() as c:
            c.execute("UPDATE b626 SET status='closed' WHERE id=?", (bid,))
        _push_hist("b626", bid, "closed", comment)
        _log_action(uid, "b626", bid, "closed")
        if b["curator"]:
            enqueue_score(
                "626:%s:%s" % (bid, b["curator"]), b["curator"], "626", bid,
                SCORE_626, "Куратор брони 626",
            )
        await notify(owner, f"✅ Бронь 626 №{bid} завершена. Спасибо, приходите ещё!")
    else:
        return jerr("Действие недоступно.")
    with db() as c:
        row = c.execute("SELECT * FROM b626 WHERE id=?", (bid,)).fetchone()
    await send_or_update_card("b626", row)
    return web.json_response(boot_payload(uid))

@auth
async def api_chat(request, body, uid):
    kind = body.get("kind")
    ref = body.get("id")
    text = clean_text(body.get("text"), 1000)
    if kind not in ("req", "626") or not text:
        return jerr("Пустое сообщение.")
    table = "requests" if kind == "req" else "b626"
    with db() as c:
        row = c.execute(f"SELECT * FROM {table} WHERE id=?", (ref,)).fetchone()
    if not row:
        return jerr("Не найдено.", 404)
    if uid != row["user_id"] and not is_admin(uid):
        return jerr("Нет доступа к переписке.", 403)
    # роль, из которой пишут (для подписи и красного цвета старшего) - с проверкой прав
    role = body.get("asRole") or ""
    if uid == row["user_id"]:
        role = "user"
    elif role == "senior" and not is_senior(uid):
        role = "admin" if is_admin(uid) else "user"
    elif role == "admin" and not is_admin(uid):
        role = "user"
    with db() as c:
        c.execute("INSERT INTO messages(kind, ref, sender, text, tm, role) VALUES(?,?,?,?,?,?)",
                  (kind, ref, uid, text, datetime.now(MSK).strftime("%H:%M"), role))
    label = f"заявке ID {ref}" if kind == "req" else f"брони 626 №{ref}"
    if uid == row["user_id"]:
        if row["curator"]:
            await notify(row["curator"], f"💬 Сообщение по {label} от {_disp_user(uid)}:\n'{text}'")
        else:
            card=f"💬 Сообщение по {label} от {_disp_user(uid)}:\n{text}"
            if ADMIN_CHAT_ID:
                await notify(ADMIN_CHAT_ID,card,reply_markup=channel_request_button(ref) if kind=='req' else None)
            else:
                await notify_seniors(card)
    else:
        who = "Старший" if role == "senior" else ('Куратор' if row['curator']==uid else 'Администратор')
        await notify(row["user_id"], f"💬 {who} по {label}:\n'{text}'\nОтветить можно в приложении.")
        # пишут из панели старшего - уведомить и куратора
        if role == "senior" and row["curator"] and row["curator"] != uid:
            await notify(row["curator"], f"💬 Старший подключился к {label}:\n'{text}'")
    return web.json_response(boot_payload(uid))


@auth
async def api_read(request, body, uid):
    """Отметить переписку прочитанной: seen = последний id сообщения."""
    kind = body.get("kind")
    ref = body.get("id")
    if kind not in ("req", "626", "appeal") or not ref:
        return web.json_response({"ok": True})
    with db() as c:
        table={'req':'requests','626':'b626','appeal':'appeals'}[kind]
        row=c.execute(f'SELECT user_id FROM {table} WHERE id=?',(ref,)).fetchone()
        if not row or (row['user_id']!=uid and not is_admin(uid)):
            return jerr('Нет доступа к переписке.',403)
        last = c.execute("SELECT MAX(id) m FROM messages WHERE kind=? AND ref=?", (kind, ref)).fetchone()["m"] or 0
        c.execute("INSERT OR REPLACE INTO reads(user_id, kind, ref, seen) VALUES(?,?,?,?)", (uid, kind, ref, last))
    return web.json_response({"ok": True})


@auth
async def api_verify(request, body, uid):
    if not is_senior(uid):
        return jerr("Только для старших админов.", 403)
    target = body.get("userId")
    action = body.get("action")
    tu = get_user(target)
    if not tu:
        return jerr("Пользователь не найден.", 404)
    if action == "ok":
        role = body.get("role") or "активист"
        if role == "production" and not ENABLE_PRODUCTION_ROLE:
            return jerr("Роль production временно отключена.", 400)
        with db() as c:
            c.execute("UPDATE users SET verified='ok', role=? WHERE id=?", (role, target))
        await notify(target, f"✅ Верификация пройдена! Роль: {role}. Приложение открыто - можно бронировать.")
    elif action == "no":
        reason = (body.get("reason") or "").strip()[:200]
        with db() as c:
            c.execute("UPDATE users SET verified='rejected', block_reason=? WHERE id=?", (reason, target))
        await notify(target, "Заявка на верификацию отклонена."
                     + (f" Причина: {reason}." if reason else "")
                     + " Можно исправить данные и подать заново.")
    elif action == "block":
        reason = (body.get("reason") or "").strip()[:200]
        # срок: days (число) приоритетнее term (день/неделя/месяц/навсегда)
        term_days = {"день": 1, "неделя": 7, "месяц": 30, "навсегда": 0}
        try:
            days = int(body.get("days") or 0)
        except (TypeError, ValueError):
            days = 0
        if not days:
            days = term_days.get((body.get("term") or "").strip(), 0)
        until = (datetime.now(MSK) + timedelta(days=days)).strftime("%Y-%m-%d") if days > 0 else ""
        note = reason + (f" · до {until}" if until else " · навсегда")
        with db() as c:
            c.execute("UPDATE users SET verified='blocked', block_reason=?, block_until=? WHERE id=?",
                      (note.strip(" ·"), until, target))
        await notify(target, "Вы заблокированы в Оборудыше" + (f" до {until}" if until else "")
                     + (f". Причина: {reason}" if reason else "") + ". По вопросам - @Kyuller")
    elif action == "unblock":
        with db() as c:
            c.execute("UPDATE users SET verified='ok', block_reason='', block_until='' WHERE id=?", (target,))
        await notify(target, "✅ Вас разблокировали в Оборудыше - доступ снова открыт.")
    else:
        return jerr("Неизвестное действие.")
    return web.json_response(boot_payload(uid))


@auth
async def api_appeal(request, body, uid):
    """Сохраняем обращение до отправки уведомлений; автор анонимного скрыт в payload."""
    text = clean_text(body.get("text"), 1000)
    if not text:
        return jerr("Пустое обращение.")
    anon = bool(body.get("anon"))
    photos = [] if anon else _decode_photos(body.get("photos"))  # аноним - без фото
    with db() as c:
        ref=c.execute('INSERT INTO appeals(user_id,anonymous,text,photo_count,created_at) VALUES(?,?,?,?,?)',
                      (uid,int(anon),text,len(photos),datetime.now(MSK).strftime('%Y-%m-%d %H:%M'))).lastrowid
    u = get_user(uid)
    who = "аноним" if anon else f"{(u['name'] if u and u['name'] else _disp_user(uid))} ({_disp_user(uid)})"
    card = f"💬 Обращение №{ref} в команду Оборудыша\nОт: {who}\n\n{text}\n\nОтветить и закрыть можно в разделе «Обращения»."
    delivered = False
    if ADMIN_CHAT_ID and bot is not None:
        try:
            if photos:
                await _send_blobs(ADMIN_CHAT_ID, photos, card[:1024])
            else:
                await bot.send_message(ADMIN_CHAT_ID, card)
            delivered = True
        except Exception as e:
            log.warning("appeal card failed: %s", e)
    if not delivered:
        await notify_seniors(card)  # фолбэк: канал не задан/недоступен - старшим в личку
        for sid in (SENIOR_ADMIN_IDS if photos else set()):
            await _send_blobs(sid, photos, card[:1024])
    return web.json_response(boot_payload(uid))


@auth
async def api_appeal_action(request, body, uid):
    ref, action=body.get('id'),body.get('action')
    with db() as c:
        row=c.execute('SELECT * FROM appeals WHERE id=?',(ref,)).fetchone()
    if not row:
        return jerr('Обращение не найдено.',404)
    admin=is_admin(uid)
    if not admin and row['user_id']!=uid:
        return jerr('Нет доступа к обращению.',403)
    if action=='reply':
        text=clean_text(body.get('text'),1000)
        if not text:
            return jerr('Напишите сообщение.')
        if row['status']!='open':
            return jerr('Обращение закрыто. Администратор может открыть его заново.')
        owner=uid==row['user_id']
        role='user' if owner else ('senior' if is_senior(uid) and body.get('asRole')=='senior' else 'admin')
        with db() as c:
            c.execute('INSERT INTO messages(kind,ref,sender,text,tm,role) VALUES(?,?,?,?,?,?)',
                      ('appeal',ref,uid,text,datetime.now(MSK).strftime('%H:%M'),role))
        if not owner:
            await notify(row['user_id'],f'💬 Ответ на обращение №{ref}:\n{text}\n\nПродолжить переписку можно в разделе «Мои обращения».')
        else:
            card=f'💬 Новое сообщение по обращению №{ref}:\n{text}'
            if ADMIN_CHAT_ID:
                await notify(ADMIN_CHAT_ID,card)
            else:
                await notify_seniors(card)
    elif action in ('close','reopen'):
        if not admin:
            return jerr('Закрывать и открывать обращения могут только администраторы.',403)
        status='closed' if action=='close' else 'open'
        if row['status']!=status:
            with db() as c:
                c.execute('UPDATE appeals SET status=?,closed_at=?,closed_by=? WHERE id=?',
                          (status,datetime.now(MSK).strftime('%Y-%m-%d %H:%M') if status=='closed' else None,
                           uid if status=='closed' else None,ref))
            await notify(row['user_id'],f'Обращение №{ref} '+('закрыто.' if status=='closed' else 'снова открыто.'))
    else:
        return jerr('Неизвестное действие.')
    return web.json_response(boot_payload(uid))


START_PAGES={'home','adminHub','seniorHub','allRequests','equipmentState','adminCalendar','appeals'}


@auth
async def api_preferences(request, body, uid):
    with db() as c:
        row=c.execute('SELECT * FROM user_preferences WHERE user_id=?',(uid,)).fetchone()
    page=body.get('startPage',row['start_page'] if row else 'home')
    if 'startPage' not in body and ((page!='home' and not is_admin(uid)) or (page=='seniorHub' and not is_senior(uid))):
        page='home'
    show=body.get('showPast',bool(row['show_past']) if row else True)
    if not isinstance(page,str) or page not in START_PAGES or (page!='home' and not is_admin(uid)) or (page=='seniorHub' and not is_senior(uid)):
        return jerr('Эта стартовая страница недоступна.',403)
    if not isinstance(show,bool):
        return jerr('Некорректная настройка истории.')
    with db() as c:
        c.execute('INSERT OR REPLACE INTO user_preferences(user_id,start_page,show_past) VALUES(?,?,?)',
                  (uid,page,int(show)))
    return web.json_response(boot_payload(uid))


@auth
async def api_user_role(request, body, uid):
    """Старший меняет назначенную роль пользователю в любой момент."""
    if not is_senior(uid):
        return jerr("Только для старших админов.", 403)
    target = body.get("userId")
    role = (body.get("role") or "").strip()
    allowed_roles = ("активист", "стажёр", "СО/ССФ") + (("production",) if ENABLE_PRODUCTION_ROLE else ())
    if role not in allowed_roles:
        return jerr("Неизвестная роль.")
    if not get_user(target):
        return jerr("Пользователь не найден.", 404)
    with db() as c:
        c.execute("UPDATE users SET role=? WHERE id=?", (role, target))
    await notify(target, f"Ваша роль обновлена: {role}.")
    return web.json_response(boot_payload(uid))


@auth
async def api_user_delete(request, body, uid):
    """Старший удаляет пользователя. Его заявки/брони остаются (автор станет '?')."""
    if not is_senior(uid):
        return jerr("Только для старших админов.", 403)
    target = body.get("userId")
    if target in SENIOR_ADMIN_IDS:
        return jerr("Старшего админа удалить нельзя.")
    if not get_user(target):
        return jerr("Пользователь не найден.", 404)
    with db() as c:
        c.execute("DELETE FROM users WHERE id=?", (target,))
    return web.json_response(boot_payload(uid))


@auth
async def api_category_block(request, body, uid):
    """Старший блокирует/разблокирует категорию каталога."""
    if not is_senior(uid):
        return jerr("Только для старших админов.", 403)
    cat = (body.get("cat") or "").strip()[:80]
    if not cat:
        return jerr("Не указана категория.")
    unblock = bool(body.get("unblock"))
    until = ""
    term_label = ""
    if not unblock:
        term = (body.get("term") or "").strip()[:20]
        hours = {"1h": 1, "6h": 6, "12h": 12}.get(term)
        if hours:
            until = (datetime.now(MSK) + timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M")
            term_label = f"на {hours} " + ("час" if hours == 1 else "часов")
        elif term == "period":
            raw_until = (body.get("until") or "").strip()[:20]
            try:
                until_dt = datetime.strptime(raw_until, "%Y-%m-%d")
            except ValueError:
                return jerr("Некорректная дата.")
            until = raw_until + " 23:59"
            term_label = "до " + until_dt.strftime("%d.%m.%Y")
        elif term == "forever":
            term_label = "навсегда"
        else:
            return jerr("Не указан срок блокировки.")
    with db() as c:
        if unblock:
            c.execute("DELETE FROM cat_blocks WHERE cat=?", (cat,))
        else:
            c.execute("INSERT OR REPLACE INTO cat_blocks(cat, until, term) VALUES(?,?,?)",
                      (cat, until, term_label))
    if not unblock and ADMIN_CHAT_ID and bot is not None:
        text = f"🔒 Категория «{cat}» заблокирована " + term_label
        try:
            await bot.send_message(ADMIN_CHAT_ID, text)
        except Exception as e:
            log.warning("cat block notify failed: %s", e)
    return web.json_response(boot_payload(uid))


@auth
async def api_equip_add(request, body, uid):
    """Старший добавляет позицию в рентал (живёт в БД, домержится в каталог/тоталы)."""
    if not is_senior(uid):
        return jerr("Только для старших админов.", 403)
    cat = (body.get("cat") or "").strip()[:80]
    short = (body.get("short") or "").strip()[:80]
    full = (body.get("full") or "").strip()[:160]
    level = (body.get("level") or "").strip()
    if level not in ("", "акт", "глава"):
        level = ""
    try:
        total = max(1, int(body.get("total") or 1))
    except (TypeError, ValueError):
        total = 1
    if not cat or not short:
        return jerr("Укажите категорию и короткое название.")
    if short in TOTALS:
        return jerr("Позиция с таким названием уже есть.")
    with db() as c:
        c.execute("INSERT INTO extra_items(cat, short, full, total, level, created) VALUES(?,?,?,?,?,?)",
                  (cat, short, full, total, level, now_str()))
    load_catalog()
    sync_equipment_units()
    return web.json_response(boot_payload(uid))


@auth
async def api_equip_del(request, body, uid):
    if not is_senior(uid):
        return jerr("Только для старших админов.", 403)
    short = (body.get("short") or "").strip()
    with db() as c:
        c.execute("DELETE FROM extra_items WHERE short=?", (short,))
    load_catalog()
    sync_equipment_units()
    return web.json_response(boot_payload(uid))


@auth
async def api_equip_remove(request, body, uid):
    """Скрыть любую позицию каталога (базовую или добавленную) - обратимо."""
    if not is_senior(uid):
        return jerr("Только для старших админов.", 403)
    short = (body.get("short") or "").strip()
    if not short:
        return jerr("Не указана позиция.")
    with db() as c:
        c.execute("INSERT OR IGNORE INTO removed_items(short) VALUES(?)", (short,))
    load_catalog()
    sync_equipment_units()
    return web.json_response(boot_payload(uid))


@auth
async def api_equip_restore(request, body, uid):
    if not is_senior(uid):
        return jerr("Только для старших админов.", 403)
    short = (body.get("short") or "").strip()
    with db() as c:
        c.execute("DELETE FROM removed_items WHERE short=?", (short,))
    load_catalog()
    sync_equipment_units()
    return web.json_response(boot_payload(uid))


@auth
async def api_favset_add(request, body, uid):
    """Сохранить избранный набор оборудки (свой)."""
    name = (body.get("name") or "").strip()[:60]
    items = body.get("items") or []
    if not name or not items:
        return jerr("Укажите название и состав набора.")
    with db() as c:
        n = c.execute("SELECT COUNT(*) c FROM fav_sets WHERE user_id=?", (uid,)).fetchone()["c"]
        if n >= 20:
            return jerr("Слишком много наборов (максимум 20).")
        c.execute("INSERT INTO fav_sets(user_id, name, items, created) VALUES(?,?,?,?)",
                  (uid, name, json.dumps(items, ensure_ascii=False), now_str()))
    return web.json_response(boot_payload(uid))


@auth
async def api_favset_del(request, body, uid):
    fid = body.get("id")
    with db() as c:
        c.execute("DELETE FROM fav_sets WHERE id=? AND user_id=?", (fid, uid))
    return web.json_response(boot_payload(uid))


def admin_activity(limit=None):
    with db() as c:
        rows = c.execute("SELECT admin_id, kind, action FROM actions").fetchall()
    data = {}
    for row in rows:
        name = _disp_user(row["admin_id"])
        item = data.setdefault(row['admin_id'], {"name": name if name!='админ' else f"ID {row['admin_id']}", "curated": 0, "issued": 0, "returned": 0, "rejected": 0, "studio": 0})
        item.setdefault('approved',0)
        if row['action']=='approved' and row['kind'] in ('requests','b626'):
            item['approved'] += 1
        if row["kind"] == "requests":
            if row["action"] == "curator": item["curated"] += 1
            elif row["action"] == "issue": item["issued"] += 1
            elif row["action"] == "return_closed": item["returned"] += 1
            elif row["action"] == "rejected": item["rejected"] += 1
        elif row["kind"] == "b626":
            if row['action']!='approved':
                item["studio"] += 1
    result = sorted(data.values(), key=lambda item: (-item["curated"], -item["issued"], item["name"]))
    return result[:limit] if limit else result



MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|>])")


def md_escape(value) -> str:
    return MD_SPECIAL.sub(r"\\\1", str(value or ""))


def _rich_chunks(sections, limit=30000):
    chunks, current = [], ""
    for section in sections:
        section = str(section).strip()
        if not section:
            continue
        candidate = (current + "\n\n" + section).strip()
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
        while len(section) > limit:
            cut = section.rfind("\n", 0, limit)
            if cut < limit // 2:
                cut = limit
            chunks.append(section[:cut].strip())
            section = section[cut:].strip()
        current = section
    if current:
        chunks.append(current)
    return chunks


async def send_rich_markdown(chat_id: int, sections) -> None:
    if bot is None or not chat_id:
        return
    for chunk in _rich_chunks(sections):
        try:
            await bot.send_rich_message(chat_id, rich_message=InputRichMessage(markdown=chunk))
        except Exception as exc:
            log.warning("rich message failed, plain fallback: %s", exc)
            rest = chunk
            while rest:
                cut = rest.rfind("\n", 0, 3900)
                if cut < 1000:
                    cut = min(3900, len(rest))
                await bot.send_message(chat_id, rest[:cut])
                rest = rest[cut:].lstrip()



async def _broadcast_run(ids, text, blobs):
    sent = 0
    cap = ("📣 " + text)[:1024]
    for i in ids:
        try:
            if blobs:
                await _send_blobs(i, blobs, cap)
            else:
                await notify(i, "📣 " + text)
        except Exception as e:
            log.warning("broadcast to %s failed: %s", i, e)
        else:
            sent += 1
        await asyncio.sleep(0.06)  # лимиты Telegram: ~30 сообщений/с, идём с запасом
    log.info("Рассылка завершена: %s из %s", sent, len(ids))


@auth
async def api_broadcast(request, body, uid):
    if not is_senior(uid):
        return jerr("Рассылки - только старшим админам.", 403)
    text = (body.get("text") or "").strip()
    if not text:
        return jerr("Пустой текст рассылки.")
    blobs = _decode_photos(body.get("photos"))
    with db() as c:
        ids = [r["id"] for r in c.execute(
            "SELECT id FROM users WHERE agreed=1 AND verified='ok'").fetchall()]
    asyncio.get_event_loop().create_task(_broadcast_run(ids, text, blobs))
    out = boot_payload(uid)
    out["broadcast"] = len(ids)
    return web.json_response(out)


@auth
async def api_stats(request, body, uid):
    if not is_senior(uid):
        return jerr("Статистика - только старшим админам.", 403)
    fmt = (body.get("format") or "").strip()
    with db() as c:
        reqs = c.execute("SELECT * FROM requests WHERE status NOT IN ('canceled','rejected')").fetchall()
        b626s = c.execute("SELECT * FROM b626 WHERE status NOT IN ('canceled','rejected')").fetchall()
        allreq = c.execute("SELECT * FROM requests").fetchall()
    top, months, admins, users_top = {}, {}, {}, {}
    for r in reqs:
        for s, q in json.loads(r["items"]):
            top[s] = top.get(s, 0) + int(q)
        if r["dfrom_iso"]:
            m = r["dfrom_iso"][5:7] + "." + r["dfrom_iso"][:4]
            months[m] = months.get(m, 0) + 1
        u = get_user(r["user_id"])
        nm = (u["name"] or _disp_user(r["user_id"])) if u else "?"
        users_top[nm] = users_top.get(nm, 0) + 1
    months626 = {}
    for b in b626s:
        m = b["day"][5:7] + "." + b["day"][:4] if b["day"] else "?"
        months626[m] = months626.get(m, 0) + 1
    admin_stats = admin_activity(12)
    admins = {a["name"]: a["curated"] + a['approved'] + a["issued"] + a["returned"] + a["rejected"] + a["studio"] for a in admin_stats}

    # подписи "лучший по..." для статистики
    best_curator = max(admin_stats, key=lambda a: a["curated"]) if admin_stats else None
    best_issuer = max(admin_stats, key=lambda a: a["issued"]) if admin_stats else None
    best_returner = max(admin_stats, key=lambda a: a["returned"]) if admin_stats else None
    top_rejecters = [a for a in sorted(admin_stats, key=lambda a: -a["rejected"]) if a["rejected"] > 0][:5]

    srt = lambda d, n=10: sorted(d.items(), key=lambda x: -x[1])[:n]
    if fmt == "md":
        # markdown формат для красивого вывода в чат
        lines = [
            "# Статистика Оборудыша",
            "",
            f"**Всего:** {len(reqs)} заявок · {len(b626s)} броней 626",
            "",
            "## Топ оборудования",
        ]
        for item, cnt in srt(top, 12):
            lines.append(f"- {item}: {cnt} шт")
        lines.append("")
        lines.append("## Заявки по месяцам")
        for m, cnt in sorted(months.items()):
            lines.append(f"- {m}: {cnt}")
        lines.append("")
        lines.append("## 626 по месяцам")
        for m, cnt in sorted(months626.items()):
            lines.append(f"- {m}: {cnt}")
        lines.append("")
        lines.append("## Активность админов")
        lines.append("| Админ | Курир. | Согласовал | Выдал | Принял | Откл. |")
        lines.append("|-------|-------|------------|-------|-------|------|")
        for a in admin_stats:
            lines.append(f"| {a['name']} | {a['curated']} | {a['approved']} | {a['issued']} | {a['returned']} | {a['rejected']} |")
        lines.append("")
        # подписи лучших
        if best_curator:
            lines.append(f"• Лучший по курированию: {best_curator['name']} ({best_curator['curated']} заявок)")
        if best_issuer:
            lines.append(f"• Лучший по выдачам: {best_issuer['name']} ({best_issuer['issued']} выдач)")
        if best_returner:
            lines.append(f"• Лучший по возвратам: {best_returner['name']} ({best_returner['returned']} возвратов)")
        if top_rejecters:
            lines.append("")
            lines.append("## Топ по отказам")
            for i, a in enumerate(top_rejecters, 1):
                lines.append(f"{i}. {a['name']} — {a['rejected']}")
        lines.append("")
        lines.append("## Топ пользователей")
        for u, cnt in srt(users_top):
            lines.append(f"- {u}: {cnt}")
        return web.json_response({"ok": True, "md": "\n".join(lines)})
    # вывод best_* в JSON для красивого UI
    best = {}
    if best_curator:
        best["curator"] = best_curator["name"]
    if best_issuer:
        best["issuer"] = best_issuer["name"]
    if best_returner:
        best["returner"] = best_returner["name"]

    return web.json_response({"ok": True, "stats": {
        "top": srt(top, 12), "months": sorted(months.items()), "months626": sorted(months626.items()),
        "admins": srt(admins), "adminStats": admin_stats, "users": srt(users_top),
        "totals": {"requests": len(reqs), "b626": len(b626s)},
        "best": best,
        "topRejecters": [{"name": a["name"], "rejected": a["rejected"]} for a in top_rejecters],
    }})


# ================= resync: пересверка людей =================
@auth
async def api_resync(request, body, uid):
    """Старший: пересверить всех верифицированных по справочникам MB/org + обновить роли/отделы."""
    if not is_senior(uid):
        return jerr("Только для старших админов.", 403)
    reloaded = 0
    pending = 0
    changed_roles = 0
    with db() as c:
        users = c.execute("SELECT * FROM users WHERE agreed=1").fetchall()
    for u in users:
        name = u["name"] or ""
        mb = "Media BMSTU" in json.loads(u["orgs"] or "[]")
        # пересверяем
        if mb:
            found = await mb_ok(name)
        else:
            found = org_ok(name)
        if not found:
            # пропал из списка -> pending
            with db() as c:
                c.execute("UPDATE users SET verified='pending' WHERE id=?", (u["id"],))
            pending += 1
            if ADMIN_CHAT_ID and bot is not None:
                try:
                    await bot.send_message(ADMIN_CHAT_ID,
                        f"⚠️ {_disp_user(u['id'])} пропал из списка верификации - статус 'pending'")
                except Exception:
                    pass
        elif DIRECTORY_FILE:
            # если есть справочник - проверяем/обновляем роль и отделы
            info = directory().get(u["username"] or "") if u["username"] else None
            if info:
                new_role = info.get("role") or ""
                new_deps = info.get("deps", [])
                updates = []
                if new_role and new_role != u["role"]:
                    updates.append(f"role='{new_role}'")
                    changed_roles += 1
                if mb and new_deps and json.loads(u["deps"] or "[]") != new_deps:
                    updates.append(f"deps='{json.dumps(new_deps, ensure_ascii=False)}'")
                if updates:
                    with db() as c:
                        c.execute(f"UPDATE users SET {', '.join(updates)} WHERE id=?", (u["id"],))
        reloaded += 1
    return web.json_response({"ok": True, "reloaded": reloaded, "pending": pending, "changed_roles": changed_roles})

def _get_notif(table, row):
    try:
        return json.loads(row["notif"] or "{}")
    except Exception:
        return {}


def _set_notif(table, rid, notif):
    with db() as c:
        c.execute(f"UPDATE {table} SET notif=? WHERE id=?", (json.dumps(notif), rid))


def _meta_get(k):
    with db() as c:
        r = c.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r["v"] if r else None


def _meta_set(k, v):
    with db() as c:
        c.execute("INSERT OR REPLACE INTO meta(k, v) VALUES(?,?)", (k, v))


async def monthly_digest() -> None:
    """Сводка в общий канал (1-го числа в 12:00): итоги прошлого месяца."""
    if bot is None or not ADMIN_CHAT_ID:
        return
    now = datetime.now(MSK)
    # Получаем предыдущий месяц
    first_day = now.replace(day=1)
    prev_month_date = first_day - timedelta(days=1)
    prev_month = prev_month_date.strftime("%m.%Y")
    prev_iso = prev_month_date.strftime("%Y-%m")

    with db() as c:
        reqs_month = c.execute("SELECT COUNT(*) n FROM requests WHERE status NOT IN ('canceled','rejected') AND dfrom_iso LIKE ?", (prev_iso + '%',)).fetchone()["n"]
        b626_month = c.execute("SELECT COUNT(*) n FROM b626 WHERE status NOT IN ('canceled','rejected') AND day LIKE ?", (prev_iso + '%',)).fetchone()["n"]
        # топ оборудования за месяц
        top_items = c.execute("SELECT items FROM requests WHERE status NOT IN ('canceled','rejected') AND dfrom_iso LIKE ?", (prev_iso + '%',)).fetchall()

    top_counts = {}
    for r in top_items:
        for s, q in json.loads(r["items"]):
            top_counts[s] = top_counts.get(s, 0) + int(q)
    top_sorted = sorted(top_counts.items(), key=lambda x: -x[1])[:5]

    text = f"📈 ИТОГИ МЕСЯЦА {prev_month}\n• Заявки: {reqs_month}\n• Брони 626: {b626_month}"
    if top_sorted:
        text += "\n• Топ оборудования:\n" + "\n".join(f"  · {item}: {cnt} шт" for item, cnt in top_sorted)
    try:
        await send_rich_markdown(ADMIN_CHAT_ID, [text])
    except Exception as e:
        log.warning("monthly digest failed: %s", e)


def digest_request_line(row, users, direction, day, hm):
    owner = _disp_user_from(users, row['user_id'])
    curator = md_escape(_disp_user_from(users, row['curator'])) if row['curator'] else '**БЕЗ КУРАТОРА**'
    state = {'new':'не согласована','curator':'не согласована','approved':'согласована',
             'issued':'выдана','ret':'фото сданы, ждёт приёма'}[row['status']]
    if row['review_pending']:
        state += ', состав требует повторного согласования'
    items = ', '.join(f'{md_escape(short)} × {qty}' for short, qty in json.loads(row['items'] or '[]'))
    return f"**{direction} · {day} {hm} · ID {row['id']}**\n{md_escape(owner)} · {md_escape(row['event'])}\nКуратор: {curator} · {state}\n{items}"


async def daily_digest(award_score: bool = False, period='evening') -> None:
    """Утром — сегодня; вечером — завтра и невыданное. Без автоотмен."""
    if bot is None or not ADMIN_CHAT_ID:
        return
    now = datetime.now(MSK)
    today = now.strftime('%Y-%m-%d')
    target = (now + timedelta(days=period != 'morning')).strftime('%Y-%m-%d')
    with db() as c:
        requests = c.execute("SELECT * FROM requests WHERE status IN ('new','curator','approved','issued','ret') ORDER BY dfrom_iso,tfrom,id").fetchall()
        rooms = c.execute("SELECT * FROM b626 WHERE status IN ('new','approved','ret') ORDER BY day,slot,id").fetchall()
        users = {r['id']:r for r in c.execute('SELECT id,name,username FROM users')}
        actions = c.execute("SELECT admin_id,kind,action,COUNT(*) n FROM actions WHERE ts LIKE ?||'%' GROUP BY admin_id,kind,action",(today,)).fetchall()
    sections = [f"# {'Утренняя' if period == 'morning' else 'Вечерняя'} сводка Оборудыша\n" + now.strftime('%d.%m.%Y, %H:%M') + ' · Москва']
    events = []
    for r in requests:
        if r['dfrom_iso'] == target and r['status'] in ('new','curator','approved'):
            events.append((r['tfrom'],r['id'],digest_request_line(r,users,'Выдача',target,r['tfrom'])))
        if r['dto_iso'] == target:
            events.append((r['tto'],r['id'],digest_request_line(r,users,'Возврат',target,r['tto'])))
    label = 'сегодня' if period == 'morning' else 'завтра'
    sections.append(f"## Выдачи и возвраты на {label} · {target}\n" + ('\n\n'.join(e[2] for e in sorted(events)) or 'Выдач и возвратов нет.'))
    room_lines = []
    for b in rooms:
        if b['day'] != target:
            continue
        curator = md_escape(_disp_user_from(users,b['curator'])) if b['curator'] else '**БЕЗ КУРАТОРА**'
        room_lines.append(f"**626 №{b['id']} · {md_escape(b['slot'])}** · {md_escape(_disp_user_from(users,b['user_id']))}\n{md_escape(b['goal'])}\nКуратор: {curator} · {ST_LABEL.get(b['status'],b['status'])}")
    sections.append(f'## 626 на {label}\n' + ('\n\n'.join(room_lines) or 'Броней нет.'))
    if period != 'morning':
        missed = [digest_request_line(r,users,'Не выдано',r['dfrom_iso'],r['tfrom']) for r in requests
                  if r['status'] in ('new','curator','approved') and parse_dt(r['dfrom_iso'],r['tfrom']) and parse_dt(r['dfrom_iso'],r['tfrom']) <= now]
        sections.append('## Не выданы к назначенному времени\n' + ('\n\n'.join(missed) or 'Таких заявок нет.'))
    attention = [digest_request_line(r,users,'Заявка',r['dfrom_iso'],r['tfrom']) for r in requests
                 if not r['curator'] or r['status'] in ('new','curator') or r['review_pending']]
    for b in rooms:
        if b['status'] == 'new' or not b['curator']:
            curator = md_escape(_disp_user_from(users,b['curator'])) if b['curator'] else '**БЕЗ КУРАТОРА**'
            attention.append(f"**626 №{b['id']} · {b['day']} {md_escape(b['slot'])}**\nКуратор: {curator} · {ST_LABEL.get(b['status'],b['status'])}")
    sections.append('## Без согласования или куратора\n' + ('\n\n'.join(attention) or 'Таких заявок нет.'))
    totals = {}
    for row in actions:
        stats = totals.setdefault(row["admin_id"], {"k": 0, "s": 0, "v": 0, "p": 0, "o": 0, "a": 0})
        key = ({"curator": "k", "approved": "s", "issue": "v", "return_closed": "p", "rejected": "o"}.get(row["action"])
               if row["kind"] == "requests" else ("a" if row["kind"] == "b626" else None))
        if row['kind']=='b626' and row['action']=='approved':
            key='s'
        if key:
            stats[key] += row["n"]
    admin_text = "_\u0414\u0435\u0439\u0441\u0442\u0432\u0438\u0439 \u0441\u0435\u0433\u043e\u0434\u043d\u044f \u043d\u0435 \u0431\u044b\u043b\u043e_\n"
    if totals:
        best_id, best = max(totals.items(), key=lambda item: (sum(item[1].values()), -item[0]))
        name = _disp_user_from(users, best_id)
        admin_text = (f"*{md_escape(name)}*\n"
                      f"\u041a\u0443\u0440\u0438\u0440\u043e\u0432\u0430\u043b: {best['k']} \u00b7 \u0412\u044b\u0434\u0430\u043b: {best['v']} \u00b7 "
                      f"Согласовал: {best['s']} · "
                      f"\u041f\u0440\u0438\u043d\u044f\u043b: {best['p']} \u00b7 \u041e\u0442\u043a\u0430\u0437\u0430\u043b: {best['o']} \u00b7 626: {best['a']}\n")
        if award_score and period != 'morning':
            enqueue_score(f"daily_admin:{today}", best_id, "daily_admin", today,
                          SCORE_DAILY_ADMIN, f"Админ дня {today}")

    if period != 'morning':
        sections.append('## Админ дня\n' + admin_text)
    await send_rich_markdown(ADMIN_CHAT_ID,sections)


def weekly_backup() -> None:
    """Consistent SQLite snapshot; keep the last three local copies."""
    try:
        folder = BASE / "backup" / "auto"
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / (datetime.now(MSK).strftime("%Y-%m-%d") + ".db")
        temp = target.with_suffix(".tmp")
        source = db()
        destination = sqlite3.connect(temp)
        try:
            source.backup(destination)
        finally:
            destination.close()
            source.close()
        temp.replace(target)
        for old in sorted(folder.glob("*.db"))[:-3]: old.unlink()
        log.info("SQLite backup created")
    except Exception as e:
        log.warning("backup failed: %s", e)

@dp.callback_query(F.data.startswith("offer:"))
async def answer_admin_offer(callback):
    # Старые кнопки уже доставленных опросов не запускают рассылки заново.
    await callback.answer('Опросы отключены. Управляйте заявкой в Оборудыше.', show_alert=True)


async def run_checks() -> None:
    now = datetime.now(MSK)
    ts = time.time()
    with db() as c:
        rows = c.execute("SELECT * FROM requests WHERE status IN ('new','curator','approved','issued')").fetchall()
    for r in rows:
        rid = r["id"]
        notif = _get_notif("requests", r)
        start_at = parse_dt(r["dfrom_iso"], r["tfrom"])
        deadline = parse_dt(r["dto_iso"], r["tto"])
        changed = False

        if r["status"] == "issued" and deadline:
            left = (deadline - now).total_seconds()
            if 3600 < left <= 86400 and not notif.get("user_return_24"):
                await notify(r["user_id"], f"📦 Завтра срок возврата по заявке ID {rid} ({r['dto']}).",
                             reply_markup=request_button(rid))
                notif["user_return_24"] = 1; changed = True
            if 0 < left <= 3600 and not notif.get("pre"):
                await notify(r["user_id"], f"⏰ Через час - срок сдачи по заявке ID {rid} ({r['dto']}). Не опаздывайте!",
                             reply_markup=request_button(rid))
                notif["pre"] = 1; changed = True
            elif request_grace_expired(now, deadline) and ts - notif.get("over", 0) > 7200:  # после запаса: раз в 2 часа
                await notify(r["user_id"], f"❗ Просрочка сдачи по заявке ID {rid} (срок был {r['dto']}). "
                                           f"Шестичасовой запас истёк — верните оборудование как можно скорее.",
                             reply_markup=request_button(rid))
                notif["over"] = ts; changed = True

        if r["status"] == "approved" and start_at:
            left = (start_at - now).total_seconds()
            if 3600 < left <= 86400 and not notif.get("user_issue_24"):
                await notify(r["user_id"], f"📦 Завтра получение по заявке ID {rid} ({r['dfrom']}). Проверьте время.",
                             reply_markup=request_button(rid))
                notif["user_issue_24"] = 1; changed = True
            if 0 < left <= 3600 and not notif.get("user_issue_1"):
                await notify(r["user_id"], f"⏰ Через час получение по заявке ID {rid} ({r['dfrom']}).",
                             reply_markup=request_button(rid))
                notif["user_issue_1"] = 1; changed = True

        if r["curator"] and r["status"] == "approved" and start_at:
            left = (start_at - now).total_seconds()
            if 3600 < left <= 86400 and not notif.get("cur_issue_24"):
                await notify(r["curator"], f"📦 Завтра выдача по заявке ID {rid} ({r['dfrom']}). Проверьте состав и время.",
                             reply_markup=request_button(rid, admin=True))
                notif["cur_issue_24"] = 1; changed = True
            if 0 < left <= 3600 and not notif.get("cur_issue_1"):
                await notify(r["curator"], f"⏰ Через час выдача по заявке ID {rid} ({r['dfrom']}).",
                             reply_markup=request_button(rid, admin=True))
                notif["cur_issue_1"] = 1; changed = True

        if r["curator"] and r["status"] == "issued" and deadline:
            left = (deadline - now).total_seconds()
            if 3600 < left <= 86400 and not notif.get("cur_return_24"):
                await notify(r["curator"], f"📦 Завтра возврат по заявке ID {rid} ({r['dto']}).",
                             reply_markup=request_button(rid, admin=True))
                notif["cur_return_24"] = 1; changed = True
            if 0 < left <= 3600 and not notif.get("cur_return_1"):
                await notify(r["curator"], f"⏰ Через час возврат по заявке ID {rid} ({r['dto']}).",
                             reply_markup=request_button(rid, admin=True))
                notif["cur_return_1"] = 1; changed = True

        if changed:
            _set_notif("requests", rid, notif)

    with db() as c:
        rows = c.execute("SELECT * FROM b626 WHERE status='approved'").fetchall()
    for b in rows:
        notif = _get_notif("b626", b)
        bounds = _slot_bounds(b["slot"])
        start = parse_dt(b["day"], bounds[0] if bounds else "00:00")
        end = parse_dt(b["day"], bounds[1] if bounds else "23:59")
        changed = False
        if start and end and start <= now < end and not notif.get("start_wish"):
            await notify(b["user_id"], tx.studio_626_start_message(b["id"]))
            notif["start_wish"] = 1; changed = True
        if end and now > end and not notif.get("handover_user"):
            await notify(b["user_id"], f"🏛 Бронь 626 №{b['id']} закончилась — не забудьте сдать аудиторию "
                                       f"(фото в приложении).")
            notif["handover_user"] = 1; changed = True
        if end and now > end and b["curator"] and not notif.get("handover_curator"):
            await notify(b["curator"], f"🏛 Бронь 626 №{b['id']} закончилась ({b['day']} {b['slot']}). "
                                       "Проверьте фото сдачи.")
            notif["handover_curator"] = 1; changed = True
        if changed:
            _set_notif("b626", b["id"], notif)

    # Повтор при сбое допустим только в час самой сводки, без позднего догоняния.
    today = now.strftime('%Y-%m-%d')
    if bot is not None and ADMIN_CHAT_ID:
        period = 'morning' if now.hour == 8 else ('evening' if now.hour == 22 else None)
        if period:
            key = 'digest_morning_date' if period == 'morning' else 'digest_date'
            if _meta_get(key) != today:
                await daily_digest(award_score=period == 'evening', period=period)
                _meta_set(key, today)
    last_bk = _meta_get("backup_date")
    stale_bk = True
    if last_bk:
        try:
            stale_bk = (datetime.strptime(today, "%Y-%m-%d") - datetime.strptime(last_bk, "%Y-%m-%d")).days >= 7
        except ValueError:
            stale_bk = True
    if stale_bk:
        _meta_set("backup_date", today)
        weekly_backup()

    # месячная сводка в 1-го числа в 12:00
    if now.day == 1 and now.hour >= 12 and _meta_get("monthly_digest") != today:
        _meta_set("monthly_digest", today)
        await monthly_digest()

    # авто-снятие истёкших блокировок: пользователи и категории
    with db() as c:
        for row in c.execute("SELECT id, block_until FROM users WHERE verified='blocked' AND block_until<>''").fetchall():
            if _block_expired(row["block_until"]):
                c.execute("UPDATE users SET verified='ok', block_reason='', block_until='' WHERE id=?", (row["id"],))
        for row in c.execute("SELECT cat, until FROM cat_blocks WHERE until<>''").fetchall():
            if _cat_until_passed(row["until"]):
                c.execute("DELETE FROM cat_blocks WHERE cat=?", (row["cat"],))


def _seconds_to_next_check(now=None) -> float:
    """Секунды до ближайшей московской границы :00/:05/:10…"""
    current = now or datetime.now(MSK)
    passed = (current.minute % 5) * 60 + current.second + current.microsecond / 1000000.0
    return max(0.05, 300.0 - passed)


async def scheduler_loop() -> None:
    while True:
        before = db_revision()
        try:
            await run_checks()
        except Exception as e:
            log.warning("scheduler: %s", e)
        if db_revision() != before:
            await sse_broadcast()
        await asyncio.sleep(_seconds_to_next_check())


@auth
async def api_media_trip(request, body, uid):
    return await MEDIA_TRIP.handle(body, uid)


async def api_dev_tick(request: web.Request):
    """Ручной прогон планировщика - только в DEV-режиме, для тестов."""
    if not DEV_USER_ID:
        raise web.HTTPNotFound()
    await run_checks()
    await MEDIA_TRIP.tick()
    return web.json_response({"ok": True})


# ================= Статика =================

async def serve_static(request: web.Request):
    rel = request.match_info.get("path") or "index.html"
    file = (WEBAPP_DIR / rel).resolve()

    try:
        file.relative_to(WEBAPP_DIR)
    except ValueError:
        raise web.HTTPNotFound()

    if not file.is_file():
        raise web.HTTPNotFound()

    if ADMIN_ONLY_MODE and file == WEBAPP_DIR / "index.html":
        html = file.read_text(encoding="utf-8").replace('data-admin-only="0"', 'data-admin-only="1"', 1)
        return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-store"})
    resp = web.FileResponse(file)
    if file.suffix == ".html":
        resp.headers["Cache-Control"] = "no-cache"  # чтобы правки долетали без очистки кэша
    elif file.suffix in (".css", ".js", ".woff2", ".png", ".jpg", ".jpeg", ".svg") and request.query_string:
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif file.suffix in (".css", ".js", ".woff2", ".png", ".jpg", ".jpeg", ".svg"):
        resp.headers["Cache-Control"] = "public, max-age=3600"
    return resp


# ================= Бот =================



def read_legacy_recipients() -> list[dict]:
    """Read recipients without changing either database."""
    if not LEGACY_DB_PATH.is_file():
        raise RuntimeError(f"Старая база не найдена: {LEGACY_DB_PATH}")
    source = sqlite3.connect(
        "file:%s?mode=ro" % LEGACY_DB_PATH.resolve(), uri=True
    )
    source.row_factory = sqlite3.Row
    try:
        columns = {
            row["name"] for row in source.execute("PRAGMA table_info(users)")
        }
        required = {"user_id", "username", "full_name"}
        if not required.issubset(columns):
            raise RuntimeError("В старой базе таблица users имеет другой формат")
        rows = source.execute(
            "SELECT user_id, username, full_name FROM users "
            "WHERE user_id IS NOT NULL ORDER BY user_id"
        ).fetchall()
    finally:
        source.close()
    return [
        {
            "user_id": int(row["user_id"]),
            "username": str(row["username"] or "").lstrip("@"),
            "name": str(row["full_name"] or "").strip(),
        }
        for row in rows
    ]


async def send_legacy_invites() -> dict:
    """Send directly from the old read-only DB without touching the new DB."""
    if bot is None:
        raise RuntimeError("Telegram-бот не запущен")
    rows = read_legacy_recipients()
    sent = 0
    failed = 0
    for row in rows:
        try:
            await bot.send_message(row["user_id"], tx.LEGACY_MIGRATION_MESSAGE)
        except Exception as exc:
            failed += 1
            log.warning(
                "legacy invite to %s failed: %s", row["user_id"], exc
            )
        else:
            sent += 1
        await asyncio.sleep(0.06)
    return {"source": len(rows), "sent": sent, "failed": failed}


@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
    if ADMIN_ONLY_MODE and not is_admin(message.from_user.id):
        await message.answer(ADMIN_ONLY_MESSAGE, reply_markup=ReplyKeyboardRemove())
        return
    welcome = (
        "Привет! Это «Оборудыш» — бронирование съёмочного оборудования "
        "и студии 626 Media BMSTU.\n\n"
        "Всё происходит в приложении — открывай:"
    )
    if ADMIN_ONLY_MODE:
        welcome = "Откройте «Оборудыш», чтобы работать с текущими заявками."
    start_message = await message.answer(
        "Открываю обновлённый Оборудыш…",
        reply_markup=ReplyKeyboardRemove(),
    )
    try:
        await start_message.edit_text(welcome, reply_markup=app_button())
    except Exception:
        try:
            await start_message.delete()
        except Exception:
            pass
        await message.answer(welcome, reply_markup=app_button())


@dp.message(Command("chatid"))
async def cmd_chatid(message: Message) -> None:
    """Прислать id чата - чтобы вписать ADMIN_CHAT_ID в .env."""
    await message.answer(f"chat_id этого чата: <code>{message.chat.id}</code>", parse_mode="HTML")


# Скрытые служебные команды для старших админов (не в меню бота - только знающий напишет руками).
@dp.message(Command("digest"))
async def cmd_digest(message: Message) -> None:
    if not is_senior(message.from_user.id):
        return
    await daily_digest()
    await message.answer("Сводка отправлена в канал.")


@dp.message(Command("scorestatus"))
async def cmd_scorestatus(message: Message) -> None:
    if not is_senior(message.from_user.id):
        return
    status = score_status()
    state = "включена" if status["googleEnabled"] else "выключена"
    await message.answer(
        f"Google Sheets: {state}\nОжидают отправки: {status['pending']}\n"
        f"С ошибкой: {status['failed']}\nОтправлено: {status['sent']}"
    )


@dp.message(Command("scoresync"))
async def cmd_scoresync(message: Message) -> None:
    if not is_senior(message.from_user.id):
        return
    try:
        result = await sync_scores(force=True)
    except Exception as exc:
        await message.answer(str(exc))
        return
    await message.answer(f"Отправлено: {result['sent']}; ошибок: {result.get('failed', 0)}.")


@dp.message(Command("backup"))
async def cmd_backup(message: Message) -> None:
    if not is_senior(message.from_user.id):
        return
    weekly_backup()
    await message.answer("Бэкап базы сделан.")


@dp.message(Command("checks"))
async def cmd_checks(message: Message) -> None:
    if not is_senior(message.from_user.id):
        return
    await run_checks()
    await message.answer("Плановые проверки прогнаны.")


@dp.message(Command("offerstatus"))
async def cmd_offerstatus(message: Message) -> None:
    if is_senior(message.from_user.id):
        await message.answer('Опросы администраторов отключены. Выдачи, возвраты и заявки без куратора — в сводках в 08:00 и 22:00 по Москве.')


@dp.message(Command('membersync'))
async def cmd_membersync(message: Message) -> None:
    if not is_senior(message.from_user.id) or message.chat.type != 'private':
        return
    args = (message.text or '').split()[1:]
    if args not in ([], ['apply']):
        await message.answer('Проверить: /membersync\nПрименить: /membersync apply', parse_mode=None)
        return
    try:
        async with ACTION_LOCK:
            # Fetch outside the lock's synchronous transaction; no stale cached directory is applied.
            report = await asyncio.to_thread(sync_registered_members, args == ['apply'])
    except Exception:
        log.exception('Member directory synchronization failed')
        await message.answer('Не удалось получить свежий список «люди». Пользователи не изменены. Проверьте доступ бота к таблице.', parse_mode=None)
        return
    if args == ['apply']:
        await sse_broadcast()
    lines = ['Сверка с листом «люди»' + (' — применена.' if args else ' — предварительный просмотр.'),
             f"Проверено: {report['checked']}. Найдено: {report['matched']}. Изменений: {len(report['changed'])}.",
             f"Заблокированные пропущены: {report['blocked']}.",
             'Обновляются роль, отделы, организации и ФИО. Заявки и статусы проверки сохраняются.']
    lines.extend(report['changed'])
    for key, label in [('missing', 'Не найдены'), ('ambiguous', 'Неоднозначные совпадения')]:
        if report[key]:
            lines.append(label + ' (без изменений): ' + ', '.join(map(str, report[key])))
    lines.append('Новые участники добавляются при запуске бота и регистрации по свежему листу «люди».')
    if not args:
        lines.append('Применить изменения: /membersync apply')
    for chunk in _rich_chunks(lines, limit=3900):
        await message.answer(chunk, parse_mode=None)



def _parse_id_arg(message: Message):
    parts = (message.text or "").split()
    if len(parts) < 2:
        return None
    try:
        return int(parts[1])
    except ValueError:
        return None


@dp.message(Command("addadmin"))
async def cmd_addadmin(message: Message) -> None:
    if not is_senior(message.from_user.id):
        return
    target = _parse_id_arg(message)
    if target is None:
        await message.answer("Использование: /addadmin <id>")
        return
    with db() as c:
        c.execute("INSERT OR IGNORE INTO extra_admins(user_id, added_by, added_ts) VALUES(?,?,?)",
                  (target, message.from_user.id, datetime.now(MSK).strftime("%Y-%m-%d %H:%M:%S")))
    EXTRA_ADMIN_IDS.add(target)
    await message.answer(f"{target} теперь админ.")


@dp.message(Command("deladmin"))
async def cmd_deladmin(message: Message) -> None:
    if not is_senior(message.from_user.id):
        return
    target = _parse_id_arg(message)
    if target is None:
        await message.answer("Использование: /deladmin <id>")
        return
    with db() as c:
        c.execute("DELETE FROM extra_admins WHERE user_id=?", (target,))
    EXTRA_ADMIN_IDS.discard(target)
    await message.answer(f"{target} больше не админ.")


@dp.message(Command("admins"))
async def cmd_admins(message: Message) -> None:
    if not is_senior(message.from_user.id):
        return

    admin_ids = sorted(SENIOR_ADMIN_IDS | ADMIN_IDS | EXTRA_ADMIN_IDS)
    if not admin_ids:
        await message.answer("Администраторы не настроены.")
        return

    placeholders = ",".join("?" for _ in admin_ids)
    with db() as c:
        saved_users = {
            row["id"]: row
            for row in c.execute(
                f"SELECT id, name, username FROM users WHERE id IN ({placeholders})",
                admin_ids,
            )
        }

    lines = [f"Все администраторы — {len(admin_ids)}:"]
    for uid in admin_ids:
        saved = saved_users.get(uid)
        username = (saved["username"] if saved else "") or ""
        short_name = ""
        if bot:
            try:
                chat = await bot.get_chat(uid)
                username = chat.username or username
                short_name = chat.first_name or ""
            except Exception:
                pass
        if not short_name and saved:
            short_name = saved["name"] or ""

        sources = []
        if uid in SENIOR_ADMIN_IDS:
            sources.append("старший из .env")
        if uid in ADMIN_IDS:
            sources.append("админ из .env")
        if uid in EXTRA_ADMIN_IDS:
            sources.append("добавлен через /addadmin")

        tg_name = f"@{username}" if username else "без @username"
        if short_name:
            tg_name += f" ({short_name})"
        lines.append(f"\n{tg_name}\nID: {uid}\n{', '.join(sources)}")

    await message.answer("\n".join(lines))


@dp.message(Command("migrateold_preview"))
async def cmd_migrateold_preview(message: Message) -> None:
    if not is_senior(message.from_user.id):
        return
    try:
        recipients = read_legacy_recipients()
    except Exception as exc:
        await message.answer(f"Не удалось прочитать старую базу: {exc}")
        return
    lines = [
        "Получатели миграционной рассылки",
        "Всего: %s" % len(recipients),
        "",
    ]
    for index, recipient in enumerate(recipients, start=1):
        username = (
            "@" + recipient["username"] if recipient["username"] else "без username"
        )
        name = recipient["name"] or "без ФИО"
        lines.append(
            f"{index}. {name} — {username} — ID {recipient['user_id']}"
        )
    document = "\n".join(lines)
    await message.answer_document(
        BufferedInputFile(
            document.encode("utf-8"),
            "legacy-migration-recipients.txt",
        ),
        caption=(
            f"Проверка завершена: рассылка пойдёт {len(recipients)} людям. "
            "Ничего не импортировано и не отправлено."
        ),
    )


@dp.message(Command("migrateold"))
async def cmd_migrateold(message: Message) -> None:
    if not is_senior(message.from_user.id):
        return
    if not LEGACY_MIGRATION_PASSWORD:
        await message.answer(
            "Сначала задайте LEGACY_MIGRATION_PASSWORD в bot/.env и перезапустите бота."
        )
        return
    LEGACY_MIGRATION_WAITING.add(message.from_user.id)
    await message.answer(
        "Введите пароль миграции отдельным сообщением. Сообщение с паролем "
        "будет удалено после проверки."
    )


@dp.message(F.chat.type == "private")
async def any_private(message: Message) -> None:
    user_id = message.from_user.id
    if user_id in LEGACY_MIGRATION_WAITING:
        LEGACY_MIGRATION_WAITING.discard(user_id)
        password = message.text or ""
        try:
            await message.delete()
        except Exception:
            pass
        if not hmac.compare_digest(password, LEGACY_MIGRATION_PASSWORD):
            await message.answer("Неверный пароль. Миграция не запущена.")
            return
        await message.answer(
            "Пароль принят. Начинаю рассылку напрямую по старой базе."
        )
        try:
            result = await send_legacy_invites()
        except Exception as exc:
            await message.answer(f"Миграция остановлена: {exc}")
            return
        await message.answer(
            "Готово. Адресатов в старой базе: {source}; "
            "отправлено: {sent}; ошибок: {failed}. "
            "Новая база не изменялась.".format(**result)
        )
        return
    # переслали пост из канала - подсказываем его id для ADMIN_CHAT_ID
    fo = getattr(message, "forward_origin", None)
    fchat = getattr(fo, "chat", None) if fo else None
    if fchat is not None:
        await message.answer(f"id этого канала/чата: <code>{fchat.id}</code>\n"
                             f"Впишите его в ADMIN_CHAT_ID в .env и перезапустите бота.", parse_mode="HTML")
        return
    if ADMIN_ONLY_MODE and not is_admin(user_id):
        await message.answer(ADMIN_ONLY_MESSAGE)
        return
    await message.answer("Я только открываю приложение и присылаю уведомления. Всё остальное - внутри:",
                         reply_markup=app_button())


# ================= main =================

async def main() -> None:
    global bot, BOT_USERNAME, EXTRA_ADMIN_IDS
    dev_mode = bool(DEV_USER_ID) and not BOT_TOKEN
    if not BOT_TOKEN and not dev_mode:
        raise SystemExit("BOT_TOKEN не задан. Скопируйте .env.example в .env и впишите токен ТЕСТОВОГО бота.")
    if not dev_mode and not WEBAPP_URL.startswith("https://"):
        raise SystemExit(f"WEBAPP_URL должен быть https-адресом. Сейчас: {WEBAPP_URL or '<пусто>'}")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    init_db()
    _migrate()
    load_catalog()
    sync_equipment_units()
    with db() as c:
        EXTRA_ADMIN_IDS = {r["user_id"] for r in c.execute("SELECT user_id FROM extra_admins")}
    for bad in [x for x in (ADMIN_IDS | SENIOR_ADMIN_IDS) if x < 0]:
        log.warning("В ADMIN_IDS/SENIOR_ADMIN_IDS попал id чата (%s) - там должны быть ЛИЧНЫЕ id людей, "
                    "иначе уведомления о верификации и т.п. полетят в общий чат.", bad)

    # base64-фото в JSON: поднимаем лимит тела запроса (дефолт aiohttp - 1 МБ)
    app = web.Application(client_max_size=32 * 1024 * 1024)
    app.router.add_post("/api/me", api_me)
    app.router.add_post("/api/media-trip", api_media_trip)
    app.router.add_post('/api/booking/request-time',api_time_change)
    app.router.add_post('/api/booking/time',api_booking_time)
    app.router.add_post("/api/revision", api_revision)
    app.router.add_post("/api/register", api_register)
    app.router.add_post("/api/agree", api_agree)
    app.router.add_post("/api/member/lookup", api_member_lookup)
    app.router.add_post("/api/request/create", api_req_create)
    app.router.add_post("/api/request/update", api_req_update)
    app.router.add_post("/api/request/action", api_req_action)
    app.router.add_post("/api/availability", api_availability)
    app.router.add_post("/api/equipment/unit", api_equipment_unit)
    app.router.add_post("/api/equipment/unit/update", api_equipment_unit_update)
    app.router.add_post("/api/inventory/start", api_inventory_start)
    app.router.add_post("/api/inventory/claim", api_inventory_claim)
    app.router.add_post("/api/inventory/item", api_inventory_item)
    app.router.add_post("/api/inventory/storage/add", api_inventory_storage_add)
    app.router.add_post("/api/inventory/finish", api_inventory_finish)
    app.router.add_post("/api/626/create", api_626_create)
    app.router.add_post("/api/626/action", api_626_action)
    app.router.add_post("/api/chat", api_chat)
    app.router.add_post("/api/read", api_read)
    app.router.add_post("/api/appeal", api_appeal)
    app.router.add_post('/api/appeal/action',api_appeal_action)
    app.router.add_post('/api/preferences',api_preferences)
    app.router.add_post("/api/verify", api_verify)
    app.router.add_post("/api/user/role", api_user_role)
    app.router.add_post("/api/user/delete", api_user_delete)
    app.router.add_post("/api/category/block", api_category_block)
    app.router.add_post("/api/equip/add", api_equip_add)
    app.router.add_post("/api/equip/del", api_equip_del)
    app.router.add_post("/api/equip/remove", api_equip_remove)
    app.router.add_post("/api/equip/restore", api_equip_restore)
    app.router.add_post("/api/favset/add", api_favset_add)
    app.router.add_post("/api/favset/del", api_favset_del)
    app.router.add_post("/api/broadcast", api_broadcast)
    app.router.add_post("/api/stats", api_stats)
    app.router.add_post("/api/resync", api_resync)
    app.router.add_post("/api/dev/tick", api_dev_tick)
    app.router.add_get("/api/events", api_events)
    app.router.add_get("/{path:.*}", serve_static)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("Статика+API: http://localhost:%s -> %s", PORT, WEBAPP_DIR)

    sched = asyncio.get_event_loop().create_task(scheduler_loop())
    trip_sched = asyncio.get_event_loop().create_task(MEDIA_TRIP.loop())
    scores = asyncio.get_event_loop().create_task(score_worker())

    if dev_mode:
        log.warning("DEV-режим: бот не запущен (нет BOT_TOKEN), все запросы = пользователь %s. "
                    "Только для локальных тестов!", DEV_USER_ID)
        try:
            await asyncio.Event().wait()
        finally:
            sched.cancel()
            trip_sched.cancel()
            scores.cancel()
            await runner.cleanup()
        return

    bot = Bot(BOT_TOKEN)
    me = await bot.get_me()
    BOT_USERNAME = me.username
    await bot.set_chat_menu_button(
        menu_button=MenuButtonWebApp(text=tx.MENU_BUTTON_TEXT, web_app=WebAppInfo(url=WEBAPP_URL))
    )
    if not ADMIN_CHAT_ID:
        log.warning("ADMIN_CHAT_ID не задан - карточки заявок в админ-канал не пойдут. "
                    "Создайте канал, добавьте бота админом, перешлите пост из канала боту в личку - он скажет id.")
    if not (ADMIN_IDS or SENIOR_ADMIN_IDS):
        log.warning("ADMIN_IDS / SENIOR_ADMIN_IDS пусты - панели админа в приложении никому не видны.")

    try:
        await dp.start_polling(bot)
    finally:
        sched.cancel()
        trip_sched.cancel()
        scores.cancel()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())

