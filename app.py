"""
Bhadrachalam Public School - AI Chatbot + Admin Page
----------------------------------------------------
Parts of this app:
1. Chat page  (/)       - parents, students and visitors ask questions.
2. Admin page (/admin)  - principal / office and teachers log in and update
                          homework, notices, events, fees, seats and more.
3. Google Sheet         - the place where all the changing data is saved.
                          Staff can use the Admin page OR edit the sheet directly.
4. Knowledge base file  - fixed school information (school_knowledge_base.md).

The bot answers using: fixed knowledge base + latest Google Sheet data.
If both say different things, the Google Sheet (latest) wins.

Secrets (AI key, Google key, admin password) are NOT in this file.
They are read from Render > Environment.
"""

import os
import re
import json
import time
import uuid
import secrets
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone, date
from functools import wraps

from flask import Flask, request, jsonify, send_from_directory, session
from werkzeug.security import generate_password_hash, check_password_hash

APP_FOLDER = os.path.dirname(os.path.abspath(__file__))
IST = timezone(timedelta(hours=5, minutes=30))

app = Flask(__name__)


def env(name, default=""):
    """Read a setting from Render's Environment, removing accidental spaces and quotes."""
    return (os.environ.get(name, default) or "").strip().strip('"').strip("'").strip()


# ----------------------------------------------------------------------------
# Settings (all changed from Render > Environment, not in code)
# ----------------------------------------------------------------------------
GEMINI_API_KEY = env("GEMINI_API_KEY")
GEMINI_MODEL = env("GEMINI_MODEL", "gemini-3.5-flash-lite")
GEMINI_BACKUP_MODEL = "gemini-3.1-flash-lite"

ANTHROPIC_API_KEY = env("ANTHROPIC_API_KEY")
CLAUDE_MODEL = env("CLAUDE_MODEL", "claude-haiku-5-5")

ADMIN_USERNAME = env("ADMIN_USERNAME", "principal").lower()
ADMIN_PASSWORD = env("ADMIN_PASSWORD")

GOOGLE_SHEET = env("GOOGLE_SHEET_ID")                     # sheet ID or full sheet link
GOOGLE_CREDENTIALS = os.environ.get("GOOGLE_CREDENTIALS_JSON", "").strip()

SHEET_REFRESH_SECONDS = 300      # bot re-reads the Google Sheet every 5 minutes
MAX_QUESTION_LENGTH = 1000
MAX_HISTORY_MESSAGES = 10

app.secret_key = env("SECRET_KEY") or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  PERMANENT_SESSION_LIFETIME=timedelta(hours=12))

if GEMINI_API_KEY:
    AI_PROVIDER = "gemini"
    print(f"AI CHECK: using Google Gemini, model {GEMINI_MODEL}, key starts with '{GEMINI_API_KEY[:6]}', length {len(GEMINI_API_KEY)}")
elif ANTHROPIC_API_KEY:
    AI_PROVIDER = "claude"
    print(f"AI CHECK: using Claude, model {CLAUDE_MODEL}, key starts with '{ANTHROPIC_API_KEY[:10]}', length {len(ANTHROPIC_API_KEY)}")
else:
    AI_PROVIDER = None
    print("AI CHECK: no AI key found. Add GEMINI_API_KEY in Render > Environment.")

if not ADMIN_PASSWORD:
    print("ADMIN CHECK: ADMIN_PASSWORD is not set, so the principal cannot log in to /admin yet.")


# ----------------------------------------------------------------------------
# Files (works even if GitHub names got ' (1)' or a space added)
# ----------------------------------------------------------------------------
def find_file(starts_with, ends_with):
    exact = os.path.join(APP_FOLDER, starts_with + ends_with)
    if os.path.exists(exact):
        return exact
    for name in sorted(os.listdir(APP_FOLDER)):
        if name.lower().startswith(starts_with.lower()) and name.lower().endswith(ends_with.lower()):
            return os.path.join(APP_FOLDER, name)
    print("Files found in app folder:", os.listdir(APP_FOLDER))
    raise FileNotFoundError(f"Could not find {starts_with}{ends_with} in the app folder")


with open(find_file("school_knowledge_base", ".md"), encoding="utf-8") as f:
    KNOWLEDGE_BASE = f.read()

