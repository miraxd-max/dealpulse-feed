"""RSS to Telegram bot: sends new feed items to the owner in English, and runs the owner's menu.

Each run does four things:
1. Reads what the owner sent since the last run: button taps, commands (/menu, /add, /edit,
   /delete, /list, /remove, /help, /cancel) and the replies that a button step asks for
   (a feed link, a new name).
2. Keeps the Telegram "/" command list up to date.
3. Checks every active (not paused) saved feed and finds items that were not sent before.
4. Translates the title and short description to English and sends them,
   with the original link under them. For the picture feeds (PHOTO_FEEDS) the picture is sent
   first, with that text as its caption. When the feed item has no picture, the article page is read
   for its picture (og:image, twitter:image, then the first picture in the article body); without a
   usable picture the text is sent alone.

Usage:
  python rss_bot.py                          normal run (needs the two environment values)
  python rss_bot.py --dry-run                print what would be sent; sends nothing, saves nothing
  python rss_bot.py --dry-run --feed URL     preview one feed without saving it
"""

import argparse
import hashlib
import html
import json
import logging
import os
import re
import sqlite3
import struct
import sys
import time
import unicodedata
import urllib.parse
import urllib.robotparser
from collections import namedtuple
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
MAX_PAGE_BYTES = 2 * 1024 * 1024  # an article page larger than this is not read for its picture
MAX_NEW_PER_FEED = 10      # items sent per feed per run; the rest waits for the next run
FIRST_CHECK_LIMIT = 5      # a resumed feed sends at most this many unseen items at its first check
TITLE_LIMIT = 200
DESCRIPTION_LIMIT = 300
SEND_PAUSE = 1.0           # seconds between messages, to stay well under Telegram's limits
FLOW_TTL = 30 * 60         # seconds: a button step with no reply for this long expires
NAME_LIMIT = 60            # characters allowed in a feed's display name
MESSAGE_CHUNK = 3500       # longer menu texts are split, Telegram allows 4096 characters
FEED_MIN_INTERVAL = 8 * 60  # seconds: runs come every 5 minutes, but each feed is fetched about every 10 minutes
MAX_UPDATE_ATTEMPTS = 3    # an update that keeps failing is dropped after this many runs, so it cannot block the rest
UPDATE_ENV = "RSS_BOT_UPDATE"  # one Telegram update (JSON) passed in by the Worker for an instant run
READ_ATTEMPTS = 3          # tries for one Telegram read (the web address check and getUpdates)
READ_PAUSE = 3             # seconds between two tries of the same read
# Feeds whose items come with a picture: the picture is sent as a Telegram photo, with the text as its caption.
PHOTO_FEEDS = frozenset({
    "https://miraxd-max.github.io/comss-free-feed/comss-club.xml",
    "http://feeds.feedburner.com/giveawayoftheday/feed",
})
CAPTION_LIMIT = 1024       # Telegram allows 1024 characters in a photo caption
PHOTO_MAX_BYTES = 10 * 1024 * 1024  # larger pictures are not sent; the item goes as text
PHOTO_MAX_SIDE_SUM = 10000          # Telegram: width plus height of a photo may not be more than this
PHOTO_MAX_RATIO = 20                # Telegram: the longer side may not be more than this times the shorter
PHOTO_FILE_NAMES = {"image/jpeg": "photo.jpg", "image/jpg": "photo.jpg", "image/png": "photo.png"}  # the types used

log = logging.getLogger("rss_bot")


# ---------- storage ----------

SCHEMA = """
CREATE TABLE IF NOT EXISTS feeds (
    url TEXT PRIMARY KEY,
    added_at TEXT NOT NULL,
    last_checked TEXT,
    name TEXT,
    paused INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sent_items (
    feed_url TEXT NOT NULL,
    item_key TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    PRIMARY KEY (feed_url, item_key)
);
CREATE TABLE IF NOT EXISTS sent_titles (
    title TEXT PRIMARY KEY,
    sent_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS state (
    name TEXT PRIMARY KEY,
    value TEXT
);
"""


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def clock():
    return time.time()


def open_db(path):
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    migrate(conn)
    return conn


