import imaplib
import json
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

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0") or "0")

DATA_DIR = Path("data")
USERS_FILE = DATA_DIR / "access_users.json"
SAVED_FILE = DATA_DIR / "saved_mails.json"
PENDING_FILE = DATA_DIR / "pending_items.json"

# ইউজার যখন Save বাটনে চাপবে, তখন তার ইউজারনেম ইনপুটের জন্য সাময়িক স্টেট
awaiting_username = {}
# সাম্প্রতিক আইটেমগুলোর রেফারেন্স (callback_data ছোট রাখার জন্য)
temp_records = {}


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
    except Exception:
        return default


def save_json(path: Path, data):
    ensure_files()
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def is_authorized(user_id: int) -> bool:
    if user_id == ADMIN_ID and ADMIN_ID != 0:
        return True
    users_data = load_json(USERS_FILE, {"allowed_users": []})
    return user_id in users_data.get("allowed_users", [])


def extract_codes(text: str):
    return re.findall(r"\b\d{4,8}\b", text or "")


def check_outlook_oauth(refresh_token: str, client_id: str):
    token_url = "https://login.microsoftonline.com/consumers/oauth2/v2.0/token"
    payload = urllib.parse.urlencode({
        "client_id": client_id,
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "scope": "https://graph.microsoft.com/.default",
    }).encode("utf-8")
    req = urllib.request.Request(token_url, data=payload, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            if "access_token" in body:
                return True, "ACTIVE", []
            return False, "টোকেন পাওয়া যায়নি", []
    except urllib.error.HTTPError as e:
        err_text = e.read().decode("utf-8", errors="ignore")
        dead_markers = ["invalid_grant", "interaction_required", "AADSTS", "expired", "revoked"]
        if any(m.lower() in err_text.lower() for m in dead_markers):
            return False, "OAuth রিফ্রেশ টোকেন নষ্ট বা মেয়াদোত্তীর্ণ", []
        return False, f"OAuth এরর: {err_text[:100]}", []
    except Exception as e:
        return False, f"কানেকশন এরর: {str(e)[:100]}", []


def check_gmail_imap(email_addr: str, app_password: str):
    try:
        mail = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=20)
        mail.login(email_addr, app_password)
        mail.select("INBOX")
        status, data = mail.search(None, "ALL")
        codes = []
        if status == "OK" and data and data[0]:
            msg_ids = data[0].split()[-5:]
            for mid in reversed(msg_ids):
                _, msg_data = mail.fetch(mid, "(BODY[TEXT])")
                for part in msg_data:
                    if isinstance(part, tuple):
                        text = part[1].decode("utf-8", errors="ignore")
                        codes.extend(extract_codes(text))
        mail.logout()
        return True, "ACTIVE", list(dict.fromkeys(codes))
    except imaplib.IMAP4.error as e:
        return False, f"লগইন ব্যর্থ ({str(e)[:90]})", []
    except Exception as e:
        return False, f"IMAP এরর ({str(e)[:90]})", []


def inspect_account_line(raw_line: str):
    parts = [p.strip() for p in raw_line.split("|")]
    email_addr = parts[0]

    # Hotmail/Outlook ফরম্যাট: email|password|refresh_token|client_id
    if len(parts) >= 4 and parts[2] and parts[3]:
        ok, reason, codes = check_outlook_oauth(parts[2], parts[3])
        return email_addr, ok, reason, codes

    # Gmail ফরম্যাট: email|app_password
    if email_addr.lower().endswith("@gmail.com") and len(parts) >= 2 and parts[1]:
        ok, reason, codes = check_gmail_imap(email_addr, parts[1])
        return email_addr, ok, reason, codes

    return email_addr, False, "ফরম্যাট অসম্পূর্ণ বা ভুল", []


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_authorized(uid):
        await update.message.reply_text("আপনার এই বট ব্যবহারের অনুমতি নেই।")
        return
    await update.message.reply_text(
        "স্বাগতম! মেইল পাঠান (যেমন `email|app_password` বা `email|pass|refresh_token|client_id`)।\n\n"
        "কমান্ডসমূহ:\n"
        "• /saved — সেভ করা মেইল ও ইউজারনেম দেখুন\n"
        "• /check — সেভ করা মেইলগুলো সচল আছে কি না চেক করুন\n"
        "• /add <ids> — (Admin) অ্যাক্সেস দিন\n"
        "• /remove <ids> — (Admin) অ্যাক্সেস রিমুভ করুন\n"
        "• /users — (Admin) অ্যাক্সেস লিস্ট দেখুন"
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
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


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
        email_addr, ok, reason, _ = inspect_account_line(item.get("raw", ""))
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
        await query.edit_message_text(f"🗑️ `{email_label}` রিমুভ করা হয়েছে। পরবর্তীতে কোড নেওয়ার সময় এটি বাদ থাকবে।", parse_mode="Markdown")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_authorized(uid):
        await update.message.reply_text("আপনার এই বট ব্যবহারের অনুমতি নেই।")
        return

    text = (update.message.text or "").strip()
    if not text:
        return

    # ইউজার যদি Save বাটনে ক্লিক করার পর ইউজারনেম সেট করতে চায়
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

    # নতুন মেইল/অ্যাকাউন্ট চেক
    email_addr, ok, reason, codes = inspect_account_line(text)

    pending_data = load_json(PENDING_FILE, {"last_checked": []})
    pending_data["last_checked"].append({
        "email": email_addr,
        "ok": ok,
        "reason": reason,
        "codes": codes,
        "by": uid,
    })
    save_json(PENDING_FILE, pending_data)

    if not ok:
        await update.message.reply_text(
            f"❌ এই জিমেইল/মেইলটা **নষ্ট হয়ে গেছে**!\n• মেইল: `{email_addr}`\n• কারণ: {reason}",
            parse_mode="Markdown",
        )
        return

    rec_id = f"{uid}_{abs(hash(text)) % 1000000}"
    temp_records[rec_id] = {"email": email_addr, "raw": text}

    code_text = ", ".join(f"`{c}`" for c in codes) if codes else "নতুন কোড পাওয়া যায়নি"
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("💾 Save", callback_data=f"save_{rec_id}"),
            InlineKeyboardButton("🗑️ Remove", callback_data=f"rem_{rec_id}"),
        ]
    ])

    await update.message.reply_text(
        f"📧 মেইল: `{email_addr}`\n🔢 কোড: {code_text}\n\nএই মেইলটি সেভ করবেন নাকি রিমুভ করবেন?",
        reply_markup=keyboard,
        parse_mode="Markdown",
    )


def main():
    ensure_files()
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN সেট করা নেই।")
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("remove", cmd_remove))
    app.add_handler(CommandHandler("users", cmd_users))
    app.add_handler(CommandHandler("saved", cmd_saved))
    app.add_handler(CommandHandler("check", cmd_check))
    app.add_handler(CallbackQueryHandler(handle_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
