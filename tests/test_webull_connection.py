import unittest
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from webull_connection import (WebullConnectionError, WebullReadOnlyGateway,
                               resolve_webull_connection, main)


def response(data, status=200):
    r = Mock(status_code=status)
    r.json.return_value = data
    return r


class WebullConnectionTests(unittest.TestCase):
    def setUp(self):
        self.env = {"WEBULL_LIVE_APP_KEY": "fake-key", "WEBULL_LIVE_APP_SECRET": "fake-secret",
                    "WEBULL_SANDBOX_APP_KEY": "paper-key", "WEBULL_SANDBOX_APP_SECRET": "paper-secret"}
        self.connection = resolve_webull_connection("live", self.env)
        self.client = Mock()
        self.data = Mock()
        self.client.get_account_list.return_value = response([
            {"account_id": "internal1234", "account_number": "cash5678", "account_type": "CASH", "option_level": "LV2"},
            {"account_id": "internal9876", "account_number": "margin1234", "account_type": "MARGIN"},
        ])
        self.client.get_account_balance.return_value = response({"buying_power": "100.00"})
        self.client.get_account_position.return_value = response([])
        self.gateway = WebullReadOnlyGateway(self.connection, account_client=self.client, market_data=self.data)

    def test_credentials_isolated_and_hidden(self):
        self.assertEqual(self.connection.endpoint, "api.webull.com")
        self.assertEqual(resolve_webull_connection("sandbox", self.env).endpoint, "api.sandbox.webull.com")
        self.assertNotIn("fake-secret", repr(self.connection))
        self.assertNotIn("fake-key", repr(self.connection))
        with self.assertRaises(WebullConnectionError):
            resolve_webull_connection("sandbox", {"WEBULL_LIVE_APP_KEY": "a", "WEBULL_LIVE_APP_SECRET": "b"})

    def test_bad_environment(self):
        with self.assertRaises(WebullConnectionError):
            resolve_webull_connection("wrong", self.env)

    def test_list_only(self):
        result = self.gateway.inspect()
        self.assertFalse(result["order_submission_enabled"])
        self.assertEqual(len(result["accounts"]), 2)
        self.assertEqual(result["accounts"][0]["masked_account"], "****5678")
        self.client.get_account_balance.assert_not_called()
        self.client.get_account_position.assert_not_called()

    def test_explicit_account_selection(self):
        result = self.gateway.inspect("cash5678")
        self.client.get_account_balance.assert_called_once_with("internal1234")
        self.client.get_account_position.assert_called_once_with("internal1234")
        self.assertEqual(result["balance_response_shape"], {"buying_power": "str"})
        self.assertNotIn("100.00", str(result))
        self.assertNotIn("internal1234", str(result))

    def test_unknown_account(self):
        with self.assertRaises(WebullConnectionError):
            self.gateway.inspect("unknown")
        self.client.get_account_balance.assert_not_called()

    def test_duplicate_accounts(self):
        self.client.get_account_list.return_value = response([{"account_id": "x"}, {"account_id": "x"}])
        with self.assertRaises(WebullConnectionError):
            self.gateway.inspect()

    def test_ambiguous_account_number(self):
        self.client.get_account_list.return_value = response([
            {"account_id": "x", "account_number": "same"}, {"account_id": "y", "account_number": "same"}])
        with self.assertRaises(WebullConnectionError):
            self.gateway.inspect("same")
        self.client.get_account_balance.assert_not_called()

    def test_sdk_initialization_uses_matching_environment(self):
        api, trade, data = Mock(), Mock(), Mock()
        modules = {
            "webull.core.client": SimpleNamespace(ApiClient=api),
            "webull.trade.trade_client": SimpleNamespace(TradeClient=trade),
            "webull.data.data_client": SimpleNamespace(DataClient=data),
        }
        with tempfile.TemporaryDirectory() as directory, patch.dict("sys.modules", modules), patch("webull_connection.Path.home", return_value=Path(directory)):
            connection = resolve_webull_connection("sandbox", self.env)
            gateway = WebullReadOnlyGateway.connect(connection)
            data.assert_not_called()
            self.assertIsNone(gateway._market_data)
            api.assert_called_once_with("paper-key", "paper-secret", "us")
            api.return_value.add_endpoint.assert_called_once_with("us", "api.sandbox.webull.com")
            api.return_value.set_token_dir.assert_called_once()
            token_dir = Path(api.return_value.set_token_dir.call_args.args[0])
            self.assertEqual(token_dir.parent, Path(directory) / ".hawkaniha-webull" / "sandbox")
            self.assertIs(gateway._account_client, trade.return_value.account_v2)

    def test_no_orders_api(self):
        self.assertFalse(hasattr(self.gateway, "place_order"))
        self.gateway.inspect("cash5678")
        self.assertEqual([x[0] for x in self.client.method_calls],
                         ["get_account_list", "get_account_balance", "get_account_position"])

    def test_unexpected_shape(self):
        for payload in (None, {"error": "bad"}, [None], [{"account_id": True}]):
            self.client.get_account_list.return_value = response(payload)
            with self.subTest(payload=payload), self.assertRaises(WebullConnectionError):
                self.gateway.inspect()

    def test_http_error_no_secret(self):
        self.client.get_account_list.return_value = response({"secret": "fake-secret"}, 403)
        with self.assertRaisesRegex(WebullConnectionError, "HTTP 403"):
            self.gateway.inspect()

    def test_sdk_error_no_secret(self):
        self.client.get_account_list.side_effect = RuntimeError("fake-secret")
        with self.assertRaises(WebullConnectionError) as error:
            self.gateway.inspect()
        self.assertNotIn("fake-secret", str(error.exception))

    def test_balance_failure(self):
        self.client.get_account_balance.return_value = response({}, 401)
        with self.assertRaises(WebullConnectionError):
            self.gateway.inspect("cash5678")
        self.client.get_account_position.assert_not_called()

    def test_stock_data_never_claims_fresh(self):
        self.data.get_batch_history_bar.return_value = response([{"timestamp": 123, "close": "1.20"}])
        result = self.gateway.check_stock_data()
        self.assertFalse(result["freshness_verified"])
        self.data.get_batch_history_bar.assert_called_once_with(["SPY"], "US_ETF", "M1", 1)

    def test_stock_category(self):
        self.data.get_batch_history_bar.return_value = response([])
        self.gateway.check_stock_data("AAPL")
        self.data.get_batch_history_bar.assert_called_once_with(["AAPL"], "US_STOCK", "M1", 1)

    def test_stock_data_forbidden(self):
        self.data.get_batch_history_bar.return_value = response({}, 403)
        with self.assertRaisesRegex(WebullConnectionError, "HTTP 403"):
            self.gateway.check_stock_data()

    def test_invalid_symbol(self):
        with self.assertRaises(WebullConnectionError):
            self.gateway.check_stock_data("bad/symbol")
        self.data.get_batch_history_bar.assert_not_called()

    @patch("webull_connection.WebullReadOnlyGateway.connect")
    @patch("webull_connection.resolve_webull_connection")
    def test_cli_defaults_to_sandbox(self, resolve, connect):
        connect.return_value.inspect.return_value = {"order_submission_enabled": False}
        with patch("builtins.print"):
            self.assertEqual(main([]), 0)
        resolve.assert_called_once_with("sandbox")


if __name__ == "__main__":
    unittest.main()