def migrate(conn):
    """Add the columns that older saved databases do not have. Existing feeds keep their data."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(feeds)")}
    if "name" not in columns:
        conn.execute("ALTER TABLE feeds ADD COLUMN name TEXT")
    if "paused" not in columns:
        conn.execute("ALTER TABLE feeds ADD COLUMN paused INTEGER NOT NULL DEFAULT 0")
    conn.commit()


def list_feeds(conn, active_only=False):
    sql = "SELECT url FROM feeds"
    if active_only:
        sql += " WHERE paused = 0"
    sql += " ORDER BY added_at, url"
    return [row[0] for row in conn.execute(sql)]


def feed_details(conn):
    """Return (url, name, paused) for every saved feed, in the same order as list_feeds."""
    rows = conn.execute("SELECT url, name, paused FROM feeds ORDER BY added_at, url")
    return [(url, name, bool(paused)) for url, name, paused in rows]


def add_feed(conn, url):
    """Return True when the feed was saved, False when it was already saved."""
    cur = conn.execute("INSERT OR IGNORE INTO feeds (url, added_at) VALUES (?, ?)", (url, now_iso()))
    conn.commit()
    return cur.rowcount == 1


def remove_feed(conn, url):
    """Return True when the feed was removed, False when it was not saved.

    The "already sent" memory is kept on purpose: if the feed is added again later,
    the items already delivered are not delivered a second time.
    """
    cur = conn.execute("DELETE FROM feeds WHERE url = ?", (url,))
    conn.commit()
    return cur.rowcount == 1


def set_feed_name(conn, url, name):
    conn.execute("UPDATE feeds SET name = ? WHERE url = ?", (name, url))
    conn.commit()


def set_feed_paused(conn, url, paused):
    if paused:
        conn.execute("UPDATE feeds SET paused = 1 WHERE url = ?", (url,))
    else:
        # Resuming starts the gentle first check again: the newest items are sent, older ones are marked as seen.
        conn.execute("UPDATE feeds SET paused = 0, last_checked = NULL WHERE url = ?", (url,))
    conn.commit()


def feed_last_checked(conn, url):
    row = conn.execute("SELECT last_checked FROM feeds WHERE url = ?", (url,)).fetchone()
    return row[0] if row else None


def mark_checked(conn, url):
    conn.execute("UPDATE feeds SET last_checked = ? WHERE url = ?", (now_iso(), url))
    conn.commit()


def mark_current_items_seen(conn, url, parsed):
    """Mark every item the feed shows right now as already seen, so a brand-new feed sends only later items."""
    for entry in parsed.entries:
        key = item_key(entry)
        if key:
            mark_sent(conn, url, key)


def sent_keys(conn, url):
    return {row[0] for row in conn.execute("SELECT item_key FROM sent_items WHERE feed_url = ?", (url,))}


def mark_sent(conn, url, key):
    conn.execute(
        "INSERT OR IGNORE INTO sent_items (feed_url, item_key, sent_at) VALUES (?, ?, ?)",
        (url, key, now_iso()),
    )
    conn.commit()


def title_was_sent(conn, title):
    """True when an item with this normalized title was sent, from any feed and in any earlier run."""
    return conn.execute("SELECT 1 FROM sent_titles WHERE title = ?", (title,)).fetchone() is not None


def mark_title_sent(conn, title):
    conn.execute("INSERT OR IGNORE INTO sent_titles (title, sent_at) VALUES (?, ?)", (title, now_iso()))
    conn.commit()


def get_state(conn, name, default=None):
    row = conn.execute("SELECT value FROM state WHERE name = ?", (name,)).fetchone()
    return row[0] if row else default


def set_state(conn, name, value):
    conn.execute("INSERT OR REPLACE INTO state (name, value) VALUES (?, ?)", (name, value))
    conn.commit()


def delete_state(conn, name):
    conn.execute("DELETE FROM state WHERE name = ?", (name,))
    conn.commit()


def fetch_key(url):
    return f"fetch_at:{url}"


def feed_is_due(conn, url):
    """True when this feed was not fetched in the last FEED_MIN_INTERVAL seconds (or never)."""
    last = get_state(conn, fetch_key(url))
    return last is None or clock() - float(last) >= FEED_MIN_INTERVAL


# ---------- button steps (kept per chat in the state table) ----------

def flow_key(chat_id):
    return f"flow:{chat_id}"


def start_flow(conn, chat_id, step, feed=None):
    """Open a step that waits for the owner's next text message."""
    set_state(conn, flow_key(chat_id), json.dumps({"step": step, "feed": feed, "at": clock()}))


def clear_flow(conn, chat_id):
    conn.execute("DELETE FROM state WHERE name = ?", (flow_key(chat_id),))
    conn.commit()


def load_flow(conn, chat_id):
    """Return (flow, expired). flow is None when no step is open or the open step has expired."""
    raw = get_state(conn, flow_key(chat_id))
    if not raw:
        return None, False
    flow = json.loads(raw)
    if clock() - flow["at"] > FLOW_TTL:
        clear_flow(conn, chat_id)
        return None, True
    return flow, False


def feed_token(url):
    """A short id that fits in a button (Telegram allows 64 bytes), so links never go into button data."""
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def find_feed(conn, token):
    """Return (url, name, paused) for the feed with this button id, or None when it is not saved."""
    for url, name, paused in feed_details(conn):
        if feed_token(url) == token:
            return url, name, paused
    return None


def feed_label(url, name):
    return name or urllib.parse.urlsplit(url).netloc or url


# ---------- reading feeds ----------

def item_key(entry):
    """A stable key for a feed item, so the same item is never sent twice."""
    raw = entry.get("id") or entry.get("link") or entry.get("title") or ""
    if not raw:
        return ""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


IMG_SRC = re.compile(r"""<img\b[^>]*?\ssrc\s*=\s*["']([^"']+)["']""", re.IGNORECASE)


def item_image_url(entry):
    """Return the picture link of a feed item, or "" when it has none.

    Looks at the enclosure, then the media content and thumbnail tags, then the first image in the description.
    """
    candidates = []
    for enc in entry.get("enclosures") or []:
        if str(enc.get("type", "")).startswith("image/"):
            candidates.append(enc.get("href"))
    for media in entry.get("media_content") or []:
        if media.get("medium") == "image" or str(media.get("type", "")).startswith("image/"):
            candidates.append(media.get("url"))
    for thumb in entry.get("media_thumbnail") or []:
        candidates.append(thumb.get("url"))
    match = IMG_SRC.search(entry.get("summary") or "")
    if match:
        candidates.append(html.unescape(match.group(1)))
    for url in candidates:
        if isinstance(url, str) and url.startswith(("https://", "http://")):
            return url
    return ""


META_TAG = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
IMG_TAG = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
ARTICLE_BODY = re.compile(r"<(article|main)\b[^>]*>(.*?)</\1\s*>", re.IGNORECASE | re.DOTALL)
TAG_ATTRIBUTE = re.compile(r"""([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""")
PAGE_PICTURE_META = ("og:image", "twitter:image", "twitter:image:src")  # best first
LAZY_IMAGE_ATTRIBUTES = ("data-src", "data-original", "data-lazy-src", "src")  # the real picture is often here
ICON_WORDS = ("logo", "icon", "favicon", "avatar", "sprite", "emoji", "badge", "spinner")
PAGE_HEADERS = {**HEADERS, "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8"}


def tag_attributes(tag):
    """The attributes of one HTML tag: names in lowercase, values unescaped. The first of a repeated name wins."""
    attrs = {}
    for match in TAG_ATTRIBUTE.finditer(tag):
        value = next(group for group in match.groups()[1:] if group is not None)
        attrs.setdefault(match.group(1).lower(), html.unescape(value).strip())
    return attrs


def absolute_web_link(base, value):
    """The link as a full http or https address (relative links are joined to the page), or "" when it is not one."""
    if not value:
        return ""
    full = urllib.parse.urljoin(base, value.strip())
    return full if full.startswith(("https://", "http://")) else ""


