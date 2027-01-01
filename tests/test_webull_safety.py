"""Safety audit of Webull trading, through the real SDK with mocked HTTP responses.

Skipped when the optional SDK is not installed; test_webull_broker.py covers the
same adapter without it.
"""
import importlib.util
import json
import logging
import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import dashboard
import webull_broker
from broker_connection import BrokerGateway, Connection
from tests.fake_webull import ACCOUNT, CALL as CALL_2027, LIVE, FakeWebull, SdkError
from tests.test_webull_dashboard import CALL, PUT, WebullDashboardCase
from tests.webull_http import HOSTS, HttpWebull
from webull_broker import WebullAccount, WebullAdapter
from webull_connection import WebullConnectionError

ORDERS = "/accounts/{account}/orders"
PLACE, CANCEL, DETAIL = "/trading/orders/place", "/trading/orders/cancel", "/trading/orders/get"
TAG = dashboard.EXIT_INTENT_TAG_PREFIX + "0123456789abcdef0123456789abcdef"
SDK = unittest.skipUnless(importlib.util.find_spec("webull"), "Webull SDK not installed")
# A reply that leaves the order's fate unknown: nothing, 5xx, 408, or unreadable success.
AMBIGUOUS = {"timeout": SdkError(), "HTTP 500": SdkError(500, "X_Y_Z"), "HTTP 502": SdkError(502), "HTTP 408": SdkError(408)}


def quiet_sdk(test):
    log = logging.getLogger("webull.core")
    handlers, level = log.handlers[:], log.level
    test.addCleanup(log.setLevel, level)
    test.addCleanup(log.handlers.__setitem__, slice(None), handlers)


@SDK
class HttpCase(unittest.TestCase):
    def setUp(self):
        quiet_sdk(self)
        self.http = HttpWebull(None).start(self)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state_file = os.path.join(directory.name, "buys.json")
        self.reset()

    def reset(self):
        self.api = self.http.api = FakeWebull()
        self.http.requests.clear()
        self.http.before_reply.clear()
        Path(self.state_file).unlink(missing_ok=True)
        self.start()

    def start(self):
        """A fresh process: only the state file and the broker survive."""
        self.adapter = WebullAdapter(clock=self.api.clock, sleep=self.api.sleep, state_file=self.state_file)
        self.gateway = BrokerGateway(Mock(), self.api.clock)
        self.gateway._webull = self.adapter

    def order(self, side="buy_to_open", connection=ACCOUNT, quantity=1, **extra):
        if side == "sell_to_close":
            extra.setdefault("tag", TAG)
        return self.gateway.request(connection, "POST", ORDERS, data={
            "class": "option", "symbol": "SPY", "option_symbol": CALL_2027, "side": side,
            "quantity": str(quantity), "type": "limit", "duration": "day", **extra}).json()["order"]

    def orders(self, **params):
        rows = self.gateway.request(ACCOUNT, "GET", ORDERS, params=params).json()["orders"]
        return [] if rows == "null" else rows["order"]


