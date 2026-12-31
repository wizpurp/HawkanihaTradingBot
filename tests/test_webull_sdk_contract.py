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
