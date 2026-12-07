# RSS to Telegram bot

A small Python bot that sends new items from RSS feeds to your Telegram chat.
Titles and short descriptions are translated into English. Each item comes with its original link.

It does not need to stay awake. A scheduled run (for example once an hour) reads your Telegram
commands, checks the saved feeds, sends anything new, and stops.

## What it does

- `/add <link>` saves an RSS or Atom feed. The bot tries the link first and only saves it if it can read it.
- `/list` shows the saved feeds. `/remove <link>` stops one.
- Each run checks every saved feed and sends items it has not sent before.
- Items are translated to English (title and a short description) and sent with the original link under them.
- The bot remembers what it sent in a small local database file (`bot_data.db`), so nothing repeats.
- A newly added feed sends only its 5 newest items on its first check. Older items are remembered as already seen.
- No more than 10 items per feed per run. Anything beyond that waits for the next run.
- Only the owner's chat is answered. Messages from anyone else are ignored.

## Respecting websites

- Before reading a feed, the bot reads that site's `robots.txt`. If the rules do not allow it, or the file cannot be checked, the feed is skipped for that run.
- It does not log in, solve CAPTCHAs, or get around bot blocks. If a site answers with an error or a block page, that feed is skipped and tried again next run.

## Translation

Translation uses free services with no account or key:

1. Google's free translation web endpoint (unofficial; it can slow down, stop, or change without notice).
2. MyMemory's free translation API, used only if the first one fails.

If both fail, the item is still sent in its original language, with a note saying the translation was not available. The bot never guesses a translation.

## Files

- `rss_bot.py` - the whole bot (one file).
- `requirements.txt` - two Python packages: `feedparser` and `requests`.
- `tests/test_rss_bot.py` - offline tests (no token, no network needed).
- `tests/fixtures/comss_club_sample.xml` - a saved copy of the test feed, used by the tests.

## Setup

You need Python 3.9 or newer.

```
cd /path/to/rss-telegram-bot
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 1. Create the Telegram bot (you do this yourself)

1. In Telegram, open `@BotFather` and send `/newbot`. Follow the steps to choose a name.
2. BotFather gives you a token. Keep it private. Anyone with it can control the bot.
3. Open your new bot in Telegram and send it any message, for example `hello`. This is needed so it can see your chat.

### 2. Find your chat ID (you do this yourself)

Open this address in a browser, replacing `YOUR_TOKEN` with your token. Only you should see the result:

`https://api.telegram.org/botYOUR_TOKEN/getUpdates`

Look for `"chat":{"id": 123456789 ...}`. That number is your chat ID. The bot must not have a webhook set, or this address and the bot will not work.

### 3. Set the two values as environment variables

Never write the token into a file in this project and never paste it into a chat.

On Linux or a server, create a private file outside the project, for example `~/rss-bot.env`:

```
export TELEGRAM_BOT_TOKEN='paste-your-token-here'
export OWNER_CHAT_ID='123456789'
```

Then make it readable only by you: `chmod 600 ~/rss-bot.env`. Load it with `. ~/rss-bot.env` before running the bot.

On Windows, use Task Scheduler and set the two values in the task's environment, or use your own method for setting variables.

## Try it without Telegram

These commands send nothing and save nothing. They print what would be sent:

```
.venv/bin/python rss_bot.py --dry-run --feed https://www.comss.ru/club.php
.venv/bin/python rss_bot.py --dry-run
```

The first command previews one feed without saving it. The second previews every saved feed.

Run the offline tests:

```
.venv/bin/python -m unittest discover -s tests -v
```

## Running it for real

```
. ~/rss-bot.env
.venv/bin/python rss_bot.py
```

Every run does these steps in order: read new commands, check each saved feed, send new items. Replies to commands and items arrive in your chat.

## Scheduling (once an hour)

Add a line to your crontab (`crontab -e`). Adjust the paths:

```
0 * * * * . $HOME/rss-bot.env && cd /path/to/rss-telegram-bot && .venv/bin/python rss_bot.py >> $HOME/rss-bot.log 2>&1
```

Commands sent to the bot are read at the next run, so `/add` takes effect within the hour.

## Where to host it for free, and the limits

The Telegram bot and the translation are free. The hosting is the part with limits:

- Your own computer or a Raspberry Pi that stays on. Free. It only runs while the machine is on and connected.
- Oracle Cloud "Always Free" virtual machine. It can run the hourly schedule for free. Limits: you must sign up and pass an account check, and Oracle may stop instances that look idle (very low CPU use over a week). This bot uses very little, so it may be flagged. Check the current rules in Oracle's console before relying on it.
- PythonAnywhere free account. Not suitable for this. Its free plan allows only one scheduled task, and only once a day. Hourly checks need a paid plan.

## Limits of this first version

- Commands are read only at each run, so there is a delay of up to one hour.
- Items are not sent as pictures, only as text with the link.
- The free translation services can stop working. When that happens, items arrive in the original language with a note.
- A failed message is retried on the next run. A message that Telegram refuses every time will keep failing.
- Feeds are checked only as RSS or Atom feeds. Plain web pages without a feed are not supported.

## Running it hourly on GitHub Actions (free, no computer needed)

This repository already has a workflow, `.github/workflows/check.yml`. It runs the bot once every hour and then stops.

### 1. Add the two secrets (you do this yourself)

1. Open the repository on GitHub and go to **Settings → Secrets and variables → Actions**.
2. Choose **New repository secret** and add these two, one at a time:
   - Name `TELEGRAM_BOT_TOKEN`, value: the token from BotFather.
   - Name `OWNER_CHAT_ID`, value: your chat ID (the number from step 2 above).

Secret values are hidden on GitHub and never appear in the code or the logs. Do not put them in any file in this repository.

### 2. Test it once

Open the **Actions** tab, choose **Hourly RSS check**, then **Run workflow**. A green result means it ran. If the secrets are missing, the run finishes green but writes a warning saying they are not set, and nothing is checked.

### How the saved memory is kept

The feed list and the "already sent" memory are kept in the Actions cache (`state/bot_data.db`), not in the repository. The repository history therefore stays small. The cache is kept as long as it is used, and the hourly runs keep it in use. If it is ever lost, the feed list is lost too: send `/add` again for each feed.

### Things to know

- Scheduled runs on GitHub can start a few minutes late, or more when GitHub is busy. The hourly timing is not exact.
- The repository is public, so the run logs are public. They show the feed addresses being checked. They never show the token or your chat ID.
- Run the bot in one place only. If it also runs on your own computer, both read the same Telegram messages.
- GitHub turns off scheduled runs in a public repository after 60 days with no commits. To turn them back on, open the Actions tab and enable the workflow.
