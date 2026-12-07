# Instant check button (Cloudflare Worker)

With this Worker, a button tap or a message to the bot starts the feed check within about a minute,
instead of waiting for the next scheduled check. The Worker is only a relay: it gets the Telegram
message, answers at once, and starts the check workflow in the repository `dealpulse-feed`.

The code is in `worker/worker.js`. Nothing in the code holds a secret: the values are added in the
Cloudflare settings.

## Names used

Worker name: `dealpulse-bot`

Worker variables (plain values):
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_WEBHOOK_SECRET`
- `OWNER_CHAT_ID`

Worker secret:
- `GH_DISPATCH_TOKEN`

Keep the values only in Cloudflare. Do not put them in the repository, in GitHub secrets, or in chat.

## The 5 steps

1. Create a free Cloudflare account, open Workers and Pages, and create a Worker named `dealpulse-bot`.
2. Open the code editor of `dealpulse-bot`, replace the sample code with the whole content of `worker/worker.js`, and press Deploy.
3. In the Worker settings, add the three variables `TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET` and `OWNER_CHAT_ID`.
4. Create a GitHub fine-grained token that can access only the repository `dealpulse-feed`, with the Actions permission set to Read and write. Add it to the Worker as the secret `GH_DISPATCH_TOKEN`.
5. Open the connect address once in the browser: the Worker address, then `/setup?key=`, then the value of `TELEGRAM_WEBHOOK_SECRET`. The page must say `Connected`.

After that, a button tap or a message from the owner starts a check. The bot replies with "استلمت" at once, and the feed results come within about a minute.

## What the Worker does

- Accepts Telegram updates only when the secret header matches `TELEGRAM_WEBHOOK_SECRET`.
- Handles updates from the owner (`OWNER_CHAT_ID`) only. Everyone else gets no answer.
- Starts the check workflow `check.yml` on the `main` branch and passes the update to it.

## Limits

- If the Worker is not connected (step 5), the bot falls back to the scheduled check every 5 minutes.
- If the GitHub token expires or is removed, the Worker sends a short "try again later" message. Create a new token and add it as `GH_DISPATCH_TOKEN`.
- The scheduled check keeps working without the Worker.
