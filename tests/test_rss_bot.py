"""Offline tests: no network, no Telegram token. Run with: python -m unittest discover -s tests -v"""

import contextlib
import io
import json
import os
import shutil
import sqlite3
import struct
import sys
import tempfile
import types
import unittest
import zlib
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import feedparser  # noqa: E402
import requests  # noqa: E402

import rss_bot  # noqa: E402

FIXTURE = os.path.join(HERE, "fixtures", "comss_club_sample.xml")
FEED_URL = "https://www.comss.ru/club.php"
OTHER_URL = "https://example.org/other.xml"
TOKEN = "123456:TEST-VALUE"
OWNER = "424242"
STRANGER = "777"


def fixture_entries():
    with open(FIXTURE, "rb") as f:
        return feedparser.parse(f.read()).entries


def fake_feed(entries):
    return types.SimpleNamespace(entries=list(entries))


def new_db():
    return rss_bot.open_db(":memory:")


def identity_translate(text):
    return text, True


class FakeTelegram:
    """Stands in for the Telegram web API. Records every call and answers getUpdates from a list."""

    def __init__(self):
        self.updates = []
        self.calls = []
        self.failing = set()
        self.webhook_url = ""  # empty means no web address is set (getUpdates works)
        self.webhook_error = ""  # Telegram's last delivery error for the web address, empty when none
        self.faults = {}  # method -> list of faults for its next calls: "timeout", "network", "503", "401"
        self.uploads = []  # (method, files) for calls that upload a file, such as sendPhoto

    def __call__(self, url, json=None, timeout=None, data=None, files=None):
        method = url.rsplit("/", 1)[-1]
        payload = json if json is not None else (data or {})
        self.calls.append((method, payload))
        if files:
            self.uploads.append((method, files))
        resp = mock.Mock()
        queue = self.faults.get(method)
        if queue:
            fault = queue.pop(0)
            if fault == "timeout":
                raise requests.Timeout("read timed out")
            if fault == "network":
                raise requests.ConnectionError("connection reset")
            if fault == "503":
                resp.status_code = 503
                resp.json.side_effect = ValueError("not json")
                return resp
            if fault == "401":
                resp.status_code = 401
                resp.json.return_value = {"ok": False, "description": "Unauthorized"}
                return resp
        if method in self.failing:
            resp.status_code = 400
            resp.json.return_value = {"ok": False, "description": "test failure"}
        elif method == "getUpdates":
            resp.status_code = 200
            pending = [u for u in self.updates if u["update_id"] >= payload["offset"]]
            resp.json.return_value = {"ok": True, "result": pending}
        elif method == "getWebhookInfo":
            resp.status_code = 200
            info = {"url": self.webhook_url}
            if self.webhook_error:
                info["last_error_date"] = 1800000000
                info["last_error_message"] = self.webhook_error
            resp.json.return_value = {"ok": True, "result": info}
        else:
            resp.status_code = 200
            resp.json.return_value = {"ok": True, "result": {}}
        return resp

    def methods(self, name):
        return [payload for method, payload in self.calls if method == name]


def msg_update(update_id, text, chat=OWNER):
    return {"update_id": update_id,
            "message": {"message_id": update_id, "chat": {"id": int(chat)},
                        "from": {"id": int(chat)}, "text": text}}


def tap_update(update_id, data, chat=OWNER, message_id=50):
    return {"update_id": update_id,
            "callback_query": {"id": f"cb{update_id}", "from": {"id": int(chat)}, "data": data,
                               "message": {"message_id": message_id, "chat": {"id": int(chat)},
                                           "text": "menu"}}}


