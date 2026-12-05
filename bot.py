"""Telegram + Discord stock monitor for https://heymman.com/ bare metal servers.

How the site shows availability (checked against the live site):
- The homepage HTML has a table (class "servers_table") with one <tr> per
    server. The last cell holds the WHMCS product id in an Angular binding:
        <td ng-bind-html="475 | getAvailabilityServers:this"></td>
- The browser fetches /script.php, a JSON list of
        {"id": "475", "qty": "0", "stockcontrol": "1"}
    and script.js shows "ORDER NOW" when  qty > 0  or  !stockcontrol,
    otherwise "UNAVAILABLE". Ids missing from the JSON count as UNAVAILABLE.
This bot applies exactly the same rule.
"""

import email.utils
import html
import json
import logging
import os
import re
import signal
import sys
import threading
import time
from html.parser import HTMLParser

import requests

SITE_URL = "https://heymman.com/"
STOCK_URL = "https://heymman.com/script.php"
ORDER_URL = "https://support.heymman.com/cart.php?a=add&pid={pid}"
HTTP_TIMEOUT = (10, 20)  # (connect, read) seconds
MAX_BACKOFF = 600  # seconds
MAX_RETRY_AFTER = 3600  # never sleep longer than this for a Retry-After
USER_AGENT = "Mozilla/5.0 (compatible; heymman-stock-monitor/1.0)"

COLUMNS = ("processor", "cores", "memory", "storage", "transfer", "price")
ID_RE = re.compile(r"^\s*(\d+)\s*\|\s*getAvailabilityServers")

log = logging.getLogger("heymman")


class ParseError(Exception):
    pass


class RateLimited(Exception):
    def __init__(self, retry_after):
        super().__init__(f"rate limited, retry after {retry_after}s")
        self.retry_after = retry_after


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------


class _TableParser(HTMLParser):
    """Collects the rows of <table class="servers_table">.

    HTML comments are ignored by HTMLParser, so commented-out rows are skipped.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []  # list of (cells: list[str], product_id: str | None)
        self._in_table = False
        self._depth = 0
        self._cells = None
        self._cell = None
        self._pid = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "table":
            if self._in_table:
                self._depth += 1
            elif "servers_table" in (attrs.get("class") or "").split():
                self._in_table, self._depth = True, 0
            return
        if not self._in_table:
            return
        if tag == "tr":
            self._cells, self._pid = [], None
        elif tag in ("td", "th") and self._cells is not None:
            self._cell = []
            m = ID_RE.match(attrs.get("ng-bind-html") or "")
            if m:
                self._pid = m.group(1)
        elif tag == "br" and self._cell is not None:
            self._cell.append("\n")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if not self._in_table:
            return
        if tag == "table":
            if self._depth:
                self._depth -= 1
            else:
                self._in_table = False
        elif tag in ("td", "th") and self._cell is not None:
            self._cells.append(_clean("".join(self._cell)))
            self._cell = None
        elif tag == "tr" and self._cells is not None:
            self.rows.append((self._cells, self._pid))
            self._cells = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def _clean(text):
    lines = (" ".join(line.split()) for line in text.split("\n"))
    return " / ".join(line for line in lines if line)


def parse_servers(page_html):
    """Return {product_id: {processor, cores, memory, storage, transfer, price}}.

    Raises ParseError if the page does not look like the expected layout.
    """
    parser = _TableParser()
    parser.feed(page_html)
    parser.close()
    servers = {}
    for cells, pid in parser.rows:
        if pid is None:
            continue  # header row or a row without an availability cell
        if len(cells) < len(COLUMNS) + 1:
            raise ParseError(f"server row {pid} has {len(cells)} cells")
        servers[pid] = dict(zip(COLUMNS, cells))
    if not servers:
        raise ParseError("no server rows found (site layout changed?)")
    return servers


def _js_truthy(value):
    return value not in (None, False, 0, 0.0, "", [])


def parse_stock(text):
    """Return {product_id: available_bool} using the site's script.js rule."""
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ParseError(f"stock JSON invalid: {exc}") from None
    if not isinstance(data, list) or not data:
        raise ParseError("stock JSON is not a non-empty list")
    stock = {}
    for item in data:
        if not isinstance(item, dict) or "id" not in item:
            raise ParseError(f"unexpected stock entry: {item!r}")
        try:
            qty = float(item.get("qty") or 0)
        except (TypeError, ValueError):
            raise ParseError(f"bad qty in stock entry: {item!r}") from None
        stock[str(item["id"])] = qty > 0 or not _js_truthy(item.get("stockcontrol"))
    return stock


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------