def looks_like_icon(full_url, attrs):
    """True for a small decoration: a logo, icon, avatar or vector/icon file. Judged by the address and the class and id."""
    path = urllib.parse.urlsplit(full_url).path.lower()
    if path.endswith((".svg", ".ico")):
        return True
    text = f"{path} {attrs.get('class', '')} {attrs.get('id', '')}".lower()
    return any(word in text for word in ICON_WORDS)


def page_picture_urls(page_url, page_html):
    """Return the picture links of an article page, best first, without duplicates.

    The og:image, then the twitter:image, then the first picture in the article body that is not an icon
    or logo. The article body is the first article or main block, or the whole page when there is none.
    Relative links are made full addresses using the page address.
    """
    found = {}
    for tag in META_TAG.findall(page_html):
        attrs = tag_attributes(tag)
        name = (attrs.get("property") or attrs.get("name") or "").lower()
        if name in PAGE_PICTURE_META and name not in found and attrs.get("content"):
            found[name] = attrs["content"]
    raw = [found[name] for name in PAGE_PICTURE_META if name in found]

    block = ARTICLE_BODY.search(page_html)
    body = block.group(2) if block else page_html
    for tag in IMG_TAG.findall(body):
        attrs = tag_attributes(tag)
        chosen = ""
        for attr in LAZY_IMAGE_ATTRIBUTES:
            full = absolute_web_link(page_url, attrs.get(attr, ""))
            if full and not looks_like_icon(full, attrs):
                chosen = full
                break
        if chosen:
            raw.append(chosen)
            break

    result = []
    for value in raw:
        full = absolute_web_link(page_url, value)
        if full and full not in result:
            result.append(full)
    return result


def fetch_article_page(url):
    """Return the HTML of an article page, or None when it cannot be read now.

    The same rules as for feeds apply: robots.txt must allow it, and the answer must be a page of at most
    MAX_PAGE_BYTES. Nothing is stored.
    """
    if not robots_allows(url):
        log.info("Article page not read (robots.txt does not allow it, or it could not be checked).")
        return None
    try:
        resp = requests.get(url, headers=PAGE_HEADERS, timeout=HTTP_TIMEOUT)
    except requests.RequestException:
        return None
    if resp.status_code != 200 or len(resp.content) > MAX_PAGE_BYTES:
        return None
    content_type = resp.headers.get("Content-Type", "").lower()
    if "html" not in content_type:
        return None
    return resp.text


def article_picture_urls(link):
    """The picture links found on the article page of an item (see page_picture_urls). Empty when none."""
    if not link.startswith(("https://", "http://")):
        return []
    page_html = fetch_article_page(link)
    return page_picture_urls(link, page_html) if page_html else []


APOSTROPHES = "'’‘`ʼ"   # "Trump's" and "Trumps" are the same word
SYMBOLS_KEPT = set("#%&@°")      # symbols that change what a title means: C# is not C, 5% is not 5
ARABIC_TATWEEL = "ـ"             # the stretching line in Arabic words: decoration only


def normalize_title(text):
    """The form used to compare titles: lowercase, no vowel marks, most punctuation and extra spaces removed.

    Letters and digits of every script are kept, so Arabic titles compare as Arabic. Symbols that change
    the meaning (+ # % & $ and similar) are kept, so "C++" and "C#" are not the same title as "C".
    Emoji and decorative symbols are dropped. Returns "" when nothing is left (such a title is never
    used for the duplicate check).
    """
    text = unicodedata.normalize("NFKC", text or "").lower()
    kept = []
    for ch in text:
        category = unicodedata.category(ch)
        if category[0] == "M" or ch == ARABIC_TATWEEL or ch in APOSTROPHES:
            continue                    # vowel marks, tatweel, apostrophes: dropped without a space
        if category[0] in "LN" or category in ("Sm", "Sc") or ch in SYMBOLS_KEPT:
            kept.append(ch)
        else:
            kept.append(" ")
    return " ".join("".join(kept).split())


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


def visible_length(message_html):
    """The length Telegram counts for a caption: UTF-16 units of the text the reader sees."""
    return len(plain_preview(message_html).encode("utf-16-le")) // 2


def cut_to(text, limit):
    """Shorten text to at most limit characters; a cut text ends with three dots."""
    if len(text) <= limit:
        return text
    if limit <= 3:
        return ""
    return shorten(text, limit - 3)


def make_caption(title_en, desc_en, link, fully_translated):
    """Return the photo caption (HTML) with at most CAPTION_LIMIT visible characters.

    The description is shortened first, then the title. The link and the translation note stay whole.
    Returns None when even the title-less caption with the link is too long.
    """
    message = format_message(title_en, desc_en, link, fully_translated)
    if visible_length(message) <= CAPTION_LIMIT:
        return message
    frame = visible_length(format_message("", "", link, fully_translated))
    room = CAPTION_LIMIT - frame  # characters left for the title and the description
    while room >= 0:
        title_cut = cut_to(title_en, room)
        desc_cut = cut_to(desc_en, room - len(title_cut) - 1)  # 1 for the line break before the description
        caption = format_message(title_cut, desc_cut, link, fully_translated)
        if visible_length(caption) <= CAPTION_LIMIT:
            return caption
        room -= 1  # UTF-16 counting can be a little longer than the characters cut; try again shorter
    return None


def read_picture_header(content):
    """Return (file name, width, height) when the bytes start like a JPEG or PNG with a readable size, else None.

    This reads the file signature and the size from the header only; it does not decode the picture.
    """
    if content[:3] == b"\xff\xd8\xff":
        return _jpeg_header(content)
    if content[:8] == b"\x89PNG\r\n\x1a\n" and content[12:16] == b"IHDR" and len(content) >= 24:
        width, height = struct.unpack(">II", content[16:24])
        return "photo.png", width, height
    return None


def _jpeg_header(content):
    """The size from the first frame header of a JPEG, or None when there is none."""
    i = 2
    while i + 4 <= len(content):
        if content[i] != 0xFF:
            return None
        marker = content[i + 1]
        if marker == 0xFF:          # fill byte before a marker
            i += 1
            continue
        if marker in (0x01, 0xD8) or 0xD0 <= marker <= 0xD7:   # markers with no length
            i += 2
            continue
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):   # start-of-frame markers
            if i + 9 > len(content):
                return None
            height, width = struct.unpack(">HH", content[i + 5:i + 9])
            return "photo.jpg", width, height
        (length,) = struct.unpack(">H", content[i + 2:i + 4])
        i += 2 + length
    return None