class LiveOrdersImpossibleTests(HttpCase):
    def test_no_order_request_reaches_live_webull(self):
        """Buys, sells and retries against a fully working live account."""
        self.assertTrue(self.gateway.account(LIVE)["validated"])
        with patch.dict(os.environ, {"LIVE_ORDERS_ENABLED": "1", "WEBULL_LIVE_ORDERS_ENABLED": "true"}):
            for side in ("buy_to_open", "sell_to_close"):
                for _ in range(2):
                    order = self.order(side, LIVE)
                    self.assertEqual(order["status"], "rejected")
                    self.assertIn("not enabled", order["reason_description"])
        self.assertEqual(set(host for host, *_ in self.http.requests), {HOSTS["live"]})
        self.assertFalse([path for path in self.http.paths() if path.startswith("/trading/orders/") and not path.endswith("list")])

    def test_second_lock_holds_if_the_first_check_is_bypassed(self):
        session = self.adapter.session(LIVE)
        with self.assertRaisesRegex(WebullConnectionError, "not enabled"):
            self.adapter._call(LIVE, "place", session.trade.order_v3.place_order, session.account_id, [{}])
        self.assertNotIn(PLACE, self.http.paths())

    def test_unknown_environments_are_refused_too(self):
        for environment in ("Live", "production", ""):
            order = self.order(connection=WebullAccount(environment, "A", "s", "k"))
            self.assertEqual(order["status"], "rejected")
        self.assertEqual(self.http.requests, [])

    def test_sandbox_orders_stay_in_the_sandbox_after_using_live(self):
        """The SDK must not share endpoints between the two clients."""
        self.assertEqual(self.order()["status"], "filled")
        self.assertTrue(self.gateway.account(LIVE)["validated"])
        self.api.hold(CALL_2027, 1, "0.30")
        self.assertEqual(self.order()["status"], "filled")
        self.assertEqual(self.http.paths(HOSTS["sandbox"]).count(PLACE), 2)
        self.assertNotIn(PLACE, self.http.paths(HOSTS["live"]))

    def test_only_one_place_in_the_code_can_submit(self):
        root = Path(dashboard.__file__).parent
        found = {path.name: len(re.findall(r"\.(?:place_order|batch_place_order|replace_order|place_option)\b", path.read_text(encoding="utf-8")))
                 for path in root.glob("*.py")}
        self.assertEqual({name: count for name, count in found.items() if count}, {"webull_broker.py": 1})
        self.assertIs(webull_broker.LIVE_ORDERS_ENABLED, False)


class UnknownSubmitTests(HttpCase):
    def unreadable(self):
        self.http.before_reply[PLACE] = lambda: (200, b"<html>")

    def test_buy_is_sent_once_whatever_the_reply(self):
        for name, failure in {**AMBIGUOUS, "unreadable 200": None}.items():
            for filled in (True, False):
                with self.subTest(name, filled=filled):
                    self.reset()
                    self.api.fill_on_place = filled
                    if failure:
                        self.api.fail["place"] = failure
                    else:
                        self.unreadable()
                    order = self.order()
                    self.assertEqual(order["status"], "filled" if filled else "canceled")
                    self.assertEqual(self.http.paths().count(PLACE), 1)

    def test_exit_is_sent_once_and_found_by_its_tag(self):
        for name, failure in {**AMBIGUOUS, "unreadable 200": None}.items():
            with self.subTest(name):
                self.reset()
                if failure:
                    self.api.fail["place"] = failure
                else:
                    self.unreadable()
                with self.assertRaises(WebullConnectionError):
                    self.order("sell_to_close")
                self.assertEqual(self.http.paths().count(PLACE), 1)
                self.start()  # HawkBot restarts, and Webull's lists have not caught up.
                self.api.hidden = set(self.api.orders)
                self.assertEqual([row["tag"] for row in self.orders(exitTag=TAG)], [TAG])
                self.assertEqual(self.http.paths().count(PLACE), 1)

    def test_clear_refusal_leaves_nothing_behind(self):
        for status in (400, 403, 417, 429):
            with self.subTest(status):
                self.api.fail["place"] = SdkError(status, "SOME_REASON")
                self.assertEqual(self.order()["status"], "rejected")
        self.assertEqual(self.api.orders, {})
        self.api.fail.clear()
        self.assertEqual(self.order()["status"], "filled")

    def test_unknown_buy_still_blocks_after_a_restart(self):
        self.api.fail.update({"place": SdkError(), "order detail": SdkError()})
        self.assertEqual(self.order()["status"], "unconfirmed")
        self.start()
        self.assertEqual(self.order()["status"], "rejected")  # Lookup still failing.
        self.api.fail.clear()
        self.start()
        self.assertIn("not logged", self.order()["reason_description"])
        self.assertEqual(self.http.paths().count(PLACE), 1)

    def test_crash_right_after_sending_a_buy(self):
        def crash():
            raise KeyboardInterrupt
        self.http.before_reply[PLACE] = crash
        with self.assertRaises(KeyboardInterrupt):
            self.order()
        self.http.before_reply.clear()
        self.start()
        self.assertIn("not logged", self.order()["reason_description"])
        self.assertEqual(self.http.paths().count(PLACE), 1)

    def test_unlogged_fill_blocks_only_its_own_trading_day(self):
        self.api.fail.update({"place": SdkError(), "order detail": SdkError()})
        self.order()
        self.api.fail.clear()
        self.assertEqual(self.order()["status"], "rejected")
        self.api.now += 24 * 3600
        self.assertIsNone(self.adapter.settle_buy(ACCOUNT))

    def test_no_buy_without_durable_state(self):
        with patch.object(webull_broker.os, "replace", side_effect=OSError("disk full")):
            self.assertIn("could not be saved", self.order()["reason_description"])
        Path(self.state_file).write_text("{broken")
        self.start()
        self.assertIn("could not be read", self.order()["reason_description"])
        self.assertNotIn(PLACE, self.http.paths())
        self.assertEqual(self.order("sell_to_close")["status"], "ok")  # Exits never depend on it.

    def test_parameter_error_alone_is_not_proof_of_absence(self):
        """Webull uses one error code for a missing order and for other bad requests."""
        self.api.fail.update({"place": SdkError(), "order detail": SdkError(417, "OPENAPI_PARAM_ERR")})
        self.assertEqual(self.order()["status"], "unconfirmed")
        self.api.now += 120
        self.assertIn("not logged", self.order()["reason_description"])  # The order list still shows it.
        self.assertEqual(self.http.paths().count(PLACE), 1)

    def test_state_file_holds_no_private_data(self):
        self.api.fail.update({"place": SdkError(), "order detail": SdkError()})
        self.order()
        text = Path(self.state_file).read_text()
        for private in (ACCOUNT.account, ACCOUNT.token, ACCOUNT.app_key, "INTERNAL1"):
            self.assertNotIn(private, text)


