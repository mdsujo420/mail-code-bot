import base64
import email
import html
import imaplib
import json
import logging
import os
import re
import urllib.parse
import urllib.request
from pathlib import Path
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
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

GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
GOOGLE_REDIRECT_URI = os.environ.get("GOOGLE_REDIRECT_URI", "http://localhost").strip()

DATA_DIR = Path("data")
USERS_FILE = DATA_DIR / "access_users.json"
SAVED_FILE = DATA_DIR / "saved_mails.json"
PENDING_FILE = DATA_DIR / "pending_items.json"

awaiting_username = {}
awaiting_gmail_auth = set()
active_section = {}
temp_records = {}
message_to_rec_id = {}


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
        f"&prompt=consent"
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
        resolved_email = email_addr or fetch_gmail_profile_email(access_token)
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

    parts = [p.strip() for p in raw.split("|")]
    email_addr = parts[0]

    if len(parts) == 3 and parts[1] and parts[2]:
        return check_outlook_oauth(email_addr, parts[1], parts[2])

    if len(parts) >= 4 and parts[2] and parts[3]:
        return check_outlook_oauth(email_addr, parts[2], parts[3])

    if (provider_hint == "gmail" or email_addr.lower().endswith("@gmail.com")) and len(parts) >= 2 and parts[1]:
        return check_gmail_imap(email_addr, parts[1])

    return False, "ফরম্যাট অসম্পূর্ণ বা ভুল", [], "?"


def build_mail_keyboard(rec_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("💾 Save", callback_data=f"save_{rec_id}"),
            InlineKeyboardButton("🗑️ Remove", callback_data=f"rem_{rec_id}"),
        ],
        [
            InlineKeyboardButton("🔄 Refresh", callback_data=f"ref_{rec_id}"),
        ],
    ])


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
    ])


def format_mail_card(email_addr: str, codes: list, platform: str) -> str:
    code_val = f"`{codes[0]}`" if codes else "?"
    plat_val = platform if codes and platform else "?"
    return (
        f"📧 `{email_addr}`\n"
        f"Code: {code_val}\n"
        f"Platform: {plat_val}\n\n"
        f"এই মেইলটি সেভ করবেন নাকি রিমুভ করবেন?"
    )