def photo_is_usable(content, file_name):
    """True when the bytes really are a JPEG or PNG of the declared type, and within Telegram's photo limits.

    Telegram refuses a photo whose width plus height is more than 10000, or whose longer side is more than
    20 times the shorter one.
    """
    header = read_picture_header(content)
    if header is None:
        return False
    real_name, width, height = header
    if real_name != file_name or width <= 0 or height <= 0:
        return False
    if width + height > PHOTO_MAX_SIDE_SUM:
        return False
    return max(width, height) <= PHOTO_MAX_RATIO * min(width, height)


def download_picture(url):
    """Return (bytes, file name) for a picture link, or None when it cannot be used.

    Only a JPEG or PNG of at most PHOTO_MAX_BYTES is used, whose bytes really are that type and whose size
    is within Telegram's photo limits. A missing picture, a server error, another type (for example an icon
    file or a web page) or a picture that fails these checks returns None, and the next candidate is tried.
    """
    try:
        resp = requests.get(url, headers=HEADERS, timeout=HTTP_TIMEOUT)
    except requests.RequestException:
        return None
    if resp.status_code != 200:
        return None
    content_type = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
    file_name = PHOTO_FILE_NAMES.get(content_type)
    content = resp.content
    if not file_name or not content or len(content) > PHOTO_MAX_BYTES:
        return None
    if not photo_is_usable(content, file_name):
        return None
    return content, file_name


def find_photo(entry, link):
    """Return (bytes, file name) of a usable picture for one item, or None.

    The picture in the feed item is tried first. When the item has none, or it cannot be used, the article
    page is read and its pictures are tried in turn (og:image, twitter:image, first article picture).
    The article page is only read when needed.
    """
    feed_image = item_image_url(entry)
    if feed_image:
        photo = download_picture(feed_image)
        if photo is not None:
            return photo
    for image in article_picture_urls(link):
        photo = download_picture(image)
        if photo is not None:
            return photo
    return None


# ---------- Telegram ----------

class TelegramError(Exception):
    pass


class TelegramNetworkError(TelegramError):
    """Telegram could not be reached in time, or it answered that it is busy (HTTP 429 or 5xx).

    This is temporary: the read is tried again, and if it still fails the run reports a warning, not a failure.
    """


def telegram_call(token, method, payload, files=None):
    url = TELEGRAM_API.format(token=token, method=method)
    try:
        if files:
            resp = requests.post(url, data=payload, files=files, timeout=HTTP_TIMEOUT)
        else:
            resp = requests.post(url, json=payload, timeout=HTTP_TIMEOUT)
    except requests.RequestException as exc:
        # Do not include the exception text: it can contain the request address with the token.
        raise TelegramNetworkError(f"network error ({type(exc).__name__})")
    busy = resp.status_code == 429 or resp.status_code >= 500
    try:
        data = resp.json()
    except ValueError:
        if busy:
            raise TelegramNetworkError(f"Telegram is busy (status {resp.status_code})")
        raise TelegramError(f"unexpected answer from Telegram (status {resp.status_code})")
    if not data.get("ok"):
        if busy:
            raise TelegramNetworkError(f"Telegram is busy (status {resp.status_code})")
        raise TelegramError(f"Telegram refused the request: {data.get('description', resp.status_code)}")
    return data["result"]


def telegram_read(token, method, payload):
    """Call a Telegram method that only reads. A temporary failure is tried again after a short pause.

    Only TelegramNetworkError is retried. A refusal (for example a wrong token, status 401) is raised at once.
    The last error is raised when every try failed. Nothing is stored here, so a failed read moves nothing.
    """
    for attempt in range(1, READ_ATTEMPTS + 1):
        try:
            return telegram_call(token, method, payload)
        except TelegramNetworkError as exc:
            if attempt == READ_ATTEMPTS:
                raise
            # Only the error type is logged, never the request address.
            log.warning("Telegram did not answer (%s), try %d of %d. Trying again.",
                        type(exc).__name__, attempt, READ_ATTEMPTS)
            time.sleep(READ_PAUSE)


def send_text(token, chat_id, text, html_mode=False, reply_markup=None):
    payload = {
        "chat_id": chat_id,
        "text": text,
        "link_preview_options": {"is_disabled": True},
    }
    if html_mode:
        payload["parse_mode"] = "HTML"
    if reply_markup:
        payload["reply_markup"] = reply_markup
    telegram_call(token, "sendMessage", payload)


def send_picture(token, chat_id, photo, caption):
    """Send a picture (bytes, file name) with the caption under it. Raises TelegramError when Telegram refuses."""
    content, file_name = photo
    telegram_call(
        token, "sendPhoto",
        {"chat_id": chat_id, "caption": caption, "parse_mode": "HTML"},
        files={"photo": (file_name, content)},
    )


def answer_callback(token, callback_id):
    """Stop the loading mark on a button. Telegram may refuse a late answer; the caller copes with that."""
    telegram_call(token, "answerCallbackQuery", {"callback_query_id": callback_id})


BOT_COMMANDS = [
    {"command": "menu", "description": "Open the menu with buttons"},
    {"command": "add", "description": "Add an RSS or Atom feed"},
    {"command": "edit", "description": "Rename a feed, or pause and resume it"},
    {"command": "delete", "description": "Delete a feed (asks you to confirm)"},
    {"command": "list", "description": "Show my feeds and their status"},
    {"command": "remove", "description": "Stop a feed by its link"},
    {"command": "cancel", "description": "Stop the step you are in"},
    {"command": "help", "description": "How the bot works"},
]


def sync_bot_commands(conn, token):
    """Set the "/" command list only when it changed, so runs do not repeat the call."""
    digest = hashlib.sha256(json.dumps(BOT_COMMANDS, sort_keys=True).encode("utf-8")).hexdigest()
    if get_state(conn, "commands_hash") == digest:
        return
    telegram_call(token, "setMyCommands", {"commands": BOT_COMMANDS})
    set_state(conn, "commands_hash", digest)


