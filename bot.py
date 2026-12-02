import base64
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
from pathlib import Path
import base64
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
logger = logging.getLogger("mail_bot")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_ID_RAW = os.environ.get("ADMIN_ID", "0").strip()
ADMIN_ID = int(ADMIN_ID_RAW) if ADMIN_ID_RAW.isdigit() else 0

SUPPORT_USERNAME = os.environ.get("SUPPORT_USERNAME", "").strip().lstrip("@")
SUPPORT_PHONE = os.environ.get("SUPPORT_PHONE", "").strip()
SUPPORT_FIRST_NAME = os.environ.get("SUPPORT_FIRST_NAME", "Support").strip() or "Support"
SUPPORT_LAST_NAME = os.environ.get("SUPPORT_LAST_NAME", "").strip()

GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
GOOGLE_REDIRECT_URI = os.environ.get("GOOGLE_REDIRECT_URI", "http://localhost").strip()
AUTH_SERVER_URL = os.environ.get("AUTH_SERVER_URL", "").strip().rstrip("/")
MONGODB_URI = os.environ.get("MONGODB_URI", "").strip()
MONGODB_DB_NAME = os.environ.get("MONGODB_DB", "mail_bot_db").strip() or "mail_bot_db"

DATA_DIR = Path("data")
USERS_FILE = DATA_DIR / "access_users.json"
SAVED_FILE = DATA_DIR / "saved_mails.json"
PENDING_FILE = DATA_DIR / "pending_items.json"

awaiting_username = {}
awaiting_edit_username = {}
awaiting_gmail_auth = set()
active_section = {}
temp_records = {}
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


def get_account_provider(item: dict) -> str:
    prov = (item.get("provider") or "").lower().strip()
    if prov in ("gmail", "hotmail"):
        return prov
    addr = (item.get("email") or "").lower()
    if addr.endswith("@gmail.com"):
        return "gmail"
    return "hotmail"


def get_saved_counts(mails: list):
    total = len(mails)
    hotmail_cnt = sum(1 for m in mails if get_account_provider(m) == "hotmail")
    gmail_cnt = sum(1 for m in mails if get_account_provider(m) == "gmail")
    return total, hotmail_cnt, gmail_cnt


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
        ("Google", ["google", "accounts.google.com", "gmail"]),
        ("Microsoft", ["microsoft", "accountprotection.microsoft.com", "outlook", "hotmail"]),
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


def parse_raw_rfc822(raw_bytes: bytes):
    try:
        msg = email.message_from_bytes(raw_bytes)
        sender = str(msg.get("From") or "")
        subject = str(msg.get("Subject") or "")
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
        return sender, subject, " ".join(parts_text)
    except Exception:
        txt = raw_bytes.decode("utf-8", errors="ignore")
        return "", "", txt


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


def fetch_outlook_graph(access_token: str):
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }
    endpoints = [
        "https://graph.microsoft.com/v1.0/me/messages?$top=15&$select=subject,bodyPreview,body,from",
        "https://graph.microsoft.com/v1.0/me/mailFolders/Inbox/messages?$top=15&$select=subject,bodyPreview,body,from",
        "https://graph.microsoft.com/v1.0/me/mailFolders/JunkEmail/messages?$top=15&$select=subject,bodyPreview,body,from",
    ]
    for url in endpoints:
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                msgs = data.get("value", [])
                for msg in reversed(msgs):
                    subj = msg.get("subject") or ""
                    preview = msg.get("bodyPreview") or ""
                    body_content = ((msg.get("body") or {}).get("content")) or ""
                    sender = (((msg.get("from") or {}).get("emailAddress") or {}).get("address")) or ""
                    codes, platform = extract_code_and_platform(sender, subj, f"{preview} {body_content}")
                    if codes:
                        return codes, platform
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            logger.warning(f"Graph HTTPError {e.code}: {err_body[:150]}")
            continue
        except Exception as e:
            logger.warning(f"Graph error: {e}")
            continue
    return [], "?"


def fetch_outlook_xoauth2(email_addr: str, access_token: str):
    auth_bytes = f"user={email_addr}\x01auth=Bearer {access_token}\x01\x01".encode("utf-8")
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
                                    sender, subj, body_txt = parse_raw_rfc822(part[1])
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
            logger.warning(f"XOAUTH2 ({host}) skipped: {e}")
            continue
    return [], "?"


