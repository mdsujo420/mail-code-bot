import json
import logging
import os
import time
import urllib.parse
import urllib.request
from pathlib import Path
from pymongo import MongoClient

from bot import (
    ADMIN_ID,
    BOT_TOKEN,
    MONGODB_URI,
    USER_DATA_ROOT,
    USERS_FILE,
    ensure_files,
    get_account_provider,
    inspect_account_line,
    load_json,
    load_user_mails_file,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("mail_worker")

DURATION_MINUTES_RAW = os.environ.get("DURATION_MINUTES", "120").strip()
CHECK_INTERVAL_RAW = os.environ.get("CHECK_INTERVAL_SECONDS", "300").strip()

DURATION_MINUTES = int(DURATION_MINUTES_RAW) if DURATION_MINUTES_RAW.isdigit() else 120
CHECK_INTERVAL_SECONDS = int(CHECK_INTERVAL_RAW) if CHECK_INTERVAL_RAW.isdigit() else 300

STATE_FILE = Path("data/worker_dead_state.json")


def send_telegram_alert(chat_id: int, text: str):
    if not BOT_TOKEN or not chat_id:
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    data = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "Markdown",
    }).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    try:
        urllib.request.urlopen(req, timeout=15)
    except Exception as e:
        logger.warning(f"Failed to send Telegram alert to {chat_id}: {e}")


def get_worker_mails() -> list:
    if MONGODB_URI:
        try:
            client = MongoClient(MONGODB_URI, serverSelectionTimeoutMS=8000)
            db = client.get_default_database()
            docs = list(db["saved_mails"].find({}, {"_id": 0}))
            client.close()
            if docs:
                return docs
        except Exception as e:
            logger.warning(f"MongoDB read failed in worker, falling back to JSON: {e}")

    all_mails = []
    if USER_DATA_ROOT.exists():
        for entry in sorted(USER_DATA_ROOT.iterdir()):
            if entry.is_dir() and entry.name.isdigit():
                uid = int(entry.name)
                for m in load_user_mails_file(uid):
                    m_copy = dict(m)
                    m_copy.setdefault("saved_by", uid)
                    all_mails.append(m_copy)
    return all_mails


def get_alert_recipients() -> list:
    users_data = load_json(USERS_FILE, {"allowed_users": []})
    recipients = set(int(u) for u in users_data.get("allowed_users", []) if str(u).isdigit())
    if ADMIN_ID != 0:
        recipients.add(int(ADMIN_ID))
    return sorted(recipients)


def load_dead_state() -> set:
    if not STATE_FILE.exists():
        return set()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return set(data.get("notified_dead", []))
    except Exception:
        return set()


def save_dead_state(dead_emails: set):
    ensure_files()
    STATE_FILE.write_text(
        json.dumps({"notified_dead": sorted(dead_emails)}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


def run_check_cycle():
    mails = get_worker_mails()
    if not mails:
        logger.info("No saved mails to check.")
        return

    notified_dead = load_dead_state()
    currently_dead = set()
    recipients = get_alert_recipients()

    for idx, item in enumerate(mails, start=1):
        email_addr = (item.get("email") or "").strip()
        uname = item.get("username", "unknown")
        prov = get_account_provider(item)
        ok, reason, _, _ = inspect_account_line(item.get("raw", ""), provider=prov)

        if not ok:
            currently_dead.add(email_addr)
            if email_addr not in notified_dead:
                alert_msg = (
                    "⚠️ **Dead Account Alert!**\n\n"
                    f"• **Serial:** `#{idx}`\n"
                    f"• **Username:** `{uname}`\n"
                    f"• **Type:** `{prov}`\n"
                    f"• **Email:** `{email_addr}`\n"
                    f"• **Reason:** {reason}"
                )
                for uid in recipients:
                    send_telegram_alert(uid, alert_msg)
        else:
            if email_addr in notified_dead:
                logger.info(f"Account recovered: {email_addr}")

    save_dead_state(currently_dead)
    logger.info(f"Checked {len(mails)} accounts. Dead: {len(currently_dead)}")


def main():
    ensure_files()
    total_seconds = max(60, DURATION_MINUTES * 60)
    interval = max(30, CHECK_INTERVAL_SECONDS)
    start_time = time.time()
    logger.info(f"Starting worker for {DURATION_MINUTES} min (interval={interval}s)...")

    while True:
        try:
            run_check_cycle()
        except Exception as e:
            logger.error(f"Worker cycle error: {e}")

        elapsed = time.time() - start_time
        if elapsed + interval >= total_seconds:
            logger.info("Worker duration completed. Exiting cleanly.")
            break
        time.sleep(interval)


if __name__ == "__main__":
    main()