def parse_retry_after(value, default):
    """Seconds to wait from a Retry-After header (delta-seconds or HTTP date)."""
    if not value:
        return default
    value = value.strip()
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return default
        if when is None:
            return default
        seconds = when.timestamp() - time.time()
    return max(1.0, min(seconds, MAX_RETRY_AFTER))


def fetch(session, url):
    resp = session.get(url, timeout=HTTP_TIMEOUT)
    if resp.status_code in (429, 503):
        raise RateLimited(parse_retry_after(resp.headers.get("Retry-After"), 60))
    resp.raise_for_status()
    return resp.text


# --------------------------------------------------------------------------
# Telegram & Discord Notifiers
# --------------------------------------------------------------------------


class Telegram:
    def __init__(self, token, chat_ids, session=None, attempts=5, sleep=time.sleep):
        self.api = f"https://api.telegram.org/bot{token}"
        self.url = f"{self.api}/sendMessage"
        self.chat_ids = list(chat_ids)
        self.session = session or requests.Session()
        self.attempts = attempts
        self.sleep = sleep

    def send(self, text, chat_id=None):
        """Send a message to one chat_id or all configured chat_ids."""
        targets = [chat_id] if chat_id is not None else self.chat_ids
        results = [self._send_one(text, target) for target in targets]
        return any(results)

    def _send_one(self, text, target_chat_id):
        payload = {
            "chat_id": target_chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        for attempt in range(1, self.attempts + 1):
            wait = min(2 ** attempt, 60)
            try:
                resp = self.session.post(self.url, json=payload, timeout=HTTP_TIMEOUT)
                if resp.status_code == 200:
                    return True
                if resp.status_code == 429:
                    try:
                        retry = resp.json()["parameters"]["retry_after"]
                    except (ValueError, KeyError, TypeError):
                        retry = None
                    wait = parse_retry_after(
                        str(retry) if retry else resp.headers.get("Retry-After"), wait
                    )
                elif 400 <= resp.status_code < 500:
                    log.error("Telegram rejected message for %s: %s %s",
                              target_chat_id, resp.status_code, resp.text[:300])
                    return False
                log.warning("Telegram HTTP %s (attempt %d/%d)",
                            resp.status_code, attempt, self.attempts)
            except requests.RequestException as exc:
                log.warning("Telegram request failed: %s (attempt %d/%d)",
                            type(exc).__name__, attempt, self.attempts)
            if attempt < self.attempts:
                self.sleep(wait)
        return False

    def get_updates(self, offset, timeout=50):
        """Long-poll Telegram for new messages. Raises on failure."""
        params = {"timeout": timeout, "allowed_updates": '["message","channel_post"]'}
        if offset is not None:
            params["offset"] = offset
        resp = self.session.get(
            f"{self.api}/getUpdates", params=params, timeout=(10, timeout + 15)
        )
        if resp.status_code == 429:
            try:
                retry = resp.json()["parameters"]["retry_after"]
            except (ValueError, KeyError, TypeError):
                retry = None
            raise RateLimited(parse_retry_after(str(retry) if retry else None, 30))
        if resp.status_code == 409:
            raise RuntimeError("getUpdates conflict: a webhook is set or another "
                               "instance of this bot is running")
        resp.raise_for_status()
        return resp.json().get("result") or []


class DiscordWebhook:
    def __init__(self, webhook_url, session=None, attempts=5, sleep=time.sleep):
        self.url = webhook_url
        self.session = session or requests.Session()
        self.attempts = attempts
        self.sleep = sleep

    def send_stock(self, pid, spec):
        order_link = ORDER_URL.format(pid=pid)
        payload = {
            "embeds": [
                {
                    "title": "🟢 Heymman server in stock",
                    "url": order_link,
                    "color": 0x2ECC71,
                    "fields": [
                        {"name": "CPU", "value": spec["processor"], "inline": False},
                        {"name": "Cores/Threads", "value": spec["cores"], "inline": True},
                        {"name": "Memory", "value": spec["memory"], "inline": True},
                        {"name": "Storage", "value": spec["storage"], "inline": True},
                        {"name": "Transfer", "value": spec["transfer"], "inline": True},
                        {"name": "Price", "value": f"**{spec['price']}**", "inline": True},
                        {"name": "Order", "value": f"[Order now]({order_link})", "inline": False},
                    ],
                }
            ]
        }
        for attempt in range(1, self.attempts + 1):
            wait = min(2 ** attempt, 60)
            try:
                resp = self.session.post(self.url, json=payload, timeout=HTTP_TIMEOUT)
                if resp.status_code in (200, 204):
                    return True
                if resp.status_code == 429:
                    try:
                        retry = resp.json().get("retry_after")
                    except ValueError:
                        retry = None
                    wait = parse_retry_after(
                        str(retry) if retry else resp.headers.get("Retry-After"), wait
                    )
                elif 400 <= resp.status_code < 500:
                    log.error("Discord rejected webhook: %s %s",
                              resp.status_code, resp.text[:300])
                    return False
                log.warning("Discord HTTP %s (attempt %d/%d)",
                            resp.status_code, attempt, self.attempts)
            except requests.RequestException as exc:
                log.warning("Discord request failed: %s (attempt %d/%d)",
                            type(exc).__name__, attempt, self.attempts)
            if attempt < self.attempts:
                self.sleep(wait)
        return False


class MultiNotifier:
    def __init__(self, telegram, discord=None):
        self.telegram = telegram
        self.discord = discord

    def send_stock(self, pid, spec):
        results = [self.telegram.send(format_message(pid, spec))]
        if self.discord is not None:
            results.append(self.discord.send_stock(pid, spec))
        return any(results)


def format_message(pid, spec):
    e = html.escape
    return (
        "🟢 <b>Heymman server in stock</b>\n\n"
        f"<b>CPU:</b> {e(spec['processor'])}\n"
        f"<b>Cores/Threads:</b> {e(spec['cores'])}\n"
        f"<b>Memory:</b> {e(spec['memory'])}\n"
        f"<b>Storage:</b> {e(spec['storage'])}\n"
        f"<b>Transfer:</b> {e(spec['transfer'])}\n"
        f"<b>Price:</b> {e(spec['price'])}\n\n"
        f'<a href="{e(ORDER_URL.format(pid=pid))}">Order now</a>'
    )


# --------------------------------------------------------------------------
# Monitor
# --------------------------------------------------------------------------


class Monitor:
    def __init__(self, notifier):
        self.notifier = notifier
        self.state = {}  # product_id -> True if available and already notified
        self.snapshot = None  # (servers, stock, unix time of check)
        self.last_error = None  # (message, unix time) of the latest failed check
        self.started = time.time()

    def process(self, servers, stock):
        """Compare a successful snapshot to the previous one and notify."""
        new_state = {}
        for pid, spec in servers.items():
            available = stock.get(pid, False)
            already = self.state.get(pid, False)
            if available and not already:
                log.info("Available: %s %s %s", pid, spec["processor"], spec["price"])
                available = self.notifier.send_stock(pid, spec)
            new_state[pid] = available
        self.state = new_state


def check_once(session, monitor):
    servers = parse_servers(fetch(session, SITE_URL))
    stock = parse_stock(fetch(session, STOCK_URL))
    monitor.process(servers, stock)
    monitor.snapshot = (servers, stock, time.time())
    monitor.last_error = None
    in_stock = sum(1 for pid in servers if stock.get(pid))
    log.info("Checked %d servers, %d in stock", len(servers), in_stock)


def run(interval, monitor, session, sleep=time.sleep, max_cycles=None):
    failures = 0
    cycles = 0
    while max_cycles is None or cycles < max_cycles:
        cycles += 1
        delay = interval
        try:
            check_once(session, monitor)
            failures = 0
        except RateLimited as exc:
            delay = max(interval, exc.retry_after)
            monitor.last_error = ("site rate limit", time.time())
            log.warning("Site rate limit hit, waiting %.0fs", delay)
        except (requests.RequestException, ParseError) as exc:
            failures += 1
            delay = min(interval * 2 ** min(failures, 10), MAX_BACKOFF)
            monitor.last_error = (type(exc).__name__, time.time())
            log.warning("Check failed (%s: %s); retrying in %.0fs",
                        type(exc).__name__, exc, delay)
        except Exception as exc:
            failures += 1
            delay = min(interval * 2 ** min(failures, 10), MAX_BACKOFF)
            monitor.last_error = (type(exc).__name__, time.time())
            log.exception("Unexpected error; retrying in %.0fs", delay)
        sleep(delay)


# --------------------------------------------------------------------------
# /status command
# --------------------------------------------------------------------------

STATUS_MAX_CHARS = 3800  # Telegram's limit is 4096
COMMAND_MAX_AGE = 120  # ignore commands older than this (sent while bot was down)


def _ago(seconds):
    seconds = int(max(0, seconds))
    if seconds < 90:
        return f"{seconds}s ago"
    if seconds < 5400:
        return f"{seconds // 60}m ago"
    return f"{seconds // 3600}h {seconds % 3600 // 60}m ago"


def format_status(monitor, now=None):
    now = time.time() if now is None else now
    e = html.escape
    snapshot, error = monitor.snapshot, monitor.last_error
    if snapshot is None:
        lines = [f"⏳ Bot is running (started {_ago(now - monitor.started)}), "
                 "but no check has succeeded yet."]
    else:
        servers, stock, checked = snapshot
        available = [(pid, spec) for pid, spec in servers.items() if stock.get(pid)]
        if available:
            lines = [f"🟢 <b>{len(available)} of {len(servers)} servers available</b>", ""]
            for i, (pid, spec) in enumerate(available):
                line = (f"• {e(spec['processor'])}, {e(spec['memory'])}, "
                        f"{e(spec['storage'])}: <b>{e(spec['price'])}</b> "
                        f'<a href="{e(ORDER_URL.format(pid=pid))}">order</a>')
                if sum(len(x) + 1 for x in lines) + len(line) > STATUS_MAX_CHARS:
                    lines.append(f"…and {len(available) - i} more")
                    break
                lines.append(line)
        else:
            lines = [f"🔴 <b>No servers available</b> ({len(servers)} monitored)"]
        lines += ["", f"Last check: {_ago(now - checked)}"]
    if error is not None:
        lines.append(f"⚠️ Latest check failed {_ago(now - error[1])} ({e(error[0])}); "
                     "retrying automatically.")
    return "\n".join(lines)


def handle_update(update, monitor, telegram, admin_chat_ids, now=None):
    """Reply to /status from authorized admin chat(s). Everything else is ignored."""
    now = time.time() if now is None else now
    msg = update.get("message") or update.get("channel_post") or {}
    words = (msg.get("text") or "").split()
    if not words or not words[0].startswith("/"):
        return False
    command = words[0].split("@")[0].lower()
    chat = msg.get("chat") or {}
    sender_chat_id = str(chat.get("id"))
    if sender_chat_id not in admin_chat_ids:
        log.warning("Ignored %s from chat id %s (%s); allowed admin IDs: %s",
                    command, sender_chat_id, chat.get("type"), admin_chat_ids)
        return False
    if now - msg.get("date", 0) > COMMAND_MAX_AGE:
        log.info("Ignored old %s (sent %s)", command, _ago(now - msg.get("date", 0)))
        return False
    if command != "/status":
        return False
    if telegram.send(format_status(monitor, now), chat_id=sender_chat_id):
        log.info("Replied to /status in %s", sender_chat_id)
    return True


def poll_commands(telegram, monitor, admin_chat_ids, sleep=time.sleep, max_polls=None):
    offset = None
    failures = 0
    polls = 0
    while max_polls is None or polls < max_polls:
        polls += 1
        try:
            for update in telegram.get_updates(offset):
                offset = update["update_id"] + 1
                log.info("Telegram update received")
                handle_update(update, monitor, telegram, admin_chat_ids)
            failures = 0
        except RateLimited as exc:
            sleep(exc.retry_after)
        except Exception as exc:
            failures += 1
            delay = min(5 * 2 ** min(failures, 6), 300)
            log.warning("Command polling failed (%s); retrying in %ds",
                        exc if isinstance(exc, RuntimeError) else type(exc).__name__,
                        delay)
            sleep(delay)


def _parse_id_list(raw):
    return [item.strip() for item in raw.split(",") if item.strip()]


def main():
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_ids = _parse_id_list(os.environ.get("TELEGRAM_CHAT_ID", ""))
    if not token or not chat_ids:
        log.error("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set")
        sys.exit(1)

    admin_raw = os.environ.get("TELEGRAM_ADMIN_CHAT_ID", "").strip()
    admin_chat_ids = set(_parse_id_list(admin_raw)) if admin_raw else set(chat_ids)

    discord_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    discord = DiscordWebhook(discord_url) if discord_url else None

    try:
        interval = float(os.environ.get("POLL_INTERVAL") or 20)
    except ValueError:
        log.error("POLL_INTERVAL must be a number of seconds")
        sys.exit(1)
    interval = max(interval, 5.0)

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    notifier = MultiNotifier(Telegram(token, chat_ids), discord=discord)
    monitor = Monitor(notifier)

    threading.Thread(
        target=poll_commands,
        args=(Telegram(token, chat_ids), monitor, admin_chat_ids),
        name="commands",
        daemon=True,
    ).start()

    log.info(
        "Monitoring %s every %.0fs; Telegram targets=%s, Admin IDs=%s, Discord=%s",
        SITE_URL, interval, chat_ids, sorted(admin_chat_ids), bool(discord)
    )
    run(interval, monitor, session)


if __name__ == "__main__":
    main()