class CheckFeedTests(unittest.TestCase):
    def setUp(self):
        self.conn = new_db()
        rss_bot.add_feed(self.conn, FEED_URL)
        self.entries = fixture_entries()
        self.sent = []
        self.patches = [
            mock.patch.object(rss_bot, "SEND_PAUSE", 0),
            mock.patch.object(rss_bot, "translate_to_english", identity_translate),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.conn.close()

    def run_check(self, entries, dry_run=False):
        with mock.patch.object(rss_bot, "fetch_feed", return_value=fake_feed(entries)):
            return rss_bot.check_feed(self.conn, FEED_URL, self.sent.append, dry_run=dry_run)

    def test_fixture_parses_with_unique_keys_and_links(self):
        self.assertEqual(len(self.entries), 10)
        keys = [rss_bot.item_key(e) for e in self.entries]
        self.assertTrue(all(keys))
        self.assertEqual(len(set(keys)), len(keys))
        self.assertTrue(all(e.get("link", "").startswith("https://") for e in self.entries))

    def test_first_check_sends_newest_five_oldest_first(self):
        sent = self.run_check(self.entries)
        self.assertEqual(sent, 5)
        self.assertEqual(len(self.sent), 5)
        self.assertIn(self.entries[4].title, self.sent[0])
        self.assertIn(self.entries[0].title, self.sent[-1])

    def test_second_run_sends_nothing(self):
        self.run_check(self.entries)
        self.sent.clear()
        self.assertEqual(self.run_check(self.entries), 0)
        self.assertEqual(self.sent, [])

    def test_only_new_item_is_sent_later(self):
        self.run_check(self.entries)
        self.sent.clear()
        new_entry = {"id": "https://example.com/new-1", "title": "New Giveaway Tool",
                     "link": "https://example.com/new-1", "summary": "A new tool."}
        self.assertEqual(self.run_check([new_entry] + self.entries), 1)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("New Giveaway Tool", self.sent[0])
        self.assertIn("https://example.com/new-1", self.sent[0])
        self.assertEqual(self.run_check([new_entry] + self.entries), 0)

    def test_dry_run_sends_and_saves_nothing(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.run_check(self.entries, dry_run=True), 5)
        self.assertEqual(self.sent, [])
        self.assertIn(self.entries[0].title, out.getvalue())
        self.assertEqual(rss_bot.sent_keys(self.conn, FEED_URL), set())
        self.assertIsNone(rss_bot.feed_last_checked(self.conn, FEED_URL))
        # The real run afterwards still sends the same five items.
        self.assertEqual(self.run_check(self.entries), 5)

    def test_failed_send_is_retried_next_run(self):
        def flaky(text):
            if not self.sent:
                self.sent.append(None)
                raise rss_bot.TelegramError("test failure")
            self.sent.append(text)

        with mock.patch.object(rss_bot, "fetch_feed", return_value=fake_feed(self.entries)):
            first = rss_bot.check_feed(self.conn, FEED_URL, flaky)
        # 5 older items are marked silently on the first check, 4 of the 5 sends succeeded.
        self.assertEqual(first, 4)
        self.assertEqual(len(rss_bot.sent_keys(self.conn, FEED_URL)), 9)
        self.sent.clear()
        # The item that failed is still unsent and goes out on the next run.
        self.assertEqual(self.run_check(self.entries), 1)


class SentMemoryTests(unittest.TestCase):
    """An item that was delivered is never delivered again: across runs, cache restores and remove/re-add."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "bot_data.db")
        self.conn = rss_bot.open_db(self.path)
        self.addCleanup(lambda: self.conn.close())
        self.sent = []
        self.patches = [
            mock.patch.object(rss_bot, "SEND_PAUSE", 0),
            mock.patch.object(rss_bot, "translate_to_english", identity_translate),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def reopen(self):
        self.conn.close()
        self.conn = rss_bot.open_db(self.path)

    def check(self, entries):
        with mock.patch.object(rss_bot, "fetch_feed", return_value=fake_feed(entries)):
            return rss_bot.check_feed(self.conn, FEED_URL, self.sent.append)

    def add_through_menu(self, entries):
        with mock.patch.object(rss_bot, "fetch_feed", return_value=fake_feed(entries)):
            return rss_bot.add_step(self.conn, OWNER, FEED_URL)

    @staticmethod
    def new_entry(n):
        link = f"https://example.com/new-{n}"
        return {"id": link, "title": f"New item {n}", "link": link, "summary": "Fresh."}

    def test_item_sent_once_is_not_sent_again_after_a_restart(self):
        rss_bot.add_feed(self.conn, FEED_URL)
        entries = fixture_entries()
        self.assertEqual(self.check(entries), 5)
        self.reopen()
        self.sent.clear()
        self.assertEqual(self.check(entries), 0)
        self.assertEqual(self.sent, [])

    def test_sent_memory_survives_a_cache_restore(self):
        rss_bot.add_feed(self.conn, FEED_URL)
        entries = fixture_entries()
        self.assertEqual(self.check(entries), 5)
        # The next run starts from a copy of the saved file, as the Actions cache does.
        self.conn.close()
        restored_dir = os.path.join(self.tmp.name, "restored")
        os.makedirs(restored_dir)
        restored_path = os.path.join(restored_dir, "bot_data.db")
        shutil.copy(self.path, restored_path)
        self.conn = rss_bot.open_db(restored_path)
        self.sent.clear()
        self.assertEqual(self.check(entries), 0)
        self.assertEqual(self.sent, [])

    def test_only_a_genuinely_new_item_is_sent(self):
        rss_bot.add_feed(self.conn, FEED_URL)
        entries = fixture_entries()
        self.check(entries)
        self.reopen()
        self.sent.clear()
        self.assertEqual(self.check([self.new_entry(1)] + entries), 1)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("New item 1", self.sent[0])
        self.reopen()
        self.sent.clear()
        self.assertEqual(self.check([self.new_entry(1)] + entries), 0)
        self.assertEqual(self.sent, [])

    def test_remove_then_add_again_does_not_resend(self):
        entries = fixture_entries()
        reply = self.add_through_menu(entries)
        self.assertIn("Only items published from now on", reply.text)
        self.assertEqual(self.check(entries), 0)
        self.assertEqual(self.check([self.new_entry(1)] + entries), 1)
        self.sent.clear()
        before = rss_bot.sent_keys(self.conn, FEED_URL)
        self.assertTrue(rss_bot.remove_feed(self.conn, FEED_URL))
        self.assertEqual(rss_bot.sent_keys(self.conn, FEED_URL), before)
        self.add_through_menu(entries)
        self.assertEqual(self.check(entries), 0)
        self.assertEqual(self.sent, [])

    def test_brand_new_feed_sends_no_old_items(self):
        entries = fixture_entries()
        reply = self.add_through_menu(entries)
        self.assertIn("Saved", reply.text)
        self.reopen()
        self.assertEqual(self.check(entries), 0)
        self.assertEqual(self.sent, [])
        # Only an item published after the feed was added is sent.
        self.assertEqual(self.check([self.new_entry(2)] + entries), 1)
        self.assertIn("New item 2", self.sent[0])

    def test_unreadable_feed_is_not_saved_and_seeds_nothing(self):
        with mock.patch.object(rss_bot, "fetch_feed", return_value=None):
            reply = rss_bot.add_step(self.conn, OWNER, FEED_URL)
        self.assertNotIn("Saved", reply.text)
        self.assertNotIn(FEED_URL, rss_bot.list_feeds(self.conn))
        self.assertEqual(rss_bot.sent_keys(self.conn, FEED_URL), set())


class TitleDuplicateTests(unittest.TestCase):
    """The same news from two feeds, or twice in one run, is sent once. Titles are compared after normalizing."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "bot_data.db")
        self.conn = rss_bot.open_db(self.path)
        self.addCleanup(lambda: self.conn.close())
        self.feeds = {}
        self.sent = []
        self.patches = [
            mock.patch.object(rss_bot, "SEND_PAUSE", 0),
            mock.patch.object(rss_bot, "translate_to_english", identity_translate),
            mock.patch.object(rss_bot, "fetch_feed", side_effect=lambda url: self.feeds.get(url)),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        rss_bot.add_feed(self.conn, FEED_URL)
        rss_bot.add_feed(self.conn, OTHER_URL)

    def reopen(self):
        self.conn.close()
        self.conn = rss_bot.open_db(self.path)

    def put(self, url, entries):
        self.feeds[url] = fake_feed(entries)

    def check(self, url, run_titles=None, dry_run=False):
        return rss_bot.check_feed(self.conn, url, self.sent.append, dry_run=dry_run, run_titles=run_titles)

    @staticmethod
    def story(guid, title):
        return {"id": guid, "title": title, "link": guid, "summary": "Story text."}

    def test_same_title_from_two_feeds_is_sent_once(self):
        self.put(FEED_URL, [self.story("https://site-a.example/1", "Big News")])
        self.put(OTHER_URL, [self.story("https://site-b.example/9", "Big News")])
        self.assertEqual(self.check(FEED_URL), 1)
        self.assertEqual(self.check(OTHER_URL), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Big News", self.sent[0])
        # The copy from the second feed is marked as seen, so later runs do not look at it again.
        self.assertIn(rss_bot.item_key(self.story("https://site-b.example/9", "Big News")),
                      rss_bot.sent_keys(self.conn, OTHER_URL))
        self.assertEqual(self.check(OTHER_URL), 0)
        self.assertEqual(len(self.sent), 1)

    def test_same_title_in_one_run_is_sent_once(self):
        self.put(FEED_URL, [self.story("https://site-a.example/2", "Big News!"),
                            self.story("https://site-a.example/1", "big   news")])
        self.assertEqual(self.check(FEED_URL), 1)
        self.assertEqual(len(self.sent), 1)

    def test_same_title_in_one_run_is_sent_once_on_a_later_run(self):
        self.put(FEED_URL, [self.story("https://site-a.example/1", "Old News")])
        self.check(FEED_URL)
        self.sent.clear()
        self.put(FEED_URL, [self.story("https://site-a.example/3", "Fresh News"),
                            self.story("https://site-a.example/2", "Fresh News"),
                            self.story("https://site-a.example/1", "Old News")])
        self.assertEqual(self.check(FEED_URL), 1)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Fresh News", self.sent[0])

    def test_same_article_with_a_new_id_on_the_same_feed_is_not_sent_again(self):
        self.put(FEED_URL, [self.story("https://site-a.example/1", "Big News")])
        self.check(FEED_URL)
        self.sent.clear()
        self.put(FEED_URL, [self.story("https://site-a.example/77", "Big News")])
        self.assertEqual(self.check(FEED_URL), 0)
        self.assertEqual(self.sent, [])

    def test_different_titles_are_both_sent(self):
        self.put(FEED_URL, [self.story("https://site-a.example/1", "Big News")])
        self.put(OTHER_URL, [self.story("https://site-b.example/9", "Big News Two")])
        self.assertEqual(self.check(FEED_URL), 1)
        self.assertEqual(self.check(OTHER_URL), 1)
        self.assertEqual(len(self.sent), 2)

    def test_title_rule_survives_reopening_the_database(self):
        self.put(FEED_URL, [self.story("https://site-a.example/1", "Big News")])
        self.check(FEED_URL)
        self.reopen()
        self.put(OTHER_URL, [self.story("https://site-b.example/9", "Big   news!")])
        self.sent.clear()
        self.assertEqual(self.check(OTHER_URL), 0)
        self.assertEqual(self.sent, [])

    def test_title_rule_survives_a_cache_restore(self):
        self.put(FEED_URL, [self.story("https://site-a.example/1", "Big News")])
        self.check(FEED_URL)
        self.sent.clear()
        self.conn.close()
        restored_dir = os.path.join(self.tmp.name, "restored")
        os.makedirs(restored_dir)
        restored_path = os.path.join(restored_dir, "bot_data.db")
        shutil.copy(self.path, restored_path)
        self.conn = rss_bot.open_db(restored_path)
        self.put(OTHER_URL, [self.story("https://site-b.example/9", "Big News")])
        self.assertEqual(self.check(OTHER_URL), 0)
        self.assertEqual(self.sent, [])

    def test_failed_send_does_not_record_the_title(self):
        calls = []

        def fails_once(text):
            calls.append(text)
            if len(calls) == 1:
                raise rss_bot.TelegramError("test failure")

        self.put(FEED_URL, [self.story("https://site-a.example/1", "Big News")])
        self.assertEqual(rss_bot.check_feed(self.conn, FEED_URL, fails_once), 0)
        self.put(OTHER_URL, [self.story("https://site-b.example/9", "Big News")])
        self.assertEqual(self.check(OTHER_URL), 1)
        self.assertEqual(len(self.sent), 1)

    def test_title_check_uses_the_english_title_that_is_sent(self):
        translations = {"خبر مهم": "Big News"}

        def translate(text):
            return translations.get(text, text), True

        self.put(FEED_URL, [self.story("https://site-a.example/1", "خبر مهم")])
        self.put(OTHER_URL, [self.story("https://site-b.example/9", "Big News")])
        with mock.patch.object(rss_bot, "translate_to_english", translate):
            self.assertEqual(self.check(FEED_URL), 1)
            self.assertIn("Big News", self.sent[0])
            self.assertEqual(self.check(OTHER_URL), 0)
        self.assertEqual(len(self.sent), 1)

    def test_arabic_titles_match_with_and_without_vowel_marks(self):
        self.put(FEED_URL, [self.story("https://site-a.example/1", "خَبَر مهم؟")])
        self.put(OTHER_URL, [self.story("https://site-b.example/9", "خبر مهم")])
        self.assertEqual(self.check(FEED_URL), 1)
        self.assertEqual(self.check(OTHER_URL), 0)

    def test_normalize_title(self):
        n = rss_bot.normalize_title
        self.assertEqual(n("  Big   NEWS! "), "big news")
        self.assertEqual(n("Trump's deal - Reuters"), "trumps deal reuters")
        self.assertEqual(n("Trump’s deal"), n("Trumps deal"))
        self.assertEqual(n("Café 2026"), "café 2026")
        self.assertEqual(n("خبر مهم: الجمعة"), "خبر مهم الجمعة")
        self.assertEqual(n("!!! ..."), "")
        self.assertEqual(n(""), "")
        self.assertEqual(n(None), "")

    def test_symbols_that_change_meaning_are_kept(self):
        n = rss_bot.normalize_title
        self.assertEqual(n("C++ 12 released"), "c++ 12 released")
        self.assertEqual(n("C# 12 released"), "c# 12 released")
        self.assertNotEqual(n("C# 12 released"), n("C 12 released"))
        self.assertNotEqual(n("Stock up 5%"), n("Stock up 5"))
        self.assertNotEqual(n("$50 bill"), n("50 bill"))
        self.assertEqual(n("Covid-19 rises"), n("Covid 19 rises"))

    def test_emoji_and_decoration_are_ignored(self):
        n = rss_bot.normalize_title
        self.assertEqual(n("\U0001F525 Sale today"), n("Sale today"))
        self.assertEqual(n("\U0001F525"), "")
        self.assertEqual(n("• ★ ▶"), "")

    def test_arabic_tatweel_is_ignored(self):
        n = rss_bot.normalize_title
        self.assertEqual(n("مـرحبا بالعالم"), n("مرحبا بالعالم"))

    def test_symbol_titles_from_two_feeds_are_both_sent(self):
        feeds = {}
        sent = []
        conn = rss_bot.open_db(":memory:")
        rss_bot.add_feed(conn, FEED_URL)
        rss_bot.add_feed(conn, OTHER_URL)
        with mock.patch.object(rss_bot, "SEND_PAUSE", 0), \
                mock.patch.object(rss_bot, "translate_to_english", identity_translate), \
                mock.patch.object(rss_bot, "fetch_feed", side_effect=lambda url: feeds.get(url)):
            feeds[FEED_URL] = fake_feed([{"id": "https://a.example/1", "title": "C++ 12 released",
                                          "link": "https://a.example/1", "summary": "x"}])
            feeds[OTHER_URL] = fake_feed([{"id": "https://b.example/1", "title": "C 12 released",
                                           "link": "https://b.example/1", "summary": "y"}])
            run_titles = set()
            self.assertEqual(rss_bot.check_feed(conn, FEED_URL, sent.append, run_titles=run_titles), 1)
            self.assertEqual(rss_bot.check_feed(conn, OTHER_URL, sent.append, run_titles=run_titles), 1)
        self.assertEqual(len(sent), 2)
        conn.close()

    def test_dry_run_shows_a_duplicate_once_and_saves_nothing(self):
        self.put(FEED_URL, [self.story("https://site-a.example/1", "Big News")])
        self.put(OTHER_URL, [self.story("https://site-b.example/9", "Big News")])
        run_titles = set()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.check(FEED_URL, run_titles=run_titles, dry_run=True), 1)
            self.assertEqual(self.check(OTHER_URL, run_titles=run_titles, dry_run=True), 0)
        self.assertEqual(out.getvalue().count("Big News"), 1)
        self.assertIn("Skipped", out.getvalue())
        self.assertEqual(self.sent, [])
        self.assertFalse(rss_bot.title_was_sent(self.conn, "big news"))
        self.assertEqual(rss_bot.sent_keys(self.conn, FEED_URL), set())

    def test_old_database_gets_the_title_table_and_keeps_its_items(self):
        old_path = os.path.join(self.tmp.name, "old.db")
        old = sqlite3.connect(old_path)
        old.executescript(
            """
            CREATE TABLE feeds (url TEXT PRIMARY KEY, added_at TEXT NOT NULL, last_checked TEXT,
                name TEXT, paused INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE sent_items (feed_url TEXT NOT NULL, item_key TEXT NOT NULL,
                sent_at TEXT NOT NULL, PRIMARY KEY (feed_url, item_key));
            CREATE TABLE state (name TEXT PRIMARY KEY, value TEXT);
            INSERT INTO sent_items VALUES ('https://example.com/a.xml', 'abc', '2026-01-01 00:00:00');
            """
        )
        old.commit()
        old.close()
        conn = rss_bot.open_db(old_path)
        self.assertFalse(rss_bot.title_was_sent(conn, "big news"))
        rss_bot.mark_title_sent(conn, "big news")
        self.assertTrue(rss_bot.title_was_sent(conn, "big news"))
        self.assertEqual(rss_bot.sent_keys(conn, "https://example.com/a.xml"), {"abc"})
        conn.close()


class MessageTests(unittest.TestCase):
    def test_text_helpers(self):
        self.assertEqual(rss_bot.clean_text("<p>Fish &amp; chips</p>\n  more"), "Fish & chips more")
        short = rss_bot.shorten("word " * 100, 30)
        self.assertTrue(short.endswith("..."))
        self.assertLessEqual(len(short), 33)
        self.assertEqual(rss_bot.shorten("short", 30), "short")

    def test_message_escapes_html_and_keeps_link(self):
        msg = rss_bot.format_message("Tom & <Jerry>", "Desc", "https://example.com/a?x=1&y=2", True)
        self.assertIn("<b>Tom &amp; &lt;Jerry&gt;</b>", msg)
        self.assertIn("https://example.com/a?x=1&amp;y=2", msg)
        self.assertNotIn("Translation not available", msg)

    def test_untranslated_item_says_so(self):
        msg = rss_bot.format_message("Title", "", "https://example.com", False)
        self.assertIn("Translation not available", msg)

    def test_translation_failure_keeps_original_text(self):
        def broken(text):
            raise RuntimeError("down")

        with mock.patch.object(rss_bot, "TRANSLATORS", (broken,)):
            self.assertEqual(rss_bot.translate_to_english("مرحبا"), ("مرحبا", False))
        with mock.patch.object(rss_bot, "TRANSLATORS", (lambda t: "Hello", broken)):
            self.assertEqual(rss_bot.translate_to_english("مرحبا"), ("Hello", True))

    def test_item_key_falls_back_to_link_then_empty(self):
        self.assertEqual(rss_bot.item_key({"id": "a", "link": "b"}), rss_bot.item_key({"id": "a"}))
        self.assertEqual(rss_bot.item_key({}), "")


class RobotsTests(unittest.TestCase):
    def test_disallow_all_blocks(self):
        self.assertFalse(rss_bot._allowed_by_robots_text("User-agent: *\nDisallow: /\n", FEED_URL))

    def test_listed_paths_only_are_blocked(self):
        text = "User-agent: *\nDisallow: /cgi-bin\nDisallow: /search\n"
        self.assertTrue(rss_bot._allowed_by_robots_text(text, FEED_URL))
        self.assertFalse(rss_bot._allowed_by_robots_text(text, "https://www.comss.ru/search?q=x"))

    def test_bot_specific_rule(self):
        text = "User-agent: rss-telegram-bot\nDisallow: /club.php\n"
        self.assertFalse(rss_bot._allowed_by_robots_text(text, FEED_URL))

    def test_blocked_feed_is_never_downloaded(self):
        with mock.patch.object(rss_bot, "robots_allows", return_value=False), \
                mock.patch.object(rss_bot.requests, "get") as get:
            self.assertIsNone(rss_bot.fetch_feed(FEED_URL))
            get.assert_not_called()


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.conn = new_db()

    def tearDown(self):
        self.conn.close()

    def test_add_list_remove_flow(self):
        with mock.patch.object(rss_bot, "fetch_feed", return_value=fake_feed(fixture_entries())):
            self.assertIn("Saved", rss_bot.handle_command(self.conn, f"/add {FEED_URL}"))
            self.assertIn("already saved", rss_bot.handle_command(self.conn, f"/add {FEED_URL}"))
        self.assertIn(FEED_URL, rss_bot.handle_command(self.conn, "/list"))
        self.assertIn("Removed", rss_bot.handle_command(self.conn, f"/remove {FEED_URL}"))
        self.assertIn("not in the list", rss_bot.handle_command(self.conn, f"/remove {FEED_URL}"))
        self.assertIn("No feeds", rss_bot.handle_command(self.conn, "/list"))

    def test_add_rejects_bad_input_and_unreadable_feed(self):
        self.assertIn("does not look like a web link", rss_bot.handle_command(self.conn, "/add ftp://x.y/rss"))
        self.assertIn("Please send the link", rss_bot.handle_command(self.conn, "/add"))
        with mock.patch.object(rss_bot, "fetch_feed", return_value=None):
            reply = rss_bot.handle_command(self.conn, "/add https://example.com/none.xml")
        self.assertIn("did not save it", reply)
        self.assertEqual(rss_bot.list_feeds(self.conn), [])

    def test_unknown_command_and_help(self):
        self.assertIn("/add", rss_bot.handle_command(self.conn, "/help"))
        self.assertIn("do not know", rss_bot.handle_command(self.conn, "/nonsense"))


class TelegramTests(unittest.TestCase):
    def test_error_text_never_contains_token(self):
        token = "123456:SECRET-TEST-VALUE"
        err = requests.ConnectionError(f"https://api.telegram.org/bot{token}/sendMessage failed")
        with mock.patch.object(rss_bot.requests, "post", side_effect=err):
            with self.assertRaises(rss_bot.TelegramError) as ctx:
                rss_bot.telegram_call(token, "sendMessage", {})
        self.assertNotIn("SECRET-TEST-VALUE", str(ctx.exception))

    def test_send_payload_shape(self):
        fake = mock.Mock(status_code=200)
        fake.json.return_value = {"ok": True, "result": {}}
        with mock.patch.object(rss_bot.requests, "post", return_value=fake) as post:
            rss_bot.send_text("123456:TEST", "42", "<b>hi</b>", html_mode=True)
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["chat_id"], "42")
        self.assertEqual(payload["parse_mode"], "HTML")
        self.assertTrue(payload["link_preview_options"]["is_disabled"])

    def test_main_without_settings_exits_cleanly(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(rss_bot, "DB_PATH", ":memory:"), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(rss_bot.main([]), 2)
        self.assertIn("TELEGRAM_BOT_TOKEN", err.getvalue())


class BotTestCase(unittest.TestCase):
    """Base for the menu tests: a fake Telegram, a fake clock and a fake feed reader."""

    def setUp(self):
        self.conn = new_db()
        self.tg = FakeTelegram()
        self.now = 1000.0
        self.fetched = []
        self.good_entries = fixture_entries()
        self.patches = [
            mock.patch.object(rss_bot.requests, "post", side_effect=self.tg),
            mock.patch.object(rss_bot, "SEND_PAUSE", 0),
            mock.patch.object(rss_bot, "translate_to_english", identity_translate),
            mock.patch.object(rss_bot, "clock", side_effect=lambda: self.now),
            mock.patch.object(rss_bot, "fetch_feed", side_effect=self.fake_fetch),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.conn.close)

    def fake_fetch(self, url):
        self.fetched.append(url)
        return fake_feed(self.good_entries) if url == FEED_URL else None

    def run_updates(self, *updates):
        self.tg.updates.extend(updates)
        rss_bot.process_updates(self.conn, TOKEN, OWNER)

    def shown(self):
        return [p.get("text", "") for m, p in self.tg.calls if m in ("sendMessage", "editMessageText")]

    def buttons(self, reply_markup):
        return [b for row in (reply_markup or {}).get("inline_keyboard", []) for b in row]


class MenuFlowTests(BotTestCase):
    def test_menu_command_shows_buttons(self):
        self.run_updates(msg_update(1, "/menu"))
        markup = self.tg.methods("sendMessage")[-1]["reply_markup"]
        data = sorted(b["callback_data"] for b in self.buttons(markup))
        self.assertEqual(data, sorted(["add", "edit", "del", "subs", "help"]))

    def test_add_button_saves_after_a_good_link(self):
        self.run_updates(tap_update(1, "add"), msg_update(2, FEED_URL))
        self.assertEqual(rss_bot.list_feeds(self.conn), [FEED_URL])
        self.assertIn("Send me the RSS", self.tg.methods("editMessageText")[0]["text"])
        self.assertIn("Saved", self.shown()[-1])
        self.assertEqual(self.tg.methods("answerCallbackQuery")[0]["callback_query_id"], "cb1")

    def test_invalid_link_keeps_the_step_open(self):
        self.run_updates(tap_update(1, "add"), msg_update(2, "not a link"))
        flow, expired = rss_bot.load_flow(self.conn, OWNER)
        self.assertEqual(flow["step"], "await_link")
        self.assertFalse(expired)
        self.assertIn("does not look like a web link", self.shown()[-1])
        self.run_updates(msg_update(3, FEED_URL))
        self.assertEqual(rss_bot.list_feeds(self.conn), [FEED_URL])

    def test_unreadable_feed_is_not_saved(self):
        self.run_updates(tap_update(1, "add"), msg_update(2, OTHER_URL))
        self.assertEqual(rss_bot.list_feeds(self.conn), [])
        self.assertEqual(self.fetched, [OTHER_URL])
        self.assertIn("did not save it", self.shown()[-1])

    def test_add_command_with_link_saves_directly(self):
        self.run_updates(msg_update(1, f"/add {FEED_URL}"))
        self.assertEqual(rss_bot.list_feeds(self.conn), [FEED_URL])

    def test_edit_rename(self):
        rss_bot.add_feed(self.conn, FEED_URL)
        token = rss_bot.feed_token(FEED_URL)
        self.run_updates(tap_update(1, "edit"), tap_update(2, f"e:{token}"),
                         tap_update(3, f"en:{token}"), msg_update(4, "  My   Club  "))
        self.assertEqual(rss_bot.feed_details(self.conn), [(FEED_URL, "My Club", False)])
        self.assertIn("Name saved", self.shown()[-1])

    def test_rename_rejects_a_name_that_is_too_long(self):
        rss_bot.add_feed(self.conn, FEED_URL)
        token = rss_bot.feed_token(FEED_URL)
        self.run_updates(tap_update(1, f"en:{token}"), msg_update(2, "x" * (rss_bot.NAME_LIMIT + 1)))
        self.assertEqual(rss_bot.feed_details(self.conn), [(FEED_URL, None, False)])
        self.assertIn(str(rss_bot.NAME_LIMIT), self.shown()[-1])
        self.assertIsNotNone(rss_bot.load_flow(self.conn, OWNER)[0])

    def test_pause_and_resume(self):
        rss_bot.add_feed(self.conn, FEED_URL)
        rss_bot.mark_checked(self.conn, FEED_URL)
        token = rss_bot.feed_token(FEED_URL)
        self.run_updates(tap_update(1, f"ep:{token}"))
        self.assertEqual(rss_bot.feed_details(self.conn), [(FEED_URL, None, True)])
        self.assertEqual(rss_bot.list_feeds(self.conn, active_only=True), [])
        self.assertIn("Paused.", self.shown()[-1])
        self.run_updates(tap_update(2, f"ep:{token}"))
        self.assertEqual(rss_bot.feed_details(self.conn), [(FEED_URL, None, False)])
        self.assertEqual(rss_bot.list_feeds(self.conn, active_only=True), [FEED_URL])
        # Resuming starts the gentle first check again.
        self.assertIsNone(rss_bot.feed_last_checked(self.conn, FEED_URL))

    def test_delete_asks_first_and_deletes_on_yes(self):
        rss_bot.add_feed(self.conn, FEED_URL)
        rss_bot.mark_sent(self.conn, FEED_URL, "k1")
        token = rss_bot.feed_token(FEED_URL)
        self.run_updates(tap_update(1, f"d:{token}"))
        self.assertEqual(rss_bot.list_feeds(self.conn), [FEED_URL])
        confirm = [b["callback_data"] for b in self.buttons(self.tg.methods("editMessageText")[-1]["reply_markup"])]
        self.assertIn(f"dy:{token}", confirm)
        self.run_updates(tap_update(2, f"dy:{token}"))
        self.assertEqual(rss_bot.list_feeds(self.conn), [])
        # Deleting a feed keeps the record of what was already sent.
        self.assertEqual(rss_bot.sent_keys(self.conn, FEED_URL), {"k1"})

    def test_delete_cancel_keeps_the_feed(self):
        rss_bot.add_feed(self.conn, FEED_URL)
        token = rss_bot.feed_token(FEED_URL)
        self.run_updates(tap_update(1, f"d:{token}"), tap_update(2, "cancel"))
        self.assertEqual(rss_bot.list_feeds(self.conn), [FEED_URL])
        self.assertIsNone(rss_bot.load_flow(self.conn, OWNER)[0])

    def test_cancel_command_ends_the_step(self):
        self.run_updates(tap_update(1, "add"), msg_update(2, "/cancel"))
        self.assertIsNone(rss_bot.load_flow(self.conn, OWNER)[0])
        before = len(self.shown())
        self.run_updates(msg_update(3, "hello"))
        self.assertEqual(len(self.shown()), before)
        self.assertEqual(rss_bot.list_feeds(self.conn), [])

    def test_expired_step_is_dropped(self):
        self.run_updates(tap_update(1, "add"))
        self.now = 1000.0 + rss_bot.FLOW_TTL + 1
        self.run_updates(msg_update(2, FEED_URL))
        self.assertEqual(rss_bot.list_feeds(self.conn), [])
        self.assertIn("expired", self.shown()[-1])
        self.assertIsNone(rss_bot.get_state(self.conn, rss_bot.flow_key(OWNER)))

    def test_step_still_open_inside_the_time_limit(self):
        self.run_updates(tap_update(1, "add"))
        self.now = 1000.0 + rss_bot.FLOW_TTL - 1
        self.run_updates(msg_update(2, FEED_URL))
        self.assertEqual(rss_bot.list_feeds(self.conn), [FEED_URL])

    def test_owner_only_for_messages_and_taps(self):
        self.run_updates(msg_update(1, "/menu", chat=STRANGER), tap_update(2, "add", chat=STRANGER),
                         msg_update(3, "/list", chat=STRANGER))
        self.assertEqual([m for m, _ in self.tg.calls if m != "getUpdates"], [])
        self.assertIsNone(rss_bot.load_flow(self.conn, STRANGER)[0])

    def test_a_stranger_cannot_answer_the_owners_step(self):
        self.run_updates(tap_update(1, "add"), msg_update(2, FEED_URL, chat=STRANGER))
        self.assertEqual(rss_bot.list_feeds(self.conn), [])
        self.assertIsNotNone(rss_bot.load_flow(self.conn, OWNER)[0])

    def test_every_owner_tap_is_answered(self):
        self.run_updates(tap_update(1, "menu"), tap_update(2, "help"), tap_update(3, "subs"))
        answered = [p["callback_query_id"] for p in self.tg.methods("answerCallbackQuery")]
        self.assertEqual(answered, ["cb1", "cb2", "cb3"])

    def test_failed_answer_does_not_block_the_action(self):
        self.tg.failing.add("answerCallbackQuery")
        self.run_updates(tap_update(1, "add"), msg_update(2, FEED_URL))
        self.assertEqual(rss_bot.list_feeds(self.conn), [FEED_URL])

    def test_offset_is_stored_and_nothing_is_handled_twice(self):
        self.tg.updates = [msg_update(1, "/menu"), msg_update(2, "/help")]
        rss_bot.process_updates(self.conn, TOKEN, OWNER)
        self.assertEqual(rss_bot.get_state(self.conn, "update_offset"), "3")
        self.assertEqual(len(self.tg.methods("sendMessage")), 2)
        # The fake Telegram honours the offset, so the same two updates are not returned again.
        rss_bot.process_updates(self.conn, TOKEN, OWNER)
        self.assertEqual(len(self.tg.methods("sendMessage")), 2)
        self.tg.updates.append(msg_update(3, "/help"))
        rss_bot.process_updates(self.conn, TOKEN, OWNER)
        self.assertEqual(len(self.tg.methods("sendMessage")), 3)
        self.assertEqual([p["offset"] for p in self.tg.methods("getUpdates")], [0, 3, 3])
        self.assertEqual(rss_bot.get_state(self.conn, "update_offset"), "4")

    def test_command_list_is_sent_once(self):
        rss_bot.sync_bot_commands(self.conn, TOKEN)
        rss_bot.sync_bot_commands(self.conn, TOKEN)
        calls = self.tg.methods("setMyCommands")
        self.assertEqual(len(calls), 1)
        names = [c["command"] for c in calls[0]["commands"]]
        for name in ("menu", "add", "edit", "delete", "list", "remove", "cancel", "help"):
            self.assertIn(name, names)

    def test_button_data_fits_telegram_limit(self):
        long_url = "https://example.com/" + "a" * 400 + ".xml"
        rss_bot.add_feed(self.conn, long_url)
        token = rss_bot.feed_token(long_url)
        replies = [rss_bot.callback_reply(self.conn, OWNER, data)
                   for data in ("e", "d", "subs", f"e:{token}", f"d:{token}")]
        counted = 0
        for reply in replies:
            for b in self.buttons(reply.markup):
                counted += 1
                self.assertLessEqual(len(b["callback_data"].encode("utf-8")), 64)
        self.assertGreater(counted, 0)

    def test_failed_edit_falls_back_to_a_new_message(self):
        self.tg.failing.add("editMessageText")
        self.run_updates(tap_update(1, "menu"))
        self.assertIn("DealPulse Feed menu", self.tg.methods("sendMessage")[-1]["text"])

    def test_subscriptions_escape_names(self):
        rss_bot.add_feed(self.conn, FEED_URL)
        rss_bot.set_feed_name(self.conn, FEED_URL, "<i>Club</i> & more")
        reply = rss_bot.callback_reply(self.conn, OWNER, "subs")
        self.assertTrue(reply.html)
        self.assertIn("&lt;i&gt;Club&lt;/i&gt; &amp; more", reply.text)
        self.assertNotIn("<i>Club</i>", reply.text)

    def test_help_button_is_escaped_and_mentions_the_schedule(self):
        self.run_updates(tap_update(1, "help"))
        sent = self.tg.methods("editMessageText")[-1]
        self.assertEqual(sent["parse_mode"], "HTML")
        self.assertIn("every 10 minutes", sent["text"])
        self.assertIn("up to about 10 minutes", sent["text"])
        self.assertNotIn("<link>", sent["text"])

    def test_plain_text_outside_a_step_is_ignored(self):
        self.run_updates(msg_update(1, "hello there"))
        self.assertEqual(self.shown(), [])


class MigrationAndRunTests(BotTestCase):
    def test_old_database_is_migrated_and_keeps_its_feeds(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "old.db")
            old = sqlite3.connect(path)
            old.executescript(
                """
                CREATE TABLE feeds (url TEXT PRIMARY KEY, added_at TEXT NOT NULL, last_checked TEXT);
                CREATE TABLE sent_items (feed_url TEXT NOT NULL, item_key TEXT NOT NULL,
                    sent_at TEXT NOT NULL, PRIMARY KEY (feed_url, item_key));
                CREATE TABLE state (name TEXT PRIMARY KEY, value TEXT);
                INSERT INTO feeds VALUES ('https://example.com/a.xml', '2026-01-01 00:00:00', '2026-01-02 00:00:00');
                """
            )
            old.commit()
            old.close()
            conn = rss_bot.open_db(path)
            self.assertEqual(rss_bot.feed_details(conn), [("https://example.com/a.xml", None, False)])
            self.assertEqual(rss_bot.feed_last_checked(conn, "https://example.com/a.xml"), "2026-01-02 00:00:00")
            conn.close()
            conn = rss_bot.open_db(path)  # a second open changes nothing
            self.assertEqual(rss_bot.feed_details(conn), [("https://example.com/a.xml", None, False)])
            conn.close()

    def test_main_syncs_commands_and_checks_only_active_feeds(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "bot.db")
            setup = rss_bot.open_db(path)
            rss_bot.add_feed(setup, FEED_URL)
            rss_bot.add_feed(setup, OTHER_URL)
            rss_bot.set_feed_paused(setup, OTHER_URL, True)
            setup.close()
            env = {"TELEGRAM_BOT_TOKEN": TOKEN, "OWNER_CHAT_ID": OWNER}
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(rss_bot, "DB_PATH", path), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(rss_bot.main([]), 0)
        self.assertEqual(self.fetched, [FEED_URL])
        self.assertEqual(len(self.tg.methods("setMyCommands")), 1)
        self.assertEqual(len(self.tg.methods("sendMessage")), 5)


class ReadRetryTests(BotTestCase):
    """A temporary Telegram read failure is retried, then reported as a warning; a real failure stays a failure."""

    def setUp(self):
        super().setUp()
        rss_bot.add_feed(self.conn, FEED_URL)
        pause = mock.patch.object(rss_bot, "READ_PAUSE", 0)
        pause.start()
        self.addCleanup(pause.stop)

    def run_check_with(self, raw=None):
        report = rss_bot.new_report()
        env = {"TELEGRAM_BOT_TOKEN": TOKEN, "OWNER_CHAT_ID": OWNER}
        with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stderr(io.StringIO()):
            code = rss_bot.run_check(self.conn, report)
        return code, report

    def test_read_that_fails_twice_then_succeeds(self):
        self.tg.faults["getUpdates"] = ["network", "timeout"]
        self.tg.updates = [msg_update(1, "/help")]
        code, report = self.run_check_with()
        self.assertEqual(code, 0)
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["warnings"], [])
        self.assertEqual(len(self.tg.methods("getUpdates")), 3)
        self.assertEqual(report["commands_handled"], 1)
        self.assertEqual(rss_bot.get_state(self.conn, "update_offset"), "2")

    def test_busy_telegram_503_is_tried_again(self):
        self.tg.faults["getUpdates"] = ["503"]
        self.tg.updates = [msg_update(1, "/help")]
        code, report = self.run_check_with()
        self.assertEqual((code, report["errors"], report["warnings"]), (0, [], []))
        self.assertEqual(len(self.tg.methods("getUpdates")), 2)
        self.assertEqual(report["commands_handled"], 1)

    def test_pause_is_taken_between_tries(self):
        self.tg.faults["getUpdates"] = ["network", "network"]
        with mock.patch.object(rss_bot, "READ_PAUSE", 3), mock.patch.object(rss_bot.time, "sleep") as sleep:
            code, report = self.run_check_with()
        self.assertEqual(code, 0)
        pauses = [c.args[0] for c in sleep.call_args_list if c.args[0] == 3]
        self.assertEqual(pauses, [3, 3])  # two pauses for three tries

    def test_read_that_always_fails_is_a_warning_and_exit_0(self):
        self.tg.faults["getUpdates"] = ["network"] * rss_bot.READ_ATTEMPTS
        self.tg.updates = [msg_update(1, "/help")]
        code, report = self.run_check_with()
        self.assertEqual(code, 0)
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["warnings"], ["TelegramNetworkError"])
        self.assertEqual(len(self.tg.methods("getUpdates")), rss_bot.READ_ATTEMPTS)
        # The feed checks still ran.
        self.assertEqual(self.fetched, [FEED_URL])
        self.assertEqual(report["items_sent"], 5)

    def test_failed_read_does_not_move_the_offset(self):
        rss_bot.set_state(self.conn, "update_offset", "5")
        self.tg.faults["getUpdates"] = ["timeout"] * rss_bot.READ_ATTEMPTS
        self.tg.updates = [msg_update(5, "/help")]
        code, report = self.run_check_with()
        self.assertEqual(code, 0)
        self.assertEqual(rss_bot.get_state(self.conn, "update_offset"), "5")
        # The next run reads from the same place and handles the update.
        code, report = self.run_check_with()
        self.assertEqual(code, 0)
        self.assertEqual(self.tg.methods("getUpdates")[-1]["offset"], 5)
        self.assertEqual(rss_bot.get_state(self.conn, "update_offset"), "6")
        self.assertEqual(report["commands_handled"], 1)

    def test_failed_web_address_check_is_retried_then_warned(self):
        self.tg.faults["getWebhookInfo"] = ["network", "network"]
        self.tg.updates = [msg_update(1, "/help")]
        code, report = self.run_check_with()
        self.assertEqual((code, report["errors"]), (0, []))
        self.assertEqual(report["commands_handled"], 1)  # the third try worked, so updates were read

        self.tg.faults["getWebhookInfo"] = ["network"] * rss_bot.READ_ATTEMPTS
        self.now += 10 * 60  # a new run, so the feed is due again
        fetched_before = len(self.fetched)
        updates_before = len(self.tg.methods("getUpdates"))
        code, report = self.run_check_with()
        self.assertEqual(code, 0)
        self.assertEqual(report["warnings"], ["TelegramNetworkError"])
        self.assertEqual(len(self.tg.methods("getUpdates")), updates_before)  # no update read without the check
        self.assertEqual(len(self.fetched), fetched_before + 1)  # the feed was still checked

    def test_refused_token_is_still_a_failure_and_is_not_retried(self):
        self.tg.faults["getUpdates"] = ["401"]
        self.tg.updates = [msg_update(1, "/help")]
        code, report = self.run_check_with()
        self.assertEqual(code, 1)
        self.assertEqual(report["errors"], ["TelegramError"])
        self.assertEqual(report["warnings"], [])
        self.assertEqual(len(self.tg.methods("getUpdates")), 1)
        self.assertIsNone(rss_bot.get_state(self.conn, "update_offset"))

    def test_warning_run_writes_report_without_token_or_address(self):
        self.tg.faults["getUpdates"] = ["network"] * rss_bot.READ_ATTEMPTS
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "report.json")
            env = {"TELEGRAM_BOT_TOKEN": TOKEN, "OWNER_CHAT_ID": OWNER}
            db = os.path.join(folder, "bot.db")
            setup = rss_bot.open_db(db)
            rss_bot.add_feed(setup, FEED_URL)
            setup.close()
            with mock.patch.dict(os.environ, dict(env, RSS_BOT_REPORT=path), clear=True), \
                    mock.patch.object(rss_bot, "DB_PATH", db), \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(rss_bot.main([]), 0)
            with open(path, encoding="utf-8") as f:
                text = f.read()
            self.assertEqual(json.loads(text)["warnings"], ["TelegramNetworkError"])
            self.assertNotIn(TOKEN, text)
            self.assertNotIn("api.telegram.org", text)
            self.assertNotIn(TOKEN, err.getvalue())
            self.assertNotIn("api.telegram.org", err.getvalue())


