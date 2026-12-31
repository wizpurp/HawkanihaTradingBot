"""Run the diagnostic through the real Webull SDK with only HTTP mocked.

Skipped when the optional SDK (requirements-webull.txt) is not installed.
Response bodies are illustrative; they do not prove Webull's real schemas.
"""
import contextlib
import importlib.util
import io
import json
import logging
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import requests

import webull_connection
from broker_connection import BrokerGateway
from webull_broker import WebullAccount
from webull_option_order import build_limit_option_order

ACCOUNT, INTERNAL, CASH = "ACCT99998888", "INTERNALID1234", "98765.43"


@unittest.skipUnless(importlib.util.find_spec("webull"), "Webull SDK not installed")
class WebullSdkContractTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.token_status = "NORMAL"
        self.overrides = {}
        # The SDK installs handlers on its own global logger.
        log = logging.getLogger("webull.core")
        handlers, level = log.handlers[:], log.level
        self.addCleanup(log.setLevel, level)
        self.addCleanup(log.handlers.__setitem__, slice(None), handlers)

    def send(self, session, request, **kwargs):
        url = urlsplit(request.url)
        self.calls.append((request.method, url.scheme, url.hostname, url.path, request.body))
        token = {"token": "tok-abcdefghijkl", "expires": 9999999999999, "status": self.token_status}
        status, body = self.overrides.get(url.path) or (200, {
            "/openapi/config": {"token_check_enabled": True},
            "/auth/tokens/create": token,
            "/auth/tokens/check": token,
            "/trading/accounts/list": [
                {"account_id": INTERNAL, "account_number": ACCOUNT, "account_type": "CASH"}],
            "/trading/assets/balances/get": {"total_cash": CASH},
            "/trading/assets/positions/list": [],
            "/market-data/stocks/bars/list": [],
        }[url.path])
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(body).encode()
        return response

    def run_main(self, *args, account=ACCOUNT, **extra):
        environ = {"WEBULL_SANDBOX_APP_KEY": "appkey-123456789",
                   "WEBULL_SANDBOX_APP_SECRET": "appsecret-123456789",
                   "WEBULL_SANDBOX_ACCOUNT_NUMBER": account, **extra}
        out, err = io.StringIO(), io.StringIO()
        previous = os.getcwd()
        with tempfile.TemporaryDirectory() as directory:
            os.chdir(directory)
            try:
                with patch.dict(os.environ, environ), patch("dotenv.load_dotenv"), \
                        patch.object(requests.Session, "send", autospec=True, side_effect=self.send), \
                        patch("webull_connection.Path.home", return_value=Path(directory)), \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = webull_connection.main(list(args))
                self.files = [p.name for p in Path(directory).iterdir()]
            finally:
                os.chdir(previous)
        for private in (ACCOUNT, INTERNAL, CASH, "appsecret-123456789"):
            self.assertNotIn(private, out.getvalue() + err.getvalue())
        self.assertEqual(self.files, [".hawkaniha-webull"])  # No SDK log files.
        return code, out.getvalue(), err.getvalue()

    def paths(self):
        return [call[3] for call in self.calls]

    def test_output_is_clean_json_and_authenticates_once(self):
        code, out, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["balance_response_shape"], {"total_cash": "str"})
        self.assertEqual(self.paths(), [
            "/openapi/config", "/auth/tokens/create", "/trading/accounts/list",
            "/trading/assets/balances/get", "/trading/assets/positions/list"])
        self.assertEqual({call[1:3] for call in self.calls}, {("https", "api.sandbox.webull.com")})

    def test_http_error_keeps_status_but_not_account_details(self):
        self.overrides["/trading/assets/balances/get"] = (
            403, {"error_code": "FORBIDDEN", "message": "account " + ACCOUNT})
        code, out, err = self.run_main()
        self.assertEqual((code, out), (1, ""))
        self.assertIn("HTTP 403, FORBIDDEN", err)

    def test_sdk_http_debug_does_not_leak(self):
        self.assertEqual(self.run_main(WEBULL_API_DEBUG="sdk")[0], 0)

    def test_blank_account_number_lists_accounts_only(self):
        code, out, _ = self.run_main(account="")
        self.assertEqual(code, 0)
        self.assertNotIn("selected_account", json.loads(out))
        self.assertNotIn("/trading/assets/balances/get", self.paths())

    def test_unapproved_2fa_is_explained(self):
        self.token_status = "PENDING"
        with patch("webull.core.client.ApiClient.get_token_check_duration_seconds", return_value=0):
            code, _, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("approve the 2FA request", err)

    def test_rejected_credentials_report_status(self):
        self.overrides["/openapi/config"] = (401, {"error_code": "UNAUTHORIZED", "message": "x"})
        code, _, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("initialization failed (HTTP 401, UNAUTHORIZED)", err)

    def test_spy_bars_request(self):
        self.assertEqual(self.run_main("--stock-data")[0], 0)
        self.assertEqual(json.loads(self.calls[-1][4]),
                         {"symbols": ["SPY"], "category": "US_ETF", "timespan": "M1", "count": 1})

    def test_adapter_requests_through_the_real_sdk(self):
        """Every SDK method the broker adapter uses, checked at the HTTP boundary."""
        call, put = "SPY301220C00700000", "SPY301220P00700000"
        contracts = [{"symbol": s, "status": "LISTING", "tradable_status": "OC", "root_symbol": "SPY", "underlying_symbol": "SPY",
                      "expiration_date": "2030-12-20", "option_type": kind, "strike_price": "700", "multiplier": "100"}
                     for s, kind in ((call, "CALL"), (put, "PUT"))]
        bars = {"result": [{"symbol": "SPY", "result": []}]}
        self.overrides = {path: (200, body) for path, body in {
            "/trading/accounts/list": [{"account_id": INTERNAL, "account_number": ACCOUNT, "account_class": "INDIVIDUAL_CASH"}],
            "/trading/assets/balances/get": {"account_currency_assets": [{"currency": "USD", "option_buying_power": "300"}]},
            "/trading/instruments/options/contracts/list": {"data": contracts},
            "/market-data/options/snapshots/list": [{"symbol": s, "price": "0.29", "bid": "0.28", "ask": "0.30",
                                                     "quote_time": "1"} for s in (call, put)],
            "/market-data/stocks/snapshots/list": [{"symbol": "SPY", "price": "700"}],
            "/market-data/stocks/depths/list": {"symbol": "SPY", "quote_time": "1", "bids": [{"price": "1"}], "asks": [{"price": "2"}]},
            "/market-data/stocks/bars/list": bars,
            "/trading/orders/preview": {"estimated_cost": "30.1", "estimated_transaction_fee": "0.1"},
        }.items()}
        placed = {}

        def send(session, request, **kwargs):
            path = urlsplit(request.url).path
            body = json.loads(request.body) if request.body else {}
            if path == "/trading/orders/place":
                placed.update(body["new_orders"][0], account=body["account_id"], category=request.headers["category"])
            order = dict(placed, status="FILLED", total_quantity="1", filled_quantity="1", filled_price="0.30")
            self.overrides.update({
                "/trading/orders/place": (200, {"client_order_id": placed.get("client_order_id")}),
                "/trading/orders/cancel": (200, {}),
                "/trading/orders/get": (200, {"orders": [order]}),
                "/trading/orders/open-orders/list": (200, {"data": []}),
                "/trading/orders/historical-orders/list": (200, {"data": [{"orders": [order]}]})})
            return self.send(session, request, **kwargs)

        connection = WebullAccount("sandbox", ACCOUNT, "appsecret-123456789", "appkey-123456789")
        gateway = BrokerGateway()
        orders = "/accounts/{account}/orders"
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(requests.Session, "send", autospec=True, side_effect=send), \
                patch("webull_connection.Path.home", return_value=Path(directory)), patch("time.sleep"):
            get = lambda path, **params: gateway.request(connection, "GET", path, params=params).json()
            self.assertEqual(gateway.account(connection)["error"], None)
            self.assertEqual(get("/accounts/{account}/positions"), {"positions": "null"})
            self.assertEqual(len(get("/markets/quotes", symbols="SPY," + call)["quotes"]["quote"]), 2)
            self.assertEqual(get("/markets/options/expirations", symbol="SPY")["expirations"]["date"], ["2030-12-20"])
            self.assertEqual(len(get("/markets/options/chains", symbol="SPY", expiration="2030-12-20")["options"]["option"]), 2)
            get("/markets/history", symbol="SPY", start="2026-01-01", end="2026-01-02")
            get("/markets/timesales", symbol="SPY", start="2026-01-01 04:00", end="2026-01-01 05:00")
            order = gateway.request(connection, "POST", orders, data={
                "class": "option", "option_symbol": call, "side": "buy_to_open", "quantity": "1", "price": 0.3}).json()["order"]
            self.assertEqual((order["status"], order["avg_fill_price"], order["option_symbol"]), ("filled", 0.3, call))
            self.assertEqual(len(get(orders)["orders"]["order"]), 1)
            self.assertEqual(gateway.request(connection, "DELETE", f"{orders}/{order['id']}").status_code, 200)
        self.assertEqual((placed["account"], placed["category"], placed["limit_price"]), (INTERNAL, "US_OPTION", "0.30"))
        self.assertEqual({call[1:3] for call in self.calls}, {("https", "api.sandbox.webull.com")})

    def test_option_payload_fits_sdk_request(self):
        """Builds the SDK request object only; nothing is sent."""
        from webull.trade.request.v3.place_order_request import PlaceOrderRequest
        order = build_limit_option_order(
            "SPY270104C00723000", intent="BUY_TO_OPEN", quantity=1, limit_price="0.29",
            client_order_id="entry123", max_cost="30", estimated_fees="0.10", today=date(2027, 1, 4))
        request = PlaceOrderRequest()
        request.set_new_orders([order])
        request.add_custom_headers_from_order([order])
        self.assertEqual(request.get_headers()["category"], "US_OPTION")
        self.assertEqual(request.get_body_params()["new_orders"], [order])


if __name__ == "__main__":
    unittest.main()
