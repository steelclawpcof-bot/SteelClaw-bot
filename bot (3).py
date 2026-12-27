import asyncio
import json
import logging
import os
import re
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

import httpx  # входит в зависимости python-telegram-bot

from telegram import (
    Update, ReplyKeyboardMarkup, ReplyKeyboardRemove,
    InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
)
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler,
    CallbackContext, filters, ConversationHandler, ApplicationHandlerStop
)

# SteelClaw Bot 2.0 + CRM (Supabase)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# ── Конфиг ───────────────────────────────────────────────────────────────────
# Токен бота — лучше задавать через переменную окружения на Render:
#   Settings → Environment → TOKEN = <твой токен>
TOKEN = os.environ.get("TOKEN", "8324042816:AAEnarWjmNVOLU7mkdOUyw7YknCWc5pKRiM")

# URL твоего сервиса на Render, например: https://steelclaw-bot.onrender.com
# Задай через переменную окружения WEBHOOK_URL на Render.
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "")

# Порт, который слушает веб-сервер (Render передаёт его сам через PORT)
PORT = int(os.environ.get("PORT", 8443))

# ── Состояния диалогов ────────────────────────────────────────────────────────
(
    RATING_BUILD_QUALITY, RATING_MANAGER, RATING_PRICE_QUALITY,
    INPUT_PRICE, RATING_OVERALL, PHOTO_UPLOAD, TEXT_REVIEW,
    CONFIRMATION, HELP_DESCRIBE_PROBLEM, HELP_SEND_PHOTO,
    HELP_CONFIRMATION, PHONE_REQUEST,
    # Новые состояния для заявки "под ключ"
    ORDER_PURPOSE, ORDER_BUDGET, ORDER_PRIORITIES, ORDER_CITY, ORDER_CONFIRM
) = range(17)
ORDER_CERT_ASK, ORDER_CERT_INPUT = 17, 18   # сертификат в заявке

ADMIN_CHANNEL_ID = -5029667814       # канал для заявок помощи
ORDERS_CHANNEL_ID = -5029667814      # ← замени на ID канала для заявок "под ключ"

REVIEWS_CHANNEL = "@Steelclawreviews"
TG_CHANNEL_URL  = "https://t.me/steelclawOF"
MANAGER_USERNAME = "@SteelClawmanager"

# ── Пути к файлам ─────────────────────────────────────────────────────────────
def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).parent

USERS_FILE = _base_dir() / "users.json"

# ── Работа с пользователями (кеш в памяти) ───────────────────────────────────
_users_cache: dict | None = None

def _load_users() -> dict:
    global _users_cache
    if _users_cache is not None:
        return _users_cache
    if USERS_FILE.exists():
        try:
            with open(USERS_FILE, "r", encoding="utf-8") as f:
                _users_cache = json.load(f)
                return _users_cache
        except Exception:
            pass
    _users_cache = {}
    return _users_cache

