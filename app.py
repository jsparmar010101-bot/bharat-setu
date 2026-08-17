import os
import re
import sqlite3
import time
from datetime import datetime

import feedparser
import requests
from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify, g
from werkzeug.security import generate_password_hash, check_password_hash

try:
    from openai import OpenAI
except ImportError:
    OpenAI = None

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "change-this-secret-key-before-deploying")
DATABASE = "bharat_setu.db"

ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin")

OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-5.6")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")

INDIA_FEEDS = {
    "Government (PIB)": "https://static.pib.gov.in/WriteReadData/RssArticle/rss.xml",
    "National News": "https://feeds.feedburner.com/ndtvnews-india-news",
    "Business": "https://www.thehindubusinessline.com/economy/feeder/default.rss",
    "Top Stories": "https://timesofindia.indiatimes.com/rssfeedstopstories.cms",
}

_feed_cache = {"data": None, "ts": 0}
CACHE_SECONDS = 600


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(exception=None):
    db_conn = g.pop("db", None)
    if db_conn is not None:
        db_conn.close()


def init_db():
    with app.app_context():
        conn = get_db()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                email TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        conn.commit()


def clean_html(value):
    return re.sub(r"<[^>]+>", "", value or "").strip()


def image_from_entry(entry):
    # RSS/Atom feeds commonly expose images in one of these fields.
    for key in ("media_content", "media_thumbnail", "enclosures"):
        media = entry.get(key, [])
        if isinstance(media, dict):
            media = [media]
        for item in media:
            if isinstance(item, dict):
                url = item.get("url") or item.get("href")
                if url and str(url).startswith(("http://", "https://")):
                    return url

    # Fallback: find an image URL inside summary/description HTML.
    html = entry.get("summary", "") or entry.get("description", "")
    match = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', html, re.I)
    if match:
        return match.group(1)

    return ""


def normalize_entry(entry):
    title = clean_html(entry.get("title", "Untitled"))
    summary = clean_html(entry.get("summary", "") or entry.get("description", ""))
    if len(summary) > 220:
        summary = summary[:217].rstrip() + "..."

    return {
        "title": title,
        "link": entry.get("link", "#"),
        "published": entry.get("published", "") or entry.get("updated", ""),
        "summary": summary,
        "image": image_from_entry(entry),
    }


def get_live_india_data():
    now = time.time()
    if _feed_cache["data"] and now - _feed_cache["ts"] < CACHE_SECONDS:
        return _feed_cache["data"]

    sections = []
    for label, url in INDIA_FEEDS.items():
        items = []
        try:
            parsed = feedparser.parse(url)
            for entry in parsed.entries[:8]:
                items.append(normalize_entry(entry))
        except Exception:
            items = []
        sections.append({"label": label, "headlines": items})

    _feed_cache["data"] = sections
    _feed_cache["ts"] = now
    return sections


def search_wikipedia(query):
    try:
        r = requests.get(
            "https://en.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "list": "search",
                "srsearch": query,
                "format": "json",
                "srlimit": 5,
            },
            timeout=8,
        )
        data = r.json()
        results = []
        for item in data.get("query", {}).get("search", []):
            title = item["title"]
            snippet = clean_html(item.get("snippet", ""))
            results.append({
                "title": title,
                "snippet": snippet,
                "link": f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}",
            })
        return results
    except Exception:
        return []


def search_duckduckgo(query):
    try:
        r = requests.get(
            "https://api.duckduckgo.com/",
            params={"q": query, "format": "json", "no_html": 1, "skip_disambig": 1},
            timeout=8,
        )
        data = r.json()
        results = []
        if data.get("AbstractText"):
            results.append({
                "title": data.get("Heading", query),
                "snippet": data.get("AbstractText"),
                "link": data.get("AbstractURL", "#"),
            })
        for topic in data.get("RelatedTopics", [])[:5]:
            if "Text" in topic:
                text = topic.get("Text", "")
                results.append({
                    "title": text.split(" - ")[0][:100],
                    "snippet": text,
                    "link": topic.get("FirstURL", "#"),
                })
        return results
    except Exception:
        return []


def search_news(query):
    try:
        url = (
            "https://news.google.com/rss/search?"
            f"q={requests.utils.quote(query)}&hl=en-IN&gl=IN&ceid=IN:en"
        )
        parsed = feedparser.parse(url)
        results = []
        for entry in parsed.entries[:8]:
            item = normalize_entry(entry)
            results.append(item)
        return results
    except Exception:
        return []


def aggregate_search(query):
    return {
        "wikipedia": search_wikipedia(query),
        "web": search_duckduckgo(query),
        "news": search_news(query),
    }


