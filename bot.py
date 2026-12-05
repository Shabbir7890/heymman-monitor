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

    def __init