class FillAndCancelTests(HttpCase):
    def test_fill_that_beats_the_cancel_is_a_fill(self):
        self.api.fill_on_place = False
        original = self.api.cancel_order

        def too_late(account_id, order_id):
            self.api.fill(order_id)
            self.api.fail["cancel"] = SdkError(417, "ORDER_FINISHED")
            return original(account_id, order_id)
        self.api.cancel_order = too_late
        order = self.order()
        self.assertEqual((order["status"], order["exec_quantity"]), ("filled", 1))

    def test_partial_fill_during_the_cancel_is_kept(self):
        self.api.fill_on_place = False
        original = self.api.cancel_order

        def partly(account_id, order_id):
            self.api.fill(order_id, 2)
            return original(account_id, order_id)
        self.api.cancel_order = partly
        order = self.order(quantity=3)
        self.assertEqual((order["status"], order["exec_quantity"], order["remaining_quantity"]), ("filled", 2, 0))

    def test_partly_filled_order_that_then_fails_is_still_a_purchase(self):
        self.api.fill_quantity = 1
        original = self.api.get_order_detail

        def failed(account_id, order_id):
            self.api.orders[order_id].update(status="FAILED", filled_price=None)
            return original(account_id, order_id)
        self.api.get_order_detail = failed
        order = self.order(quantity=2)
        self.assertEqual((order["status"], order["exec_quantity"]), ("filled", 1))
        again = self.gateway.request(ACCOUNT, "GET", f"{ORDERS}/{order['id']}").json()["order"]
        self.assertEqual(again["status"], "canceled")  # "rejected" would drop the purchase from the log.

    def test_resting_buy_is_cancelled_even_when_lookups_fail(self):
        for delay in (0, 15):  # Failing at once, or only after a long timeout.
            with self.subTest(delay=delay):
                self.reset()
                self.api.fill_on_place = False
                self.api.fail["order detail"] = SdkError()
                self.http.before_reply[PLACE] = lambda: self.api.sleep(delay)
                self.assertEqual(self.order()["status"], "unconfirmed")
                self.assertIn(CANCEL, self.http.paths())

    def test_cancelled_order_with_unknown_fill_is_not_treated_as_empty(self):
        self.api.fill_on_place = False
        original = self.api.cancel_order

        def cancel(account_id, order_id):
            response = original(account_id, order_id)
            del self.api.orders[order_id]["filled_quantity"]
            return response
        self.api.cancel_order = cancel
        self.assertEqual(self.order()["status"], "unconfirmed")
        self.assertEqual(self.order()["status"], "rejected")
        self.assertEqual(self.http.paths().count(PLACE), 1)

    def test_resting_unknown_buy_is_chased_without_a_new_entry(self):
        self.api.fill_on_place, self.api.ignore_cancel = False, True
        self.order()
        self.api.ignore_cancel = False
        self.assertIn("still working", self.adapter.settle_buy(ACCOUNT))
        self.assertIsNone(self.adapter.settle_buy(ACCOUNT))
        self.assertEqual(self.order()["status"], "canceled")

    def test_only_hawkbot_orders_can_be_cancelled(self):
        response = self.gateway.request(ACCOUNT, "DELETE", f"{ORDERS}/someone-elses-order")
        self.assertEqual(response.status_code, 400)
        self.assertNotIn(CANCEL, self.http.paths())

    def test_second_buy_waits_for_the_first_to_appear_as_a_position(self):
        self.assertEqual(self.order()["status"], "filled")
        self.assertIn("not in positions yet", self.order()["reason_description"])
        self.api.hold(CALL_2027, 1, "0.30")
        self.assertEqual(self.order()["status"], "filled")


