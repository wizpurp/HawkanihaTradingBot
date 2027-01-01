"""Webull adapter against an in-memory Webull. No network, no real account."""
import os
import tempfile
import unittest
import uuid
from decimal import Decimal
from unittest.mock import Mock, patch

import dashboard
import webull_broker
from broker_connection import BrokerConnectionError, BrokerGateway, Connection, resolve_connection
from tests.fake_webull import ACCOUNT, CALL, EXPIRY, LIVE, NOW, PUT, FakeWebull, SdkError
from webull_broker import WebullAdapter, client_order_id, exit_limit_price, exit_tag
from webull_connection import WebullConnectionError

ORDERS = "/accounts/{account}/orders"
TAG = dashboard.EXIT_INTENT_TAG_PREFIX + "0123456789abcdef0123456789abcdef"


class WebullCase(unittest.TestCase):
    def setUp(self):
        self.api = FakeWebull()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state_file = os.path.join(directory.name, "buys.json")
        self.adapter = WebullAdapter(self.api.open, self.api.clock, self.api.sleep, state_file=self.state_file)
        self.gateway = BrokerGateway(Mock(), self.api.clock)
        self.gateway._webull = self.adapter

    def get(self, path, connection=ACCOUNT, **params):
        return self.gateway.request(connection, "GET", path, params=params, headers={}, timeout=3).json()

    def post(self, side="buy_to_open", symbol=CALL, quantity=1, connection=ACCOUNT, before_submit=None, **data):
        if side == "sell_to_close":
            data.setdefault("tag", TAG)
        response = self.adapter.request(connection, "POST", ORDERS, before_submit=before_submit, data={
            "class": "option", "symbol": "SPY", "option_symbol": symbol, "side": side, "quantity": str(quantity),
            "type": "limit", "duration": "day", **data})
        return response.json()["order"]

    def placed(self):
        return [call[1][0] for call in self.api.calls if call[0] == "place"]


