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

DATA_DIR = Path("data")
USERS_FILE = DATA_DIR / "access_users.json"
SAVED_FILE = DATA_DIR / "saved_mails.json"
PENDING_FILE = DATA_DIR / "pending_items.json"

awaiting_username = {}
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


def clean_text(raw_html_or_text: str) -> str:
    txt = html.unescape(raw_html_or_text or "")
    # CSS/style/attribute-এর ভেতরের সংখ্যা যাতে OTP না হয় সেজন্য style ও tags পরিষ্কার করা হচ্ছে
    txt = re.sub(r"<style[^>]*>.*?</style>", " ", txt, flags=re.S | re.I)
    txt = re.sub(r"<script[^>]*>.*?</script>", " ", txt, flags=re.S | re.I)
    txt = re.sub(r"\b(?:width|height|border|cellpadding|cellspacing|font-size|line-height|margin|padding)\s*[:=]\s*['\"]?\d+px?['\"]?", " ", txt, flags=re.I)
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

    # প্রথমে সাবজেক্ট বা কোডের কাছাকাছি থাকা OTP প্যাটার্ন খোঁজা হচ্ছে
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

    # না পেলে সব ৪ থেকে ৮ ডিজিটের সংখ্যা বের করা হচ্ছে (সাল বাদ দিয়ে যদি অন্য সংখ্যা থাকে)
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


def check_gmail_imap(email_addr: str, app_password: str):
    try:
        mail = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=15)
        mail.login(email_addr, app_password)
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


def inspect_account_line(raw_line: str):
    parts = [p.strip() for p in raw_line.split("|")]
    email_addr = parts[0]

    if len(parts) == 3 and parts[1] and parts[2]:
        return check_outlook_oauth(email_addr, parts[1], parts[2])

    if len(parts) >= 4 and parts[2] and parts[3]:
        return check_outlook_oauth(email_addr, parts[2], parts[3])

    if email_addr.lower().endswith("@gmail.com") and len(parts) >= 2 and parts[1]:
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


def format_mail_card(email_addr: str, codes: list, platform: str) -> str:
    code_val = f"`{codes[0]}`" if codes else "?"
    plat_val = platform if codes and platform else "?"
    return (
        f"📧 `{email_addr}`\n"
        f"Code: {code_val}\n"
        f"Platform: {plat_val}\n\n"
        f"এই মেইলটি সেভ করবেন নাকি রিমুভ করবেন?"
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
    await update.message.reply_text(
        "স্বাগতম! মেইল পাঠান (যেমন `email|refresh_token|client_id` অথবা `email|app_password`)।\n\n"
        "• কোড আসলে `Code: <কোড>` এবং নিচে `Platform: <প্ল্যাটফর্ম>` দেখাবে; না এলে `Code: ?` থাকবে।\n"
        "• নতুন কোড দেখতে 🔄 Refresh চাপুন বা কার্ড মেসেজে **Reply** দিন—উপরের কার্ডেই আপডেট হবে।\n\n"
        "কমান্ডসমূহ:\n"
        "• /saved — সেভ করা মেইল দেখুন\n"
        "• /code <নম্বর বা ইউজারনেম> — সেভ করা মেইল থেকে কোড আনুন\n"
        "• /del <নম্বর> — সেভ করা মেইল রিমুভ/ডিলিট করুন\n"
        "• /check — সেভ করা মেইলগুলো সচল আছে কি না চেক করুন\n"
        "• /add <ids> — (Admin) অ্যাক্সেস দিন\n"
        "• /remove <ids> — (Admin) অ্যাক্সেস রিমুভ করুন\n"
        "• /users — (Admin) অ্যাক্সেস লিস্ট দেখুন",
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
    if not mails:
        await update.message.reply_text("এখনও কোনো মেইল সেভ করা হয়নি।")
        return

    lines = ["📌 সেভ করা মেইলসমূহ:\n"]
    for idx, item in enumerate(mails, start=1):
        lines.append(f"#{idx} | ইউজারনেম: `{item.get('username')}` | মেইল: `{item.get('email')}`")
    lines.append("\n• কোড দেখতে: `/code <নম্বর বা ইউজারনেম>`\n• রিমুভ করতে: `/del <নম্বর>`")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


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
            if str(item.get("username", "")).lower() == query_str.lower() or str(item.get("email", "")).lower() == query_str.lower():
                target = item
                break

    if not target:
        await update.message.reply_text("সেভ করা মেইলের মধ্যে এটি পাওয়া যায়নি। `/saved` দিয়ে লিস্ট দেখুন।", parse_mode="Markdown")
        return

    email_addr = target.get("email", "")
    ok, reason, codes, platform = inspect_account_line(target.get("raw", ""))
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
        ok, reason, _, _ = inspect_account_line(item.get("raw", ""))
        if not ok:
            uname = item.get("username", "unknown")
            alerts.append(f"⚠️ অ্যালার্ট! #{idx} নম্বর (ইউজারনেম: `{uname}`) জিমেইল/মেইলটি **নষ্ট হয়ে গেছে** (`{email_addr}`) — {reason}")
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
    ok, reason, codes, platform = inspect_account_line(rec["raw"])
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
    if data.startswith("save_"):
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
        saved_data["mails"].append({
            "username": username_label,
            "email": rec["email"],
            "raw": rec["raw"],
            "saved_by": uid,
        })
        save_json(SAVED_FILE, saved_data)
        serial = len(saved_data["mails"])
        await update.message.reply_text(
            f"✅ সেভ হয়ে গেছে!\n• সিরিয়াল: `#{serial}`\n• ইউজারনেম: `{username_label}`\n• মেইল: `{rec['email']}`",
            parse_mode="Markdown",
        )
        return

    email_addr = text.split("|")[0].strip()
    ok, reason, codes, platform = inspect_account_line(text)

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
    temp_records[rec_id] = {"email": email_addr, "raw": text, "codes": codes, "platform": platform}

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
