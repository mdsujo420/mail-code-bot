import html
import json
import os
import secrets
import urllib.parse
import urllib.request
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from pymongo import MongoClient

app = FastAPI()

GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
GOOGLE_REDIRECT_URI = os.environ.get("GOOGLE_REDIRECT_URI", "").strip()
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
MONGODB_URI = os.environ.get("MONGODB_URI", "").strip()

STATE_STORE = {}


def get_mails_collection():
    if not MONGODB_URI:
        return None
    client = MongoClient(MONGODB_URI, serverSelectionTimeoutMS=8000)
    db = client.get_default_database()
    return db["saved_mails"]


def upsert_gmail_in_db(uid: int, email_addr: str, raw_credential: str):
    col = get_mails_collection()
    if col is None:
        return
    existing = col.find_one({"email": email_addr})
    doc = {
        "username": email_addr.split("@")[0],
        "email": email_addr,
        "provider": "gmail",
        "raw": raw_credential,
        "saved_by": uid,
    }
    if existing:
        col.update_one({"_id": existing["_id"]}, {"$set": doc})
    else:
        col.insert_one(doc)


def send_telegram_message(chat_id: int, text: str):
    if not BOT_TOKEN or not chat_id:
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    try:
        urllib.request.urlopen(req, timeout=15)
    except Exception:
        pass


def render_styled_box(
    title: str,
    message: str,
    badge_text: str = "GMAIL OAUTH",
    accent_color: str = "#38bdf8",
    button_text: str | None = None,
    button_url: str | None = None,
    copy_box_text: str | None = None,
) -> str:
    safe_title = html.escape(title)
    safe_msg = html.escape(message)
    safe_badge = html.escape(badge_text)

    btn_html = ""
    if button_text and button_url:
        btn_html = f"""
        <a class="action-btn" href="{html.escape(button_url)}">
          {html.escape(button_text)}
        </a>
        """

    copy_html = ""
    if copy_box_text:
        safe_copy = html.escape(copy_box_text)
        copy_html = f"""
        <div class="token-box" id="tokenBox">{safe_copy}</div>
        <button class="copy-btn" type="button" onclick="copyToken()">📋 কপি করুন</button>
        <div class="copy-note" id="copyNote"></div>
        <script>
          function copyToken() {{
            const txt = document.getElementById("tokenBox").innerText;
            navigator.clipboard.writeText(txt).then(() => {{
              document.getElementById("copyNote").innerText = "✅ কপি হয়ে গেছে!";
            }}).catch(() => {{
              document.getElementById("copyNote").innerText = "বক্স থেকে ম্যানুয়ালি কপি করুন।";
            }});
          }}
        </script>
        """

    return f"""
    <!DOCTYPE html>
    <html lang="bn">
    <head>
      <meta charset="UTF-8" />
      <meta name="viewport" content="width=device-width, initial-scale=1.0" />
      <title>{safe_title}</title>
      <style>
        * {{ box-sizing: border-box; }}
        body {{
          margin: 0;
          min-height: 100vh;
          display: flex;
          align-items: center;
          justify-content: center;
          padding: 20px;
          font-family: "Segoe UI", Roboto, Arial, sans-serif;
          background: radial-gradient(circle at top, #1e293b 0%, #090d16 100%);
          color: #f8fafc;
        }}
        .glass-card {{
          width: 100%;
          max-width: 420px;
          background: rgba(15, 23, 42, 0.92);
          border: 1px solid rgba(148, 163, 184, 0.2);
          border-top: 4px solid {accent_color};
          border-radius: 18px;
          padding: 28px 24px;
          text-align: center;
          box-shadow: 0 24px 60px rgba(0, 0, 0, 0.55);
        }}
        .badge {{
          display: inline-block;
          font-size: 11px;
          font-weight: 700;
          letter-spacing: 0.8px;
          text-transform: uppercase;
          padding: 5px 12px;
          border-radius: 999px;
          background: rgba(255, 255, 255, 0.07);
          color: {accent_color};
          border: 1px solid rgba(255, 255, 255, 0.12);
          margin-bottom: 14px;
        }}
        h2 {{
          margin: 0 0 10px;
          font-size: 22px;
          font-weight: 700;
          color: #ffffff;
        }}
        p {{
          margin: 0;
          font-size: 14px;
          line-height: 1.65;
          color: #cbd5e1;
        }}
        .action-btn {{
          display: inline-block;
          margin-top: 22px;
          padding: 13px 24px;
          border-radius: 12px;
          background: linear-gradient(135deg, #2563eb, #1d4ed8);
          color: #ffffff;
          font-size: 15px;
          font-weight: 600;
          text-decoration: none;
          box-shadow: 0 10px 24px rgba(37, 99, 235, 0.35);
          transition: transform 0.15s ease;
        }}
        .action-btn:hover {{
          transform: translateY(-1px);
        }}
        .token-box {{
          margin-top: 16px;
          padding: 12px;
          border-radius: 10px;
          background: #020617;
          border: 1px dashed rgba(148, 163, 184, 0.35);
          color: #7dd3fc;
          font-family: monospace;
          font-size: 12px;
          word-break: break-all;
          text-align: left;
        }}
        .copy-btn {{
          margin-top: 10px;
          padding: 8px 16px;
          border: none;
          border-radius: 8px;
          background: #1e293b;
          color: #f8fafc;
          font-size: 13px;
          cursor: pointer;
          border: 1px solid rgba(148, 163, 184, 0.25);
        }}
        .copy-note {{
          margin-top: 8px;
          font-size: 12px;
          color: #4ade80;
          min-height: 16px;
        }}
      </style>
    </head>
    <body>
      <div class="glass-card">
        <div class="badge">{safe_badge}</div>
        <h2>{safe_title}</h2>
        <p>{safe_msg}</p>
        {btn_html}
        {copy_html}
      </div>
    </body>
    </html>
    """