class AccountTests(WebullCase):
    def test_credentials_resolve_only_for_the_selected_broker_and_environment(self):
        env = {"WEBULL_SANDBOX_APP_KEY": "k", "WEBULL_SANDBOX_APP_SECRET": "s", "WEBULL_SANDBOX_ACCOUNT_NUMBER": "A1",
               "TRADIER_SANDBOX_TOKEN": "t", "TRADIER_SANDBOX_ACCOUNT": "T1"}
        webull = resolve_connection({"broker": "webull", "broker_environment": "sandbox"}, env)
        self.assertEqual((webull.broker, webull.account, webull.app_key, webull.token), ("webull", "A1", "k", "s"))
        self.assertEqual(resolve_connection({"broker_environment": "sandbox"}, env), Connection("sandbox", "T1", "t"))
        with self.assertRaises(BrokerConnectionError):
            resolve_connection({"broker": "webull", "broker_environment": "live"}, env)
        with self.assertRaises(BrokerConnectionError):
            resolve_connection({"broker": "other", "broker_environment": "sandbox"}, env)
        with self.assertRaises(BrokerConnectionError):
            resolve_connection({"broker": "webull", "broker_environment": "sandbox"}, dict(env, WEBULL_SANDBOX_ACCOUNT_NUMBER=" "))
        for private in ("A1", "'k'", "'s'"):
            self.assertNotIn(private, repr(webull))

    def test_balances_and_buying_power(self):
        status = self.gateway.account(ACCOUNT)
        self.assertTrue(status["validated"])
        self.assertEqual(status["balances"], {
            "entry_buying_power": 300, "total_account_value": 500, "cash": 400, "settled_cash": 350,
            "options_buying_power": 300, "cash_available": None, "positions_value": 100, "unrealized_pnl": -10})
        self.assertEqual((status["broker"], status["pending_orders"], status["options_permission"]), ("webull", 0, "UNKNOWN"))
        self.assertNotIn(ACCOUNT.account, str(status))

    def test_missing_option_buying_power_is_not_replaced_by_cash(self):
        del self.api.balance["account_currency_assets"][0]["option_buying_power"]
        self.assertIsNone(self.gateway.account(ACCOUNT)["balances"]["entry_buying_power"])
        self.assertEqual(self.post()["status"], "rejected")
        self.assertEqual(self.placed(), [])

    def test_wrong_or_unsuitable_account_is_not_validated(self):
        self.api.accounts[1]["account_class"] = "FUTURES"
        self.assertFalse(self.gateway.account(ACCOUNT)["validated"])
        self.api.accounts.pop()
        self.api.now += 120
        status = self.gateway.account(ACCOUNT)
        self.assertFalse(status["validated"])
        self.assertIn("identity", status["error"])

    def test_failed_connection_is_not_retried_for_a_minute(self):
        self.api.fail["connect"] = WebullConnectionError("Webull token is not verified")
        for _ in range(3):
            self.assertFalse(self.gateway.account(ACCOUNT, force=True)["validated"])
        self.assertEqual(self.api.names(), ["connect"])
        self.api.fail.clear()
        self.api.now += 61
        self.assertTrue(self.gateway.account(ACCOUNT, force=True)["validated"])

    def test_errors_never_carry_sdk_text(self):
        self.api.fail["balance"] = SdkError(403, "ACCOUNT_ACCESS_DENIED")
        error = self.gateway.account(ACCOUNT)["error"]
        self.assertIn("HTTP 403, ACCOUNT_ACCESS_DENIED", error)
        self.assertNotIn(ACCOUNT.account, error)

    def test_options_permission_comes_only_from_evidence(self):
        self.api.fail["preview"] = SdkError(417, "OPENAPI_ACCOUNT_NOT_OPEN_OPTION")
        self.assertEqual(self.post()["status"], "rejected")
        self.assertEqual(self.gateway.account(ACCOUNT)["options_permission"], "DENIED")
        self.api.hold(CALL, 1, "0.30")
        self.get("/accounts/{account}/positions")
        self.assertEqual(self.gateway.account(ACCOUNT)["options_permission"], "CONFIRMED")

    def test_positions_match_tradier_shape(self):
        self.assertEqual(self.get("/accounts/{account}/positions"), {"positions": "null"})
        self.api.hold(PUT, 2, "0.26")
        self.assertEqual(self.get("/accounts/{account}/positions")["positions"]["position"],
                         [{"symbol": PUT, "quantity": 2, "cost_basis": 52}])
        self.api.positions[0]["legs"] *= 2
        with self.assertRaises(WebullConnectionError):
            self.get("/accounts/{account}/positions")

    def test_switch_check_sees_webull_positions_and_orders(self):
        self.gateway.assert_switch_safe(ACCOUNT)
        self.api.hold(CALL, 1, "0.30")
        with self.assertRaisesRegex(BrokerConnectionError, "open broker positions"):
            self.gateway.assert_switch_safe(ACCOUNT)

    def test_request_limits_wait_briefly_then_refuse(self):
        for _ in range(3):
            self.get("/accounts/{account}/positions")
        self.assertAlmostEqual(self.api.now, NOW + 2)
        for _ in range(28):
            self.adapter._throttle(ACCOUNT, "contracts")
        with self.assertRaisesRegex(WebullConnectionError, "limit reached"):
            for _ in range(5):
                self.adapter._throttle(ACCOUNT, "contracts")