async def send_hotmail_section(target_message, uid: int):
    active_section[uid] = "hotmail"
    saved_data = load_json(SAVED_FILE, {"mails": []})
    hotmail_items = [
        (idx + 1, m)
        for idx, m in enumerate(saved_data.get("mails", []))
        if get_account_provider(m) == "hotmail"
    ]

    buttons = []
    row = []
    for serial, item in hotmail_items[:16]:
        label = f"#{serial} {item.get('username', 'Mail')}"[:24]
        row.append(InlineKeyboardButton(label, callback_data=f"open_saved_{serial}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton("🏠 Main Menu", callback_data="back_start")])

    text = (
        "📧 **Hotmail / Outlook সেকশন**\n\n"
        "• নতুন মেইল চেক করতে পাঠান: `email|refresh_token|client_id`\n"
        "• নিচের সেভ করা বাটনে **এক ক্লিকে** কার্ড এনে **🔄 Refresh** চাপলেই লেটেস্ট OTP দেখা যাবে।"
    )
    await target_message.reply_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="Markdown")


async def send_gmail_section(target_message, uid: int):
    active_section[uid] = "gmail"
    saved_data = load_json(SAVED_FILE, {"mails": []})
    gmail_items = [
        (idx + 1, m)
        for idx, m in enumerate(saved_data.get("mails", []))
        if get_account_provider(m) == "gmail"
    ]

    buttons = []
    row = []
    for serial, item in gmail_items[:16]:
        label = f"#{serial} {item.get('username', 'Gmail')}"[:24]
        row.append(InlineKeyboardButton(label, callback_data=f"switch_gmail_{serial}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    buttons.append([InlineKeyboardButton("🔗 Connect New Gmail (OAuth Link)", callback_data="gmail_auth_link")])
    buttons.append([InlineKeyboardButton("🏠 Main Menu", callback_data="back_start")])

    text = (
        "✉️ **Gmail সেকশন**\n\n"
        f"• সেভ করা Gmail অ্যাকাউন্ট: **{len(gmail_items)}** টি\n"
        "• যেকোনো সেভ করা Gmail-এ ক্লিক করে সরাসরি তার ইনবক্স থেকে OTP তুলতে পারবেন।\n"
        "• নতুন Gmail যুক্ত করতে নিচের **Connect New Gmail** বাটনে চাপুন (একবার সেটআপ হলে আর লগইন লিংক চাইবে না)।"
    )
    await target_message.reply_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="Markdown")


def format_saved_summary_text(mails: list) -> str:
    total, h_cnt, g_cnt = get_saved_counts(mails)
    if not mails:
        return (
            "📌 **সেভ করা অ্যাকাউন্টের হিসাব**\n\n"
            "• মোট সেভ করা অ্যাকাউন্ট: **0**\n"
            "• Hotmail / Outlook: **0**\n"
            "• Gmail: **0**\n\n"
            "এখনও কোনো মেইল সেভ করা হয়নি।"
        )

    lines = [
        "📌 **সেভ করা অ্যাকাউন্টের হিসাব**\n",
        f"• মোট সেভ করা অ্যাকাউন্ট: **{total}**",
        f"• Hotmail / Outlook: **{h_cnt}**",
        f"• Gmail: **{g_cnt}**\n",
        "তালিকা:",
    ]
    for idx, item in enumerate(mails, start=1):
        prov_tag = "Gmail" if get_account_provider(item) == "gmail" else "Hotmail/Outlook"
        lines.append(f"#{idx} [{prov_tag}] | `{item.get('username')}` | `{item.get('email')}`")
    lines.append("\n• কোড দেখতে: `/code <নম্বর বা ইউজারনেম>`\n• রিমুভ করতে: `/del <নম্বর>`")
    return "\n".join(lines)


async def open_saved_account_card(target_message, uid: int, serial: int):
    saved_data = load_json(SAVED_FILE, {"mails": []})
    mails = saved_data.get("mails", [])
    if serial < 1 or serial > len(mails):
        await target_message.reply_text("সেভ করা এই অ্যাকাউন্টটি পাওয়া যায়নি।")
        return

    item = mails[serial - 1]
    prov = get_account_provider(item)
    ok, reason, codes, platform = inspect_account_line(item.get("raw", ""), provider_hint=prov)
    email_addr = item.get("email", "")

    if not ok:
        await target_message.reply_text(
            f"❌ `{email_addr}` (`{item.get('username')}`) — {reason}\nCode: ?",
            parse_mode="Markdown",
        )
        return

    rec_id = f"{uid}_saved_{serial}_{abs(hash(item.get('raw', ''))) % 100000}"
    temp_records[rec_id] = {
        "email": email_addr,
        "raw": item.get("raw", ""),
        "codes": codes,
        "platform": platform,
        "provider": prov,
    }
    card_text = format_mail_card(email_addr, codes, platform)
    keyboard = build_mail_keyboard(rec_id)
    card_msg = await target_message.reply_text(card_text, reply_markup=keyboard, parse_mode="Markdown")
    message_to_rec_id[card_msg.message_id] = rec_id


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    logger.info(f"/start received from user_id={uid}, ADMIN_ID={ADMIN_ID}")
    if not is_authorized(uid):
        await update.message.reply_text(
            f"আপনার এই বট ব্যবহারের অনুমতি নেই। (আপনার ID: `{uid}`)",
            parse_mode="Markdown",
        )
        return

    saved_data = load_json(SAVED_FILE, {"mails": []})
    total, h_cnt, g_cnt = get_saved_counts(saved_data.get("mails", []))

    await update.message.reply_text(
        "স্বাগতম! আপনি কোন সেকশনটি ব্যবহার করতে চান তা নির্বাচন করুন:\n\n"
        f"📊 **সেভ করা হিসাব:** মোট **{total}** | Hotmail/Outlook: **{h_cnt}** | Gmail: **{g_cnt}**\n\n"
        "কমান্ডসমূহ:\n"
        "• `/saved` — সেভ করা মেইলের সংখ্যা ও লিস্ট\n"
        "• `/code <নম্বর বা ইউজারনেম>` — কোড আনুন\n"
        "• `/del <নম্বর>` — সেভ করা মেইল ডিলিট করুন\n"
        "• `/check` — সেভ করা মেইলগুলো সচল আছে কি না চেক করুন",
        reply_markup=build_start_keyboard(),
        parse_mode="Markdown",
    )


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if not context.args:
        await update.message.reply_text("ব্যবহার: /add 111111 222222")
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
    if update.effective_user.id != ADMIN_ID:
        return
    if not context.args:
        await update.message.reply_text("ব্যবহার: /remove 111111 222222")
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
    if update.effective_user.id != ADMIN_ID:
        return
    users_data = load_json(USERS_FILE, {"allowed_users": []})
    await update.message.reply_text(f"বর্তমান অ্যাক্সেস লিস্ট: {users_data.get('allowed_users', [])}")


async def cmd_saved(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update.effective_user.id):
        await update.message.reply_text("আপনার এই বট ব্যবহারের অনুমতি নেই।")
        return

    saved_data = load_json(SAVED_FILE, {"mails": []})
    mails = saved_data.get("mails", [])
    await update.message.reply_text(format_saved_summary_text(mails), parse_mode="Markdown")


async def cmd_del(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update.effective_user.id):
        await update.message.reply_text("আপনার এই বট ব্যবহারের অনুমতি নেই।")
        return
    if not context.args:
        await update.message.reply_text("ব্যবহার: /del <সিরিয়াল নম্বর> (যেমন `/del 1`)", parse_mode="Markdown")
        return

    saved_data = load_json(SAVED_FILE, {"mails": []})
    mails = saved_data.get("mails", [])
    arg = context.args[0].replace("#", "").strip()
    if not arg.isdigit():
        await update.message.reply_text("সঠিক সিরিয়াল নম্বর দিন (যেমন `/del 1`)", parse_mode="Markdown")
        return

    idx = int(arg)
    if idx < 1 or idx > len(mails):
        await update.message.reply_text(f"#{idx} নম্বরে কোনো সেভ করা মেইল নেই।")
        return

    removed_item = mails.pop(idx - 1)
    save_json(SAVED_FILE, saved_data)
    await update.message.reply_text(
        f"🗑️ রিমুভ করা হয়েছে: `#{idx}` | `{removed_item.get('username')}` (`{removed_item.get('email')}`)\n"
        f"এখন চাইলে এই মেইলটি আবার পাঠিয়ে নতুন করে কোড নিতে বা সেভ করতে পারেন।",
        parse_mode="Markdown",
    )


async def cmd_code(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update.effective_user.id):
        await update.message.reply_text("আপনার এই বট ব্যবহারের অনুমতি নেই।")
        return
    if not context.args:
        await update.message.reply_text("ব্যবহার: `/code <নম্বর বা ইউজারনেম>` (যেমন `/code 1`)", parse_mode="Markdown")
        return

    saved_data = load_json(SAVED_FILE, {"mails": []})
    mails = saved_data.get("mails", [])
    query_str = " ".join(context.args).replace("#", "").strip()

    target = None
    if query_str.isdigit():
        pos = int(query_str)
        if 1 <= pos <= len(mails):
            target = mails[pos - 1]
    else:
        for item in mails:
            if (
                str(item.get("username", "")).lower() == query_str.lower()
                or str(item.get("email", "")).lower() == query_str.lower()
            ):
                target = item
                break

    if not target:
        await update.message.reply_text("সেভ করা মেইলের মধ্যে এটি পাওয়া যায়নি। `/saved` দিয়ে লিস্ট দেখুন।", parse_mode="Markdown")
        return

    email_addr = target.get("email", "")
    prov = get_account_provider(target)
    ok, reason, codes, platform = inspect_account_line(target.get("raw", ""), provider_hint=prov)
    if not ok:
        await update.message.reply_text(f"❌ `{email_addr}` — {reason}\nCode: ?", parse_mode="Markdown")
        return

    code_val = f"`{codes[0]}`" if codes else "?"
    plat_val = platform if codes and platform else "?"
    await update.message.reply_text(
        f"📧 `{email_addr}` (`{target.get('username')}`)\nCode: {code_val}\nPlatform: {plat_val}",
        parse_mode="Markdown",
    )


async def cmd_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update.effective_user.id):
        await update.message.reply_text("আপনার এই বট ব্যবহারের অনুমতি নেই।")
        return

    saved_data = load_json(SAVED_FILE, {"mails": []})
    mails = saved_data.get("mails", [])
    if not mails:
        await update.message.reply_text("চেক করার মতো কোনো সেভ করা মেইল নেই।")
        return

    alerts = []
    alive = []
    for idx, item in enumerate(mails, start=1):
        email_addr = item.get("email", "")
        prov = get_account_provider(item)
        ok, reason, _, _ = inspect_account_line(item.get("raw", ""), provider_hint=prov)
        if not ok:
            uname = item.get("username", "unknown")
            alerts.append(f"⚠️ অ্যালার্ট! #{idx} নম্বর (ইউজারনেম: `{uname}`) মেইলটি **নষ্ট হয়ে গেছে** (`{email_addr}`) — {reason}")
        else:
            alive.append(f"✅ #{idx} | `{item.get('username')}` (`{email_addr}`) — সচল")

    msg = ""
    if alerts:
        msg += "\n".join(alerts) + "\n\n"
    if alive:
        msg += "\n".join(alive)
    await update.message.reply_text(msg.strip(), parse_mode="Markdown")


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
    ok, reason, codes, platform = inspect_account_line(rec["raw"], provider_hint=prov)
    if not ok:
        try:
            await target_msg.edit_text(f"❌ `{email_addr}` — {reason}\nCode: ?", parse_mode="Markdown")
        except Exception:
            pass
        return

    rec["codes"] = codes
    rec["platform"] = platform
    card_text = format_mail_card(email_addr, codes, platform)
    keyboard = build_mail_keyboard(rec_id)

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
        saved_data = load_json(SAVED_FILE, {"mails": []})
        total, h_cnt, g_cnt = get_saved_counts(saved_data.get("mails", []))
        await query.message.reply_text(
            "🏠 **মেইন মেনু**\n\n"
            f"📊 মোট সেভ করা অ্যাকাউন্ট: **{total}** | Hotmail/Outlook: **{h_cnt}** | Gmail: **{g_cnt}**\n"
            "একটি সেকশন বেছে নিন:",
            reply_markup=build_start_keyboard(),
            parse_mode="Markdown",
        )

    elif data == "menu_saved":
        saved_data = load_json(SAVED_FILE, {"mails": []})
        await query.message.reply_text(
            format_saved_summary_text(saved_data.get("mails", [])),
            parse_mode="Markdown",
        )

    elif data == "menu_check":
        saved_data = load_json(SAVED_FILE, {"mails": []})
        mails = saved_data.get("mails", [])
        if not mails:
            await query.message.reply_text("চেক করার মতো কোনো সেভ করা মেইল নেই।")
            return
        lines = []
        for idx, item in enumerate(mails, start=1):
            ok, reason, _, _ = inspect_account_line(item.get("raw", ""), provider_hint=get_account_provider(item))
            status_txt = "সচল" if ok else f"নষ্ট ({reason})"
            lines.append(f"{'✅' if ok else '⚠️'} #{idx} | `{item.get('username')}` (`{item.get('email')}`) — {status_txt}")
        await query.message.reply_text("\n".join(lines), parse_mode="Markdown")

    elif data == "gmail_auth_link":
        if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
            await query.message.reply_text(
                "⚠️ Gmail OAuth লিংক তৈরি করতে GOOGLE_CLIENT_ID এবং GOOGLE_CLIENT_SECRET সেট করা থাকতে হবে।"
            )
            return
        awaiting_gmail_auth.add(uid)
        auth_url = build_google_auth_url()
        await query.message.reply_text(
            "🔗 Google লগইন লিংক\n\n"
            f"১. এই লিংকে গিয়ে Gmail-এ লগইন করে অনুমতি দিন:\n{auth_url}\n\n"
            "২. অনুমতি দেওয়ার পর ব্রাউজারের রিডাইরেক্ট লিংক বা code=... অংশটি কপি করে এই চ্যাটে পাঠিয়ে দিন।\n"
            "একবার সেটআপ হয়ে গেলে পরবর্তীতে আর লগইন লিংক লাগবে না।",
            disable_web_page_preview=True,
        )

    elif data.startswith("switch_gmail_") or data.startswith("open_saved_"):
        prefix = "switch_gmail_" if data.startswith("switch_gmail_") else "open_saved_"
        s_str = data.replace(prefix, "", 1)
        if s_str.isdigit():
            await open_saved_account_card(query.message, uid, int(s_str))

    elif data.startswith("save_"):
        rec_id = data.replace("save_", "", 1)
        rec = temp_records.get(rec_id)
        if not rec:
            await query.edit_message_text("এই রেকর্ডটির মেয়াদ শেষ হয়েছে। অনুগ্রহ করে আবার মেইল পাঠান।")
            return
        awaiting_username[uid] = rec
        await query.message.reply_text(
            f"মেইল `{rec['email']}` সেভ করার জন্য একটি **ইউজারনেম** লিখে পাঠান:",
            parse_mode="Markdown",
        )

    elif data.startswith("rem_"):
        rec_id = data.replace("rem_", "", 1)
        rec = temp_records.pop(rec_id, None)
        email_label = rec["email"] if rec else "এই মেইলটি"
        saved_data = load_json(SAVED_FILE, {"mails": []})
        before_len = len(saved_data.get("mails", []))
        saved_data["mails"] = [m for m in saved_data.get("mails", []) if m.get("email") != email_label]
        if len(saved_data["mails"]) < before_len:
            save_json(SAVED_FILE, saved_data)
        await query.edit_message_text(
            f"🗑️ `{email_label}` রিমুভ করা হয়েছে। চাইলে এখনই আবার মেইল পাঠিয়ে কোড নিতে পারেন।",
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

    if uid in awaiting_username:
        rec = awaiting_username.pop(uid)
        username_label = text.replace("\n", " ").strip()
        saved_data = load_json(SAVED_FILE, {"mails": []})
        provider_val = rec.get("provider") or ("gmail" if rec["email"].lower().endswith("@gmail.com") else "hotmail")
        saved_data["mails"].append({
            "username": username_label,
            "email": rec["email"],
            "provider": provider_val,
            "raw": rec["raw"],
            "saved_by": uid,
        })
        save_json(SAVED_FILE, saved_data)
        serial = len(saved_data["mails"])
        await update.message.reply_text(
            f"✅ সেভ হয়ে গেছে!\n• সিরিয়াল: `#{serial}`\n• ইউজারনেম: `{username_label}`\n• সেকশন: `{provider_val}`\n• মেইল: `{rec['email']}`",
            parse_mode="Markdown",
        )
        return

    if uid in awaiting_gmail_auth:
        awaiting_gmail_auth.discard(uid)
        auth_code = extract_google_code(text)
        try:
            tok_resp = exchange_google_code(auth_code)
            access_token = tok_resp.get("access_token")
            refresh_token = tok_resp.get("refresh_token")
            if not access_token:
                await update.message.reply_text("❌ Google থেকে `access_token` পাওয়া যায়নি। আবার চেষ্টা করুন।")
                return
            gmail_addr = fetch_gmail_profile_email(access_token)
            if not refresh_token:
                await update.message.reply_text(
                    f"⚠️ `{gmail_addr}` কানেক্ট হয়েছে, তবে নতুন `refresh_token` আসেনি। Google Account-এ গিয়ে পূর্বের App অনুমতি রিমুভ করে আবার লিংক থেকে অনুমতি দিন।"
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
            }
            card_msg = await update.message.reply_text(
                format_mail_card(gmail_addr, codes, platform),
                reply_markup=build_mail_keyboard(rec_id),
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

    sec_hint = active_section.get(uid)
    email_addr = text.split("|")[0].strip()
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
        await update.message.reply_text(
            f"❌ `{email_addr}` — {reason}\nCode: ?",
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
    }

    card_text = format_mail_card(email_addr, codes, platform)
    keyboard = build_mail_keyboard(rec_id)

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
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("remove", cmd_remove))
    app.add_handler(CommandHandler("users", cmd_users))
    app.add_handler(CommandHandler("saved", cmd_saved))
    app.add_handler(CommandHandler("del", cmd_del))
    app.add_handler(CommandHandler("code", cmd_code))
    app.add_handler(CommandHandler("check", cmd_check))
    app.add_handler(CallbackQueryHandler(handle_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()
