# DealPulse Feed

**Fresh RSS items, translated to English, delivered to your Telegram chat about every 10 minutes.**

![How the bot works (Arabic flowchart)](docs/flow.png)

*Flowchart (a sketch, in Arabic). Two differences from the sketch: a feed that keeps failing is skipped and tried again on the next run, and the schedule is now every 10 minutes, not hourly. The bot does not stop a failing feed on its own.*

## 🔄 How it works

1. **GitHub Actions wakes the bot** about every 10 minutes, or when you start it by hand.
2. **It reads what you sent** to the bot: button taps, commands (`/menu`, `/add`, `/edit`, `/delete`, `/list`, `/remove`, `/cancel`, `/help`), and the replies to a button step (a feed link or a new name).
3. **It checks every active feed** (paused feeds are skipped) and finds the items it has not sent before.
4. **It translates** each new title and short summary to English, using free services.
5. **It sends each item** to your Telegram chat with the original link, then remembers it so it never repeats. For the comss and giveaway feeds, the item's picture is sent first with the text as its caption (long text is shortened, and the link is kept). If the feed item has no usable picture, the bot opens the item's article page and looks for its picture (the social-share picture first, then the first picture in the article, skipping logos and icons), checks that it is a real image Telegram can send, and sends that. If the article page has no usable picture, or the picture cannot be downloaded or sent, the item is sent as plain text. Article pages are read only for these two feeds and only when needed, and the site's robots rules are respected.

## ✨ Features

- ⏰ **Checks about every 10 minutes** on GitHub Actions, with no server to run
- 🔘 **Menu with buttons**: Add feed, Edit feed (rename, pause or resume), Delete feed (asks you to confirm first), My subscriptions, and Help
- 🌍 **Automatic English translation** with free services, no account or key needed
- 🔗 **Original link** under every item
- 🧠 **No repeats**: a memory of sent items is kept between runs
- 🔁 **Same news twice**: if two feeds carry an item with the same English title, it is sent once (the first one that goes out is kept; later copies are skipped). Items sent before this rule was added are not compared, and two different articles with exactly the same short title will also be treated as one. Titles are compared ignoring capitals, apostrophes, the Arabic stretching mark, emoji and decoration, but symbols that change meaning (such as + # % $ and the degree sign) are kept, so C++ and C, or 5% and 5, are different titles
- 🆕 **Only new items**: a newly added feed sends nothing from what it already shows; only items published after you add it are sent
- 🚦 **Polite to websites**: checks robots.txt, and never bypasses logins, CAPTCHAs or bot blocks
- 🔐 **Private**: only your chat gets replies, and the secrets stay in GitHub settings

## 🚀 Quick start

1. **Create a Telegram bot.** In Telegram, open `@BotFather`, send `/newbot`, and follow the steps. BotFather gives you a token. Keep it private, because anyone who has it controls your bot.
2. **Get your chat ID.** Send your new bot any message, such as `hello`. Then open `https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates` in a browser, replacing `<YOUR_TOKEN>` with your token, and look for `"chat":{"id": 123456789}`. That number is your chat ID. Only you should see that page. If the page shows no messages, send the bot another message and reload.
3. **Add two secrets.** In this repository, go to **Settings → Secrets and variables → Actions → New repository secret**, and add:
   - `TELEGRAM_BOT_TOKEN`: the token from BotFather
   - `OWNER_CHAT_ID`: your chat ID from step 2
4. **Run it once.** Open the **Actions** tab, choose **RSS check every 5 minutes**, then **Run workflow**. If the secrets are missing, the run is skipped and shows a warning.
5. **Open the menu.** Open your bot in Telegram and press `/start` or type `/menu`. Then use the buttons, or send `/add` with an RSS link, for example `/add https://example.com/feed.xml`. The bot saves the feed only if it can read it now, and sends only items published after you add it.

## 🤖 Menu and commands

Press the buttons in the menu, or send these commands in your chat with the bot:

| Button or command | What it does |
| --- | --- |
| **Add feed** or `/add <link>` | Saves an RSS or Atom feed, but only if the bot can read it now |
| **Edit feed** or `/edit` | Pick a feed, then rename it, or pause and resume it. To change a feed's link, delete it and add it again |
| **Delete feed** or `/delete` | Pick a feed, then press **Yes, delete**. Nothing is deleted on the first tap |
| **My subscriptions** | Lists your feeds, marked active or paused |
| **Help** or `/help` | Shows the commands and how the schedule works |
| `/list` | Shows the saved feeds |
| `/remove <link>` | Stops checking a feed |
| `/cancel` or **Cancel** | Stops the step you are in |
| `/menu` or `/start` | Opens the menu |

A step that waits for your reply (a link or a new name) expires after 30 minutes with no reply. Only your chat gets answers.

**When will the bot reply?** The bot is not always running. It reads your taps and commands at each run, which happens about every 10 minutes, so a reply can take up to about 10 minutes. GitHub can also start a run late. If you need faster replies, the bot would have to run on a different host that is always on; this project does not do that.

## ⚠️ Limits and honest notes

- **Timing is approximate.** The check is scheduled every 10 minutes. GitHub can start scheduled runs a few minutes late, or much later when it is busy, so the gap between runs can be longer.
- **Only what feeds publish.** The bot reads RSS and Atom feeds. It does not read ordinary web pages, and it sees only what a feed includes, which is often a short summary.
- **The memory lives in the Actions cache**, in `state/bot_data.db`, not in the repository. GitHub removes caches that go unused for about 7 days. The regular runs keep it in use. If it is ever lost, add each feed again. Adding a feed does not send the items it already shows, and removing a feed keeps the record of what was sent, so a re-added feed does not repeat old items.
- **Old saved data still works.** An older database is updated automatically on the next run, and its feeds and memory are kept.
- **Translation is free and unofficial.** Google's free endpoint is tried first and MyMemory second. If both fail, the item is sent in its original language with a note.
- **Blocked or broken feeds are skipped.** If robots.txt does not allow a feed, or the site refuses or errors, that feed is skipped for this run and tried again next time.
- **The repository is public**, so the run logs are public too. They show the feed addresses being checked, but never the token or your chat ID.
- **GitHub pauses schedules** in public repositories after 60 days with no activity. Turn the workflow back on from the Actions tab.
- Run the bot in one place only. Two copies would read the same commands.
- **Bot profile texts.** The short and full descriptions for BotFather, in English and Arabic, are in `docs/bot-profile.md`. They are not set by the code; paste them into BotFather yourself.

## 🧪 Local testing

The tests need no token and no network:

```
pip install -r requirements.txt
python -m unittest discover -s tests -v
```

To preview one feed without sending or saving anything:

```
python rss_bot.py --dry-run --feed https://example.com/feed.xml
```

## 📁 Project files

- `rss_bot.py`: the whole bot, in one file
- `requirements.txt`: the two Python packages it needs (`feedparser`, `requests`)
- `.github/workflows/check.yml`: the GitHub Actions schedule (every 10 minutes)
- `tests/`: offline tests, with a saved sample feed
- `docs/flow.png`: the flowchart shown at the top (it still shows the old hourly schedule)
- `docs/bot-profile.md`: the short and full bot descriptions, in English and Arabic
