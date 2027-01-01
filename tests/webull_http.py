"""FakeWebull behind the real Webull SDK: only requests.Session.send is replaced."""
import json
import tempfile
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

import requests

from tests.fake_webull import SdkError

HOSTS = {"sandbox": "api.sandbox.webull.com", "live": "api.webull.com"}


class HttpWebull:
    """Routes documented paths to a FakeWebull and records every HTTP request."""

    def __init__(self, api):
        self.api = api
        self.requests = []      # (host, method, path, body)
        self.before_reply = {}  # path -> called after Webull acted, before the reply is delivered

    def start(self, test):
        directory = tempfile.TemporaryDirectory()
        test.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        for item in (patch.object(requests.Session, "send", autospec=True, side_effect=self.send),
                     patch("webull_connection.Path.home", return_value=self.home)):
            item.start()
            test.addCleanup(item.stop)
        return self

    def paths(self, host=None):
        return [path for name, _, path, _ in self.requests if host in (None, name)]

    def placed(self):
        return [body["new_orders"][0] for _, _, path, body in self.requests if path == "/trading/orders/place"]

    def route(self, path, query, body):
        api, account = self.api, query.get("account_id") or body.get("account_id")
        token = {"token": "tok-abcdefghijkl", "expires": 9999999999999, "status": "NORMAL"}
        static = {"/openapi/config": {"token_check_enabled": True}, "/auth/tokens/create": token, "/auth/tokens/check": token}
        if path in static:
            return static[path]
        symbols = query.get("symbols", "").split(",")
        contract_filters = ("pagination_key", "option_symbols", "underlying_symbols", "option_type", "start_date",
                            "strike_price_gte", "strike_price_lte")
        return {
            "/trading/accounts/list": lambda: api.get_account_list(),
            "/trading/assets/balances/get": lambda: api.get_account_balance(account),
            "/trading/assets/positions/list": lambda: api.get_account_position(account),
            "/trading/instruments/options/contracts/list": lambda: api.list_option_contracts(
                **{key: query[key] for key in contract_filters if key in query}),
            "/market-data/options/snapshots/list": lambda: api.get_option_snapshot(symbols, query["category"]),
            "/market-data/stocks/snapshots/list": lambda: api.get_snapshot(symbols, query["category"]),
            "/market-data/stocks/depths/list": lambda: api.get_quotes(query["symbol"], query["category"], query["depth"]),
            "/trading/orders/preview": lambda: api.preview_order(account, body["new_orders"]),
            "/trading/orders/place": lambda: api.place_order(account, body["new_orders"]),
            "/trading/orders/cancel": lambda: api.cancel_order(account, body["client_order_id"]),
            "/trading/orders/get": lambda: api.get_order_detail(account, query["client_order_id"]),
            "/trading/orders/open-orders/list": lambda: api.list_order_open(account, query.get("pagination_key")),
            "/trading/orders/historical-orders/list": lambda: api.list_order_history(
                account, query["start_time"], query["end_time"], query.get("pagination_key")),
        }[path]().json()

    def send(self, session, request, **kwargs):
        url = urlsplit(request.url)
        body = json.loads(request.body) if request.body else {}
        self.requests.append((url.hostname, request.method, url.path, body))
        response = requests.Response()
        try:
            payload, response.status_code = self.route(url.path, dict(parse_qsl(url.query)), body), 200
        except SdkError as error:
            if error.http_status is None:
                raise requests.exceptions.ReadTimeout("no reply") from None
            payload, response.status_code = {"error_code": error.error_code, "message": "about ACCT99998888"}, error.http_status
        if url.path in self.before_reply:
            replacement = self.before_reply[url.path]()
            if replacement is not None:
                response.status_code, response._content = replacement
                return response
        response._content = json.dumps(payload).encode()
        return response
