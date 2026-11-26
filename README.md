# heymman-monitor

A small Telegram bot that checks [heymman.com](https://heymman.com/) every 20 seconds and messages you when a bare metal server comes **in stock**.

- You get a message when a server becomes available, and when a newly listed server is already in stock.
- Servers that are already in stock when the bot starts are reported once.
- The same server is not reported again while it stays in stock. If it sells out and comes back, you get a new message.
- Price changes, spec changes and servers going out of stock are not reported.
- Each message lists the CPU, cores/threads, memory, storage, transfer, monthly price and an **Order now** link.

## /status command

Send `/status` to the bot at any time to check it's alive. It replies with every server in stock right now (specs, price, order link), or **No servers available**, plus how long ago the last check ran. If the latest check failed, a warning line says so.

- Only messages from `TELEGRAM_CHAT_ID` get a reply. Everyone else is ignored.
- Commands older than 2 minutes, such as ones sent while the dyno was restarting, are ignored.
- The bot uses long polling (`getUpdates`), so no webhook or web dyno is needed. Run only **one** copy of the bot per token, because Telegram allows only one `getUpdates` poller at a time.

State is kept in memory in a Python dictionary, with no database. After a dyno restart (Heroku restarts dynos at least once a day) you may get duplicate messages for servers that are still in stock.

## How availability is detected

The homepage lists every server in `<table class="servers_table">`. The last cell of each row holds the WHMCS product ID:

```html
<td ng-bind-html="475 | getAvailabilityServers:this"></td>
```

The page then loads `https://heymman.com/script.php`, a JSON list such as `{"id": "475", "qty": "0", "stockcontrol": "1"}`, and `script.js` shows **ORDER NOW** when `qty > 0` or `!stockcontrol`, and **UNAVAILABLE** otherwise.

The bot downloads both, using one light request each per cycle, and applies the same rule. It reads specs and prices from the table and builds the order link as `https://support.heymman.com/cart.php?a=add&pid=<id>`, the same link the site's button uses. Commented-out rows in the HTML are ignored.

## Reliability

- Requests time out after 10 s (connect) and 20 s (read).
- A failed fetch, an HTTP error, a changed page layout or invalid JSON skips that cycle. **Failures never count as stock changes**, so the stored state stays the same.
- After consecutive failures the bot waits longer each time (40 s, 80 s and so on, up to 10 min). When the site works again it goes back to the normal interval on its own.
- On HTTP 429 or 503 from the site, the bot waits as long as `Retry-After` asks (at most 1 h).
- A failed Telegram message is retried up to 5 times, and Telegram's `retry_after` is respected. If every attempt fails, the server is not marked as notified, so the next cycle tries again.

## Configuration

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | yes | | Token from [@BotFather](https://t.me/BotFather) |
| `TELEGRAM_CHAT_ID` | yes | | Chat that receives messages |
| `POLL_INTERVAL` | no | `20` | Seconds between checks (minimum 5) |

**Getting the chat ID:** send any message to your bot, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `message.chat.id`.

## Deploy to Heroku

Heroku has no free dynos. A worker dyno is billed. The cheapest option is an **Eco** dyno (shared monthly hours, and it never sleeps for workers) or a **Basic** dyno. No add-ons or database are needed.

Using the Heroku CLI:

```bash
heroku login
git clone https://github.com/Shabbir7890/heymman-monitor.git
cd heymman-monitor

heroku create your-app-name            # creates the app (no dyno runs yet)
heroku config:set TELEGRAM_BOT_TOKEN=123456:ABC... TELEGRAM_CHAT_ID=123456789
heroku config:set POLL_INTERVAL=20     # optional

git push heroku main                   # build
heroku ps:type worker=eco              # or basic: choose your dyno type
heroku ps:scale worker=1               # start the bot (web=0 — there is no web process)
heroku logs --tail                     # watch it run
```

From the dashboard instead: create an app, then under **Deploy** connect GitHub, choose this repository and deploy the `main` branch. Under **Settings → Config Vars** add the variables above. Under **Resources** turn on the `worker` dyno.

To stop the bot: `heroku ps:scale worker=0`.

## Run locally

```bash
python -m venv .venv && . .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                             # fill in your values
export $(grep -v '^#' .env | xargs)              # or set the variables yourself
python -u bot.py
```

## Tests

```bash
python -m unittest -v                  # offline tests
LIVE_TEST=1 python -m unittest -v      # also parses the live site
```

## Files

- `bot.py`: the whole bot (fetching, parsing, state, Telegram)
- `tests/test_bot.py`: unit tests and an optional live-site test
- `Procfile`: `worker: python -u bot.py`
- `requirements.txt`: only `requests`
- `.python-version`: Python version for Heroku
- `app.json`: Heroku app manifest
