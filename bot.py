import datetime
import email
import html
import imaplib
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import datetime
import email
import html
import imaplib
import json
import logging
import os
import re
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
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("mail_guard_bot")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_ID_RAW = os.environ.get("ADMIN_ID", "0").strip()
ADMIN_ID = int(ADMIN_ID_RAW) if ADMIN_ID_RAW.isdigit() else 0

SUPPORT_USERNAME = os.environ.get("SUPPORT_USERNAME", "").strip().lstrip("@")
SUPPORT_PHONE = os.environ.get("SUPPORT_PHONE", "").strip()
SUPPORT_FIRST_NAME = os.environ.get("SUPPORT_FIRST_NAME", "Support").strip() or "Support"
SUPPORT_LAST_NAME = os.environ.get("SUPPORT_LAST_NAME", "").strip()

MONGODB_URI = os.environ.get("MONGODB_URI", "").strip()
MONGODB_DB_NAME = os.environ.get("MONGODB_DB", "mail_bot_db").strip() or "mail_bot_db"

BULK_RECENT_WINDOW_SECONDS = 600

DATA_DIR = Path("data")
USERS_FILE = DATA_DIR / "access_users.json"
SAVED_FILE = DATA_DIR / "saved_mails.json"
PENDING_FILE = DATA_DIR / "pending_items.json"

awaiting_username = {}
awaiting_edit_username = {}
active_section = {}
temp_records = {}
bulk_records = {}
message_to_rec_id = {}

_mongo_client = None


def get_mails_collection():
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
    return db["saved_mails"]


def ensure_files():
    DATA_DIR.mkdir(exist_ok=True)
    if not USERS_FILE.exists():
        USERS_FILE.write_text(json.dumps({"allowed_users": []}, indent=2), encoding="utf-8")
    if not SAVED_FILE.exists():
        SAVED_FILE.write_text(json.dumps({"mails": []}, indent=2), encoding="utf-8")
    if not PENDING_FILE.exists():
        PENDING_FILE.write_text(json.dumps({"last_checked": []}, indent=2), encoding="utf-8")


def load_json(path: Path, default):
    ensure_files()
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning(f"Failed to read {path}: {e}")
        return default


def save_json(path: Path, data):
    ensure_files()
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    content = json.dumps(data, indent=2, ensure_ascii=False)
    tmp_path.write_text(content, encoding="utf-8")
    tmp_path.replace(path)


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


def get_hotmail_saved_mails(all_mails: list | None = None) -> list:
    mails = all_mails if all_mails is not None else get_all_saved_mails()
    return [m for m in mails if get_account_provider(m) != "gmail"]


def get_gmail_saved_mails(all_mails: list | None = None) -> list:
    mails = all_mails if all_mails is not None else get_all_saved_mails()
    return [m for m in mails if get_account_provider(m) == "gmail"]


def get_all_saved_mails() -> list:
    col = get_mails_collection()
    if col is not None:
        try:
            return list(col.find({}, {"_id": 0}))
        except Exception as e:
            logger.warning(f"MongoDB read failed, using JSON fallback: {e}")
    saved_data = load_json(SAVED_FILE, {"mails": []})
    return saved_data.get("mails", [])


def get_mail_by_username(username: str):
    uname = (username or "").strip()
    if not uname:
        return None
    col = get_mails_collection()
    if col is not None:
        try:
            doc = col.find_one({"username": uname}, {"_id": 0})
            if doc:
                return doc
            doc_ci = col.find_one(
                {"username": {"$regex": f"^{re.escape(uname)}$", "$options": "i"}},
                {"_id": 0},
            )
            if doc_ci:
                return doc_ci
        except Exception as e:
            logger.warning(f"MongoDB lookup by username failed, using JSON fallback: {e}")

    for item in get_all_saved_mails():
        if str(item.get("username", "")).lower() == uname.lower():
            return item
    return None


def update_username_in_db(old_username: str, new_username: str):
    old_u = (old_username or "").strip()
    new_u = (new_username or "").strip()
    if not old_u or not new_u:
        return None

    updated_doc = None
    col = get_mails_collection()
    if col is not None:
        try:
            doc = col.find_one({"username": old_u}) or col.find_one(
                {"username": {"$regex": f"^{re.escape(old_u)}$", "$options": "i"}}
            )
            if doc:
                col.update_one({"_id": doc["_id"]}, {"$set": {"username": new_u}})
                doc["username"] = new_u
                doc.pop("_id", None)
                updated_doc = doc
        except Exception as e:
            logger.warning(f"MongoDB username update failed, using JSON fallback: {e}")

    saved_data = load_json(SAVED_FILE, {"mails": []})
    mails = saved_data.get("mails", [])
    changed = False
    for m in mails:
        if str(m.get("username", "")).lower() == old_u.lower():
            m["username"] = new_u
            if updated_doc is None:
                updated_doc = dict(m)
            changed = True
    if changed:
        saved_data["mails"] = mails
        save_json(SAVED_FILE, saved_data)

    return updated_doc


