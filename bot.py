import asyncio
import datetime
import email
import html
import imaplib
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import parsedate_to_datetime
from pathlib import Path
from pymongo import MongoClient
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    LabeledPrice,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    PreCheckoutQueryHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("mail_inbox_bot")

BOT_NAME = os.environ.get("BOT_NAME", "Mail inbox bot").strip() or "Mail inbox bot"
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_ID_RAW = os.environ.get("ADMIN_ID", "0").strip()
ADMIN_ID = int(re.sub(r"[^0-9]", "", ADMIN_ID_RAW) or "0")


def _parse_int_env(keys: list[str], default_val: int = 0) -> int:
    for k in keys:
        raw = (os.environ.get(k) or "").strip()
        if not raw:
            continue
        m = re.search(r"-?\d+", raw)
        if m:
            try:
                return int(m.group(0))
            except ValueError:
                continue
    return default_val


INVOICE_CHANNEL_ID = _parse_int_env(
    ["INVOICE_CHANNEL_ID", "BOT_INVOICE_CHANNEL_ID", "PAYMENT_CHANNEL_ID"],
    0,
)

BKASH_NUMBER = (os.environ.get("BKASH_NUMBER") or "").strip()
NAGAD_NUMBER = (os.environ.get("NAGAD_NUMBER") or "").strip()
BINANCE_UID = (os.environ.get("BINANCE_UID") or "").strip()


def _parse_float_env(key: str, default_val: float) -> float:
    raw = (os.environ.get(key) or "").strip()
    if not raw:
        return default_val
    cleaned = re.sub(r"[^0-9.]", "", raw)
    try:
        val = float(cleaned)
        return val if val > 0 else default_val
    except ValueError:
        return default_val


USD_RATE = _parse_float_env("USD_RATE", 120.0)
PRICE_15_DAYS = _parse_float_env("PRICE_15_DAYS", 1.20)
PRICE_30_DAYS = _parse_float_env("PRICE_30_DAYS", 2.00)

SUPPORT_USERNAME = (os.environ.get("SUPPORT_USERNAME") or "").strip().lstrip("@")
SUPPORT_PHONE = (os.environ.get("SUPPORT_PHONE") or "").strip()
SUPPORT_FIRST_NAME = (os.environ.get("SUPPORT_FIRST_NAME") or "Support").strip() or "Support"
SUPPORT_LAST_NAME = (os.environ.get("SUPPORT_LAST_NAME") or "").strip()

MONGODB_URI = (os.environ.get("MONGODB_URI") or "").strip()
MONGODB_DB_NAME = (os.environ.get("MONGODB_DB") or "mail_bot_db").strip() or "mail_bot_db"

BULK_RECENT_WINDOW_SECONDS = 600
TRIAL_DAYS = 7
TRIAL_NOTICE_DAY = 6

DATA_DIR = Path("data")
USERS_FILE = DATA_DIR / "access_users.json"
PENDING_FILE = DATA_DIR / "pending_items.json"
SUBS_FILE = DATA_DIR / "subscriptions.json"
KNOWN_USERS_FILE = DATA_DIR / "known_users.json"
BLOCKED_USERS_FILE = DATA_DIR / "blocked_users.json"
USER_DATA_ROOT = DATA_DIR / "users"
SAVED_FILE = USER_DATA_ROOT / "_shared_legacy_unused.json"

awaiting_username = {}
awaiting_edit_username = {}
awaiting_payment_proof = {}
active_section = {}
temp_records = {}
bulk_records = {}
message_to_rec_id = {}
pending_invoices = {}

REPLY_MENU_BUTTONS = {
    "📧 Hotmail / Outlook",
    "✉️ Gmail",
    "Gmail",
    "💎 Plans & Trial",
    "Plans",
    "💾 Saved Accounts",
    "📜 Commands / Help",
    "📜 Commands",
    "🆘 Help Line",
    "📞 Support",
}

_mongo_client = None


def is_admin_user(user_id: int | None) -> bool:
    if user_id is None or ADMIN_ID == 0:
        return False
    return int(user_id) == int(ADMIN_ID)


def _clean_user_id_arg(raw_arg: str) -> int | None:
    cleaned = re.sub(r"[^0-9]", "", (raw_arg or "").strip())
    if not cleaned:
        return None
    try:
        val = int(cleaned)
        return val if val > 0 else None
    except ValueError:
        return None


def get_db():
    global _mongo_client
    if not MONGODB_URI:
        return None
    if _mongo_client is None:
        _mongo_client = MongoClient(MONGODB_URI, serverSelectionTimeoutMS=8000)
    try:
        db = _mongo_client.get_default_database()
    except Exception:
        db = _mongo_client[MONGODB_DB_NAME]
    if db is None:
        db = _mongo_client[MONGODB_DB_NAME]
    return db


def get_mails_collection():
    db = get_db()
    return db["saved_mails"] if db is not None else None


def get_subs_collection():
    db = get_db()
    return db["user_subscriptions"] if db is not None else None


def get_user_dir(user_id: int) -> Path:
    return USER_DATA_ROOT / str(int(user_id))


def get_user_saved_file(user_id: int) -> Path:
    return get_user_dir(user_id) / "saved_mails.json"


def ensure_user_saved_file(user_id: int):
    udir = get_user_dir(user_id)
    udir.mkdir(parents=True, exist_ok=True)
    ufile = get_user_saved_file(user_id)
    if not ufile.exists():
        ufile.write_text(json.dumps({"mails": []}, indent=2, ensure_ascii=False), encoding="utf-8")


def ensure_files():
    DATA_DIR.mkdir(exist_ok=True)
    USER_DATA_ROOT.mkdir(parents=True, exist_ok=True)
    if not USERS_FILE.exists():
        USERS_FILE.write_text(json.dumps({"allowed_users": []}, indent=2), encoding="utf-8")
    if not PENDING_FILE.exists():
        PENDING_FILE.write_text(json.dumps({"last_checked": []}, indent=2), encoding="utf-8")
    if not SUBS_FILE.exists():
        SUBS_FILE.write_text(json.dumps({"users": {}}, indent=2), encoding="utf-8")
    if not KNOWN_USERS_FILE.exists():
        KNOWN_USERS_FILE.write_text(json.dumps({"users": {}}, indent=2), encoding="utf-8")
    if not BLOCKED_USERS_FILE.exists():
        BLOCKED_USERS_FILE.write_text(json.dumps({"blocked_users": []}, indent=2), encoding="utf-8")


def load_json(path: Path, default):
    ensure_files()
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning(f"Failed to read {path}: {e}")
        return default


def save_json(path: Path, data):
    ensure_files()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    content = json.dumps(data, indent=2, ensure_ascii=False)
    tmp_path.write_text(content, encoding="utf-8")
    tmp_path.replace(path)


def get_user_display_name(user) -> str:
    if not user:
        return "User"
    full_name = f"{getattr(user, 'first_name', '') or ''} {getattr(user, 'last_name', '') or ''}".strip()
    if full_name:
        return full_name
    if getattr(user, "username", None):
        return f"@{user.username}"
    return str(getattr(user, "id", "User"))


def record_user_seen(user) -> bool:
    if not user or not getattr(user, "id", None):
        return False
    uid = int(user.id)
    data = load_json(KNOWN_USERS_FILE, {"users": {}})
    users_map = data.setdefault("users", {})
    key = str(uid)
    is_first_time = key not in users_map
    existing = users_map.get(key, {})
    raw_uname = getattr(user, "username", None) or existing.get("username")
    clean_uname = raw_uname.lstrip("@") if isinstance(raw_uname, str) and raw_uname else None
    users_map[key] = {
        "user_id": uid,
        "name": get_user_display_name(user),
        "username": clean_uname,
        "first_seen": existing.get("first_seen") or time.time(),
        "last_seen": time.time(),
    }
    save_json(KNOWN_USERS_FILE, data)
    return is_first_time


def get_known_user_meta(user_id: int) -> dict:
    uid = int(user_id)
    known_map = load_json(KNOWN_USERS_FILE, {"users": {}}).get("users", {})
    entry = known_map.get(str(uid), {})
    name = (entry.get("name") or "").strip() or f"User {uid}"
    raw_u = (entry.get("username") or "").strip().lstrip("@")
    username_disp = f"@{raw_u}" if raw_u else "N/A"
    return {
        "user_id": uid,
        "name": name,
        "username": username_disp,
    }


def collect_all_target_user_ids(include_admin: bool = False) -> list[int]:
    known_map = load_json(KNOWN_USERS_FILE, {"users": {}}).get("users", {})
    allowed_set = set(int(x) for x in load_json(USERS_FILE, {"allowed_users": []}).get("allowed_users", []) if str(x).isdigit())
    blocked_set = set(int(x) for x in load_json(BLOCKED_USERS_FILE, {"blocked_users": []}).get("blocked_users", []) if str(x).isdigit())
    subs_map = load_json(SUBS_FILE, {"users": {}}).get("users", {})

    uids: set[int] = set()
    for k in known_map.keys():
        if str(k).isdigit():
            uids.add(int(k))
    for k in subs_map.keys():
        if str(k).isdigit():
            uids.add(int(k))
    uids.update(allowed_set)

    if USER_DATA_ROOT.exists():
        for entry in USER_DATA_ROOT.iterdir():
            if entry.is_dir() and entry.name.isdigit():
                uids.add(int(entry.name))

    uids -= blocked_set
    if not include_admin and ADMIN_ID != 0:
        uids.discard(int(ADMIN_ID))

    return sorted(uids)


def is_user_blocked(user_id: int) -> bool:
    if is_admin_user(user_id):
        return False
    bdata = load_json(BLOCKED_USERS_FILE, {"blocked_users": []})
    return int(user_id) in set(int(x) for x in bdata.get("blocked_users", []) if str(x).isdigit())


def set_user_blocked(user_id: int, blocked: bool) -> bool:
    uid = int(user_id)
    if is_admin_user(uid):
        return False
    bdata = load_json(BLOCKED_USERS_FILE, {"blocked_users": []})
    bset = set(int(x) for x in bdata.get("blocked_users", []) if str(x).isdigit())
    if blocked:
        bset.add(uid)
    else:
        bset.discard(uid)
    bdata["blocked_users"] = sorted(bset)
    save_json(BLOCKED_USERS_FILE, bdata)
    return True


def is_manually_added_user(user_id: int) -> bool:
    uid = int(user_id)
    if is_admin_user(uid):
        return False
    udata = load_json(USERS_FILE, {"allowed_users": []})
    return uid in set(int(x) for x in udata.get("allowed_users", []) if str(x).isdigit())


def get_blocked_reply_text() -> str:
    return "ডাইরেক এডমিনের সাথে যোগাযোগ করুন"


async def reject_if_blocked(update: Update) -> bool:
    user = update.effective_user
    if not user or not getattr(user, "id", None):
        return False
    if not is_user_blocked(int(user.id)):
        return False
    msg_text = get_blocked_reply_text()
    if update.callback_query:
        try:
            await update.callback_query.answer(msg_text, show_alert=True)
        except Exception:
            pass
        if update.callback_query.message:
            try:
                await update.callback_query.message.reply_text(msg_text)
            except Exception:
                pass
    elif update.message:
        try:
            await update.message.reply_text(msg_text)
        except Exception:
            pass
    return True


async def notify_user_action(bot, target_uid: int, text: str):
    if not bot or not target_uid or is_admin_user(target_uid):
        return
    try:
        await bot.send_message(chat_id=int(target_uid), text=text, parse_mode="Markdown")
    except Exception as e:
        logger.warning(f"Failed to send notice to user {target_uid}: {e}")


def load_user_mails_file(user_id: int) -> list:
    ensure_user_saved_file(user_id)
    ufile = get_user_saved_file(user_id)
    try:
        data = json.loads(ufile.read_text(encoding="utf-8"))
        mails = data.get("mails", [])
        return [dict(m, saved_by=int(user_id)) for m in mails if isinstance(m, dict)]
    except Exception as e:
        logger.warning(f"Failed to read user file {ufile}: {e}")
        return []


def save_user_mails_file(user_id: int, mails: list):
    ensure_user_saved_file(user_id)
    ufile = get_user_saved_file(user_id)
    clean_mails = [dict(m, saved_by=int(user_id)) for m in mails if isinstance(m, dict)]
    save_json(ufile, {"mails": clean_mails})


def get_plan_usd_price(plan_key: str) -> float:
    return PRICE_15_DAYS if plan_key == "pro_15" else PRICE_30_DAYS


def get_plan_bdt_price(plan_key: str) -> float:
    return round(get_plan_usd_price(plan_key) * USD_RATE, 2)


def get_plan_stars_amount(plan_key: str) -> int:
    usd_val = get_plan_usd_price(plan_key)
    return max(1, int(round(usd_val * 50)))


def get_user_sub(user_id: int) -> dict | None:
    col = get_subs_collection()
    if col is not None:
        try:
            doc = col.find_one({"user_id": int(user_id)}, {"_id": 0})
            if doc:
                return doc
        except Exception as e:
            logger.warning(f"MongoDB sub lookup failed: {e}")
    data = load_json(SUBS_FILE, {"users": {}})
    return data.get("users", {}).get(str(user_id))


def save_user_sub(user_id: int, sub_data: dict):
    record = dict(sub_data)
    record["user_id"] = int(user_id)
    col = get_subs_collection()
    if col is not None:
        try:
            col.update_one({"user_id": int(user_id)}, {"$set": record}, upsert=True)
        except Exception as e:
            logger.warning(f"MongoDB sub save failed: {e}")
    data = load_json(SUBS_FILE, {"users": {}})
    data.setdefault("users", {})[str(user_id)] = record
    save_json(SUBS_FILE, data)


def remove_user_subscription(user_id: int):
    uid = int(user_id)
    col = get_subs_collection()
    if col is not None:
        try:
            col.update_one(
                {"user_id": uid},
                {"$set": {"plan": "free", "expires_at": 0, "revoked_at": time.time(), "notice_sent": False}},
                upsert=True,
            )
        except Exception as e:
            logger.warning(f"MongoDB sub revoke failed: {e}")
    data = load_json(SUBS_FILE, {"users": {}})
    old_sub = data.get("users", {}).get(str(uid), {})
    data.setdefault("users", {})[str(uid)] = {
        "user_id": uid,
        "plan": "free",
        "expires_at": 0,
        "revoked_at": time.time(),
        "trial_used": bool(old_sub.get("trial_used", False)),
        "notice_sent": False,
    }
    save_json(SUBS_FILE, data)


def activate_paid_plan_for_user(target_uid: int, plan_key: str) -> int:
    days = 15 if plan_key == "pro_15" else 30
    now = time.time()
    expires_at = now + (days * 86400)
    old_sub = get_user_sub(target_uid) or {}
    save_user_sub(target_uid, {
        "plan": plan_key,
        "started_at": now,
        "expires_at": expires_at,
        "trial_used": bool(old_sub.get("trial_used", False)),
        "notice_sent": False,
    })
    return days


