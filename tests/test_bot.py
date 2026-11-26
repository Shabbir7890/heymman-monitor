import json
import os
import time
import unittest
from email.utils import formatdate
from unittest import mock

import requests

import bot

PAGE = """<html><body>
<table class="other"><tr><td ng-bind-html="999 | getAvailabilityServers:this"></td></tr></table>
<div class="servers_table_wrapper">
<table class="servers_table">
  <tr class="table_header">
    <th>PROCESSOR</th><th>CORES / THREADS</th><th>MEMORY (ECC)</th><th>STORAGE</th>
    <th>TRANSFER</th><th>PRICE</th><th>AVAILABILITY</th>
  </tr>
  <!--<tr><td>IVY BRIDGE<br/>4x E5-4657L v2</td><td>48c/96t</td><td>384GB</td>
  <td>2TB</td><td>100TB</td><td>$149/mo</td>
  <td ng-bind-html="427 | getAvailabilityServers:this"></td></tr>-->
  <tr><td>EPYC Zen 2<br/>2x 7702<br/></td><td>128c/256t @ 2.00GHz</td><td>1TB DDR4 ECC</td>
  <td>2TB Samsung 990 PRO NVMe<br/>PCI-E Gen3</td><td>100TB @ 1Gbps</td><td>$229/mo</td>
  <td ng-bind-html="475 | getAvailabilityServers:this"></td></tr>
  <tr><td>IVY BRIDGE<br/>2x E5-2640 v2</td><td>16c/32t @ 2.00GHz</td><td>192GB DDR3 ECC</td>
  <td>1TB Samsung EVO SSD's<br/>HP P420i (512MB) HW RAID</td><td>100TB @ 1Gbps</td><td>$44/mo</td>
  <td ng-bind-html="453 | getAvailabilityServers:this"></td></tr>
  <tr><td>BROADWELL<br/>2x E5-2699 v4</td><td>44c/88t</td><td>256GB</td><td>1TB &amp; more</td>
  <td>100TB @ 10Gbps<br/>Shared Port</td><td>$89/mo</td>
  <td ng-bind-html="477 | getAvailabilityServers:this"></td></tr>
</table></div></body></html>"""


def stock_json(**qty):
    """stock_json(s475="1") -> JSON like the live /script.php."""
    return json.dumps(
        [{"id": k[1:], "qty": v, "stockcontrol": "1"} for k, v in qty.items()]
    )


class FakeNotifier:
    def __init__(self, ok=True):
        self.ok = ok
        self.sent = []

    def send(self, text):
        self.sent.append(text)
        return self.ok


class ParseServersTest(unittest.TestCase):
    def test_parses_rows_and_skips_comments_and_other_tables(self):
        servers = bot.parse_servers(PAGE)
        self.assertEqual(list(servers), ["475", "453", "477"])
        self.assertEqual(servers["475"]["processor"], "EPYC Zen 2 / 2x 7702")
        self.assertEqual(servers["475"]["storage"], "2TB Samsung 990 PRO NVMe / PCI-E Gen3")
        self.assertEqual(servers["475"]["price"], "$229/mo")
        self.assertEqual(servers["477"]["storage"], "1TB & more")
        self.assertEqual(servers["477"]["transfer"], "100TB @ 10Gbps / Shared Port")

    def test_layout_change_raises(self):
        with self.assertRaises(bot.ParseError):
            bot.parse_servers("<html><body>Maintenance</body></html>")
        with self.assertRaises(bot.ParseError):
            bot.parse_servers(
                '<table class="servers_table"><tr><td>x</td>'
                '<td ng-bind-html="1 | getAvailabilityServers:this"></td></tr></table>'
            )


class ParseStockTest(unittest.TestCase):
    def test_matches_site_javascript_rule(self):
        data = json.dumps([
            {"id": "1", "qty": "2", "stockcontrol": "1"},   # qty > 0
            {"id": "2", "qty": "0", "stockcontrol": "1"},   # out of stock
            {"id": "3", "qty": "-4", "stockcontrol": "1"},  # oversold
            {"id": "4", "qty": "0", "stockcontrol": "0"},   # "0" is truthy in JS
            {"id": "5", "qty": "0", "stockcontrol": 0},     # numeric 0 is falsy
            {"id": "6", "qty": 0, "stockcontrol": False},
            {"id": 7, "qty": 3, "stockcontrol": 1},
        ])
        self.assertEqual(
            bot.parse_stock(data),
            {"1": True, "2": False, "3": False, "4": False,
             "5": True, "6": True, "7": True},
        )

    def test_invalid_payloads_raise(self):
        for bad in ("", "<html>error</html>", "[]", "{}", '[{"qty": "1"}]',
                    '[{"id": "1", "qty": "abc", "stockcontrol": "1"}]'):
            with self.assertRaises(bot.ParseError, msg=bad):
                bot.parse_stock(bad)