def add_saved_mail(item: dict) -> int:
    uname = (item.get("username") or "").strip()
    col = get_mails_collection()
    if col is not None:
        try:
            existing = None
            if uname:
                existing = col.find_one({"username": uname})
            if not existing and item.get("email"):
                existing = col.find_one({"email": item.get("email")})
            if existing:
                col.update_one({"_id": existing["_id"]}, {"$set": dict(item)})
            else:
                col.insert_one(dict(item))
            return col.count_documents({})
        except Exception as e:
            logger.warning(f"MongoDB insert failed, using JSON fallback: {e}")

    saved_data = load_json(SAVED_FILE, {"mails": []})
    mails = saved_data.get("mails", [])
    replaced = False
    for idx, m in enumerate(mails):
        if (uname and str(m.get("username", "")).lower() == uname.lower()) or (
            item.get("email") and m.get("email") == item.get("email")
        ):
            mails[idx] = dict(item)
            replaced = True
            break
    if not replaced:
        mails.append(dict(item))
    saved_data["mails"] = mails
    save_json(SAVED_FILE, saved_data)
    return len(mails)


def remove_saved_mail_by_username(username: str):
    uname = (username or "").strip()
    if not uname:
        return None

    removed_doc = None
    col = get_mails_collection()
    if col is not None:
        try:
            doc = col.find_one({"username": uname}) or col.find_one(
                {"username": {"$regex": f"^{re.escape(uname)}$", "$options": "i"}}
            )
            if doc:
                col.delete_one({"_id": doc["_id"]})
                doc.pop("_id", None)
                removed_doc = doc
        except Exception as e:
            logger.warning(f"MongoDB delete by username failed, using JSON fallback: {e}")

    saved_data = load_json(SAVED_FILE, {"mails": []})
    mails = saved_data.get("mails", [])
    kept = []
    for m in mails:
        if str(m.get("username", "")).lower() == uname.lower():
            if removed_doc is None:
                removed_doc = m
        else:
            kept.append(m)
    if len(kept) != len(mails):
        saved_data["mails"] = kept
        save_json(SAVED_FILE, saved_data)

    return removed_doc


def remove_saved_mail_by_index(index_1_based: int):
    col = get_mails_collection()
    if col is not None:
        try:
            docs = list(col.find({}))
            if index_1_based < 1 or index_1_based > len(docs):
                return None
            target = docs[index_1_based - 1]
            col.delete_one({"_id": target["_id"]})
            target.pop("_id", None)
            return target
        except Exception as e:
            logger.warning(f"MongoDB delete failed, using JSON fallback: {e}")

    saved_data = load_json(SAVED_FILE, {"mails": []})
    mails = saved_data.get("mails", [])
    if index_1_based < 1 or index_1_based > len(mails):
        return None
    removed = mails.pop(index_1_based - 1)
    saved_data["mails"] = mails
    save_json(SAVED_FILE, saved_data)
    return removed


def remove_saved_mail_by_email(email_addr: str):
    col = get_mails_collection()
    if col is not None:
        try:
            col.delete_many({"email": email_addr})
            return
        except Exception as e:
            logger.warning(f"MongoDB delete by email failed: {e}")

    saved_data = load_json(SAVED_FILE, {"mails": []})
    before_len = len(saved_data.get("mails", []))
    saved_data["mails"] = [m for m in saved_data.get("mails", []) if m.get("email") != email_addr]
    if len(saved_data["mails"]) < before_len:
        save_json(SAVED_FILE, saved_data)


def is_authorized(user_id: int) -> bool:
    if ADMIN_ID != 0 and user_id == ADMIN_ID:
        return True
    users_data = load_json(USERS_FILE, {"allowed_users": []})
    return user_id in users_data.get("allowed_users", [])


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


def inspect_account_line(
    raw_line: str,
    provider: str | None = None,
    provider_hint: str | None = None,
    recent_only: bool = False,
):
    effective_provider = provider if provider is not None else provider_hint
    return inspect_mail_line(raw_line, provider=effective_provider, recent_only=recent_only)


def build_bottom_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [
                KeyboardButton("📧 Hotmail / Outlook"),
                KeyboardButton("✉️ Gmail"),
            ],
            [
                KeyboardButton("💾 Saved Accounts"),
                KeyboardButton("🔍 Check All"),
            ],
            [
                KeyboardButton("📜 Commands / Help"),
                KeyboardButton("📞 Support"),
            ],
            [
                KeyboardButton("🏠 Main Menu"),
            ],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def build_hotmail_hub_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📦 Bulk Mail", callback_data="sec_bulk"),
            InlineKeyboardButton("✉️ Single Mail", callback_data="sec_single"),
        ],
        [
            InlineKeyboardButton("🏠 Main Menu", callback_data="back_start"),
        ],
    ])


def build_single_mail_section_keyboard(hotmail_mails: list) -> InlineKeyboardMarkup:
    rows = []
    row = []
    for item in hotmail_mails[:16]:
        uname = str(item.get("username") or "Mail").strip()
        if not uname:
            continue
        row.append(InlineKeyboardButton(f"⚡ {uname}"[:24], callback_data=f"codeu_{uname}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("⚡ One Time Use", callback_data="sec_onetime")])
    rows.append([InlineKeyboardButton("🏠 Main Menu", callback_data="back_start")])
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
            InlineKeyboardButton("⚡ Get OTP", callback_data=f"codeu_{username}"),
        ],
    ])