# ---------- feed checks ----------

def deliver_item(url, entry, title_en, desc_en, link, fully_translated, send, send_photo=None):
    """Send one item. For a photo feed the picture goes first, with the text as its caption.

    The picture comes from the feed item or, when there is none usable, from the article page (see find_photo).
    An item with no usable picture, or whose picture is refused by Telegram, is sent as the normal text,
    so no item is lost. Raises TelegramError when the text cannot be sent.
    """
    if send_photo is not None and url in PHOTO_FEEDS:
        caption = make_caption(title_en, desc_en, link, fully_translated)
        photo = find_photo(entry, link) if caption else None
        if photo is not None:
            try:
                send_photo(photo, caption)
                return
            except TelegramError as exc:
                log.warning("The picture of an item from %s could not be sent (%s); sending the text instead.",
                            url, exc)
    send(format_message(title_en, desc_en, link, fully_translated))


def check_feed(conn, url, send, dry_run=False, problems=None, run_titles=None, send_photo=None):
    """Send the new items of one feed. Returns the number of items sent (or that would be sent).

    An item whose English title matches an item already sent (from any feed, or earlier in this run)
    is not sent again; it is marked as seen so it is not looked at again. run_titles is the set of
    titles sent in the current run; pass the same set to every feed checked in one run (dry runs need it,
    because they save nothing).

    For the feeds in PHOTO_FEEDS, send_photo(photo, caption) sends the picture with the text as caption
    (see deliver_item). Dry runs never download or send pictures and never read article pages; they only
    say which items have a picture in the feed.

    When a send fails, the item is kept for the next run and "TelegramError" is added to problems (if given).
    """
    if run_titles is None:
        run_titles = set()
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
        # Compared on the English title, which is the title the owner actually receives.
        title = normalize_title(title_en)
        if title and (title in run_titles or title_was_sent(conn, title)):
            log.info("%s: skipped an item whose title was already sent.", url)
            if dry_run:
                print("(Skipped: the same title was already sent from another feed or earlier.)")
                print("-" * 40)
            else:
                mark_sent(conn, url, key)
            continue
        message = format_message(title_en, desc_en, link, fully)
        if dry_run:
            print(plain_preview(message))
            if url in PHOTO_FEEDS:
                print("(Sent as a photo with this text as caption.)" if item_image_url(entry)
                      else "(No picture in this item: the article page is checked for one when sent.)")
            print("-" * 40)
            if title:
                run_titles.add(title)
            sent += 1
            continue
        try:
            deliver_item(url, entry, title_en, desc_en, link, fully, send, send_photo)
        except TelegramError as exc:
            log.error("Could not send an item from %s: %s", url, exc)
            if problems is not None:
                problems.append("TelegramError")
            continue
        mark_sent(conn, url, key)
        if title:
            mark_title_sent(conn, title)
            run_titles.add(title)
        sent += 1
        time.sleep(SEND_PAUSE)

    if not dry_run:
        mark_checked(conn, url)
    log.info("%s: %s %d item(s).", url, "would send" if dry_run else "sent", sent)
    return sent


# ---------- menus and replies ----------

Reply = namedtuple("Reply", ["text", "markup", "html"], defaults=(None, False))


def plain(text, markup=None):
    return Reply(text, markup, False)


def screen(text, markup=None):
    """A reply whose text is HTML: every name and link in it must be escaped first."""
    return Reply(text, markup, True)


def button(label, data):
    return {"text": label, "callback_data": data}


def keyboard(rows):
    return {"inline_keyboard": rows}


MENU_MARKUP = keyboard([
    [button("Add feed", "add"), button("Edit feed", "edit")],
    [button("Delete feed", "del"), button("My subscriptions", "subs")],
    [button("Help", "help")],
])
BACK_MARKUP = keyboard([[button("Back to menu", "menu")]])
CANCEL_MARKUP = keyboard([[button("Cancel", "cancel")]])

MENU_TEXT = (
    "DealPulse Feed menu\n\n"
    "Choose what you want to do. Button replies come at the next check, within about 10 minutes."
)
ADD_PROMPT = (
    "Send me the RSS or Atom link of the feed you want to add. It must start with https://\n"
    "I will check that it can be read before I save it."
)
NAME_PROMPT = f"Send the new display name for this feed (1 to {NAME_LIMIT} characters)."
NOT_A_LINK = "That does not look like a web link. It should start with https://. Send another link, or press Cancel."
NOT_A_FEED = (
    "I could not read a feed at that link, so I did not save it. "
    "Check that it opens as a feed in a browser. Send another link, or press Cancel."
)
EXPIRED_TEXT = "That step expired because there was no reply for 30 minutes. Start again from the menu."
GENERIC_ERROR = "Something went wrong with that action. Please try again later."

HELP_TEXT = (
    "DealPulse Feed help\n\n"
    "Use the menu buttons, or type a command:\n"
    "/menu - open the menu\n"
    "/add <link> - add an RSS or Atom feed (or send /add alone, then the link)\n"
    "/edit - rename a feed, or pause and resume it\n"
    "/delete - delete a feed (you confirm first)\n"
    "/list - show the saved feeds and their status\n"
    "/remove <link> - stop a feed by its link\n"
    "/cancel - stop the step you are in\n"
    "/help - show this message\n\n"
    "How it works: the bot checks active feeds every 10 minutes and sends each new item once, "
    "translated to English when possible, with the original link. Paused feeds are not checked.\n\n"
    "Button taps and commands are read at the next check, so a reply can take up to about 10 minutes. "
    "A step with no reply for 30 minutes expires."
)


def gone_reply():
    return plain("That feed is no longer saved.", BACK_MARKUP)


def feed_list_reply(conn, action, prompt, empty_text):
    details = feed_details(conn)
    if not details:
        return screen(empty_text, BACK_MARKUP)
    rows = []
    for url, name, paused in details:
        label = shorten(feed_label(url, name), 40) + (" (paused)" if paused else "")
        rows.append([button(label, f"{action}:{feed_token(url)}")])
    rows.append([button("Back to menu", "menu")])
    return screen(prompt, keyboard(rows))