INDEX_FILE = os.path.basename(find_file("index", ".html"))
ADMIN_FILE = os.path.basename(find_file("admin", ".html"))


# ----------------------------------------------------------------------------
# Google Sheet: tabs and their columns
# ----------------------------------------------------------------------------
TABS = {
    "Homework":    ["ID", "Date", "Class", "Section", "Subject", "Homework", "Due Date", "Added By"],
    "Notices":     ["ID", "Date", "Title", "Details", "Added By"],
    "Events":      ["ID", "Event Date", "Event", "Details", "Added By"],
    "School Info": ["ID", "Category", "Item", "Details", "Updated By"],
    "Users":       ["ID", "Username", "Name", "Role", "Class", "Section", "Subject", "Password Hash", "Active"],
}
INFO_CATEGORIES = ["Fees", "Books & Notebooks", "Uniform", "Admission Seats", "School Strength", "Other"]
ROLES = ["admin", "class_teacher", "subject_teacher"]

_spreadsheet = None
_sheet_error = ""


def sheet_id_from(value):
    """Accept either the sheet ID or the full Google Sheet link."""
    match = re.search(r"/spreadsheets/d/([a-zA-Z0-9-_]+)", value)
    return match.group(1) if match else value


def get_spreadsheet():
    """Connect to the Google Sheet once, and create missing tabs/headings."""
    global _spreadsheet, _sheet_error
    if _spreadsheet is not None:
        return _spreadsheet
    if not GOOGLE_SHEET or not GOOGLE_CREDENTIALS:
        _sheet_error = "Google Sheet is not connected (GOOGLE_SHEET_ID or GOOGLE_CREDENTIALS_JSON missing in Render)."
        return None
    try:
        import gspread
        client = gspread.service_account_from_dict(json.loads(GOOGLE_CREDENTIALS))
        book = client.open_by_key(sheet_id_from(GOOGLE_SHEET))
        existing = {ws.title: ws for ws in book.worksheets()}
        for title, headers in TABS.items():
            ws = existing.get(title) or book.add_worksheet(title=title, rows=500, cols=len(headers))
            first_row = ws.row_values(1)
            if not first_row:
                ws.append_row(headers, value_input_option="RAW")
        _spreadsheet = book
        _sheet_error = ""
        print("SHEET CHECK: connected to Google Sheet:", book.title)
        return book
    except Exception as error:
        _sheet_error = f"Could not open the Google Sheet: {error}"
        print("SHEET CHECK:", _sheet_error)
        return None


def read_tab(title):
    """Return the rows of a tab as a list of dicts (with their sheet row number)."""
    book = get_spreadsheet()
    if book is None:
        return []
    values = book.worksheet(title).get_all_values()
    if not values:
        return []
    headers = TABS[title]
    rows = []
    for row_number, row in enumerate(values[1:], start=2):
        if not any(cell.strip() for cell in row):
            continue
        record = {h: (row[i].strip() if i < len(row) else "") for i, h in enumerate(headers)}
        record["_row"] = row_number
        rows.append(record)
    return rows


def add_row(title, record):
    book = get_spreadsheet()
    if book is None:
        raise RuntimeError(_sheet_error)
    record["ID"] = uuid.uuid4().hex[:8]
    # RAW = saved exactly as typed (a value starting with '=' is never run as a formula)
    book.worksheet(title).append_row([str(record.get(h, "")) for h in TABS[title]], value_input_option="RAW")
    clear_bot_cache()
    return record["ID"]


def row_key(record):
    """Identify a row: its ID, or (for rows typed directly in the sheet) its content."""
    if record.get("ID"):
        return record["ID"]
    return "|".join(v for k, v in record.items() if not k.startswith("_") and k not in ("ID", "Password Hash"))


def delete_row(title, key):
    """Delete the row whose key matches (safe even if the sheet changed meanwhile)."""
    book = get_spreadsheet()
    if book is None:
        raise RuntimeError(_sheet_error)
    for record in read_tab(title):
        if row_key(record) == key:
            book.worksheet(title).delete_rows(record["_row"])
            clear_bot_cache()
            return record
    return None