def build_saved_list_keyboard(mails: list) -> InlineKeyboardMarkup | None:
    if not mails:
        return None
    rows = []
    for item in mails[:16]:
        uname = str(item.get("username") or "").strip()
        if not uname:
            continue
        rows.append([
            InlineKeyboardButton(f"⚡ {uname}", callback_data=f"codeu_{uname}"),
            InlineKeyboardButton(f"🔐 {uname}", callback_data=f"acc_{uname}"),
            InlineKeyboardButton("✏️", callback_data=f"edit_u_{uname}"),
        ])
    return InlineKeyboardMarkup(rows) if rows else None


def get_support_user_display(user=None) -> str:
    if SUPPORT_USERNAME:
        return f"@{SUPPORT_USERNAME}"
    if user and getattr(user, "username", None):
        return f"@{user.username}"
    return "সেট করা নেই"


def get_support_name_display(user=None) -> str:
    full_env = f"{SUPPORT_FIRST_NAME} {SUPPORT_LAST_NAME}".strip()
    if full_env and full_env != "Support":
        return full_env
    if user:
        full_u = f"{getattr(user, 'first_name', '') or ''} {getattr(user, 'last_name', '') or ''}".strip()
        if full_u:
            return full_u
    return SUPPORT_FIRST_NAME


def format_support_note_text(user=None) -> str:
    uname_disp = get_support_user_display(user)
    name_disp = get_support_name_display(user)
    lines = [
        "┏━━━━━━━━━━━━━━━━━━━━━━┓",
        "┃     📞 SUPPORT INFO    ┃",
        "┗━━━━━━━━━━━━━━━━━━━━━━┛",
        f"• **Username:** `{uname_disp}`",
        f"• **Name:** **{name_disp}**",
    ]
    if SUPPORT_PHONE:
        lines.append(f"• **Phone:** `{SUPPORT_PHONE}`")
    lines.extend([
        "────────────────────────",
        "**কোনো প্রয়োজন বা দরকার হলে এখানে নক দিন।**",
    ])
    return "\n".join(lines)


def format_user_commands_help_card(user=None) -> str:
    uname_disp = get_support_user_display(user)
    return (
        "┏━━━━━━━━━━━━━━━━━━━━━━┓\n"
        "┃  📜 COMMANDS & HELP  ┃\n"
        "┗━━━━━━━━━━━━━━━━━━━━━━┛\n"
        f"• **Support:** `{uname_disp}`\n"
        "────────────────────────\n"
        "• `/start` — মেইন মেনু ও নিচের বাটন চালু করে\n"
        "• `/bulk` — Bulk Mail সেকশন চালু করে\n"
        "• `/stats` — বট ও সেভ মেইলের স্ট্যাটাস দেখায়\n"
        "• `/commands` বা `/help` — কমান্ড ও হেল্প দেখায়\n"
        "• `/saved` — সেভ করা সব মেইল দেখায়\n"
        "• `/code <user>` — সেভ মেইলের OTP আনে (`/code x1`)\n"
        "• `/edituser <old> <new>` — ইউজারনেম বদলায় (`/edituser x1 x2`)\n"
        "• `/del <user>` — সেভ মেইল ডিলিট করে (`/del x1`)\n"
        "• `/check` — সেভ মেইলগুলো সচল কি না চেক করে\n"
        "────────────────────────\n"
        "**সহজ হেল্প গাইড:**\n"
        "• Hotmail/Outlook: `mail@outlook.com|refresh_token|client_id`\n"
        "• Gmail: `user@gmail.com|app_password`\n"
        "• Hotmail/Outlook-এ গিয়ে **Bulk Mail** বা **Single Mail** বেছে নিন।\n"
        "• Single Mail-এ সেভ করা মেইল ও **One Time Use** পাবেন।\n"
        "────────────────────────\n"
        "**কোনো প্রয়োজন বা দরকার হলে এখানে নক দিন।**"
    )


def format_main_menu_card(total: int, title: str = "🛡️ MAIL GUARD BOT", user=None) -> str:
    uname_disp = get_support_user_display(user)
    return (
        "┏━━━━━━━━━━━━━━━━━━━━━━┓\n"
        f"┃  {title:<20}┃\n"
        "┗━━━━━━━━━━━━━━━━━━━━━━┛\n"
        f"• **Username:** `{uname_disp}`\n"
        f"• **Saved Mails:** **{total}** টি\n"
        "────────────────────────\n"
        "• **Hotmail/Outlook:** `mail@outlook.com|refresh_token|client_id`\n"
        "• **Gmail:** `user@gmail.com|app_password`\n"
        "• **সেকশনসমূহ:** `Hotmail / Outlook`, `Gmail`, `Saved Accounts`, `Check All`\n"
        "────────────────────────\n"
        "**কোনো প্রয়োজন বা দরকার হলে এখানে নক দিন।**"
    )


def format_hotmail_hub_card(total_hotmail: int) -> str:
    return (
        "┏━━━━━━━━━━━━━━━━━━━━━━┓\n"
        "┃  📧 HOTMAIL / OUTLOOK  ┃\n"
        "┗━━━━━━━━━━━━━━━━━━━━━━┛\n"
        f"• **Saved Mail:** **{total_hotmail}** টি\n"
        "────────────────────────\n"
        "• **Bulk Mail:** একসাথে অনেক মেইল কপি করে পাঠিয়ে OTP দেখুন\n"
        "• **Single Mail:** সেভ করা মেইল বা **One Time Use** দিয়ে কাজ করুন\n"
        "• **Main Menu:** মূল মেনুতে ফিরে যান"
    )