class MarketDataTests(WebullCase):
    def test_quote_pair_has_dated_bid_and_ask(self):
        spy, option = self.get("/markets/quotes", symbols=f"SPY,{CALL}")["quotes"]["quote"]
        self.assertEqual((spy["last"], spy["bid"], spy["ask"]), (700.10, 700.05, 700.15))
        self.assertEqual((option["bid"], option["ask"]), (0.28, 0.30))
        with patch.object(dashboard, "market_now", return_value=dashboard.broker_timestamp(NOW)):
            for book in (spy, option):
                _, stamp = dashboard.entry_book({"max_entry_quote_age_seconds": 5}, book, "x")
                self.assertAlmostEqual(stamp.timestamp(), NOW - 1, places=2)

    def test_undated_stock_quote_blocks_a_strict_entry(self):
        self.api.fail["stock depth"] = SdkError(403, "MARKET_DATA_NOT_SUBSCRIBED")
        spy = self.get("/markets/quotes", symbols="SPY")["quotes"]["quote"]
        self.assertEqual(spy["last"], 700.10)
        self.assertNotIn("bid_date", spy)
        with self.assertRaisesRegex(dashboard.EntryBlocked, "timestamp missing"):
            dashboard.entry_book({}, spy, "SPY")

    def test_live_quotes_are_never_cached(self):
        for connection, requests in ((ACCOUNT, 1), (LIVE, 2)):
            self.api.calls.clear()
            for _ in range(2):
                self.get("/markets/quotes", connection, symbols=CALL)
            self.assertEqual(self.api.names().count("option snapshot"), requests)

    def test_unknown_option_has_no_quote(self):
        self.assertEqual(self.get("/markets/quotes", symbols="SPY270104C00999000"), {"quotes": {}})

    def test_expirations_and_chain(self):
        for strike in range(600, 801):
            for kind in "CP":
                self.api.books[f"SPY270104{kind}00{strike}000"] = ("0.10", "0.11")
        self.api.books.update({"SPY270105C00700000": ("1", "1.1"), "SPY261231C00700000": ("1", "1.1")})
        self.api.contract_changes = {
            "SPY270104C00701000": {"tradable_status": "CO"}, "SPY270104C00702000": {"multiplier": "10"},
            "SPY270104C00703000": {"def_type": "NON_STANDARD"}}
        self.assertEqual(self.get("/markets/options/expirations", symbol="SPY")["expirations"]["date"], [EXPIRY, "2027-01-05"])
        rows = self.get("/markets/options/chains", symbol="SPY", expiration=EXPIRY)["options"]["option"]
        symbols = {row["symbol"] for row in rows}
        self.assertTrue({CALL, PUT, "SPY270104P00701000"} <= symbols)
        self.assertFalse(symbols & set(self.api.contract_changes))
        self.assertEqual({row["expiration_date"] for row in rows}, {EXPIRY})
        strikes = {row["strike"] for row in rows}
        self.assertEqual((min(strikes), max(strikes), len(strikes)), (670, 730, 61))
        requests = len(self.api.calls)
        self.get("/markets/options/chains", symbol="SPY", expiration=EXPIRY)
        self.assertEqual(len(self.api.calls), requests)  # Calls then puts: one scan.

    def test_bars_use_new_york_time_and_ascending_order(self):
        bar = {"open": "1", "high": "3", "low": "1", "close": "2", "volume": "5"}
        self.api.minute = [dict(bar, time="2027-01-04T15:59:00.000+0000"), dict(bar, time="2027-01-04T14:30:00.000+0000"),
                           dict(bar, time="2027-01-03T15:00:00.000+0000")]
        rows = self.get("/markets/timesales", symbol="SPY", start="2027-01-04 04:00", end="2027-01-04 11:00")
        self.assertEqual([row["time"] for row in rows["series"]["data"]], ["2027-01-04T09:30:00", "2027-01-04T10:59:00"])
        self.api.daily = [dict(bar, time="2027-01-04T05:00:00.000+0000"), dict(bar, time="2026-12-31T00:00:00.000+0000")]
        rows = self.get("/markets/history", symbol="SPY", start="2026-12-21", end="2027-01-04")
        self.assertEqual([row["date"] for row in rows["history"]["day"]], ["2026-12-31", "2027-01-04"])