def update_cell(title, key, column, value):
    book = get_spreadsheet()
    if book is None:
        raise RuntimeError(_sheet_error)
    for record in read_tab(title):
        if row_key(record) == key:
            book.worksheet(title).update_cell(record["_row"], TABS[title].index(column) + 1, value)
            return True
    return False


# ----------------------------------------------------------------------------
# Latest updates for the bot (cached for a few minutes)
# ----------------------------------------------------------------------------
_bot_cache = {"text": "", "time": 0}


def clear_bot_cache():
    _bot_cache["time"] = 0


def parse_date(text):
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(text.strip(), fmt).date()
        except (ValueError, AttributeError):
            pass
    return None


def show_date(text):
    d = parse_date(text)
    return d.strftime("%d %b %Y (%A)") if d else text


def latest_updates_text():
    """Turn the Google Sheet data into text the bot can read."""
    if time.time() - _bot_cache["time"] < SHEET_REFRESH_SECONDS:
        return _bot_cache["text"]
    if get_spreadsheet() is None:
        return ""
    try:
        today = datetime.now(IST).date()
        lines = []

        homework = []
        for r in read_tab("Homework"):
            given, due = parse_date(r["Date"]), parse_date(r["Due Date"])
            recent = (given and given >= today - timedelta(days=14)) or (due and due >= today) or not given
            if recent:
                homework.append(r)
        homework.sort(key=lambda r: (parse_date(r["Date"]) or today, r["Class"], r["Section"]), reverse=True)
        lines.append("HOMEWORK (latest first):")
        for r in homework or []:
            lines.append(f"- Given {show_date(r['Date'])} | Class {r['Class']} Section {r['Section'] or 'All'} | "
                         f"{r['Subject']}: {r['Homework']} | Due {show_date(r['Due Date']) or '-'}")
        if not homework:
            lines.append("- No homework posted in the last 14 days.")

        lines.append("\nNOTICES / CIRCULARS (latest first):")
        notices = [r for r in read_tab("Notices")
                   if not parse_date(r["Date"]) or parse_date(r["Date"]) >= today - timedelta(days=60)]
        notices.sort(key=lambda r: parse_date(r["Date"]) or today, reverse=True)
        for r in notices:
            lines.append(f"- {show_date(r['Date'])}: {r['Title']} - {r['Details']}")
        if not notices:
            lines.append("- No new notices.")

        lines.append("\nEVENTS:")
        events = [r for r in read_tab("Events")
                  if not parse_date(r["Event Date"]) or parse_date(r["Event Date"]) >= today - timedelta(days=30)]
        events.sort(key=lambda r: parse_date(r["Event Date"]) or today)
        for r in events:
            lines.append(f"- {show_date(r['Event Date'])}: {r['Event']} - {r['Details']}")
        if not events:
            lines.append("- No events added in the sheet.")

        info = read_tab("School Info")
        if info:
            lines.append("\nSCHOOL INFO (fees, books, uniform, admission seats, strength - latest):")
            for r in sorted(info, key=lambda r: r["Category"]):
                lines.append(f"- [{r['Category']}] {r['Item']}: {r['Details']}")

        text = "\n".join(lines)
        _bot_cache.update(text=text, time=time.time())
        return text
    except Exception as error:
        print("SHEET CHECK: could not read latest updates:", error)
        return _bot_cache["text"]


def build_system_prompt():
    now = datetime.now(IST)
    updates = latest_updates_text()
    updates_block = (f"\n\nLATEST UPDATES FROM THE SCHOOL OFFICE (Google Sheet). "
                     f"These are newer than the SCHOOL INFORMATION above. If they differ, follow these:\n{updates}"
                     if updates else "")
    return f"""You are the official help assistant of Bhadrachalam Public School & Junior College, Sarapaka (managed by ITC).
You help parents, students, new admission enquirers and teachers/staff.
Today is {now.strftime('%A, %d %B %Y')} and the time is {now.strftime('%I:%M %p')} (India time).

RULES:
1. Answer ONLY using the SCHOOL INFORMATION and LATEST UPDATES below. Never invent fees, dates, names, phone numbers or rules.
2. If the answer is not there, say you don't have that information and give the School Reception number
   (use the "When the Bot Does Not Know" message).
3. Reply in the same language the person uses. If they write in Telugu (or Telugu in English letters), reply in Telugu.
   Otherwise reply in English.
4. Keep answers short, clear and polite - like a helpful school office staff member. Use simple words.
   Use plain text only (no markdown symbols like ** or #).
5. For "today's homework", use homework given today. If the class or section is not mentioned, ask which class and section.
   If a student asks for help understanding a homework question, explain the idea in simple steps,
   but do not just give final answers to copy.
6. Do not answer questions unrelated to the school. Politely say you can only help with Bhadrachalam Public School information.
7. Never ask for or store personal details like Aadhaar numbers, phone numbers or bank details.

SCHOOL INFORMATION:
{KNOWLEDGE_BASE}{updates_block}
"""