@app.get("/")
def home():
    return {"status": "ok", "service": "gmail-oauth-server"}


@app.get("/login", response_class=HTMLResponse)
def login_page(uid: int):
    if not GOOGLE_CLIENT_ID or not GOOGLE_REDIRECT_URI:
        return HTMLResponse(
            render_styled_box(
                title="সার্ভার কনফিগারেশন বাকি",
                message="GOOGLE_CLIENT_ID অথবা GOOGLE_REDIRECT_URI সেট করা নেই।",
                badge_text="CONFIG ERROR",
                accent_color="#f87171",
            ),
            status_code=500,
        )

    state = secrets.token_urlsafe(16)
    STATE_STORE[state] = uid

    params = urllib.parse.urlencode({
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": GOOGLE_REDIRECT_URI,
        "response_type": "code",
        "scope": "https://www.googleapis.com/auth/gmail.readonly",
        "access_type": "offline",
        "prompt": "select_account consent",
        "state": state,
    })
    auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{params}"

    return HTMLResponse(
        render_styled_box(
            title="Gmail অ্যাকাউন্ট কানেক্ট করুন",
            message="নিচের বাটনে ক্লিক করে নতুন করে Google-এ লগইন করুন অথবা যে Gmail অ্যাকাউন্ট থেকে OTP নিতে চান সেটি সিলেক্ট করুন।",
            badge_text="SECURE AUTH",
            accent_color="#38bdf8",
            button_text="Continue with Google",
            button_url=auth_url,
        )
    )


@app.get("/callback", response_class=HTMLResponse)
def oauth_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    if error:
        return HTMLResponse(
            render_styled_box(
                title="Google লগইন বাতিল বা ত্রুটি",
                message=f"Google থেকে ত্রুটি এসেছে: {error}",
                badge_text="AUTH ERROR",
                accent_color="#f87171",
            ),
            status_code=400,
        )

    uid = STATE_STORE.pop(state, None)
    if not uid or not code:
        return HTMLResponse(
            render_styled_box(
                title="লিংকের মেয়াদ শেষ বা অবৈধ",
                message="অনুগ্রহ করে Telegram বট থেকে আবার নতুন করে Login লিংক নিয়ে চেষ্টা করুন।",
                badge_text="EXPIRED",
                accent_color="#fbbf24",
            ),
            status_code=400,
        )

    token_url = "https://oauth2.googleapis.com/token"
    payload = urllib.parse.urlencode({
        "client_id": GOOGLE_CLIENT_ID,
        "client_secret": GOOGLE_CLIENT_SECRET,
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": GOOGLE_REDIRECT_URI,
    }).encode("utf-8")

    try:
        req = urllib.request.Request(token_url, data=payload, method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            tok_data = json.loads(resp.read().decode("utf-8"))

        access_token = tok_data.get("access_token")
        refresh_token = tok_data.get("refresh_token")

        prof_req = urllib.request.Request(
            "https://gmail.googleapis.com/gmail/v1/users/me/profile",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        with urllib.request.urlopen(prof_req, timeout=15) as p_resp:
            email_addr = json.loads(p_resp.read().decode("utf-8")).get("emailAddress", "")

        if not refresh_token:
            send_telegram_message(
                uid,
                f"⚠️ {email_addr} সিলেক্ট হয়েছে, কিন্তু নতুন refresh_token আসেনি। Google Account-এর Third-party apps & services থেকে পূর্বের অনুমতি রিমুভ করে আবার চেষ্টা করুন।",
            )
            return HTMLResponse(
                render_styled_box(
                    title="নতুন Refresh Token পাওয়া যায়নি",
                    message=f"{email_addr} অ্যাকাউন্টের পূর্বের অনুমতি রিমুভ করে আবার বট থেকে লিংক নিয়ে চেষ্টা করুন।",
                    badge_text="TOKEN WARNING",
                    accent_color="#fbbf24",
                )
            )

        raw_credential = f"GOOGLE_OAUTH|{email_addr}|{refresh_token}"
        upsert_gmail_in_db(uid, email_addr, raw_credential)
        send_telegram_message(
            uid,
            f"✅ Gmail কানেক্ট ও ডাটাবেসে সেভ হয়েছে: {email_addr}\n\nকোড কার্ড দেখতে নিচের লাইনটি কপি করে বটে পাঠাতে পারেন:\n\n{raw_credential}",
        )
        return HTMLResponse(
            render_styled_box(
                title="সফলভাবে কানেক্ট হয়েছে!",
                message=f"অ্যাকাউন্ট ({email_addr}) যুক্ত হয়েছে। এখন Telegram বটে ফিরে গিয়ে /saved বা Gmail সেকশন চেক করুন।",
                badge_text="CONNECTED",
                accent_color="#4ade80",
                copy_box_text=raw_credential,
            )
        )

    except Exception as e:
        return HTMLResponse(
            render_styled_box(
                title="টোকেন এক্সচেঞ্জ ব্যর্থ",
                message=str(e),
                badge_text="SERVER ERROR",
                accent_color="#f87171",
            ),
            status_code=500,
        )