def check_outlook_oauth(email_addr: str, refresh_token: str, client_id: str):
    scopes_to_try = [
        None,
        "https://outlook.office.com/IMAP.AccessAsUser.All offline_access",
        "https://graph.microsoft.com/Mail.Read offline_access",
    ]
    last_err = ""
    for sc in scopes_to_try:
        try:
            body = request_outlook_token(refresh_token, client_id, scope=sc)
            access_token = body.get("access_token")
            if not access_token:
                continue

            codes, platform = [], "?"
            if sc and "outlook.office.com" in sc:
                codes, platform = fetch_outlook_xoauth2(email_addr, access_token)
            elif sc and "graph.microsoft.com" in sc:
                codes, platform = fetch_outlook_graph(access_token)
            else:
                codes, platform = fetch_outlook_graph(access_token)
                if not codes:
                    codes, platform = fetch_outlook_xoauth2(email_addr, access_token)

            if codes:
                return True, "ACTIVE", codes, platform
            last_err = "OK_NO_CODE"
        except urllib.error.HTTPError as e:
            err_text = e.read().decode("utf-8", errors="ignore")
            logger.warning(f"Outlook OAuth HTTPError (scope={sc}): {err_text[:180]}")
            dead_markers = ["invalid_grant", "interaction_required", "expired", "revoked"]
            if any(m.lower() in err_text.lower() for m in dead_markers):
                if sc is None:
                    last_err = "OAuth রিফ্রেশ টোকেন নষ্ট বা মেয়াদোত্তীর্ণ"
                continue
            last_err = f"OAuth এরর: {err_text[:120]}"
        except Exception as e:
            logger.warning(f"Outlook OAuth Exception (scope={sc}): {e}")
            last_err = f"কানেকশন এরর: {str(e)[:120]}"

    if last_err == "OK_NO_CODE":
        return True, "ACTIVE", [], "?"
    if last_err:
        return False, last_err, [], "?"
    return False, "OAuth রিফ্রেশ টোকেন নষ্ট বা মেয়াদোত্তীর্ণ", [], "?"


def build_google_auth_url() -> str:
    cid = urllib.parse.quote(GOOGLE_CLIENT_ID, safe="")
    ruri = urllib.parse.quote(GOOGLE_REDIRECT_URI, safe="")
    scope = urllib.parse.quote("https://www.googleapis.com/auth/gmail.readonly", safe="")
    return (
        f"https://accounts.google.com/o/oauth2/v2/auth"
        f"?client_id={cid}"
        f"&redirect_uri={ruri}"
        f"&response_type=code"
        f"&scope={scope}"
        f"&access_type=offline"
        f"&prompt=select_account%20consent"
    )


def extract_google_code(raw_input: str) -> str:
    s = (raw_input or "").strip()
    if "code=" in s:
        parsed = urllib.parse.urlparse(s)
        qs = urllib.parse.parse_qs(parsed.query)
        if "code" in qs and qs["code"]:
            return urllib.parse.unquote(qs["code"][0]).strip()
        m = re.search(r"[?&]code=([^&\s]+)", s)
        if m:
            return urllib.parse.unquote(m.group(1)).strip()
    return s