class ReliabilityTests(BotTestCase):
    def test_update_is_kept_until_its_reply_is_sent(self):
        self.tg.failing.add("sendMessage")
        self.run_updates(msg_update(1, "/help"))
        self.assertIsNone(rss_bot.get_state(self.conn, "update_offset"))
        self.tg.failing.clear()
        report = rss_bot.new_report()
        rss_bot.process_updates(self.conn, TOKEN, OWNER, report)
        self.assertEqual(rss_bot.get_state(self.conn, "update_offset"), "2")
        self.assertEqual(report["commands_handled"], 1)
        self.assertEqual(report["errors"], [])

    def test_bad_update_is_dropped_after_repeated_failures_and_does_not_block_others(self):
        self.tg.failing.add("sendMessage")
        self.tg.updates = [msg_update(1, "/help"), msg_update(2, "/menu")]
        for _ in range(rss_bot.MAX_UPDATE_ATTEMPTS):
            rss_bot.process_updates(self.conn, TOKEN, OWNER)
        # Update 1 was dropped on its last attempt, so the offset moved on to update 2.
        self.assertEqual(rss_bot.get_state(self.conn, "update_offset"), "2")
        self.tg.failing.clear()
        report = rss_bot.new_report()
        rss_bot.process_updates(self.conn, TOKEN, OWNER, report)
        self.assertEqual(rss_bot.get_state(self.conn, "update_offset"), "3")
        self.assertEqual(report["commands_handled"], 1)

    def test_failed_update_keeps_the_rest_of_the_batch_for_next_run(self):
        self.tg.failing.add("sendMessage")
        self.tg.updates = [msg_update(1, "/help"), msg_update(2, "/help")]
        report = rss_bot.new_report()
        rss_bot.process_updates(self.conn, TOKEN, OWNER, report)
        self.assertIsNone(rss_bot.get_state(self.conn, "update_offset"))
        self.assertEqual(len(self.tg.methods("sendMessage")), 1)  # update 2 was not tried in this run
        self.assertEqual(report["errors"], ["TelegramError"])

    def test_feed_is_fetched_at_most_every_eight_minutes(self):
        self.assertTrue(rss_bot.feed_is_due(self.conn, FEED_URL))
        rss_bot.set_state(self.conn, rss_bot.fetch_key(FEED_URL), str(self.now))
        self.now += 5 * 60
        self.assertFalse(rss_bot.feed_is_due(self.conn, FEED_URL))
        self.now += 5 * 60
        self.assertTrue(rss_bot.feed_is_due(self.conn, FEED_URL))

    def run_main(self, path, env):
        """Run the normal check once against one saved database that lasts for the whole test."""
        if not hasattr(self, "db_path"):
            folder = tempfile.mkdtemp()
            self.addCleanup(lambda: __import__("shutil").rmtree(folder, ignore_errors=True))
            self.db_path = os.path.join(folder, "bot.db")
            setup = rss_bot.open_db(self.db_path)
            rss_bot.add_feed(setup, FEED_URL)
            setup.close()
        full_env = dict(env, RSS_BOT_REPORT=path)
        with mock.patch.dict(os.environ, full_env, clear=True), \
                mock.patch.object(rss_bot, "DB_PATH", self.db_path), \
                contextlib.redirect_stderr(io.StringIO()):
            return rss_bot.main([])

    def test_report_counts_sent_items_and_is_written_without_secrets(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "report.json")
            env = {"TELEGRAM_BOT_TOKEN": TOKEN, "OWNER_CHAT_ID": OWNER}
            self.assertEqual(self.run_main(path, env), 0)
            with open(path, encoding="utf-8") as f:
                report = json.load(f)
            self.assertEqual(report, {"items_sent": 5, "commands_handled": 0, "errors": [], "warnings": []})
            with open(path, encoding="utf-8") as f:
                self.assertNotIn(TOKEN, f.read())

    def test_second_run_within_the_window_does_not_fetch_the_feed(self):
        env = {"TELEGRAM_BOT_TOKEN": TOKEN, "OWNER_CHAT_ID": OWNER}
        path = os.path.join(tempfile.mkdtemp(), "report.json")
        self.assertEqual(self.run_main(path, env), 0)
        self.assertEqual(self.fetched, [FEED_URL])
        self.now += 5 * 60
        self.assertEqual(self.run_main(path, env), 0)
        self.assertEqual(self.fetched, [FEED_URL])  # too soon: skipped
        self.now += 5 * 60
        self.assertEqual(self.run_main(path, env), 0)
        self.assertEqual(self.fetched, [FEED_URL, FEED_URL])

    def test_missing_settings_are_reported(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "report.json")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(self.run_main(path, {}), 2)
            with open(path, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["errors"], ["MissingSettings"])

    def test_unexpected_crash_is_reported_by_type_only(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "report.json")
            env = {"TELEGRAM_BOT_TOKEN": TOKEN, "OWNER_CHAT_ID": OWNER}
            with mock.patch.object(rss_bot, "process_updates", side_effect=ValueError("secret-detail")):
                self.assertEqual(self.run_main(path, env), 1)
            with open(path, encoding="utf-8") as f:
                report = json.load(f)
            self.assertIn("ValueError", report["errors"])
            self.assertNotIn("secret-detail", json.dumps(report))