def format_gmail_section_card(gmail_mails: list) -> str:
    lines = [
        "┏━━━━━━━━━━━━━━━━━━━━━━┓",
        "┃       ✉️ GMAIL       ┃",
        "┗━━━━━━━━━━━━━━━━━━━━━━┛",
        f"• **Saved Gmail:** **{len(gmail_mails)}** টি",
        "────────────────────────",
        "• Gmail অ্যাড ও OTP নিতে পাঠান:\n  `user@gmail.com|app_password`",
        "• সেভ করলে যেকোনো সময় লগইন/সেভড অবস্থায় OTP নিতে পারবেন।",
    ]
    if gmail_mails:
        lines.append("────────────────────────")
        for item in gmail_mails[:12]:
            uname = item.get("username", "unknown")
            addr = item.get("email", "N/A")
            lines.append(f"• 👤 `{uname}` — `{addr}`")
    return "\n".join(lines)


def format_single_mail_section_card(hotmail_mails: list) -> str:
    lines = [
        "┏━━━━━━━━━━━━━━━━━━━━━━┓",
        "┃    ✉️ SINGLE MAIL     ┃",
        "┗━━━━━━━━━━━━━━━━━━━━━━┛",
        f"• **Saved Mail:** **{len(hotmail_mails)}** টি",
        "────────────────────────",
    ]
    if hotmail_mails:
        for item in hotmail_mails[:16]:
            uname = item.get("username", "unknown")
            addr = item.get("email", "N/A")
            lines.append(f"• 👤 `{uname}` — `{addr}`")
    else:
        lines.append("• কোনো সেভ করা মেইল নেই।")
    lines.extend([
        "────────────────────────",
        "• নিচের সেভ করা মেইলের বাটনে চাপুন অথবা মেইল পাঠিয়ে **Save** করুন।",
        "• সেভ না করে সাময়িকভাবে দেখতে **⚡ One Time Use** চাপুন।",
    ])
    return "\n".join(lines)


def format_onetime_section_card() -> str:
    return (
        "┏━━━━━━━━━━━━━━━━━━━━━━┓\n"
        "┃   ⚡ ONE TIME USE    ┃\n"
        "┗━━━━━━━━━━━━━━━━━━━━━━┛\n"
        "• মেইল সেভ না করেই সরাসরি OTP দেখতে পাঠান:\n"
        "  `mail@outlook.com|refresh_token|client_id`\n"
        "  অথবা `user@gmail.com|app_password`\n"
        "────────────────────────\n"
        "• কার্ডে **Refresh** বা **Remove** বাটন থাকবে; ডাটাবেজে সেভ হবে না।"
    )


def format_bulk_section_card() -> str:
    return (
        "┏━━━━━━━━━━━━━━━━━━━━━━┓\n"
        "┃     📦 BULK MAIL     ┃\n"
        "┗━━━━━━━━━━━━━━━━━━━━━━┛\n"
        "• আপনার কাজের সব মেইল একসাথে কপি করে পেস্ট করে সেন্ড করুন:\n"
        "  `mail@outlook.com|refresh_token|client_id`\n"
        "  অথবা `user@gmail.com|app_password`\n"
        "• সাম্প্রতিক **১০ মিনিটের** মধ্যে আসা নতুন কোড চেক করবে।\n"
        "────────────────────────\n"
        "• যে মেইলে কোড আসবে, সেই মেইল ও OTP কার্ডে শো করবে।\n"
        "• রিফ্রেশ বা রিপ্লাই দিলে নতুন কোড আপডেট হয়ে দেখাবে।"
    )


def format_mail_card(email_addr: str, codes: list, platform: str, username: str | None = None, one_time: bool = False) -> str:
    code_val = f"`{codes[0]}`" if codes else "?"
    plat_val = platform if codes and platform else "?"
    user_line = f"• **Username:** `{username}`\n" if username else ""
    mode_line = "• **Mode:** `One Time Use`\n" if one_time else ""
    footer = (
        "_One Time Use কার্ড — নতুন OTP দেখতে `Refresh` বা এই মেসেজে রিপ্লাই করুন।_"
        if one_time
        else "_Save করতে `Save` বাটনে চাপুন, নতুন OTP দেখতে `Refresh` বা এই মেসেজে রিপ্লাই করুন।_"
    )
    return (
        "┏━━━━━━━━━━━━━━━━━━━━━━┓\n"
        "┃    ⚡ OTP CODE CARD    ┃\n"
        "┗━━━━━━━━━━━━━━━━━━━━━━┛\n"
        f"{user_line}"
        f"{mode_line}"
        f"• **Email:** `{email_addr}`\n"
        f"• **Code:** {code_val}\n"
        f"• **Platform:** **{plat_val}**\n"
        "────────────────────────\n"
        f"{footer}"
    )


