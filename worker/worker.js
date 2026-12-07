// Instant button for the DealPulse Telegram bot: a Cloudflare Worker that receives Telegram updates
// and starts the check workflow in the GitHub repository at once.
//
// Settings are read only from the Worker's environment, never from this file:
//   TELEGRAM_BOT_TOKEN       the bot token from BotFather
//   TELEGRAM_WEBHOOK_SECRET  a random word that Telegram sends back with every update
//   OWNER_CHAT_ID            the only chat (the owner) that gets answers
//   GH_DISPATCH_TOKEN        a GitHub fine-grained token for this repository, Actions: read and write
//
// Only error type names are logged, never tokens or message text.

const REPO = "miraxd-max/dealpulse-feed";
const WORKFLOW = "check.yml";

const TEXT_RECEIVED = "استلمت، هرد عليك خلال دقيقة";
const TEXT_TAP_RECEIVED = "استلمت، جاري التنفيذ";
const TEXT_START_FAILED = "ما قدرت أبدأ الفحص الآن. حاول بعد قليل.";

class TelegramError extends Error {
  constructor() {
    super("telegram call failed");
    this.name = "TelegramError";
  }
}

class DispatchError extends Error {
  constructor() {
    super("workflow start failed");
    this.name = "DispatchError";
  }
}

function plainResponse(body, status = 200) {
  return new Response(body, {
    status,
    headers: { "Content-Type": "text/plain; charset=utf-8" },
  });
}

// Compares two strings in the same time whatever the difference, so the secret cannot be guessed letter by letter.
function sameText(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

function ownerId(env) {
  return String(env.OWNER_CHAT_ID || "").trim();
}

// A message counts when its chat is the owner's; a button tap counts when the owner pressed it.
function isOwnerUpdate(update, owner) {
  if (!owner) return false;
  if (update.callback_query) {
    return String(update.callback_query.from?.id ?? "") === owner;
  }
  if (update.message) {
    return String(update.message.chat?.id ?? "") === owner;
  }
  return false;
}

async function callTelegram(env, method, payload) {
  const url = `https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/${method}`;
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  let data = null;
  try {
    data = await res.json();
  } catch (_) {
    data = null;
  }
  if (!res.ok || !data || data.ok !== true) throw new TelegramError();
  return data;
}

// Starts the check workflow on main and passes the update as one text input.
// GitHub answers 204 when the run was queued.
async function startCheck(env, update) {
  const res = await fetch(
    `https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW}/dispatches`,
    {
      method: "POST",
      headers: {
        Authorization: `Bearer ${env.GH_DISPATCH_TOKEN}`,
        Accept: "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
        "User-Agent": "dealpulse-bot",
      },
      body: JSON.stringify({ ref: "main", inputs: { update: JSON.stringify(update) } }),
    },
  );
  if (res.status !== 204) throw new DispatchError();
}

async function handleUpdate(env, update) {
  const owner = ownerId(env);
  if (!isOwnerUpdate(update, owner)) return; // other people get no answer at all

  if (update.callback_query) {
    try {
      await callTelegram(env, "answerCallbackQuery", {
        callback_query_id: update.callback_query.id,
        text: TEXT_TAP_RECEIVED,
      });
    } catch (err) {
      console.log("answer not sent:", err.name);
    }
  } else {
    try {
      await callTelegram(env, "sendMessage", { chat_id: owner, text: TEXT_RECEIVED });
    } catch (err) {
      console.log("receipt not sent:", err.name);
    }
  }

  try {
    await startCheck(env, update);
  } catch (err) {
    console.log("check not started:", err.name);
    try {
      await callTelegram(env, "sendMessage", { chat_id: owner, text: TEXT_START_FAILED });
    } catch (_) {
      // Nothing more to do: Telegram is not reachable, and the error type is already logged.
    }
  }
}

async function handleTelegramPost(request, env) {
  const given = request.headers.get("X-Telegram-Bot-Api-Secret-Token") || "";
  if (!env.TELEGRAM_WEBHOOK_SECRET || !sameText(given, env.TELEGRAM_WEBHOOK_SECRET)) {
    return plainResponse("Forbidden", 403);
  }
  try {
    const update = await request.json();
    if (update && typeof update === "object") {
      await handleUpdate(env, update);
    }
  } catch (err) {
    console.log("update not handled:", err && err.name ? err.name : "Error");
  }
  // Always 200 once the secret is right, so Telegram does not resend the update again and again.
  return plainResponse("OK", 200);
}

// Opened once in the browser after Deploy. Connects Telegram to this Worker's address.
async function handleSetup(request, env) {
  const url = new URL(request.url);
  const key = url.searchParams.get("key") || "";
  if (!env.TELEGRAM_WEBHOOK_SECRET || !sameText(key, env.TELEGRAM_WEBHOOK_SECRET)) {
    return plainResponse("Not connected", 403);
  }
  try {
    await callTelegram(env, "setWebhook", {
      url: url.origin + "/",
      secret_token: env.TELEGRAM_WEBHOOK_SECRET,
      allowed_updates: ["message", "callback_query"],
      drop_pending_updates: false,
    });
    return plainResponse("Connected");
  } catch (err) {
    console.log("setup failed:", err.name);
    return plainResponse("Not connected");
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/setup") {
      return handleSetup(request, env);
    }
    if (request.method === "POST" && url.pathname === "/") {
      return handleTelegramPost(request, env);
    }
    return plainResponse("Not found", 404);
  },
};