def make_ai_context(results):
    chunks = []

    for item in results.get("wikipedia", [])[:5]:
        chunks.append(f"WIKIPEDIA: {item['title']}\n{item['snippet']}")

    for item in results.get("web", [])[:5]:
        chunks.append(f"WEB: {item['title']}\n{item['snippet']}")

    for item in results.get("news", [])[:6]:
        chunks.append(f"NEWS: {item['title']}\n{item.get('summary', '')}\nPublished: {item.get('published', '')}")

    return "\n\n".join(chunks)


def get_ai_answer(query, results):
    if not OPENAI_API_KEY or OpenAI is None:
        return (
            "AI search is not configured yet. Add your OPENAI_API_KEY to the "
            "environment and restart Flask. Your normal Wikipedia, web and news "
            "results are still available below."
        )

    context = make_ai_context(results)
    if not context:
        context = "No external search results were available."

    prompt = f"""
You are Bharat Setu AI, an Indian information assistant.

User question:
{query}

Useful retrieved information:
{context}

Give a clear, helpful answer in simple language.
- Answer the question directly first.
- Use the retrieved information when relevant.
- If the retrieved information is insufficient, say that clearly instead of inventing facts.
- For current/news questions, mention dates when available.
- Do not claim that you personally browsed the internet.
- Keep the answer concise but useful.
"""

    try:
        client = OpenAI(api_key=OPENAI_API_KEY)
        response = client.responses.create(
            model=OPENAI_MODEL,
            input=prompt,
        )
        return response.output_text.strip()
    except Exception as exc:
        app.logger.exception("OpenAI request failed")
        return f"AI answer is temporarily unavailable. Please try again. ({type(exc).__name__})"


@app.route("/")
def index():
    live_data = get_live_india_data()
    return render_template("index.html", live_data=live_data, user=session.get("username"))


@app.route("/search")
def search():
    query = request.args.get("q", "").strip()
    results = aggregate_search(query) if query else None
    ai_answer = get_ai_answer(query, results) if query and results else None
    return render_template(
        "search.html",
        query=query,
        results=results,
        ai_answer=ai_answer,
        user=session.get("username"),
    )


@app.route("/api/ai-search", methods=["POST"])
def ai_search_api():
    data = request.get_json(silent=True) or {}
    query = str(data.get("q", "")).strip()
    if not query:
        return jsonify({"error": "Please enter a question."}), 400

    results = aggregate_search(query)
    answer = get_ai_answer(query, results)
    return jsonify({"query": query, "answer": answer, "results": results})


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")

        if not username or not email or not password:
            flash("Please fill in all fields.", "error")
            return render_template("register.html")

        conn = get_db()
        existing = conn.execute(
            "SELECT id FROM user WHERE username = ? OR email = ?",
            (username, email),
        ).fetchone()
        if existing:
            flash("Username or email already registered.", "error")
            return render_template("register.html")

        conn.execute(
            "INSERT INTO user (username, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
            (username, email, generate_password_hash(password), datetime.utcnow().isoformat()),
        )
        conn.commit()
        flash("Account created. Please log in.", "success")
        return redirect(url_for("login"))

    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        conn = get_db()
        user = conn.execute(
            "SELECT * FROM user WHERE username = ?", (username,)
        ).fetchone()

        if user and check_password_hash(user["password_hash"], password):
            session["username"] = user["username"]
            session["user_id"] = user["id"]
            flash("Logged in successfully.", "success")
            return redirect(url_for("index"))

        flash("Invalid username or password.", "error")

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.pop("username", None)
    session.pop("user_id", None)
    return redirect(url_for("index"))


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        if username == ADMIN_USERNAME and password == ADMIN_PASSWORD:
            session["is_admin"] = True
            return redirect(url_for("admin_dashboard"))
        flash("Invalid admin credentials.", "error")
    return render_template("admin_login.html")


@app.route("/admin")
def admin_dashboard():
    if not session.get("is_admin"):
        return redirect(url_for("admin_login"))
    conn = get_db()
    users = conn.execute(
        "SELECT * FROM user ORDER BY created_at DESC"
    ).fetchall()
    return render_template("admin_dashboard.html", users=users)


@app.route("/admin/delete/<int:user_id>")
def admin_delete_user(user_id):
    if not session.get("is_admin"):
        return redirect(url_for("admin_login"))

    conn = get_db()
    user = conn.execute(
        "SELECT * FROM user WHERE id = ?", (user_id,)
    ).fetchone()

    if user is None:
        flash("User not found.", "error")
        return redirect(url_for("admin_dashboard"))

    conn.execute("DELETE FROM user WHERE id = ?", (user_id,))
    conn.commit()
    flash(f'Deleted user "{user["username"]}".', "success")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/logout")
def admin_logout():
    session.pop("is_admin", None)
    return redirect(url_for("index"))


if __name__ == "__main__":
    init_db()
    app.run(debug=False, host="127.0.0.1", port=5000)