def exchange_google_code(auth_code: str):
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        raise RuntimeError("GOOGLE_CLIENT_ID বা GOOGLE_CLIENT_SECRET সেট করা নেই।")
    token_url = "https://oauth2.googleapis.com/token"
    payload = urllib.parse.urlencode({
        "client_id": GOOGLE_CLIENT_ID,
        "client_secret": GOOGLE_CLIENT_SECRET,
        "code": auth_code,
        "grant_type": "authorization_code",
        "redirect_uri": GOOGLE_REDIRECT_URI,
    }).encode("utf-8")
    req = urllib.request.Request(token_url, data=payload, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def refresh_google_access_token(refresh_token: str):
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        raise RuntimeError("GOOGLE_CLIENT_ID বা GOOGLE_CLIENT_SECRET সেট করা নেই।")
    token_url = "https://oauth2.googleapis.com/token"
    payload = urllib.parse.urlencode({
        "client_id": GOOGLE_CLIENT_ID,
        "client_secret": GOOGLE_CLIENT_SECRET,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }).encode("utf-8")
    req = urllib.request.Request(token_url, data=payload, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_gmail_profile_email(access_token: str) -> str:
    url = "https://gmail.googleapis.com/gmail/v1/users/me/profile"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {access_token}"}, method="GET")
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return (data.get("emailAddress") or "").strip()


def fetch_gmail_api_codes(access_token: str):
    headers = {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}
    list_url = "https://gmail.googleapis.com/gmail/v1/users/me/messages?maxResults=12"
    req = urllib.request.Request(list_url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        msgs = data.get("messages", [])

    for m_ref in msgs:
        mid = m_ref.get("id")
        if not mid:
            continue
        msg_url = f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{mid}?format=full"
        m_req = urllib.request.Request(msg_url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(m_req, timeout=15) as m_resp:
                m_data = json.loads(m_resp.read().decode("utf-8"))
                payload = m_data.get("payload") or {}
                headers_list = payload.get("headers") or []
                sender = ""
                subject = ""
                for h in headers_list:
                    hn = (h.get("name") or "").lower()
                    if hn == "from":
                        sender = h.get("value") or ""
                    elif hn == "subject":
                        subject = h.get("value") or ""

                body_chunks = [m_data.get("snippet") or ""]

                def collect_parts(p):
                    mime = (p.get("mimeType") or "").lower()
                    body = p.get("body") or {}
                    b64_data = body.get("data")
                    if b64_data and ("text/plain" in mime or "text/html" in mime):
                        padded = b64_data + "=" * (-len(b64_data) % 4)
                        try:
                            decoded = base64.urlsafe_b64decode(padded.encode("utf-8")).decode("utf-8", errors="ignore")
                            body_chunks.append(decoded)
                        except Exception:
                            pass
                    for sub in p.get("parts") or []:
                        collect_parts(sub)

                collect_parts(payload)
                codes, platform = extract_code_and_platform(sender, subject, " ".join(body_chunks))
                if codes:
                    return codes, platform
        except Exception:
            continue
    return [], "?"


def check_gmail_oauth_refresh(email_addr: str, refresh_token: str):
    try:
        tok_data = refresh_google_access_token(refresh_token)
        access_token = tok_data.get("access_token")
        if not access_token:
            return False, "Google access_token পাওয়া যায়নি", [], "?"
        fetch_gmail_profile_email(access_token)
        codes, platform = fetch_gmail_api_codes(access_token)
        return True, "ACTIVE", codes, platform
    except urllib.error.HTTPError as e:
        err_text = e.read().decode("utf-8", errors="ignore")
        logger.warning(f"Gmail OAuth HTTPError: {err_text[:180]}")
        return False, f"Google টোকেন ত্রুটি ({err_text[:100]})", [], "?"
    except Exception as e:
        logger.warning(f"Gmail OAuth Exception: {e}")
        return False, f"Gmail সংযোগ এরর ({str(e)[:100]})", [], "?"


def check_gmail_imap(email_addr: str, app_password: str):
    clean_pass = app_password.replace(" ", "")
    try:
        mail = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=15)
        mail.login(email_addr, clean_pass)
        for folder in ["INBOX", '"[Gmail]/Spam"', '"[Gmail]/All Mail"']:
            try:
                status, _ = mail.select(folder)
                if status != "OK":
                    continue
                st, data = mail.search(None, "ALL")
                if st == "OK" and data and data[0]:
                    msg_ids = data[0].split()[-10:]
                    for mid in reversed(msg_ids):
                        _, msg_data = mail.fetch(mid, "(RFC822)")
                        for part in msg_data:
                            if isinstance(part, tuple):
                                sender, subj, body_txt = parse_raw_rfc822(part[1])
                                codes, platform = extract_code_and_platform(sender, subj, body_txt)
                                if codes:
                                    try:
                                        mail.logout()
                                    except Exception:
                                        pass
                                    return True, "ACTIVE", codes, platform
            except Exception:
                continue
        try:
            mail.logout()
        except Exception:
            pass
        return True, "ACTIVE", [], "?"
    except imaplib.IMAP4.error as e:
        return False, f"লগইন ব্যর্থ ({str(e)[:90]})", [], "?"
    except Exception as e:
        return False, f"IMAP এরর ({str(e)[:90]})", [], "?"


def inspect_account_line(raw_line: str, provider_hint: str | None = None):
    raw = (raw_line or "").strip()
    if raw.startswith("GOOGLE_OAUTH|"):
        _, addr, r_tok = (raw.split("|", 2) + ["", ""])[:3]
        return check_gmail_oauth_refresh(addr.strip(), r_tok.strip())

    sep = "|" if "|" in raw else (":" if ":" in raw else "|")
    parts = [p.strip() for p in raw.split(sep)]
    email_addr = parts[0]

    if len(parts) == 3 and parts[1] and parts[2]:
        return check_outlook_oauth(email_addr, parts[1], parts[2])

    if len(parts) >= 4 and parts[2] and parts[3]:
        return check_outlook_oauth(email_addr, parts[2], parts[3])

    if (provider_hint == "gmail" or email_addr.lower().endswith("@gmail.com")) and len(parts) >= 2 and parts[1]:
        return check_gmail_imap(email_addr, parts[1])

    return False, "ফরম্যাট অসম্পূর্ণ বা ভুল", [], "?"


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


def build_start_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📧 Hotmail / Outlook", callback_data="sec_hotmail"),
            InlineKeyboardButton("✉️ Gmail", callback_data="sec_gmail"),
        ],
        [
            InlineKeyboardButton("💾 Saved Accounts", callback_data="menu_saved"),
            InlineKeyboardButton("🔍 Check All", callback_data="menu_check"),
        ],
        [
            InlineKeyboardButton("📜 Commands / Help", callback_data="menu_commands_help"),
            InlineKeyboardButton("📞 Support", callback_data="menu_support"),
        ],
    ])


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
        f"• **Support Username:** `{uname_disp}`\n"
        "────────────────────────\n"
        "• `/start` — মেইন মেনু ও নিচের বাটন চালু করে\n"
        "• `/commands` বা `/help` — কমান্ড ও হেল্প দেখায়\n"
        "• `/saved` — সেভ করা সব মেইলের লিস্ট দেখায়\n"
        "• `/code <user>` — সেভ মেইলের OTP আনে (`/code x1`)\n"
        "• `/edituser <old> <new>` — ইউজারনেম বদলায় (`/edituser x1 x2`)\n"
        "• `/del <user>` — সেভ করা মেইল ডিলিট করে (`/del x1`)\n"
        "• `/check` — সেভ মেইলগুলো সচল কি না চেক করে\n"
        "────────────────────────\n"
        "**হেল্প গাইড:**\n"
        "• Hotmail: `mail@outlook.com|refresh_token|client_id`\n"
        "• Gmail: `mail@gmail.com|xxxx xxxx xxxx xxxx`\n"
        "• OTP কার্ডে রিপ্লাই করলে কোড রিফ্রেশ হয়।\n"
        "────────────────────────\n"
        "**কোনো প্রয়োজন বা দরকার হলে এখানে নক দিন।**"
    )


