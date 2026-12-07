"""RSS to Telegram bot: sends new feed items to the owner in English.

Each run does three things:
1. Reads new commands sent to the bot by the owner (/add, /list, /remove, /help).
2. Checks every saved feed and finds items that were not sent before.
3. Translates the title and short description to English and sends them,
   with the original link under them.

Usage:
  python rss_bot.py                          normal run (needs the two environment values)
  python rss_bot.py --dry-run                print what would be sent; sends nothing, saves nothing
  python rss_bot.py --dry-run --feed URL     preview one feed without saving it
"""

import argparse
import hashlib
import html
import logging
import os
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.robotparser
from datetime import datetime, timezone

import feedparser
import requests

USER_AGENT = "rss-telegram-bot/1.0"
HEADERS = {"User-Agent": USER_AGENT, "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"}

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("RSS_BOT_DB", os.path.join(BASE_DIR, "bot_data.db"))

TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"
GOOGLE_TRANSLATE_URL = "https://translate.googleapis.com/translate_a/single"
MYMEMORY_URL = "https://api.mymemory.translated.net/get"

HTTP_TIMEOUT = 20
MAX_FEED_BYTES = 5 * 1024 * 1024
MAX_NEW_PER_FEED = 10      # items sent per feed per run; the rest waits for the next run
FIRST_CHECK_LIMIT = 5      # a newly added feed sends only its newest items at first
TITLE_LIMIT = 200
DESCRIPTION_LIMIT = 300
SEND_PAUSE = 1.0           # seconds between messages, to stay well under Telegram's limits

log = logging.getLogger("rss_bot")


# ---------- storage ----------

SCHEMA = """
CREATE TABLE IF NOT EXISTS feeds (
    url TEXT PRIMARY KEY,
    added_at TEXT NOT NULL,
    last_checked TEXT
);
CREATE TABLE IF NOT EXISTS sent_items (
    feed_url TEXT NOT NULL,
    item_key TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    PRIMARY KEY (feed_url, item_key)
);
CREATE TABLE IF NOT EXISTS state (
    name TEXT PRIMARY KEY,
    value TEXT
);
"""


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def open_db(path):
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    return conn


def list_feeds(conn):
    return [row[0] for row in conn.execute("SELECT url FROM feeds ORDER BY added_at, url")]


def add_feed(conn, url):
    """Return True when the feed was saved, False when it was already saved."""
    cur = conn.execute("INSERT OR IGNORE INTO feeds (url, added_at) VALUES (?, ?)", (url, now_iso()))
    conn.commit()
    return cur.rowcount == 1


def remove_feed(conn, url):
    """Return True when the feed was removed, False when it was not saved."""
    cur = conn.execute("DELETE FROM feeds WHERE url = ?", (url,))
    conn.execute("DELETE FROM sent_items WHERE feed_url = ?", (url,))
    conn.commit()
    return cur.rowcount == 1


def feed_last_checked(conn, url):
    row = conn.execute("SELECT last_checked FROM feeds WHERE url = ?", (url,)).fetchone()
    return row[0] if row else None


def mark_checked(conn, url):
    conn.execute("UPDATE feeds SET last_checked = ? WHERE url = ?", (now_iso(), url))
    conn.commit()


def sent_keys(conn, url):
    return {row[0] for row in conn.execute("SELECT item_key FROM sent_items WHERE feed_url = ?", (url,))}


def mark_sent(conn, url, key):
    conn.execute(
        "INSERT OR IGNORE INTO sent_items (feed_url, item_key, sent_at) VALUES (?, ?, ?)",
        (url, key, now_iso()),
    )
    conn.commit()


def get_state(conn, name, default=None):
    row = conn.execute("SELECT value FROM state WHERE name = ?", (name,)).fetchone()
    return row[0] if row else default


def set_state(conn, name, value):
    conn.execute("INSERT OR REPLACE INTO state (name, value) VALUES (?, ?)", (name, value))
    conn.commit()


# ---------- reading feeds ----------

def item_key(entry):
    """A stable key for a feed item, so the same item is never sent twice."""
    raw = entry.get("id") or entry.get("link") or entry.get("title") or ""
    if not raw:
        return ""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _allowed_by_robots_text(robots_text, url):
    parser = urllib.robotparser.RobotFileParser()
    parser.parse(robots_text.splitlines())
    return parser.can_fetch(USER_AGENT, url)


def robots_allows(url):
    """Follow robots.txt: a missing file (4xx) means allowed; a server error or no answer means skip for now."""
    parts = urllib.parse.urlsplit(url)
    robots_url = f"{parts.scheme}://{parts.netloc}/robots.txt"
    try:
        resp = requests.get(robots_url, headers=HEADERS, timeout=HTTP_TIMEOUT)
    except requests.RequestException:
        return False
    if 200 <= resp.status_code < 300:
        return _allowed_by_robots_text(resp.text, url)
    return 400 <= resp.status_code < 500


