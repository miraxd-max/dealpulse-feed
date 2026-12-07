"""Offline tests: no network, no Telegram token. Run with: python -m unittest discover -s tests -v"""

import contextlib
import io
import os
import sqlite3
import sys
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import feedparser  # noqa: E402
import requests  # noqa: E402

import rss_bot  # noqa: E402

FIXTURE = os.path.join(HERE, "fixtures", "comss_club_sample.xml")
FEED_URL = "https://www.comss.ru/club.php"


def fixture_entries():
    with open(FIXTURE, "rb") as f:
        return feedparser.parse(f.read()).entries


def fake_feed(entries):
    return types.SimpleNamespace(entries=list(entries))


def new_db():
    conn = sqlite3.connect(":memory:")
    conn.executescript(rss_bot.SCHEMA)
    return conn


def identity_translate(text):
    return text, True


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


if __name__ == "__main__":
    unittest.main()