def get_effective_plan(user_id: int) -> dict:
    uid = int(user_id)
    if is_admin_user(uid):
        return {
            "plan": "admin_unlimited",
            "label": "Admin (No Subscription Required)",
            "expires_at": None,
            "trial_used": True,
            "day_number": 0,
            "notice_sent": False,
            "is_added_user": False,
            "is_admin": True,
        }

    added_by_admin = is_manually_added_user(uid)
    sub = get_user_sub(uid)
    now = time.time()

    if sub and sub.get("plan") in ("trial_7", "pro_15", "pro_30"):
        expires_at = float(sub.get("expires_at") or 0)
        started_at = float(sub.get("started_at") or now)
        if expires_at > now:
            elapsed_days = max(1, int((now - started_at) // 86400) + 1)
            plan_key = sub["plan"]
            label_map = {
                "trial_7": "7-Day Trial",
                "pro_15": "15-Day Plan",
                "pro_30": "30-Day Unlimited",
            }
            return {
                "plan": plan_key,
                "label": label_map.get(plan_key, plan_key),
                "expires_at": expires_at,
                "trial_used": bool(sub.get("trial_used", False)),
                "day_number": elapsed_days,
                "notice_sent": bool(sub.get("notice_sent", False)),
                "is_added_user": added_by_admin,
                "is_admin": False,
            }

    if added_by_admin:
        return {
            "plan": "added_unlimited",
            "label": "Added Access",
            "expires_at": None,
            "trial_used": True,
            "day_number": 0,
            "notice_sent": False,
            "is_added_user": True,
            "is_admin": False,
        }

    trial_used = bool(sub.get("trial_used", False)) if sub else False
    return {
        "plan": "free",
        "label": "Free Plan",
        "expires_at": None,
        "trial_used": trial_used,
        "day_number": 0,
        "notice_sent": False,
        "is_added_user": False,
        "is_admin": False,
    }


def detect_provider_from_line(raw_line: str, explicit_provider: str | None = None) -> str:
    if explicit_provider and explicit_provider.lower().strip() in ("gmail", "hotmail", "outlook"):
        p = explicit_provider.lower().strip()
        return "gmail" if p == "gmail" else "hotmail"
    raw = (raw_line or "").lower()
    sep = "|" if "|" in raw else (":" if ":" in raw else "|")
    email_addr = raw.split(sep)[0].strip()
    if "@gmail.com" in email_addr or "@googlemail.com" in email_addr:
        return "gmail"
    return "hotmail"


def get_account_provider(item: dict | None = None) -> str:
    if isinstance(item, dict):
        prov = str(item.get("provider") or "").lower().strip()
        if prov in ("gmail", "hotmail"):
            return prov
        if item.get("raw"):
            return detect_provider_from_line(str(item.get("raw")))
    return "hotmail"


def get_all_saved_mails(owner_id: int | None = None) -> list:
    if owner_id is None:
        return []
    uid = int(owner_id)
    col = get_mails_collection()
    if col is not None:
        try:
            docs = list(col.find({"saved_by": uid}, {"_id": 0}))
            if docs:
                return docs
        except Exception as e:
            logger.warning(f"MongoDB read failed, using user file fallback: {e}")
    return load_user_mails_file(uid)


def get_hotmail_saved_mails(all_mails: list | None = None, owner_id: int | None = None) -> list:
    mails = all_mails if all_mails is not None else (get_all_saved_mails(owner_id=owner_id) if owner_id is not None else [])
    return [m for m in mails if get_account_provider(m) != "gmail"]


def get_gmail_saved_mails(all_mails: list | None = None, owner_id: int | None = None) -> list:
    mails = all_mails if all_mails is not None else (get_all_saved_mails(owner_id=owner_id) if owner_id is not None else [])
    return [m for m in mails if get_account_provider(m) == "gmail"]


def delete_user_saved_mails(user_id: int) -> int:
    uid = int(user_id)
    col = get_mails_collection()
    deleted_count = 0
    if col is not None:
        try:
            res = col.delete_many({"saved_by": uid})
            deleted_count = max(deleted_count, res.deleted_count)
        except Exception as e:
            logger.warning(f"MongoDB delete user mails failed: {e}")

    existing_user_mails = load_user_mails_file(uid)
    if existing_user_mails:
        deleted_count = max(deleted_count, len(existing_user_mails))
        save_user_mails_file(uid, [])
    return deleted_count


def get_mail_by_username(username: str, owner_id: int):
    uname = (username or "").strip()
    uid = int(owner_id)
    if not uname:
        return None
    col = get_mails_collection()
    if col is not None:
        try:
            doc = col.find_one({"saved_by": uid, "username": uname}, {"_id": 0})
            if doc:
                return doc
            doc_ci = col.find_one(
                {"saved_by": uid, "username": {"$regex": f"^{re.escape(uname)}$", "$options": "i"}},
                {"_id": 0},
            )
            if doc_ci:
                return doc_ci
        except Exception as e:
            logger.warning(f"MongoDB lookup by username failed, using user file fallback: {e}")

    for item in load_user_mails_file(uid):
        if str(item.get("username", "")).lower() == uname.lower():
            return item
    return None


def update_username_in_db(old_username: str, new_username: str, owner_id: int):
    old_u = (old_username or "").strip()
    new_u = (new_username or "").strip()
    uid = int(owner_id)
    if not old_u or not new_u:
        return None

    updated_doc = None
    col = get_mails_collection()
    if col is not None:
        try:
            doc = col.find_one({"saved_by": uid, "username": old_u}) or col.find_one(
                {"saved_by": uid, "username": {"$regex": f"^{re.escape(old_u)}$", "$options": "i"}}
            )
            if doc:
                col.update_one({"_id": doc["_id"]}, {"$set": {"username": new_u}})
                doc["username"] = new_u
                doc.pop("_id", None)
                updated_doc = dict(doc)
        except Exception as e:
            logger.warning(f"MongoDB username update failed, using user file fallback: {e}")

    mails = load_user_mails_file(uid)
    changed = False
    for m in mails:
        if str(m.get("username", "")).lower() == old_u.lower():
            m["username"] = new_u
            if updated_doc is None:
                updated_doc = dict(m)
            changed = True
    if changed:
        save_user_mails_file(uid, mails)

    return updated_doc


def add_saved_mail(item: dict, owner_id: int) -> int:
    uid = int(owner_id)
    uname = (item.get("username") or "").strip()
    record = dict(item)
    record["saved_by"] = uid

    col = get_mails_collection()
    if col is not None:
        try:
            existing = None
            if uname:
                existing = col.find_one({"saved_by": uid, "username": uname})
            if not existing and record.get("email"):
                existing = col.find_one({"saved_by": uid, "email": record.get("email")})
            if existing:
                col.update_one({"_id": existing["_id"]}, {"$set": record})
            else:
                col.insert_one(record)
        except Exception as e:
            logger.warning(f"MongoDB insert failed, using user file fallback: {e}")

    mails = load_user_mails_file(uid)
    replaced = False
    for idx, m in enumerate(mails):
        if (uname and str(m.get("username", "")).lower() == uname.lower()) or (
            record.get("email") and m.get("email") == record.get("email")
        ):
            mails[idx] = record
            replaced = True
            break
    if not replaced:
        mails.append(record)
    save_user_mails_file(uid, mails)
    return len(mails)


def remove_saved_mail_by_username(username: str, owner_id: int):
    uname = (username or "").strip()
    uid = int(owner_id)
    if not uname:
        return None

    removed_doc = None
    col = get_mails_collection()
    if col is not None:
        try:
            doc = col.find_one({"saved_by": uid, "username": uname}) or col.find_one(
                {"saved_by": uid, "username": {"$regex": f"^{re.escape(uname)}$", "$options": "i"}}
            )
            if doc:
                col.delete_one({"_id": doc["_id"]})
                doc.pop("_id", None)
                removed_doc = dict(doc)
        except Exception as e:
            logger.warning(f"MongoDB delete by username failed, using user file fallback: {e}")

    mails = load_user_mails_file(uid)
    kept = []
    for m in mails:
        if str(m.get("username", "")).lower() == uname.lower():
            if removed_doc is None:
                removed_doc = dict(m)
        else:
            kept.append(m)
    if len(kept) != len(mails):
        save_user_mails_file(uid, kept)

    return removed_doc


def remove_saved_mail_by_index(index_1_based: int, owner_id: int):
    uid = int(owner_id)
    mails = load_user_mails_file(uid)
    if index_1_based < 1 or index_1_based > len(mails):
        return None
    removed = mails.pop(index_1_based - 1)
    save_user_mails_file(uid, mails)

    col = get_mails_collection()
    if col is not None and removed.get("email"):
        try:
            col.delete_many({"saved_by": uid, "email": removed.get("email")})
        except Exception as e:
            logger.warning(f"MongoDB delete by index failed: {e}")
    return removed


def remove_saved_mail_by_email(email_addr: str, owner_id: int):
    uid = int(owner_id)
    col = get_mails_collection()
    if col is not None:
        try:
            col.delete_many({"saved_by": uid, "email": email_addr})
        except Exception as e:
            logger.warning(f"MongoDB delete by email failed: {e}")

    mails = load_user_mails_file(uid)
    before_len = len(mails)
    kept = [m for m in mails if m.get("email") != email_addr]
    if len(kept) < before_len:
        save_user_mails_file(uid, kept)


def is_authorized(user_id: int) -> bool:
    uid = int(user_id)
    if is_admin_user(uid):
        return True
    if is_user_blocked(uid):
        return False
    if is_manually_added_user(uid):
        return True
    plan_info = get_effective_plan(uid)
    return plan_info["plan"] in ("free", "trial_7", "pro_15", "pro_30", "added_unlimited")


def is_section_unlocked(user_id: int, section_key: str) -> bool:
    uid = int(user_id)
    if is_admin_user(uid):
        return True
    plan_info = get_effective_plan(uid)
    if plan_info["plan"] in ("trial_7", "pro_15", "pro_30", "added_unlimited"):
        return True
    return section_key in ("hotmail_hub", "onetime")


def can_save_mail(user_id: int, provider: str) -> tuple[bool, str]:
    uid = int(user_id)
    if is_admin_user(uid):
        return True, ""
    plan_info = get_effective_plan(uid)
    plan = plan_info["plan"]
    if plan == "free":
        return False, "Free Plan-এ মেইল সেভ করা লক। 7-Day Trial শুরু করুন অথবা 15 / 30 দিনের Premium Plan নিন।"
    if plan in ("pro_30", "added_unlimited"):
        return True, ""

    user_mails = get_all_saved_mails(owner_id=uid)
    hm_count = len(get_hotmail_saved_mails(user_mails))
    gm_count = len(get_gmail_saved_mails(user_mails))

    if plan == "trial_7":
        if provider == "gmail" and gm_count >= 3:
            return False, "7-Day Trial লিমিট পূর্ণ: সর্বোচ্চ ৩টি Gmail সেভ করা যায়। ১৫ বা ৩০ দিনের প্ল্যান নিন।"
        if provider != "gmail" and hm_count >= 10:
            return False, "7-Day Trial লিমিট পূর্ণ: সর্বোচ্চ ১০টি Hotmail/Outlook সেভ করা যায়। ১৫ বা ৩০ দিনের প্ল্যান নিন।"
        return True, ""

    if plan == "pro_15":
        if provider == "gmail" and gm_count >= 10:
            return False, "15-Day Plan লিমিট পূর্ণ: সর্বোচ্চ ১০টি Gmail সেভ করা যায়। ৩০ দিনের Unlimited প্ল্যান নিন।"
        if provider != "gmail" and hm_count >= 20:
            return False, "15-Day Plan লিমিট পূর্ণ: সর্বোচ্চ ২০টি Hotmail/Outlook সেভ করা যায়। ৩০ দিনের Unlimited প্ল্যান নিন।"
        return True, ""

    return False, "মেইল সেভ করতে প্ল্যান সক্রিয় করুন।"


def clean_text(raw_html_or_text: str) -> str:
    txt = html.unescape(raw_html_or_text or "")
    txt = re.sub(r"<style[^>]*>.*?</style>", " ", txt, flags=re.S | re.I)
    txt = re.sub(r"<script[^>]*>.*?</script>", " ", txt, flags=re.S | re.I)
    txt = re.sub(
        r"\b(?:width|height|border|cellpadding|cellspacing|font-size|line-height|margin|padding)\s*[:=]\s*['\"]?\d+px?['\"]?",
        " ",
        txt,
        flags=re.I,
    )
    txt = re.sub(r"<[^>]+>", " ", txt)
    return re.sub(r"\s+", " ", txt).strip()


def detect_platform(sender: str, subject: str, body_text: str) -> str:
    combined = f"{sender} {subject} {body_text}".lower()
    platforms = [
        ("Instagram", ["instagram", "mail.instagram.com"]),
        ("Facebook", ["facebook", "facebookmail.com", "meta"]),
        ("Microsoft", ["microsoft", "accountprotection.microsoft.com", "outlook", "hotmail"]),
        ("Google", ["google", "accounts.google.com", "gmail"]),
        ("WhatsApp", ["whatsapp"]),
        ("Telegram", ["telegram"]),
        ("TikTok", ["tiktok"]),
        ("X (Twitter)", ["twitter", "x.com"]),
    ]
    for name, keys in platforms:
        if any(k in combined for k in keys):
            return name
    return "Other"


def extract_code_and_platform(sender: str, subject: str, body: str):
    cleaned_body = clean_text(body)
    cleaned_subj = clean_text(subject)
    platform = detect_platform(sender, cleaned_subj, cleaned_body)

    priority_patterns = [
        r"\b(\d{4,8})\s+is\s+your\s+[a-zA-Z0-9 ._-]*\s*code",
        r"(?:code|otp|pin|verification)\s*[:\-is]*\s*(\d{4,8})\b",
        r"\b(\d{4,8})\s+(?:verification|security|confirmation)\s+code",
    ]
    for pat in priority_patterns:
        for src in (cleaned_subj, cleaned_body):
            m = re.search(pat, src, flags=re.I)
            if m:
                return [m.group(1)], platform

    candidates = re.findall(r"(?<!\d)\d{4,8}(?!\d)", f"{cleaned_subj} {cleaned_body}")
    ordered = list(dict.fromkeys(candidates))
    non_years = [c for c in ordered if not (len(c) == 4 and c.startswith(("19", "20")))]
    final_codes = non_years if non_years else ordered
    return final_codes[:1], platform


def is_within_recent_window(dt_obj: datetime.datetime | None, max_age_seconds: int = BULK_RECENT_WINDOW_SECONDS) -> bool:
    if dt_obj is None:
        return True
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    if dt_obj.tzinfo is None:
        dt_obj = dt_obj.replace(tzinfo=datetime.timezone.utc)
    else:
        dt_obj = dt_obj.astimezone(datetime.timezone.utc)
    age = (now_utc - dt_obj).total_seconds()
    return age <= max_age_seconds + 30


def parse_iso_datetime(val: str | None) -> datetime.datetime | None:
    if not val:
        return None
    try:
        s = val.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.datetime.fromisoformat(s)
    except Exception:
        return None


def parse_raw_rfc822(raw_bytes: bytes):
    try:
        msg = email.message_from_bytes(raw_bytes)
        sender = str(msg.get("From") or "")
        subject = str(msg.get("Subject") or "")
        date_hdr = msg.get("Date")
        dt_obj = None
        if date_hdr:
            try:
                dt_obj = parsedate_to_datetime(str(date_hdr))
            except Exception:
                dt_obj = None
        parts_text = []
        if msg.is_multipart():
            for part in msg.walk():
                ctype = part.get_content_type()
                if ctype in ("text/plain", "text/html"):
                    payload = part.get_payload(decode=True)
                    if payload:
                        parts_text.append(payload.decode("utf-8", errors="ignore"))
        else:
            payload = msg.get_payload(decode=True)
            if payload:
                parts_text.append(payload.decode("utf-8", errors="ignore"))
        return sender, subject, " ".join(parts_text), dt_obj
    except Exception:
        txt = raw_bytes.decode("utf-8", errors="ignore")
        return "", "", txt, None


def check_gmail_imap(email_addr: str, app_password: str, recent_only: bool = False):
    try:
        imap = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=15)
        imap.login(email_addr, app_password)
        for folder in ["INBOX", "[Gmail]/Spam", "[Gmail]/All Mail"]:
            try:
                status, _ = imap.select(f'"{folder}"' if folder.startswith("[") else folder)
                if status != "OK":
                    continue
                st, data = imap.search(None, "ALL")
                if st == "OK" and data and data[0]:
                    msg_ids = data[0].split()[-10:]
                    for mid in reversed(msg_ids):
                        _, msg_data = imap.fetch(mid, "(RFC822)")
                        for part in msg_data:
                            if isinstance(part, tuple):
                                sender, subj, body_txt, dt_obj = parse_raw_rfc822(part[1])
                                if recent_only and not is_within_recent_window(dt_obj):
                                    continue
                                codes, platform = extract_code_and_platform(sender, subj, body_txt)
                                if codes:
                                    try:
                                        imap.logout()
                                    except Exception:
                                        pass
                                    return True, "ACTIVE", codes, platform
            except Exception:
                continue
        try:
            imap.logout()
        except Exception:
            pass
        return True, "ACTIVE", [], "?"
    except imaplib.IMAP4.error as e:
        err_msg = str(e)[:120]
        return False, f"Gmail লগইন ব্যর্থ ({err_msg})", [], "?"
    except Exception as e:
        return False, f"Gmail কানেকশন এরর: {str(e)[:120]}", [], "?"


def request_outlook_token(refresh_token: str, client_id: str, scope: str | None = None):
    token_url = "https://login.microsoftonline.com/consumers/oauth2/v2.0/token"
    data_dict = {
        "client_id": client_id,
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }
    if scope:
        data_dict["scope"] = scope
    payload = urllib.parse.urlencode(data_dict).encode("utf-8")
    req = urllib.request.Request(token_url, data=payload, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_outlook_graph(access_token: str, recent_only: bool = False):
    if not access_token or not isinstance(access_token, str) or len(access_token.strip()) < 10:
        return [], "?"
    headers = {
        "Authorization": f"Bearer {access_token.strip()}",
        "Accept": "application/json",
    }
    endpoints = [
        "https://graph.microsoft.com/v1.0/me/messages?$top=15&$select=subject,bodyPreview,body,from,receivedDateTime",
        "https://graph.microsoft.com/v1.0/me/mailFolders/Inbox/messages?$top=15&$select=subject,bodyPreview,body,from,receivedDateTime",
        "https://graph.microsoft.com/v1.0/me/mailFolders/JunkEmail/messages?$top=15&$select=subject,bodyPreview,body,from,receivedDateTime",
    ]
    for url in endpoints:
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                msgs = data.get("value", [])
                for msg in reversed(msgs):
                    if recent_only:
                        dt_obj = parse_iso_datetime(msg.get("receivedDateTime"))
                        if not is_within_recent_window(dt_obj):
                            continue
                    subj = msg.get("subject") or ""
                    preview = msg.get("bodyPreview") or ""
                    body_content = ((msg.get("body") or {}).get("content")) or ""
                    sender = (((msg.get("from") or {}).get("emailAddress") or {}).get("address")) or ""
                    codes, platform = extract_code_and_platform(sender, subj, f"{preview} {body_content}")
                    if codes:
                        return codes, platform
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            if e.code == 401:
                logger.debug(f"Graph 401 skipped (falling back to XOAUTH2): {err_body[:100]}")
                return [], "?"
            logger.warning(f"Graph HTTPError {e.code}: {err_body[:150]}")
            continue
        except Exception as e:
            logger.warning(f"Graph error: {e}")
            continue
    return [], "?"


def fetch_outlook_xoauth2(email_addr: str, access_token: str, recent_only: bool = False):
    if not access_token or not isinstance(access_token, str):
        return [], "?"
    auth_bytes = f"user={email_addr}\x01auth=Bearer {access_token.strip()}\x01\x01".encode("utf-8")
    for host in ["outlook.office365.com", "imap-mail.outlook.com"]:
        try:
            imap = imaplib.IMAP4_SSL(host, 993, timeout=15)
            imap.authenticate("XOAUTH2", lambda x: auth_bytes)
            for folder in ["INBOX", "Junk", "JunkEmail"]:
                try:
                    status, _ = imap.select(folder)
                    if status != "OK":
                        continue
                    st, data = imap.search(None, "ALL")
                    if st == "OK" and data and data[0]:
                        msg_ids = data[0].split()[-10:]
                        for mid in reversed(msg_ids):
                            _, msg_data = imap.fetch(mid, "(RFC822)")
                            for part in msg_data:
                                if isinstance(part, tuple):
                                    sender, subj, body_txt, dt_obj = parse_raw_rfc822(part[1])
                                    if recent_only and not is_within_recent_window(dt_obj):
                                        continue
                                    codes, platform = extract_code_and_platform(sender, subj, body_txt)
                                    if codes:
                                        try:
                                            imap.logout()
                                        except Exception:
                                            pass
                                        return codes, platform
                except Exception:
                    continue
            try:
                imap.logout()
            except Exception:
                pass
        except Exception as e:
            logger.debug(f"XOAUTH2 ({host}) skipped: {e}")
            continue
    return [], "?"


def check_outlook_oauth(email_addr: str, refresh_token: str, client_id: str, recent_only: bool = False):
    scopes_to_try = [
        "https://outlook.office.com/IMAP.AccessAsUser.All offline_access",
        "https://graph.microsoft.com/Mail.Read offline_access",
        None,
    ]
    last_err = ""
    for sc in scopes_to_try:
        try:
            body = request_outlook_token(refresh_token, client_id, scope=sc)
            access_token = body.get("access_token")
            if not access_token or not isinstance(access_token, str):
                continue

            codes, platform = [], "?"
            if sc and "outlook.office.com" in sc:
                codes, platform = fetch_outlook_xoauth2(email_addr, access_token, recent_only=recent_only)
            elif sc and "graph.microsoft.com" in sc:
                codes, platform = fetch_outlook_graph(access_token, recent_only=recent_only)
            else:
                codes, platform = fetch_outlook_xoauth2(email_addr, access_token, recent_only=recent_only)
                if not codes:
                    codes, platform = fetch_outlook_graph(access_token, recent_only=recent_only)

            if codes:
                return True, "ACTIVE", codes, platform
            last_err = "OK_NO_CODE"
        except urllib.error.HTTPError as e:
            err_text = e.read().decode("utf-8", errors="ignore")
            dead_markers = ["invalid_grant", "interaction_required", "expired", "revoked"]
            if any(m.lower() in err_text.lower() for m in dead_markers):
                if sc is None:
                    last_err = "OAuth রিফ্রেশ টোকেন নষ্ট বা মেয়াদোত্তীর্ণ"
                continue
            last_err = f"OAuth এরর: {err_text[:120]}"
        except Exception as e:
            logger.debug(f"Outlook OAuth Exception (scope={sc}): {e}")
            last_err = f"কানেকশন এরর: {str(e)[:120]}"

    if last_err == "OK_NO_CODE":
        return True, "ACTIVE", [], "?"
    if last_err:
        return False, last_err, [], "?"
    return False, "OAuth রিফ্রেশ টোকেন নষ্ট বা মেয়াদোত্তীর্ণ", [], "?"


def inspect_mail_line(raw_line: str, provider: str | None = None, recent_only: bool = False):
    raw = (raw_line or "").strip()
    sep = "|" if "|" in raw else (":" if ":" in raw else "|")
    parts = [p.strip() for p in raw.split(sep)]
    email_addr = parts[0]
    prov = detect_provider_from_line(raw, provider)

    if prov == "gmail":
        if len(parts) >= 2 and parts[1]:
            app_pass = parts[1].replace(" ", "")
            return check_gmail_imap(email_addr, app_pass, recent_only=recent_only)
        return False, "Gmail নিয়ম: user@gmail.com|app_password", [], "?"

    if len(parts) == 3 and parts[1] and parts[2]:
        return check_outlook_oauth(email_addr, parts[1], parts[2], recent_only=recent_only)

    if len(parts) >= 4 and parts[2] and parts[3]:
        return check_outlook_oauth(email_addr, parts[2], parts[3], recent_only=recent_only)

    return False, "সঠিক নিয়ম: email|refresh_token|client_id অথবা gmail|app_password", [], "?"


def inspect_account_line(raw_line: str, provider: str | None = None, recent_only: bool = False):
    return inspect_mail_line(raw_line, provider=provider, recent_only=recent_only)


def build_bottom_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [
                KeyboardButton("📧 Hotmail / Outlook"),
                KeyboardButton("✉️ Gmail"),
            ],
            [
                KeyboardButton("💎 Plans & Trial"),
                KeyboardButton("💾 Saved Accounts"),
            ],
            [
                KeyboardButton("📜 Commands / Help"),
                KeyboardButton("🆘 Help Line"),
            ],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def build_locked_upgrade_keyboard(user_id: int | None = None) -> InlineKeyboardMarkup:
    if user_id is not None and (is_admin_user(user_id) or is_manually_added_user(user_id)):
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("🆘 Help Line", callback_data="menu_support")],
        ])
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🎁 7-Day Trial", callback_data="start_trial_7"),
            InlineKeyboardButton("💎 Buy Premium", callback_data="open_plans"),
        ],
        [
            InlineKeyboardButton("🆘 Help Line", callback_data="menu_support"),
        ],
    ])