def format_main_menu_card(total: int, h_cnt: int, g_cnt: int, title: str = "🛡️ MAIL GUARD BOT", user=None) -> str:
    uname_disp = get_support_user_display(user)
    return (
        "┏━━━━━━━━━━━━━━━━━━━━━━┓\n"
        f"┃  {title:<20}┃\n"
        "┗━━━━━━━━━━━━━━━━━━━━━━┛\n"
        f"• **Username:** `{uname_disp}`\n"
        f"• **Saved:** **{total}** টি (G:`{g_cnt}` | H:`{h_cnt}`)\n"
        "────────────────────────\n"
        "• **Hotmail/Outlook:** `email|token|client_id`\n"
        "• **Gmail:** `mail@gmail.com|app_password`\n"
        "────────────────────────\n"
        "• `/commands` বা `/help` — কমান্ড ও হেল্প\n"
        "• `/saved` — সেভ লিস্ট | `/code x1` — OTP\n"
        "• `/edituser x1 x2` — এডিট | `/del x1` — ডিলিট\n"
        "────────────────────────\n"
        "**কোনো প্রয়োজন বা দরকার হলে এখানে নক দিন।**"
    )


def format_mail_card(email_addr: str, codes: list, platform: str, username: str | None = None) -> str:
    code_val = f"`{codes[0]}`" if codes else "?"
    plat_val = platform if codes and platform else "?"
    user_line = f"• **Username:** `{username}`\n" if username else ""
    return (
        "┏━━━━━━━━━━━━━━━━━━━━━━┓\n"
        "┃    ⚡ OTP CODE CARD    ┃\n"
        "┗━━━━━━━━━━━━━━━━━━━━━━┛\n"
        f"{user_line}"
        f"• **Email:** `{email_addr}`\n"
        f"• **Code:** {code_val}\n"
        f"• **Platform:** **{plat_val}**\n"
        "────────────────────────\n"
        "_Save করতে `Save` বাটনে চাপুন, নতুন OTP দেখতে `Refresh` বা এই মেসেজে রিপ্লাই করুন।_"
    )