def fetch_feed(url):
    """Return the parsed feed, or None when it cannot be read right now (the reason is logged)."""
    if not robots_allows(url):
        log.warning("Skipped %s: robots.txt does not allow reading it, or it could not be checked.", url)
        return None
    try:
        resp = requests.get(url, headers=HEADERS, timeout=HTTP_TIMEOUT)
    except requests.RequestException as exc:
        log.warning("Could not reach %s (%s).", url, type(exc).__name__)
        return None
    if resp.status_code != 200:
        log.warning("Skipped %s: the site answered with status %s.", url, resp.status_code)
        return None
    if len(resp.content) > MAX_FEED_BYTES:
        log.warning("Skipped %s: the feed is larger than the limit.", url)
        return None
    parsed = feedparser.parse(resp.content)
    if not parsed.entries:
        log.warning("No items found at %s.", url)
        return None
    return parsed


# ---------- text and translation ----------

def clean_text(raw):
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def shorten(text, limit):
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:.-") + "..."


def _translate_google(text):
    resp = requests.get(
        GOOGLE_TRANSLATE_URL,
        params={"client": "gtx", "sl": "auto", "tl": "en", "dt": "t", "q": text},
        headers=HEADERS,
        timeout=HTTP_TIMEOUT,
    )
    resp.raise_for_status()
    data = resp.json()
    return "".join(part[0] for part in data[0] if part and part[0]).strip()