class MonitorTest(unittest.TestCase):
    def setUp(self):
        self.servers = bot.parse_servers(PAGE)
        self.notifier = FakeNotifier()
        self.monitor = bot.Monitor(self.notifier)

    def cycle(self, **qty):
        self.monitor.process(self.servers, bot.parse_stock(stock_json(**qty)))

    def test_startup_notifies_servers_already_in_stock(self):
        self.cycle(s475="1", s453="0", s477="0")
        self.assertEqual(len(self.notifier.sent), 1)
        msg = self.notifier.sent[0]
        self.assertIn("EPYC Zen 2 / 2x 7702", msg)
        self.assertIn("$229/mo", msg)
        self.assertIn("1TB DDR4 ECC", msg)
        self.assertIn("cart.php?a=add&amp;pid=475", msg)

    def test_no_repeat_while_in_stock(self):
        for _ in range(3):
            self.cycle(s475="1", s453="0", s477="0")
        self.assertEqual(len(self.notifier.sent), 1)

    def test_qty_change_while_in_stock_is_silent(self):
        self.cycle(s475="1")
        self.cycle(s475="5")
        self.assertEqual(len(self.notifier.sent), 1)

    def test_out_of_stock_is_silent_and_restock_notifies_again(self):
        self.cycle(s475="1")
        self.cycle(s475="0")
        self.assertEqual(len(self.notifier.sent), 1)
        self.cycle(s475="1")
        self.assertEqual(len(self.notifier.sent), 2)

    def test_newly_listed_server_in_stock_notifies(self):
        self.cycle(s475="0", s453="0", s477="0", s888="1")  # 888 not listed yet
        self.assertEqual(self.notifier.sent, [])
        page = PAGE.replace(
            "</table></div>",
            "<tr><td>NEW CPU</td><td>8c</td><td>64GB</td><td>1TB</td><td>10TB</td>"
            '<td>$9/mo</td><td ng-bind-html="888 | getAvailabilityServers:this"></td></tr>'
            "</table></div>",
        )
        self.servers = bot.parse_servers(page)
        self.cycle(s475="0", s453="0", s477="0", s888="1")
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertIn("NEW CPU", self.notifier.sent[0])

    def test_listed_server_missing_from_stock_json_is_unavailable(self):
        self.cycle(s999="1")
        self.assertEqual(self.notifier.sent, [])

    def test_failed_send_is_retried_next_cycle(self):
        self.notifier.ok = False
        self.cycle(s475="1")
        self.notifier.ok = True
        self.cycle(s475="1")
        self.cycle(s475="1")
        self.assertEqual(len(self.notifier.sent), 2)


class FakeResponse:
    def __init__(self, status=200, text="", headers=None, json_data=None):
        self.status_code = status
        self.text = text
        self.headers = headers or {}
        self._json = json_data

    def json(self):
        if self._json is None:
            raise ValueError("no json")
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class RunLoopTest(unittest.TestCase):
    def make_session(self, responses):
        session = mock.Mock()
        session.get.side_effect = responses
        return session

    def test_errors_never_change_state_and_loop_recovers(self):
        notifier = FakeNotifier()
        monitor = bot.Monitor(notifier)
        ok = [FakeResponse(text=PAGE), FakeResponse(text=stock_json(s475="1"))]
        session = self.make_session([
            *ok,                                            # cycle 1: in stock
            requests.ConnectionError("down"),               # cycle 2: network error
            FakeResponse(text="<html>oops</html>"),         # cycle 3: bad page
            FakeResponse(text=PAGE), FakeResponse(500),     # cycle 4: stock 500
            FakeResponse(text=PAGE), FakeResponse(text="not json"),  # cycle 5
            *ok,                                            # cycle 6: still in stock
        ])
        sleeps = []
        bot.run(20, monitor, session, sleep=sleeps.append, max_cycles=6)
        self.assertEqual(len(notifier.sent), 1)  # no duplicate after recovery
        self.assertEqual(monitor.state, {"475": True, "453": False, "477": False})
        self.assertEqual(sleeps[0], 20)
        self.assertEqual(sleeps[1:5], [40, 80, 160, 320])  # backoff on failures
        self.assertEqual(sleeps[5], 20)  # back to normal

    def test_retry_after_is_respected(self):
        session = self.make_session([FakeResponse(429, headers={"Retry-After": "120"})])
        sleeps = []
        bot.run(20, bot.Monitor(FakeNotifier()), session, sleep=sleeps.append, max_cycles=1)
        self.assertEqual(sleeps, [120])

    def test_unexpected_exception_does_not_kill_loop(self):
        session = self.make_session([RuntimeError("boom"), RuntimeError("boom")])
        sleeps = []
        bot.run(20, bot.Monitor(FakeNotifier()), session, sleep=sleeps.append, max_cycles=2)
        self.assertEqual(len(sleeps), 2)