class DispatchTests(BotTestCase):
    """Instant runs: the Worker passes one update in RSS_BOT_UPDATE. Also the webhook skip and the owner check."""

    def run_check_with(self, raw):
        """Run the normal check with the given RSS_BOT_UPDATE text (None means the variable is not set)."""
        report = rss_bot.new_report()
        env = {"TELEGRAM_BOT_TOKEN": TOKEN, "OWNER_CHAT_ID": OWNER}
        if raw is not None:
            env[rss_bot.UPDATE_ENV] = raw
        with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stderr(io.StringIO()):
            code = rss_bot.run_check(self.conn, report)
        return code, report

    # dispatch input parsing

    def test_empty_input_means_a_normal_run(self):
        self.assertIsNone(rss_bot.parse_update_input(""))
        self.assertIsNone(rss_bot.parse_update_input("   \n"))
        self.assertIsNone(rss_bot.parse_update_input(None))

    def test_message_and_button_tap_are_accepted(self):
        self.assertEqual(rss_bot.parse_update_input(json.dumps(msg_update(9, "/help"))), msg_update(9, "/help"))
        tap = tap_update(10, "menu")
        self.assertEqual(rss_bot.parse_update_input(json.dumps(tap)), tap)

    def test_unusable_input_is_rejected(self):
        bad = [
            "not json",
            "[]",
            json.dumps({"message": {"text": "/help"}}),                        # no update id
            json.dumps({"update_id": "9", "message": {}}),                     # id is not a number
            json.dumps({"update_id": 9, "edited_message": {"text": "x"}}),     # not a message or a button tap
        ]
        for raw in bad:
            with self.subTest(raw=raw), self.assertRaises(rss_bot.BadUpdateInput):
                rss_bot.parse_update_input(raw)

    def test_bad_input_is_reported_and_nothing_is_read_or_sent(self):
        code, report = self.run_check_with("not json")
        self.assertEqual(code, 1)
        self.assertEqual(report["errors"], ["BadUpdateInput"])
        self.assertEqual(self.tg.methods("getUpdates"), [])
        self.assertEqual(self.tg.methods("sendMessage"), [])

    # instant run

    def test_instant_run_handles_one_update_and_keeps_the_offset(self):
        add = rss_bot.add_feed(self.conn, FEED_URL)
        self.assertTrue(add)
        code, report = self.run_check_with(json.dumps(msg_update(9, "/help")))
        self.assertEqual(code, 0)
        self.assertEqual(report["commands_handled"], 1)
        self.assertEqual(report["errors"], [])
        help_texts = [p["text"] for p in self.tg.methods("sendMessage") if "DealPulse Feed help" in p["text"]]
        self.assertEqual(len(help_texts), 1)
        self.assertEqual(self.tg.methods("getUpdates"), [])          # no getUpdates in an instant run
        self.assertIsNone(rss_bot.get_state(self.conn, "update_offset"))  # the stored offset is not moved
        self.assertEqual(self.fetched, [FEED_URL])                   # the feed check still runs

    def test_instant_button_tap_is_answered_and_the_menu_is_shown(self):
        code, report = self.run_check_with(json.dumps(tap_update(12, "menu")))
        self.assertEqual(code, 0)
        self.assertEqual(len(self.tg.methods("answerCallbackQuery")), 1)
        self.assertEqual(len(self.tg.methods("editMessageText")), 1)
        self.assertIsNone(rss_bot.get_state(self.conn, "update_offset"))

    def test_failed_instant_reply_is_reported_and_offset_is_kept(self):
        self.tg.failing.add("sendMessage")
        code, report = self.run_check_with(json.dumps(msg_update(9, "/help")))
        self.assertEqual(code, 1)
        self.assertEqual(report["errors"], ["TelegramError"])
        self.assertEqual(report["commands_handled"], 0)
        self.assertIsNone(rss_bot.get_state(self.conn, "update_offset"))

    # webhook skip

    def test_active_webhook_skips_getupdates_but_still_checks_feeds(self):
        rss_bot.add_feed(self.conn, FEED_URL)
        self.tg.webhook_url = "https://dealpulse-bot.example.workers.dev/"
        self.tg.updates = [msg_update(1, "/help")]
        code, report = self.run_check_with(None)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.tg.methods("getWebhookInfo")), 1)
        self.assertEqual(self.tg.methods("getUpdates"), [])
        self.assertIsNone(rss_bot.get_state(self.conn, "update_offset"))
        self.assertEqual(self.fetched, [FEED_URL])

    def test_webhook_with_failing_delivery_is_reported_not_silent(self):
        # Telegram keeps the web address set, so getUpdates stays refused; a green run here would hide it.
        self.tg.webhook_url = "https://dealpulse-bot.example.workers.dev/"
        self.tg.webhook_error = "Wrong response from the webhook: 403 Forbidden"
        self.tg.updates = [msg_update(1, "/help")]
        code, report = self.run_check_with(None)
        self.assertEqual(code, 1)
        self.assertEqual(report["errors"], ["WebhookFailing"])
        self.assertEqual(self.tg.methods("getUpdates"), [])

    def test_no_webhook_reads_updates_with_getupdates(self):
        self.tg.webhook_url = ""
        self.tg.updates = [msg_update(1, "/help")]
        code, report = self.run_check_with(None)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.tg.methods("getUpdates")), 1)
        self.assertEqual(rss_bot.get_state(self.conn, "update_offset"), "2")

    def test_failed_webhook_check_skips_getupdates_and_is_reported(self):
        self.tg.failing.add("getWebhookInfo")
        self.tg.updates = [msg_update(1, "/help")]
        code, report = self.run_check_with(None)
        self.assertEqual(code, 1)
        self.assertEqual(report["errors"], ["TelegramError"])
        self.assertEqual(self.tg.methods("getUpdates"), [])

    # owner check

    def test_instant_run_ignores_other_people(self):
        code, report = self.run_check_with(json.dumps(msg_update(3, "/help", chat=STRANGER)))
        self.assertEqual(code, 0)
        self.assertEqual(report["errors"], [])
        self.assertEqual(self.tg.methods("sendMessage"), [])

    def test_instant_run_ignores_a_button_tap_from_someone_else(self):
        code, report = self.run_check_with(json.dumps(tap_update(4, "menu", chat=STRANGER)))
        self.assertEqual(code, 0)
        self.assertEqual(report["errors"], [])
        self.assertEqual(self.tg.methods("answerCallbackQuery"), [])
        self.assertEqual(self.tg.methods("editMessageText"), [])
        self.assertEqual(self.tg.methods("sendMessage"), [])