def _save_users(data: dict) -> None:
    global _users_cache
    _users_cache = data
    with open(USERS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def save_user(user_id: int, username: str, phone: str | None = None) -> None:
    data = _load_users()
    key  = str(user_id)
    now  = datetime.now().isoformat()
    if key in data:
        data[key]["username"]    = username
        data[key]["last_active"] = now
        if phone:
            data[key]["phone"] = phone
    else:
        data[key] = {
            "user_id": user_id, "username": username,
            "first_seen": now,  "last_active": now,
            "language": None,   "phone": phone,
            "reviews_count": 0, "help_requests_count": 0,
            "orders_count": 0,
        }
    _save_users(data)

def _update_user_field(user_id: int, **fields) -> None:
    data = _load_users()
    key  = str(user_id)
    if key in data:
        data[key].update(fields)
        data[key]["last_active"] = datetime.now().isoformat()
        _save_users(data)

def get_user_phone(user_id: int) -> str | None:
    return _load_users().get(str(user_id), {}).get("phone")

def get_user_lang(user_id: int) -> str | None:
    return _load_users().get(str(user_id), {}).get("language")


# ══════════════════════════════════════════════════════════════════════════════
#  СВЯЗЬ С CRM (Supabase)
#  На Render задайте переменные окружения (Environment):
#    SUPABASE_URL          = https://cnchyyhaqhrpmkyfswmx.supabase.co
#    SUPABASE_SERVICE_KEY  = sb_secret_...   (Secret key проекта, НЕ Publishable)
#    CRM_APP_LINK          = https://steelclawcrms.netlify.app   (необязательно)
#  Любая ошибка здесь только пишется в лог и не ломает бота.
# ══════════════════════════════════════════════════════════════════════════════
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_KEY", "").strip()
CRM_APP_LINK = os.environ.get("CRM_APP_LINK", "").strip()
BOT_VERSION  = "render-crm 3.0"
PENDING_FILE = _base_dir() / "crm_pending.json"
BASE_LEAD_FIELDS = ("contact", "username", "purpose", "budget", "priorities", "city", "certificate")

_crm = {"started": datetime.now(timezone.utc).isoformat(), "last_error": "", "last_error_at": None,
        "leads_sent": 0, "settings": {}, "restored": False, "memq": []}

def crm_enabled() -> bool:
    return bool(SUPABASE_URL and SUPABASE_KEY)

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

def _crm_error(msg: str) -> None:
    _crm["last_error"] = str(msg)[:300]
    _crm["last_error_at"] = _now_iso()
    logger.error("CRM: %s", msg)

def _crm_headers(prefer: str = "") -> dict:
    h = {"apikey": SUPABASE_KEY, "Content-Type": "application/json"}
    if SUPABASE_KEY.startswith("eyJ"):          # старый service_role (JWT)
        h["Authorization"] = f"Bearer {SUPABASE_KEY}"
    if prefer:
        h["Prefer"] = prefer
    return h

async def _req(method: str, path: str, body=None, params=None, prefer: str = "", timeout: float = 12.0):
    """(status, data); status 0 — нет связи."""
    try:
        async with httpx.AsyncClient(timeout=timeout) as c:
            r = await c.request(method, f"{SUPABASE_URL}/rest/v1/{path}", headers=_crm_headers(prefer), json=body, params=params)
        try:
            data = r.json() if r.text else None
        except ValueError:
            data = r.text
        return r.status_code, data
    except Exception as e:  # noqa: BLE001
        return 0, str(e)

def _explain(status: int, data) -> str:
    body = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    hints = {0: "нет связи с Supabase (проверьте SUPABASE_URL)",
             401: "ключ отклонён — в SUPABASE_SERVICE_KEY нужен Secret key ЭТОГО проекта (sb_secret_...), не Publishable",
             403: "нет прав — используйте Secret key; выполните SQL (steelclaw_setup.sql)",
             404: "адрес или таблица не найдены — SUPABASE_URL без /rest/v1 на конце, и SQL должен быть выполнен"}
    return f"{status}: {hints.get(status, 'ошибка запроса')} | {body[:200]}"

# ---- заявки + очередь повторов ----
def _queue_load() -> list:
    items = list(_crm["memq"])
    try:
        if PENDING_FILE.exists():
            items = json.loads(PENDING_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        pass
    return items

def _queue_save(items: list) -> None:
    _crm["memq"] = list(items)
    try:
        PENDING_FILE.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        logger.warning("CRM: очередь только в памяти (%s)", e)

async def _send_lead(fields: dict) -> bool:
    st, data = await _req("POST", "leads", body=fields, prefer="return=minimal")
    if st in (400, 404) and re.search(r"column|PGRST204|schema cache", str(data), re.I):
        base = {k: v for k, v in fields.items() if k in BASE_LEAD_FIELDS}
        st, data = await _req("POST", "leads", body=base, prefer="return=minimal")
    if st and st < 300:
        _crm["leads_sent"] += 1
        return True
    _crm_error("заявка не отправлена — " + _explain(st, data))
    return False

async def push_lead(**fields) -> None:
    try:
        if not crm_enabled():
            logger.warning("CRM: SUPABASE_URL / SUPABASE_SERVICE_KEY не заданы — заявка НЕ отправлена в CRM: %s", fields)
            return
        if await _send_lead(fields):
            logger.info("CRM: заявка отправлена (%s)", fields.get("contact"))
            return
        items = _queue_load(); items.append({"fields": fields, "at": _now_iso()}); _queue_save(items)
        logger.warning("CRM: заявка в очереди, будет отправлена повторно")
    except Exception as e:  # noqa: BLE001
        _crm_error(f"push_lead: {e}")

async def _flush_pending() -> None:
    items = _queue_load()
    if not items:
        return
    left = []
    for i, it in enumerate(items):
        if await _send_lead(it["fields"]):
            continue
        left = items[i:]; break
    _queue_save(left)
    if len(left) != len(items):
        logger.info("CRM: из очереди отправлено %d, осталось %d", len(items) - len(left), len(left))

# ---- сертификаты ----
def _clean_code(code: str) -> str:
    return re.sub(r"[^A-Za-z0-9\-]", "", code or "").upper()

async def check_certificate(code: str) -> dict:
    """status: ok | not_found | inactive | expired | used_up | unchecked"""
    code = _clean_code(code)
    if not code:
        return {"status": "not_found", "cert": None}
    if not crm_enabled():
        return {"status": "unchecked", "cert": None}
    st, data = await _req("GET", "certificates", params={"code": f"ilike.{code}", "select": "*", "limit": "1"})
    if st != 200 or not isinstance(data, list):
        return {"status": "unchecked", "cert": None}
    if not data:
        return {"status": "not_found", "cert": None}
    c = data[0]
    if not c.get("active", True):
        return {"status": "inactive", "cert": c}
    exp = c.get("expires_at")
    if exp:
        try:
            if date.today() > date.fromisoformat(str(exp)[:10]):
                return {"status": "expired", "cert": c}
        except ValueError:
            pass
    mx = int(c.get("max_uses") or 0)
    if mx > 0 and int(c.get("used_count") or 0) >= mx:
        return {"status": "used_up", "cert": c}
    return {"status": "ok", "cert": c}

def describe_certificate(c: dict) -> str:
    v = c.get("value") or 0
    v = int(v) if float(v).is_integer() else v
    return f"-{v}%" if c.get("kind") == "percent" else f"-{v} грн"

async def redeem_certificate(code: str, tg_id=None, username: str = "") -> dict:
    for _ in range(4):
        res = await check_certificate(code)
        if res["status"] != "ok":
            return res
        c = res["cert"]; n = int(c.get("used_count") or 0)
        st, data = await _req("PATCH", "certificates", params={"id": f"eq.{c['id']}", "used_count": f"eq.{n}"},
                              body={"used_count": n + 1}, prefer="return=representation")
        if st < 300 and isinstance(data, list) and data:
            await _req("POST", "certificate_uses", body={"certificate_id": c["id"], "code": c["code"],
                       "tg_id": tg_id, "username": username or ""}, prefer="return=minimal")
            return {"status": "ok", "cert": data[0]}
        if st == 0 or st >= 400:
            return {"status": "unchecked", "cert": c}
    return {"status": "unchecked", "cert": None}

# ---- настройки бота из CRM ----
def accepting_orders() -> bool:
    return str(_crm["settings"].get("accepting_orders", "1")) != "0"

def closed_message(lang: str) -> str:
    msg = (_crm["settings"].get("closed_message_ua" if lang == "ua" else "closed_message_ru") or "").strip()
    if msg:
        return msg
    return ("⏸ Прийом заявок тимчасово призупинено. Спробуйте пізніше." if lang == "ua"
            else "⏸ Приём заявок временно приостановлен. Попробуйте позже.")

async def _poll_settings() -> None:
    st, data = await _req("GET", "bot_settings", params={"select": "key,value"})
    if st == 200 and isinstance(data, list):
        _crm["settings"] = {r["key"]: r.get("value") for r in data}

# ---- бан / роли (хранятся в users.json, а главное — в Supabase) ----
def is_banned(uid: int) -> bool:
    return bool(_load_users().get(str(uid), {}).get("banned"))

def _set_banned(uid: int, value: bool) -> None:
    if str(uid) not in _load_users():
        save_user(uid, "")
    _update_user_field(uid, banned=value)

# ---- восстановление пользователей из Supabase (диск Render не постоянный) ----
async def _restore_from_crm() -> bool:
    st, data = await _req("GET", "bot_users", params={"select": "*", "limit": "5000"})
    if st != 200 or not isinstance(data, list):
        logger.warning("CRM: не удалось восстановить пользователей — %s", _explain(st, data))
        return False
    users = _load_users(); added = 0; now = datetime.now().isoformat()
    for r in data:
        key = str(r["tg_id"])
        if key not in users:
            users[key] = {"user_id": r["tg_id"], "username": r.get("username") or "", "first_seen": now, "last_active": now,
                          "language": r.get("lang") or None, "phone": r.get("phone") or None, "reviews_count": 0,
                          "help_requests_count": 0, "orders_count": r.get("orders_count") or 0,
                          "role": r.get("role") or "user", "banned": bool(r.get("banned"))}
            added += 1
        else:
            if r.get("banned"): users[key]["banned"] = True
            users[key].setdefault("role", r.get("role") or "user")
    if added or data:
        _save_users(users)
    logger.info("CRM: восстановлено пользователей из базы: %d (всего в базе %d)", added, len(data))
    return True

async def _sync_users() -> None:
    rows = []
    for key, u in _load_users().items():
        try:
            tg_id = int(key)
        except ValueError:
            continue
        rows.append({"tg_id": tg_id, "username": str(u.get("username") or "").lstrip("@")[:64],
                     "first_name": str(u.get("first_name") or "")[:64], "phone": str(u.get("phone") or "")[:32],
                     "role": str(u.get("role") or "user"), "banned": bool(u.get("banned")),
                     "orders_count": int(u.get("orders_count") or 0), "lang": str(u.get("language") or ""),
                     "updated_at": _now_iso()})
    for i in range(0, len(rows), 200):
        st, data = await _req("POST", "bot_users", params={"on_conflict": "tg_id"}, body=rows[i:i + 200],
                              prefer="resolution=merge-duplicates,return=minimal")
        if st == 0 or st >= 300:
            logger.warning("CRM: синхронизация пользователей: %s", _explain(st, data)); return

async def _poll_commands(app) -> None:
    st, data = await _req("GET", "bot_commands", params={"status": "eq.new", "order": "id.asc", "limit": "20", "select": "*"})
    if st != 200 or not isinstance(data, list) or not data:
        return
    for cmd in data:
        ok, text = False, ""
        try:
            uid, act = int(cmd["tg_id"]), cmd["action"]
            if act in ("ban", "unban"):
                _set_banned(uid, act == "ban"); ok = True
                text = f"пользователь {uid} {'заблокирован' if act == 'ban' else 'разблокирован'}"
                try:
                    await app.bot.send_message(uid, "🚫 Ваш акаунт заблоковано адміністратором.\n🚫 Ваш аккаунт заблокирован администратором." if act == "ban"
                                               else "✅ Ваш акаунт розблоковано.\n✅ Ваш аккаунт разблокирован.")
                except Exception:  # noqa: BLE001
                    pass
            elif act == "set_role":
                role = str(cmd.get("value") or "")
                if role not in ("user", "vip", "buyer", "admin"):
                    text = f"недопустимая роль: {role}"
                else:
                    if str(uid) not in _load_users(): save_user(uid, "")
                    _update_user_field(uid, role=role); ok = True; text = f"роль изменена: {role}"
            else:
                text = f"неизвестная команда: {act}"
        except Exception as e:  # noqa: BLE001
            text = f"ошибка: {e}"
        await _req("PATCH", "bot_commands", params={"id": f"eq.{cmd['id']}"},
                   body={"status": "done" if ok else "error", "result": text[:300], "done_at": _now_iso()}, prefer="return=minimal")
        logger.info("CRM: команда %s для %s -> %s", cmd.get("action"), cmd.get("tg_id"), "ok" if ok else text)
    await _sync_users()

async def _heartbeat() -> None:
    row = {"id": 1, "last_seen": _now_iso(), "started_at": _crm["started"], "version": BOT_VERSION,
           "pending": len(_queue_load()), "leads_sent": _crm["leads_sent"],
           "last_error": _crm["last_error"], "last_error_at": _crm["last_error_at"]}
    st, data = await _req("POST", "bot_status", params={"on_conflict": "id"}, body=row,
                          prefer="resolution=merge-duplicates,return=minimal")
    if st == 0 or st >= 300:
        logger.warning("CRM: heartbeat не записан — %s", _explain(st, data))

async def _self_test() -> bool:
    kind = ("Secret key (sb_secret_)" if SUPABASE_KEY.startswith("sb_secret_") else "service_role JWT" if SUPABASE_KEY.startswith("eyJ")
            else "Publishable key — ЭТО НЕВЕРНЫЙ КЛЮЧ" if SUPABASE_KEY.startswith("sb_publishable_") else "неизвестный формат")
    print(f"[CRM] url={SUPABASE_URL}  key={kind} ({len(SUPABASE_KEY)} симв.)", flush=True)
    st, data = await _req("GET", "leads", params={"select": "id", "limit": "1"})
    if st == 200:
        print("[CRM] ✅ подключение к базе работает, заявки будут отправляться в CRM", flush=True)
        return True
    msg = _explain(st, data)
    print(f"[CRM] ❌ подключение НЕ работает — {msg}", flush=True)
    _crm_error("самопроверка: " + msg)
    return False

async def crm_background(app) -> None:
    if not crm_enabled():
        print("[CRM] ⚠ SUPABASE_URL / SUPABASE_SERVICE_KEY не заданы в Environment — связь с CRM выключена", flush=True)
        return
    await _self_test()
    last = {"hb": 0.0, "flush": 0.0, "users": 0.0, "settings": 0.0, "restore": 0.0}
    while True:
        try:
            now = time.time()
            if not _crm["restored"] and now - last["restore"] >= 30:
                _crm["restored"] = await _restore_from_crm(); last["restore"] = now
            if now - last["settings"] >= 20:
                await _poll_settings(); last["settings"] = now
            await _poll_commands(app)
            if now - last["flush"] >= 60:
                await _flush_pending(); last["flush"] = now
            if _crm["restored"] and now - last["users"] >= 300:
                await _sync_users(); last["users"] = now
            if now - last["hb"] >= 45:
                await _heartbeat(); last["hb"] = now
        except Exception as e:  # noqa: BLE001
            logger.exception("CRM: ошибка фоновой задачи: %s", e)
        await asyncio.sleep(8)

async def crm_post_init(app) -> None:
    app.bot_data["crm_task"] = asyncio.get_running_loop().create_task(crm_background(app))

async def ban_gate(update: Update, context: CallbackContext):
    """Заблокированные в CRM пользователи не могут пользоваться ботом."""
    u = update.effective_user
    if u and is_banned(u.id):
        if update.message:
            try:
                await update.message.reply_text("🚫 Ви заблоковані.\n🚫 Вы заблокированы.")
            except Exception:  # noqa: BLE001
                pass
        raise ApplicationHandlerStop

# ── Локализация ───────────────────────────────────────────────────────────────
T = {
    # общие
    "back":      {"ua": "⬅ Назад",        "ru": "⬅ Назад"},
    "cancel_ok": {"ua": "❌ Скасовано.",   "ru": "❌ Отменено."},
    "main_menu": {"ua": "📍 Головне меню:","ru": "📍 Главное меню:"},
    "error_send":{"ua": "❌ Помилка при відправці. Спробуйте пізніше.",
                  "ru": "❌ Ошибка при отправке. Попробуйте позже."},
    # меню
    "menu_kb":   {"ua": [["🖥 Збірка ПК", "📢 Наш Telegram канал", "⭐ Відгуки"]],
                  "ru": [["🖥 Сборка ПК",  "📢 Наш Telegram канал", "⭐ Отзывы"]]},
    "pc_menu":   {"ua": "🖥 Меню збірки ПК:", "ru": "🖥 Меню сборки ПК:"},
    "pc_kb":     {"ua": [["🔧 Зібрати під ключ", "ℹ Допомога"], ["⬅ Назад"]],
                  "ru": [["🔧 Собрать под ключ", "ℹ Помощь"],  ["⬅ Назад"]]},
    # отзывы
    "reviews_menu": {"ua": "⭐ Меню відгуків:",  "ru": "⭐ Меню отзывов:"},
    "reviews_kb":   {"ua": [["👀 Подивитись відгуки", "✍ Залишити відгук"], ["⬅ Назад"]],
                     "ru": [["👀 Посмотреть отзывы",  "✍ Оставить отзыв"],  ["⬅ Назад"]]},
    "reviews_btn":  {"ua": "Відкрити 🔗", "ru": "Открыть 🔗"},
    "reviews_lbl":  {"ua": "📥 Відгуки:", "ru": "📥 Отзывы:"},
    # телефон
    "phone_text":   {"ua": "📱 Будь ласка, поділіться номером телефону для кращого обслуговування:",
                     "ru": "📱 Пожалуйста, поделитесь номером телефона для лучшего обслуживания:"},
    "phone_btn":    {"ua": "📱 Надіслати номер телефону", "ru": "📱 Отправить номер телефона"},
    "skip_btn":     {"ua": "⏩ Пропустити", "ru": "⏩ Пропустить"},
    "phone_saved":  {"ua": "✅ Дякуємо! Ваш номер телефону збережено: {phone}",
                     "ru": "✅ Спасибо! Ваш номер телефона сохранен: {phone}"},
    "phone_skip":   {"ua": "ℹ Ви можете додати номер телефону пізніше через команду /phone",
                     "ru": "ℹ Вы можете добавить номер телефона позже через команду /phone"},
    "phone_short":  {"ua": "❌ Номер телефону занадто короткий. Спробуйте ще раз.",
                     "ru": "❌ Номер телефона слишком короткий. Попробуйте еще раз."},
    "phone_invalid":{"ua": "❌ Будь ласка, введіть номер телефону.",
                     "ru": "❌ Пожалуйста, введите номер телефона."},
    # заявка "под ключ"
    "order_purpose_q": {
        "ua": "🖥 *Для яких цілей потрібен ПК?*\nНапишіть своїми словами (ігри, робота, відео-монтаж, стрімінг тощо):",
        "ru": "🖥 *Для каких целей нужен ПК?*\nНапишите своими словами (игры, работа, видео-монтаж, стриминг и т.д.):",
    },
    "order_budget_q": {
        "ua": "💰 *Який у вас бюджет?*\nВведіть суму в гривнях (наприклад: 30000):",
        "ru": "💰 *Какой у вас бюджет?*\nВведите сумму в гривнях (например: 30000):",
    },
    "order_budget_err": {
        "ua": "❌ Будь ласка, введіть суму цифрами (наприклад: 30000):",
        "ru": "❌ Пожалуйста, введите сумму цифрами (например: 30000):",
    },
    "order_priorities_q": {
        "ua": "⚡ *Що для вас найважливіше у збірці?*\nНапишіть своїми словами (продуктивність, тиша, компактність, зовнішній вигляд тощо):",
        "ru": "⚡ *Что для вас наиболее важно в сборке?*\nНапишите своими словами (производительность, тишина, компактность, внешний вид и т.д.):",
    },
    "order_city_q": {
        "ua": "📍 *Ваше місто?*\nВведіть назву міста:",
        "ru": "📍 *Ваш город?*\nВведите название города:",
    },
    "order_preview": {
        "ua": (
            "📋 *Попередній перегляд заявки:*\n\n"
            "🎯 Цілі: {purpose}\n"
            "💰 Бюджет: {budget} грн\n"
            "⚡ Пріоритети: {priorities}\n"
            "📍 Місто: {city}\n"
            "👤 Користувач: @{username}\n"
            "📱 Телефон: {phone}"
        ),
        "ru": (
            "📋 *Предпросмотр заявки:*\n\n"
            "🎯 Цели: {purpose}\n"
            "💰 Бюджет: {budget} грн\n"
            "⚡ Приоритеты: {priorities}\n"
            "📍 Город: {city}\n"
            "👤 Пользователь: @{username}\n"
            "📱 Телефон: {phone}"
        ),
    },
    "order_confirm_q": {
        "ua": "Надіслати заявку менеджеру?",
        "ru": "Отправить заявку менеджеру?",
    },
    "order_confirm_kb": {
        "ua": [["✅ Надіслати заявку", "❌ Скасувати"]],
        "ru": [["✅ Отправить заявку", "❌ Отменить"]],
    },
    "order_sent": {
        "ua": (
            "✅ Заявку надіслано! Менеджер {manager} зв'яжеться з вами найближчим часом.\n\n"
            "Ми також можемо зв'язатись за вашим номером телефону, якщо він вказаний."
        ),
        "ru": (
            "✅ Заявка отправлена! Менеджер {manager} свяжется с вами в ближайшее время.\n\n"
            "Мы также можем связаться по вашему номеру телефона, если он указан."
        ),
    },
    "order_cancelled": {"ua": "❌ Заявку скасовано.", "ru": "❌ Заявка отменена."},
    # канал — текст заявки
    "cert_q":        {"ua": "🎟 У вас є сертифікат?", "ru": "🎟 У вас есть сертификат?"},
    "cert_input_q":  {"ua": "Введіть код сертифіката:", "ru": "Введите код сертификата:"},
    "cert_accepted": {"ua": "✅ Сертифікат прийнято.", "ru": "✅ Сертификат принят."},
    "order_channel_msg": {
        "ua": (
            "🔔 *НОВА ЗАЯВКА «ПІД КЛЮЧ»*\n\n"
            "👤 Користувач: @{username}\n"
            "📱 Телефон: {phone}\n"
            "🆔 ID: {user_id}\n\n"
            "🎯 Цілі: {purpose}\n"
            "💰 Бюджет: {budget} грн\n"
            "⚡ Пріоритети: {priorities}\n"
            "📍 Місто: {city}"
        ),
        "ru": (
            "🔔 *НОВАЯ ЗАЯВКА «ПОД КЛЮЧ»*\n\n"
            "👤 Пользователь: @{username}\n"
            "📱 Телефон: {phone}\n"
            "🆔 ID: {user_id}\n\n"
            "🎯 Цели: {purpose}\n"
            "💰 Бюджет: {budget} грн\n"
            "⚡ Приоритеты: {priorities}\n"
            "📍 Город: {city}"
        ),
    },
}

def t(key: str, lang: str, **kw) -> str:
    """Получить локализованную строку."""
    val = T[key][lang if lang in ("ua", "ru") else "ru"]
    return val.format(**kw) if kw else val

def kb(key: str, lang: str) -> ReplyKeyboardMarkup:
    """Построить ReplyKeyboardMarkup из T[key][lang]."""
    return ReplyKeyboardMarkup(T[key][lang], resize_keyboard=True)

# ── Вспомогательные функции ───────────────────────────────────────────────────
def stars_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup([["1 ⭐", "2 ⭐", "3 ⭐", "4 ⭐", "5 ⭐"]], resize_keyboard=True)

def back_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup([["⬅ Назад"]], resize_keyboard=True)

def get_lang(context: CallbackContext) -> str:
    return context.user_data.get("lang", "ru")

# ── /start и выбор языка ──────────────────────────────────────────────────────
async def start(update: Update, context: CallbackContext):
    context.user_data.clear()
    uid  = update.effective_user.id
    name = update.effective_user.username or update.effective_user.first_name
    save_user(uid, name)
    await update.message.reply_text(
        "Оберіть мову / Выберите язык:",
        reply_markup=ReplyKeyboardMarkup(
            [["Українська 🇺🇦", "Русский 🇷🇺"]], resize_keyboard=True
        )
    )

async def handle_language(update: Update, context: CallbackContext):
    text = update.message.text
    uid  = update.effective_user.id
    lang = "ua" if text == "Українська 🇺🇦" else "ru"
    context.user_data["lang"] = lang
    _update_user_field(uid, language=lang)
    label = "🇺🇦 Українська" if lang == "ua" else "🇷🇺 Русский"
    await update.message.reply_text(
        f"{'Мову встановлено' if lang == 'ua' else 'Язык установлен'}: {label}",
        reply_markup=ReplyKeyboardRemove()
    )
    return await request_phone(update, context)

# ── Телефон ───────────────────────────────────────────────────────────────────
async def request_phone(update: Update, context: CallbackContext):
    lang = get_lang(context)
    uid  = update.effective_user.id
    if get_user_phone(uid):
        await menu(update, context)
        return ConversationHandler.END
    raw_kb = [
        [{"text": t("phone_btn", lang), "request_contact": True}],
        [t("skip_btn", lang)]
    ]
    await update.message.reply_text(
        t("phone_text", lang),
        reply_markup=ReplyKeyboardMarkup(raw_kb, resize_keyboard=True, one_time_keyboard=True)
    )
    return PHONE_REQUEST

async def handle_phone(update: Update, context: CallbackContext):
    lang  = get_lang(context)
    uid   = update.effective_user.id
    uname = update.effective_user.username or update.effective_user.first_name

    if update.message.contact:
        phone = update.message.contact.phone_number
        save_user(uid, uname, phone)
        msg = t("phone_saved", lang, phone=phone)

    elif update.message.text in [t("skip_btn", "ua"), t("skip_btn", "ru")]:
        save_user(uid, uname)
        msg = t("phone_skip", lang)

    else:
        digits = "".join(filter(str.isdigit, update.message.text))
        if len(digits) >= 10:
            save_user(uid, uname, digits)
            msg = t("phone_saved", lang, phone=digits)
        elif digits:
            await update.message.reply_text(t("phone_short", lang))
            return PHONE_REQUEST
        else:
            await update.message.reply_text(t("phone_invalid", lang))
            return PHONE_REQUEST

    await update.message.reply_text(msg, reply_markup=ReplyKeyboardRemove())
    await menu(update, context)
    return ConversationHandler.END

async def phone_command(update: Update, context: CallbackContext):
    uid = update.effective_user.id
    data = _load_users()
    if str(uid) not in data:
        return await start(update, context)
    context.user_data["lang"] = get_user_lang(uid) or "ua"
    return await request_phone(update, context)

# ── Меню ──────────────────────────────────────────────────────────────────────
async def menu(update: Update, context: CallbackContext):
    lang = get_lang(context)
    if lang not in ("ua", "ru"):
        return await start(update, context)
    await update.message.reply_text(t("main_menu", lang), reply_markup=kb("menu_kb", lang))

async def menu_handler(update: Update, context: CallbackContext):
    if update.message.chat.id == ADMIN_CHANNEL_ID:
        return

    text = update.message.text
    lang = get_lang(context)

    if lang not in ("ua", "ru"):
        return await start(update, context)

    # ── ПК меню ──
    if text in ("🖥 Збірка ПК", "🖥 Сборка ПК"):
        await update.message.reply_text(t("pc_menu", lang), reply_markup=kb("pc_kb", lang))
        return

    # ── Telegram канал ──
    if text == "📢 Наш Telegram канал":
        btn = InlineKeyboardMarkup([[InlineKeyboardButton("Перейти 🔗", url=TG_CHANNEL_URL)]])
        await update.message.reply_text("Наш Telegram канал:", reply_markup=btn)
        return

    # ── Отзывы ──
    if text in ("⭐ Відгуки", "⭐ Отзывы"):
        return await reviews_menu(update, context)

    # ── Назад ──
    if text == "⬅ Назад":
        return await menu(update, context)

# ── Отзывы ───────────────────────────────────────────────────────────────────
async def reviews_menu(update: Update, context: CallbackContext):
    lang = get_lang(context)
    await update.message.reply_text(t("reviews_menu", lang), reply_markup=kb("reviews_kb", lang))

async def show_reviews(update: Update, context: CallbackContext):
    lang = get_lang(context)
    btn  = InlineKeyboardMarkup([[InlineKeyboardButton(t("reviews_btn", lang), url=f"https://t.me/Steelclawreviews")]])
    await update.message.reply_text(t("reviews_lbl", lang), reply_markup=btn)

# ── Отзыв: сбор данных ────────────────────────────────────────────────────────
async def start_review(update: Update, context: CallbackContext):
    uid   = update.effective_user.id
    uname = update.effective_user.username or update.effective_user.first_name
    save_user(uid, uname)
    context.user_data["review"] = {
        "build_quality": None, "manager": None, "price_quality": None,
        "price": None, "overall": None, "photos": [],
        "text": None, "username": uname, "user_id": uid,
        "language": get_lang(context)
    }
    return await _ask_rating(update, context, "1️⃣", "build_quality", RATING_BUILD_QUALITY)

def _rating_text(step: str, lang: str) -> str:
    labels = {
        "build_quality": ("Оцініть якість збірки (1-5):",       "Оцените качество сборки (1-5):"),
        "manager":       ("Оцініть роботу менеджера (1-5):",    "Оцените работу менеджера (1-5):"),
        "price_quality": ("Оцініть співвідношення ціна/якість (1-5):","Оцените соотношение цена/качество (1-5):"),
        "overall":       ("Загальна оцінка (1-5):",             "Суммарный балл (1-5):"),
    }
    nums = {"build_quality": "1️⃣", "manager": "2️⃣", "price_quality": "3️⃣", "overall": "5️⃣"}
    ua, ru = labels[step]
    return f"{nums[step]} {ua if lang == 'ua' else ru}"

async def _ask_rating(update, context, emoji, field, state):
    lang = get_lang(context)
    await update.message.reply_text(_rating_text(field, lang), reply_markup=stars_kb())
    return state

async def _handle_rating(update, context, field, next_fn):
    val = update.message.text[0]
    if val.isdigit() and 1 <= int(val) <= 5:
        context.user_data["review"][field] = val
        return await next_fn(update, context)
    return await _ask_rating(update, context, "", field,
                             {"build_quality": RATING_BUILD_QUALITY,
                              "manager": RATING_MANAGER,
                              "price_quality": RATING_PRICE_QUALITY,
                              "overall": RATING_OVERALL}[field])

async def handle_build_quality(u, c):    return await _handle_rating(u, c, "build_quality",    lambda u,c: _ask_rating(u,c,"","manager",RATING_MANAGER))
async def handle_manager_rating(u, c):  return await _handle_rating(u, c, "manager",           lambda u,c: _ask_rating(u,c,"","price_quality",RATING_PRICE_QUALITY))
async def handle_price_quality(u, c):   return await _handle_rating(u, c, "price_quality",     ask_price)
async def handle_overall_rating(u, c):  return await _handle_rating(u, c, "overall",           ask_photos)

async def ask_price(update: Update, context: CallbackContext):
    lang = get_lang(context)
    text = ("4️⃣ Введіть вартість збірки (у цифрах):\nНаприклад: 39000"
            if lang == "ua" else
            "4️⃣ Введите стоимость сборки (в цифрах):\nНапример: 39000")
    await update.message.reply_text(text, reply_markup=back_kb())
    return INPUT_PRICE

async def handle_price(update: Update, context: CallbackContext):
    text = update.message.text
    lang = get_lang(context)
    if text == "⬅ Назад":
        return await _ask_rating(update, context, "", "price_quality", RATING_PRICE_QUALITY)
    try:
        price = int("".join(filter(str.isdigit, text)))
        if price > 0:
            context.user_data["review"]["price"] = price
            return await _ask_rating(update, context, "", "overall", RATING_OVERALL)
    except Exception:
        pass
    err = "Будь ласка, введіть вартість цифрами:" if lang == "ua" else "Пожалуйста, введите стоимость цифрами:"
    await update.message.reply_text(err)
    return INPUT_PRICE

async def ask_photos(update: Update, context: CallbackContext):
    lang = get_lang(context)
    text = ("6️⃣ Надішліть фото (не більше 5).\nКоли закінчите — натисніть '✅ Готово'."
            if lang == "ua" else
            "6️⃣ Пришлите фотографии (не более 5).\nКогда закончите — нажмите '✅ Готово'.")
    await update.message.reply_text(text, reply_markup=ReplyKeyboardMarkup([["✅ Готово"]], resize_keyboard=True))
    return PHOTO_UPLOAD

async def handle_photos(update: Update, context: CallbackContext):
    lang  = get_lang(context)
    text  = update.message.text if update.message else ""
    if text == "✅ Готово":
        return await ask_text_review(update, context)
    if update.message.photo:
        photos = context.user_data["review"]["photos"]
        if len(photos) < 5:
            photos.append(update.message.photo[-1].file_id)
            count = len(photos)
            suffix = ("\nМожете надіслати ще фото або натиснути '✅ Готово'."
                      if lang == "ua" else
                      "\nМожете отправить ещё фото или нажать '✅ Готово'.")
            msg = f"✅ Фото {count}/5 {'збережено' if lang == 'ua' else 'сохранено'}."
            if count < 5:
                msg += suffix
        else:
            msg = ("🚫 Досягнуто максимум 5 фото. Натисніть '✅ Готово'."
                   if lang == "ua" else
                   "🚫 Достигнут максимум 5 фото. Нажмите '✅ Готово'.")
        await update.message.reply_text(msg)
    return PHOTO_UPLOAD

async def ask_text_review(update: Update, context: CallbackContext):
    lang = get_lang(context)
    text = "7️⃣ Додайте текстове пояснення до відгуку:" if lang == "ua" else "7️⃣ Добавьте текстовое описание к отзыву:"
    await update.message.reply_text(text, reply_markup=back_kb())
    return TEXT_REVIEW

async def handle_text_review(update: Update, context: CallbackContext):
    if update.message.text == "⬅ Назад":
        return await ask_photos(update, context)
    context.user_data["review"]["text"] = update.message.text
    return await confirm_review(update, context)

async def confirm_review(update: Update, context: CallbackContext):
    r    = context.user_data["review"]
    lang = r["language"]
    if lang == "ua":
        preview = (
            f"📋 Попередній перегляд вашого відгуку:\n\n"
            f"⭐️ Якість збірки: {r['build_quality']}/5\n"
            f"⭐️ Менеджер: {r['manager']}/5\n"
            f"⭐️ Ціна/якість: {r['price_quality']}/5\n"
            f"💵 Вартість: {r['price']} грн\n"
            f"📊 Загальна оцінка: {r['overall']}/5\n"
            f"📝 Відгук:\n\"{r['text']}\"\n\n"
            f"📸 Фото: {len(r['photos'])} шт.\n"
            f"👤 @{r['username']}"
        )
        confirm_kb = ReplyKeyboardMarkup([["✅ Надіслати відгук", "❌ Скасувати"]], resize_keyboard=True)
        question   = "Надіслати відгук?"
    else:
        preview = (
            f"📋 Предпросмотр вашего отзыва:\n\n"
            f"⭐️ Качество сборки: {r['build_quality']}/5\n"
            f"⭐️ Менеджер: {r['manager']}/5\n"
            f"⭐️ Цена/качество: {r['price_quality']}/5\n"
            f"💵 Стоимость: {r['price']} грн\n"
            f"📊 Суммарный балл: {r['overall']}/5\n"
            f"📝 Отзыв:\n\"{r['text']}\"\n\n"
            f"📸 Фото: {len(r['photos'])} шт.\n"
            f"👤 @{r['username']}"
        )
        confirm_kb = ReplyKeyboardMarkup([["✅ Отправить отзыв", "❌ Отменить"]], resize_keyboard=True)
        question   = "Отправить отзыв?"
    await update.message.reply_text(preview)
    await update.message.reply_text(question, reply_markup=confirm_kb)
    return CONFIRMATION

async def send_review_to_channel(context: CallbackContext, review: dict) -> bool:
    lang    = review["language"]
    caption = (
        f"⭐️ Якість збірки: {review['build_quality']}/5\n"
        f"⭐️ Менеджер: {review['manager']}/5\n"
        f"⭐️ Ціна/якість: {review['price_quality']}/5\n"
        f"💵 Вартість: {review['price']} грн\n"
        f"📊 Загальна оцінка: {review['overall']}/5\n\n"
        f"📝 Відгук:\n\"{review['text']}\"\n\n"
        f"Власник ПК: @{review['username']}"
    ) if lang == "ua" else (
        f"⭐️ Качество сборки: {review['build_quality']}/5\n"
        f"⭐️ Менеджер: {review['manager']}/5\n"
        f"⭐️ Цена/качество: {review['price_quality']}/5\n"
        f"💵 Стоимость: {review['price']} грн\n"
        f"📊 Суммарный балл: {review['overall']}/5\n\n"
        f"📝 Отзыв:\n\"{review['text']}\"\n\n"
        f"Владелец ПК: @{review['username']}"
    )
    try:
        photos = review.get("photos", [])
        if photos:
            media = [InputMediaPhoto(media=p, caption=caption if i == 0 else "")
                     for i, p in enumerate(photos)]
            await context.bot.send_media_group(chat_id=REVIEWS_CHANNEL, media=media)
        else:
            await context.bot.send_message(chat_id=REVIEWS_CHANNEL, text=caption)
        _update_user_field(review["user_id"],
                           reviews_count=_load_users().get(str(review["user_id"]), {}).get("reviews_count", 0) + 1)
        return True
    except Exception as e:
        logger.error("send_review_to_channel error: %s", e)
        return False

async def handle_confirmation(update: Update, context: CallbackContext):
    text = update.message.text
    lang = get_lang(context)
    if text in ("✅ Надіслати відгук", "✅ Отправить отзыв"):
        success = await send_review_to_channel(context, context.user_data.get("review", {}))
        if success:
            msg = ("✅ Ваш відгук успішно надіслано! Дякуємо!" if lang == "ua"
                   else "✅ Ваш отзыв успешно отправлен! Спасибо!")
        else:
            msg = t("error_send", lang)
        await update.message.reply_text(msg, reply_markup=ReplyKeyboardRemove())
    else:  # отмена
        await update.message.reply_text(
            "❌ Відгук скасовано." if lang == "ua" else "❌ Отзыв отменен.",
            reply_markup=ReplyKeyboardRemove()
        )
    context.user_data.pop("review", None)
    return await menu(update, context)

# ── Заявка «под ключ» ─────────────────────────────────────────────────────────
async def start_order(update: Update, context: CallbackContext):
    uid   = update.effective_user.id
    uname = update.effective_user.username or update.effective_user.first_name
    save_user(uid, uname)
    lang  = get_lang(context)
    if crm_enabled() and not accepting_orders():
        await update.message.reply_text(closed_message(lang))
        return ConversationHandler.END
    context.user_data["order"] = {
        "purpose": None, "budget": None, "priorities": None,
        "city": None, "username": uname, "user_id": uid, "language": lang,
        "tg_username": update.effective_user.username or "",
        "first_name": update.effective_user.first_name or "",
    }
    await update.message.reply_text(
        t("order_purpose_q", lang),
        reply_markup=back_kb(),
        parse_mode="Markdown"
    )
    return ORDER_PURPOSE

async def handle_order_purpose(update: Update, context: CallbackContext):
    lang = get_lang(context)
    if update.message.text == "⬅ Назад":
        context.user_data.pop("order", None)
        await update.message.reply_text(t("pc_menu", lang), reply_markup=kb("pc_kb", lang))
        return ConversationHandler.END
    context.user_data["order"]["purpose"] = update.message.text
    await update.message.reply_text(t("order_budget_q", lang), reply_markup=back_kb(), parse_mode="Markdown")
    return ORDER_BUDGET

async def handle_order_budget(update: Update, context: CallbackContext):
    lang = get_lang(context)
    text = update.message.text
    if text == "⬅ Назад":
        await update.message.reply_text(t("order_purpose_q", lang), reply_markup=back_kb(), parse_mode="Markdown")
        return ORDER_PURPOSE
    digits = "".join(filter(str.isdigit, text))
    if digits and int(digits) > 0:
        context.user_data["order"]["budget"] = int(digits)
        await update.message.reply_text(t("order_priorities_q", lang), reply_markup=back_kb(), parse_mode="Markdown")
        return ORDER_PRIORITIES
    await update.message.reply_text(t("order_budget_err", lang))
    return ORDER_BUDGET

async def handle_order_priorities(update: Update, context: CallbackContext):
    lang = get_lang(context)
    text = update.message.text
    if text == "⬅ Назад":
        await update.message.reply_text(t("order_budget_q", lang), reply_markup=back_kb(), parse_mode="Markdown")
        return ORDER_BUDGET
    context.user_data["order"]["priorities"] = text
    await update.message.reply_text(t("order_city_q", lang), reply_markup=back_kb(), parse_mode="Markdown")
    return ORDER_CITY

async def handle_order_city(update: Update, context: CallbackContext):
    lang = get_lang(context)
    text = update.message.text
    if text == "⬅ Назад":
        await update.message.reply_text(t("order_priorities_q", lang), reply_markup=back_kb(), parse_mode="Markdown")
        return ORDER_PRIORITIES

    context.user_data["order"]["city"] = text
    if crm_enabled():
        await update.message.reply_text(t("cert_q", lang), reply_markup=_yn_kb(lang))
        return ORDER_CERT_ASK
    return await _order_preview(update, context)

def _yn_kb(lang: str) -> ReplyKeyboardMarkup:
    yes, no = ("✅ Так", "❌ Ні") if lang == "ua" else ("✅ Да", "❌ Нет")
    return ReplyKeyboardMarkup([[yes, no], ["⬅ Назад"]], resize_keyboard=True)

async def handle_order_cert_ask(update: Update, context: CallbackContext):
    lang = get_lang(context)
    text = update.message.text
    o = context.user_data.get("order")
    if not o:
        return await menu(update, context)
    if text == "⬅ Назад":
        await update.message.reply_text(t("order_city_q", lang), reply_markup=back_kb(), parse_mode="Markdown")
        return ORDER_CITY
    if text in ("✅ Так", "✅ Да"):
        await update.message.reply_text(t("cert_input_q", lang), reply_markup=back_kb())
        return ORDER_CERT_INPUT
    if text in ("❌ Ні", "❌ Нет"):
        o["certificate"] = None; o.pop("certificate_code", None)
        return await _order_preview(update, context)
    await update.message.reply_text(t("cert_q", lang), reply_markup=_yn_kb(lang))
    return ORDER_CERT_ASK

async def handle_order_cert_input(update: Update, context: CallbackContext):
    lang = get_lang(context)
    text = (update.message.text or "").strip()
    o = context.user_data.get("order")
    if not o:
        return await menu(update, context)
    if text == "⬅ Назад":
        await update.message.reply_text(t("cert_q", lang), reply_markup=_yn_kb(lang))
        return ORDER_CERT_ASK
    res = await check_certificate(text)
    bad = {
        "not_found": ("❌ Сертифікат не знайдено. Перевірте код і спробуйте ще раз.", "❌ Сертификат не найден. Проверьте код и попробуйте ещё раз."),
        "inactive":  ("❌ Цей сертифікат вимкнено.", "❌ Этот сертификат отключён."),
        "expired":   ("❌ Термін дії сертифіката закінчився.", "❌ Срок действия сертификата истёк."),
        "used_up":   ("❌ Цей сертифікат уже використано.", "❌ Этот сертификат уже использован."),
    }
    if res["status"] in bad:
        await update.message.reply_text(bad[res["status"]][0 if lang == "ua" else 1])
        return ORDER_CERT_INPUT
    if res["status"] == "ok":
        info = describe_certificate(res["cert"])
        o["certificate_code"] = res["cert"]["code"]
        o["certificate"] = f"{res['cert']['code']} ({info})"
        await update.message.reply_text(t("cert_accepted", lang) + f"\n🎟 {info}")
    else:                                   # проверить не удалось — принимаем как есть
        o["certificate"] = text
        await update.message.reply_text(t("cert_accepted", lang))
    return await _order_preview(update, context)

async def _order_preview(update: Update, context: CallbackContext):
    lang = get_lang(context)
    o     = context.user_data["order"]
    phone = get_user_phone(o["user_id"]) or ("Не вказано" if lang == "ua" else "Не указан")

    # Экранируем спецсимволы для MarkdownV2
    def escape_md(text: str) -> str:
        if not text:
            return ""
        special_chars = r'_*[]()~`>#+-=|{}.!'
        for char in special_chars:
            text = text.replace(char, f'\\{char}')
        return text

    if lang == "ua":
        preview = (
            f"📋 Попередній перегляд заявки:\n\n"
            f"🎯 Цілі: {escape_md(o['purpose'])}\n"
            f"💰 Бюджет: {o['budget']} грн\n"
            f"⚡ Пріоритети: {escape_md(o['priorities'])}\n"
            f"📍 Місто: {escape_md(o['city'])}\n"
            f"👤 Користувач: @{escape_md(o['username'])}\n"
            f"📱 Телефон: {escape_md(phone)}"
        )
    else:
        preview = (
            f"📋 Предпросмотр заявки:\n\n"
            f"🎯 Цели: {escape_md(o['purpose'])}\n"
            f"💰 Бюджет: {o['budget']} грн\n"
            f"⚡ Приоритеты: {escape_md(o['priorities'])}\n"
            f"📍 Город: {escape_md(o['city'])}\n"
            f"👤 Пользователь: @{escape_md(o['username'])}\n"
            f"📱 Телефон: {escape_md(phone)}"
        )

    if o.get("certificate"):
        preview += ("\n🎟 Сертифікат: " if lang == "ua" else "\n🎟 Сертификат: ") + escape_md(o["certificate"])

    try:
        await update.message.reply_text(preview, parse_mode="MarkdownV2")
        await update.message.reply_text(
            t("order_confirm_q", lang),
            reply_markup=kb("order_confirm_kb", lang)
        )
    except Exception as e:
        logger.error("handle_order_city error: %s", e)
        # Если даже экранирование не помогло — отправляем без форматирования
        preview_plain = preview.replace('\\', '') if '\\' in preview else preview
        await update.message.reply_text(preview_plain)
        await update.message.reply_text(
            t("order_confirm_q", lang),
            reply_markup=kb("order_confirm_kb", lang)
        )

    return ORDER_CONFIRM

async def handle_order_confirm(update: Update, context: CallbackContext):
    text = update.message.text
    lang = get_lang(context)
    o    = context.user_data.get("order", {})
    if not o:   # бот перезапускался посреди заявки
        await update.message.reply_text(t("error_send", lang), reply_markup=ReplyKeyboardRemove())
        return await menu(update, context)

    if text in ("✅ Надіслати заявку", "✅ Отправить заявку"):
        phone = get_user_phone(o["user_id"]) or ("Не вказано" if lang == "ua" else "Не указан")
        cert_code = o.get("certificate_code")
        if cert_code:
            red = await redeem_certificate(cert_code, o["user_id"], o.get("tg_username") or "")
            if red["status"] not in ("ok", "unchecked"):
                o["certificate"] = f"⚠ {cert_code} — не удалось применить"
                await update.message.reply_text("⚠ Сертифікат уже недійсний, заявку надіслано без нього." if lang == "ua"
                                                else "⚠ Сертификат уже недействителен, заявка отправлена без него.")
        
        def escape_md(text: str) -> str:
            if not text:
                return ""
            special_chars = r'_*[]()~`>#+-=|{}.!'
            for char in special_chars:
                text = text.replace(char, f'\\{char}')
            return text
        
        msg = t("order_channel_msg", lang,
                username=escape_md(o["username"]), 
                phone=escape_md(phone), 
                user_id=o["user_id"],
                purpose=escape_md(o["purpose"]), 
                budget=o["budget"],
                priorities=escape_md(o["priorities"]), 
                city=escape_md(o["city"]))
        if o.get("certificate"):
            msg += ("\n🎟 Сертифікат: " if lang == "ua" else "\n🎟 Сертификат: ") + escape_md(o["certificate"])
        crm_kb = (InlineKeyboardMarkup([[InlineKeyboardButton("🖥 Открыть в CRM", url=CRM_APP_LINK)]])
                  if CRM_APP_LINK.startswith("http") else None)
        try:
            await context.bot.send_message(
                chat_id=ORDERS_CHANNEL_ID, text=msg, parse_mode="MarkdownV2", reply_markup=crm_kb
            )
            _update_user_field(
                o["user_id"],
                orders_count=_load_users().get(str(o["user_id"]), {}).get("orders_count", 0) + 1
            )
            await update.message.reply_text(
                t("order_sent", lang, manager=MANAGER_USERNAME),
                reply_markup=ReplyKeyboardRemove()
            )
            # заявка — в CRM (никогда не ломает отправку)
            has_phone = bool(get_user_phone(o["user_id"]))
            tg_un = o.get("tg_username") or ""
            await push_lead(
                contact=(get_user_phone(o["user_id"]) if has_phone else (f"@{tg_un}" if tg_un else str(o["user_id"]))),
                username=tg_un,
                purpose=o.get("purpose") or "",
                budget=o.get("budget") or 0,
                priorities=o.get("priorities") or "",
                city=o.get("city") or "",
                certificate=o.get("certificate") or "",
                tg_id=o["user_id"],
                first_name=o.get("first_name") or "",
            )
        except Exception as e:
            logger.error("handle_order_confirm error: %s", e)
            await update.message.reply_text(t("error_send", lang), reply_markup=ReplyKeyboardRemove())
    else:
        await update.message.reply_text(t("order_cancelled", lang), reply_markup=ReplyKeyboardRemove())

    context.user_data.pop("order", None)
    return await menu(update, context)

# ── Помощь ────────────────────────────────────────────────────────────────────
async def start_help_request(update: Update, context: CallbackContext):
    uid   = update.effective_user.id
    uname = update.effective_user.username or update.effective_user.first_name
    lang  = get_lang(context)
    save_user(uid, uname)
    context.user_data["help_request"] = {
        "problem": None, "photos": [],
        "username": uname, "user_id": uid, "language": lang
    }
    text = (
        "🆘 Опишіть вашу проблему зі збіркою ПК:\n• Що саме не працює?\n• Коли виникла проблема?\n• Що вже пробували зробити?"
        if lang == "ua" else
        "🆘 Опишите вашу проблему со сборкой ПК:\n• Что именно не работает?\n• Когда возникла проблема?\n• Что уже пробовали сделать?"
    )
    await update.message.reply_text(text, reply_markup=back_kb())
    return HELP_DESCRIBE_PROBLEM

async def handle_help_problem(update: Update, context: CallbackContext):
    lang = get_lang(context)
    text = update.message.text
    if text == "⬅ Назад":
        return await menu_handler(update, context)
    if "help_request" not in context.user_data:
        context.user_data["help_request"] = {}
    context.user_data["help_request"]["problem"] = text
    skip = t("skip_btn", lang)
    reply_kb = ReplyKeyboardMarkup([[skip, "⬅ Назад"]], resize_keyboard=True)
    await update.message.reply_text(
        "📷 Бажаєте додати фото/скріншот проблеми? (до 3 фото або пропустіть)"
        if lang == "ua" else
        "📷 Хотите добавить фото/скриншот проблемы? (до 3 фото или пропустите)",
        reply_markup=reply_kb
    )
    return HELP_SEND_PHOTO

async def handle_help_photos(update: Update, context: CallbackContext):
    lang = get_lang(context)
    text = update.message.text if update.message else ""
    if text in (t("skip_btn", "ua"), t("skip_btn", "ru")):
        return await confirm_help_request(update, context)
    if text == "⬅ Назад":
        return await start_help_request(update, context)
    if update.message.photo:
        photos = context.user_data["help_request"]["photos"]
        if len(photos) < 3:
            photos.append(update.message.photo[-1].file_id)
            count = len(photos)
            skip  = t("skip_btn", lang)
            msg   = f"✅ Фото {count}/3 {'збережено' if lang == 'ua' else 'сохранено'}."
            if count < 3:
                msg += f"\n{'Можете надіслати ще або натиснути' if lang == 'ua' else 'Можете отправить ещё или нажать'} '{skip}'."
        else:
            msg = (f"🚫 Максимум 3 фото. Натисніть '{t('skip_btn', lang)}'."
                   if lang == "ua" else
                   f"🚫 Максимум 3 фото. Нажмите '{t('skip_btn', lang)}'.")
        await update.message.reply_text(msg)
    return HELP_SEND_PHOTO

async def confirm_help_request(update: Update, context: CallbackContext):
    h     = context.user_data["help_request"]
    lang  = h["language"]
    phone = get_user_phone(h["user_id"]) or ("Не вказано" if lang == "ua" else "Не указано")
    if lang == "ua":
        preview = (
            f"📋 Попередній перегляд:\n\n"
            f"📝 Проблема:\n\"{h['problem']}\"\n\n"
            f"📸 Фото: {len(h['photos'])} шт.\n"
            f"👤 @{h['username']}\n📱 {phone}\n🆔 {h['user_id']}"
        )
        confirm_kb = ReplyKeyboardMarkup([["✅ Надіслати запит", "❌ Скасувати"]], resize_keyboard=True)
        question   = "Надіслати запит на допомогу?"
    else:
        preview = (
            f"📋 Предпросмотр:\n\n"
            f"📝 Проблема:\n\"{h['problem']}\"\n\n"
            f"📸 Фото: {len(h['photos'])} шт.\n"
            f"👤 @{h['username']}\n📱 {phone}\n🆔 {h['user_id']}"
        )
        confirm_kb = ReplyKeyboardMarkup([["✅ Отправить запрос", "❌ Отменить"]], resize_keyboard=True)
        question   = "Отправить запрос на помощь?"
    await update.message.reply_text(preview)
    await update.message.reply_text(question, reply_markup=confirm_kb)
    return HELP_CONFIRMATION

async def send_help_to_channel(context: CallbackContext, h: dict, update_id: int) -> bool:
    lang  = h["language"]
    phone = get_user_phone(h["user_id"]) or ("Не вказано" if lang == "ua" else "Не указано")
    if lang == "ua":
        caption = (
            f"🆘 НОВИЙ ЗАПИТ НА ДОПОМОГУ\n\n"
            f"👤 @{h['username']}\n📱 {phone}\n🆔 {h['user_id']}\n\n"
            f"📝 Проблема:\n\"{h['problem']}\"\n\n"
            f"💬 Відповідайте реплаєм на це повідомлення"
        )
    else:
        caption = (
            f"🆘 НОВЫЙ ЗАПРОС НА ПОМОЩЬ\n\n"
            f"👤 @{h['username']}\n📱 {phone}\n🆔 {h['user_id']}\n\n"
            f"📝 Проблема:\n\"{h['problem']}\"\n\n"
            f"💬 Отвечайте реплаем на это сообщение"
        )
    try:
        photos = h.get("photos", [])
        if photos:
            media = [InputMediaPhoto(media=p, caption=caption if i == 0 else "")
                     for i, p in enumerate(photos)]
            await context.bot.send_media_group(chat_id=ADMIN_CHANNEL_ID, media=media)
        else:
            await context.bot.send_message(chat_id=ADMIN_CHANNEL_ID, text=caption)
        _update_user_field(
            h["user_id"],
            help_requests_count=_load_users().get(str(h["user_id"]), {}).get("help_requests_count", 0) + 1
        )
        return True
    except Exception as e:
        logger.error("send_help_to_channel error: %s", e)
        return False

async def handle_help_confirmation(update: Update, context: CallbackContext):
    text = update.message.text
    lang = get_lang(context)
    if text in ("✅ Надіслати запит", "✅ Отправить запрос"):
        success = await send_help_to_channel(context, context.user_data.get("help_request", {}), update.update_id)
        if success:
            msg = ("✅ Запит надіслано! Адміністратори розглянуть його найближчим часом."
                   if lang == "ua" else
                   "✅ Запрос отправлен! Администраторы рассмотрят его в ближайшее время.")
        else:
            msg = t("error_send", lang)
        await update.message.reply_text(msg, reply_markup=ReplyKeyboardRemove())
    else:
        await update.message.reply_text(
            "❌ Запит скасовано." if lang == "ua" else "❌ Запрос отменен.",
            reply_markup=ReplyKeyboardRemove()
        )
    context.user_data.pop("help_request", None)
    return await menu(update, context)

# ── Ответ администратора ──────────────────────────────────────────────────────
async def handle_admin_reply(update: Update, context: CallbackContext):
    if not update.message or not update.message.reply_to_message:
        return
    reply_msg = update.message.reply_to_message
    if reply_msg.chat.id != ADMIN_CHANNEL_ID:
        return
    original  = reply_msg.text or reply_msg.caption or ""
    is_help   = "🆘 НОВИЙ ЗАПИТ" in original or "🆘 НОВЫЙ ЗАПРОС" in original
    if not is_help:
        return
    user_id  = None
    language = "ua" if "НОВИЙ ЗАПИТ" in original else "ru"
    for line in original.split("\n"):
        if "🆔" in line:
            try:
                user_id = int(line.split("🆔")[1].strip())
                break
            except Exception:
                continue
    if not user_id:
        return
    reply_text = update.message.text
    prefix     = "🛠 *Відповідь підтримки:*\n\n" if language == "ua" else "🛠 *Ответ поддержки:*\n\n"
    try:
        await context.bot.send_message(chat_id=user_id, text=prefix + reply_text, parse_mode="Markdown")
        await update.message.reply_text(
            "✅ Відповідь надіслано!" if language == "ua" else "✅ Ответ отправлен!"
        )
    except Exception as e:
        logger.error("handle_admin_reply error: %s", e)
        await update.message.reply_text(
            "❌ Помилка при відправці." if language == "ua" else "❌ Ошибка при отправке."
        )

# ── /cancel ───────────────────────────────────────────────────────────────────
async def cancel(update: Update, context: CallbackContext):
    lang = get_lang(context)
    await update.message.reply_text(t("cancel_ok", lang), reply_markup=ReplyKeyboardRemove())
    context.user_data.pop("review", None)
    context.user_data.pop("help_request", None)
    context.user_data.pop("order", None)
    return await menu(update, context)

# ── /stats ────────────────────────────────────────────────────────────────────
ADMIN_IDS = {123456789, 987654321}  # ← замени на свои Telegram ID

async def stats_command(update: Update, context: CallbackContext):
    if update.effective_user.id not in ADMIN_IDS:
        return
    data    = _load_users()
    total   = len(data)
    w_phone = sum(1 for u in data.values() if u.get("phone"))
    reviews = sum(u.get("reviews_count", 0) for u in data.values())
    helps   = sum(u.get("help_requests_count", 0) for u in data.values())
    orders  = sum(u.get("orders_count", 0) for u in data.values())

    text  = (
        f"📊 Статистика бота:\n\n"
        f"👤 Користувачів: {total}\n"
        f"📱 З телефоном: {w_phone}\n"
        f"⭐ Відгуків: {reviews}\n"
        f"🆘 Запитів допомоги: {helps}\n"
        f"🖥 Заявок «під ключ»: {orders}\n\n"
        f"🕐 Останні 5 активних:\n"
    )
    top5 = sorted(data.items(), key=lambda x: x[1].get("last_active", ""), reverse=True)[:5]
    for _, u in top5:
        text += (
            f"├─ @{u.get('username','?')}\n"
            f"│  📱 {u.get('phone','—')} | ⭐ {u.get('reviews_count',0)} "
            f"| 🆘 {u.get('help_requests_count',0)} | 🖥 {u.get('orders_count',0)}\n"
        )
    await update.message.reply_text(text)

# ── Сборка приложения ─────────────────────────────────────────────────────────
def main():
    app = ApplicationBuilder().token(TOKEN).post_init(crm_post_init).build()
    app.add_handler(MessageHandler(filters.ALL, ban_gate), group=-1)

    # ── ConversationHandler: отзыв ──
    review_conv = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex("^(✍ Залишити відгук|✍ Оставить отзыв)$"), start_review)],
        states={
            RATING_BUILD_QUALITY: [MessageHandler(filters.Regex(r"^[1-5] ⭐$"), handle_build_quality)],
            RATING_MANAGER:       [MessageHandler(filters.Regex(r"^[1-5] ⭐$"), handle_manager_rating)],
            RATING_PRICE_QUALITY: [MessageHandler(filters.Regex(r"^[1-5] ⭐$"), handle_price_quality)],
            INPUT_PRICE:          [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_price)],
            RATING_OVERALL:       [MessageHandler(filters.Regex(r"^[1-5] ⭐$"), handle_overall_rating)],
            PHOTO_UPLOAD: [
                MessageHandler(filters.PHOTO, handle_photos),
                MessageHandler(filters.Regex("^✅ Готово$"), handle_photos),
            ],
            TEXT_REVIEW:  [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_review)],
            CONFIRMATION: [MessageHandler(
                filters.Regex("^(✅ Надіслати відгук|✅ Отправить отзыв|❌ Скасувати|❌ Отменить)$"),
                handle_confirmation
            )],
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
            CommandHandler("start", start),
            CommandHandler("menu", menu),
        ],
        allow_reentry=True,
    )

    # ── ConversationHandler: помощь ──
    help_conv = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex("^(ℹ Допомога|ℹ Помощь)$"), start_help_request)],
        states={
            HELP_DESCRIBE_PROBLEM: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_help_problem)],
            HELP_SEND_PHOTO: [
                MessageHandler(filters.PHOTO, handle_help_photos),
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_help_photos),
            ],
            HELP_CONFIRMATION: [MessageHandler(
                filters.Regex("^(✅ Надіслати запит|✅ Отправить запрос|❌ Скасувати|❌ Отменить)$"),
                handle_help_confirmation
            )],
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
            CommandHandler("start", start),
            CommandHandler("menu", menu),
        ],
        allow_reentry=True,
    )

    # ── ConversationHandler: заявка «под ключ» ──
    order_conv = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex("^(🔧 Зібрати під ключ|🔧 Собрать под ключ)$"), start_order)],
        states={
            ORDER_PURPOSE:    [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_order_purpose)],
            ORDER_BUDGET:     [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_order_budget)],
            ORDER_PRIORITIES: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_order_priorities)],
            ORDER_CITY:       [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_order_city)],
            ORDER_CERT_ASK:   [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_order_cert_ask)],
            ORDER_CERT_INPUT: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_order_cert_input)],
            ORDER_CONFIRM:    [MessageHandler(
                filters.Regex("^(✅ Надіслати заявку|✅ Отправить заявку|❌ Скасувати|❌ Отменить)$"),
                handle_order_confirm
            )],
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
            CommandHandler("start", start),
            CommandHandler("menu", menu),
        ],
        allow_reentry=True,
    )

    # ── ConversationHandler: телефон ──
    phone_conv = ConversationHandler(
        entry_points=[
            CommandHandler("phone", phone_command),
            MessageHandler(filters.Regex("^(Українська 🇺🇦|Русский 🇷🇺)$"), handle_language),
        ],
        states={
            PHONE_REQUEST: [
                MessageHandler(filters.CONTACT, handle_phone),
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_phone),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
            CommandHandler("start", start),
            CommandHandler("menu", menu),
        ],
        allow_reentry=True,
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("menu", menu))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("stats", stats_command))
    app.add_handler(review_conv)
    app.add_handler(help_conv)
    app.add_handler(order_conv)
    app.add_handler(phone_conv)
    app.add_handler(MessageHandler(filters.Regex("^(👀 Подивитись відгуки|👀 Посмотреть отзывы)$"), show_reviews))
    app.add_handler(MessageHandler(filters.TEXT & filters.REPLY, handle_admin_reply))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, menu_handler))

    if WEBHOOK_URL:
        # ── Webhook-режим (Render и любой другой хостинг) ──────────────────
        # PTB сам поднимает HTTP-сервер на 0.0.0.0:PORT и регистрирует webhook.
        # Render ожидает, что приложение слушает PORT и отвечает на запросы —
        # PTB делает это автоматически через встроенный aiohttp-сервер.
        print("SteelClaw Bot 2.0 started (webhook) | by weapon_smg1")
        app.run_webhook(
            listen="0.0.0.0",
            port=PORT,
            secret_token=TOKEN.replace(":", "_"),  # защита endpoint от чужих запросов
            webhook_url=f"{WEBHOOK_URL}/webhook",  # URL, который Telegram будет дёргать
            url_path="/webhook",                   # путь внутри сервера
        )
    else:
        # ── Polling-режим (локальная разработка) ───────────────────────────
        print("SteelClaw Bot 2.0 started (polling) | by weapon_smg1")
        app.run_polling()

if __name__ == "__main__":
    main()
