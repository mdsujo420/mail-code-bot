import json
import os
import time
import urllib.parse
import urllib.request
from bot import inspect_account_line, load_json, save_json, PENDING_FILE, SAVED_FILE, USERS_FILE

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_ID = os.environ.get("ADMIN_ID", "").strip()
DURATION_MINUTES = max(1, int(os.environ.get("DURATION_MINUTES", "120") or "120"))
CHECK_INTERVAL_SECONDS = max(10, int(os.environ.get("CHECK_INTERVAL_SECONDS", "300") or "300"))


def send_tg(chat_id: str, text: str):
    if not BOT_TOKEN or not chat_id or not text:
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    data = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "Markdown",
    }).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            resp.read()
    except Exception:
        pass


def broadcast_alert(text: str):
    if ADMIN_ID:
        send_tg(ADMIN_ID, text)
    users_data = load_json(USERS_FILE, {"allowed_users": []})
    for uid in users_data.get("allowed_users", []):
        send_tg(str(uid), text)


def run_cycle():
    # ১. সেভ করা মেইল নষ্ট হয়েছে কি না চেক
    saved_data = load_json(SAVED_FILE, {"mails": []})
    mails = saved_data.get("mails", [])
    dead_saved_alerts = []

    for idx, item in enumerate(mails, start=1):
        email_addr, ok, reason, _ = inspect_account_line(item.get("raw", ""))
        if not ok and not item.get("dead_notified"):
            uname = item.get("username", "unknown")
            dead_saved_alerts.append(
                f"🚨 **অ্যালার্ট!** আপনার সেভ করা **#{idx}** নম্বর জিমেইল/মেইল (**ইউজারনেম: `{uname}`**) নষ্ট হয়ে গেছে!\n"
                f"• মেইল: `{email_addr}`\n• কারণ: {reason}"
            )
            item["dead_notified"] = True

    if dead_saved_alerts:
        save_json(SAVED_FILE, saved_data)
        broadcast_alert("\n\n".join(dead_saved_alerts))

    # ২. সাম্প্রতিক চেক হওয়া মেইলের মধ্যে নষ্ট মেইল থাকলে জানানো
    pending_data = load_json(PENDING_FILE, {"last_checked": []})
    last_checked = pending_data.get("last_checked", [])
    dead_new_alerts = [
        f"❌ এই জিমেইলটা **নষ্ট হয়ে গেছে**: `{x.get('email')}` ({x.get('reason')})"
        for x in last_checked
        if not x.get("ok")
    ]
    if dead_new_alerts:
        broadcast_alert("\n".join(dead_new_alerts))
        pending_data["last_checked"] = []
        save_json(PENDING_FILE, pending_data)


def sleep_until_next_check(seconds: int, end_time: float):
    slept = 0
    while slept < seconds:
        if time.time() >= end_time:
            break
        time.sleep(1)
        slept += 1


def main():
    start_time = time.time()
    end_time = start_time + DURATION_MINUTES * 60
    print(f"Worker started for {DURATION_MINUTES} minute(s), interval={CHECK_INTERVAL_SECONDS}s", flush=True)

    cycle_num = 0
    while time.time() < end_time:
        cycle_num += 1
        print(f"Cycle #{cycle_num} running...", flush=True)
        try:
            run_cycle()
        except Exception as e:
            print(f"Cycle #{cycle_num} error: {e}", flush=True)

        if time.time() >= end_time:
            break

        remaining = end_time - time.time()
        sleep_until_next_check(min(CHECK_INTERVAL_SECONDS, int(remaining)), end_time)

    print("Worker finished cleanly.", flush=True)


if __name__ == "__main__":
    main()
