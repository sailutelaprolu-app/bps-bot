"""
Bhadrachalam Public School - AI Chatbot
---------------------------------------
How it works:
1. The parent/student opens the chat page (index.html).
2. They type a question.
3. This app sends the question + the school knowledge base to Claude (AI).
4. Claude answers ONLY from the knowledge base and the reply is shown in the chat.

The AI key is NOT written in this file. It is read from Render's
secret setting called ANTHROPIC_API_KEY.
"""

import os
from flask import Flask, request, jsonify, send_from_directory
import anthropic

# All files are in one flat folder, so we look for files next to this app.py
APP_FOLDER = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__)

# ---- Settings (changed from Render's Environment page, not in code) ----
API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
MODEL = os.environ.get("CLAUDE_MODEL", "claude-haiku-5-5")  # fast, low-cost model
MAX_QUESTION_LENGTH = 1000      # characters allowed in one question
MAX_HISTORY_MESSAGES = 10       # how many earlier chat messages the bot remembers

def find_file(starts_with, ends_with):
    """Find a file in the app folder even if the name got ' (1)' or other extras added while downloading."""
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
5. For homework questions, tell the homework from the information. If a student asks for help understanding
   a homework question, you may explain the idea in simple steps, but do not just give final answers to copy.
6. Do not answer questions unrelated to the school (politics, other schools, personal advice). Politely say you can
   only help with Bhadrachalam Public School information.
7. Never ask for or store personal details like Aadhaar numbers or bank details.

SCHOOL INFORMATION:
{KNOWLEDGE_BASE}
"""

client = anthropic.Anthropic(api_key=API_KEY) if API_KEY else None


@app.route("/")
def home():
    """Show the chat screen."""
    return send_from_directory(APP_FOLDER, INDEX_FILE)


@app.route("/chat", methods=["POST"])
def chat():
    """Receive a question from the chat screen and return the bot's answer."""
    if client is None:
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
    # The conversation must start with the user
    while messages and messages[0]["role"] != "user":
        messages.pop(0)
    messages.append({"role": "user", "content": question})

    try:
        response = client.messages.create(
            model=MODEL,
            max_tokens=700,
            system=SYSTEM_PROMPT,
            messages=messages,
        )
        reply = "".join(block.text for block in response.content if block.type == "text").strip()
    except Exception as error:  # show a friendly message, log the real error for us
        print("AI error:", error)
        reply = "Sorry, I am having a problem right now. Please try again in a minute or call the School Reception."

    return jsonify({"reply": reply or "Sorry, please ask again."})


@app.route("/health")
def health():
    """Simple check page: shows OK if the app is running."""
    return "OK"


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