def format_bulk_card(email_addr: str, codes: list, platform: str) -> str:
    code_val = f"`{codes[0]}`" if codes else "?"
    plat_val = platform if codes and platform else "?"
    return (
        "┏━━━━━━━━━━━━━━━━━━━━━━┓\n"
        "┃    📦 BULK OTP CARD    ┃\n"
        "┗━━━━━━━━━━━━━━━━━━━━━━┛\n"
        f"• **Email:** `{email_addr}`\n"
        f"• **Code:** {code_val}\n"
        f"• **Platform:** **{plat_val}**\n"
        "────────────────────────\n"
        "_নতুন কোড এলে `Refresh` চাপুন বা এই কার্ডে রিপ্লাই দিন।_"
    )


def format_access_details_card(item: dict) -> str:
    uname = item.get("username", "unknown")
    email_addr = item.get("email", "N/A")
    raw_val = item.get("raw") or "সংরক্ষিত নেই"
    return (
        "┏━━━━━━━━━━━━━━━━━━━━━━┓\n"
        "┃   🔐 ACCESS DETAILS  ┃\n"
        "┗━━━━━━━━━━━━━━━━━━━━━━┛\n"
        f"• **Username:** `{uname}`\n"
        f"• **Email:** `{email_addr}`\n"
        f"• **Access:** `{raw_val}`"
    )


def format_check_all_card(mails: list) -> str:
    lines = [
        "┏━━━━━━━━━━━━━━━━━━━━━━┓",
        "┃     🔍 CHECK ALL     ┃",
        "┗━━━━━━━━━━━━━━━━━━━━━━┛",
    ]
    for item in mails:
        email_addr = item.get("email", "")
        uname = item.get("username", "unknown")
        prov = get_account_provider(item)
        ok, reason, _, _ = inspect_mail_line(item.get("raw", ""), provider=prov, recent_only=False)
        if ok:
            lines.append(f"• ✅ `{uname}` — সচল")
            lines.append(f"  └ `{email_addr}`")
        else:
            lines.append(f"• ⚠️ `{uname}` — নষ্ট")
            lines.append(f"  └ `{email_addr}` ({reason[:32]})")
    return "\n".join(lines)


async def send_support_contact(target_message, user=None):
    uname_disp = get_support_user_display(user)
    first_name = get_support_name_display(user).split()[0] if get_support_name_display(user) else "Support"
    last_name = SUPPORT_LAST_NAME or (
        " ".join(get_support_name_display(user).split()[1:])
        if len(get_support_name_display(user).split()) > 1
        else ""
    )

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


async def send_hotmail_hub(target_message, uid: int):
    active_section[uid] = "hotmail_hub"
    hotmail_mails = get_hotmail_saved_mails()
    await target_message.reply_text(
        format_hotmail_hub_card(len(hotmail_mails)),
        reply_markup=build_hotmail_hub_keyboard(),
        parse_mode="Markdown",
    )


async def send_gmail_section(target_message, uid: int):
    active_section[uid] = "gmail"
    gmail_mails = get_gmail_saved_mails()
    kb = build_saved_list_keyboard(gmail_mails)
    await target_message.reply_text(
        format_gmail_section_card(gmail_mails),
        reply_markup=kb or build_bottom_reply_keyboard(),
        parse_mode="Markdown",
    )


async def send_single_mail_section(target_message, uid: int):
    active_section[uid] = "single"
    hotmail_mails = get_hotmail_saved_mails()
    await target_message.reply_text(
        format_single_mail_section_card(hotmail_mails),
        reply_markup=build_single_mail_section_keyboard(hotmail_mails),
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
    active_section[uid] = "bulk"
    await target_message.reply_text(
        format_bulk_section_card(),
        reply_markup=build_bottom_reply_keyboard(),
        parse_mode="Markdown",
    )


def format_saved_summary_text(mails: list) -> str:
    total = len(mails)
    db_mode = "MongoDB Cloud" if MONGODB_URI else "Local JSON"
    if not mails:
        return (
            "┏━━━━━━━━━━━━━━━━━━━━━━┓\n"
            "┃   📂 SAVED ACCOUNTS  ┃\n"
            "┗━━━━━━━━━━━━━━━━━━━━━━┛\n"
            f"• **Storage:** `{db_mode}`\n"
            "• **Total Mail:** **0** টি\n"
            "────────────────────────\n"
            "কোনো মেইল সেভ করা নেই।\n"
            "Single Mail বা Gmail-এ গিয়ে মেইল পাঠিয়ে **Save** চেপে ইউজারনেম (যেমন: `x1`) দিন।"
        )

    lines = [
        "┏━━━━━━━━━━━━━━━━━━━━━━┓",
        "┃   📂 SAVED ACCOUNTS  ┃",
        "┗━━━━━━━━━━━━━━━━━━━━━━┛",
        f"• **Storage:** `{db_mode}`",
        f"• **Total Mail:** **{total}** টি",
        "────────────────────────",
    ]
    for item in mails:
        uname = item.get("username", "unknown")
        addr = item.get("email", "N/A")
        lines.append(f"• 👤 `{uname}`")
        lines.append(f"  └ ✉️ `{addr}`")
    lines.extend([
        "────────────────────────",
        "• `/code <user>` — যেমন: `/code x1`",
        "• `/del <user>` — যেমন: `/del x1`",
        "• `/edituser <old> <new>` — `/edituser x1 x2`",
    ])
    return "\n".join(lines)


async def open_saved_account_by_username(target_message, uid: int, username: str):
    item = get_mail_by_username(username)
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
        "saved": True,
        "one_time": False,
    }
    card_text = format_mail_card(email_addr, codes, platform, username=uname, one_time=False)
    keyboard = build_saved_mail_keyboard(rec_id, uname)
    card_msg = await target_message.reply_text(card_text, reply_markup=keyboard, parse_mode="Markdown")
    message_to_rec_id[card_msg.message_id] = rec_id