class RetryAfterTest(unittest.TestCase):
    def test_values(self):
        self.assertEqual(bot.parse_retry_after("30", 5), 30)
        self.assertEqual(bot.parse_retry_after(None, 5), 5)
        self.assertEqual(bot.parse_retry_after("garbage", 5), 5)
        self.assertEqual(bot.parse_retry_after("999999", 5), bot.MAX_RETRY_AFTER)
        future = formatdate(time.time() + 90, usegmt=True)
        self.assertAlmostEqual(bot.parse_retry_after(future, 5), 90, delta=3)


class TelegramTest(unittest.TestCase):
    def make(self, responses):
        session = mock.Mock()
        session.post.side_effect = responses
        sleeps = []
        tg = bot.Telegram("TOKEN", "123", session=session, attempts=3, sleep=sleeps.append)
        return tg, session, sleeps

    def test_success(self):
        tg, session, sleeps = self.make([FakeResponse(200)])
        self.assertTrue(tg.send("hi"))
        payload = session.post.call_args.kwargs["json"]
        self.assertEqual(payload["chat_id"], "123")
        self.assertEqual(payload["parse_mode"], "HTML")
        self.assertEqual(sleeps, [])

    def test_retries_after_errors_and_honours_retry_after(self):
        tg, session, sleeps = self.make([
            requests.Timeout("slow"),
            FakeResponse(429, json_data={"ok": False, "parameters": {"retry_after": 7}}),
            FakeResponse(200),
        ])
        self.assertTrue(tg.send("hi"))
        self.assertEqual(sleeps, [2, 7])

    def test_gives_up_after_attempts(self):
        tg, session, sleeps = self.make([FakeResponse(502)] * 3)
        self.assertFalse(tg.send("hi"))
        self.assertEqual(session.post.call_count, 3)

    def test_client_error_is_not_retried(self):
        tg, session, sleeps = self.make([FakeResponse(400, text="chat not found")])
        self.assertFalse(tg.send("hi"))
        self.assertEqual(session.post.call_count, 1)