def build_payment_methods_keyboard(plan_key: str) -> InlineKeyboardMarkup:
    stars_amt = get_plan_stars_amount(plan_key)
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🟡 Binance UID", callback_data=f"pay_binance_{plan_key}"),
            InlineKeyboardButton(f"⭐ Direct Stars ({stars_amt}★)", callback_data=f"pay_stars_{plan_key}"),
        ],
        [
            InlineKeyboardButton("💖 bKash", callback_data=f"pay_bkash_{plan_key}"),
            InlineKeyboardButton("🧡 Nagad", callback_data=f"pay_nagad_{plan_key}"),
        ],
        [
            InlineKeyboardButton("⬅️ Back to Plans", callback_data="open_plans"),
        ],
    ])


def build_invoice_approval_keyboard(inv_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Approve", callback_data=f"inv_app_{inv_id}"),
            InlineKeyboardButton("❌ Reject", callback_data=f"inv_rej_{inv_id}"),
        ],
    ])


def build_users_overview_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("👥 Total Users", callback_data="adm_users_total"),
            InlineKeyboardButton("🚫 Blocked Users", callback_data="adm_users_blocked"),
        ],
        [
            InlineKeyboardButton("💎 Sub Users", callback_data="adm_users_sub"),
        ],
    ])


def build_blocked_users_keyboard(blocked_uids: list[int]) -> InlineKeyboardMarkup:
    rows = []
    for uid in blocked_uids[:20]:
        rows.append([
            InlineKeyboardButton(
                f"Remove from Block • {uid}",
                callback_data=f"adm_unblock_{uid}",
            )
        ])
    rows.append([InlineKeyboardButton("⬅️ Back to Overview", callback_data="adm_users_overview")])
    return InlineKeyboardMarkup(rows)


def build_user_detail_list_keyboard(uids: list[int], mode: str) -> InlineKeyboardMarkup:
    rows = []
    for uid in uids[:15]:
        if mode == "sub":
            rows.append([
                InlineKeyboardButton(f"🚫 Remove Sub • {uid}", callback_data=f"adm_remsub_{uid}"),
                InlineKeyboardButton(f"⛔ Block • {uid}", callback_data=f"adm_block_{uid}"),
            ])
        else:
            rows.append([
                InlineKeyboardButton(f"⛔ Block • {uid}", callback_data=f"adm_block_{uid}"),
            ])
    rows.append([InlineKeyboardButton("⬅️ Back to Overview", callback_data="adm_users_overview")])
    return InlineKeyboardMarkup(rows)


def build_hotmail_hub_keyboard(user_id: int) -> InlineKeyboardMarkup:
    bulk_label = "📦 Bulk Mail" if is_section_unlocked(user_id, "bulk") else "🔒 Bulk Mail"
    single_label = "✉️ Single Mail" if is_section_unlocked(user_id, "single") else "🔒 Single Mail"
    rows = [
        [
            InlineKeyboardButton(bulk_label, callback_data="sec_bulk"),
            InlineKeyboardButton(single_label, callback_data="sec_single"),
        ],
        [
            InlineKeyboardButton("⚡ One Time Use", callback_data="sec_onetime"),
        ],
    ]
    if not is_admin_user(user_id) and not is_manually_added_user(user_id):
        rows[-1].append(InlineKeyboardButton("💎 Plans & Trial", callback_data="open_plans"))
    return InlineKeyboardMarkup(rows)


def build_mail_action_rows_for_user(uname: str) -> list[list[InlineKeyboardButton]]:
    clean_u = str(uname or "").strip()
    if not clean_u:
        return []
    return [
        [InlineKeyboardButton(f"⚡ Code Option • {clean_u}"[:36], callback_data=f"codeu_{clean_u}")],
        [
            InlineKeyboardButton(f"⚡ {clean_u}"[:22], callback_data=f"codeu_{clean_u}"),
            InlineKeyboardButton(f"🔐 {clean_u}"[:22], callback_data=f"acc_{clean_u}"),
            InlineKeyboardButton("✏️", callback_data=f"edit_u_{clean_u}"),
            InlineKeyboardButton("🗑️ Delete", callback_data=f"delu_{clean_u}"),
        ],
    ]


def build_single_mail_section_keyboard(hotmail_mails: list, user_id: int | None = None) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for item in hotmail_mails[:10]:
        uname = str(item.get("username") or "").strip()
        if not uname:
            continue
        rows.extend(build_mail_action_rows_for_user(uname))

    action_row = [InlineKeyboardButton("⚡ One Time Use", callback_data="sec_onetime")]
    if user_id is None or (not is_admin_user(user_id) and not is_manually_added_user(user_id)):
        action_row.append(InlineKeyboardButton("💎 Plans & Trial", callback_data="open_plans"))
    rows.append(action_row)
    return InlineKeyboardMarkup(rows)


def build_unsaved_mail_keyboard(rec_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("💾 Save", callback_data=f"save_{rec_id}"),
            InlineKeyboardButton("🗑️ Remove", callback_data=f"rem_{rec_id}"),
        ],
        [
            InlineKeyboardButton("🔄 Refresh", callback_data=f"ref_{rec_id}"),
        ],
    ])


def build_onetime_mail_keyboard(rec_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔄 Refresh", callback_data=f"ref_{rec_id}"),
            InlineKeyboardButton("🗑️ Remove", callback_data=f"rem_{rec_id}"),
        ],
    ])


def build_bulk_mail_keyboard(bulk_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("💾 Save", callback_data=f"bsave_{bulk_id}"),
            InlineKeyboardButton("🔄 Refresh", callback_data=f"bref_{bulk_id}"),
            InlineKeyboardButton("🗑️ Delete", callback_data=f"bdel_{bulk_id}"),
        ],
    ])


def build_saved_mail_keyboard(rec_id: str, username: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔄 Refresh", callback_data=f"ref_{rec_id}"),
            InlineKeyboardButton("🔐 Access Details", callback_data=f"acc_{username}"),
        ],
        [
            InlineKeyboardButton("✏️ Edit Username", callback_data=f"edit_u_{username}"),
            InlineKeyboardButton("🗑️ Delete", callback_data=f"delu_{username}"),
        ],
    ])


def build_access_card_keyboard(username: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✏️ Edit Username", callback_data=f"edit_u_{username}"),
            InlineKeyboardButton("🗑️ Delete", callback_data=f"delu_{username}"),
        ],
    ])


def build_saved_category_keyboard(hm_count: int, gm_count: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(f"📧 Hotmail / Outlook ({hm_count})", callback_data="saved_cat_hotmail"),
            InlineKeyboardButton(f"✉️ Gmail ({gm_count})", callback_data="saved_cat_gmail"),
        ],
    ])


def build_saved_list_keyboard(mails: list, back_to_categories: bool = False) -> InlineKeyboardMarkup | None:
    rows: list[list[InlineKeyboardButton]] = []
    for item in mails[:10]:
        uname = str(item.get("username") or "").strip()
        if not uname:
            continue
        rows.extend(build_mail_action_rows_for_user(uname))
    if back_to_categories:
        rows.append([InlineKeyboardButton("⬅️ সেকশন পরিবর্তন করুন", callback_data="saved_cat_menu")])
    return InlineKeyboardMarkup(rows) if rows else None


def get_support_user_display(user=None) -> str:
    if SUPPORT_USERNAME:
        return f"@{SUPPORT_USERNAME}"
    return "সেট করা নেই"


def get_support_name_display(user=None) -> str:
    full_env = f"{SUPPORT_FIRST_NAME} {SUPPORT_LAST_NAME}".strip()
    if full_env and full_env != "Support":
        return full_env
    return SUPPORT_FIRST_NAME


def format_support_note_text(user=None) -> str:
    uname_disp = get_support_user_display(user)
    name_disp = get_support_name_display(user)
    lines = [
        "🆘 **PREMIUM HELP LINE**",
        "━━━━━━━━━━━━━━━━━━━━",
        f"• **Bot:** **{BOT_NAME}**",
        f"• **Admin / Contact:** `{uname_disp}`",
        f"• **Name:** **{name_disp}**",
    ]
    if SUPPORT_PHONE:
        lines.append(f"• **Phone:** `{SUPPORT_PHONE}`")
    lines.extend([
        "━━━━━━━━━━━━━━━━━━━━",
        "**পেমেন্ট, সাবস্ক্রিপশন বা যেকোনো প্রয়োজনে সরাসরি যোগাযোগ করুন।**",
    ])
    return "\n".join(lines)


def format_commands_help_card(user=None, is_admin: bool = False) -> str:
    uname_disp = get_support_user_display(user)
    base = (
        "📜 **COMMANDS & GUIDE**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• **Bot:** **{BOT_NAME}**\n"
        f"• **Help Line:** `{uname_disp}`\n"
        f"• **USD Rate:** `1 USD = {USD_RATE:g} BDT`\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "• `/start` — মেইন মেনু চালু করে\n"
        "• `/plans` — Free, 7-Day Trial ও Premium প্ল্যান দেখায়\n"
        "• `/stats` — আপনার বর্তমান প্ল্যান ও মেইল কাউন্টার দেখায়\n"
        "• `/saved` — আপনার সেভ করা মেইল দেখায়\n"
        "• `/code <user>` — সেভ মেইলের OTP আনে (`/code x1`)\n"
        "• `/edituser <old> <new>` — ইউজারনেম বদলায়\n"
        "• `/del <user>` — সেভ মেইল ডিলিট করে\n"
        "• `/check` — সেভ মেইল সচল কি না চেক করে\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "**কোনো প্রয়োজন বা দরকার হলে এখানে নক দিন।**"
    )
    if not is_admin:
        return base

    return (
        f"{base}\n\n"
        "🛡️ **ADMIN COMMANDS**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "• `/add <user_id...>` — ইউজার অ্যাক্সেস যুক্ত করে (প্ল্যান লিস্ট ছাড়া)\n"
        "• `/remove <user_id...>` — ইউজার অ্যাক্সেস রিমুভ করে\n"
        "• `/removesub <user_id>` — ইউজারের সাবস্ক্রিপশন বাতিল করে\n"
        "• `/block <user_id>` — ইউজারকে ব্লক করে\n"
        "• `/unblock <user_id>` — ইউজারকে আনব্লক করে\n"
        "• `/broadcast <news/msg>` — সবাইকে খবর বা নিউজ পাঠায়\n"
        "• `/users` — টোটাল ইউজার ও প্ল্যান ব্রেকডাউন দেখায়\n"
        "• Invoice চ্যানেলে **Approve / Reject** বাটনে ক্লিক করে প্ল্যান চালু/বাতিল করুন।"
    )