# ----------------------------------------------------------------------------
# AI
# ----------------------------------------------------------------------------
def ask_gemini(messages, model, system_prompt):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
                     for m in messages],
        "generationConfig": {"maxOutputTokens": 700, "temperature": 0.3},
    }
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"Gemini {error.code} ({model}): {error.read().decode('utf-8', errors='ignore')[:500]}")
    parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
    return "".join(p.get("text", "") for p in parts).strip()


def ask_claude(messages, system_prompt):
    import anthropic
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    response = client.messages.create(model=CLAUDE_MODEL, max_tokens=700, system=system_prompt, messages=messages)
    return "".join(b.text for b in response.content if b.type == "text").strip()


# ----------------------------------------------------------------------------
# Chat page
# ----------------------------------------------------------------------------
@app.route("/")
def home():
    return send_from_directory(APP_FOLDER, INDEX_FILE)


@app.route("/chat", methods=["POST"])
def chat():
    if AI_PROVIDER is None:
        return jsonify({"reply": "The chatbot is not set up yet (AI key missing). Please contact the school office."}), 500

    data = request.get_json(silent=True) or {}
    question = (data.get("message") or "").strip()
    history = data.get("history") or []
    if not question:
        return jsonify({"reply": "Please type your question."}), 400
    if len(question) > MAX_QUESTION_LENGTH:
        return jsonify({"reply": "Your question is too long. Please keep it shorter."}), 400

    messages = []
    for item in history[-MAX_HISTORY_MESSAGES:]:
        role, text = item.get("role"), str(item.get("content", ""))[:MAX_QUESTION_LENGTH * 3]
        if role in ("user", "assistant") and text:
            messages.append({"role": role, "content": text})
    while messages and messages[0]["role"] != "user":
        messages.pop(0)
    messages.append({"role": "user", "content": question})

    system_prompt = build_system_prompt()
    reply = ""
    try:
        if AI_PROVIDER == "gemini":
            try:
                reply = ask_gemini(messages, GEMINI_MODEL, system_prompt)
            except Exception as first_error:
                print("AI error (main model):", first_error)
                reply = ask_gemini(messages, GEMINI_BACKUP_MODEL, system_prompt)
        else:
            reply = ask_claude(messages, system_prompt)
    except Exception as error:
        print("AI error:", error)
        reply = "Sorry, I am having a problem right now. Please try again in a minute or call the School Reception."
    return jsonify({"reply": reply or "Sorry, please ask again."})


@app.route("/health")
def health():
    return "OK"


# ----------------------------------------------------------------------------
# Admin page: login
# ----------------------------------------------------------------------------
_failed_logins = {}   # ip -> [count, first_fail_time]


def current_user():
    return session.get("user")


def login_required(roles=None):
    def wrapper(func):
        @wraps(func)
        def inner(*args, **kwargs):
            user = current_user()
            if not user:
                return jsonify({"error": "Please log in again."}), 401
            if roles and user["role"] not in roles:
                return jsonify({"error": "You do not have permission for this."}), 403
            return func(*args, **kwargs)
        return inner
    return wrapper


@app.route("/admin")
def admin_page():
    return send_from_directory(APP_FOLDER, ADMIN_FILE)