def format_access_details_card(item: dict) -> str:
    uname = item.get("username", "unknown")
    email_addr = item.get("email", "N/A")
    prov = get_account_provider(item).upper()
    raw_val = item.get("raw") or "সংরক্ষিত নেই"
    return (
        "┏━━━━━━━━━━━━━━━━━━━━━━┓\n"
        "┃   🔐 ACCESS DETAILS  ┃\n"
        "┗━━━━━━━━━━━━━━━━━━━━━━┛\n"
        f"• **Username:** `{uname}`\n"
        f"• **Email:** `{email_addr}`\n"
        f"• **Provider:** `{prov}`\n"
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
        prov = get_account_provider(item)
        uname = item.get("username", "unknown")
        ok, reason, _, _ = inspect_account_line(item.get("raw", ""), provider_hint=prov)
        if ok:
            lines.append(f"• ✅ `{uname}` — সচল")
            lines.append(f"  └ `{email_addr}`")
        else:
            lines.append(f"• ⚠️ `{uname}` — নষ্ট")
            lines.append(f"  └ `{email_addr}` ({reason[:32]})")
    return "\n".join(lines)


def format_gmail_login_card(login_link: str, is_auth_server: bool = True) -> str:
    if is_auth_server:
        return (
            "┏━━━━━━━━━━━━━━━━━━━━━━┓\n"
            "┃   🔗 GMAIL LOGIN LINK ┃\n"
            "┗━━━━━━━━━━━━━━━━━━━━━━┛\n"
            "১. নিচের লিংকে ক্লিক করে Google অ্যাকাউন্ট লগইন করুন।\n"
            "২. অনুমতি দিলে অ্যাকাউন্ট যুক্ত হয়ে যাবে।\n"
            "────────────────────────\n"
            f"🌐 [এখানে ক্লিক করে লগইন করুন]({login_link})"
        )
    return (
        "┏━━━━━━━━━━━━━━━━━━━━━━┓\n"
        "┃   🔗 GOOGLE OAUTH LINK ┃\n"
        "┗━━━━━━━━━━━━━━━━━━━━━━┛\n"
        "১. নিচের লিংকে ক্লিক করে Google অনুমতি দিন।\n"
        "২. এরপর রিডাইরেক্ট লিংক বা `code=...` অংশটি বটে পাঠান।\n"
        "────────────────────────\n"
        f"🌐 [এখানে ক্লিক করে অনুমতি দিন]({login_link})"
    )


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


async def send_hotmail_section(target_message, uid: int):
    active_section[uid] = "hotmail"
    hotmail_items = [
        m for m in get_all_saved_mails() if get_account_provider(m) == "hotmail"
    ]

    buttons = []
    row = []
    for item in hotmail_items[:16]:
        uname = str(item.get("username") or "Mail")
        label = f"⚡ {uname}"[:24]
        row.append(InlineKeyboardButton(label, callback_data=f"codeu_{uname}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton("🏠 Main Menu", callback_data="back_start")])

    text = (
        "┏━━━━━━━━━━━━━━━━━━━━━━┓\n"
        "┃  📧 HOTMAIL / OUTLOOK  ┃\n"
        "┗━━━━━━━━━━━━━━━━━━━━━━┛\n"
        "• **নতুন মেইল দিতে:**\n"
        "  `mail@outlook.com|refresh_token|client_id`\n"
        "• **সেভ করা মেইলের OTP পেতে:** নিচের ইউজারনেম বাটনে চাপুন।"
    )
    await target_message.reply_text(
        text,
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode="Markdown",
    )


async def send_gmail_section(target_message, uid: int):
    active_section[uid] = "gmail"
    gmail_items = [
        m for m in get_all_saved_mails() if get_account_provider(m) == "gmail"
    ]

    buttons = []
    row = []
    for item in gmail_items[:16]:
        uname = str(item.get("username") or "Gmail")
        label = f"⚡ {uname}"[:24]
        row.append(InlineKeyboardButton(label, callback_data=f"codeu_{uname}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    buttons.append([InlineKeyboardButton("🔗 Connect New Gmail", callback_data="gmail_auth_link")])
    buttons.append([InlineKeyboardButton("🏠 Main Menu", callback_data="back_start")])

    text = (
        "┏━━━━━━━━━━━━━━━━━━━━━━┓\n"
        "┃     ✉️ GMAIL SECTION    ┃\n"
        "┗━━━━━━━━━━━━━━━━━━━━━━┛\n"
        f"• **Saved Gmail:** **{len(gmail_items)}** টি\n"
        "────────────────────────\n"
        "• **সহজ নিয়ম (App Password):**\n"
        "  `mail@gmail.com|xxxx xxxx xxxx xxxx`\n"
        "  (বা `mail@gmail.com:app_password`)\n"
        "• **সেভ করা মেইলের OTP পেতে:** নিচের ইউজারনেম বাটনে চাপুন।"
    )
    await target_message.reply_text(
        text,
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode="Markdown",
    )


def format_saved_summary_text(mails: list) -> str:
    total, h_cnt, g_cnt = get_saved_counts(mails)
    db_mode = "MongoDB Cloud" if MONGODB_URI else "Local JSON"
    if not mails:
        return (
            "┏━━━━━━━━━━━━━━━━━━━━━━┓\n"
            "┃   📂 SAVED ACCOUNTS  ┃\n"
            "┗━━━━━━━━━━━━━━━━━━━━━━┛\n"
            f"• **Storage:** `{db_mode}`\n"
            "• **Total:** **0** টি (G:`0` | H:`0`)\n"
            "────────────────────────\n"
            "কোনো মেইল সেভ করা নেই।\n"
            "নতুন মেইল পাঠিয়ে **Save** চেপে ইউজারনেম (যেমন: `x1`) দিন।"
        )

    lines = [
        "┏━━━━━━━━━━━━━━━━━━━━━━┓",
        "┃   📂 SAVED ACCOUNTS  ┃",
        "┗━━━━━━━━━━━━━━━━━━━━━━┛",
        f"• **Storage:** `{db_mode}`",
        f"• **Total:** **{total}** টি (G:`{g_cnt}` | H:`{h_cnt}`)",
        "────────────────────────",
    ]
    for item in mails:
        prov_tag = "G" if get_account_provider(item) == "gmail" else "H"
        uname = item.get("username", "unknown")
        addr = item.get("email", "N/A")
        lines.append(f"• 👤 `{uname}` [{prov_tag}]")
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
    ok, reason, codes, platform = inspect_account_line(item.get("raw", ""), provider_hint=prov)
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
    }
    card_text = format_mail_card(email_addr, codes, platform, username=uname)
    keyboard = build_saved_mail_keyboard(rec_id, uname)
    card_msg = await target_message.reply_text(card_text, reply_markup=keyboard, parse_mode="Markdown")
    message_to_rec_id[card_msg.message_id] = rec_id


async def show_main_menu(target_message, uid: int, title: str = "🛡️ MAIL GUARD BOT", user=None):
    mails = get_all_saved_mails()
    total, h_cnt, g_cnt = get_saved_counts(mails)
    await target_message.reply_text(
        format_main_menu_card(total, h_cnt, g_cnt, title=title, user=user),
        reply_markup=build_bottom_reply_keyboard(),
        parse_mode="Markdown",
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    logger.info(f"/start received from user_id={uid}, ADMIN_ID={ADMIN_ID}")
    if not is_authorized(uid):
        await update.message.reply_text(
            f"আপনার এই বট ব্যবহারের অনুমতি নেই। (আপনার ID: `{uid}`)",
            parse_mode="Markdown",
        )
        return

    active_section.pop(uid, None)
    await show_main_menu(update.message, uid, title="🛡️ MAIL GUARD BOT", user=update.effective_user)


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
            "ব্যবহার: `/edituser <পুরনো_ইউজারনেম> <নতুন_ইউজারনেম>`\nউদাহরণ: `/edituser x1 gmail_main`",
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
    ok, reason, codes, platform = inspect_account_line(target.get("raw", ""), provider_hint=prov)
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
    }
    card_msg = await update.message.reply_text(
        format_mail_card(email_addr, codes, platform, username=uname),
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
    prov = rec.get("provider")
    uname = rec.get("username")
    is_saved = bool(rec.get("saved"))
    ok, reason, codes, platform = inspect_account_line(rec["raw"], provider_hint=prov)
    if not ok:
        try:
            await target_msg.edit_text(f"❌ `{email_addr}` — {reason}\nCode: ?", parse_mode="Markdown")
        except Exception:
            pass
        return

    rec["codes"] = codes
    rec["platform"] = platform
    card_text = format_mail_card(email_addr, codes, platform, username=uname)
    keyboard = build_saved_mail_keyboard(rec_id, uname) if (is_saved and uname) else build_unsaved_mail_keyboard(rec_id)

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
        await send_hotmail_section(query.message, uid)

    elif data == "sec_gmail":
        await send_gmail_section(query.message, uid)

    elif data == "back_start":
        active_section.pop(uid, None)
        awaiting_gmail_auth.discard(uid)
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

    elif data == "gmail_auth_link":
        if AUTH_SERVER_URL:
            login_link = f"{AUTH_SERVER_URL}/login?uid={uid}"
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🌐 Open Login Link", url=login_link)]
            ])
            await query.message.reply_text(
                format_gmail_login_card(login_link, is_auth_server=True),
                reply_markup=kb,
                disable_web_page_preview=True,
                parse_mode="Markdown",
            )
            return

        if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
            await query.message.reply_text(
                "⚠️ Gmail OAuth লিংক তৈরি করতে GOOGLE_CLIENT_ID এবং GOOGLE_CLIENT_SECRET সেট করা থাকতে হবে। সহজ উপায়ে `mail@gmail.com|app_password` পাঠাতে পারেন।",
                parse_mode="Markdown",
            )
            return
        awaiting_gmail_auth.add(uid)
        auth_url = build_google_auth_url()
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🌐 Open Google Auth", url=auth_url)]
        ])
        await query.message.reply_text(
            format_gmail_login_card(auth_url, is_auth_server=False),
            reply_markup=kb,
            disable_web_page_preview=True,
            parse_mode="Markdown",
        )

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
        rec_id = message_to_rec_id.get(replied_msg.message_id)
        if rec_id and rec_id in temp_records:
            await refresh_record_in_place(rec_id, context, replied_msg)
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

        provider_val = rec.get("provider") or ("gmail" if rec["email"].lower().endswith("@gmail.com") else "hotmail")
        add_saved_mail({
            "username": username_label,
            "email": rec["email"],
            "provider": provider_val,
            "raw": rec["raw"],
            "saved_by": uid,
        })
        rec["username"] = username_label
        rec["saved"] = True
        rec_id = f"{uid}_saved_{username_label}_{abs(hash(rec['raw'])) % 100000}"
        temp_records[rec_id] = rec

        saved_msg = await update.message.reply_text(
            "┏━━━━━━━━━━━━━━━━━━━━━━┓\n"
            "┃     ✅ SAVED IN DB     ┃\n"
            "┗━━━━━━━━━━━━━━━━━━━━━━┛\n"
            f"• **Username:** `{username_label}`\n"
            f"• **Type:** `{provider_val}`\n"
            f"• **Email:** `{rec['email']}`\n"
            "────────────────────────\n"
            f"• `/code {username_label}` — OTP কোড\n"
            f"• `/del {username_label}` — ডিলিট",
            reply_markup=build_saved_mail_keyboard(rec_id, username_label),
            parse_mode="Markdown",
        )
        message_to_rec_id[saved_msg.message_id] = rec_id
        return

    if uid in awaiting_gmail_auth:
        awaiting_gmail_auth.discard(uid)
        auth_code = extract_google_code(text)
        try:
            tok_resp = exchange_google_code(auth_code)
            access_token = tok_resp.get("access_token")
            refresh_token = tok_resp.get("refresh_token")
            if not access_token:
                await update.message.reply_text(
                    "❌ Google থেকে `access_token` পাওয়া যায়নি। আবার চেষ্টা করুন অথবা `mail@gmail.com|app_password` পাঠান।"
                )
                return
            gmail_addr = fetch_gmail_profile_email(access_token)
            if not refresh_token:
                await update.message.reply_text(
                    f"⚠️ `{gmail_addr}` কানেক্ট হয়েছে, তবে নতুন `refresh_token` আসেনি। Google Account-এ গিয়ে পূর্বের App অনুমতি রিমুভ করে আবার লিংক থেকে অনুমতি দিন অথবা `app_password` দিয়ে পাঠান।"
                )
                return

            raw_line = f"GOOGLE_OAUTH|{gmail_addr}|{refresh_token}"
            ok, reason, codes, platform = check_gmail_oauth_refresh(gmail_addr, refresh_token)
            if not ok:
                await update.message.reply_text(f"❌ `{gmail_addr}` — {reason}\nCode: ?", parse_mode="Markdown")
                return

            rec_id = f"{uid}_{abs(hash(raw_line)) % 1000000}"
            temp_records[rec_id] = {
                "email": gmail_addr,
                "raw": raw_line,
                "codes": codes,
                "platform": platform,
                "provider": "gmail",
                "saved": False,
            }
            card_msg = await update.message.reply_text(
                format_mail_card(gmail_addr, codes, platform),
                reply_markup=build_unsaved_mail_keyboard(rec_id),
                parse_mode="Markdown",
            )
            message_to_rec_id[card_msg.message_id] = rec_id
            return
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            await update.message.reply_text(f"❌ Google OAuth টোকেন এক্সচেঞ্জ ব্যর্থ: `{err_body[:140]}`", parse_mode="Markdown")
            return
        except Exception as e:
            await update.message.reply_text(f"❌ Google OAuth এরর: `{str(e)[:140]}`", parse_mode="Markdown")
            return

    if text == "📧 Hotmail / Outlook":
        await send_hotmail_section(update.message, uid)
        return
    if text == "✉️ Gmail":
        await send_gmail_section(update.message, uid)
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
        active_section.pop(uid, None)
        await show_main_menu(update.message, uid, title="🏠 MAIN MENU", user=update.effective_user)
        return

    sec_hint = active_section.get(uid)
    sep = "|" if "|" in text else (":" if ":" in text else "|")
    email_addr = text.split(sep)[0].strip()
    ok, reason, codes, platform = inspect_account_line(text, provider_hint=sec_hint)
    provider_val = "gmail" if (sec_hint == "gmail" or email_addr.lower().endswith("@gmail.com")) else "hotmail"

    pending_data = load_json(PENDING_FILE, {"last_checked": []})
    pending_data["last_checked"].append({
        "email": email_addr,
        "ok": ok,
        "reason": reason,
        "codes": codes,
        "platform": platform,
        "by": uid,
    })
    save_json(PENDING_FILE, pending_data)

    if not ok:
        hint_fmt = (
            "`mail@gmail.com|xxxx xxxx xxxx xxxx`"
            if provider_val == "gmail"
            else "`mail@outlook.com|refresh_token|client_id`"
        )
        await update.message.reply_text(
            f"❌ `{email_addr}` — {reason}\n"
            f"সঠিক নিয়ম: {hint_fmt}\n"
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
        "provider": provider_val,
        "saved": False,
    }

    card_text = format_mail_card(email_addr, codes, platform)
    keyboard = build_unsaved_mail_keyboard(rec_id)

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
    logger.info("Starting Telegram bot polling...")
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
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