def feed_screen(conn, token, note=""):
    found = find_feed(conn, token)
    if found is None:
        return gone_reply()
    url, name, paused = found
    status = "paused" if paused else "active"
    toggle = button("Resume", "ep:" + token) if paused else button("Pause", "ep:" + token)
    text = (note + "\n\n" if note else "") + (
        f"<b>{html.escape(feed_label(url, name))}</b>\nStatus: {status}\n{html.escape(url)}\n\n"
        "What do you want to change?"
    )
    return screen(text, keyboard([[button("Change name", "en:" + token), toggle], [button("Back to menu", "menu")]]))


def delete_confirm_reply(conn, token):
    found = find_feed(conn, token)
    if found is None:
        return gone_reply()
    url, name, _ = found
    text = (
        "Delete this feed?\n"
        f"<b>{html.escape(feed_label(url, name))}</b>\n{html.escape(url)}\n\n"
        "Nothing is deleted until you press Yes, delete."
    )
    return screen(text, keyboard([[button("Yes, delete", "dy:" + token), button("Cancel", "cancel")]]))


def subscriptions_reply(conn):
    details = feed_details(conn)
    if not details:
        return screen("No feeds are saved yet. Open Add feed to save one.", BACK_MARKUP)
    entries = []
    for i, (url, name, paused) in enumerate(details, 1):
        status = "paused" if paused else "active"
        entries.append(f"{i}. <b>{html.escape(feed_label(url, name))}</b> - {status}\n{html.escape(url)}")
    text = f"<b>My subscriptions</b> ({len(details)})\n\n" + "\n\n".join(entries)
    return screen(text, BACK_MARKUP)


def add_step(conn, chat_id, text):
    """Check a link sent in the add step (from the Add feed button or /add). The step stays open on failure."""
    parts = text.split()
    url = parts[0] if parts else ""
    if not url.startswith(("http://", "https://")) or len(url) > 500:
        done, reply = False, plain(NOT_A_LINK, CANCEL_MARKUP)
    elif url in list_feeds(conn):
        done, reply = True, plain("This feed is already saved.", BACK_MARKUP)
    else:
        parsed = fetch_feed(url)
        if parsed is None:
            done, reply = False, plain(NOT_A_FEED, CANCEL_MARKUP)
        else:
            # Items already on the feed are remembered as seen, so only items published from now on are sent.
            mark_current_items_seen(conn, url, parsed)
            add_feed(conn, url)
            done = True
            reply = screen(
                f"Saved: {html.escape(url)}\nOnly items published from now on will be sent.",
                BACK_MARKUP,
            )
    if done:
        clear_flow(conn, chat_id)
    else:
        start_flow(conn, chat_id, "await_link")
    return reply


def name_step(conn, chat_id, flow, text):
    found = find_feed(conn, flow.get("feed") or "")
    if found is None:
        clear_flow(conn, chat_id)
        return gone_reply()
    name = " ".join(text.split())
    if not name or len(name) > NAME_LIMIT:
        start_flow(conn, chat_id, "await_name", feed=flow.get("feed"))
        return plain(f"Send a name of 1 to {NAME_LIMIT} characters, or press Cancel.", CANCEL_MARKUP)
    set_feed_name(conn, found[0], name)
    clear_flow(conn, chat_id)
    return screen(f"Name saved: <b>{html.escape(name)}</b>", BACK_MARKUP)


def flow_reply(conn, chat_id, flow, text):
    if flow.get("step") == "await_link":
        return add_step(conn, chat_id, text)
    if flow.get("step") == "await_name":
        return name_step(conn, chat_id, flow, text)
    clear_flow(conn, chat_id)
    return screen(MENU_TEXT, MENU_MARKUP)


def command_reply(conn, chat_id, text):
    """Return the Reply for one command from the owner."""
    parts = text.split(maxsplit=1)
    command = parts[0].split("@")[0].lower()
    argument = parts[1].strip() if len(parts) > 1 else ""

    if command in ("/start", "/menu"):
        return screen(MENU_TEXT, MENU_MARKUP)

    if command == "/help":
        return plain(HELP_TEXT)

    if command == "/cancel":
        return plain("Stopped. Send /menu to open the menu.", BACK_MARKUP)

    if command == "/list":
        details = feed_details(conn)
        if not details:
            return plain("No feeds are saved yet. Use /add <link> to add one.")
        lines = []
        for i, (url, name, paused) in enumerate(details, 1):
            prefix = f"{name}: " if name else ""
            lines.append(f"{i}. {prefix}{url}" + (" (paused)" if paused else ""))
        return plain("Saved feeds:\n" + "\n".join(lines))

    if command == "/add":
        if not argument:
            start_flow(conn, chat_id, "await_link")
            return plain("Please send the link you want to add, for example: https://example.com/rss.xml\n"
                         "I will check that it can be read before I save it.", CANCEL_MARKUP)
        return add_step(conn, chat_id, argument)

    if command == "/edit":
        return feed_list_reply(conn, "e", "Choose a feed to edit.", "No feeds are saved yet. Use /add first.")

    if command == "/delete":
        return feed_list_reply(conn, "d", "Choose a feed to delete. Nothing is deleted until you confirm.",
                               "No feeds are saved yet.")

    if command == "/remove":
        if not argument:
            return plain("Please send the link after the command, for example: /remove https://example.com/rss.xml")
        url = argument.split()[0]
        if find_feed(conn, feed_token(url)) is None and url not in list_feeds(conn):
            return plain("That feed is not in the list. Use /list to see the saved feeds.")
        remove_feed(conn, url)
        return plain("Removed. I will not check this feed any more.")

    return plain("I do not know that command. Send /help to see the list.")


def handle_command(conn, text, chat_id="owner"):
    """Return the reply text for one command (used by the text commands and by tests)."""
    return command_reply(conn, chat_id, text).text


