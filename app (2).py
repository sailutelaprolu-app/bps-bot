"""
Bhadrachalam Public School - AI Chatbot
---------------------------------------
How it works:
1. The parent/student opens the chat page (index.html).
2. They type a question.
3. This app sends the question + the school knowledge base to the AI.
4. The AI answers ONLY from the knowledge base and the reply is shown in the chat.

AI used:
- Google Gemini (free tier) when GEMINI_API_KEY is set in Render's Environment.
- Claude is kept as a backup option: if GEMINI_API_KEY is not set but
  ANTHROPIC_API_KEY is, the app uses Claude instead.

No AI key is written in this file. Keys are read from Render's secret Environment settings.
"""

import os
import json
import urllib.request
import urllib.error
from flask import Flask, request, jsonify, send_from_directory

# All files are in one flat folder, so we look for files next to this app.py
APP_FOLDER = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__)


def clean_key(value):
    """Remove accidental spaces, line breaks and quote marks around a pasted key."""
    return (value or "").strip().strip('"').strip("'").strip()


# ---- Settings (changed from Render's Environment page, not in code) ----
GEMINI_API_KEY = clean_key(os.environ.get("GEMINI_API_KEY"))
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
GEMINI_BACKUP_MODEL = "gemini-3.1-flash-lite"   # tried automatically if the main model fails

ANTHROPIC_API_KEY = clean_key(os.environ.get("ANTHROPIC_API_KEY"))
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-haiku-5-5").strip()

MAX_QUESTION_LENGTH = 1000      # characters allowed in one question
MAX_HISTORY_MESSAGES = 10       # how many earlier chat messages the bot remembers

if GEMINI_API_KEY:
    AI_PROVIDER = "gemini"
    print(f"AI CHECK: using Google Gemini, model {GEMINI_MODEL}, key starts with '{GEMINI_API_KEY[:6]}', length {len(GEMINI_API_KEY)}")
elif ANTHROPIC_API_KEY:
    AI_PROVIDER = "claude"
    print(f"AI CHECK: using Claude, model {CLAUDE_MODEL}, key starts with '{ANTHROPIC_API_KEY[:10]}', length {len(ANTHROPIC_API_KEY)}")
else:
    AI_PROVIDER = None
    print("AI CHECK: no AI key found. Add GEMINI_API_KEY in Render > Environment.")


def find_file(starts_with, ends_with):
    """Find a file in the app folder even if the name got ' (1)', a space or other extras added."""
    exact = os.path.join(APP_FOLDER, starts_with + ends_with)
    if os.path.exists(exact):
        return exact
    for name in sorted(os.listdir(APP_FOLDER)):
        if name.lower().startswith(starts_with.lower()) and name.lower().endswith(ends_with.lower()):
            return os.path.join(APP_FOLDER, name)
    print("Files found in app folder:", os.listdir(APP_FOLDER))
    raise FileNotFoundError(f"Could not find {starts_with}{ends_with} in the app folder")


# ---- Load the school knowledge base once when the app starts ----
with open(find_file("school_knowledge_base", ".md"), encoding="utf-8") as f:
    KNOWLEDGE_BASE = f.read()

INDEX_FILE = os.path.basename(find_file("index", ".html"))

SYSTEM_PROMPT = f"""You are the official help assistant of Bhadrachalam Public School & Junior College, Sarapaka (managed by ITC).
You help parents, students, new admission enquirers and teachers/staff.

RULES:
1. Answer ONLY using the SCHOOL INFORMATION below. Never invent fees, dates, names, phone numbers or rules.
2. If the answer is not in the SCHOOL INFORMATION, say you don't have that information and give the
   School Reception number from the information (use the "When the Bot Does Not Know" message).
3. Reply in the same language the person uses. If they write in Telugu (or Telugu in English letters), reply in Telugu.
   Otherwise reply in English.
4. Keep answers short, clear and polite - like a helpful school office staff member. Use simple words.
   Use plain text only (no markdown symbols like ** or #).
5. For homework questions, tell the homework from the information. If a student asks for help understanding
   a homework question, you may explain the idea in simple steps, but do not just give final answers to copy.
6. Do not answer questions unrelated to the school (politics, other schools, personal advice). Politely say you can
   only help with Bhadrachalam Public School information.
7. Never ask for or store personal details like Aadhaar numbers, phone numbers or bank details.

SCHOOL INFORMATION:
{KNOWLEDGE_BASE}
"""


def ask_gemini(messages, model):
    """Send the conversation to Google Gemini and return the reply text."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [
            {"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
            for m in messages
        ],
        "generationConfig": {"maxOutputTokens": 700, "temperature": 0.3},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        details = error.read().decode("utf-8", errors="ignore")[:500]
        raise RuntimeError(f"Gemini {error.code} ({model}): {details}")
    parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
    return "".join(p.get("text", "") for p in parts).strip()


def ask_claude(messages):
    """Backup: send the conversation to Claude and return the reply text."""
    import anthropic
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    response = client.messages.create(
        model=CLAUDE_MODEL, max_tokens=700, system=SYSTEM_PROMPT, messages=messages
    )
    return "".join(b.text for b in response.content if b.type == "text").strip()


@app.route("/")
def home():
    """Show the chat screen."""
    return send_from_directory(APP_FOLDER, INDEX_FILE)


@app.route("/chat", methods=["POST"])
def chat():
    """Receive a question from the chat screen and return the bot's answer."""
    if AI_PROVIDER is None:
        return jsonify({"reply": "The chatbot is not set up yet (AI key missing). Please contact the school office."}), 500

    data = request.get_json(silent=True) or {}
    question = (data.get("message") or "").strip()
    history = data.get("history") or []

    if not question:
        return jsonify({"reply": "Please type your question."}), 400
    if len(question) > MAX_QUESTION_LENGTH:
        return jsonify({"reply": "Your question is too long. Please keep it shorter."}), 400

    # Build the conversation: a few earlier messages + the new question
    messages = []
    for item in history[-MAX_HISTORY_MESSAGES:]:
        role = item.get("role")
        text = str(item.get("content", ""))[:MAX_QUESTION_LENGTH * 3]
        if role in ("user", "assistant") and text:
            messages.append({"role": role, "content": text})
    while messages and messages[0]["role"] != "user":   # conversation must start with the user
        messages.pop(0)
    messages.append({"role": "user", "content": question})

    reply = ""
    try:
        if AI_PROVIDER == "gemini":
            try:
                reply = ask_gemini(messages, GEMINI_MODEL)
            except Exception as first_error:
                print("AI error (main model):", first_error)
                reply = ask_gemini(messages, GEMINI_BACKUP_MODEL)
        else:
            reply = ask_claude(messages)
    except Exception as error:
        print("AI error:", error)
        reply = "Sorry, I am having a problem right now. Please try again in a minute or call the School Reception."

    return jsonify({"reply": reply or "Sorry, please ask again."})


@app.route("/health")
def health():
    """Simple check page: shows OK if the app is running."""
    return "OK"


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