async def show_main_menu(target_message, uid: int, title: str = "🛡️ MAIL GUARD BOT", user=None):
    active_section.pop(uid, None)
    total = len(get_all_saved_mails())
    await target_message.reply_text(
        format_main_menu_card(total, title=title, user=user),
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


async def refresh_bulk_in_place(bulk_id: str, target_msg):
    rec = bulk_records.get(bulk_id)
    if not rec:
        try:
            await target_msg.edit_text("🗑️ এই বাল্ক রেকর্ডটি মুছে ফেলা হয়েছে।", parse_mode="Markdown")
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
    uid = update.effective_user.id
    logger.info(f"/start received from user_id={uid}, ADMIN_ID={ADMIN_ID}")
    if not is_authorized(uid):
        await update.message.reply_text(
            f"আপনার এই বট ব্যবহারের অনুমতি নেই। (আপনার ID: `{uid}`)",
            parse_mode="Markdown",
        )
        return

    await show_main_menu(update.message, uid, title="🛡️ MAIL GUARD BOT", user=update.effective_user)


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_authorized(uid):
        await update.message.reply_text("আপনার এই বট ব্যবহারের অনুমতি নেই।")
        return

    mails = get_all_saved_mails()
    gmail_count = len(get_gmail_saved_mails(mails))
    hotmail_count = len(get_hotmail_saved_mails(mails))
    users_data = load_json(USERS_FILE, {"allowed_users": []})
    allowed_count = len(users_data.get("allowed_users", []))
    db_mode = "MongoDB Cloud" if MONGODB_URI else "Local JSON"

    await update.message.reply_text(
        "┏━━━━━━━━━━━━━━━━━━━━━━┓\n"
        "┃      📊 BOT STATS      ┃\n"
        "┗━━━━━━━━━━━━━━━━━━━━━━┛\n"
        f"• **Storage:** `{db_mode}`\n"
        f"• **Total Saved:** **{len(mails)}** টি\n"
        f"• **Hotmail/Outlook:** **{hotmail_count}** টি\n"
        f"• **Gmail:** **{gmail_count}** টি\n"
        f"• **Allowed Users:** **{allowed_count}** জন\n"
        f"• **Active Bulk Items:** **{len(bulk_records)}** টি",
        reply_markup=build_bottom_reply_keyboard(),
        parse_mode="Markdown",
    )


async def cmd_bulk(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_authorized(uid):
        return
    await send_bulk_section(update.message, uid)


async def cmd_commands_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update.effective_user.id):
        return
    await update.message.reply_text(
        format_user_commands_help_card(update.effective_user),
        reply_markup=build_bottom_reply_keyboard(),
        parse_mode="Markdown",
    )


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if ADMIN_ID == 0 or update.effective_user.id != ADMIN_ID:
        return
    if not context.args:
        await update.message.reply_text("ব্যবহার: `/add 111111 222222`", parse_mode="Markdown")
        return

    users_data = load_json(USERS_FILE, {"allowed_users": []})
    current = set(users_data.get("allowed_users", []))
    added = []
    for arg in context.args:
        clean = arg.replace(",", "").strip()
        if clean.isdigit():
            uid = int(clean)
            current.add(uid)
            added.append(uid)

    users_data["allowed_users"] = sorted(current)
    save_json(USERS_FILE, users_data)
    await update.message.reply_text(f"অ্যাক্সেস দেওয়া হয়েছে: {added}\nমোট সক্রিয় ইউজার: {len(current)}")


async def cmd_remove(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if ADMIN_ID == 0 or update.effective_user.id != ADMIN_ID:
        return
    if not context.args:
        await update.message.reply_text("ব্যবহার: `/remove 111111 222222`", parse_mode="Markdown")
        return

    users_data = load_json(USERS_FILE, {"allowed_users": []})
    current = set(users_data.get("allowed_users", []))
    removed = []
    for arg in context.args:
        clean = arg.replace(",", "").strip()
        if clean.isdigit():
            uid = int(clean)
            if uid in current:
                current.remove(uid)
                removed.append(uid)

    users_data["allowed_users"] = sorted(current)
    save_json(USERS_FILE, users_data)
    await update.message.reply_text(f"অ্যাক্সেস রিমুভ করা হয়েছে: {removed}\nমোট সক্রিয় ইউজার: {len(current)}")


async def cmd_users(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if ADMIN_ID == 0 or update.effective_user.id != ADMIN_ID:
        return
    users_data = load_json(USERS_FILE, {"allowed_users": []})
    await update.message.reply_text(f"বর্তমান অ্যাক্সেস লিস্ট: {users_data.get('allowed_users', [])}")


async def cmd_saved(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update.effective_user.id):
        await update.message.reply_text("আপনার এই বট ব্যবহারের অনুমতি নেই।")
        return

    mails = get_all_saved_mails()
    await update.message.reply_text(
        format_saved_summary_text(mails),
        reply_markup=build_saved_list_keyboard(mails),
        parse_mode="Markdown",
    )


async def cmd_edituser(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update.effective_user.id):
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
    updated = update_username_in_db(old_u, new_u)
    if not updated:
        await update.message.reply_text(f"❌ `{old_u}` নামে কোনো অ্যাকাউন্ট পাওয়া যায়নি।", parse_mode="Markdown")
        return

    await update.message.reply_text(
        "┏━━━━━━━━━━━━━━━━━━━━━━┓\n"
        "┃   ✏️ USERNAME UPDATED  ┃\n"
        "┗━━━━━━━━━━━━━━━━━━━━━━┛\n"
        f"• **Old:** `{old_u}`\n"
        f"• **New:** `{new_u}`\n"
        f"• **Email:** `{updated.get('email')}`",
        reply_markup=build_access_card_keyboard(new_u),
        parse_mode="Markdown",
    )


async def cmd_del(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update.effective_user.id):
        await update.message.reply_text("আপনার এই বট ব্যবহারের অনুমতি নেই।")
        return
    if not context.args:
        await update.message.reply_text(
            "ব্যবহার: `/del <username>`\nউদাহরণ: `/del x1`",
            parse_mode="Markdown",
        )
        return

    arg = " ".join(context.args).strip()
    removed_item = remove_saved_mail_by_username(arg)
    if not removed_item and arg.replace("#", "").isdigit():
        removed_item = remove_saved_mail_by_index(int(arg.replace("#", "")))

    if not removed_item:
        await update.message.reply_text(f"⚠️ `{arg}` নামে কোনো সেভ করা মেইল পাওয়া যায়নি।", parse_mode="Markdown")
        return

    await update.message.reply_text(
        f"🗑️ রিমুভ করা হয়েছে: `{removed_item.get('username')}` (`{removed_item.get('email')}`)",
        parse_mode="Markdown",
    )


async def cmd_code(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update.effective_user.id):
        await update.message.reply_text("আপনার এই বট ব্যবহারের অনুমতি নেই।")
        return
    if not context.args:
        await update.message.reply_text(
            "ব্যবহার: `/code <username>`\nউদাহরণ: `/code x1`",
            parse_mode="Markdown",
        )
        return

    query_str = " ".join(context.args).strip()
    target = get_mail_by_username(query_str)

    if not target and query_str.replace("#", "").isdigit():
        mails = get_all_saved_mails()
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

    rec_id = f"{update.effective_user.id}_cmd_{uname}_{abs(hash(target.get('raw', ''))) % 100000}"
    temp_records[rec_id] = {
        "email": email_addr,
        "raw": target.get("raw", ""),
        "codes": codes,
        "platform": platform,
        "provider": prov,
        "username": uname,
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
    if not is_authorized(update.effective_user.id):
        await update.message.reply_text("আপনার এই বট ব্যবহারের অনুমতি নেই।")
        return

    mails = get_all_saved_mails()
    if not mails:
        await update.message.reply_text("চেক করার মতো কোনো সেভ করা মেইল নেই। আগে মেইল পাঠিয়ে **Save** করুন।", parse_mode="Markdown")
        return

    await update.message.reply_text(format_check_all_card(mails), parse_mode="Markdown")


async def refresh_record_in_place(rec_id: str, context: ContextTypes.DEFAULT_TYPE, target_msg):
    rec = temp_records.get(rec_id)
    if not rec:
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
    query = update.callback_query
    await query.answer()
    uid = query.from_user.id
    if not is_authorized(uid):
        await query.edit_message_text("আপনার অনুমতি নেই।")
        return

    data = query.data or ""

    if data == "sec_hotmail":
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
        await show_main_menu(query.message, uid, title="🏠 MAIN MENU", user=query.from_user)

    elif data == "menu_saved":
        mails = get_all_saved_mails()
        await query.message.reply_text(
            format_saved_summary_text(mails),
            reply_markup=build_saved_list_keyboard(mails),
            parse_mode="Markdown",
        )

    elif data == "menu_check":
        mails = get_all_saved_mails()
        if not mails:
            await query.message.reply_text("চেক করার মতো কোনো সেভ করা মেইল নেই। আগে মেইল পাঠিয়ে **Save** করুন।", parse_mode="Markdown")
            return
        await query.message.reply_text(format_check_all_card(mails), parse_mode="Markdown")

    elif data == "menu_commands_help":
        await query.message.reply_text(
            format_user_commands_help_card(query.from_user),
            reply_markup=build_bottom_reply_keyboard(),
            parse_mode="Markdown",
        )

    elif data == "menu_support":
        await send_support_contact(query.message, user=query.from_user)

    elif data.startswith("bref_"):
        bulk_id = data.replace("bref_", "", 1)
        await refresh_bulk_in_place(bulk_id, query.message)

    elif data.startswith("bdel_"):
        bulk_id = data.replace("bdel_", "", 1)
        rec = bulk_records.pop(bulk_id, None)
        addr = rec["email"] if rec else "বাল্ক আইটেম"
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
        item = get_mail_by_username(uname)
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
        item = get_mail_by_username(uname)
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
        removed = remove_saved_mail_by_username(uname)
        if removed:
            await query.edit_message_text(f"🗑️ `{uname}` ডিলিট করা হয়েছে।", parse_mode="Markdown")
        else:
            await query.message.reply_text(f"⚠️ `{uname}` ডিলিট করা যায়নি বা পাওয়া যায়নি।", parse_mode="Markdown")

    elif data.startswith("save_"):
        rec_id = data.replace("save_", "", 1)
        rec = temp_records.get(rec_id)
        if not rec:
            await query.edit_message_text("এই রেকর্ডটির মেয়াদ শেষ হয়েছে। অনুগ্রহ করে আবার মেইল পাঠান।")
            return
        awaiting_username[uid] = rec
        await query.message.reply_text(
            f"মেইল `{rec['email']}` সেভ করার জন্য একটি **ইউজারনেম** লিখে পাঠান\n"
            f"উদাহরণ: `x1` বা `mail_01` (স্পেস ছাড়া)",
            parse_mode="Markdown",
        )

    elif data.startswith("rem_"):
        rec_id = data.replace("rem_", "", 1)
        rec = temp_records.pop(rec_id, None)
        email_label = rec["email"] if rec else "এই মেইলটি"
        if rec and not rec.get("one_time"):
            remove_saved_mail_by_email(email_label)
        await query.edit_message_text(
            f"🗑️ `{email_label}` রিমুভ করা হয়েছে।",
            parse_mode="Markdown",
        )

    elif data.startswith("ref_"):
        rec_id = data.replace("ref_", "", 1)
        await refresh_record_in_place(rec_id, context, query.message)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_authorized(uid):
        await update.message.reply_text("আপনার এই বট ব্যবহারের অনুমতি নেই।")
        return

    text = (update.message.text or "").strip()
    if not text:
        return

    if update.message.reply_to_message:
        replied_msg = update.message.reply_to_message
        mapped = message_to_rec_id.get(replied_msg.message_id)
        if mapped and mapped.startswith("bulk:"):
            bulk_id = mapped.replace("bulk:", "", 1)
            await refresh_bulk_in_place(bulk_id, replied_msg)
            return
        if mapped and mapped in temp_records:
            await refresh_record_in_place(mapped, context, replied_msg)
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

        updated = update_username_in_db(old_u, new_u)
        if not updated:
            await update.message.reply_text(f"❌ `{old_u}` আপডেট করা যায়নি।", parse_mode="Markdown")
            return

        await update.message.reply_text(
            "┏━━━━━━━━━━━━━━━━━━━━━━┓\n"
            "┃   ✏️ USERNAME UPDATED  ┃\n"
            "┗━━━━━━━━━━━━━━━━━━━━━━┛\n"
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
        add_saved_mail({
            "username": username_label,
            "email": rec["email"],
            "provider": prov,
            "raw": rec["raw"],
            "saved_by": uid,
        })
        rec["username"] = username_label
        rec["provider"] = prov
        rec["saved"] = True
        rec["one_time"] = False
        rec_id = f"{uid}_saved_{username_label}_{abs(hash(rec['raw'])) % 100000}"
        temp_records[rec_id] = rec

        saved_msg = await update.message.reply_text(
            "┏━━━━━━━━━━━━━━━━━━━━━━┓\n"
            "┃     ✅ SAVED IN DB     ┃\n"
            "┗━━━━━━━━━━━━━━━━━━━━━━┛\n"
            f"• **Username:** `{username_label}`\n"
            f"• **Email:** `{rec['email']}`\n"
            "────────────────────────\n"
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
    if text in ("📦 Bulk Mail", "📦 Bulk"):
        await send_bulk_section(update.message, uid)
        return
    if text == "✉️ Single Mail":
        await send_single_mail_section(update.message, uid)
        return
    if text == "💾 Saved Accounts":
        await cmd_saved(update, context)
        return
    if text == "🔍 Check All":
        await cmd_check(update, context)
        return
    if text in ("📜 Commands / Help", "📜 Commands"):
        await cmd_commands_help(update, context)
        return
    if text == "📞 Support":
        await send_support_contact(update.message, user=update.effective_user)
        return
    if text == "🏠 Main Menu":
        await show_main_menu(update.message, uid, title="🏠 MAIN MENU", user=update.effective_user)
        return

    sec = active_section.get(uid)
    if sec == "bulk":
        await process_bulk_input(update, uid, text)
        return

    is_onetime = sec == "onetime"
    sep = "|" if "|" in text else (":" if ":" in text else "|")
    email_addr = text.split(sep)[0].strip()
    prov = detect_provider_from_line(text, "gmail" if sec == "gmail" else None)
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
    logger.info("Starting Mail Guard bot polling...")
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("bulk", cmd_bulk))
    app.add_handler(CommandHandler("commands", cmd_commands_help))
    app.add_handler(CommandHandler("help", cmd_commands_help))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("remove", cmd_remove))
    app.add_handler(CommandHandler("users", cmd_users))
    app.add_handler(CommandHandler("saved", cmd_saved))
    app.add_handler(CommandHandler("edituser", cmd_edituser))
    app.add_handler(CommandHandler("del", cmd_del))
    app.add_handler(CommandHandler("code", cmd_code))
    app.add_handler(CommandHandler("check", cmd_check))
    app.add_handler(CallbackQueryHandler(handle_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()