COMSS_URL = "https://miraxd-max.github.io/comss-free-feed/comss-club.xml"
GIVEAWAY_URL = "http://feeds.feedburner.com/giveawayoftheday/feed"
PHOTO_BYTES = b"\xff\xd8\xff\xe0 test picture bytes"


def fixture_file_entries(name):
    with open(os.path.join(HERE, "fixtures", name), "rb") as f:
        return feedparser.parse(f.read()).entries


def picture_entry(entry_id, title, summary="Short text about the item.", image=None, link=None):
    entry = {"id": entry_id, "link": link or entry_id, "title": title, "summary": summary}
    if image:
        entry["enclosures"] = [{"href": image, "type": "image/jpeg"}]
    return entry


def make_jpeg(width, height):
    """Bytes of a small JPEG with the given size in its frame header (enough for the header check)."""
    frame = struct.pack(">HBHHBBBB", 11, 8, height, width, 1, 1, 0x11, 0)
    return b"\xff\xd8" + b"\xff\xc0" + frame + b"\xff\xd9"


def make_png(width, height):
    """Bytes of a small PNG with the given size in its header (enough for the header check)."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00")) + chunk(b"IEND", b""))


class PictureFeedTests(BotTestCase):
    """The picture feeds send a photo with the text as caption; every other case falls back to text."""

    def setUp(self):
        super().setUp()
        self.feeds = {}
        self.downloads = []
        self.pages = {}        # article page address -> HTML the fake page reader returns
        self.page_fetches = []
        patch = mock.patch.object(rss_bot, "download_picture", side_effect=self.fake_download)
        patch.start()
        self.addCleanup(patch.stop)
        # Article pages are never read for real: the fake returns the HTML given in self.pages, else nothing.
        patch = mock.patch.object(rss_bot, "fetch_article_page", side_effect=self.fake_page)
        patch.start()
        self.addCleanup(patch.stop)

    def fake_page(self, url):
        self.page_fetches.append(url)
        return self.pages.get(url)

    def fake_fetch(self, url):
        self.fetched.append(url)
        return fake_feed(self.feeds[url]) if url in self.feeds else None

    def fake_download(self, url):
        self.downloads.append(url)
        return PHOTO_BYTES, "photo.jpg"

    def subscribe(self, url, entries):
        rss_bot.add_feed(self.conn, url)
        self.feeds[url] = entries

    def run_once(self):
        report = rss_bot.new_report()
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": TOKEN, "OWNER_CHAT_ID": OWNER}, clear=True):
            rss_bot.run_check(self.conn, report)
        self.now += rss_bot.FEED_MIN_INTERVAL + 1
        return report

    def photo_calls(self):
        return [files for method, files in self.tg.uploads if method == "sendPhoto"]

    def photo_payloads(self):
        return self.tg.methods("sendPhoto")

    def texts(self):
        return [payload["text"] for payload in self.tg.methods("sendMessage")]

    def test_comss_items_go_out_as_photos_with_caption(self):
        self.subscribe(COMSS_URL, fixture_file_entries("comss_feed_sample.xml"))
        report = self.run_once()
        self.assertEqual(report["errors"], [])
        self.assertEqual(len(self.photo_calls()), 3)
        self.assertEqual(self.texts(), [])
        self.assertEqual(len(self.downloads), 3)
        self.assertEqual(self.photo_calls()[0]["photo"], ("photo.jpg", PHOTO_BYTES))
        for payload in self.photo_payloads():
            self.assertEqual(payload["parse_mode"], "HTML")
            self.assertEqual(payload["chat_id"], OWNER)
            self.assertIn("https://www.comss.ru/page.php?id=", payload["caption"])
            self.assertLessEqual(rss_bot.visible_length(payload["caption"]), rss_bot.CAPTION_LIMIT)

    def test_giveaway_items_go_out_as_photos_with_picture_from_description(self):
        self.subscribe(GIVEAWAY_URL, fixture_file_entries("giveaway_feed_sample.xml"))
        report = self.run_once()
        self.assertEqual(report["errors"], [])
        self.assertEqual(len(self.photo_calls()), 3)
        self.assertEqual(self.texts(), [])
        self.assertTrue(all(url.startswith("https://giveawayoftheday.com/wp-content/uploads/")
                            for url in self.downloads))
        self.assertTrue(all("https://www.giveawayoftheday.com/" in p["caption"] for p in self.photo_payloads()))

    def test_item_without_picture_is_sent_as_text(self):
        self.subscribe(COMSS_URL, [picture_entry("https://www.comss.ru/page.php?id=1", "No picture here")])
        report = self.run_once()
        self.assertEqual(report["errors"], [])
        self.assertEqual(self.downloads, [])
        self.assertEqual(self.photo_calls(), [])
        self.assertEqual(len(self.texts()), 1)
        self.assertIn("No picture here", self.texts()[0])

    def test_picture_that_cannot_be_downloaded_is_sent_as_text_once(self):
        self.subscribe(GIVEAWAY_URL, [picture_entry("https://www.giveawayoftheday.com/a/", "Free app",
                                                    image="https://img.example/1.png")])
        with mock.patch.object(rss_bot, "download_picture", return_value=None):
            report = self.run_once()
        self.assertEqual(report["errors"], [])
        self.assertEqual(self.photo_calls(), [])
        self.assertEqual(len(self.texts()), 1)
        self.run_once()
        self.assertEqual(len(self.texts()), 1)  # remembered as sent, not sent again

    def test_telegram_refusing_the_photo_sends_text(self):
        self.tg.failing.add("sendPhoto")
        self.subscribe(COMSS_URL, [picture_entry("https://www.comss.ru/page.php?id=2", "Refused picture",
                                                 image="https://cdn.comss.ru/a.png")])
        report = self.run_once()
        self.assertEqual(report["errors"], [])
        self.assertEqual(len(self.photo_payloads()), 1)  # the photo was tried first
        self.assertEqual(len(self.texts()), 1)
        self.assertIn("Refused picture", self.texts()[0])

    def test_item_is_kept_when_photo_and_text_both_fail(self):
        self.tg.failing.update({"sendPhoto", "sendMessage"})
        self.subscribe(COMSS_URL, [picture_entry("https://www.comss.ru/page.php?id=3", "Kept item",
                                                 image="https://cdn.comss.ru/b.png")])
        report = self.run_once()
        self.assertEqual(report["errors"], ["TelegramError"])
        self.tg.failing.clear()
        report = self.run_once()
        self.assertEqual(report["errors"], [])
        self.assertEqual(len(self.texts()), 1)  # delivered on the next run, once
        self.assertIn("Kept item", self.texts()[0])

    def test_other_feeds_are_unchanged(self):
        self.subscribe(OTHER_URL, [picture_entry("https://example.org/1", "Other feed item",
                                                 image="https://img.example.org/1.jpg")])
        report = self.run_once()
        self.assertEqual(report["errors"], [])
        self.assertEqual(self.downloads, [])
        self.assertEqual(self.photo_calls(), [])
        self.assertEqual(len(self.texts()), 1)
        self.assertIn("Other feed item", self.texts()[0])

    def test_long_text_caption_is_cut_and_keeps_the_link(self):
        link = "https://www.comss.ru/page.php?id=" + "a" * 560
        entry = picture_entry(link, "Title " * 40, summary="Desc " * 100, image="https://cdn.comss.ru/c.png")
        self.subscribe(COMSS_URL, [entry])
        self.run_once()
        self.assertEqual(len(self.photo_payloads()), 1)
        caption = self.photo_payloads()[0]["caption"]
        self.assertLessEqual(rss_bot.visible_length(caption), rss_bot.CAPTION_LIMIT)
        self.assertIn("...", caption)
        self.assertTrue(caption.endswith(link))
        self.assertEqual(self.texts(), [])

    def test_duplicate_title_across_the_two_picture_feeds_is_sent_once(self):
        self.subscribe(COMSS_URL, [picture_entry("https://www.comss.ru/page.php?id=5", "Free Licence Tool",
                                                 image="https://cdn.comss.ru/d.png")])
        self.subscribe(GIVEAWAY_URL, [picture_entry("https://www.giveawayoftheday.com/tool/", "Free Licence Tool",
                                                    image="https://img.example/2.png")])
        self.run_once()
        self.assertEqual(len(self.photo_payloads()), 1)
        self.assertEqual(self.texts(), [])
        self.run_once()
        self.assertEqual(len(self.photo_payloads()), 1)

    def test_second_run_sends_no_photo_again(self):
        self.subscribe(COMSS_URL, fixture_file_entries("comss_feed_sample.xml"))
        self.run_once()
        self.assertEqual(len(self.photo_payloads()), 3)
        self.run_once()
        self.assertEqual(len(self.photo_payloads()), 3)

    def test_dry_run_downloads_no_picture(self):
        out = io.StringIO()
        with mock.patch.object(rss_bot, "fetch_feed", return_value=fake_feed(fixture_file_entries("comss_feed_sample.xml"))), \
                contextlib.redirect_stdout(out):
            self.assertEqual(rss_bot.check_feed(self.conn, COMSS_URL, send=None, dry_run=True), 3)
        self.assertEqual(self.downloads, [])
        self.assertIn("Sent as a photo", out.getvalue())
        self.assertEqual(rss_bot.sent_keys(self.conn, COMSS_URL), set())


class CaptionTests(unittest.TestCase):
    def test_short_message_is_the_normal_message(self):
        message = rss_bot.format_message("Title", "Desc", "https://e.example/a", True)
        self.assertEqual(rss_bot.make_caption("Title", "Desc", "https://e.example/a", True), message)

    def test_long_caption_is_cut_within_limit_and_keeps_note_and_link(self):
        link = "https://example.com/" + "x" * 700
        caption = rss_bot.make_caption("Title word " * 30, "D" * 300, link, False)
        self.assertLessEqual(rss_bot.visible_length(caption), rss_bot.CAPTION_LIMIT)
        self.assertIn(link, caption)
        self.assertIn("Translation not available", caption)
        self.assertIn("...", caption)
        self.assertNotIn("D" * 300, caption)

    def test_caption_is_none_when_the_link_alone_is_too_long(self):
        self.assertIsNone(rss_bot.make_caption("T", "D", "https://example.com/" + "x" * 1100, True))

    def test_emoji_are_counted_the_way_telegram_counts_them(self):
        caption = rss_bot.make_caption("\U0001F600" * 190, "D" * 300, "https://example.com/" + "y" * 500, True)
        self.assertLessEqual(rss_bot.visible_length(caption), rss_bot.CAPTION_LIMIT)
        self.assertIn("https://example.com/" + "y" * 500, caption)

    def test_html_in_title_is_escaped_and_counted_as_text(self):
        caption = rss_bot.make_caption("Tom & <Jerry> " * 30, "", "https://example.com/a", True)
        self.assertIn("&amp;", caption)
        self.assertLessEqual(rss_bot.visible_length(caption), rss_bot.CAPTION_LIMIT)


class PictureLookupTests(unittest.TestCase):
    def test_picture_is_found_in_each_place(self):
        self.assertEqual(rss_bot.item_image_url(
            {"enclosures": [{"href": "https://a.example/x.jpg", "type": "image/jpeg"}]}), "https://a.example/x.jpg")
        self.assertEqual(rss_bot.item_image_url(
            {"media_content": [{"url": "https://b.example/y.png", "medium": "image"}]}), "https://b.example/y.png")
        self.assertEqual(rss_bot.item_image_url(
            {"media_thumbnail": [{"url": "https://c.example/z.png"}]}), "https://c.example/z.png")
        self.assertEqual(rss_bot.item_image_url(
            {"summary": '<p>hi</p><img src="https://d.example/i.png?a=1&amp;b=2" /> text'}),
            "https://d.example/i.png?a=1&b=2")

    def test_no_picture_or_unusable_picture_gives_empty_text(self):
        self.assertEqual(rss_bot.item_image_url({}), "")
        self.assertEqual(rss_bot.item_image_url({"summary": "plain text"}), "")
        self.assertEqual(rss_bot.item_image_url(
            {"enclosures": [{"href": "https://e.example/x.mp3", "type": "audio/mpeg"}]}), "")
        self.assertEqual(rss_bot.item_image_url(
            {"enclosures": [{"href": "ftp://f.example/x.jpg", "type": "image/jpeg"}]}), "")

    def test_fixture_items_all_have_a_picture(self):
        for name in ("comss_feed_sample.xml", "giveaway_feed_sample.xml"):
            entries = fixture_file_entries(name)
            self.assertEqual(len(entries), 3)
            self.assertTrue(all(rss_bot.item_image_url(e) for e in entries), name)


class PictureDownloadTests(unittest.TestCase):
    URL = "https://img.example/picture.jpg"

    def response(self, content=None, status=200, content_type="image/jpeg"):
        resp = mock.Mock()
        resp.status_code = status
        resp.content = make_jpeg(300, 200) if content is None else content
        resp.headers = {"Content-Type": content_type}
        return resp

    def test_jpeg_and_png_are_used(self):
        with mock.patch.object(rss_bot.requests, "get", return_value=self.response()):
            self.assertEqual(rss_bot.download_picture(self.URL), (make_jpeg(300, 200), "photo.jpg"))
        png = make_png(640, 480)
        with mock.patch.object(rss_bot.requests, "get",
                               return_value=self.response(png, content_type="image/png; charset=binary")):
            self.assertEqual(rss_bot.download_picture(self.URL), (png, "photo.png"))

    def test_other_types_missing_or_failed_pictures_are_refused(self):
        cases = [
            self.response(content_type="image/x-icon"),
            self.response(status=404),
            self.response(status=503),
            self.response(content=b""),
        ]
        for resp in cases:
            with mock.patch.object(rss_bot.requests, "get", return_value=resp):
                self.assertIsNone(rss_bot.download_picture(self.URL))

    def test_bytes_that_are_not_really_the_declared_picture_are_refused(self):
        cases = [
            self.response(content=b"<html><body>Not a picture</body></html>"),       # a web page
            self.response(content=make_png(300, 200)),                               # PNG bytes, JPEG type
            self.response(content=make_jpeg(300, 200), content_type="image/png"),    # JPEG bytes, PNG type
            self.response(content=b"\xff\xd8\xff\xe0 test picture bytes"),           # signature only, no size
            self.response(content=make_png(300, 200)[:20], content_type="image/png"),  # cut short
        ]
        for resp in cases:
            with mock.patch.object(rss_bot.requests, "get", return_value=resp):
                self.assertIsNone(rss_bot.download_picture(self.URL))

    def test_too_large_picture_is_refused(self):
        with mock.patch.object(rss_bot, "PHOTO_MAX_BYTES", 40), \
                mock.patch.object(rss_bot.requests, "get", return_value=self.response(make_png(300, 200))):
            self.assertIsNone(rss_bot.download_picture(self.URL))

    def test_pictures_outside_telegram_photo_limits_are_refused(self):
        cases = [
            make_png(9000, 2000),          # width plus height over 10000
            make_jpeg(3000, 100),          # longer side more than 20 times the shorter
            make_png(0, 100),              # no width
        ]
        for content in cases:
            with mock.patch.object(rss_bot.requests, "get",
                                   return_value=self.response(content, content_type="image/png" if content[1:4] == b"PNG" else "image/jpeg")):
                self.assertIsNone(rss_bot.download_picture(self.URL))
        with mock.patch.object(rss_bot.requests, "get", return_value=self.response(make_jpeg(4000, 2000))):
            self.assertIsNotNone(rss_bot.download_picture(self.URL))  # 6000 in total, ratio 2: allowed

    def test_network_error_is_refused_quietly(self):
        with mock.patch.object(rss_bot.requests, "get", side_effect=requests.ConnectionError("down")):
            self.assertIsNone(rss_bot.download_picture(self.URL))


PAGE = "https://www.comss.ru/page.php?id=77"


def page_html(head="", body=""):
    return f"<!DOCTYPE html><html><head>{head}</head><body>{body}</body></html>"


class PagePictureParsingTests(unittest.TestCase):
    def test_og_image_comes_first_then_twitter_image(self):
        page = page_html('<meta name="twitter:image" content="https://cdn.example/tw.jpg">'
                         '<meta property="og:image" content="https://cdn.example/og.jpg">')
        self.assertEqual(rss_bot.page_picture_urls(PAGE, page),
                         ["https://cdn.example/og.jpg", "https://cdn.example/tw.jpg"])

    def test_attribute_order_and_quote_style_do_not_matter(self):
        page = page_html("<meta content='https://cdn.example/a.png' property='og:image'>"
                         "<meta content=https://cdn.example/b.png name=twitter:image>")
        self.assertEqual(rss_bot.page_picture_urls(PAGE, page),
                         ["https://cdn.example/a.png", "https://cdn.example/b.png"])

    def test_relative_and_protocol_relative_links_become_full_addresses(self):
        self.assertEqual(rss_bot.page_picture_urls(PAGE, page_html('<meta property="og:image" content="/images/cover.jpg">')),
                         ["https://www.comss.ru/images/cover.jpg"])
        self.assertEqual(rss_bot.page_picture_urls(PAGE, page_html('<meta property="og:image" content="//cdn.example/x.jpg">')),
                         ["https://cdn.example/x.jpg"])

    def test_escaped_ampersand_in_link_is_unescaped(self):
        page = page_html('<meta property="og:image" content="https://cdn.example/p.jpg?w=1&amp;h=2">')
        self.assertEqual(rss_bot.page_picture_urls(PAGE, page), ["https://cdn.example/p.jpg?w=1&h=2"])

    def test_non_web_links_are_ignored(self):
        page = page_html('<meta property="og:image" content="javascript:alert(1)">'
                         '<meta name="twitter:image" content="data:image/png;base64,AAAA">')
        self.assertEqual(rss_bot.page_picture_urls(PAGE, page), [])

    def test_body_picture_skips_logo_and_icon_and_takes_first_photo(self):
        body = ('<img src="/static/logo-site.png" alt="Site">'
                '<img class="site-icon" src="/static/icon.png">'
                '<img src="/static/shield.svg">'
                '<img src="/uploads/game-cover.jpg" alt="Game">'
                '<img src="/uploads/second.jpg">')
        self.assertEqual(rss_bot.page_picture_urls(PAGE, page_html(body=body)),
                         ["https://www.comss.ru/uploads/game-cover.jpg"])

    def test_lazy_loaded_body_picture_uses_the_real_address(self):
        body = '<img src="/blank.gif" data-original="https://cdn.comss.ru/img/122026/main.png">'
        self.assertEqual(rss_bot.page_picture_urls(PAGE, page_html(body=body)),
                         ["https://cdn.comss.ru/img/122026/main.png"])

    def test_body_is_the_article_block_when_there_is_one(self):
        body = ('<header><img src="/hdr/banner.jpg"></header>'
                '<article><p>Text</p><img src="/a/photo.jpg"></article>')
        self.assertEqual(rss_bot.page_picture_urls(PAGE, page_html(body=body)), ["https://www.comss.ru/a/photo.jpg"])

    def test_page_without_pictures_gives_nothing(self):
        self.assertEqual(rss_bot.page_picture_urls(PAGE, page_html("<title>No pictures</title>", "<p>Text</p>")), [])


class ArticlePictureTests(BotTestCase):
    """The article page of a feed item without a usable picture: the real download and page checks, with the web faked."""

    def setUp(self):
        super().setUp()
        self.web = {}          # address -> (status, content type, body); a status of None means the connection fails
        self.requested = []
        patch = mock.patch.object(rss_bot.requests, "get", side_effect=self.fake_get)
        patch.start()
        self.addCleanup(patch.stop)

    def fake_get(self, url, headers=None, timeout=None):
        self.requested.append(url)
        status, content_type, body = self.web.get(url, (404, "text/plain", b""))
        if status is None:
            raise requests.ConnectionError("connection refused")
        return types.SimpleNamespace(status_code=status, headers={"Content-Type": content_type},
                                     content=body, text=body.decode("utf-8", "replace"))

    def put_page(self, url, html):
        self.web[url] = (200, "text/html; charset=utf-8", html.encode("utf-8"))

    def put_image(self, url, body, content_type="image/jpeg"):
        self.web[url] = (200, content_type, body)

    def subscribe(self, url, entries):
        rss_bot.add_feed(self.conn, url)
        self.feeds = getattr(self, "feeds", {})
        self.feeds[url] = entries

    def fake_fetch(self, url):
        self.fetched.append(url)
        return fake_feed(self.feeds[url]) if url in getattr(self, "feeds", {}) else None

    def run_once(self):
        report = rss_bot.new_report()
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": TOKEN, "OWNER_CHAT_ID": OWNER}, clear=True):
            rss_bot.run_check(self.conn, report)
        self.now += rss_bot.FEED_MIN_INTERVAL + 1
        return report

    def sent_photos(self):
        return [files["photo"] for method, files in self.tg.uploads if method == "sendPhoto"]

    def texts(self):
        return [payload["text"] for payload in self.tg.methods("sendMessage")]

    def item(self, title, image=None, link=PAGE):
        return picture_entry(link, title, image=image)

    def test_feed_picture_is_used_and_the_article_is_not_read(self):
        self.subscribe(COMSS_URL, [self.item("Feed picture", image="https://cdn.comss.ru/feed.jpg")])
        jpeg = make_jpeg(300, 200)
        self.put_image("https://cdn.comss.ru/feed.jpg", jpeg)
        self.put_page(PAGE, page_html('<meta property="og:image" content="https://cdn.comss.ru/og.jpg">'))
        report = self.run_once()
        self.assertEqual(report["errors"], [])
        self.assertEqual(self.sent_photos(), [("photo.jpg", jpeg)])
        self.assertEqual(self.texts(), [])
        self.assertNotIn(PAGE, self.requested)

    def test_og_image_is_used_when_the_feed_has_no_picture(self):
        self.subscribe(COMSS_URL, [self.item("Page picture")])
        png = make_png(640, 480)
        self.put_page(PAGE, page_html('<meta property="og:image" content="https://cdn.comss.ru/og.png">'))
        self.put_image("https://cdn.comss.ru/og.png", png, "image/png")
        report = self.run_once()
        self.assertEqual(report["errors"], [])
        self.assertEqual(self.sent_photos(), [("photo.png", png)])
        self.assertEqual(self.texts(), [])
        self.assertEqual(self.requested.count(PAGE), 1)

    def test_twitter_image_is_used_when_og_image_fails(self):
        self.subscribe(COMSS_URL, [self.item("Twitter picture")])
        jpeg = make_jpeg(800, 450)
        self.put_page(PAGE, page_html('<meta property="og:image" content="https://cdn.comss.ru/broken.jpg">'
                                      '<meta name="twitter:image" content="https://cdn.comss.ru/tw.jpg">'))
        self.web["https://cdn.comss.ru/broken.jpg"] = (500, "text/plain", b"error")
        self.put_image("https://cdn.comss.ru/tw.jpg", jpeg)
        self.run_once()
        self.assertEqual(self.sent_photos(), [("photo.jpg", jpeg)])
        self.assertEqual(self.texts(), [])

    def test_first_article_picture_is_used_and_logo_is_skipped(self):
        self.subscribe(COMSS_URL, [self.item("Body picture")])
        jpeg = make_jpeg(500, 300)
        self.put_page(PAGE, page_html(body='<article><img src="/logo.png"><img src="/img/shot.jpg"></article>'))
        self.put_image("https://www.comss.ru/img/shot.jpg", jpeg)
        self.run_once()
        self.assertEqual(self.sent_photos(), [("photo.jpg", jpeg)])
        self.assertNotIn("https://www.comss.ru/logo.png", self.requested)

    def test_article_image_that_is_not_an_image_falls_back_to_text(self):
        self.subscribe(COMSS_URL, [self.item("Not an image")])
        self.put_page(PAGE, page_html('<meta property="og:image" content="https://cdn.comss.ru/og.jpg">'))
        self.put_image("https://cdn.comss.ru/og.jpg", b"<html>Consent wall</html>", "text/html")
        report = self.run_once()
        self.assertEqual(report["errors"], [])
        self.assertEqual(self.sent_photos(), [])
        self.assertEqual(len(self.texts()), 1)
        self.assertIn("Not an image", self.texts()[0])

    def test_article_picture_that_fails_to_download_falls_back_to_text(self):
        self.subscribe(COMSS_URL, [self.item("Download fails")])
        self.put_page(PAGE, page_html('<meta property="og:image" content="https://cdn.comss.ru/down.jpg">'))
        self.web["https://cdn.comss.ru/down.jpg"] = (None, "", b"")
        report = self.run_once()
        self.assertEqual(report["errors"], [])
        self.assertEqual(self.sent_photos(), [])
        self.assertEqual(len(self.texts()), 1)
        self.assertIn("Download fails", self.texts()[0])

    def test_picture_outside_telegram_limits_falls_back_to_text(self):
        self.subscribe(COMSS_URL, [self.item("Too wide")])
        self.put_page(PAGE, page_html('<meta property="og:image" content="https://cdn.comss.ru/wide.png">'))
        self.put_image("https://cdn.comss.ru/wide.png", make_png(9000, 2000), "image/png")
        self.run_once()
        self.assertEqual(self.sent_photos(), [])
        self.assertEqual(len(self.texts()), 1)

    def test_unusable_feed_picture_then_article_picture_is_used(self):
        self.subscribe(COMSS_URL, [self.item("Feed page instead", image="https://cdn.comss.ru/feed.jpg")])
        self.put_image("https://cdn.comss.ru/feed.jpg", b"<html>not a picture</html>", "text/html")
        self.put_page(PAGE, page_html('<meta property="og:image" content="https://cdn.comss.ru/og.jpg">'))
        jpeg = make_jpeg(400, 400)
        self.put_image("https://cdn.comss.ru/og.jpg", jpeg)
        self.run_once()
        self.assertEqual(self.sent_photos(), [("photo.jpg", jpeg)])

    def test_relative_article_picture_address_is_followed(self):
        self.subscribe(COMSS_URL, [self.item("Relative")])
        jpeg = make_jpeg(320, 240)
        self.put_page(PAGE, page_html('<meta property="og:image" content="/images/cover.jpg">'))
        self.put_image("https://www.comss.ru/images/cover.jpg", jpeg)
        self.run_once()
        self.assertEqual(self.sent_photos(), [("photo.jpg", jpeg)])
        self.assertIn("https://www.comss.ru/images/cover.jpg", self.requested)

    def test_robots_rules_stop_the_article_page_being_read(self):
        self.subscribe(COMSS_URL, [self.item("Blocked page")])
        self.web["https://www.comss.ru/robots.txt"] = (200, "text/plain", b"User-agent: *\nDisallow: /")
        self.put_page(PAGE, page_html('<meta property="og:image" content="https://cdn.comss.ru/og.jpg">'))
        self.run_once()
        self.assertNotIn(PAGE, self.requested)
        self.assertEqual(self.sent_photos(), [])
        self.assertEqual(len(self.texts()), 1)

    def test_oversized_or_non_html_article_is_not_read(self):
        self.subscribe(COMSS_URL, [self.item("Big page", link=PAGE)])
        self.put_page(PAGE, page_html('<meta property="og:image" content="https://cdn.comss.ru/og.jpg">'))
        with mock.patch.object(rss_bot, "MAX_PAGE_BYTES", 20):
            self.run_once()
        self.assertEqual(self.sent_photos(), [])
        self.assertNotIn("https://cdn.comss.ru/og.jpg", self.requested)
        self.subscribe(COMSS_URL, [self.item("PDF", link="https://www.comss.ru/file.php?id=9")])
        self.web["https://www.comss.ru/file.php?id=9"] = (200, "application/pdf", b"%PDF-1.4")
        self.run_once()
        self.assertEqual(self.sent_photos(), [])
        self.assertEqual(len(self.texts()), 2)

    def test_article_with_only_an_icon_gives_text(self):
        self.subscribe(COMSS_URL, [self.item("Only icons")])
        self.put_page(PAGE, page_html(body='<img src="/static/logo.png"><img class="icon" src="/i/star.png">'))
        self.run_once()
        self.assertEqual(self.sent_photos(), [])
        self.assertEqual(len(self.texts()), 1)

    def test_other_feeds_never_read_article_pages(self):
        self.subscribe(OTHER_URL, [self.item("Other feed", link="https://example.org/story/1")])
        self.put_page("https://example.org/story/1",
                      page_html('<meta property="og:image" content="https://example.org/og.jpg">'))
        self.put_image("https://example.org/og.jpg", make_jpeg(300, 200))
        report = self.run_once()
        self.assertEqual(report["errors"], [])
        self.assertNotIn("https://example.org/story/1", self.requested)
        self.assertNotIn("https://example.org/og.jpg", self.requested)
        self.assertEqual(self.sent_photos(), [])
        self.assertEqual(len(self.texts()), 1)

    def test_dry_run_reads_no_article_page(self):
        entries = [self.item("Dry run item")]
        out = io.StringIO()
        with mock.patch.object(rss_bot, "fetch_feed", return_value=fake_feed(entries)), \
                contextlib.redirect_stdout(out):
            self.assertEqual(rss_bot.check_feed(self.conn, COMSS_URL, send=None, dry_run=True), 1)
        self.assertEqual(self.requested, [])
        self.assertIn("the article page is checked", out.getvalue())


class PictureUploadTests(unittest.TestCase):
    def test_photo_is_uploaded_with_caption_and_html_mode(self):
        tg = FakeTelegram()
        with mock.patch.object(rss_bot.requests, "post", side_effect=tg):
            rss_bot.send_picture(TOKEN, OWNER, (PHOTO_BYTES, "photo.jpg"), "<b>Title</b>\nhttps://e.example/a")
        self.assertEqual(tg.calls, [("sendPhoto", {"chat_id": OWNER, "caption": "<b>Title</b>\nhttps://e.example/a",
                                                   "parse_mode": "HTML"})])
        self.assertEqual(tg.uploads, [("sendPhoto", {"photo": ("photo.jpg", PHOTO_BYTES)})])

    def test_refused_photo_raises_telegram_error(self):
        tg = FakeTelegram()
        tg.failing.add("sendPhoto")
        with mock.patch.object(rss_bot.requests, "post", side_effect=tg):
            with self.assertRaises(rss_bot.TelegramError):
                rss_bot.send_picture(TOKEN, OWNER, (PHOTO_BYTES, "photo.jpg"), "caption")


if __name__ == "__main__":
    unittest.main()