class IsolationTests(HttpCase):
    def test_login_tokens_are_separate_for_each_credential_and_environment(self):
        for connection in (ACCOUNT, LIVE, WebullAccount("sandbox", ACCOUNT.account, "other-secret-value", "other-app-key")):
            self.adapter.session(connection)
        folders = [path.parent for path in self.http.home.rglob("token.txt")]
        self.assertEqual(len(set(folders)), 3)
        self.assertNotIn("private-app-key", str(folders))

    def test_one_accounts_unknown_buy_does_not_touch_another(self):
        self.api.fail.update({"place": SdkError(), "order detail": SdkError()})
        self.order()
        self.api.fail.clear()
        other = WebullAccount("sandbox", "ACCT11112222", ACCOUNT.token, ACCOUNT.app_key)
        self.assertIsNone(self.adapter.settle_buy(other))
        rotated = WebullAccount("sandbox", ACCOUNT.account, "new-secret-value", "new-app-key-value")
        self.assertIn("not logged", self.adapter.settle_buy(rotated))  # Same account, new credentials.

    def test_changed_account_identity_is_refused(self):
        self.assertTrue(self.gateway.account(ACCOUNT)["validated"])
        self.api.accounts[1]["account_id"] = "SOMETHING-ELSE"
        self.assertFalse(self.gateway.account(ACCOUNT, force=True)["validated"])

    def test_tradier_connection_never_reaches_webull(self):
        tradier = Connection("sandbox", "VA123456", "token")
        for method in ("GET", "POST", "DELETE"):
            self.gateway.request(tradier, method, ORDERS, data={"side": "buy_to_open"})
        self.assertEqual(self.http.requests, [])