class StatusCommandTest(unittest.TestCase):
    NOW = 1_800_000_000

    def setUp(self):
        self.monitor = bot.Monitor(FakeNotifier())
        self.monitor.started = self.NOW - 30
        self.servers = bot.parse_servers(PAGE)
        self.tg = FakeNotifier()

    def snap(self, age=12, **qty):
        stock = bot.parse_stock(stock_json(**qty))
        self.monitor.snapshot = (self.servers, stock, self.NOW - age)

    def update(self, text="/status", chat=123, age=1, uid=1):
        return {"update_id": uid, "message": {
            "chat": {"id": chat}, "date": self.NOW - age, "text": text}}

    def test_lists_available_servers(self):
        self.snap(s475="1", s453="2", s477="0")
        text = bot.format_status(self.monitor, self.NOW)
        self.assertIn("2 of 3 servers available", text)
        self.assertIn("EPYC Zen 2 / 2x 7702", text)
        self.assertIn("$44/mo", text)
        self.assertIn("pid=453", text)
        self.assertNotIn("E5-2699", text)
        self.assertIn("Last check: 12s ago", text)

    def test_none_available(self):
        self.snap(s475="0")
        text = bot.format_status(self.monitor, self.NOW)
        self.assertIn("No servers available", text)
        self.assertIn("3 monitored", text)

    def test_before_first_check_and_after_failure(self):
        self.monitor.last_error = ("ConnectionError", self.NOW - 5)
        text = bot.format_status(self.monitor, self.NOW)
        self.assertIn("no check has succeeded yet", text)
        self.assertIn("ConnectionError", text)

    def test_long_list_is_truncated(self):
        servers = {str(i): {"processor": "X" * 60, "memory": "M", "storage": "S" * 40,
                            "price": "$1/mo"} for i in range(200)}
        self.monitor.snapshot = (servers, {k: True for k in servers}, self.NOW)
        text = bot.format_status(self.monitor, self.NOW)
        self.assertLess(len(text), 4096)
        self.assertIn("more", text)

    def test_replies_only_to_configured_chat_and_status_command(self):
        self.snap(s475="0")
        self.assertTrue(bot.handle_update(self.update(), self.monitor, self.tg, "123", self.NOW))
        self.assertTrue(bot.handle_update(self.update("/status@HeyBot"), self.monitor, self.tg,
                                          "123", self.NOW))
        self.assertFalse(bot.handle_update(self.update(chat=999), self.monitor, self.tg,
                                           "123", self.NOW))
        self.assertFalse(bot.handle_update(self.update("hello"), self.monitor, self.tg,
                                           "123", self.NOW))
        self.assertFalse(bot.handle_update(self.update(age=600), self.monitor, self.tg,
                                           "123", self.NOW))
        self.assertFalse(bot.handle_update({"update_id": 5, "edited_message": {}},
                                           self.monitor, self.tg, "123", self.NOW))
        self.assertEqual(len(self.tg.sent), 2)

    def test_wrong_chat_is_logged_with_its_id(self):
        with self.assertLogs("heymman", "WARNING") as logs:
            bot.handle_update(self.update(chat=-100555), self.monitor, self.tg, "123", self.NOW)
        self.assertIn("TELEGRAM_CHAT_ID=-100555", logs.output[0])
        self.assertEqual(self.tg.sent, [])

    def test_channel_post_and_whitespace_in_chat_id(self):
        self.snap(s475="0")
        upd = {"update_id": 1, "channel_post": {
            "chat": {"id": -100777, "type": "channel"}, "date": self.NOW, "text": "/status"}}
        self.assertTrue(bot.handle_update(upd, self.monitor, self.tg, " -100777 ", self.NOW))
        self.assertEqual(len(self.tg.sent), 1)

    def test_poll_loop_advances_offset_and_survives_errors(self):
        tg = mock.Mock()
        tg.get_updates.side_effect = [
            [self.update(uid=10, age=0), self.update("hi", uid=11, age=0)],
            requests.ConnectionError("down"),
            bot.RateLimited(9),
            [],
        ]
        sleeps = []
        with mock.patch("time.time", return_value=self.NOW):
            bot.poll_commands(tg, self.monitor, "123", sleep=sleeps.append, max_polls=4)
        offsets = [c.args[0] for c in tg.get_updates.call_args_list]
        self.assertEqual(offsets, [None, 12, 12, 12])
        self.assertEqual(tg.send.call_count, 1)
        self.assertEqual(sleeps, [10, 9])

    def test_run_records_snapshot_and_errors(self):
        session = mock.Mock()
        session.get.side_effect = [FakeResponse(text=PAGE),
                                   FakeResponse(text=stock_json(s475="1")),
                                   requests.ConnectionError("down")]
        bot.run(20, self.monitor, session, sleep=lambda s: None, max_cycles=2)
        self.assertEqual(len(self.monitor.snapshot[0]), 3)
        self.assertEqual(self.monitor.last_error[0], "ConnectionError")


@unittest.skipUnless(os.environ.get("LIVE_TEST"), "set LIVE_TEST=1 to hit the live site")
class LiveSiteTest(unittest.TestCase):
    def test_live_site_parses(self):
        session = requests.Session()
        session.headers["User-Agent"] = bot.USER_AGENT
        servers = bot.parse_servers(bot.fetch(session, bot.SITE_URL))
        stock = bot.parse_stock(bot.fetch(session, bot.STOCK_URL))
        self.assertGreater(len(servers), 5)
        for pid, spec in servers.items():
            self.assertTrue(spec["price"].startswith("$"), spec)
            self.assertIn("/mo", spec["price"])
        listed_in_json = [pid for pid in servers if pid in stock]
        self.assertGreater(len(listed_in_json), len(servers) // 2)


if __name__ == "__main__":
    unittest.main()