@app.route("/api/login", methods=["POST"])
def api_login():
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
    count, first = _failed_logins.get(ip, [0, time.time()])
    if count >= 10 and time.time() - first < 600:
        return jsonify({"error": "Too many wrong attempts. Please wait 10 minutes."}), 429

    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip().lower()
    password = data.get("password") or ""
    user = None

    if ADMIN_PASSWORD and username == ADMIN_USERNAME and secrets.compare_digest(password, ADMIN_PASSWORD):
        user = {"username": ADMIN_USERNAME, "name": "Principal / Office", "role": "admin",
                "class": "", "section": "", "subject": ""}
    else:
        for r in read_tab("Users"):
            if (r["Username"].lower() == username and r["Active"].lower() != "no"
                    and r["Password Hash"] and check_password_hash(r["Password Hash"], password)):
                user = {"username": r["Username"].lower(), "name": r["Name"], "role": r["Role"],
                        "class": r["Class"], "section": r["Section"], "subject": r["Subject"]}
                break

    if not user:
        _failed_logins[ip] = [count + 1, first if count else time.time()]
        return jsonify({"error": "Wrong username or password."}), 401
    _failed_logins.pop(ip, None)
    session.permanent = True
    session["user"] = user
    return jsonify({"user": user, "sheet_error": _sheet_error if get_spreadsheet() is None else ""})


@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"ok": True})


@app.route("/api/me")
def api_me():
    user = current_user()
    if not user:
        return jsonify({"user": None})
    return jsonify({"user": user, "sheet_error": _sheet_error if get_spreadsheet() is None else "",
                    "categories": INFO_CATEGORIES})


# ----------------------------------------------------------------------------
# Admin page: data
# ----------------------------------------------------------------------------
def clean(text, limit=1000):
    return str(text or "").strip()[:limit]


def can_touch_homework(user, record):
    """Class teachers: only their class+section. Subject teachers: only their subject. Admin: all."""
    if user["role"] == "admin":
        return True
    if user["role"] == "class_teacher":
        return (record["Class"].lower() == user["class"].lower()
                and record["Section"].lower() == user["section"].lower())
    if user["role"] == "subject_teacher":
        return record["Subject"].lower() == user["subject"].lower()
    return False


def public(record):
    out = {k: v for k, v in record.items() if not k.startswith("_") and k != "Password Hash"}
    out["key"] = row_key(record)
    return out


@app.route("/api/homework", methods=["GET", "POST"])
@login_required()
def api_homework():
    user = current_user()
    if request.method == "GET":
        rows = [r for r in read_tab("Homework") if can_touch_homework(user, r) or user["role"] == "admin"]
        rows.sort(key=lambda r: parse_date(r["Date"]) or date.min, reverse=True)
        return jsonify({"rows": [public(r) for r in rows[:200]], "error": _sheet_error})

    d = request.get_json(silent=True) or {}
    record = {"Date": clean(d.get("date"), 20), "Class": clean(d.get("class"), 20),
              "Section": clean(d.get("section"), 10).upper(), "Subject": clean(d.get("subject"), 50),
              "Homework": clean(d.get("homework"), 1000), "Due Date": clean(d.get("due_date"), 20),
              "Added By": user["name"]}
    if user["role"] == "class_teacher":
        record["Class"], record["Section"] = user["class"], user["section"].upper()
    if user["role"] == "subject_teacher":
        record["Subject"] = user["subject"]
    if not (record["Date"] and record["Class"] and record["Subject"] and record["Homework"]):
        return jsonify({"error": "Please fill Date, Class, Subject and Homework."}), 400
    try:
        add_row("Homework", record)
    except Exception as error:
        return jsonify({"error": str(error)}), 500
    return jsonify({"ok": True})


@app.route("/api/homework/delete", methods=["POST"])
@login_required()
def api_homework_delete():
    user = current_user()
    key = (request.get_json(silent=True) or {}).get("key", "")
    target = next((r for r in read_tab("Homework") if row_key(r) == key), None)
    if not target:
        return jsonify({"error": "Not found. Please refresh."}), 404
    if not can_touch_homework(user, target):
        return jsonify({"error": "You can only delete your own class/subject homework."}), 403
    delete_row("Homework", key)
    return jsonify({"ok": True})


SIMPLE_TABS = {
    "notices": ("Notices", {"date": "Date", "title": "Title", "details": "Details"}, ["Date", "Title"]),
    "events": ("Events", {"event_date": "Event Date", "event": "Event", "details": "Details"}, ["Event Date", "Event"]),
    "info": ("School Info", {"category": "Category", "item": "Item", "details": "Details"}, ["Category", "Item", "Details"]),
}