@SDK
class DashboardHttpTests(WebullDashboardCase):
    """Budget, freshness and reconciliation rules in dashboard.py, down to HTTP."""

    def setUp(self):
        super().setUp()
        quiet_sdk(self)
        self.http = HttpWebull(self.api).start(self)
        self.restart()

    def restart(self):
        self.gateway._webull = WebullAdapter(clock=self.api.clock, sleep=self.api.sleep, state_file=self.buy_state)

    def configure(self, **changes):
        self.config.update(changes)
        self.original_config = json.loads(json.dumps(self.config))

    def test_each_limit_stops_the_order_before_it_is_sent(self):
        power = self.api.balance["account_currency_assets"][0]
        cases = {
            "bot budget": lambda: self.configure(bot_budget=29.99),
            "already spent": lambda: patch.object(dashboard, "sync_trade_limits_from_file", return_value=(1, 70.01)),
            "buying power": lambda: power.update(option_buying_power="29.99"),
            "buying power missing": lambda: power.pop("option_buying_power"),
            "fees exceed buying power": lambda: (power.update(option_buying_power="30.05"), None)[1],
            "position cap": lambda: self.api.hold(PUT, 1, "0.20"),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.configure(bot_budget=100)
                self.api.positions = []
                power.update(option_buying_power="300")
                self.api.now += 60
                context = change()
                with context if hasattr(context, "__enter__") else patch("builtins.print"):
                    self.assertFalse(self.buy()[0])
                self.assertNotIn(PLACE, self.http.paths())

    def test_limit_price_never_exceeds_the_budget_checked_ask(self):
        self.api.books[CALL] = ("0.90", "0.99")
        self.assertTrue(self.buy()[0])
        sent, = self.http.placed()
        self.assertLessEqual(float(sent["limit_price"]) * 100, 30)

    def test_strict_entry_refuses_old_undated_or_future_quotes(self):
        self.configure(require_realtime_entry_quotes=True, max_entry_quote_age_seconds=5)
        for age in (6, 900, -30):
            self.api.quote_age = age
            self.gateway.webull.cache.clear()
            self.assertFalse(self.buy()[0], age)
        self.api.quote_age = 1
        self.api.fail["stock depth"] = SdkError(403, "MARKET_DATA_NOT_SUBSCRIBED")
        self.gateway.webull.cache.clear()
        self.assertFalse(self.buy()[0])
        self.assertNotIn(PLACE, self.http.paths())

    def test_stale_bid_does_not_trigger_an_exit(self):
        self.api.hold(CALL, 1, "0.40")
        self.api.quote_age = 120
        dashboard.fast_exit_poll(self.config, dashboard.get_position())
        self.assertNotIn(PLACE, self.http.paths())

    def test_unknown_exit_survives_a_restart_without_a_second_sell(self):
        self.api.hold(CALL, 1, "0.40")
        positions = dashboard.get_position()
        self.api.fail["place"] = SdkError()
        dashboard.fast_exit_poll(self.config, positions)
        self.api.fail.clear()
        self.api.hidden = set(self.api.orders)  # Order lists lag behind.
        self.restart()
        for _ in range(4):
            for record in dashboard.BOT_STATE["pending_exit_orders"].values():
                record.update(last_reconcile_epoch=0, submitted_epoch=time.time() - 60)
            dashboard.process_all_pending_exits(positions)
        self.assertEqual(self.http.paths().count(PLACE), 1)
        self.assertEqual(len(self.sell_rows()), 1)

    def test_partial_exit_then_cancel_sells_only_the_rest(self):
        self.configure(max_open_contracts=5)
        self.api.hold(CALL, 3, "0.40")
        positions = dashboard.get_position()
        self.api.fill_quantity = 1
        dashboard.fast_exit_poll(self.config, positions)
        dashboard.fast_exit_poll(self.config, positions)
        self.api.fill_quantity = None
        dashboard.BOT_STATE["exit_retry_after"].clear()
        dashboard.fast_exit_poll(self.config, positions)  # Positions still show 3.
        self.assertEqual([order["quantity"] for order in self.http.placed()], ["3", "2"])
        self.assertEqual([row["Qty"] for row in self.sell_rows()], ["1", "2"])

    def test_bot_loop_step_chases_an_unknown_buy(self):
        self.api.fill_on_place, self.api.ignore_cancel = False, True
        self.buy()
        self.api.ignore_cancel = False
        before = self.http.paths().count(CANCEL)
        dashboard.settle_webull_buy(self.config)
        self.assertEqual(self.http.paths().count(CANCEL), before + 1)
        self.assertIn("still working", dashboard.BOT_STATE["last_error"])
        requests_made = len(self.http.requests)
        dashboard.settle_webull_buy(self.config)  # Not again within a few seconds.
        self.assertEqual(len(self.http.requests), requests_made)


if __name__ == "__main__":
    unittest.main()