def callback_reply(conn, chat_id, data):
    """Return the Reply for one button tap."""
    if data == "menu":
        return screen(MENU_TEXT, MENU_MARKUP)
    if data == "cancel":
        clear_flow(conn, chat_id)
        return screen("Cancelled.\n\n" + MENU_TEXT, MENU_MARKUP)
    if data == "add":
        start_flow(conn, chat_id, "await_link")
        return screen(ADD_PROMPT, CANCEL_MARKUP)
    if data == "edit":
        return feed_list_reply(conn, "e", "Choose a feed to edit.", "No feeds are saved yet. Use Add feed first.")
    if data == "del":
        return feed_list_reply(conn, "d", "Choose a feed to delete. Nothing is deleted until you confirm.",
                               "No feeds are saved yet.")
    if data == "subs":
        return subscriptions_reply(conn)
    if data == "help":
        return screen(html.escape(HELP_TEXT), BACK_MARKUP)

    action, _, token = data.partition(":")
    if action == "e":
        return feed_screen(conn, token)
    if action == "en":
        if find_feed(conn, token) is None:
            return gone_reply()
        start_flow(conn, chat_id, "await_name", feed=token)
        return screen(NAME_PROMPT, CANCEL_MARKUP)
    if action == "ep":
        found = find_feed(conn, token)
        if found is None:
            return gone_reply()
        url, _, paused = found
        set_feed_paused(conn, url, not paused)
        note = ("Resumed. The next check sends items that are new since the last check." if paused
                else "Paused. This feed will not be checked until you resume it.")
        return feed_screen(conn, token, note)
    if action == "d":
        return delete_confirm_reply(conn, token)
    if action == "dy":
        found = find_feed(conn, token)
        if found is None:
            return gone_reply()
        url, name, _ = found
        remove_feed(conn, url)
        return screen(
            f"Deleted: <b>{html.escape(feed_label(url, name))}</b>. I will not check this feed any more.",
            BACK_MARKUP,
        )
    return screen(MENU_TEXT, MENU_MARKUP)


def split_message(text, limit=MESSAGE_CHUNK):
    """Split a long text on line breaks, so each part fits in one Telegram message."""
    if len(text) <= limit:
        return [text]
    parts, current = [], ""
    for line in text.split("\n"):
        candidate = line if not current else current + "\n" + line
        if current and len(candidate) > limit:
            parts.append(current)
            current = line
        else:
            current = candidate
    parts.append(current)
    return parts


def send_reply(token, chat_id, reply):
    """Send the reply in parts. A failed part raises TelegramError, so the update is tried again next run."""
    parts = split_message(reply.text)
    for i, part in enumerate(parts):
        markup = reply.markup if i == len(parts) - 1 else None
        send_text(token, chat_id, part, html_mode=reply.html, reply_markup=markup)
        time.sleep(SEND_PAUSE)


def show(token, chat_id, message_id, reply):
    """Replace the menu the owner tapped with the new screen; send a new message if that is not possible."""
    if message_id and len(reply.text) <= MESSAGE_CHUNK:
        payload = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": reply.text,
            "link_preview_options": {"is_disabled": True},
        }
        if reply.html:
            payload["parse_mode"] = "HTML"
        if reply.markup:
            payload["reply_markup"] = reply.markup
        try:
            telegram_call(token, "editMessageText", payload)
            return
        except TelegramError as exc:
            if "not modified" in str(exc):
                return
            log.info("Could not edit the menu message (%s); sending a new one.", exc)
    send_reply(token, chat_id, reply)


def handle_message(conn, token, owner_id, message):
    chat_id = str((message.get("chat") or {}).get("id", ""))
    if chat_id != str(owner_id):
        return
    text = (message.get("text") or "").strip()
    if not text:
        return
    try:
        if text.startswith("/"):
            clear_flow(conn, chat_id)  # any command ends the step that was open
            reply = command_reply(conn, chat_id, text)
        else:
            flow, expired = load_flow(conn, chat_id)
            if expired:
                reply = plain(EXPIRED_TEXT, BACK_MARKUP)
            elif flow is None:
                return  # plain text outside a step is ignored
            else:
                reply = flow_reply(conn, chat_id, flow, text)
    except Exception:
        log.exception("A message could not be handled.")
        reply = plain("Something went wrong with that command. Please try again later.", MENU_MARKUP)
    send_reply(token, owner_id, reply)


def handle_callback(conn, token, owner_id, query):
    message = query.get("message") or {}
    chat_id = str((message.get("chat") or {}).get("id", ""))
    from_id = str((query.get("from") or {}).get("id", ""))
    if chat_id != str(owner_id) or from_id != str(owner_id):
        return  # other people get no answer at all
    callback_id = query.get("id")
    if callback_id:
        try:
            answer_callback(token, callback_id)
        except TelegramError as exc:
            log.info("Could not answer a button tap: %s", exc)
    try:
        reply = callback_reply(conn, chat_id, query.get("data") or "")
    except Exception:
        log.exception("A button action failed.")
        reply = screen(GENERIC_ERROR, MENU_MARKUP)
    show(token, owner_id, message.get("message_id"), reply)


def failure_key(update_id):
    return f"update_failures:{update_id}"


def handle_update(conn, token, owner_id, update):
    """Handle one update: a button tap or a message. Raises when it could not be handled."""
    if update.get("callback_query"):
        handle_callback(conn, token, owner_id, update["callback_query"])
    elif update.get("message"):
        handle_message(conn, token, owner_id, update["message"])


class BadUpdateInput(ValueError):
    """The update text given to this run is not a usable Telegram update."""


def parse_update_input(raw):
    """Return the one Telegram update passed to this run, or None when the text is empty (a normal run).

    The text is the update as JSON. Raises BadUpdateInput when text was given but it is not a message or a button tap.
    """
    text = (raw or "").strip()
    if not text:
        return None
    try:
        update = json.loads(text)
    except (ValueError, RecursionError):
        raise BadUpdateInput("not JSON")
    if not isinstance(update, dict) or not isinstance(update.get("update_id"), int):
        raise BadUpdateInput("no update id")
    if not (isinstance(update.get("message"), dict) or isinstance(update.get("callback_query"), dict)):
        raise BadUpdateInput("neither a message nor a button tap")
    return update