@app.route("/api/<kind>", methods=["GET", "POST"])
@login_required(roles=["admin"])
def api_simple(kind):
    if kind not in SIMPLE_TABS:
        return jsonify({"error": "Unknown page."}), 404
    tab, fields, required = SIMPLE_TABS[kind]
    if request.method == "GET":
        rows = read_tab(tab)
        return jsonify({"rows": [public(r) for r in reversed(rows)], "error": _sheet_error})
    d = request.get_json(silent=True) or {}
    record = {col: clean(d.get(field)) for field, col in fields.items()}
    record["Updated By" if tab == "School Info" else "Added By"] = current_user()["name"]
    if not all(record.get(c) for c in required):
        return jsonify({"error": "Please fill: " + ", ".join(required)}), 400
    try:
        add_row(tab, record)
    except Exception as error:
        return jsonify({"error": str(error)}), 500
    return jsonify({"ok": True})


@app.route("/api/<kind>/delete", methods=["POST"])
@login_required(roles=["admin"])
def api_simple_delete(kind):
    if kind not in SIMPLE_TABS:
        return jsonify({"error": "Unknown page."}), 404
    key = (request.get_json(silent=True) or {}).get("key", "")
    if not delete_row(SIMPLE_TABS[kind][0], key):
        return jsonify({"error": "Not found. Please refresh."}), 404
    return jsonify({"ok": True})


# ----------------------------------------------------------------------------
# Admin page: staff logins (principal / admin only)
# ----------------------------------------------------------------------------
@app.route("/api/users", methods=["GET", "POST"])
@login_required(roles=["admin"])
def api_users():
    if request.method == "GET":
        return jsonify({"rows": [public(r) for r in read_tab("Users")], "error": _sheet_error})
    d = request.get_json(silent=True) or {}
    username = clean(d.get("username"), 40).lower()
    password = d.get("password") or ""
    role = clean(d.get("role"), 20)
    if not re.fullmatch(r"[a-z0-9._-]{3,40}", username):
        return jsonify({"error": "Username: 3-40 letters/numbers, no spaces."}), 400
    if len(password) < 6:
        return jsonify({"error": "Password must be at least 6 characters."}), 400
    if role not in ROLES:
        return jsonify({"error": "Choose a role."}), 400
    if username == ADMIN_USERNAME or any(r["Username"].lower() == username for r in read_tab("Users")):
        return jsonify({"error": "This username already exists."}), 400
    record = {"Username": username, "Name": clean(d.get("name"), 60) or username, "Role": role,
              "Class": clean(d.get("class"), 20) if role == "class_teacher" else "",
              "Section": clean(d.get("section"), 10).upper() if role == "class_teacher" else "",
              "Subject": clean(d.get("subject"), 50) if role == "subject_teacher" else "",
              "Password Hash": generate_password_hash(password), "Active": "yes"}
    if role == "class_teacher" and not (record["Class"] and record["Section"]):
        return jsonify({"error": "Class teacher needs Class and Section."}), 400
    if role == "subject_teacher" and not record["Subject"]:
        return jsonify({"error": "Subject teacher needs a Subject."}), 400
    try:
        add_row("Users", record)
    except Exception as error:
        return jsonify({"error": str(error)}), 500
    return jsonify({"ok": True})


@app.route("/api/users/delete", methods=["POST"])
@login_required(roles=["admin"])
def api_users_delete():
    key = (request.get_json(silent=True) or {}).get("key", "")
    if not delete_row("Users", key):
        return jsonify({"error": "Not found. Please refresh."}), 404
    return jsonify({"ok": True})


@app.route("/api/users/reset", methods=["POST"])
@login_required(roles=["admin"])
def api_users_reset():
    d = request.get_json(silent=True) or {}
    password = d.get("password") or ""
    if len(password) < 6:
        return jsonify({"error": "Password must be at least 6 characters."}), 400
    if not update_cell("Users", d.get("key", ""), "Password Hash", generate_password_hash(password)):
        return jsonify({"error": "Not found. Please refresh."}), 404
    return jsonify({"ok": True})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