def format_main_menu_card(
    user_id: int,
    total: int,
    title: str = "Mail inbox bot",
    user=None,
    is_first_time: bool = False,
) -> str:
    uname_disp = get_support_user_display(user)
    user_name = get_user_display_name(user)
    plan_info = get_effective_plan(user_id)

    if plan_info.get("is_admin"):
        plan_badge = "Admin Access (No Sub Needed)"
    elif plan_info["plan"] == "added_unlimited":
        plan_badge = "Added Access"
    elif plan_info["plan"] == "trial_7":
        plan_badge = f"7-Day Trial (Day {plan_info['day_number']}/7)"
    elif plan_info["expires_at"]:
        rem_days = max(1, int((plan_info["expires_at"] - time.time()) // 86400) + 1)
        plan_badge = f"{plan_info['label']} ({rem_days}d left)"
    else:
        plan_badge = plan_info["label"]

    welcome_prefix = f"👋 স্বাগতম, **{user_name}**!\n\n" if is_first_time else f"👤 **User:** **{user_name}**\n"

    lines = [
        f"{welcome_prefix}👑 **{title}**",
        "━━━━━━━━━━━━━━━━━━━━",
        f"• **Bot Name:** **{BOT_NAME}**",
        f"• **Active Plan:** `{plan_badge}`",
        f"• **Help Line:** `{uname_disp}`",
        f"• **Saved Mails:** **{total}** টি",
        "━━━━━━━━━━━━━━━━━━━━",
        "• **Hotmail/Outlook:** `mail|refresh_token|client_id`",
        "• **Gmail:** `user@gmail.com|app_password`",
    ]
    if not plan_info.get("is_admin") and not plan_info["is_added_user"]:
        lines.append(f"• **15-Day / 30-Day:** `${PRICE_15_DAYS:.2f}` / `${PRICE_30_DAYS:.2f}` (`1$ = {USD_RATE:g} ৳`)")
    lines.extend([
        "━━━━━━━━━━━━━━━━━━━━",
        "**কোনো প্রয়োজন বা দরকার হলে এখানে নক দিন।**",
    ])
    return "\n".join(lines)


def format_admin_or_added_plan_notice(user_id: int) -> str:
    user_mails = get_all_saved_mails(owner_id=user_id)
    if is_admin_user(user_id):
        return (
            "🛡️ **ADMIN ACCESS**\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"• **Bot Name:** **{BOT_NAME}**\n"
            "• **Status:** `Admin (No Subscription Required)`\n"
            f"• **Saved Mails:** **{len(user_mails)}** টি\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "অ্যাডমিন অ্যাকাউন্টে কোনো সাবস্ক্রিপশন বা ট্রায়ালের প্রয়োজন নেই; সব ফিচার আনলিমিটেড চালু আছে।"
        )
    return (
        "👑 **ADDED ACCESS**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• **Bot Name:** **{BOT_NAME}**\n"
        "• **Status:** `Active Access`\n"
        f"• **Saved Mails:** **{len(user_mails)}** টি\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "আপনার অ্যাকাউন্টে সরাসরি অ্যাক্সেস চালু আছে; কোনো প্ল্যান কেনার প্রয়োজন নেই।"
    )


def format_free_plan_box(plan_info: dict) -> str:
    active_mark = " (Current)" if plan_info["plan"] == "free" else ""
    return (
        f"🆓 **PLAN 1: FREE PLAN{active_mark}**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "• **Price:** `Free`\n"
        "• **Hotmail / Outlook:** `One Time Use` ও নির্ধারিত ফ্রি সেকশন\n"
        "• **Saved Mail Limit:** `লক (সেভ করা যাবে না)`\n"
        "• **Bulk Mail & Gmail:** `লক (আপগ্রেড প্রয়োজন)`"
    )


def format_trial_plan_box(plan_info: dict) -> str:
    active_mark = " (Active)" if plan_info["plan"] == "trial_7" else ""
    return (
        f"🎁 **PLAN 2: 7-DAY TRIAL (AUTO){active_mark}**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "• **Duration:** `৭ দিন (অটোমেটিক)`\n"
        "• **Saved Limit:** `১০টি Hotmail/Outlook + ৩টি Gmail`\n"
        "• **One Time OTP:** `আনলিমিটেড (Hotmail/Outlook)`\n"
        "• **Notice & Expiry:** `৬ষ্ঠ দিনে নোটিশ • ৭ দিন পর প্রিমিয়াম না নিলে সেভ মেইল অটো রিমুভ`"
    )


def format_pro15_plan_box(plan_info: dict) -> str:
    active_mark = " (Active)" if plan_info["plan"] == "pro_15" else ""
    bdt_15 = get_plan_bdt_price("pro_15")
    stars_15 = get_plan_stars_amount("pro_15")
    return (
        f"⭐ **PLAN 3: 15-DAY PLAN{active_mark}**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• **Price:** **`${PRICE_15_DAYS:.2f}`** (`{bdt_15:g} ৳` @ `{USD_RATE:g} ৳/$` • `{stars_15}★`)\n"
        "• **Saved Limit:** `২০টি Hotmail/Outlook + ১০টি Gmail`\n"
        "• **Gmail & Hotmail:** `১০টি Gmail থেকে OTP + Hotmail One Time OTP আনলিমিটেড`\n"
        "• **Bulk Mail:** `সক্রিয়`"
    )


def format_pro30_plan_box(plan_info: dict) -> str:
    active_mark = " (Active)" if plan_info["plan"] == "pro_30" else ""
    bdt_30 = get_plan_bdt_price("pro_30")
    stars_30 = get_plan_stars_amount("pro_30")
    return (
        f"👑 **PLAN 4: 30-DAY UNLIMITED PLAN{active_mark}**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• **Price:** **`${PRICE_30_DAYS:.2f}`** (`{bdt_30:g} ৳` @ `{USD_RATE:g} ৳/$` • `{stars_30}★`)\n"
        "• **Saved Limit:** `আনলিমিটেড (Hotmail/Outlook + Gmail)`\n"
        "• **OTP & Bulk:** `সবকিছু আনলিমিটেড`\n"
        "• **Priority Support:** `সক্রিয়`"
    )


def format_locked_card(section_name: str, user_id: int) -> str:
    plan_info = get_effective_plan(user_id)
    return (
        "🔒 **SECTION LOCKED**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• **Bot:** **{BOT_NAME}**\n"
        f"• **Section:** `{section_name}`\n"
        f"• **Current Plan:** `{plan_info['label']}`\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "এই সেকশনটি খুলতে **7-Day Trial** নিন অথবা **15 / 30 দিনের Premium Plan** সাবস্ক্রাইব করুন।"
    )


def format_hotmail_hub_card(total_hotmail: int, user_id: int) -> str:
    plan_info = get_effective_plan(user_id)
    return (
        "📧 **HOTMAIL / OUTLOOK**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• **Plan:** `{plan_info['label']}`\n"
        f"• **Saved Mail:** **{total_hotmail}** টি\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "• **Bulk Mail:** একসাথে অনেক মেইল দিয়ে OTP দেখুন ও Save করুন\n"
        "• **Single Mail:** সেভ মেইল বা One Time Use দিয়ে কাজ করুন"
    )


def format_gmail_section_card(gmail_mails: list) -> str:
    lines = [
        "✉️ **GMAIL**",
        "━━━━━━━━━━━━━━━━━━━━",
        f"• **Saved Gmail:** **{len(gmail_mails)}** টি",
        "━━━━━━━━━━━━━━━━━━━━",
        "• ফরম্যাট: `user@gmail.com|app_password`",
    ]
    if gmail_mails:
        lines.append("━━━━━━━━━━━━━━━━━━━━")
        for item in gmail_mails[:12]:
            uname = item.get("username", "unknown")
            addr = item.get("email", "N/A")
            lines.append(f"• 👤 `{uname}` — `{addr}`")
    return "\n".join(lines)


def format_single_mail_section_card(hotmail_mails: list) -> str:
    lines = [
        "✉️ **SINGLE MAIL**",
        "━━━━━━━━━━━━━━━━━━━━",
        f"• **Saved Mail:** **{len(hotmail_mails)}** টি",
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    if hotmail_mails:
        for item in hotmail_mails[:16]:
            uname = item.get("username", "unknown")
            addr = item.get("email", "N/A")
            lines.append(f"• 👤 `{uname}` — `{addr}`")
    else:
        lines.append("• কোনো সেভ করা মেইল নেই।")
    lines.extend([
        "━━━━━━━━━━━━━━━━━━━━",
        "• সেভ করা মেইলের বাটনে চাপুন বা মেইল পাঠিয়ে **Save** করুন।",
        "• সেভ না করে দেখতে **⚡ One Time Use** চাপুন।",
    ])
    return "\n".join(lines)


def format_onetime_section_card() -> str:
    return (
        "⚡ **ONE TIME USE (HOTMAIL / OUTLOOK ONLY)**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "• শুধুমাত্র **Hotmail / Outlook** মেইল দিয়ে কোড দেখা যাবে:\n"
        "  `mail@outlook.com|refresh_token|client_id`\n"
        "• **Gmail** এই সেকশনে সাপোর্ট করে না।"
    )


def format_bulk_section_card() -> str:
    return (
        "📦 **BULK MAIL**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "• একাধিক মেইল লাইন পেস্ট করে সেন্ড করুন:\n"
        "  `mail@outlook.com|refresh_token|client_id`\n"
        "  অথবা `user@gmail.com|app_password`\n"
        "• সাম্প্রতিক **১০ মিনিটের** নতুন কোড চেক করবে ও প্রতিটি কার্ড থেকে **Save** করতে পারবেন।"
    )


def format_mail_card(email_addr: str, codes: list, platform: str, username: str | None = None, one_time: bool = False) -> str:
    code_val = f"`{codes[0]}`" if codes else "?"
    plat_val = platform if codes and platform else "?"
    user_line = f"• **Username:** `{username}`\n" if username else ""
    mode_line = "• **Mode:** `One Time Use (Hotmail/Outlook)`\n" if one_time else ""
    footer = (
        "_One Time Use কার্ড — নতুন OTP দেখতে `Refresh` বা রিপ্লাই করুন।_"
        if one_time
        else "_Save করতে `Save` চাপুন, নতুন OTP দেখতে `Refresh` বা রিপ্লাই করুন।_"
    )
    return (
        "⚡ **OTP CODE CARD**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"{user_line}"
        f"{mode_line}"
        f"• **Email:** `{email_addr}`\n"
        f"• **Code:** {code_val}\n"
        f"• **Platform:** **{plat_val}**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"{footer}"
    )


def format_bulk_card(email_addr: str, codes: list, platform: str) -> str:
    code_val = f"`{codes[0]}`" if codes else "?"
    plat_val = platform if codes and platform else "?"
    return (
        "📦 **BULK OTP CARD**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• **Email:** `{email_addr}`\n"
        f"• **Code:** {code_val}\n"
        f"• **Platform:** **{plat_val}**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "_সেভ করতে `Save` চাপুন, নতুন কোড এলে `Refresh` চাপুন বা রিপ্লাই দিন।_"
    )


def format_access_details_card(item: dict) -> str:
    uname = item.get("username", "unknown")
    email_addr = item.get("email", "N/A")
    raw_val = item.get("raw") or "সংরক্ষিত নেই"
    return (
        "🔐 **ACCESS DETAILS**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• **Username:** `{uname}`\n"
        f"• **Email:** `{email_addr}`\n"
        f"• **Access:** `{raw_val}`"
    )


def format_check_all_card(mails: list) -> str:
    lines = [
        "🔍 **CHECK ALL**",
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    for item in mails:
        email_addr = item.get("email", "")
        uname = item.get("username", "unknown")
        prov = get_account_provider(item)
        ok, reason, _, _ = inspect_mail_line(item.get("raw", ""), provider=prov, recent_only=False)
        if ok:
            lines.append(f"• ✅ `{uname}` — সচল (`{email_addr}`)")
        else:
            lines.append(f"• ⚠️ `{uname}` — নষ্ট (`{email_addr}` — {reason[:32]})")
    return "\n".join(lines)


def format_payment_instructions(method_code: str, plan_key: str) -> tuple[str, str]:
    usd_amt = get_plan_usd_price(plan_key)
    bdt_amt = get_plan_bdt_price(plan_key)
    plan_label = "15-Day Plan" if plan_key == "pro_15" else "30-Day Unlimited Plan"

    if method_code == "bkash":
        acc_line = f"`{BKASH_NUMBER}`" if BKASH_NUMBER else "`সেট করা নেই`"
        msg = (
            "💖 **BKASH PAYMENT**\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"• **Bot:** **{BOT_NAME}**\n"
            f"• **Plan:** **{plan_label}**\n"
            f"• **Amount:** **`${usd_amt:.2f}`** (`{bdt_amt:g} ৳` @ `{USD_RATE:g} ৳/$`)\n"
            f"• **bKash Number:** {acc_line}\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "পেমেন্ট করে **Screenshot** পাঠান।"
        )
        return "bKash", msg

    if method_code == "nagad":
        acc_line = f"`{NAGAD_NUMBER}`" if NAGAD_NUMBER else "`সেট করা নেই`"
        msg = (
            "🧡 **NAGAD PAYMENT**\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"• **Bot:** **{BOT_NAME}**\n"
            f"• **Plan:** **{plan_label}**\n"
            f"• **Amount:** **`${usd_amt:.2f}`** (`{bdt_amt:g} ৳` @ `{USD_RATE:g} ৳/$`)\n"
            f"• **Nagad Number:** {acc_line}\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "পেমেন্ট করে **Screenshot** পাঠান।"
        )
        return "Nagad", msg

    acc_line = f"`{BINANCE_UID}`" if BINANCE_UID else "`সেট করা নেই`"
    msg = (
        "🟡 **BINANCE PAYMENT**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• **Bot:** **{BOT_NAME}**\n"
        f"• **Plan:** **{plan_label}**\n"
        f"• **Amount:** **`${usd_amt:.2f}`** (`{bdt_amt:g} ৳` @ `{USD_RATE:g} ৳/$`)\n"
        f"• **Binance UID:** {acc_line}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "পেমেন্ট করে **Screenshot** পাঠান।"
    )
    return "Binance UID", msg


def get_users_stats_snapshot() -> dict:
    known_map = load_json(KNOWN_USERS_FILE, {"users": {}}).get("users", {})
    allowed_set = set(int(x) for x in load_json(USERS_FILE, {"allowed_users": []}).get("allowed_users", []) if str(x).isdigit())
    blocked_set = set(int(x) for x in load_json(BLOCKED_USERS_FILE, {"blocked_users": []}).get("blocked_users", []) if str(x).isdigit())
    subs_map = load_json(SUBS_FILE, {"users": {}}).get("users", {})

    all_uids: set[int] = set()
    for k in known_map.keys():
        if str(k).isdigit():
            all_uids.add(int(k))
    for k in subs_map.keys():
        if str(k).isdigit():
            all_uids.add(int(k))
    all_uids.update(allowed_set)
    all_uids.update(blocked_set)
    if ADMIN_ID != 0:
        all_uids.discard(int(ADMIN_ID))

    sub_uids: list[int] = []
    added_uids: list[int] = []
    trial_uids: list[int] = []
    free_uids: list[int] = []

    now = time.time()
    for uid in sorted(all_uids):
        sub = get_user_sub(uid)
        has_active_paid = bool(
            sub and sub.get("plan") in ("pro_15", "pro_30") and float(sub.get("expires_at") or 0) > now
        )
        has_active_trial = bool(
            sub and sub.get("plan") == "trial_7" and float(sub.get("expires_at") or 0) > now
        )

        if has_active_paid:
            sub_uids.append(uid)
        elif has_active_trial:
            trial_uids.append(uid)
        elif uid in allowed_set:
            added_uids.append(uid)
        else:
            free_uids.append(uid)

    return {
        "all_uids": sorted(all_uids),
        "sub_uids": sub_uids,
        "added_uids": added_uids,
        "trial_uids": trial_uids,
        "free_uids": free_uids,
        "blocked_uids": sorted(blocked_set),
    }


def format_users_overview_text() -> str:
    snap = get_users_stats_snapshot()
    return (
        "👥 **USERS OVERVIEW**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• **Bot:** **{BOT_NAME}**\n"
        f"• **Total Users:** **{len(snap['all_uids'])}** জন\n"
        f"• **Subscription নেওয়া:** **{len(snap['sub_uids'])}** জন\n"
        f"• **নিজে Add করা (Sub ছাড়া):** **{len(snap['added_uids'])}** জন\n"
        f"• **Free Trial ইউজ করছে:** **{len(snap['trial_uids'])}** জন\n"
        f"• **Full Free ইউজ করছে:** **{len(snap['free_uids'])}** জন\n"
        f"• **Blocked Users:** **{len(snap['blocked_uids'])}** জন"
    )


def format_blocked_users_list_text() -> str:
    snap = get_users_stats_snapshot()
    blocked = snap["blocked_uids"]
    if not blocked:
        return (
            "🚫 **BLOCKED USERS**\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "বর্তমানে কোনো ব্লকড ইউজার নেই।"
        )
    lines = [
        "🚫 **BLOCKED USERS**",
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    for uid in blocked[:20]:
        meta = get_known_user_meta(uid)
        lines.append(
            f"• **User ID:** `{meta['user_id']}`\n"
            f"  **Username:** `{meta['username']}`\n"
            f"  **Name:** **{meta['name']}**"
        )
    return "\n".join(lines)


def format_user_group_list_text(title: str, uids: list[int], tag_label: str) -> str:
    if not uids:
        return (
            f"{title}\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "এই ক্যাটাগরিতে কোনো ইউজার নেই।"
        )
    lines = [
        title,
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    for uid in uids[:15]:
        meta = get_known_user_meta(uid)
        lines.append(
            f"• **User ID:** `{meta['user_id']}` | `{tag_label}`\n"
            f"  **Username:** `{meta['username']}`\n"
            f"  **Name:** **{meta['name']}**"
        )
    return "\n".join(lines)


async def send_support_contact(target_message, user=None):
    uname_disp = f"@{SUPPORT_USERNAME}" if SUPPORT_USERNAME else "সেট করা নেই"
    first_name = SUPPORT_FIRST_NAME or "Support"
    last_name = SUPPORT_LAST_NAME or ""

    if SUPPORT_PHONE:
        try:
            await target_message.reply_contact(
                phone_number=SUPPORT_PHONE,
                first_name=first_name,
                last_name=last_name or None,
                reply_markup=build_bottom_reply_keyboard(),
            )
        except Exception as e:
            logger.warning(f"Failed to send contact card: {e}")

    kb_rows = []
    if SUPPORT_USERNAME:
        kb_rows.append([InlineKeyboardButton(f"💬 Message {uname_disp}", url=f"https://t.me/{SUPPORT_USERNAME}")])

    await target_message.reply_text(
        format_support_note_text(user),
        reply_markup=InlineKeyboardMarkup(kb_rows) if kb_rows else build_bottom_reply_keyboard(),
        disable_web_page_preview=True,
        parse_mode="Markdown",
    )


async def check_and_enforce_trial_lifecycle(bot, user_id: int):
    uid = int(user_id)
    if is_admin_user(uid) or is_manually_added_user(uid):
        return

    sub = get_user_sub(uid)
    if not sub or sub.get("plan") != "trial_7":
        return

    now = time.time()
    started_at = float(sub.get("started_at") or now)
    expires_at = float(sub.get("expires_at") or 0)
    elapsed_days = int((now - started_at) // 86400) + 1

    if now < expires_at and elapsed_days >= TRIAL_NOTICE_DAY and not sub.get("notice_sent"):
        sub["notice_sent"] = True
        save_user_sub(uid, sub)
        try:
            await bot.send_message(
                chat_id=uid,
                text=(
                    "⚠️ **৭ দিনের ট্রায়াল নোটিশ (৬ষ্ঠ দিন):**\n"
                    "আপনার 7-Day Trial শেষ হতে আর অল্প সময় বাকি।\n"
                    "৭ দিন শেষ হলে প্রিমিয়াম না নিলে আপনার সেভ করা মেইলগুলো **অটো রিমুভ** হয়ে যাবে।"
                ),
                reply_markup=build_locked_upgrade_keyboard(uid),
                parse_mode="Markdown",
            )
        except Exception as e:
            logger.warning(f"Trial day-6 notice failed for {uid}: {e}")

    if now >= expires_at:
        removed_count = delete_user_saved_mails(uid)
        sub["plan"] = "free"
        sub["expired_at"] = now
        save_user_sub(uid, sub)
        try:
            await bot.send_message(
                chat_id=uid,
                text=(
                    "⏰ **৭ দিনের ট্রায়াল শেষ হয়েছে:**\n"
                    f"আপনার **{removed_count}** টি সেভ করা মেইল অটো রিমুভ করা হয়েছে।\n"
                    "বটের পূর্ণ অ্যাক্সেস পেতে **15-Day** বা **30-Day Premium Plan** নিন।"
                ),
                reply_markup=build_locked_upgrade_keyboard(uid),
                parse_mode="Markdown",
            )
        except Exception as e:
            logger.warning(f"Trial expiry notice failed for {uid}: {e}")


async def send_plans_menu(target_message, user_id: int):
    uid = int(user_id)
    if is_admin_user(uid) or is_manually_added_user(uid):
        await target_message.reply_text(
            format_admin_or_added_plan_notice(uid),
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🆘 Help Line", callback_data="menu_support")]]),
            parse_mode="Markdown",
        )
        return

    plan_info = get_effective_plan(uid)
    bdt_15 = get_plan_bdt_price("pro_15")
    bdt_30 = get_plan_bdt_price("pro_30")

    await target_message.reply_text(
        format_free_plan_box(plan_info),
        parse_mode="Markdown",
    )

    trial_kb_rows = []
    if plan_info["plan"] == "free" and not plan_info.get("trial_used"):
        trial_kb_rows.append([InlineKeyboardButton("🎁 Activate 7-Day Trial", callback_data="start_trial_7")])
    await target_message.reply_text(
        format_trial_plan_box(plan_info),
        reply_markup=InlineKeyboardMarkup(trial_kb_rows) if trial_kb_rows else None,
        parse_mode="Markdown",
    )

    await target_message.reply_text(
        format_pro15_plan_box(plan_info),
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(f"⭐ Buy 15-Day (${PRICE_15_DAYS:.2f} / {bdt_15:g}৳)", callback_data="choose_plan_pro_15")],
        ]),
        parse_mode="Markdown",
    )

    await target_message.reply_text(
        format_pro30_plan_box(plan_info),
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(f"👑 Buy 30-Day (${PRICE_30_DAYS:.2f} / {bdt_30:g}৳)", callback_data="choose_plan_pro_30")],
            [InlineKeyboardButton("🆘 Help Line", callback_data="menu_support")],
        ]),
        parse_mode="Markdown",
    )


async def send_hotmail_hub(target_message, uid: int):
    if not is_section_unlocked(uid, "hotmail_hub"):
        await target_message.reply_text(
            format_locked_card("Hotmail / Outlook", uid),
            reply_markup=build_locked_upgrade_keyboard(uid),
            parse_mode="Markdown",
        )
        return
    active_section[uid] = "hotmail_hub"
    hotmail_mails = get_hotmail_saved_mails(owner_id=uid)
    await target_message.reply_text(
        format_hotmail_hub_card(len(hotmail_mails), uid),
        reply_markup=build_hotmail_hub_keyboard(uid),
        parse_mode="Markdown",
    )


async def send_gmail_section(target_message, uid: int):
    if not is_section_unlocked(uid, "gmail"):
        await target_message.reply_text(
            format_locked_card("Gmail", uid),
            reply_markup=build_locked_upgrade_keyboard(uid),
            parse_mode="Markdown",
        )
        return
    active_section[uid] = "gmail"
    gmail_mails = get_gmail_saved_mails(owner_id=uid)
    kb = build_saved_list_keyboard(gmail_mails)
    await target_message.reply_text(
        format_gmail_section_card(gmail_mails),
        reply_markup=kb or build_bottom_reply_keyboard(),
        parse_mode="Markdown",
    )


async def send_single_mail_section(target_message, uid: int):
    if not is_section_unlocked(uid, "single"):
        await target_message.reply_text(
            format_locked_card("Single Mail", uid),
            reply_markup=build_locked_upgrade_keyboard(uid),
            parse_mode="Markdown",
        )
        return
    active_section[uid] = "single"
    hotmail_mails = get_hotmail_saved_mails(owner_id=uid)
    await target_message.reply_text(
        format_single_mail_section_card(hotmail_mails),
        reply_markup=build_single_mail_section_keyboard(hotmail_mails, user_id=uid),
        parse_mode="Markdown",
    )


async def send_onetime_section(target_message, uid: int):
    active_section[uid] = "onetime"
    await target_message.reply_text(
        format_onetime_section_card(),
        reply_markup=build_bottom_reply_keyboard(),
        parse_mode="Markdown",
    )


async def send_bulk_section(target_message, uid: int):
    if not is_section_unlocked(uid, "bulk"):
        await target_message.reply_text(
            format_locked_card("Bulk Mail", uid),
            reply_markup=build_locked_upgrade_keyboard(uid),
            parse_mode="Markdown",
        )
        return
    active_section[uid] = "bulk"
    await target_message.reply_text(
        format_bulk_section_card(),
        reply_markup=build_bottom_reply_keyboard(),
        parse_mode="Markdown",
    )


def format_saved_category_chooser_text(hm_count: int, gm_count: int) -> str:
    return (
        "📂 **SAVED ACCOUNTS**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• **Hotmail / Outlook:** **{hm_count}** টি\n"
        f"• **Gmail:** **{gm_count}** টি\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "**কোন সেকশন দেখতে চাচ্ছেন?**"
    )


def format_saved_summary_text(mails: list, category_label: str | None = None) -> str:
    total = len(mails)
    header_title = f"📂 **SAVED {category_label.upper()}**" if category_label else "📂 **SAVED ACCOUNTS**"
    if not mails:
        empty_label = f"{category_label} " if category_label else ""
        return (
            f"{header_title}\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"• **Saved {empty_label}Mail:** **0** টি\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "কোনো মেইল সেভ করা নেই।"
        )

    lines = [
        header_title,
        "━━━━━━━━━━━━━━━━━━━━",
        f"• **Saved Mail:** **{total}** টি",
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    for item in mails:
        uname = item.get("username", "unknown")
        addr = item.get("email", "N/A")
        lines.append(f"• 👤 `{uname}` — `{addr}`")
    lines.extend([
        "━━━━━━━━━━━━━━━━━━━━",
        "• `/code <user>` — যেমন: `/code x1`",
        "• `/del <user>` — যেমন: `/del x1`",
        "• `/edituser <old> <new>` — `/edituser x1 x2`",
    ])
    return "\n".join(lines)


async def send_saved_category_menu(target_message, uid: int):
    active_section[uid] = "saved_menu"
    all_mails = get_all_saved_mails(owner_id=uid)
    hm_count = len(get_hotmail_saved_mails(all_mails))
    gm_count = len(get_gmail_saved_mails(all_mails))
    await target_message.reply_text(
        format_saved_category_chooser_text(hm_count, gm_count),
        reply_markup=build_saved_category_keyboard(hm_count, gm_count),
        parse_mode="Markdown",
    )


async def send_saved_by_category(target_message, uid: int, category: str, edit_existing: bool = False):
    all_mails = get_all_saved_mails(owner_id=uid)
    if category == "gmail":
        active_section[uid] = "saved_gmail"
        filtered = get_gmail_saved_mails(all_mails)
        cat_label = "Gmail"
    else:
        active_section[uid] = "saved_hotmail"
        filtered = get_hotmail_saved_mails(all_mails)
        cat_label = "Hotmail / Outlook"

    text_body = format_saved_summary_text(filtered, category_label=cat_label)
    markup = build_saved_list_keyboard(filtered, back_to_categories=True)
    if edit_existing:
        try:
            await target_message.edit_text(text_body, reply_markup=markup, parse_mode="Markdown")
            return
        except Exception:
            pass
    await target_message.reply_text(text_body, reply_markup=markup, parse_mode="Markdown")


async def open_saved_account_by_username(target_message, uid: int, username: str):
    item = get_mail_by_username(username, owner_id=uid)
    if not item:
        await target_message.reply_text(
            f"❌ `{username}` নামে কোনো অ্যাকাউন্ট পাওয়া যায়নি। `/saved` লিখে সেভ করা ইউজারনেম দেখুন।",
            parse_mode="Markdown",
        )
        return

    uname = item.get("username", username)
    prov = get_account_provider(item)
    ok, reason, codes, platform = inspect_mail_line(item.get("raw", ""), provider=prov, recent_only=False)
    email_addr = item.get("email", "")

    if not ok:
        await target_message.reply_text(
            f"❌ `{email_addr}` (`{uname}`) — {reason}\nCode: ?",
            parse_mode="Markdown",
        )
        return

    rec_id = f"{uid}_saved_{uname}_{abs(hash(item.get('raw', ''))) % 100000}"
    temp_records[rec_id] = {
        "email": email_addr,
        "raw": item.get("raw", ""),
        "codes": codes,
        "platform": platform,
        "provider": prov,
        "username": uname,
        "owner_id": uid,
        "saved": True,
        "one_time": False,
    }
    card_text = format_mail_card(email_addr, codes, platform, username=uname, one_time=False)
    keyboard = build_saved_mail_keyboard(rec_id, uname)
    card_msg = await target_message.reply_text(card_text, reply_markup=keyboard, parse_mode="Markdown")
    message_to_rec_id[card_msg.message_id] = rec_id


async def show_main_menu(
    target_message,
    uid: int,
    title: str = "Mail inbox bot",
    user=None,
    is_first_time: bool = False,
):
    active_section.pop(uid, None)
    awaiting_payment_proof.pop(uid, None)
    total = len(get_all_saved_mails(owner_id=uid))
    await target_message.reply_text(
        format_main_menu_card(uid, total, title=title, user=user, is_first_time=is_first_time),
        reply_markup=build_bottom_reply_keyboard(),
        parse_mode="Markdown",
    )


async def dispatch_invoice_to_channel(bot, inv_data: dict, photo_file_id: str | None = None, with_buttons: bool = True):
    if INVOICE_CHANNEL_ID == 0:
        logger.warning("INVOICE_CHANNEL_ID is not set in environment/GitHub Secrets.")
        return False

    inv_id = inv_data["inv_id"]
    user_id = inv_data["user_id"]
    user_mention = inv_data["user_mention"]
    plan_label = inv_data["plan_label"]
    method_label = inv_data["method_label"]
    proof_text = inv_data["proof_text"]
    usd_amt = inv_data["usd_amount"]
    bdt_amt = inv_data["bdt_amount"]

    caption = (
        "🧾 **NEW PAYMENT INVOICE**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• **Bot:** **{BOT_NAME}**\n"
        f"• **Invoice ID:** `{inv_id}`\n"
        f"• **User:** {user_mention} (`{user_id}`)\n"
        f"• **Subscription:** **{plan_label}**\n"
        f"• **Method:** **{method_label}**\n"
        f"• **Amount:** **`${usd_amt:.2f}`** (`{bdt_amt:g} ৳` @ `{USD_RATE:g} ৳/$`)\n"
        f"• **Proof:** `{proof_text}`\n"
        "━━━━━━━━━━━━━━━━━━━━"
    )
    if with_buttons:
        caption += "\nনিচের বাটন থেকে **Approve** বা **Reject** করুন।"

    markup = build_invoice_approval_keyboard(inv_id) if with_buttons else None

    try:
        if photo_file_id:
            await bot.send_photo(
                chat_id=INVOICE_CHANNEL_ID,
                photo=photo_file_id,
                caption=caption,
                reply_markup=markup,
                parse_mode="Markdown",
            )
        else:
            await bot.send_message(
                chat_id=INVOICE_CHANNEL_ID,
                text=caption,
                reply_markup=markup,
                parse_mode="Markdown",
            )
        return True
    except Exception as e:
        logger.error(f"Failed to send invoice to channel {INVOICE_CHANNEL_ID}: {e}")
        return False


async def send_direct_stars_invoice(bot, chat_id: int, plan_key: str):
    if is_admin_user(chat_id) or is_manually_added_user(chat_id):
        await bot.send_message(chat_id=chat_id, text=format_admin_or_added_plan_notice(chat_id), parse_mode="Markdown")
        return
    stars_amt = get_plan_stars_amount(plan_key)
    usd_amt = get_plan_usd_price(plan_key)
    bdt_amt = get_plan_bdt_price(plan_key)
    plan_label = "15-Day Plan" if plan_key == "pro_15" else "30-Day Unlimited Plan"
    payload = f"stars_sub:{plan_key}:{chat_id}:{int(time.time())}"

    await bot.send_invoice(
        chat_id=chat_id,
        title=f"{BOT_NAME} — {plan_label}",
        description=f"{plan_label} (${usd_amt:.2f} / {bdt_amt:g} BDT) — Direct Telegram Stars Payment",
        payload=payload,
        currency="XTR",
        prices=[LabeledPrice(label=plan_label, amount=stars_amt)],
    )


async def handle_pre_checkout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.pre_checkout_query
    if query:
        if is_user_blocked(query.from_user.id):
            await query.answer(ok=False, error_message="ডাইরেক এডমিনের সাথে যোগাযোগ করুন")
            return
        await query.answer(ok=True)


async def handle_successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await reject_if_blocked(update):
        return
    uid = update.effective_user.id
    sp = update.message.successful_payment if update.message else None
    if not sp:
        return

    payload_parts = (sp.invoice_payload or "").split(":")
    plan_key = payload_parts[1] if len(payload_parts) > 1 and payload_parts[1] in ("pro_15", "pro_30") else "pro_15"
    plan_label = "15-Day Plan" if plan_key == "pro_15" else "30-Day Unlimited Plan"
    days = activate_paid_plan_for_user(uid, plan_key)

    u_obj = update.effective_user
    uname_str = f"@{u_obj.username}" if getattr(u_obj, "username", None) else (u_obj.first_name or str(uid))
    inv_id = f"STARS{uid}_{int(time.time()) % 100000}"

    inv_record = {
        "inv_id": inv_id,
        "user_id": uid,
        "user_mention": uname_str,
        "plan_key": plan_key,
        "plan_label": plan_label,
        "method_label": f"Direct Stars ({sp.total_amount}★)",
        "usd_amount": get_plan_usd_price(plan_key),
        "bdt_amount": get_plan_bdt_price(plan_key),
        "proof_text": sp.telegram_payment_charge_id or "Telegram Stars Paid",
    }
    await dispatch_invoice_to_channel(context.bot, inv_record, photo_file_id=None, with_buttons=False)

    await update.message.reply_text(
        "🎉 **Telegram Stars পেমেন্ট সফল হয়েছে এবং প্ল্যান সক্রিয় হয়েছে!**\n"
        f"• **Invoice ID:** `{inv_id}`\n"
        f"• **Plan:** **{plan_label}**\n"
        f"• **Stars Paid:** **`{sp.total_amount}★`**\n"
        f"• **মেয়াদ:** **{days} দিন** চালু হয়েছে।",
        reply_markup=build_bottom_reply_keyboard(),
        parse_mode="Markdown",
    )


async def process_bulk_input(update: Update, uid: int, raw_text: str):
    lines = [ln.strip() for ln in (raw_text or "").splitlines() if ln.strip()]
    if not lines:
        await update.message.reply_text(
            "⚠️ বাল্ক সেকশনে এক বা একাধিক মেইল লাইন পাঠান:\n`mail@outlook.com|refresh_token|client_id`\nঅথবা `user@gmail.com|app_password`",
            parse_mode="Markdown",
        )
        return

    for idx, line in enumerate(lines, start=1):
        sep = "|" if "|" in line else (":" if ":" in line else "|")
        email_addr = line.split(sep)[0].strip()
        prov = detect_provider_from_line(line)
        ok, reason, codes, platform = inspect_mail_line(line, provider=prov, recent_only=True)

        bulk_id = f"{uid}_bulk_{idx}_{abs(hash(f'{line}_{idx}')) % 1000000}"
        bulk_records[bulk_id] = {
            "email": email_addr,
            "raw": line,
            "codes": codes,
            "platform": platform,
            "provider": prov,
            "owner_id": uid,
        }

        if not ok:
            err_msg = await update.message.reply_text(
                f"❌ `{email_addr}` — {reason}\nCode: ?",
                reply_markup=build_bulk_mail_keyboard(bulk_id),
                parse_mode="Markdown",
            )
            message_to_rec_id[err_msg.message_id] = f"bulk:{bulk_id}"
            continue

        card_msg = await update.message.reply_text(
            format_bulk_card(email_addr, codes, platform),
            reply_markup=build_bulk_mail_keyboard(bulk_id),
            parse_mode="Markdown",
        )
        message_to_rec_id[card_msg.message_id] = f"bulk:{bulk_id}"


async def refresh_bulk_in_place(bulk_id: str, target_msg, requester_uid: int):
    rec = bulk_records.get(bulk_id)
    if not rec or rec.get("owner_id") != requester_uid:
        try:
            await target_msg.edit_text("🗑️ এই বাল্ক রেকর্ডটি পাওয়া যায়নি বা আপনার নয়।", parse_mode="Markdown")
        except Exception:
            pass
        return

    email_addr = rec["email"]
    prov = rec.get("provider") or detect_provider_from_line(rec["raw"])
    ok, reason, codes, platform = inspect_mail_line(rec["raw"], provider=prov, recent_only=True)
    if not ok:
        try:
            await target_msg.edit_text(
                f"❌ `{email_addr}` — {reason}\nCode: ?",
                reply_markup=build_bulk_mail_keyboard(bulk_id),
                parse_mode="Markdown",
            )
        except Exception:
            pass
        return

    rec["codes"] = codes
    rec["platform"] = platform
    try:
        await target_msg.edit_text(
            format_bulk_card(email_addr, codes, platform),
            reply_markup=build_bulk_mail_keyboard(bulk_id),
            parse_mode="Markdown",
        )
    except Exception:
        pass


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await reject_if_blocked(update):
        return
    user = update.effective_user
    uid = int(user.id)
    is_first_time = record_user_seen(user)
    await check_and_enforce_trial_lifecycle(context.bot, uid)
    if not is_authorized(uid):
        await update.message.reply_text(
            f"আপনার এই বট ব্যবহারের অনুমতি নেই। (আপনার ID: `{uid}`)",
            parse_mode="Markdown",
        )
        return
    await show_main_menu(
        update.message,
        uid,
        title="Mail inbox bot",
        user=user,
        is_first_time=is_first_time,
    )


async def cmd_plans(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await reject_if_blocked(update):
        return
    user = update.effective_user
    uid = int(user.id)
    record_user_seen(user)
    await check_and_enforce_trial_lifecycle(context.bot, uid)
    if not is_authorized(uid):
        return
    await send_plans_menu(update.message, uid)


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await reject_if_blocked(update):
        return
    user = update.effective_user
    uid = int(user.id)
    record_user_seen(user)
    await check_and_enforce_trial_lifecycle(context.bot, uid)
    if not is_authorized(uid):
        await update.message.reply_text("আপনার এই বট ব্যবহারের অনুমতি নেই।")
        return

    mails = get_all_saved_mails(owner_id=uid)
    gmail_count = len(get_gmail_saved_mails(mails))
    hotmail_count = len(get_hotmail_saved_mails(mails))
    plan_info = get_effective_plan(uid)

    await update.message.reply_text(
        "📊 **BOT STATS**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• **Bot:** **{BOT_NAME}**\n"
        f"• **User:** **{get_user_display_name(user)}**\n"
        f"• **Plan:** `{plan_info['label']}`\n"
        f"• **Saved Mails:** **{len(mails)}** টি\n"
        f"• **Hotmail/Outlook:** **{hotmail_count}** টি\n"
        f"• **Gmail:** **{gmail_count}** টি",
        reply_markup=build_bottom_reply_keyboard(),
        parse_mode="Markdown",
    )


async def cmd_bulk(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await reject_if_blocked(update):
        return
    user = update.effective_user
    uid = int(user.id)
    record_user_seen(user)
    await check_and_enforce_trial_lifecycle(context.bot, uid)
    if not is_authorized(uid):
        return
    await send_bulk_section(update.message, uid)


async def cmd_commands_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await reject_if_blocked(update):
        return
    user = update.effective_user
    uid = int(user.id)
    record_user_seen(user)
    if not is_authorized(uid):
        return
    is_adm = is_admin_user(uid)
    await update.message.reply_text(
        format_commands_help_card(user, is_admin=is_adm),
        reply_markup=build_bottom_reply_keyboard(),
        parse_mode="Markdown",
    )


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin_user(update.effective_user.id):
        return
    if not context.args:
        await update.message.reply_text("ব্যবহার: `/add 111111 222222`", parse_mode="Markdown")
        return

    users_data = load_json(USERS_FILE, {"allowed_users": []})
    current = set(int(x) for x in users_data.get("allowed_users", []) if str(x).isdigit())
    added = []
    for arg in context.args:
        uid = _clean_user_id_arg(arg)
        if uid and not is_admin_user(uid):
            set_user_blocked(uid, False)
            current.add(uid)
            added.append(uid)

    users_data["allowed_users"] = sorted(current)
    save_json(USERS_FILE, users_data)
    await update.message.reply_text(
        f"✅ অ্যাড করা হয়েছে (প্ল্যান লিস্ট ছাড়া): `{added}`\nমোট অ্যাড ইউজার: **{len(current)}**",
        parse_mode="Markdown",
    )


async def cmd_remove(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin_user(update.effective_user.id):
        return
    if not context.args:
        await update.message.reply_text("ব্যবহার: `/remove 111111 222222`", parse_mode="Markdown")
        return

    users_data = load_json(USERS_FILE, {"allowed_users": []})
    current = set(int(x) for x in users_data.get("allowed_users", []) if str(x).isdigit())
    removed = []
    for arg in context.args:
        uid = _clean_user_id_arg(arg)
        if uid and uid in current:
            current.remove(uid)
            removed.append(uid)

    users_data["allowed_users"] = sorted(current)
    save_json(USERS_FILE, users_data)
    await update.message.reply_text(
        f"🗑️ রিমুভ করা হয়েছে: `{removed}`\nবাকি অ্যাড ইউজার: **{len(current)}**",
        parse_mode="Markdown",
    )


async def cmd_removesub(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin_user(update.effective_user.id):
        return
    if not context.args:
        await update.message.reply_text("ব্যবহার: `/removesub <user_id>`", parse_mode="Markdown")
        return

    uid = _clean_user_id_arg(context.args[0])
    if not uid:
        await update.message.reply_text("⚠️ সঠিক User ID দিন।", parse_mode="Markdown")
        return

    remove_user_subscription(uid)
    await notify_user_action(
        context.bot,
        uid,
        f"🚫 **{BOT_NAME} — সাবস্ক্রিপশন বাতিল নোটিশ:**\nআপনার বর্তমান সাবস্ক্রিপশন বাতিল করা হয়েছে।",
    )
    await update.message.reply_text(
        f"🚫 ইউজার `{uid}`-এর সাবস্ক্রিপশন বাতিল করা হয়েছে এবং তাকে নোটিশ পাঠানো হয়েছে।",
        parse_mode="Markdown",
    )


async def cmd_block(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin_user(update.effective_user.id):
        return
    if not context.args:
        await update.message.reply_text("ব্যবহার: `/block <user_id>`", parse_mode="Markdown")
        return

    uid = _clean_user_id_arg(context.args[0])
    if not uid or is_admin_user(uid):
        await update.message.reply_text("⚠️ সঠিক User ID দিন।", parse_mode="Markdown")
        return

    set_user_blocked(uid, True)
    await notify_user_action(
        context.bot,
        uid,
        f"⛔ **{BOT_NAME}:**\nআপনার অ্যাকাউন্ট ব্লক করা হয়েছে। ডাইরেক এডমিনের সাথে যোগাযোগ করুন",
    )
    await update.message.reply_text(
        f"⛔ ইউজার `{uid}` ব্লক করা হয়েছে এবং তাকে নোটিশ পাঠানো হয়েছে।",
        parse_mode="Markdown",
    )


async def cmd_unblock(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin_user(update.effective_user.id):
        return
    if not context.args:
        await update.message.reply_text("ব্যবহার: `/unblock <user_id>`", parse_mode="Markdown")
        return

    uid = _clean_user_id_arg(context.args[0])
    if not uid:
        await update.message.reply_text("⚠️ সঠিক User ID দিন।", parse_mode="Markdown")
        return

    set_user_blocked(uid, False)
    await notify_user_action(
        context.bot,
        uid,
        f"✅ **{BOT_NAME}:**\nআপনাকে আনব্লক করা হয়েছে। এখন থেকে আপনি বট ব্যবহার করতে পারবেন।",
    )
    await update.message.reply_text(
        f"✅ ইউজার `{uid}` আনব্লক করা হয়েছে এবং তাকে নোটিশ পাঠানো হয়েছে।",
        parse_mode="Markdown",
    )


async def cmd_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin_user(update.effective_user.id):
        return

    news_text = " ".join(context.args).strip() if context.args else ""
    replied = update.message.reply_to_message if update.message else None
    photo_list = (replied.photo if replied else None) or (update.message.photo if update.message else None) or []
    photo_file_id = photo_list[-1].file_id if photo_list else None

    if not news_text and replied:
        news_text = (replied.text or replied.caption or "").strip()

    if not news_text and not photo_file_id:
        await update.message.reply_text(
            "📢 **BROADCAST ব্যবহারের নিয়ম:**\n"
            "• `/broadcast আপনার খবর বা নিউজ এখানে লিখুন`\n"
            "• অথবা কোনো মেসেজ/ছবিতে **Reply** করে `/broadcast` লিখুন।",
            parse_mode="Markdown",
        )
        return

    target_uids = collect_all_target_user_ids(include_admin=False)
    if not target_uids:
        await update.message.reply_text("⚠️ ব্রডকাস্ট করার মতো কোনো ইউজার পাওয়া যায়নি।")
        return

    broadcast_body = (
        f"📢 **{BOT_NAME} — NEWS / ANNOUNCEMENT**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"{news_text}" if news_text else f"📢 **{BOT_NAME} — NEWS / ANNOUNCEMENT**"
    )

    status_msg = await update.message.reply_text(
        f"📡 ব্রডকাস্ট শুরু হচ্ছে... মোট টার্গেট ইউজার: **{len(target_uids)}** জন।",
        parse_mode="Markdown",
    )

    sent_ok = 0
    sent_fail = 0

    for uid in target_uids:
        try:
            if photo_file_id:
                await context.bot.send_photo(
                    chat_id=uid,
                    photo=photo_file_id,
                    caption=broadcast_body,
                    parse_mode="Markdown",
                )
            else:
                await context.bot.send_message(
                    chat_id=uid,
                    text=broadcast_body,
                    parse_mode="Markdown",
                )
            sent_ok += 1
        except Exception as e:
            sent_fail += 1
            logger.debug(f"Broadcast failed for {uid}: {e}")
        await asyncio.sleep(0.05)

    try:
        await status_msg.edit_text(
            "✅ **BROADCAST COMPLETE**\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"• **Bot:** **{BOT_NAME}**\n"
            f"• **সফলভাবে পৌঁছেছে:** **{sent_ok}** জন\n"
            f"• **ব্যর্থ / ব্লকড বা বন্ধ:** **{sent_fail}** জন",
            parse_mode="Markdown",
        )
    except Exception:
        pass


async def cmd_users(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin_user(update.effective_user.id):
        return

    await update.message.reply_text(
        format_users_overview_text(),
        reply_markup=build_users_overview_keyboard(),
        parse_mode="Markdown",
    )


async def cmd_saved(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await reject_if_blocked(update):
        return
    user = update.effective_user
    uid = int(user.id)
    record_user_seen(user)
    await check_and_enforce_trial_lifecycle(context.bot, uid)
    if not is_authorized(uid):
        await update.message.reply_text("আপনার এই বট ব্যবহারের অনুমতি নেই।")
        return
    if not is_section_unlocked(uid, "saved"):
        await update.message.reply_text(
            format_locked_card("Saved Accounts", uid),
            reply_markup=build_locked_upgrade_keyboard(uid),
            parse_mode="Markdown",
        )
        return

    await send_saved_category_menu(update.message, uid)


async def cmd_edituser(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await reject_if_blocked(update):
        return
    user = update.effective_user
    uid = int(user.id)
    record_user_seen(user)
    if not is_authorized(uid):
        await update.message.reply_text("আপনার এই বট ব্যবহারের অনুমতি নেই।")
        return
    if len(context.args) < 2:
        await update.message.reply_text(
            "ব্যবহার: `/edituser <পুরনো_ইউজারনেম> <নতুন_ইউজারনেম>`\nউদাহরণ: `/edituser x1 x2`",
            parse_mode="Markdown",
        )
        return

    old_u = context.args[0].strip()
    new_u = context.args[1].strip()
    updated = update_username_in_db(old_u, new_u, owner_id=uid)
    if not updated:
        await update.message.reply_text(f"❌ `{old_u}` নামে কোনো অ্যাকাউন্ট পাওয়া যায়নি।", parse_mode="Markdown")
        return

    await update.message.reply_text(
        "✏️ **USERNAME UPDATED**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• **Old:** `{old_u}`\n"
        f"• **New:** `{new_u}`\n"
        f"• **Email:** `{updated.get('email')}`",
        reply_markup=build_access_card_keyboard(new_u),
        parse_mode="Markdown",
    )


async def cmd_del(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await reject_if_blocked(update):
        return
    user = update.effective_user
    uid = int(user.id)
    record_user_seen(user)
    if not is_authorized(uid):
        await update.message.reply_text("আপনার এই বট ব্যবহারের অনুমতি নেই।")
        return
    if not context.args:
        await update.message.reply_text(
            "ব্যবহার: `/del <username>`\nউদাহরণ: `/del x1`",
            parse_mode="Markdown",
        )
        return

    arg = " ".join(context.args).strip()
    removed_item = remove_saved_mail_by_username(arg, owner_id=uid)
    if not removed_item and arg.replace("#", "").isdigit():
        removed_item = remove_saved_mail_by_index(int(arg.replace("#", "")), owner_id=uid)

    if not removed_item:
        await update.message.reply_text(f"⚠️ `{arg}` নামে কোনো সেভ করা মেইল পাওয়া যায়নি।", parse_mode="Markdown")
        return

    await update.message.reply_text(
        f"🗑️ রিমুভ করা হয়েছে: `{removed_item.get('username')}` (`{removed_item.get('email')}`)",
        parse_mode="Markdown",
    )


async def cmd_code(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await reject_if_blocked(update):
        return
    user = update.effective_user
    uid = int(user.id)
    record_user_seen(user)
    await check_and_enforce_trial_lifecycle(context.bot, uid)
    if not is_authorized(uid):
        await update.message.reply_text("আপনার এই বট ব্যবহারের অনুমতি নেই।")
        return
    if not context.args:
        await update.message.reply_text(
            "ব্যবহার: `/code <username>`\nউদাহরণ: `/code x1`",
            parse_mode="Markdown",
        )
        return

    query_str = " ".join(context.args).strip()
    target = get_mail_by_username(query_str, owner_id=uid)

    if not target and query_str.replace("#", "").isdigit():
        mails = get_all_saved_mails(owner_id=uid)
        pos = int(query_str.replace("#", ""))
        if 1 <= pos <= len(mails):
            target = mails[pos - 1]

    if not target:
        await update.message.reply_text(
            f"❌ `{query_str}` নামে কোনো সেভ করা মেইল পাওয়া যায়নি। `/saved` লিখে সেভ করা ইউজারনেম দেখুন।",
            parse_mode="Markdown",
        )
        return

    uname = target.get("username", query_str)
    email_addr = target.get("email", "")
    prov = get_account_provider(target)
    ok, reason, codes, platform = inspect_mail_line(target.get("raw", ""), provider=prov, recent_only=False)
    if not ok:
        await update.message.reply_text(f"❌ `{email_addr}` (`{uname}`) — {reason}\nCode: ?", parse_mode="Markdown")
        return

    rec_id = f"{uid}_cmd_{uname}_{abs(hash(target.get('raw', ''))) % 100000}"
    temp_records[rec_id] = {
        "email": email_addr,
        "raw": target.get("raw", ""),
        "codes": codes,
        "platform": platform,
        "provider": prov,
        "username": uname,
        "owner_id": uid,
        "saved": True,
        "one_time": False,
    }
    card_msg = await update.message.reply_text(
        format_mail_card(email_addr, codes, platform, username=uname, one_time=False),
        reply_markup=build_saved_mail_keyboard(rec_id, uname),
        parse_mode="Markdown",
    )
    message_to_rec_id[card_msg.message_id] = rec_id


async def cmd_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await reject_if_blocked(update):
        return
    user = update.effective_user
    uid = int(user.id)
    record_user_seen(user)
    await check_and_enforce_trial_lifecycle(context.bot, uid)
    if not is_authorized(uid):
        await update.message.reply_text("আপনার এই বট ব্যবহারের অনুমতি নেই।")
        return

    mails = get_all_saved_mails(owner_id=uid)
    if not mails:
        await update.message.reply_text("চেক করার মতো কোনো সেভ করা মেইল নেই। আগে মেইল পাঠিয়ে **Save** করুন।", parse_mode="Markdown")
        return

    await update.message.reply_text(format_check_all_card(mails), parse_mode="Markdown")


async def refresh_record_in_place(rec_id: str, context: ContextTypes.DEFAULT_TYPE, target_msg, requester_uid: int):
    rec = temp_records.get(rec_id)
    if not rec or rec.get("owner_id") != requester_uid:
        try:
            await target_msg.edit_text("Code: ?", parse_mode="Markdown")
        except Exception:
            pass
        return

    email_addr = rec["email"]
    uname = rec.get("username")
    prov = rec.get("provider") or detect_provider_from_line(rec["raw"])
    is_saved = bool(rec.get("saved"))
    is_onetime = bool(rec.get("one_time"))
    ok, reason, codes, platform = inspect_mail_line(rec["raw"], provider=prov, recent_only=False)
    if not ok:
        try:
            await target_msg.edit_text(f"❌ `{email_addr}` — {reason}\nCode: ?", parse_mode="Markdown")
        except Exception:
            pass
        return

    rec["codes"] = codes
    rec["platform"] = platform
    card_text = format_mail_card(email_addr, codes, platform, username=uname, one_time=is_onetime)
    if is_saved and uname:
        keyboard = build_saved_mail_keyboard(rec_id, uname)
    elif is_onetime:
        keyboard = build_onetime_mail_keyboard(rec_id)
    else:
        keyboard = build_unsaved_mail_keyboard(rec_id)

    try:
        await target_msg.edit_text(card_text, reply_markup=keyboard, parse_mode="Markdown")
    except Exception:
        pass


async def handle_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await reject_if_blocked(update):
        return
    query = update.callback_query
    await query.answer()
    user = query.from_user
    uid = int(user.id)
    record_user_seen(user)
    await check_and_enforce_trial_lifecycle(context.bot, uid)

    data = query.data or ""

    if data.startswith("adm_users_") or data.startswith("adm_block_") or data.startswith("adm_unblock_") or data.startswith("adm_remsub_"):
        if not is_admin_user(uid):
            await query.answer("শুধুমাত্র অ্যাডমিন এই অপশন ব্যবহার করতে পারবেন।", show_alert=True)
            return

        if data == "adm_users_overview":
            try:
                await query.edit_message_text(
                    format_users_overview_text(),
                    reply_markup=build_users_overview_keyboard(),
                    parse_mode="Markdown",
                )
            except Exception:
                pass
            return

        if data == "adm_users_total":
            snap = get_users_stats_snapshot()
            try:
                await query.edit_message_text(
                    format_user_group_list_text("👥 **TOTAL USERS LIST**", snap["all_uids"], "User"),
                    reply_markup=build_user_detail_list_keyboard(snap["all_uids"], mode="total"),
                    parse_mode="Markdown",
                )
            except Exception:
                pass
            return

        if data == "adm_users_blocked":
            snap = get_users_stats_snapshot()
            try:
                await query.edit_message_text(
                    format_blocked_users_list_text(),
                    reply_markup=build_blocked_users_keyboard(snap["blocked_uids"]),
                    parse_mode="Markdown",
                )
            except Exception:
                pass
            return

        if data == "adm_users_sub":
            snap = get_users_stats_snapshot()
            try:
                await query.edit_message_text(
                    format_user_group_list_text("💎 **SUBSCRIPTION USERS**", snap["sub_uids"], "Sub Active"),
                    reply_markup=build_user_detail_list_keyboard(snap["sub_uids"], mode="sub"),
                    parse_mode="Markdown",
                )
            except Exception:
                pass
            return

        if data.startswith("adm_unblock_"):
            target_id = _clean_user_id_arg(data.replace("adm_unblock_", "", 1))
            if target_id:
                set_user_blocked(target_id, False)
                await notify_user_action(
                    context.bot,
                    target_id,
                    f"✅ **{BOT_NAME}:**\nআপনাকে আনব্লক করা হয়েছে। এখন থেকে আপনি বট ব্যবহার করতে পারবেন।",
                )
            snap = get_users_stats_snapshot()
            try:
                await query.edit_message_text(
                    format_blocked_users_list_text(),
                    reply_markup=build_blocked_users_keyboard(snap["blocked_uids"]),
                    parse_mode="Markdown",
                )
            except Exception:
                pass
            return

        if data.startswith("adm_block_"):
            target_id = _clean_user_id_arg(data.replace("adm_block_", "", 1))
            if target_id and not is_admin_user(target_id):
                set_user_blocked(target_id, True)
                await notify_user_action(
                    context.bot,
                    target_id,
                    f"⛔ **{BOT_NAME}:**\nআপনার অ্যাকাউন্ট ব্লক করা হয়েছে। ডাইরেক এডমিনের সাথে যোগাযোগ করুন",
                )
            snap = get_users_stats_snapshot()
            try:
                await query.edit_message_text(
                    format_user_group_list_text("👥 **TOTAL USERS LIST**", snap["all_uids"], "User"),
                    reply_markup=build_user_detail_list_keyboard(snap["all_uids"], mode="total"),
                    parse_mode="Markdown",
                )
            except Exception:
                pass
            return

        if data.startswith("adm_remsub_"):
            target_id = _clean_user_id_arg(data.replace("adm_remsub_", "", 1))
            if target_id:
                remove_user_subscription(target_id)
                await notify_user_action(
                    context.bot,
                    target_id,
                    f"🚫 **{BOT_NAME} — সাবস্ক্রিপশন বাতিল নোটিশ:**\nআপনার বর্তমান সাবস্ক্রিপশন বাতিল করা হয়েছে।",
                )
            snap = get_users_stats_snapshot()
            try:
                await query.edit_message_text(
                    format_user_group_list_text("💎 **SUBSCRIPTION USERS**", snap["sub_uids"], "Sub Active"),
                    reply_markup=build_user_detail_list_keyboard(snap["sub_uids"], mode="sub"),
                    parse_mode="Markdown",
                )
            except Exception:
                pass
            return

    if data.startswith("inv_app_") or data.startswith("inv_rej_"):
        if not is_admin_user(uid):
            await query.answer("শুধুমাত্র অ্যাডমিন Approve/Reject করতে পারবেন।", show_alert=True)
            return

        is_approve = data.startswith("inv_app_")
        inv_id = data.replace("inv_app_", "", 1) if is_approve else data.replace("inv_rej_", "", 1)
        inv = pending_invoices.get(inv_id)
        if not inv:
            await query.answer("এই ইনভয়েসটি ইতিমধ্যে প্রসেস হয়েছে বা পাওয়া যায়নি।", show_alert=True)
            return

        target_uid = int(inv["user_id"])
        plan_key = inv["plan_key"]

        if is_approve:
            days = activate_paid_plan_for_user(target_uid, plan_key)
            pending_invoices.pop(inv_id, None)
            status_badge = f"✅ **APPROVED ({days} Days Active)**"
            try:
                await context.bot.send_message(
                    chat_id=target_uid,
                    text=(
                        "🎉 **আপনার সাবস্ক্রিপশন অ্যাপ্রুভ হয়েছে!**\n"
                        f"• **Bot:** **{BOT_NAME}**\n"
                        f"• **Plan:** **{inv['plan_label']}**\n"
                        f"• **Method:** **{inv['method_label']}**\n"
                        f"• **মেয়াদ:** **{days} দিন** সক্রিয় করা হয়েছে।"
                    ),
                    reply_markup=build_bottom_reply_keyboard(),
                    parse_mode="Markdown",
                )
            except Exception as e:
                logger.warning(f"Notify user failed on approve: {e}")
        else:
            pending_invoices.pop(inv_id, None)
            status_badge = "❌ **REJECTED**"
            try:
                await context.bot.send_message(
                    chat_id=target_uid,
                    text=(
                        "❌ **আপনার পেমেন্ট ইনভয়েস রিজেক্ট করা হয়েছে।**\n"
                        f"• **Bot:** **{BOT_NAME}**\n"
                        f"• **Invoice ID:** `{inv_id}`\n"
                        "সঠিক স্ক্রিনশট দিয়ে আবার চেষ্টা করুন অথবা Help Line-এ যোগাযোগ করুন।"
                    ),
                    reply_markup=build_locked_upgrade_keyboard(target_uid),
                    parse_mode="Markdown",
                )
            except Exception as e:
                logger.warning(f"Notify user failed on reject: {e}")

        updated_text = (
            "🧾 **INVOICE STATUS**\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"• **Bot:** **{BOT_NAME}**\n"
            f"• **Invoice ID:** `{inv_id}`\n"
            f"• **User:** {inv['user_mention']} (`{target_uid}`)\n"
            f"• **Subscription:** **{inv['plan_label']}**\n"
            f"• **Method:** **{inv['method_label']}**\n"
            f"• **Status:** {status_badge}"
        )
        try:
            if query.message.photo:
                await query.edit_message_caption(caption=updated_text, reply_markup=None, parse_mode="Markdown")
            else:
                await query.edit_message_text(text=updated_text, reply_markup=None, parse_mode="Markdown")
        except Exception:
            pass
        return

    if not is_authorized(uid):
        await query.edit_message_text("আপনার অনুমতি নেই।")
        return

    if data == "open_plans":
        await send_plans_menu(query.message, uid)

    elif data == "start_trial_7":
        if is_admin_user(uid) or is_manually_added_user(uid):
            await query.message.reply_text(format_admin_or_added_plan_notice(uid), parse_mode="Markdown")
            return
        plan_info = get_effective_plan(uid)
        if plan_info.get("trial_used"):
            await query.message.reply_text(
                "⚠️ আপনি ইতিমধ্যে 7-Day Trial ব্যবহার করেছেন। Premium Plan বেছে নিন।",
                reply_markup=build_locked_upgrade_keyboard(uid),
                parse_mode="Markdown",
            )
            return
        now = time.time()
        save_user_sub(uid, {
            "plan": "trial_7",
            "started_at": now,
            "expires_at": now + (TRIAL_DAYS * 86400),
            "trial_used": True,
            "notice_sent": False,
        })
        await query.message.reply_text(
            "🎉 **7-Day Trial অটোমেটিক চালু হয়েছে!**\n"
            "• মেয়াদ: **৭ দিন**\n"
            "• সেভ সীমা: **১০টি Hotmail/Outlook** ও **৩টি Gmail**\n"
            "• One Time OTP: **আনলিমিটেড**\n"
            "• **৬ষ্ঠ দিনে** নোটিশ পাঠানো হবে এবং ৭ দিন পর প্রিমিয়াম না নিলে সেভ মেইল অটো রিমুভ হবে।",
            reply_markup=build_bottom_reply_keyboard(),
            parse_mode="Markdown",
        )

    elif data in ("choose_plan_pro_15", "choose_plan_pro_30"):
        if is_admin_user(uid) or is_manually_added_user(uid):
            await query.message.reply_text(format_admin_or_added_plan_notice(uid), parse_mode="Markdown")
            return
        plan_key = data.replace("choose_plan_", "", 1)
        plan_title = "15-Day Plan" if plan_key == "pro_15" else "30-Day Unlimited Plan"
        usd_amt = get_plan_usd_price(plan_key)
        bdt_amt = get_plan_bdt_price(plan_key)
        await query.message.reply_text(
            f"💎 **{plan_title}** (`${usd_amt:.2f}` / `{bdt_amt:g} ৳` @ `{USD_RATE:g} ৳/$`)\n"
            "পেমেন্ট মেথড বেছে নিন:",
            reply_markup=build_payment_methods_keyboard(plan_key),
            parse_mode="Markdown",
        )

    elif data.startswith("pay_"):
        if is_admin_user(uid) or is_manually_added_user(uid):
            await query.message.reply_text(format_admin_or_added_plan_notice(uid), parse_mode="Markdown")
            return
        parts = data.split("_", 2)
        method_code = parts[1] if len(parts) > 1 else "bkash"
        plan_key = parts[2] if len(parts) > 2 else "pro_15"

        if method_code == "stars":
            await send_direct_stars_invoice(context.bot, uid, plan_key)
            return

        method_label, prompt_txt = format_payment_instructions(method_code, plan_key)
        plan_label = "15-Day Plan" if plan_key == "pro_15" else "30-Day Unlimited Plan"

        awaiting_payment_proof[uid] = {
            "plan_key": plan_key,
            "plan_label": plan_label,
            "method_code": method_code,
            "method_label": method_label,
            "usd_amount": get_plan_usd_price(plan_key),
            "bdt_amount": get_plan_bdt_price(plan_key),
        }
        await query.message.reply_text(prompt_txt, parse_mode="Markdown")

    elif data == "saved_cat_menu":
        all_mails = get_all_saved_mails(owner_id=uid)
        hm_count = len(get_hotmail_saved_mails(all_mails))
        gm_count = len(get_gmail_saved_mails(all_mails))
        try:
            await query.edit_message_text(
                format_saved_category_chooser_text(hm_count, gm_count),
                reply_markup=build_saved_category_keyboard(hm_count, gm_count),
                parse_mode="Markdown",
            )
        except Exception:
            await send_saved_category_menu(query.message, uid)

    elif data == "saved_cat_hotmail":
        await send_saved_by_category(query.message, uid, "hotmail", edit_existing=True)

    elif data == "saved_cat_gmail":
        await send_saved_by_category(query.message, uid, "gmail", edit_existing=True)

    elif data == "sec_hotmail":
        await send_hotmail_hub(query.message, uid)

    elif data == "sec_gmail":
        await send_gmail_section(query.message, uid)

    elif data == "sec_single":
        await send_single_mail_section(query.message, uid)

    elif data == "sec_onetime":
        await send_onetime_section(query.message, uid)

    elif data == "sec_bulk":
        await send_bulk_section(query.message, uid)

    elif data == "back_start":
        await show_main_menu(query.message, uid, title="Mail inbox bot", user=user, is_first_time=False)

    elif data == "menu_saved":
        if not is_section_unlocked(uid, "saved"):
            await query.message.reply_text(
                format_locked_card("Saved Accounts", uid),
                reply_markup=build_locked_upgrade_keyboard(uid),
                parse_mode="Markdown",
            )
            return
        await send_saved_category_menu(query.message, uid)

    elif data == "menu_commands_help":
        is_adm = is_admin_user(uid)
        await query.message.reply_text(
            format_commands_help_card(user, is_admin=is_adm),
            reply_markup=build_bottom_reply_keyboard(),
            parse_mode="Markdown",
        )

    elif data == "menu_support":
        await send_support_contact(query.message, user=user)

    elif data.startswith("bsave_"):
        bulk_id = data.replace("bsave_", "", 1)
        rec = bulk_records.get(bulk_id)
        if not rec or rec.get("owner_id") != uid:
            await query.message.reply_text("এই বাল্ক রেকর্ডটির মেয়াদ শেষ হয়েছে বা আপনার নয়।")
            return
        prov = rec.get("provider") or detect_provider_from_line(rec["raw"])
        allowed, deny_msg = can_save_mail(uid, prov)
        if not allowed:
            await query.message.reply_text(deny_msg, reply_markup=build_locked_upgrade_keyboard(uid), parse_mode="Markdown")
            return
        awaiting_username[uid] = {
            "email": rec["email"],
            "raw": rec["raw"],
            "codes": rec.get("codes", []),
            "platform": rec.get("platform", "?"),
            "provider": prov,
            "owner_id": uid,
            "saved": False,
            "one_time": False,
        }
        await query.message.reply_text(
            f"মেইল `{rec['email']}` সেভ করার জন্য একটি **ইউজারনেম** লিখে পাঠান\n"
            f"উদাহরণ: `x1` বা `gmail_01` (স্পেস ছাড়া)",
            parse_mode="Markdown",
        )

    elif data.startswith("bref_"):
        bulk_id = data.replace("bref_", "", 1)
        await refresh_bulk_in_place(bulk_id, query.message, uid)

    elif data.startswith("bdel_"):
        bulk_id = data.replace("bdel_", "", 1)
        rec = bulk_records.get(bulk_id)
        if not rec or rec.get("owner_id") != uid:
            await query.answer("এই রেকর্ডটি আপনার নয়।", show_alert=True)
            return
        bulk_records.pop(bulk_id, None)
        addr = rec["email"]
        try:
            await query.edit_message_text(f"🗑️ `{addr}` ডিলিট করা হয়েছে।", parse_mode="Markdown")
        except Exception:
            pass

    elif data.startswith("codeu_"):
        uname = data.replace("codeu_", "", 1).strip()
        if uname:
            await open_saved_account_by_username(query.message, uid, uname)

    elif data.startswith("acc_"):
        uname = data.replace("acc_", "", 1).strip()
        item = get_mail_by_username(uname, owner_id=uid)
        if not item:
            await query.message.reply_text(f"❌ `{uname}` নামে কোনো অ্যাকাউন্ট পাওয়া যায়নি।", parse_mode="Markdown")
            return
        actual_u = item.get("username", uname)
        await query.message.reply_text(
            format_access_details_card(item),
            reply_markup=build_access_card_keyboard(actual_u),
            parse_mode="Markdown",
        )

    elif data.startswith("edit_u_"):
        uname = data.replace("edit_u_", "", 1).strip()
        item = get_mail_by_username(uname, owner_id=uid)
        if not item:
            await query.message.reply_text(f"❌ `{uname}` নামে কোনো অ্যাকাউন্ট পাওয়া যায়নি।", parse_mode="Markdown")
            return
        actual_u = item.get("username", uname)
        awaiting_edit_username[uid] = actual_u
        await query.message.reply_text(
            f"`{actual_u}` (`{item.get('email')}`) এর জন্য **নতুন ইউজারনেম** লিখে পাঠান\n"
            f"উদাহরণ: `new_{actual_u}` (স্পেস দেবেন না)",
            parse_mode="Markdown",
        )

    elif data.startswith("delu_"):
        uname = data.replace("delu_", "", 1).strip()
        removed = remove_saved_mail_by_username(uname, owner_id=uid)
        if removed:
            deleted_email = removed.get("email", "")
            deleted_user = removed.get("username", uname)
            notice_text = f"🗑️ `{deleted_user}` (`{deleted_email}`) ডিলিট করা হয়েছে।"
            current_sec = active_section.get(uid)
            try:
                if current_sec == "saved_gmail":
                    gm_mails = get_gmail_saved_mails(owner_id=uid)
                    await query.edit_message_text(
                        f"{notice_text}\n\n{format_saved_summary_text(gm_mails, category_label='Gmail')}",
                        reply_markup=build_saved_list_keyboard(gm_mails, back_to_categories=True),
                        parse_mode="Markdown",
                    )
                elif current_sec == "saved_hotmail":
                    hm_mails = get_hotmail_saved_mails(owner_id=uid)
                    await query.edit_message_text(
                        f"{notice_text}\n\n{format_saved_summary_text(hm_mails, category_label='Hotmail / Outlook')}",
                        reply_markup=build_saved_list_keyboard(hm_mails, back_to_categories=True),
                        parse_mode="Markdown",
                    )
                elif current_sec == "gmail":
                    gm_mails = get_gmail_saved_mails(owner_id=uid)
                    await query.edit_message_text(
                        f"{notice_text}\n\n{format_gmail_section_card(gm_mails)}",
                        reply_markup=build_saved_list_keyboard(gm_mails),
                        parse_mode="Markdown",
                    )
                elif current_sec == "single":
                    hm_mails = get_hotmail_saved_mails(owner_id=uid)
                    await query.edit_message_text(
                        f"{notice_text}\n\n{format_single_mail_section_card(hm_mails)}",
                        reply_markup=build_single_mail_section_keyboard(hm_mails, user_id=uid),
                        parse_mode="Markdown",
                    )
                else:
                    await query.edit_message_text(notice_text, parse_mode="Markdown")
            except Exception:
                await query.message.reply_text(notice_text, parse_mode="Markdown")
        else:
            await query.message.reply_text(f"⚠️ `{uname}` ডিলিট করা যায়নি বা পাওয়া যায়নি।", parse_mode="Markdown")

    elif data.startswith("save_"):
        rec_id = data.replace("save_", "", 1)
        rec = temp_records.get(rec_id)
        if not rec or rec.get("owner_id") != uid:
            await query.edit_message_text("এই রেকর্ডটির মেয়াদ শেষ হয়েছে বা আপনার নয়। অনুগ্রহ করে আবার মেইল পাঠান।")
            return
        prov = rec.get("provider") or detect_provider_from_line(rec["raw"])
        allowed, deny_msg = can_save_mail(uid, prov)
        if not allowed:
            await query.message.reply_text(deny_msg, reply_markup=build_locked_upgrade_keyboard(uid), parse_mode="Markdown")
            return
        awaiting_username[uid] = dict(rec, owner_id=uid)
        await query.message.reply_text(
            f"মেইল `{rec['email']}` সেভ করার জন্য একটি **ইউজারনেম** লিখে পাঠান\n"
            f"উদাহরণ: `x1` বা `mail_01` (স্পেস ছাড়া)",
            parse_mode="Markdown",
        )

    elif data.startswith("rem_"):
        rec_id = data.replace("rem_", "", 1)
        rec = temp_records.get(rec_id)
        if not rec or rec.get("owner_id") != uid:
            await query.answer("এই রেকর্ডটি আপনার নয়।", show_alert=True)
            return
        temp_records.pop(rec_id, None)
        email_label = rec["email"]
        if not rec.get("one_time"):
            remove_saved_mail_by_email(email_label, owner_id=uid)
        await query.edit_message_text(
            f"🗑️ `{email_label}` রিমুভ করা হয়েছে।",
            parse_mode="Markdown",
        )

    elif data.startswith("ref_"):
        rec_id = data.replace("ref_", "", 1)
        await refresh_record_in_place(rec_id, context, query.message, uid)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await reject_if_blocked(update):
        return
    user = update.effective_user
    uid = int(user.id)
    record_user_seen(user)
    await check_and_enforce_trial_lifecycle(context.bot, uid)
    if not is_authorized(uid):
        await update.message.reply_text("আপনার এই বট ব্যবহারের অনুমতি নেই।")
        return

    text = (update.message.text or update.message.caption or "").strip()
    photo_list = update.message.photo or []
    photo_file_id = photo_list[-1].file_id if photo_list else None

    if uid in awaiting_payment_proof:
        if is_admin_user(uid) or is_manually_added_user(uid):
            awaiting_payment_proof.pop(uid, None)
        elif not photo_file_id and text in REPLY_MENU_BUTTONS:
            awaiting_payment_proof.pop(uid, None)
        elif not photo_file_id:
            await update.message.reply_text(
                "⚠️ পেমেন্ট কনফার্ম করতে অনুগ্রহ করে **Screenshot** ছবি পাঠান।",
                parse_mode="Markdown",
            )
            return
        else:
            pay_ctx = awaiting_payment_proof.pop(uid)
            uname_str = f"@{user.username}" if getattr(user, "username", None) else (user.first_name or str(uid))
            inv_id = f"INV{uid}_{int(time.time()) % 100000}"

            inv_record = {
                "inv_id": inv_id,
                "user_id": uid,
                "user_mention": uname_str,
                "plan_key": pay_ctx["plan_key"],
                "plan_label": pay_ctx["plan_label"],
                "method_label": pay_ctx["method_label"],
                "usd_amount": pay_ctx["usd_amount"],
                "bdt_amount": pay_ctx["bdt_amount"],
                "proof_text": "Screenshot Attached",
            }
            pending_invoices[inv_id] = inv_record
            sent = await dispatch_invoice_to_channel(context.bot, inv_record, photo_file_id=photo_file_id, with_buttons=True)

            if sent:
                await update.message.reply_text(
                    "✅ **আপনার পেমেন্ট স্ক্রিনশট ও ইনভয়েস পাঠানো হয়েছে!**\n"
                    f"• **Invoice ID:** `{inv_id}`\n"
                    f"• **Plan:** **{pay_ctx['plan_label']}**\n"
                    f"• **Method:** **{pay_ctx['method_label']}**\n"
                    "অ্যাডমিন Approve করলে সাথে সাথে আপনার প্ল্যান সক্রিয় হয়ে যাবে।",
                    reply_markup=build_bottom_reply_keyboard(),
                    parse_mode="Markdown",
                )
            else:
                await update.message.reply_text(
                    "⚠️ ইনভয়েস চ্যানেলে পাঠানো যায়নি। Help Line-এ যোগাযোগ করুন।",
                    reply_markup=build_bottom_reply_keyboard(),
                    parse_mode="Markdown",
                )
            return

    if not text:
        return

    if update.message.reply_to_message:
        replied_msg = update.message.reply_to_message
        mapped = message_to_rec_id.get(replied_msg.message_id)
        if mapped and mapped.startswith("bulk:"):
            bulk_id = mapped.replace("bulk:", "", 1)
            await refresh_bulk_in_place(bulk_id, replied_msg, uid)
            return
        if mapped and mapped in temp_records:
            await refresh_record_in_place(mapped, context, replied_msg, uid)
            return

    if uid in awaiting_edit_username:
        old_u = awaiting_edit_username.pop(uid)
        new_u = text.split()[0].strip()
        if not re.match(r"^[A-Za-z0-9_.-]{1,32}$", new_u):
            awaiting_edit_username[uid] = old_u
            await update.message.reply_text(
                "⚠️ ইউজারনেমে শুধু অক্ষর, সংখ্যা, `_`, `-` বা `.` ব্যবহার করুন (যেমন: `x2`, স্পেস ছাড়া):",
                parse_mode="Markdown",
            )
            return

        updated = update_username_in_db(old_u, new_u, owner_id=uid)
        if not updated:
            await update.message.reply_text(f"❌ `{old_u}` আপডেট করা যায়নি।", parse_mode="Markdown")
            return

        await update.message.reply_text(
            "✏️ **USERNAME UPDATED**\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"• **Old:** `{old_u}`\n"
            f"• **New:** `{new_u}`\n"
            f"• **Email:** `{updated.get('email')}`",
            reply_markup=build_access_card_keyboard(new_u),
            parse_mode="Markdown",
        )
        return

    if uid in awaiting_username:
        rec = awaiting_username.pop(uid)
        username_label = text.split()[0].strip()
        if not re.match(r"^[A-Za-z0-9_.-]{1,32}$", username_label):
            awaiting_username[uid] = rec
            await update.message.reply_text(
                "⚠️ ইউজারনেমে শুধু অক্ষর, সংখ্যা, `_`, `-` বা `.` ব্যবহার করুন (যেমন: `x1`, স্পেস ছাড়া):",
                parse_mode="Markdown",
            )
            return

        prov = rec.get("provider") or detect_provider_from_line(rec["raw"])
        allowed, deny_msg = can_save_mail(uid, prov)
        if not allowed:
            await update.message.reply_text(deny_msg, reply_markup=build_locked_upgrade_keyboard(uid), parse_mode="Markdown")
            return

        add_saved_mail(
            {
                "username": username_label,
                "email": rec["email"],
                "provider": prov,
                "raw": rec["raw"],
            },
            owner_id=uid,
        )
        rec["username"] = username_label
        rec["provider"] = prov
        rec["owner_id"] = uid
        rec["saved"] = True
        rec["one_time"] = False
        rec_id = f"{uid}_saved_{username_label}_{abs(hash(rec['raw'])) % 100000}"
        temp_records[rec_id] = rec

        saved_msg = await update.message.reply_text(
            "✅ **SAVED**\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"• **Username:** `{username_label}`\n"
            f"• **Email:** `{rec['email']}`\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"• `/code {username_label}` — OTP কোড\n"
            f"• `/del {username_label}` — ডিলিট",
            reply_markup=build_saved_mail_keyboard(rec_id, username_label),
            parse_mode="Markdown",
        )
        message_to_rec_id[saved_msg.message_id] = rec_id
        return

    if text == "📧 Hotmail / Outlook":
        await send_hotmail_hub(update.message, uid)
        return
    if text in ("✉️ Gmail", "Gmail"):
        await send_gmail_section(update.message, uid)
        return
    if text in ("💎 Plans & Trial", "Plans"):
        await send_plans_menu(update.message, uid)
        return
    if text == "💾 Saved Accounts":
        await cmd_saved(update, context)
        return
    if text in ("📜 Commands / Help", "📜 Commands"):
        await cmd_commands_help(update, context)
        return
    if text in ("🆘 Help Line", "📞 Support"):
        await send_support_contact(update.message, user=user)
        return

    sec = active_section.get(uid)
    if sec == "bulk":
        if not is_section_unlocked(uid, "bulk"):
            await update.message.reply_text(
                format_locked_card("Bulk Mail", uid),
                reply_markup=build_locked_upgrade_keyboard(uid),
                parse_mode="Markdown",
            )
            return
        await process_bulk_input(update, uid, text)
        return

    is_onetime = sec == "onetime"
    sep = "|" if "|" in text else (":" if ":" in text else "|")
    email_addr = text.split(sep)[0].strip()
    prov = detect_provider_from_line(text, "gmail" if sec == "gmail" else None)

    if is_onetime and prov == "gmail":
        await update.message.reply_text(
            "⚠️ **One Time Use সেকশনে শুধু Hotmail / Outlook ব্যবহার করা যাবে; Gmail সাপোর্ট করে না।**\n"
            "নিয়ম: `mail@outlook.com|refresh_token|client_id`",
            parse_mode="Markdown",
        )
        return

    if not is_onetime and sec == "gmail" and not is_section_unlocked(uid, "gmail"):
        await update.message.reply_text(
            format_locked_card("Gmail", uid),
            reply_markup=build_locked_upgrade_keyboard(uid),
            parse_mode="Markdown",
        )
        return

    ok, reason, codes, platform = inspect_mail_line(text, provider=prov, recent_only=False)

    pending_data = load_json(PENDING_FILE, {"last_checked": []})
    pending_data["last_checked"].append({
        "email": email_addr,
        "ok": ok,
        "reason": reason,
        "codes": codes,
        "platform": platform,
        "provider": prov,
        "by": uid,
    })
    save_json(PENDING_FILE, pending_data)

    if not ok:
        await update.message.reply_text(
            f"❌ `{email_addr}` — {reason}\n"
            "নিয়ম: `mail@outlook.com|refresh_token|client_id` অথবা `user@gmail.com|app_password`\n"
            "Code: ?",
            parse_mode="Markdown",
        )
        return

    rec_id = f"{uid}_{abs(hash(text)) % 1000000}"
    temp_records[rec_id] = {
        "email": email_addr,
        "raw": text,
        "codes": codes,
        "platform": platform,
        "provider": prov,
        "owner_id": uid,
        "saved": False,
        "one_time": is_onetime,
    }

    card_text = format_mail_card(email_addr, codes, platform, one_time=is_onetime)
    keyboard = build_onetime_mail_keyboard(rec_id) if is_onetime else build_unsaved_mail_keyboard(rec_id)

    card_msg = await update.message.reply_text(
        card_text,
        reply_markup=keyboard,
        parse_mode="Markdown",
    )
    message_to_rec_id[card_msg.message_id] = rec_id


def main():
    ensure_files()
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN সেট করা নেই।")
    if ADMIN_ID == 0:
        logger.warning("ADMIN_ID is 0 or not a valid integer! Check Secrets.ADMIN_ID")
    logger.info(f"Starting {BOT_NAME} polling...")
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("plans", cmd_plans))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("bulk", cmd_bulk))
    app.add_handler(CommandHandler("commands", cmd_commands_help))
    app.add_handler(CommandHandler("help", cmd_commands_help))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("remove", cmd_remove))
    app.add_handler(CommandHandler("removesub", cmd_removesub))
    app.add_handler(CommandHandler("block", cmd_block))
    app.add_handler(CommandHandler("unblock", cmd_unblock))
    app.add_handler(CommandHandler("broadcast", cmd_broadcast))
    app.add_handler(CommandHandler("users", cmd_users))
    app.add_handler(CommandHandler("saved", cmd_saved))
    app.add_handler(CommandHandler("edituser", cmd_edituser))
    app.add_handler(CommandHandler("del", cmd_del))
    app.add_handler(CommandHandler("code", cmd_code))
    app.add_handler(CommandHandler("check", cmd_check))
    app.add_handler(PreCheckoutQueryHandler(handle_pre_checkout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, handle_successful_payment))
    app.add_handler(CallbackQueryHandler(handle_button))
    app.add_handler(MessageHandler((filters.TEXT | filters.PHOTO) & ~filters.COMMAND, handle_message))
    app.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()