def webhook_state(token):
    """Return (is_set, failing).

    is_set: Telegram sends this bot's updates to a web address, so getUpdates is refused and skipped.
    failing: that address has a recorded delivery error, so the owner's messages are not being read.
    """
    info = telegram_read(token, "getWebhookInfo", {})
    if not isinstance(info, dict) or not info.get("url"):
        return False, False
    return True, bool(info.get("last_error_message") or info.get("last_error_date"))


def handle_dispatched_update(conn, token, owner_id, update, report):
    """Handle the one update the Worker passed on. It did not come from getUpdates, so the stored offset is left alone."""
    try:
        handle_update(conn, token, owner_id, update)
    except Exception as exc:
        # Only the type of the error is kept: its message can contain addresses.
        report["errors"].append(type(exc).__name__)
        log.error("The button tap or message could not be handled (%s).", type(exc).__name__)
        return
    report["commands_handled"] += 1


def process_updates(conn, token, owner_id, report=None):
    """Handle the owner's new updates, in order.

    The stored offset moves past an update only after it was handled, so nothing is lost when a
    handle fails. A failed update and the rest of this batch wait for the next run. After
    MAX_UPDATE_ATTEMPTS failed runs the update is dropped, so one bad update cannot block the others.
    """
    report = report if report is not None else new_report()
    offset = int(get_state(conn, "update_offset", "0"))
    updates = telegram_read(
        token, "getUpdates",
        {"offset": offset, "timeout": 0, "allowed_updates": ["message", "callback_query"]},
    )
    for update in updates:
        update_id = update["update_id"]
        handled = True
        try:
            handle_update(conn, token, owner_id, update)
        except Exception as exc:
            handled = False
            report["errors"].append(type(exc).__name__)
            failures = int(get_state(conn, failure_key(update_id), "0")) + 1
            if failures < MAX_UPDATE_ATTEMPTS:
                set_state(conn, failure_key(update_id), str(failures))
                log.error("An update could not be handled (attempt %d of %d). It will be tried again next run.",
                          failures, MAX_UPDATE_ATTEMPTS)
                return
            log.error("An update failed %d times and is dropped so that the others can be handled.", failures)
        delete_state(conn, failure_key(update_id))
        set_state(conn, "update_offset", str(update_id + 1))
        if handled:
            report["commands_handled"] += 1


# ---------- run report (read by run_log.py in the workflow) ----------

def new_report():
    return {"items_sent": 0, "commands_handled": 0, "errors": [], "warnings": []}


def write_report(report):
    """Write the run summary to the file named in RSS_BOT_REPORT. Only type names of errors are stored."""
    path = os.environ.get("RSS_BOT_REPORT", "").strip()
    if not path:
        return
    with open(path, "w", encoding="utf-8") as f:
        json.dump(report, f)


# ---------- entry point ----------

def read_settings():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    owner = os.environ.get("OWNER_CHAT_ID", "").strip()
    if not token or not owner:
        print("Set TELEGRAM_BOT_TOKEN and OWNER_CHAT_ID first. See README.md.", file=sys.stderr)
        return None, None
    return token, owner


def run_check(conn, report):
    """The normal run: handle the owner's updates, then send the new items of each due feed.

    The updates come from one of two places:
    - an update passed in RSS_BOT_UPDATE (an instant run started by the Worker): only that one is handled;
    - otherwise getUpdates, unless Telegram already delivers updates to a web address (then it is skipped).

    Returns 0 when nothing went wrong (a temporary read failure is only a warning in report["warnings"]),
    1 when something did (recorded in report["errors"]), 2 without settings.
    """
    token, owner = read_settings()
    if token is None:
        report["errors"].append("MissingSettings")
        return 2

    try:
        sync_bot_commands(conn, token)
    except TelegramError as exc:
        log.error("Could not update the / command list: %s", exc)
        report["errors"].append("TelegramError")

    raw_update = os.environ.get(UPDATE_ENV, "").strip()
    try:
        update = parse_update_input(raw_update)
    except BadUpdateInput as exc:
        log.error("The update given to this run cannot be used (%s).", exc)
        report["errors"].append("BadUpdateInput")
    else:
        try:
            if raw_update:
                handle_dispatched_update(conn, token, owner, update, report)
            else:
                is_set, failing = webhook_state(token)
                if not is_set:
                    process_updates(conn, token, owner, report)
                else:
                    log.info("Telegram sends updates to a web address for this bot, so getUpdates is skipped.")
                    if failing:
                        # Not silent: the run is marked failed so the owner can see why nothing is being answered.
                        log.error("Telegram reports a delivery error for the web address of this bot. "
                                  "Check the Worker connection (worker/README.md, step 5).")
                        report["errors"].append("WebhookFailing")
        except TelegramNetworkError as exc:
            # Temporary: the feed checks below still run, and the stored offset did not move, so the
            # updates are read again on the next run.
            log.warning("Could not read commands after %d tries (%s). The feed checks still run.",
                        READ_ATTEMPTS, type(exc).__name__)
            report["warnings"].append(type(exc).__name__)
        except TelegramError as exc:
            log.error("Could not read commands: %s", exc)
            report["errors"].append("TelegramError")

    run_titles = set()
    for url in list_feeds(conn, active_only=True):
        if not feed_is_due(conn, url):
            continue
        set_state(conn, fetch_key(url), str(clock()))
        report["items_sent"] += check_feed(
            conn, url,
            send=lambda text: send_text(token, owner, text, html_mode=True),
            send_photo=lambda photo, caption: send_picture(token, owner, photo, caption),
            problems=report["errors"],
            run_titles=run_titles,
        )
    return 1 if report["errors"] else 0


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
        run_titles = set()
        for url in list_feeds(conn, active_only=True):
            check_feed(conn, url, send=None, dry_run=True, run_titles=run_titles)
        return 0

    report = new_report()
    try:
        return run_check(conn, report)
    except Exception as exc:
        # Only the type of the error is kept: its message can contain addresses.
        report["errors"].append(type(exc).__name__)
        log.error("The check stopped early because of an unexpected %s.", type(exc).__name__)
        return 1
    finally:
        write_report(report)


if __name__ == "__main__":
    sys.exit(main())