class OrderTests(WebullCase):
    def test_buy_is_previewed_priced_at_the_ask_and_followed_to_a_fill(self):
        order = self.post()
        self.assertEqual((order["status"], order["exec_quantity"], order["avg_fill_price"]), ("filled", 1, 0.30))
        names = self.api.names()
        self.assertLess(names.index("preview"), names.index("place"))
        sent, = self.placed()
        self.assertEqual((sent["order_type"], sent["limit_price"], sent["side"], sent["symbol"]), ("LIMIT", "0.30", "BUY", "SPY"))
        execution = dashboard.parse_broker_order_execution({"order": order})
        self.assertEqual((execution["order_status"], execution["fill_price"], execution["side"], execution["option_symbol"]),
                         ("filled", 0.30, "buy_to_open", CALL))

    def test_checked_price_wins_over_a_higher_current_ask(self):
        self.api.books[CALL] = ("0.38", "0.40")
        self.post(price=0.30)
        self.assertEqual(self.placed()[0]["limit_price"], "0.30")

    def test_nothing_is_sent_when_validation_fails(self):
        cases = {
            "cost above power": lambda: self.api.preview.update(estimated_cost="300.01"),
            "no preview cost": lambda: self.api.preview.pop("estimated_cost"),
            "preview error": lambda: self.api.fail.update(preview=SdkError(417, "OPENAPI_PARAM_ERR")),
            "preview timeout": lambda: self.api.fail.update(preview=SdkError()),
            "close only": lambda: self.api.contract_changes.update({CALL: {"tradable_status": "CO"}}),
            "adjusted": lambda: self.api.contract_changes.update({CALL: {"multiplier": "50"}}),
            "delisted": lambda: self.api.books.pop(CALL),
            "open orders unknown": lambda: self.api.fail.update({"open orders": SdkError(500)}),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.setUp()
                change()
                self.assertEqual(self.post()["status"], "rejected")
                self.assertEqual(self.placed(), [])
        self.setUp()
        self.assertEqual(self.post(quantity=11)["status"], "rejected")  # $330 against $300.
        self.assertEqual(self.post(symbol="SPY270101C00700000")["status"], "rejected")
        self.assertEqual(self.post(side="sell_to_open")["status"], "rejected")
        self.assertEqual(self.post(quantity="1.5")["status"], "rejected")
        self.assertEqual(self.placed(), [])

    def test_live_orders_are_refused_without_contacting_webull(self):
        for side in ("buy_to_open", "sell_to_close"):
            order = self.post(side, connection=LIVE)
            self.assertEqual(order["status"], "rejected")
            self.assertIn("not enabled", order["reason_description"])
        self.assertEqual(self.api.calls, [])

    def test_guard_runs_after_preview_and_can_stop_the_order(self):
        def guard():
            self.assertIn("preview", self.api.names())
            raise dashboard.EntryBlocked("stale")
        with self.assertRaises(dashboard.EntryBlocked):
            self.post(before_submit=guard)
        self.assertEqual(self.placed(), [])
        self.assertEqual(self.post()["status"], "filled")  # No leftover state.

    def test_unfilled_buy_is_cancelled(self):
        self.api.fill_on_place = False
        order = self.post()
        self.assertEqual((order["status"], order["exec_quantity"]), ("canceled", 0))
        self.assertEqual(self.api.names().count("cancel"), 1)
        self.api.fill_on_place = True
        self.assertEqual(self.post()["status"], "filled")

    def test_partly_filled_buy_keeps_only_what_was_bought(self):
        self.api.fill_quantity = 2
        order = self.post(quantity=3)
        self.assertEqual((order["status"], order["quantity"], order["exec_quantity"], order["remaining_quantity"]), ("filled", 2, 2, 0))
        self.assertEqual(self.api.names().count("cancel"), 1)

    def test_webull_refusal_is_a_rejection(self):
        for status in (417, 429):
            self.api.fail["place"] = SdkError(status, "SOME_REASON")
            self.assertEqual(self.post()["status"], "rejected")
        self.assertEqual(self.api.orders, {})

    def test_accepted_then_failed_order_is_a_rejection(self):
        self.api.fill_on_place = False
        original = self.api.get_order_detail
        def failed(account_id, order_id):
            self.api.orders[order_id]["status"] = "FAILED"
            return original(account_id, order_id)
        self.api.get_order_detail = failed
        self.assertEqual(self.post()["status"], "rejected")

    def test_buy_with_no_reply_is_found_not_resent(self):
        self.api.fail["place"] = SdkError()
        self.assertEqual(self.post()["status"], "filled")
        self.assertEqual(len(self.placed()), 1)

    def test_unknown_buy_blocks_new_buys_until_resolved(self):
        self.api.fail.update({"place": SdkError(502), "order detail": SdkError()})
        self.assertEqual(self.post()["status"], "unconfirmed")
        self.assertEqual(len(self.placed()), 1)
        self.api.fail.clear()
        order = self.post()  # The first one did fill, unlogged: stay blocked.
        self.assertIn("not logged", order["reason_description"])
        self.assertEqual(len(self.placed()), 1)

    def test_buy_that_never_arrived_unblocks_after_a_minute(self):
        self.api.fail["place"] = SdkError()
        original = self.api.place_order
        def lost(account_id, orders):
            try:
                original(account_id, orders)
            finally:
                self.api.orders.clear()
        self.api.place_order = lost
        self.assertEqual(self.post()["status"], "unconfirmed")
        self.api.place_order = original
        self.api.fail.clear()
        self.assertIn("still unconfirmed", self.post()["reason_description"])
        self.api.now += 60
        self.assertEqual(self.post()["status"], "filled")

    def test_uncancellable_buy_blocks_the_next_one(self):
        self.api.fill_on_place, self.api.ignore_cancel = False, True
        self.assertEqual(self.post()["status"], "unconfirmed")
        self.assertIn("still working", self.post()["reason_description"])
        os.remove(self.state_file)  # Even with no saved record, the open order is seen.
        self.adapter.unresolved_buys = None
        self.assertIn("still working", self.post()["reason_description"])
        self.assertEqual(len(self.placed()), 1)

    def test_exit_is_a_limit_under_the_bid_and_keeps_its_tag(self):
        order = self.post("sell_to_close")
        self.assertEqual(order["status"], "ok")
        sent, = self.placed()
        self.assertEqual((sent["side"], sent["limit_price"], sent["position_intent"]), ("SELL", "0.26", "SELL_TO_CLOSE"))
        self.assertNotIn("preview", self.api.names())
        self.assertEqual(self.get(f"{ORDERS}/{order['id']}")["order"]["tag"], TAG)
        listed, = self.get(ORDERS, includeTags="true", limit=1000, page=1)["orders"]["order"]
        self.assertEqual((listed["id"], listed["tag"], listed["status"]), (order["id"], TAG, "filled"))
        self.assertEqual(self.get(ORDERS, page=2), {"orders": "null"})

    def test_exit_with_no_reply_raises_and_is_found_even_if_lists_lag(self):
        self.api.fail["place"] = SdkError()
        with self.assertRaises(WebullConnectionError):
            self.post("sell_to_close")
        self.api.hidden = set(self.api.orders)
        listed, = self.get(ORDERS, exitTag=TAG)["orders"]["order"]
        self.assertEqual(listed["tag"], TAG)

    def test_exit_needs_a_bid_and_a_hawkbot_tag(self):
        self.assertEqual(self.post("sell_to_close", tag="other")["status"], "rejected")
        self.api.books[CALL] = ("0", "0.01")
        self.assertEqual(self.post("sell_to_close")["status"], "rejected")
        self.assertEqual(self.placed(), [])

    def test_missing_order_and_cancel(self):
        path = f"{ORDERS}/hkxmissing"
        self.assertEqual(self.gateway.request(ACCOUNT, "GET", path).status_code, 404)
        self.api.fail["cancel"] = SdkError(417, "X_Y_Z")
        self.assertEqual(self.gateway.request(ACCOUNT, "DELETE", path).status_code, 417)
        self.api.fail["cancel"] = SdkError()
        with self.assertRaises(WebullConnectionError):
            self.gateway.request(ACCOUNT, "DELETE", path)

    def test_order_ids_fit_webull_and_round_trip(self):
        for _ in range(50):
            tag = dashboard.EXIT_INTENT_TAG_PREFIX + uuid.uuid4().hex
            order_id = client_order_id("sell_to_close", tag)
            self.assertRegex(order_id, r"^[a-z0-9]{1,32}$")
            self.assertEqual(exit_tag(order_id), tag)
        self.assertEqual(len(client_order_id("buy_to_open")), 32)
        for other in ("", "hkx", "hkb123", "someone-elses-order", "hkx" + "!" * 26):
            self.assertEqual(exit_tag(other), "")

    def test_exit_prices_stay_on_valid_ticks(self):
        for symbol, bid, expected in ((CALL, "0.28", "0.26"), (CALL, "0.01", "0.01"), (CALL, "3.33", "3.16"),
                                      ("NVDA270104C00150000", "3.30", "3.10"), ("NVDA270104C00150000", "1.05", "0.95"),
                                      ("NVDA270104C00150000", "0.05", "0.05")):
            self.assertEqual(exit_limit_price(symbol, bid), Decimal(expected), (symbol, bid))

    def test_unsupported_requests_are_refused(self):
        with self.assertRaises(WebullConnectionError):
            self.get("/markets/clock")
        self.assertFalse(webull_broker.LIVE_ORDERS_ENABLED)


if __name__ == "__main__":
    unittest.main()