def _translate_mymemory(text):
    resp = requests.get(
        MYMEMORY_URL,
        params={"q": text, "langpair": "Autodetect|en"},
        headers=HEADERS,
        timeout=HTTP_TIMEOUT,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("responseStatus") != 200:
        raise ValueError("translation service refused the request")
    return (data.get("responseData", {}).get("translatedText") or "").strip()


TRANSLATORS = (_translate_google, _translate_mymemory)


def translate_to_english(text):
    """Return (english_text, True) on success, or (original_text, False) when no free service answered."""
    if not text:
        return "", True
    for translator in TRANSLATORS:
        try:
            result = translator(text)
        except Exception:
            continue
        if result:
            return result, True
    return text, False


# ---------- messages ----------

def make_item_text(entry):
    """Return (title_en, description_en, link, fully_translated) for one feed item."""
    title_src = shorten(clean_text(entry.get("title", "")), TITLE_LIMIT)
    desc_src = shorten(clean_text(entry.get("summary", "")), DESCRIPTION_LIMIT)
    title_en, title_ok = translate_to_english(title_src)
    desc_en, desc_ok = translate_to_english(desc_src)
    link = entry.get("link") or ""
    if not link and (entry.get("id") or "").startswith(("http://", "https://")):
        link = entry.get("id")
    return title_en, desc_en, link, (title_ok and desc_ok)


def format_message(title_en, desc_en, link, fully_translated):
    lines = [f"<b>{html.escape(title_en)}</b>"]
    if desc_en:
        lines.append(html.escape(desc_en))
    if not fully_translated:
        lines.append("(Translation not available for this item, so part of it is in the original language.)")
    if link:
        lines.append("Original link:")
        lines.append(html.escape(link, quote=True))
    return "\n".join(lines)


def plain_preview(message_html):
    return html.unescape(re.sub(r"<[^>]+>", "", message_html))


# ---------- Telegram ----------

class TelegramError(Exception):
    pass


def telegram_call(token, method, payload):
    url = TELEGRAM_API.format(token=token, method=method)
    try:
        resp = requests.post(url, json=payload, timeout=HTTP_TIMEOUT)
    except requests.RequestException as exc:
        # Do not include the exception text: it can contain the request address with the token.
        raise TelegramError(f"network error ({type(exc).__name__})")
    try:
        data = resp.json()
    except ValueError:
        raise TelegramError(f"unexpected answer from Telegram (status {resp.status_code})")
    if not data.get("ok"):
        raise TelegramError(f"Telegram refused the request: {data.get('description', resp.status_code)}")
    return data["result"]


def send_text(token, chat_id, text, html_mode=False):
    payload = {
        "chat_id": chat_id,
        "text": text,
        "link_preview_options": {"is_disabled": True},
    }
    if html_mode:
        payload["parse_mode"] = "HTML"
    telegram_call(token, "sendMessage", payload)


# ---------- feed checks ----------

def check_feed(conn, url, send, dry_run=False):
    """Send the new items of one feed. Returns the number of items sent (or that would be sent)."""
    parsed = fetch_feed(url)
    if parsed is None:
        return 0

    seen = sent_keys(conn, url)
    fresh = []
    queued = set()
    for entry in parsed.entries:
        key = item_key(entry)
        if key and key not in seen and key not in queued:
            queued.add(key)
            fresh.append((key, entry))

    first_check = feed_last_checked(conn, url) is None
    if first_check:
        to_send, skipped = fresh[:FIRST_CHECK_LIMIT], fresh[FIRST_CHECK_LIMIT:]
    else:
        to_send, skipped = fresh[:MAX_NEW_PER_FEED], []

    if not dry_run:
        for key, _ in skipped:
            mark_sent(conn, url, key)

    sent = 0
    # Feeds list newest first; send the oldest of the batch first so the chat reads in order.
    for key, entry in reversed(to_send):
        title_en, desc_en, link, fully = make_item_text(entry)
        message = format_message(title_en, desc_en, link, fully)
        if dry_run:
            print(plain_preview(message))
            print("-" * 40)
            sent += 1
            continue
        try:
            send(message)
        except TelegramError as exc:
            log.error("Could not send an item from %s: %s", url, exc)
            continue
        mark_sent(conn, url, key)
        sent += 1
        time.sleep(SEND_PAUSE)

    if not dry_run:
        mark_checked(conn, url)
    log.info("%s: %s %d item(s).", url, "would send" if dry_run else "sent", sent)
    return sent


# ---------- commands ----------

HELP_TEXT = (
    "Commands:\n"
    "/add <link> - save an RSS feed link\n"
    "/list - show the saved feeds\n"
    "/remove <link> - stop a feed\n"
    "/help - show this message\n\n"
    "New items are checked once an hour, so a new feed starts sending within the hour."
)


def handle_command(conn, text):
    """Return the reply text for one command from the owner."""
    parts = text.split(maxsplit=1)
    command = parts[0].split("@")[0].lower()
    argument = parts[1].strip() if len(parts) > 1 else ""

    if command in ("/start", "/help"):
        return HELP_TEXT

    if command == "/list":
        feeds = list_feeds(conn)
        if not feeds:
            return "No feeds are saved yet. Use /add <link> to add one."
        return "Saved feeds:\n" + "\n".join(f"{i}. {url}" for i, url in enumerate(feeds, 1))

    if command == "/add":
        if not argument:
            return "Please send the link after the command, for example: /add https://example.com/rss.xml"
        url = argument.split()[0]
        if not url.startswith(("http://", "https://")) or len(url) > 500:
            return "That does not look like a web link. It should start with https://"
        if url in list_feeds(conn):
            return "This feed is already saved."
        if fetch_feed(url) is None:
            return "I could not read a feed at that link, so I did not save it. Check that it opens as a feed in a browser."
        add_feed(conn, url)
        return "Saved. The next check (within the hour) will send its newest items."

    if command == "/remove":
        if not argument:
            return "Please send the link after the command, for example: /remove https://example.com/rss.xml"
        url = argument.split()[0]
        if remove_feed(conn, url):
            return "Removed. I will not check this feed any more."
        return "That feed is not in the list. Use /list to see the saved feeds."

    return "I do not know that command. Send /help to see the list."


def process_commands(conn, token, owner_id):
    offset = int(get_state(conn, "update_offset", "0"))
    updates = telegram_call(
        token, "getUpdates", {"offset": offset, "timeout": 0, "allowed_updates": ["message"]}
    )
    for update in updates:
        set_state(conn, "update_offset", str(update["update_id"] + 1))
        message = update.get("message") or {}
        if str((message.get("chat") or {}).get("id")) != str(owner_id):
            continue
        text = (message.get("text") or "").strip()
        if not text.startswith("/"):
            continue
        try:
            reply = handle_command(conn, text)
        except Exception:
            log.exception("A command failed.")
            reply = "Something went wrong with that command. Please try again later."
        try:
            send_text(token, owner_id, reply)
        except TelegramError as exc:
            log.error("Could not reply to a command: %s", exc)


# ---------- entry point ----------

def read_settings():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    owner = os.environ.get("OWNER_CHAT_ID", "").strip()
    if not token or not owner:
        print("Set TELEGRAM_BOT_TOKEN and OWNER_CHAT_ID first. See README.md.", file=sys.stderr)
        return None, None
    return token, owner


def main(argv=None):
    parser = argparse.ArgumentParser(description="Send new RSS items to the owner's Telegram chat.")
    parser.add_argument("--dry-run", action="store_true", help="print what would be sent; send and save nothing")
    parser.add_argument("--feed", metavar="URL", help="with --dry-run: preview this one feed without saving it")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)

    if args.feed:
        if not args.dry_run:
            parser.error("--feed can only be used together with --dry-run")
        conn = open_db(":memory:")
        check_feed(conn, args.feed, send=None, dry_run=True)
        return 0

    conn = open_db(DB_PATH)

    if args.dry_run:
        for url in list_feeds(conn):
            check_feed(conn, url, send=None, dry_run=True)
        return 0

    token, owner = read_settings()
    if token is None:
        return 2

    try:
        process_commands(conn, token, owner)
    except TelegramError as exc:
        log.error("Could not read commands: %s", exc)

    for url in list_feeds(conn):
        check_feed(conn, url, send=lambda text: send_text(token, owner, text, html_mode=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
