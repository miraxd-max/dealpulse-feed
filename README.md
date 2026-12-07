# DealPulse Feed

**Fresh RSS items, translated to English, delivered to your Telegram chat every hour.**

![How the bot works (Arabic flowchart)](docs/flow.png)

*Flowchart (a sketch, in Arabic). One difference from the sketch: a feed that keeps failing is skipped and tried again on the next run. The bot does not stop it on its own.*

## 🔄 How it works

1. **GitHub Actions wakes the bot** every hour, or when you start it by hand.
2. **It reads your commands** sent to the bot (`/add`, `/list`, `/remove`).
3. **It checks every saved feed** and finds the items it has not sent before.
4. **It translates** each new title and short summary to English, using free services.
5. **It sends each item** to your Telegram chat with the original link, then remembers it so it never repeats.

## ✨ Features

- ⏰ **Hourly checks** on GitHub Actions, with no server to run
- 🌍 **Automatic English translation** with free services, no account or key needed
- 🔗 **Original link** under every item
- 🧠 **No repeats**: a memory of sent items is kept between runs
- 🆕 **Gentle start**: a new feed sends only its 5 newest items first
- 🚦 **Polite to websites**: checks robots.txt, and never bypasses logins, CAPTCHAs or bot blocks
- 🔐 **Private**: only your chat gets replies, and the secrets stay in GitHub settings

## 🚀 Quick start

1. **Create a Telegram bot.** In Telegram, open `@BotFather`, send `/newbot`, and follow the steps. BotFather gives you a token. Keep it private, because anyone who has it controls your bot.
2. **Get your chat ID.** Send your new bot any message, such as `hello`. Then open `https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates` in a browser, replacing `<YOUR_TOKEN>` with your token, and look for `"chat":{"id": 123456789}`. That number is your chat ID. Only you should see that page. If the page shows no messages, send the bot another message and reload.
3. **Add two secrets.** In this repository, go to **Settings → Secrets and variables → Actions → New repository secret**, and add:
   - `TELEGRAM_BOT_TOKEN`: the token from BotFather
   - `OWNER_CHAT_ID`: your chat ID from step 2
4. **Run it once.** Open the **Actions** tab, choose **Hourly RSS check**, then **Run workflow**. If the secrets are missing, the run is skipped and shows a warning.
5. **Send `/add` with an RSS link**, for example `/add https://example.com/feed.xml`. The bot confirms it saved the feed if it can read it now, and sends the newest items on the next hourly run.

## 🤖 Commands

Send these in your chat with the bot:

| Command | What it does |
| --- | --- |
| `/add <link>` | Saves an RSS or Atom feed, but only if the bot can read it now |
| `/list` | Shows the saved feeds |
| `/remove <link>` | Stops checking a feed |
| `/help` | Shows the command list |

Commands are read at each hourly run, so a change can take up to an hour to take effect. Only your chat gets answers.

## ⚠️ Limits and honest notes

- **Timing is approximate.** GitHub can start scheduled runs a few minutes late, or much later when it is busy.
- **Only what feeds publish.** The bot reads RSS and Atom feeds. It does not read ordinary web pages, and it sees only what a feed includes, which is often a short summary.
- **The memory lives in the Actions cache**, in `state/bot_data.db`, not in the repository. GitHub removes caches that go unused for about 7 days. The hourly runs keep it in use. If it is ever lost, send `/add` again for each feed. A re-added feed sends its 5 newest items, so a few recent items may come again once.
- **Translation is free and unofficial.** Google's free endpoint is tried first and MyMemory second. If both fail, the item is sent in its original language with a note.
- **Blocked or broken feeds are skipped.** If robots.txt does not allow a feed, or the site refuses or errors, that feed is skipped for this run and tried again next time.
- **The repository is public**, so the run logs are public too. They show the feed addresses being checked, but never the token or your chat ID.
- **GitHub pauses schedules** in public repositories after 60 days with no activity. Turn the workflow back on from the Actions tab.
- Run the bot in one place only. Two copies would read the same commands.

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
- `.github/workflows/check.yml`: the hourly GitHub Actions schedule
- `tests/`: offline tests, with a saved sample feed
- `docs/flow.png`: the flowchart shown at the top
